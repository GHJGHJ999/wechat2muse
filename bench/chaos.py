#!/usr/bin/env python3
"""Crash-injection campaign: does a process death — at ANY point — lose or
duplicate anything?

    python3 chaos.py --impl ~/w2m_oracle --impl ~/w2m_new \
        [--only send,send_upgrade,proactive,send_file,reply,commit,daemon,storm]
        [--jobs 4] [--detail] [--json out.json]

The same experiments run against any ilink.py checkout, aimed at the
in-process mock iLink server (never the real one: ILINK_BASE_URL, dead
proxies for everything that is not loopback — see bench.env_for).

Two kinds of experiment.

1. Crash at EVERY point (deterministic, exhaustive).
   crashrun.py counts the crash points a command passes through (fsync,
   rename/replace/unlink before and after, an HTTP request leaving the
   process before and after it is sent, the response arriving, every
   SQLite BEGIN/COMMIT). The campaign then runs the command once per
   point, killing the process there with os._exit(137), and lets the
   system recover the way production does: the same command again (a
   worker retrying a send), or the daemon's next round with a simulated
   worker claiming and answering batches. Then it checks the invariants:

   send / send_upgrade / proactive / send_file
     * the server holds exactly ONE delivery for the key
     * every request carried the SAME client_id (so the server-side
       dedupe the design leans on has something to dedupe)
     * the recovery run succeeds, and a further run is SEND_ALREADY_SENT
       and never touches the network
     * (send_upgrade) a ledger written by the previous release survives a
       crash in the middle of its migration: old keys are still known
   reply (one process, three bubbles: text, file, text)
     * the server holds the three messages in that order, none twice
     * one client_id per bubble however often its request was repeated,
       and no two bubbles share one
     * the recovery run finishes the answer (REPLY_OK) and a further run
       is three SEND_ALREADY_SENT that never touch the network
   commit
     * the cursor is never ahead of the seen ids (seen is durable first)
     * the session file is never torn (the login token survives)
   daemon
     * no message is lost: every message the server was given reaches the
       worker, a stranger's never does, a media message arrives intact
     * the reply is exactly-once per message id (at-least-once inbound +
       keyed sends)
     * the cursor never runs ahead of the landed batch
     * no state file is left corrupt/quarantined

2. Storm (randomised): the daemon is SIGKILLed over and over while the
   server drops connections, answers 500s and swallows replies, and the
   worker's own send processes are killed mid-flight. At the end: every
   message answered exactly once.

Crash model: process death (kill -9, OOM, container stop). The OS page
cache survives it, so this does not model power loss; that rests on the
fsync discipline and SQLite's synchronous=FULL, which no user-space test
can prove.
"""
import argparse
import base64
import collections
import concurrent.futures
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fixtures  # noqa: E402
import mock_ilink  # noqa: E402
from bench import env_for  # noqa: E402

PY = sys.executable
CRASHRUN = os.path.join(HERE, "crashrun.py")
OWNER = "owner-1"
CTX = "ctx-1"


# ------------------------------------------------------------------ plumbing
def _run(cmd, impl, data, state, srv, stdin=None, timeout=180):
    return subprocess.run(cmd, env=env_for(impl, data, state, srv), input=stdin,
                          capture_output=True, text=True, cwd=impl,
                          timeout=timeout)


class World:
    """A disposable data+state directory pair plus its own mock server."""

    def __init__(self, template, **srv_kw):
        self.root = tempfile.mkdtemp(prefix="chaos-")
        self.data = os.path.join(self.root, "data")
        self.state = os.path.join(self.root, "state")
        shutil.copytree(os.path.join(template, "data"), self.data)
        shutil.copytree(os.path.join(template, "state"), self.state)
        self.srv = mock_ilink.MockILink(**srv_kw).start()

    def close(self):
        self.srv.stop()
        shutil.rmtree(self.root, ignore_errors=True)

    def run(self, impl, args, stdin=None):
        return _run([PY, os.path.join(impl, "ilink.py")] + list(args),
                    impl, self.data, self.state, self.srv, stdin)

    def crash(self, impl, k, args, stdin=None):
        out = os.path.join(self.root, f"crash-{k}.json")
        r = _run([PY, CRASHRUN, impl, str(k), out] + list(args),
                 impl, self.data, self.state, self.srv, stdin)
        try:
            with open(out) as f:
                info = json.load(f)
        except (OSError, ValueError):
            info = None
        return r, info

    def settle(self, quiet=0.08, limit=4.0):
        """Wait until the server has stopped receiving requests: a client
        killed after its request left may still have it processed."""
        last, since, t0 = -1, time.monotonic(), time.monotonic()
        while time.monotonic() - t0 < limit:
            n = self.srv.requests
            if n != last:
                last, since = n, time.monotonic()
            elif time.monotonic() - since >= quiet:
                return
            time.sleep(0.01)

    def jread(self, rel, base=None, default=None):
        try:
            with open(os.path.join(base or self.data, rel), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default


def make_template(profile, extra=None):
    root = tempfile.mkdtemp(prefix="chaos-tpl-")
    data = os.path.join(root, "data")
    state = os.path.join(root, "state")
    fixtures.build_state(data, state_dir=state, **profile)
    if extra:
        extra(data, state)
    return root


def sent_client_ids(srv, text=None):
    """client_ids of every sendmessage REQUEST (not just accepted ones)."""
    ids = []
    for path, _auth, body in list(srv.trace):
        if path != "ilink/bot/sendmessage":
            continue
        try:
            msg = json.loads(body)["msg"]
        except (ValueError, KeyError, TypeError):
            continue
        if text is not None:
            items = msg.get("item_list") or [{}]
            if (items[0].get("text_item") or {}).get("text") != text:
                continue
        ids.append(msg.get("client_id"))
    return ids


def hygiene(w):
    """State must be intact: parseable, nothing quarantined."""
    bad = []
    for base in (w.data, w.state):
        for name in os.listdir(base):
            if ".corrupt" in name:
                bad.append(f"quarantined/corrupt file left behind: {name}")
    for name in ("session.json", "owner.json", "contacts.json"):
        if w.jread(name) is None:
            bad.append(f"{name} missing or unparseable")
    sess = w.jread("session.json") or {}
    if sess.get("bot_token") != "tok-bench":
        bad.append("session.json lost its login token")
    return bad


def orphans(w):
    n = 0
    for base in (w.data, w.state):
        for name in os.listdir(base):
            if re.search(r"\.tmp-\d+(-\d+)?$", name):
                n += 1
    return n


# ----------------------------------------------------------------- scenarios
class Scenario:
    name = ""
    blurb = ""
    profile = dict(contacts=2)
    stdin = None
    labels = ()          # the crash points of the command, set by campaign()

    def args(self, w):
        raise NotImplementedError

    def prepare(self, w):
        pass

    def extra(self):
        return None

    def verify(self, impl, w, k, crashed):
        raise NotImplementedError

    def at(self, label, after=1):
        """1-based number of the first crash point called `label` that
        comes after point number `after` (None when there is none)."""
        for i in range(after, len(self.labels)):
            if self.labels[i] == label:
                return i + 1
        return None


class KeyedSend(Scenario):
    """send / proactive / send-file with --key, crashed anywhere."""
    KEY = "chaos-key-1"
    TEXT = "chaos text \u4f60\u597d \U0001f642"

    def resend_window(self):
        """The crash points after which a retry MAY repeat the request:
        from the moment the sendmessage request has left the process up
        to the one that records the success. Before it nothing reached
        the server, after it the ledger says "sent" — a repeat there
        would mean the intent protocol is looser than it claims."""
        sent = self.at("http.request:sendmessage:after")
        if sent is None:
            return None
        got = self.at("http.response:after", after=sent)
        if got is None:
            return None
        for label in ("sql.COMMIT:after", "replace:send_ledger.json:after"):
            done = self.at(label, after=got)
            if done is not None:
                return sent, done
        return None

    def settle_checks(self, impl, w, k):
        v, notes = [], {}
        r1 = w.run(impl, self.args(w))
        w.settle()
        n1 = w.srv.send_attempts
        r2 = w.run(impl, self.args(w))
        w.settle()
        n2 = w.srv.send_attempts
        if r1.returncode != 0 or not ("SEND_OK" in r1.stdout
                                      or "SEND_ALREADY_SENT" in r1.stdout
                                      or "PROACTIVE_OK" in r1.stdout):
            v.append(f"recovery run failed: rc={r1.returncode} "
                     f"out={r1.stdout.strip()[:80]!r} err={r1.stderr.strip()[-80:]!r}")
        if r2.returncode != 0 or "SEND_ALREADY_SENT" not in r2.stdout:
            v.append(f"a settled key is not SEND_ALREADY_SENT: rc={r2.returncode} "
                     f"out={r2.stdout.strip()[:80]!r}")
        if n2 != n1:
            v.append("a settled key went to the network again")
        if len(w.srv.sent) != 1:
            v.append(f"server holds {len(w.srv.sent)} deliveries for one key")
        cids = set(sent_client_ids(w.srv))
        if len(cids) != 1:
            v.append(f"{len(cids)} different client_ids were used for one key")
        notes["requests"] = len(sent_client_ids(w.srv))
        notes["resent_same_cid"] = notes["requests"] > 1
        window = self.resend_window()
        if window and notes["requests"] > 1 and not (window[0] <= k < window[1]):
            v.append(f"the request was repeated after crash point {k}, outside "
                     f"the window {window} in which the outcome is unknown")
        return v, notes

    def verify(self, impl, w, k, crashed):
        v, notes = self.settle_checks(impl, w, k)
        v += hygiene(w)
        notes["orphans"] = orphans(w)
        return v, notes


class SendText(KeyedSend):
    name = "send"
    blurb = "keyed text reply"
    profile = dict(contacts=2)

    def args(self, w):
        return ["send", OWNER, CTX, self.TEXT, "--key", self.KEY]


class SendUpgrade(SendText):
    name = "send_upgrade"
    blurb = "keyed text reply on a previous release's ledger (migration crash)"
    profile = dict(ledger=60, quote=30, seen=10, audit=10, contacts=2,
                   delivery_pending=4)
    LEGACY = ("7000000000000", "7000000000030", "7000000000059")

    def verify(self, impl, w, k, crashed):
        v, notes = super().verify(impl, w, k, crashed)
        for key in self.LEGACY:
            r = w.run(impl, ["send", OWNER, CTX, "probe", "--key", key])
            if "KEY_BINDING_MISMATCH" not in r.stdout:
                v.append(f"legacy ledger key {key} was forgotten: "
                         f"{r.stdout.strip()[:60]!r}")
        w.settle()
        if len(w.srv.sent) != 1:
            v.append(f"the probes of old keys delivered {len(w.srv.sent) - 1} message(s)")
        return v, notes


class Proactive(KeyedSend):
    name = "proactive"
    blurb = "keyed proactive push"

    def args(self, w):
        return ["proactive", OWNER, self.TEXT, "--key", self.KEY]


class SendFile(KeyedSend):
    name = "send_file"
    blurb = "keyed file send (encrypted CDN upload + message)"

    def prepare(self, w):
        with open(os.path.join(w.data, "chaos.bin"), "wb") as f:
            f.write(random.Random(11).randbytes(20 * 1024))

    def args(self, w):
        return ["send-file", OWNER, CTX, os.path.join(w.data, "chaos.bin"),
                "--key", self.KEY]


class Reply(Scenario):
    """`ilink.py reply`: one composed answer, three bubbles (text, file,
    text), all from ONE process. Killed anywhere - between two bubbles,
    inside the encrypted upload of the middle one, between a request and
    its record - the same command again must finish the answer."""
    name = "reply"
    blurb = "keyed three-bubble reply (text, file, text) from one process"
    profile = dict(contacts=2)
    KEY = "chaos-reply-1"
    TEXTS = ("reply one \u4f60\u597d", "reply three \U0001f642")
    BUBBLES = 3

    def __init__(self):
        # The bubble's file lives outside every world: the command only
        # reads it, so one copy serves all of them (and `stdin`, a
        # per-scenario attribute, can name it).
        self._media_dir = tempfile.mkdtemp(prefix="chaos-reply-media-")
        self.media = os.path.join(self._media_dir, "chaos-reply.bin")
        with open(self.media, "wb") as f:
            f.write(random.Random(13).randbytes(20 * 1024))
        self.stdin = (f"{self.TEXTS[0]}\n<<<file:{self.media}>>>\n"
                      f"{self.TEXTS[1]}\n")

    def args(self, w):
        return ["reply", OWNER, "--key", self.KEY, "--ctx", CTX, "-"]

    def bubble_cids(self, srv):
        """client_ids of every sendmessage REQUEST, grouped by bubble (a
        text by its words, the file by its type)."""
        groups = collections.defaultdict(list)
        for path, _auth, body in list(srv.trace):
            if path != "ilink/bot/sendmessage":
                continue
            try:
                msg = json.loads(body)["msg"]
                item = (msg.get("item_list") or [{}])[0]
            except (ValueError, KeyError, TypeError):
                continue
            ident = ((item.get("text_item") or {}).get("text")
                     if item.get("type") == 1 else f"type-{item.get('type')}")
            groups[ident].append(msg.get("client_id"))
        return groups

    def verify(self, impl, w, k, crashed):
        v, notes = [], {}
        r1 = w.run(impl, self.args(w), stdin=self.stdin)
        w.settle()
        n1 = w.srv.send_attempts
        r2 = w.run(impl, self.args(w), stdin=self.stdin)
        w.settle()
        n2 = w.srv.send_attempts
        if r1.returncode != 0 or f"REPLY_OK:{self.BUBBLES}" not in r1.stdout:
            v.append(f"recovery run failed: rc={r1.returncode} "
                     f"out={r1.stdout.strip()[-120:]!r} "
                     f"err={r1.stderr.strip()[-80:]!r}")
        if (r2.returncode != 0
                or f"REPLY_OK:{self.BUBBLES}" not in r2.stdout
                or r2.stdout.count("SEND_ALREADY_SENT") != self.BUBBLES):
            v.append(f"a settled reply is not {self.BUBBLES}x "
                     f"SEND_ALREADY_SENT: rc={r2.returncode} "
                     f"out={r2.stdout.strip()[-160:]!r}")
        if n2 != n1:
            v.append("a settled reply went to the network again")
        # What the recipient sees: three messages, in order, none twice.
        shown = [((r["item_list"] or [{}])[0].get("type"), r["text"])
                 for r in w.srv.sent]
        want = [(1, self.TEXTS[0]), (4, None), (1, self.TEXTS[1])]
        if shown != want:
            v.append(f"the server holds {shown!r}, wanted {want!r}")
        groups = self.bubble_cids(w.srv)
        if len(groups) != self.BUBBLES:
            v.append(f"{len(groups)} different bubbles reached the network, "
                     f"expected {self.BUBBLES}")
        for ident, cids in groups.items():
            if len(set(cids)) != 1:
                v.append(f"bubble {ident!r} used {len(set(cids))} client_ids")
        all_cids = {c for cids in groups.values() for c in cids}
        if len(all_cids) != len(groups):
            v.append("two bubbles shared one client_id")
        notes["requests"] = sum(len(c) for c in groups.values())
        notes["resent_same_cid"] = notes["requests"] > self.BUBBLES
        v += hygiene(w)
        notes["orphans"] = orphans(w)
        return v, notes


class Commit(Scenario):
    name = "commit"
    blurb = "poll commit: seen ids, then cursor"
    profile = dict(seen=20, contacts=1)
    BLOCK = {"cursor": "c77", "ids": ["m-1", "m-2", "m-3"]}
    stdin = json.dumps(BLOCK)

    def args(self, w):
        return ["commit"]

    def verify(self, impl, w, k, crashed):
        v, notes = [], {}
        sess = w.jread("session.json")
        seen = w.jread("seen_ids.json", default=None)
        if sess is None:
            v.append("session.json torn by the crash")
        else:
            if sess.get("bot_token") != "tok-bench":
                v.append("session.json lost its login token")
            if sess.get("cursor") == self.BLOCK["cursor"]:
                have = set(seen or [])
                if not set(self.BLOCK["ids"]) <= have:
                    v.append("cursor advanced before the seen ids were durable")
        r = w.run(impl, self.args(w), stdin=self.stdin)
        if r.returncode != 0 or "COMMIT_OK" not in r.stdout:
            v.append(f"re-running the commit failed: {r.stdout.strip()[:80]!r}")
        sess = w.jread("session.json") or {}
        seen = set(w.jread("seen_ids.json", default=[]) or [])
        if sess.get("cursor") != self.BLOCK["cursor"]:
            v.append("cursor not committed after recovery")
        if not set(self.BLOCK["ids"]) <= seen:
            v.append("seen ids not committed after recovery")
        if not {str(9_000_000_000_000 + i) for i in range(20)} <= seen:
            v.append("earlier seen ids were lost")
        v += hygiene(w)
        notes["orphans"] = orphans(w)
        return v, notes


class Worker:
    """What the Muse worker does with a landed batch: claim it with an
    atomic rename, finish pending media, answer every message id with a
    keyed send (retrying), delete the claimed file."""

    def __init__(self, impl, w):
        self.impl, self.w = impl, w
        self.delivered = collections.Counter()    # message_id -> times seen
        self.entries = {}                          # message_id -> last entry
        self.send_rc = collections.Counter()

    def step(self):
        pend = os.path.join(self.w.state, "ilink-pending.json")
        proc = os.path.join(self.w.state, "ilink-processing.json")
        try:
            if os.path.getsize(pend) == 0:
                return False
        except OSError:
            return False
        os.replace(pend, proc)
        batch = self.w.jread("ilink-processing.json", base=self.w.state)
        if batch is None:
            return True
        msgs = batch.get("msgs", [])
        if any(m.get("media_status") in ("pending", "retry_wait") for m in msgs):
            self.w.run(self.impl, ["fetch-media"])
            msgs = (self.w.jread("ilink-processing.json", base=self.w.state)
                    or {}).get("msgs", msgs)
        seen_here = {}
        for m in msgs:
            mid = str(m["message_id"])
            seen_here.setdefault(mid, m)
            self.entries[mid] = m
        for mid, m in seen_here.items():
            self.delivered[mid] += 1
            for _ in range(3):
                r = self.w.run(self.impl, ["send", m["from_user_id"],
                                           m["context_token"], f"re:{mid}",
                                           "--key", mid])
                self.send_rc[r.returncode] += 1
                if r.returncode == 0:
                    break
        os.remove(proc)
        return True


class DaemonRound(Scenario):
    name = "daemon"
    blurb = "daemon round: poll, land, commit, fetch media (+ worker recovery)"
    profile = dict(quote=40, seen=20, contacts=2)
    OWNER_IDS = ("1001", "1003", "1004")
    STRANGER_ID = "1002"
    PAYLOAD = random.Random(5).randbytes(24 * 1024)

    def args(self, w):
        return ["daemon", "--once", "--state-dir", w.state]

    def prepare(self, w):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.padding import PKCS7
        srv = w.srv
        srv.longpoll_s = 0.3
        srv.inject(text="alpha \u4f60\u597d", message_id=1001)
        srv.inject(from_user="stranger-9", text="knock", message_id=1002)
        srv.inject(text="beta", message_id=1003)
        key = bytes(range(16))
        pad = PKCS7(128).padder()
        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        blob = enc.update(pad.update(self.PAYLOAD) + pad.finalize()) + enc.finalize()
        url = srv.put_blob("inb", blob)
        item = {"type": 4, "file_item": {"file_name": "doc.bin", "media": {
            "aes_key": base64.b64encode(key).decode(), "full_url": url}}}
        srv.inject(item_list=[item], message_id=1004)

    def settled(self, w):
        sess = w.jread("session.json") or {}
        if sess.get("cursor") != f"c{w.srv.seq}":
            return False
        for name in ("ilink-pending.json", "ilink-processing.json",
                     "ilink-commit-pending.json"):
            if os.path.exists(os.path.join(w.state, name)):
                return False
        return True

    def verify(self, impl, w, k, crashed):
        v, notes = [], {}
        # --- what the crash itself left behind ---------------------------
        sess = w.jread("session.json")
        if sess is None:
            v.append("session.json torn by the crash")
            sess = {}
        pend_path = os.path.join(w.state, "ilink-pending.json")
        pend_ids = None
        if os.path.exists(pend_path) and os.path.getsize(pend_path) > 0:
            pend = w.jread("ilink-pending.json", base=w.state)
            if pend is None:
                v.append("ilink-pending.json torn by the crash")
            else:
                pend_ids = {str(m["message_id"]) for m in pend["msgs"]}
        seen = set(w.jread("seen_ids.json", default=[]) or [])
        cursor_moved = sess.get("cursor") not in (None, "c0")
        if cursor_moved:
            if pend_ids is None or not set(self.OWNER_IDS) <= pend_ids:
                v.append("cursor advanced but the batch is not landed")
            if not set(self.OWNER_IDS) <= seen:
                v.append("cursor advanced before the seen ids were durable")
        # --- recovery: the daemon's next rounds + a worker ----------------
        worker = Worker(impl, w)
        rounds = 0
        for rounds in range(1, 9):
            worker.step()
            r = w.run(impl, self.args(w))
            w.settle()
            if r.returncode != 0:
                v.append(f"daemon round after the crash failed: rc={r.returncode} "
                         f"{(r.stdout + r.stderr).strip()[-100:]!r}")
                break
            worker.step()
            if self.settled(w):
                break
        else:
            v.append("never settled within 8 recovery rounds")
        notes["rounds"] = rounds
        # --- invariants after recovery ------------------------------------
        for mid in self.OWNER_IDS:
            if worker.delivered[mid] < 1:
                v.append(f"message {mid} was lost")
        if worker.delivered[self.STRANGER_ID]:
            v.append("a stranger's message reached the worker")
        extra = sum(max(0, c - 1) for c in worker.delivered.values())
        notes["redelivered"] = extra
        # A batch may legitimately come back only when the process died
        # after it was landed but before the commit payload was staged:
        # from then on the commit is recoverable and must not re-fetch it.
        landed = self.at("replace:ilink-pending.json:after")
        staged = self.at("replace:ilink-commit-pending.json:after")
        if extra and landed and staged and not (landed <= k < staged):
            v.append(f"the batch was delivered {extra} extra time(s) after crash "
                     f"point {k}, outside the landed-but-unstaged window "
                     f"[{landed}, {staged})")
        replies = collections.Counter(
            r["text"] for r in list(w.srv.sent))
        for mid in self.OWNER_IDS:
            if replies[f"re:{mid}"] != 1:
                v.append(f"message {mid} answered {replies[f're:{mid}']} times")
            if len(set(sent_client_ids(w.srv, f"re:{mid}"))) > 1:
                v.append(f"message {mid}: several client_ids for one key")
        if len(w.srv.sent) != len(self.OWNER_IDS):
            v.append(f"{len(w.srv.sent)} replies on the server, "
                     f"expected {len(self.OWNER_IDS)}")
        ent = worker.entries.get("1004") or {}
        path = ent.get("media_path")
        if ent.get("media_status") != "ready" or not path:
            v.append(f"media message ended {ent.get('media_status')!r}, not ready")
        else:
            try:
                with open(path, "rb") as f:
                    if f.read() != self.PAYLOAD:
                        v.append("media file differs from what was sent")
            except OSError as e:
                v.append(f"media file unreadable: {e}")
        v += hygiene(w)
        notes["orphans"] = orphans(w)
        return v, notes


SCENARIOS = {s.name: s for s in (
    SendText(), SendUpgrade(), Proactive(), SendFile(), Reply(), Commit(),
    DaemonRound())}


# ------------------------------------------------------------------ campaign
def campaign(impl, sc, jobs, detail):
    tpl = make_template(sc.profile, sc.extra())
    # Counting run: how many points does this command pass through? It is
    # also the control experiment — the invariants must hold with no crash.
    w = World(tpl, longpoll_s=0.3)
    try:
        sc.prepare(w)
        r, info = w.crash(impl, 0, sc.args(w), stdin=sc.stdin)
        w.settle()
        if not info or "hits" not in info:
            return {"error": f"counting run failed: rc={r.returncode} "
                             f"{(r.stdout + r.stderr).strip()[-300:]!r}"}
        labels = info["points"]
        sc.labels = labels
        control_v, _ = sc.verify(impl, w, 0, False)
    finally:
        w.close()
    n = len(labels)

    def one(k):
        w = World(tpl, longpoll_s=0.3)
        try:
            sc.prepare(w)
            r, info = w.crash(impl, k, sc.args(w), stdin=sc.stdin)
            crashed = bool(info) and "crashed_at" in info
            w.settle()
            res = {"k": k, "label": labels[k - 1], "crashed": crashed,
                   "drift": crashed and info["label"] != labels[k - 1],
                   "anomaly": None}
            if res["drift"]:
                res["label"] += f"  (drift: died at {info['label']})"
            if not crashed and r.returncode not in (0, 1):
                res["anomaly"] = (f"child ended rc={r.returncode}: "
                                  f"{(r.stdout + r.stderr).strip()[-160:]!r}")
            res["violations"], res["notes"] = sc.verify(impl, w, k, crashed)
            return res
        except Exception as e:  # noqa: BLE001 - report, never hide
            return {"k": k, "label": labels[k - 1], "crashed": False,
                    "drift": False, "anomaly": f"harness error: {e!r}",
                    "violations": [], "notes": {}}
        finally:
            w.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
        results = list(ex.map(one, range(1, n + 1)))
    shutil.rmtree(tpl, ignore_errors=True)
    bad = [r for r in results if r["violations"]]
    return {
        "points": n,
        "crashed": sum(r["crashed"] for r in results),
        "drift": sum(r["drift"] for r in results),
        "anomalies": [(r["k"], r["anomaly"]) for r in results if r["anomaly"]],
        "control_violations": control_v,
        "violating": [(r["k"], r["label"], r["violations"]) for r in bad],
        "orphans_max": max((r["notes"].get("orphans", 0) for r in results), default=0),
        "orphan_runs": sum(1 for r in results if r["notes"].get("orphans", 0)),
        "resent_same_cid": sum(1 for r in results if r["notes"].get("resent_same_cid")),
        "redelivered_runs": sum(1 for r in results if r["notes"].get("redelivered")),
        "redelivered_max": max((r["notes"].get("redelivered", 0) for r in results), default=0),
        "labels": labels if detail else None,
        "detail": ([(r["k"], r["label"], r["crashed"], r["violations"], r["notes"])
                    for r in results] if detail else None),
    }


# --------------------------------------------------------------------- storm
def storm(impl, n_msgs, storm_s, seed, kill_mean=0.45, send_kill_p=0.4):
    """SIGKILL the daemon (and the worker's sends) at random while the
    server drops, errors and swallows. Calm phase afterwards; then every
    message must have been answered exactly once. A third of the daemon
    lifetimes are 50-300 ms, so kills also land during start-up (lock,
    store warm-up, the legacy-file migrations)."""
    rng = random.Random(seed)
    tpl = make_template(dict(ledger=300, quote=300, seen=100, audit=100,
                             contacts=2, delivery_pending=5))
    w = World(tpl, longpoll_s=0.25)
    srv = w.srv
    stats = collections.Counter()
    stop = threading.Event()
    calm = threading.Event()
    ids = [str(5000 + i) for i in range(n_msgs)]
    delivered = collections.Counter()
    daemon_proc = {"p": None}
    lock = threading.Lock()
    env = env_for(impl, w.data, w.state, srv)

    def injector():
        for mid in ids:
            srv.inject(text=f"storm {mid}", message_id=int(mid))
            time.sleep(rng.random() * 0.04)
        stats["injected"] = len(ids)

    def faulter():
        send_faults = ["drop_before", "drop_after", "http500", "slow:0.05",
                       "nomsgid", "ret-2"]
        poll_faults = ["drop_before", "drop_after", "http500", "slow:0.05"]
        while not stop.is_set() and not calm.is_set():
            if rng.random() < 0.35:
                f = rng.choice(send_faults)
                srv.set_faults("ilink/bot/sendmessage", f)
                stats["fault:" + f] += 1
            if rng.random() < 0.25:
                f = rng.choice(poll_faults)
                srv.set_faults("ilink/bot/getupdates", f)
                stats["fault:" + f] += 1
            time.sleep(0.08)
        srv.set_faults("ilink/bot/sendmessage")
        srv.set_faults("ilink/bot/getupdates")

    def supervisor():
        while not stop.is_set():
            p = subprocess.Popen(
                [PY, os.path.join(impl, "ilink.py"), "daemon",
                 "--state-dir", w.state],
                env=env, cwd=impl, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            daemon_proc["p"] = p
            stats["daemon_starts"] += 1
            life = (rng.uniform(0.05, 0.3) if rng.random() < 0.33
                    else rng.expovariate(1 / kill_mean))
            deadline = time.monotonic() + life
            while time.monotonic() < deadline and p.poll() is None:
                if calm.is_set():
                    deadline = float("inf")  # no more kills
                if stop.is_set():
                    break
                time.sleep(0.02)
            if stop.is_set():
                p.terminate()
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
                return
            if p.poll() is None:
                p.kill()
                p.wait()
                stats["daemon_kills"] += 1
            else:
                stats["daemon_exited_alone"] += 1
            time.sleep(rng.random() * 0.15)

    def send_one(mid, m):
        """One keyed send; during the storm it may be SIGKILLed mid-flight."""
        out = os.path.join(w.root, f"send-{threading.get_ident()}.json")
        p = subprocess.Popen(
            [PY, CRASHRUN, impl, "0", out, "send", m["from_user_id"],
             m["context_token"], f"re:{mid}", "--key", mid],
            env=env, cwd=impl, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not calm.is_set() and rng.random() < send_kill_p:
            try:
                p.wait(rng.uniform(0.02, 0.15))
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                stats["send_kills"] += 1
                return None
        return p.wait()

    def worker():
        pend = os.path.join(w.state, "ilink-pending.json")
        proc = os.path.join(w.state, "ilink-processing.json")
        while not stop.is_set():
            try:
                if os.path.getsize(pend) == 0:
                    raise OSError
                os.replace(pend, proc)
            except OSError:
                time.sleep(0.02)
                continue
            try:
                with open(proc, encoding="utf-8") as f:
                    msgs = json.load(f)["msgs"]
            except (OSError, ValueError):
                stats["worker_unreadable_batch"] += 1
                continue
            first = {}
            for m in msgs:
                first.setdefault(str(m["message_id"]), m)
            for mid, m in first.items():
                with lock:
                    delivered[mid] += 1
                for _ in range(12):
                    rc = send_one(mid, m)
                    if rc == 0:
                        break
            try:
                os.remove(proc)
            except OSError:
                pass

    threads = [threading.Thread(target=f, daemon=True)
               for f in (injector, faulter, supervisor, worker)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    answered = lambda: len({r["text"] for r in list(srv.sent)})  # noqa: E731
    while time.monotonic() - t0 < storm_s:
        time.sleep(0.1)
    calm.set()
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        sess = w.jread("session.json") or {}
        if (answered() >= n_msgs and sess.get("cursor") == f"c{srv.seq}"
                and not os.path.exists(os.path.join(w.state, "ilink-pending.json"))):
            break
        time.sleep(0.1)
    stop.set()
    for t in threads:
        t.join(30)
    elapsed = time.monotonic() - t0
    # ---- verdict --------------------------------------------------------
    v = []
    replies = collections.Counter(r["text"] for r in list(srv.sent))
    lost = [mid for mid in ids if replies[f"re:{mid}"] < 1]
    twice = [mid for mid in ids if replies[f"re:{mid}"] > 1]
    stray = [t for t in replies if t not in {f"re:{m}" for m in ids}]
    if lost:
        v.append(f"{len(lost)} message(s) never answered, e.g. {lost[:3]}")
    if twice:
        v.append(f"{len(twice)} message(s) answered twice, e.g. {twice[:3]}")
    if stray:
        odd = [(r["to"], r["client_id"], r["item_list"])
               for r in list(srv.sent) if r["text"] in stray][:2]
        v.append(f"unexpected texts on the server: {stray[:3]} {odd}")
    split = [mid for mid in ids
             if len(set(sent_client_ids(srv, f"re:{mid}"))) > 1]
    if split:
        v.append(f"{len(split)} key(s) used several client_ids, e.g. {split[:3]}")
    never_seen = [mid for mid in ids if delivered[mid] < 1]
    if never_seen:
        v.append(f"{len(never_seen)} message(s) never reached the worker")
    # final graceful pass: the stores must still be usable and consistent
    r = w.run(impl, ["daemon", "--once", "--state-dir", w.state])
    if r.returncode != 0:
        v.append(f"final daemon round failed: rc={r.returncode} "
                 f"{(r.stdout + r.stderr).strip()[-100:]!r}")
    if ids:
        sess = w.jread("session.json") or {}
        probe = w.run(impl, ["send", OWNER, CTX, f"re:{ids[0]}", "--key", ids[0]])
        if "SEND_ALREADY_SENT" not in probe.stdout:
            v.append(f"ledger forgot a settled key: {probe.stdout.strip()[:60]!r}")
        if sess.get("cursor") != f"c{srv.seq}":
            v.append(f"cursor {sess.get('cursor')} != server head c{srv.seq}")
    # A SIGKILL can land between a request's headers and its body; the
    # server then sees half a request and (like a real one) ignores it.
    stats["truncated_requests"] = srv.truncated_requests
    if srv.malformed_sends:
        v.append(f"{srv.malformed_sends} send(s) reached the server "
                 f"without a message")
    v += hygiene(w)
    out = {
        "violations": v, "elapsed_s": round(elapsed, 1),
        "answered": len({t for t in replies if t in {f're:{m}' for m in ids}}),
        "messages": n_msgs,
        "redelivered_to_worker": sum(max(0, c - 1) for c in delivered.values()),
        "server_requests": srv.requests,
        "send_requests": len(sent_client_ids(srv)),
        "stats": dict(sorted(stats.items())),
        "orphans": orphans(w),
    }
    w.close()
    shutil.rmtree(tpl, ignore_errors=True)
    return out


# ---------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--impl", action="append", required=True)
    ap.add_argument("--only", default=",".join(list(SCENARIOS) + ["storm"]))
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--detail", action="store_true")
    ap.add_argument("--json")
    ap.add_argument("--storm-msgs", type=int, default=200)
    ap.add_argument("--storm-secs", type=float, default=30)
    ap.add_argument("--storm-seeds", default="1,2,3",
                    help="comma list; one storm per seed")
    ap.add_argument("--storm-kill-mean", type=float, default=0.45)
    a = ap.parse_args()
    only = [s for s in a.only.split(",") if s]
    impls = [os.path.expanduser(i) for i in a.impl]
    report = {}
    failed = False
    for impl in impls:
        print(f"=== {impl}", flush=True)
        rep = report[impl] = {}
        for name in only:
            t0 = time.monotonic()
            if name == "storm":
                rep[name] = []
                for seed in [int(s) for s in a.storm_seeds.split(",") if s]:
                    res = storm(impl, a.storm_msgs, a.storm_secs, seed,
                                kill_mean=a.storm_kill_mean)
                    res["seed"] = seed
                    rep[name].append(res)
                    verdict = "HELD" if not res["violations"] else "VIOLATED"
                    print(f"  storm seed {seed}: {verdict}  answered "
                          f"{res['answered']}/{res['messages']}  in {res['elapsed_s']}s"
                          f"  redelivered-to-worker {res['redelivered_to_worker']}"
                          f"  requests {res['server_requests']}  orphans {res['orphans']}"
                          f"\n         {res['stats']}", flush=True)
                    for line in res["violations"]:
                        print("     !!", line)
                    failed |= bool(res["violations"])
                continue
            sc = SCENARIOS[name]
            res = campaign(impl, sc, a.jobs, a.detail)
            rep[name] = res
            if "error" in res:
                print(f"  {name}: ERROR {res['error']}")
                failed = True
                continue
            nv = len(res["violating"])
            verdict = "HELD" if not (nv or res["control_violations"]) else "VIOLATED"
            extra = ""
            if "redelivered_runs" in res and name == "daemon":
                extra = (f"  redelivered-to-worker in {res['redelivered_runs']} "
                         f"run(s) (max {res['redelivered_max']})")
            if name != "daemon" and name != "commit":
                extra = f"  resent-with-same-client_id in {res['resent_same_cid']} run(s)"
            print(f"  {name:<13} {verdict}  {res['points']} crash points, "
                  f"{res['crashed']} crashed, drift {res['drift']}, "
                  f"{nv} violating{extra}  orphan-tmp runs {res['orphan_runs']}"
                  f"  [{time.monotonic() - t0:.0f}s]", flush=True)
            for line in res["control_violations"]:
                print("     !! control (no crash):", line)
            for k, label, viol in res["violating"][:12]:
                print(f"     !! point {k} {label}: {viol}")
            for k, an in res["anomalies"][:5]:
                print(f"     ?? point {k}: {an}")
            if a.detail and res["detail"]:
                for k, label, crashed, viol, notes in res["detail"]:
                    print(f"       {k:>3} {label:<22} {'crash' if crashed else 'ran  '} "
                          f"{'FAIL' if viol else 'ok'} {notes}")
            failed |= bool(nv or res["control_violations"])
    if a.json:
        with open(a.json, "w") as f:
            json.dump(report, f, indent=1, default=str)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
