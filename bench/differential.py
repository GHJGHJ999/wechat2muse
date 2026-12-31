#!/usr/bin/env python3
"""Differential test: the rewrite against the ORIGINAL release (the oracle).

    python3 bench/differential.py --oracle ~/w2m_oracle --new ~/w2m_new
            [--only name[,name]] [--list] [-v] [--dump DIR] [--jobs N]

Both trees run the same scripted sessions - every CLI command, every error
path, every fault the mock can inject - from identical (legacy-format)
data directories against their own mock iLink server. What each tree
*does* is written down as a transcript:

  * per command: exit code, stdout, stderr (stdout parsed as JSON when it
    is JSON), and the exact request sequence it put on the wire;
  * per scenario: a snapshot of every state file (parsed and normalised),
    plus a LOGICAL view of the two SQLite-backed stores (the send ledger
    and the quote cache) so the legacy JSON layout and the new database
    compare equal exactly when they hold the same facts.

The transcripts must be identical after normalising the things that are
random or clock-dependent by construction (client ids, file keys, AES
keys, timestamps, temp paths, media file names). Normalisation keeps the
SHAPE of every identifier: the n-th distinct client id becomes <CID n>,
so "this retry reused the first client id" and "this send minted a new
one" are both still visible - exactly-once behaviour is compared, not
hidden.

Whatever still differs is either a regression (fix it) or a deliberate
change (list it in ALLOWED with the reason). A diff is never waved away.

Release 1.5 adds protocol features (client identity headers and base_info,
error classes, health lines, a typing keepalive). The harness is meant to
be run twice: as is, and with ILINK_CLIENT_IDENTITY=0 in the environment.
The identity entries of the allow-list (IDENTITY_ALLOWED) are honoured only
in the first run; in the second the kill switch has to remove every trace
of the identity (headers and base_info) - what is still allowed there are
the non-identity changes (health lines, one daemon log line, poll error
classes, the 1.4 keep-alive pool).
"""
import argparse
import base64
import concurrent.futures as cf
import difflib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import bench        # noqa: E402  (env_for, PY)
import fixtures     # noqa: E402
import mock_ilink   # noqa: E402

TOKEN = "tok-bench"
OWNER = "owner-1"
P_SEND = "ilink/bot/sendmessage"
P_UPDATES = "ilink/bot/getupdates"
P_CONFIG = "ilink/bot/getconfig"
P_UPLOAD = "ilink/bot/getuploadurl"

# (scenario regex, regex over a differing transcript line, reason). A line
# that matches is reported as "documented" rather than as a regression.
ALLOWED = [
    ("maintenance", r'^[-+]\s+"PREFLIGHT sqlite: ',
     "preflight gained one check: the send ledger and quote cache now live "
     "in SQLite, so the runtime's SQLite/WAL support is verified up front"),
    # Exactly the two PASS wordings, nothing broader: a FAIL, or any other
    # change to the network line, is still reported as a regression.
    ("maintenance",
     r'^(-\s+"PREFLIGHT network: PASS \(ilinkai (reachable|answered \(HTTP error status\))\)",?'
     r'|\+\s+"PREFLIGHT network: PASS \(ilinkai (reachable|answered \(HTTP error status\)) '
     r'\[ILINK_BASE_URL override: [^\]]*\]\)",?)$',
     "with ILINK_BASE_URL set - as every sandbox run must have - the preflight "
     "network line names the override, so a sandbox PASS cannot be mistaken "
     "for proof that production is reachable; with the variable unset the "
     "line is byte-identical"),
    ("corrupt_state", r'^[-+]\s+"WARN: send ledger is corrupt \(',
     "health words the corrupt-ledger warning for a database or a legacy "
     "file; the marker, the verdict and the exit code are unchanged"),
    ("corrupt_state", r'^[-+]\s+"WARNING: (corrupt )?quote cache .*treating as empty',
     "a damaged legacy quote cache is reported once per run instead of once "
     "per access; behaviour (treated as empty, poll continues) is identical"),

    # Visible since the harness compares request headers (1.5); the
    # difference itself is the 1.4 rewrite's keep-alive connection pool.
    (".", r'^-\s+"connection": "close",?$',
     "the rewrite reuses one HTTP/1.1 connection per process (keep-alive "
     "pool) instead of opening one per request, so it no longer sends "
     "urllib's `Connection: close` header"),
    (".", r'^\+\s+"connection": "-",?$', "same: the header is absent"),

    # ---- 1.5, the protocol work (docs/PROTOCOL.md). Each entry is a
    # deliberate addition that a unit test pins; none changes what an
    # existing command sends, stores or decides apart from the client
    # identity (IDENTITY_ALLOWED, below) and the entries here.
    (".", r'^\+\s+"api: http://127\.0\.0\.1:<PORT> \(ILINK_BASE_URL\)",?$',
     "health gained an informational `api:` line (scheme, host and port "
     "only - never credentials, path or query); verdict and exit code "
     "are unchanged"),
    (".", r'^\+\s+"features: client_identity=(on|off) instant_commands=off '
          r'notify_lifecycle=off typing_keepalive=(5s \(max 300s\)|off) '
          r'reply_limit=4000",?$',
     "health gained an informational `features:` line naming the 1.5 "
     "switches (defaults only: the harness sets none of them besides "
     "ILINK_CLIENT_IDENTITY); verdict and exit code are unchanged"),
    ("daemon_once",
     r'^\+\s+"\[<TS>\] TYPING_KEEPALIVE: (off|every 5s, at most 300s per batch)",?$',
     "the daemon logs its typing-keepalive setting once per start"),
    ("daemon_once", r'^-\s+"\[<TS>\] received 1 message\(s\)",?$',
     "consequence of the previous entry: the daemon log is capped at 500 "
     "lines, so every extra start line evicts one of the oldest "
     "`received 1 message(s)` lines (the counts of + and - lines match)"),
    ("poll_commit",
     r'^[-+]\s+"POLL_ERROR:((reset|http_[0-9]+): )?'
     r'(Remote end closed connection without response'
     r'|HTTP Error [0-9]+: Internal Server Error)",?$',
     "poll failures are classified: the marker text starts with a short "
     "kind (reset: / http_500: / dns: / timeout: ...) before the same "
     "words; marker name, exit code and cursor handling are unchanged"),
]

# The client identity (1.5) is switchable: ILINK_CLIENT_IDENTITY=0 restores
# the old wire format exactly. These entries are therefore honoured ONLY
# while the switch is on; with it exported as 0 they are dropped, so any
# identity line that still differs is reported as the regression it would
# be - that is what makes the second run a proof and not a formality.
IDENTITY_ALLOWED = [
    (".", r'^-\s+"channel_version": "2\.4\.10"$',
     "client identity: base_info.channel_version keeps the protocol's own "
     "2.4.10 and appends the bridge name and version"),
    (".", r'^\+\s+"channel_version": "2\.4\.10/wechat2muse-[0-9]+\.[0-9]+\.[0-9]+"$',
     "client identity: see the previous entry"),
    (".", r'^\+\s+"bot_agent": "wechat2muse/[0-9]+\.[0-9]+\.[0-9]+",$',
     "client identity: base_info.bot_agent names the bridge"),
    (".", r'^-\s+"identity": "absent",?$',
     "client identity: the original sends neither iLink-App-Id nor "
     "iLink-App-ClientVersion"),
    (".", r'^\+\s+"identity": "declared",?$',
     "client identity: iLink-App-Id is the constant `bot` and "
     "iLink-App-ClientVersion is 2.4.10 packed as 0x0002040A = 132106, "
     "written in decimal (any other value is reported verbatim and "
     "is not documented)"),
]


def allowed_rules():
    """ALLOWED, plus IDENTITY_ALLOWED unless this run has the identity
    kill switch (ILINK_CLIENT_IDENTITY=0) exported."""
    off = os.environ.get("ILINK_CLIENT_IDENTITY", "1").strip() == "0"
    return ALLOWED if off else ALLOWED + IDENTITY_ALLOWED


# ----------------------------------------------------------- normalisation
CID_RE = re.compile(r"muse-wechat-[0-9a-f]{32}")
HEX32_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{32}(?![0-9A-Za-z])")
TMP_RE = re.compile(r"\.tmp-[A-Za-z0-9_.-]+")
EPOCH_RE = re.compile(r"(?<![0-9])(1[5-9][0-9]{8}|2[0-4][0-9]{8})(?![0-9])")
MEDIA_NAME_RE = re.compile(r"[0-9]{10}_[0-9a-f]{6}\.")
LOG_TS_RE = re.compile(r"\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\]")
AGE_RE = re.compile(r"\b\d+[smhd] (old|ago)\b")
# Whole words only: the usage line is `(commands: a b c ...)`.
USAGE_NEW_COMMANDS = re.compile(r" (?:ledger-dump|login-pin|reply|notify)(?=[ )])")
# Request headers whose VALUE is fixed by the protocol: compared verbatim.
HEADER_VALUES = ("content-type", "authorizationtype")
# Headers that are summarised on one line each instead of listed by name, so
# a documented difference is a single, self-contained -/+ pair that a diff
# cannot misalign (names in a list of near-identical requests can be):
#   connection - the value, or "-" when the header is absent;
#   identity   - the pair iLink-App-Id / iLink-App-ClientVersion: "absent",
#                "declared" (exactly `bot` and 2.4.10 packed as 0x0002040A),
#                or the odd values themselves.
HEADER_SUMMARISED = ("connection", "ilink-app-id", "ilink-app-clientversion")
IDENTITY_DECLARED = ("bot", "132106")
KEEP_HEX = {"rawfilemd5", "md5", "text_hash", "sha256", "plain_sha256",
            "cipher_md5", "sha"}
SECRET_KEYS = {"aeskey", "aes_key", "filekey", "encrypt_query_param",
               "encrypted_query_param", "upload_param", "upload_full_url",
               "x-encrypted-param"}


class Norm:
    """Turns one run's raw facts into comparable ones (see module doc)."""

    def __init__(self, run):
        self.run = run
        self.maps = {}

    def ph(self, kind, raw):
        m = self.maps.setdefault(kind, {})
        return f"<{kind}{m.setdefault(raw, len(m) + 1)}>"

    def text(self, s, keep_hex=False):
        r = self.run
        for raw, tag in ((r.data, "<DATA>"), (r.state, "<STATE>"),
                         (r.work, "<WORK>"), (r.root, "<ROOT>"),
                         (r.tree.path, "<TREE>")):
            s = s.replace(raw, tag)
        s = CID_RE.sub(lambda m: self.ph("CID", m.group(0)), s)
        if not keep_hex:
            s = HEX32_RE.sub(lambda m: self.ph("H", m.group(0)), s)
        if s.startswith("usage: ilink.py <command>"):
            # Commands the original release does not have: ledger-dump
            # (the old release has no SQLite ledger to dump) and, from 1.5,
            # login-pin / reply / notify. The usage line is compared
            # without those words, token by token, nothing else is dropped.
            s = USAGE_NEW_COMMANDS.sub("", s)
        s = TMP_RE.sub(".tmp-<P>", s)
        s = MEDIA_NAME_RE.sub("<T>_<R>.", s)
        s = LOG_TS_RE.sub("[<TS>]", s)
        # Ages ("0s old", "(1s ago)") are the wall clock minus a timestamp:
        # clock-dependent by construction. Under load a second boundary
        # falls between two commands in one tree and not in the other.
        s = AGE_RE.sub("<AGE> \\1", s)
        s = s.replace(f"127.0.0.1:{r.srv.port}", "127.0.0.1:<PORT>")
        return EPOCH_RE.sub("<T>", s)

    def media(self, path):
        """A media file is identified by what it contains, not its name."""
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return self.text(path)
        ext = path.rsplit(".", 1)[-1] if "." in os.path.basename(path) else ""
        return (f"<media {hashlib.sha256(data).hexdigest()[:12]} "
                f"{len(data)}B .{ext}>")

    def obj(self, o, key=None):
        if isinstance(o, dict):
            # Sorted traversal: placeholders are numbered by first
            # appearance, so the walk order must not depend on how the
            # source happened to order its keys (a JSON file keeps
            # insertion order, a database dump is sorted).
            return {k: self.obj(o[k], k) for k in sorted(o)}
        if isinstance(o, list):
            return [self.obj(v, key) for v in o]
        if isinstance(o, str):
            if key in ("media_path", "quoted_media_path"):
                return self.media(o)
            if key in SECRET_KEYS:
                return self.ph("K", o)
            return self.text(o, keep_hex=key in KEEP_HEX)
        if isinstance(o, bool) or o is None:
            return o
        if isinstance(o, (int, float)):
            if key == "elapsed_ms":
                return "<MS>"
            if 1_500_000_000 <= o < 2_500_000_000:
                return "<T>"
        return o

    def stream(self, raw):
        """stdout/stderr: JSON when it parses as JSON, else normalised lines."""
        stripped = raw.strip()
        if stripped.startswith(("{", "[")):
            try:
                return {"json": self.obj(json.loads(stripped))}
            except ValueError:
                pass
        return [self.text(ln) for ln in raw.splitlines()]

    def wire(self, entry, headers=None):
        path, auth, body = entry
        out = {"path": path,
               "auth": "ok" if auth == f"Bearer {TOKEN}" else repr(auth)}
        if headers is not None:
            # Every header NAME, plus the values that are fixed by the
            # protocol. Everything else (host, content-length, the random
            # X-WECHAT-UIN, the bearer token) is random or already covered.
            ident = (headers.get("ilink-app-id"),
                     headers.get("ilink-app-clientversion"))
            if ident == (None, None):
                ident = "absent"
            elif ident == IDENTITY_DECLARED:
                ident = "declared"
            out["headers"] = dict(
                {k: headers[k] for k in HEADER_VALUES if k in headers},
                connection=headers.get("connection", "-"),
                identity=ident,
                names=sorted(k for k in headers
                             if k not in HEADER_VALUES + HEADER_SUMMARISED))
        if isinstance(body, (bytes, bytearray)):
            try:
                out["body"] = self.obj(json.loads(body))
            except ValueError:
                out["body_raw"] = self.text(body.decode("utf-8", "replace"))
        else:
            out["body_bytes"] = body
        return out


# ------------------------------------------------------------------ trees
class Tree:
    def __init__(self, tag, path):
        self.tag = tag
        self.path = os.path.abspath(os.path.expanduser(path))
        with open(os.path.join(self.path, "ilink.py"), encoding="utf-8") as f:
            self.has_ledger_dump = '"ledger-dump"' in f.read()


class Result:
    def __init__(self, rc, out, err):
        self.rc, self.out, self.err = rc, out, err
        try:
            self.payload = json.loads(out)
        except ValueError:
            self.payload = None


def _sha(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _aes_decrypt(blob, key):
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    raw = dec.update(blob) + dec.finalize()
    unp = padding.PKCS7(128).unpadder()
    return unp.update(raw) + unp.finalize()


def aes_encrypt(data, key):
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    pad = padding.PKCS7(128).padder()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(pad.update(data) + pad.finalize()) + enc.finalize()


INTERNAL = [re.compile(p) for p in (
    r"(^|/)send_ledger\.(db|db-wal|db-shm|json|json\.migrated)$",
    r"(^|/)quote_cache\.(db|db-wal|db-shm|json|json\.migrated)$",
)]

# State files the original release never had: nothing in it reads or writes
# them, so there is nothing to compare (tests/test_typing_keepalive.py pins
# the format and lifecycle of the 1.5 typing-session record).
NEW_STATE = [re.compile(p) for p in (
    r"(^|/)typing_session\.json$",
    # 1.5 config-drift snapshots written by the hook script / daemon
    # (read by health only; they record resolved feature switches).
    r"(^|/)ilink-(hook|daemon)-features\.json$",
)]


class Run:
    """One tree, one scenario: its own mock server and data directories."""

    def __init__(self, tree, state_kwargs):
        self.tree = tree
        self.srv = mock_ilink.MockILink(longpoll_s=0.2).start()
        self.root = tempfile.mkdtemp(prefix=f"dif-{tree.tag}-")
        self.data = os.path.join(self.root, "data")
        self.state = os.path.join(self.root, "state")
        self.work = os.path.join(self.root, "work")
        os.makedirs(self.work)
        self.log = []
        self.norm = Norm(self)
        self.markers = Counter()
        self.wire_total = 0
        self.defects = []          # (label, problems): hostile() steps the tree failed
        self.hostile_total = 0
        self.fixture_keys = set()
        self.reset(**state_kwargs)

    # ---- state
    def reset(self, **state_kwargs):
        for d in (self.data, self.state):
            shutil.rmtree(d, ignore_errors=True)
        kw = dict(state_kwargs)
        fixtures.build_state(self.data, state_dir=self.state, **kw)
        os.makedirs(self.state, exist_ok=True)
        self.fixture_keys = {str(7_000_000_000_000 + i)
                             for i in range(kw.get("ledger", 0))}

    def put(self, name, content, area="data", mode=0o600):
        base = self.data if area == "data" else self.state
        path = os.path.join(base, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if isinstance(content, (dict, list)):
            content = json.dumps(content, ensure_ascii=False)
        if isinstance(content, str):
            content = content.encode("utf-8")
        with open(path, "wb") as f:
            f.write(content)
        os.chmod(path, mode)
        return path

    def drop(self, name, area="data"):
        base = self.data if area == "data" else self.state
        try:
            os.unlink(os.path.join(base, name))
        except FileNotFoundError:
            pass

    def write_work(self, name, data):
        path = os.path.join(self.work, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    # ---- commands
    def _run(self, args, stdin, env_extra, timeout):
        env = bench.env_for(self.tree.path, self.data, self.state, self.srv)
        env["PYTHONIOENCODING"] = "utf-8"
        env.update(env_extra or {})
        data = stdin if isinstance(stdin, bytes) else (stdin or "").encode("utf-8")
        p = subprocess.run(
            [bench.PY, os.path.join(self.tree.path, "ilink.py")] + args,
            env=env, input=data,
            capture_output=True, cwd=self.tree.path, timeout=timeout)
        return Result(p.returncode, p.stdout.decode("utf-8", "replace"),
                      p.stderr.decode("utf-8", "replace"))

    def cli(self, *args, stdin=None, env=None, unordered_wire=False,
            timeout=180):
        """Run one command. Arguments may be bytes (hostile-input cases:
        a POSIX argv is bytes, not necessarily UTF-8); stdin may be bytes
        or text."""
        args = [a if isinstance(a, bytes) else str(a) for a in args]
        t0 = len(self.srv.trace)
        res = self._run(args, stdin, env, timeout)
        wire = self.srv.trace[t0:]
        hdrs = self.srv.htrace[t0:t0 + len(wire)]
        self.wire_total += len(wire)
        shown = []
        for a in args:
            if isinstance(a, bytes):
                shown.append(f"<{len(a)} bytes sha={hashlib.sha256(a).hexdigest()[:10]}>")
            elif len(a) <= 80:
                shown.append(a)
            else:
                shown.append(f"<{len(a)} chars sha={_sha(a)[:10]}>")
        entry = {"cmd": [self.norm.text(a) for a in shown],
                 "rc": res.rc,
                 "stdout": self.norm.stream(res.out),
                 "stderr": self.norm.stream(res.err),
                 "wire": [self.norm.wire(w, h) for w, h in zip(wire, hdrs)]}
        if isinstance(stdin, bytes):
            entry["stdin"] = (f"<{len(stdin)} bytes sha="
                              f"{hashlib.sha256(stdin).hexdigest()[:10]}>")
        elif stdin is not None:
            entry["stdin"] = self.norm.text(
                stdin if len(stdin) <= 200 else
                f"<{len(stdin)} chars sha={_sha(stdin)[:10]}>")
        uploads = self._check_uploads(wire)
        if uploads:
            entry["uploads"] = uploads
        if unordered_wire:
            entry["wire"] = sorted(entry["wire"], key=lambda w: json.dumps(
                w, sort_keys=True))
        self.log.append(entry)
        for ln in res.out.splitlines() + res.err.splitlines():
            m = re.match(r"([A-Z][A-Z0-9_]{3,})(?=[:\s]|$)", ln)
            if m:
                self.markers[m.group(1)] += 1
        return res

    def hostile(self, label, *args, stdin=None, env=None, rc=(0,),
                delivered=None, check=None, timeout=180):
        """A step on which the ORIGINAL release is known to fail - a
        traceback, a wedged poll, the wrong marker - and the rewrite must
        not. Both trees run it; the transcript records only the verdict on
        the CONTRACT (no traceback, an allowed exit code, `delivered`
        bubbles reaching the server, whatever `check(result)` demands), so
        the oracle's defect cannot fail the comparison while the rewrite
        breaking the contract still does. What the oracle really did goes
        to self.defects: reported, never compared. The step's own output is
        deliberately not in the transcript - after a defect the two trees'
        state differs, and everything that follows is compared on
        invariants only (see sc_hardening)."""
        args = [a if isinstance(a, bytes) else str(a) for a in args]
        sent0 = len(self.srv.sent)
        res = self._run(args, stdin, env, timeout)
        self.hostile_total += 1
        problems = []
        if "Traceback" in res.out or "Traceback" in res.err:
            problems.append("traceback")
        if res.rc not in rc:
            problems.append(f"rc={res.rc}")
        got = len(self.srv.sent) - sent0
        if delivered is not None and got != delivered:
            problems.append(f"delivered={got}")
        if check is not None:
            problems.extend(check(res) or [])
        if self.tree.tag == "oracle":
            if problems:
                self.defects.append((label, problems))
            problems = []   # the oracle is the baseline, not the subject
        self.log.append({"hostile": label, "contract": problems or "held"})
        return res

    def _check_uploads(self, wire):
        """For every getuploadurl in `wire`: what the CDN really received.
        The blob is decrypted with the key the client announced, so a
        wrong key, a bad pad or a torn upload shows up as a mismatch."""
        out = []
        for path, _auth, body in wire:
            if path != P_UPLOAD or not isinstance(body, (bytes, bytearray)):
                continue
            try:
                b = json.loads(body)
            except ValueError:
                continue
            blob = self.srv.blobs.get(b.get("filekey"))
            rec = {"announced_rawsize": b.get("rawsize"),
                   "announced_filesize": b.get("filesize"),
                   "announced_md5": b.get("rawfilemd5"),
                   "cdn_bytes": None if blob is None else len(blob)}
            if blob is not None:
                try:
                    plain = _aes_decrypt(blob, bytes.fromhex(b["aeskey"]))
                    rec["plain_sha256"] = hashlib.sha256(plain).hexdigest()
                    rec["plain_len"] = len(plain)
                    rec["plain_md5"] = hashlib.md5(plain).hexdigest()
                except Exception as e:
                    rec["decrypt_error"] = type(e).__name__
            out.append(rec)
        return out

    def note(self, label, value):
        self.log.append({"note": label, "value": self.norm.obj(value)})

    def server_view(self):
        """What the (deduping) server holds: the bubbles that were really
        delivered, plus how many sendmessage attempts it saw."""
        sent = []
        for rec in self.srv.sent:
            item = (rec.get("item_list") or [{}])[0]
            sent.append({"to": rec["to"], "ctx": rec["context_token"],
                         "client_id": rec["client_id"],
                         "type": item.get("type"),
                         "text_sha": _sha(rec["text"]) if rec["text"] is not None
                         else None,
                         "len": len(rec["text"] or ""),
                         "item_keys": sorted(item.keys())})
        self.note("server", {"delivered": sent,
                             "send_attempts": self.srv.send_attempts,
                             "typing": [(t[1], t[2]) for t in self.srv.typing]})

    # ---- snapshots
    def _describe(self, path):
        info = {"mode": oct(os.stat(path).st_mode & 0o777)}
        name = os.path.basename(path)
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError as e:
            return dict(info, error=type(e).__name__)
        try:
            txt = raw.decode("utf-8")
        except UnicodeDecodeError:
            return dict(info, sha256=hashlib.sha256(raw).hexdigest(),
                        size=len(raw))
        if name.endswith(".json"):
            try:
                return dict(info, json=self.norm.obj(json.loads(txt)))
            except ValueError:
                pass
        if name.endswith(".jsonl"):
            lines = []
            for ln in txt.split("\n"):
                if not ln:
                    continue
                try:
                    lines.append(self.norm.obj(json.loads(ln)))
                except ValueError:
                    lines.append({"unparsed": self.norm.text(ln)})
            return dict(info, lines=lines,
                        ends_with_newline=txt.endswith("\n") or not txt)
        if name.endswith((".md", ".log", ".txt", ".lock")) or "." not in name:
            return dict(info, text=[self.norm.text(ln)
                                    for ln in txt.split("\n")])
        return dict(info, sha256=hashlib.sha256(raw).hexdigest(),
                    size=len(raw))

    def _files(self):
        out = {}
        media = []
        for area, base in (("data", self.data), ("state", self.state)):
            for dirpath, _dirs, files in os.walk(base):
                for f in sorted(files):
                    full = os.path.join(dirpath, f)
                    rel = os.path.relpath(full, base).replace(os.sep, "/")
                    if any(p.search(rel) for p in INTERNAL + NEW_STATE):
                        continue
                    if rel.startswith("media/"):
                        # Names are random by design; the multiset of
                        # (content, size, mode) is the observable fact.
                        d = self._describe(full)
                        media.append(json.dumps(
                            {"x": self.norm.media(full), "m": d.get("mode")},
                            sort_keys=True))
                        continue
                    out[f"{area}/{rel}"] = self._describe(full)
        out["data/media/*"] = sorted(media)
        return out

    def ledger_view(self):
        if self.tree.has_ledger_dump:
            res = self._run(["ledger-dump"], None, None, 120)
            try:
                book = json.loads(res.out)
            except ValueError:
                return {"_unreadable": self.norm.text(res.out[:200]),
                        "rc": res.rc}
        else:
            path = os.path.join(self.data, "send_ledger.json")
            try:
                with open(path, encoding="utf-8") as f:
                    book = json.load(f)
            except FileNotFoundError:
                book = {}
            except ValueError:
                return {"_unreadable": "legacy json"}
        extra = {k: v for k, v in book.items() if k not in self.fixture_keys}
        base = {k: v for k, v in book.items() if k in self.fixture_keys}
        return {"count": len(book), "fixture_entries": len(base),
                "fixture_digest": hashlib.sha256(json.dumps(
                    self.norm.obj(base), sort_keys=True).encode()).hexdigest(),
                "new_entries": self.norm.obj(extra)}

    def quote_view(self):
        db = os.path.join(self.data, "quote_cache.db")
        legacy = os.path.join(self.data, "quote_cache.json")
        by_id, by_svr = {}, {}
        if self.tree.has_ledger_dump and os.path.exists(db):
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                for mid, ent in con.execute("SELECT mid, ent FROM by_id"):
                    by_id[mid] = json.loads(ent)
                by_svr = dict(con.execute("SELECT svr, mid FROM by_svr"))
            finally:
                con.close()
        elif os.path.exists(legacy):
            try:
                with open(legacy, encoding="utf-8") as f:
                    doc = json.load(f)
                by_id, by_svr = doc.get("by_id", {}), doc.get("by_svr", {})
            except (ValueError, AttributeError):
                return {"_unreadable": True}
        fixture_ids = {str(8_000_000_000_000 + i) for i in range(20000)}
        extra = {k: v for k, v in by_id.items() if k not in fixture_ids}
        base = {k: v for k, v in by_id.items() if k in fixture_ids}
        return {"count": len(by_id),
                "fixture_digest": hashlib.sha256(json.dumps(
                    self.norm.obj(base), sort_keys=True).encode()).hexdigest(),
                "fixture_entries": len(base),
                "new_entries": self.norm.obj(extra),
                "by_svr": self.norm.obj(by_svr)}

    def snap(self, label="final", ledger=True, quote=True, files=True):
        snap = {"files": self._files()} if files else {}
        if ledger:
            snap["ledger"] = self.ledger_view()
        if quote:
            snap["quote"] = self.quote_view()
        self.log.append({"snapshot": label, **snap})

    def close(self):
        self.srv.stop()
        shutil.rmtree(self.root, ignore_errors=True)


# --------------------------------------------------------------- scenarios
SCENARIOS = []


def scenario(name, **state):
    def deco(fn):
        SCENARIOS.append((name, state, fn))
        return fn
    return deco


def _png(n=3000, seed=1):
    import random
    rng = random.Random(seed)
    return b"\x89PNG\r\n\x1a\n" + bytes(rng.randrange(256) for _ in range(n))


def _blob(n, seed=2):
    import random
    return random.Random(seed).randbytes(n)


@scenario("text_sends")
def sc_text_sends(r):
    big = "长" * 3000 + "\nline2\n\ttab"
    r.cli("send", OWNER, "ctx-1", "你好，世界 🙂", "--key", "A1")
    r.cli("send", OWNER, "ctx-1", "你好，世界 🙂", "--key", "A1")
    r.cli("send", OWNER, "ctx-1", "different text", "--key", "A1")
    r.cli("send", "someone-else", "ctx-1", "你好，世界 🙂", "--key", "A1")
    r.cli("proactive", OWNER, "你好，世界 🙂", "--key", "A1")
    r.cli("send", OWNER, "ctx-1", "keyless")
    r.cli("send", OWNER, "ctx-1", "keyless")
    r.cli("send", OWNER, "", "empty ctx", "--key", "A2")
    r.cli("send", OWNER, "ctx-1", "", "--key", "A3")
    r.cli("send", OWNER, "ctx-1", "   \n ", "--key", "A4")
    r.cli("send", OWNER, "ctx-1", big, "--key", "A5")
    r.cli("send", OWNER, "ctx-1", "x" * 20000, "--key", "A6")
    r.cli("send", OWNER, "ctx-1", "-", "--key", "A7",
          stdin="stdin body\nline two\n")
    r.cli("send", OWNER, "ctx-1", "-", "--key", "A7",
          stdin="stdin body\nline two\n")
    r.cli("send", OWNER, "ctx-1", "text", "--key")
    r.cli("send", OWNER, "ctx-1")
    r.cli("send")
    r.cli("send", OWNER, "ctx-1", "k é/ü 键", "--key", "键 é/ü 1")
    r.cli("send", OWNER, "ctx-1", "ctrl\x01char\x07 bell", "--key", "A9")
    r.cli("send", OWNER, "ctx-1", "emoji 👨‍👩‍👧‍👦 zwj", "--key", "A10")
    r.cli("send", OWNER, "ctx-1", "k with spaces", "--key", "  spaced key  ")
    r.cli("send", OWNER, "ctx-1", "k empty", "--key", "")
    r.cli("send", OWNER, "ctx-1", "two keys", "--key", "A11", "--key", "A12")
    r.server_view()
    r.snap()


@scenario("send_failures")
def sc_send_failures(r):
    s = r.srv
    cases = [
        ("one 500 then ok", ["http500"]),
        ("two 500s", ["http500", "http500"]),
        ("accepted, receipt lost", ["drop_after"]),
        ("accepted, two receipts lost", ["drop_after", "drop_after"]),
        ("connection dropped twice", ["drop_before", "drop_before"]),
        ("application error", ["code:-5"]),
        ("silent drop (no message_id)", ["nomsgid"]),
        ("ret -2 stale signature", ["ret-2"]),
        ("ret -2 with message_id", ["ret-2+id"]),
    ]
    for i, (text, faults) in enumerate(cases):
        s.set_faults(P_SEND, *faults)
        key = f"B{i}"
        r.cli("send", OWNER, "ctx-1", text, "--key", key)
        s.set_faults(P_SEND)
        r.cli("send", OWNER, "ctx-1", text, "--key", key)
        r.cli("send", OWNER, "ctx-1", text, "--key", key)
    s.set_faults(P_SEND, "http500", "http500")
    r.cli("send", OWNER, "ctx-1", "keyless failing")
    s.set_faults(P_SEND)
    r.server_view()
    r.snap()


@scenario("token_expired_send")
def sc_token_expired_send(r):
    s = r.srv
    r.cli("send", OWNER, "ctx-1", "before", "--key", "T0")
    s.set_faults(P_SEND, "code:-14")
    r.cli("send", OWNER, "ctx-1", "token gone", "--key", "T1")
    r.cli("send", OWNER, "ctx-1", "token gone", "--key", "T1")
    r.cli("proactive", OWNER, "token gone", "--key", "T2")
    r.cli("typing", OWNER, "start")
    r.cli("health", "--offline")
    r.cli("poll")
    r.server_view()
    r.snap()


@scenario("proactive_typing")
def sc_proactive_typing(r):
    s = r.srv
    r.cli("proactive", OWNER, "主动消息", "--key", "C1")
    r.cli("proactive", OWNER, "主动消息", "--key", "C1")
    r.cli("proactive", OWNER, "-", stdin="from stdin\n多行\n")
    r.cli("proactive", "nobody", "no contact", "--key", "C2")
    for i, (text, fault) in enumerate((
            ("stale ctx", "ret-2"), ("ret -2 but id", "ret-2+id"),
            ("silent drop", "nomsgid"), ("app error", "code:-5"),
            ("one 500", "http500"), ("lost receipt", "drop_after"))):
        s.set_faults(P_SEND, fault)
        r.cli("proactive", OWNER, text, "--key", f"C3-{i}")
        s.set_faults(P_SEND)
        r.cli("proactive", OWNER, text, "--key", f"C3-{i}")
    r.cli("typing", OWNER, "start")
    r.cli("typing", OWNER, "stop")
    r.cli("typing", OWNER, "bogus")
    r.cli("typing", "nobody", "start")
    r.cli("typing", OWNER)
    s.set_faults(P_CONFIG, "http500")
    r.cli("typing", OWNER, "start")
    s.set_faults(P_CONFIG)
    r.cli("warm-typing")
    r.server_view()
    r.snap()


@scenario("poll_commit")
def sc_poll_commit(r):
    s = r.srv
    s.inject(OWNER, "第一条", message_id=5001)
    s.inject(OWNER, "第二条 🙂 emoji", message_id=5002)
    s.inject("stranger-9", "I am a stranger", message_id=5003)
    s.inject(OWNER, "dup of 5002 in one batch", message_id=5002)
    s.inject(OWNER, "no id here", extra={"message_id": None})
    s.inject(None, "no sender", message_id=5020)
    s.inject(OWNER, item_list=[], message_id=5004)
    s.inject(OWNER, item_list=[{"type": 9, "weird": 1}], message_id=5005)
    s.inject(OWNER, "neither user nor bot", message_type=3, message_id=5006)
    s.inject(OWNER, item_list=[
        {"type": 1, "text_item": {"text": "part one"}},
        {"type": 1, "text_item": {"text": "part two"}}], message_id=5007)
    s.inject(OWNER, item_list=[{"type": 3, "voice_item": {
        "text": "语音转写", "playtime": 2500,
        "media": {"aes_key": "x", "full_url": "http://127.0.0.1:9/none"}}}],
        message_id=5021)
    first = r.cli("poll").payload
    r.cli("poll")
    r.cli("commit", stdin=json.dumps(first["commit"]))
    r.cli("commit", stdin=json.dumps(first["commit"]))
    r.cli("poll")
    s.inject(OWNER, "redelivered 5001", message_id=5001)
    s.inject(OWNER, "fresh after", message_id=5008)
    second = r.cli("poll").payload
    r.cli("commit", stdin=json.dumps(second["commit"]))
    # quoting: a bot message, a user message, svr_id-only, selective, misses
    r.cli("send", OWNER, "ctx", "bot original text", "--key", "Q1")
    bot_mid = s.sent[-1]["message_id"]

    def q(text, ref, mid):
        s.inject(OWNER, item_list=[{"type": 1, "text_item": {"text": text},
                                    "ref_msg": ref}], message_id=mid)
    q("回复 bot", {"message_item": {"msg_id": bot_mid}, "title": "bot"}, 5010)
    q("回复用户第一条", {"message_item": {"msg_id": "5001"},
                    "svr_id": "svr-77", "title": "第一条"}, 5011)
    q("only svr id", {"svr_id": "svr-77"}, 5012)
    q("partial", {"message_item": {"msg_id": "5002"},
                  "partial_text": {"start": 3, "end": 9}}, 5013)
    q("unknown target", {"message_item": {"msg_id": "999999"}}, 5014)
    q("not a dict", "ref", 5015)
    q("empty ref", {}, 5016)
    q("unknown svr", {"svr_id": "nope"}, 5017)
    q("zero partial", {"message_item": {"msg_id": "5001"},
                       "partial_text": {"start": 0, "end": 0}}, 5018)
    third = r.cli("poll").payload
    r.cli("commit", stdin=json.dumps(third["commit"]))
    # delivery echo
    r.cli("send", OWNER, "ctx", "will be echoed", "--key", "Q2")
    mid2 = s.sent[-1]["message_id"]
    s.inject("bot", message_id=mid2, message_type=2,
             item_list=[{"type": 1, "text_item": {"text": "will be echoed"}}])
    r.cli("poll")
    # commit hygiene
    for body in ("not json", "[]", json.dumps({"ids": "abc", "cursor": "c9"}),
                 json.dumps({"ids": [1, 2], "cursor": 5}),
                 json.dumps({"ids": [], "cursor": None}),
                 json.dumps({"ids": ["a", "a", None, 7, {"x": 1}],
                             "cursor": "c-weird"}), ""):
        r.cli("commit", stdin=body)
    r.cli("poll")
    # transport and token faults
    for fault in ("http500", "drop_before", "code:-14"):
        s.set_faults(P_UPDATES, fault)
        r.cli("poll")
    r.cli("poll")
    r.server_view()
    r.snap()


@scenario("poll_owner_rules")
def sc_poll_owner_rules(r):
    s = r.srv
    # two accounts of one human, a stranger, and an approval later
    r.put("owner.json", {"owner_id": OWNER, "owner_ids": [OWNER, "owner-2"]})
    s.inject(OWNER, "from owner 1", message_id=6101)
    s.inject("owner-2", "from owner 2", message_id=6102)
    s.inject("stranger-1", "s1 first", message_id=6103)
    s.inject("stranger-1", "s1 second", message_id=6104)
    s.inject("stranger-2", "s2", message_id=6105)
    p = r.cli("poll").payload
    r.cli("commit", stdin=json.dumps(p["commit"]))
    r.cli("health", "--offline")
    # unbound deployment: no owner.json at all
    r.drop("owner.json")
    s.inject(OWNER, "nobody is bound", message_id=6106)
    p = r.cli("poll").payload
    r.cli("commit", stdin=json.dumps(p["commit"]))
    # damaged allowlist fails the round closed
    r.put("owner.json", "{not json")
    s.inject(OWNER, "damaged allowlist", message_id=6107)
    r.cli("poll")
    r.put("owner.json", {"owner_id": OWNER, "owner_ids": OWNER})
    r.cli("poll")
    r.put("owner.json", {"owner_id": OWNER})
    r.cli("poll")
    r.put("owner.json", {"owner_id": OWNER, "owner_ids": [OWNER]})
    p = r.cli("poll").payload
    r.cli("commit", stdin=json.dumps(p["commit"]))
    r.snap()


@scenario("inbound_media")
def sc_inbound_media(r):
    s = r.srv
    key = hashlib.md5(b"inbound").digest()
    b64 = base64.b64encode(key.hex().encode()).decode()
    raw_b64 = base64.b64encode(key).decode()

    def put(name, data):
        return s.put_blob(name, aes_encrypt(data, key))

    img = _png(5000, 3)
    pdf = b"%PDF-1.4\n" + _blob(70000, 4)
    vid = _blob(2 * 1024 * 1024 + 7, 5)
    big_enough = _blob(1 << 20, 6)
    items = [
        {"type": 2, "image_item": {"media": {"aes_key": b64, "full_url": put("img", img)}}},
        {"type": 4, "file_item": {"file_name": "报告 final.pdf",
         "media": {"aes_key": b64, "full_url": put("pdf", pdf)}}},
        {"type": 5, "video_item": {"media": {"aes_key": b64, "full_url": put("vid", vid)}}},
        {"type": 3, "voice_item": {"text": "转写", "playtime": 1234,
         "media": {"aes_key": b64, "full_url": put("voice", b"SILK" + _blob(900, 7))}}},
        {"type": 2, "image_item": {"media": {"aes_key": raw_b64, "full_url": put("img-rawkey", img)}}},
        {"type": 4, "file_item": {"file_name": "../../evil name?.txt",
         "media": {"aes_key": b64, "full_url": put("evil", b"payload" * 100)}}},
        {"type": 4, "file_item": {"file_name": "exactly-1MiB.bin",
         "media": {"aes_key": b64, "full_url": put("mib", big_enough)}}},
        {"type": 2, "image_item": {"media": {"aes_key": "!!not base64!!", "full_url": put("badkey", img)}}},
        {"type": 2, "image_item": {"media": {"aes_key": b64}}},
        {"type": 4, "file_item": {"file_name": "gone.bin",
         "media": {"aes_key": b64, "full_url": s.url + "/cdn/download?key=nope"}}},
        {"type": 4, "file_item": {"file_name": "huge.bin", "len": str(10 ** 12),
         "media": {"aes_key": b64, "rawsize": 10 ** 12, "full_url": put("huge", b"x" * 64)}}},
        {"type": 2, "image_item": {"media": {"aes_key": b64,
                                             "encrypt_query_param": "dl-img"}}},
        {"type": 2, "image_item": {"aeskey": key.hex(), "media": {"full_url": put("hexkey", img)}}},
        {"type": 2, "image_item": {"media": {"aes_key": b64, "full_url": put("wrongkey", img)}}},
    ]
    # an AES-valid blob under a different key decrypts to garbage padding
    s.blobs["wrongkey"] = aes_encrypt(img, hashlib.md5(b"other").digest())
    for i, item in enumerate(items):
        s.inject(OWNER, item_list=[item], message_id=7000 + i)
    p = r.cli("poll").payload
    r.cli("commit", stdin=json.dumps(p["commit"]))
    r.put("ilink-pending.json", {"msgs": p["msgs"]}, area="state")
    r.cli("fetch-media")
    r.snap("after-first-fetch")
    r.cli("fetch-media")
    # make every retry_wait entry due and fetch again
    path = os.path.join(r.state, "ilink-pending.json")
    with open(path, encoding="utf-8") as f:
        batch = json.load(f)
    for e in batch["msgs"]:
        if e.get("media_status") == "retry_wait":
            e["media_next_retry_at"] = 0
    r.put("ilink-pending.json", batch, area="state")
    r.cli("fetch-media")
    r.snap("after-retry")
    # a quote of an image now resolves its media path
    s.inject(OWNER, item_list=[{"type": 1, "text_item": {"text": "re: pic"},
                                "ref_msg": {"message_item": {"msg_id": "7000"}}}],
             message_id=7100)
    r.cli("poll")
    r.cli("prune-media", "--dry-run")
    r.cli("prune-media", "--max-age-days", "0", "--dry-run")
    r.cli("prune-media", "--max-total-mb", "0", "--dry-run")
    r.snap()


@scenario("outbound_media")
def sc_outbound_media(r):
    w = r.write_work
    files = {
        "pic.png": _png(3000, 11),
        "pic.jpg": b"\xff\xd8\xff\xe0" + _blob(2000, 12),
        "pic.gif": b"GIF89a" + _blob(500, 13),
        "pic.webp": b"RIFF\x10\x00\x00\x00WEBPVP8 " + _blob(300, 14),
        "fake.jpg": b"this is not an image at all",
        "doc.pdf": b"%PDF-1.7\n" + _blob(100_000, 15),
        "empty.txt": b"",
        "one.bin": b"x",
        "fifteen.bin": _blob(15, 16),
        "sixteen.bin": _blob(16, 17),
        "seventeen.bin": _blob(17, 18),
        "blk.bin": _blob(4097, 19),
        "名前 ファイル.txt": "内容".encode() * 50,
        "clip.mp4": b"\x00\x00\x00\x18ftypmp42" + _blob(50_000, 20),
        "big.bin": _blob(3 * 1024 * 1024 + 5, 21),
        "edge.bin": _blob((1 << 20) - 1, 22),
        "edge2.bin": _blob(1 << 20, 23),
    }
    paths = {n: w(n, d) for n, d in files.items()}
    for n in ("pic.png", "pic.jpg", "pic.gif", "pic.webp", "fake.jpg",
              "empty.txt"):
        r.cli("send-image", OWNER, "ctx-1", paths[n], "--key", f"I-{n}")
    for n in ("doc.pdf", "empty.txt", "one.bin", "fifteen.bin", "sixteen.bin",
              "seventeen.bin", "blk.bin", "名前 ファイル.txt", "big.bin",
              "edge.bin", "edge2.bin"):
        r.cli("send-file", OWNER, "ctx-1", paths[n], "--key", f"F-{n}")
    r.cli("send-video", OWNER, "ctx-1", paths["clip.mp4"], "--key", "V1")
    r.cli("send-file", OWNER, "ctx-1", paths["doc.pdf"], "--key", "F-doc.pdf")
    r.cli("send-file", OWNER, "ctx-1", paths["one.bin"], "--key", "F-doc.pdf")
    r.cli("send-file", OWNER, "ctx-1", paths["doc.pdf"])
    r.cli("send-file", OWNER, "ctx-1", os.path.join(r.work, "missing.bin"),
          "--key", "F-missing")
    r.cli("send-file", OWNER, "ctx-1", r.work, "--key", "F-dir")
    r.cli("send-voice", OWNER, "ctx-1", paths["doc.pdf"], "1000")
    r.cli("send-voice", OWNER, "ctx-1", paths["doc.pdf"], "x")
    r.cli("proactive-voice", OWNER, paths["doc.pdf"])
    r.cli("proactive-image", OWNER, paths["pic.png"], "--key", "PI1")
    r.cli("proactive-file", OWNER, paths["doc.pdf"], "--key", "PF1")
    r.cli("proactive-video", OWNER, paths["clip.mp4"], "--key", "PV1")
    r.cli("proactive-file", "nobody", paths["doc.pdf"], "--key", "PF2")
    r.cli("send-file", OWNER, "ctx-1")
    r.cli("send-file", OWNER, "ctx-1", paths["doc.pdf"], "--key")
    # transport faults around uploads
    s = r.srv
    s.set_faults(P_UPLOAD, "http500")
    r.cli("send-file", OWNER, "ctx-1", paths["doc.pdf"], "--key", "UF1")
    s.set_faults(P_UPLOAD, "http500", "http500")
    r.cli("send-file", OWNER, "ctx-1", paths["doc.pdf"], "--key", "UF2")
    s.set_faults(P_UPLOAD, "code:-14")
    r.cli("send-file", OWNER, "ctx-1", paths["doc.pdf"], "--key", "UF3")
    s.set_faults(P_UPLOAD)
    s.set_faults(P_SEND, "drop_after")
    r.cli("send-file", OWNER, "ctx-1", paths["doc.pdf"], "--key", "UF4")
    s.set_faults(P_SEND)
    r.cli("send-file", OWNER, "ctx-1", paths["doc.pdf"], "--key", "UF4")
    r.server_view()
    r.snap()


def _month(offset=0):
    t = time.localtime()
    y, m = t.tm_year, t.tm_mon + offset
    while m < 1:
        y, m = y - 1, m + 12
    while m > 12:
        y, m = y + 1, m - 12
    return f"{y:04d}-{m:02d}"


@scenario("chatlog_stats")
def sc_chatlog_stats(r):
    cur, old1, old2 = _month(), "2001-03", "2001-04"
    r.cli("rotate-chatlog")
    r.cli("append-chatlog", stdin="[%s-05 10:00] owner: hello\n[%s-05 10:01] bot: hi\n" % (old1, old1))
    r.cli("append-chatlog", stdin="no trailing newline")
    r.cli("append-chatlog", stdin="")
    r.cli("append-chatlog", stdin="\n")
    r.cli("append-chatlog", stdin="多行\n中文\r\nCRLF line\n\n\nlast\n")
    r.cli("append-chatlog", stdin="[%s-06 09:00] owner: second month\n" % old2)
    r.cli("append-chatlog", stdin="[%s-07 09:00] owner: this month\nundated line\n" % cur)
    r.cli("append-chatlog", stdin="[%s-05 10:00] owner: hello\n" % old1)
    r.cli("rotate-chatlog")
    r.cli("rotate-chatlog")
    # trim past the cap
    r.cli("append-chatlog", stdin="".join(
        "[%s-08 12:00] line %d\n" % (cur, i) for i in range(5200)))
    r.cli("append-chatlog", stdin="after trim\n")
    r.cli("stats")
    r.snap()


@scenario("maintenance")
def sc_maintenance(r):
    r.cli("send", OWNER, "ctx-1", "seed", "--key", "M0")
    r.cli("health", "--offline")
    r.cli("health")
    r.cli("preflight")
    r.cli("smoke-test", "--no-send")
    r.cli("watchdog")
    r.cli("watchdog", "--max-age-mins", "x")
    r.cli("stats")
    r.cli("subscribe", OWNER)
    r.cli("subscribe", OWNER)
    r.cli("unsubscribe", OWNER)
    r.cli("unsubscribe", OWNER)
    r.cli("subscribe")
    r.put("subscribe_ask.json", {"at": int(time.time())})
    r.cli("subscribe", OWNER)
    r.cli("update-offer-check", OWNER)
    r.put("update_offer.json", {"tag": "v9.9.9", "owners": [OWNER],
                                "at": int(time.time())})
    r.cli("update-offer-check", OWNER)
    r.cli("update-offer-check", "stranger")
    r.cli("update-offer-check")
    r.put("update_offer.json", {"tag": "v9.9.9", "owners": [OWNER],
                                "at": int(time.time()) - 3 * 86400})
    r.cli("update-offer-check", OWNER)
    r.put("update_offer.json", "garbage")
    r.cli("update-offer-check", OWNER)
    r.cli("prune-media")
    r.cli("prune-media", "--max-age-days", "-1")
    r.cli("prune-media", "--max-total-mb", "x")
    r.cli("version-check")
    r.cli("bind", "x")
    r.cli("login")
    r.cli("update-to")
    r.cli("rollback")
    r.cli("bogus")
    r.cli()
    r.snap()


@scenario("daemon_once")
def sc_daemon_once(r):
    s = r.srv
    key = hashlib.md5(b"daemon").digest()
    b64 = base64.b64encode(key.hex().encode()).decode()
    url = s.put_blob("dimg", aes_encrypt(_png(2000, 31), key))
    s.inject(OWNER, "daemon msg 1", message_id=8001)
    s.inject("stranger-1", "no", message_id=8002)
    s.inject(OWNER, item_list=[{"type": 2, "image_item": {
        "media": {"aes_key": b64, "full_url": url}}}], message_id=8003)
    r.cli("daemon", "--once", "--state-dir", r.state, unordered_wire=True)
    r.snap("after-once")
    s.inject(OWNER, "daemon msg 2", message_id=8004)
    r.cli("daemon", "--once", "--state-dir", r.state, unordered_wire=True)
    r.cli("daemon", "--once", "--state-dir", r.state, unordered_wire=True)
    r.cli("health", "--offline")
    r.server_view()
    r.snap()


def _h(text):
    return _sha(text)


@scenario("ledger_ladder")
def sc_ledger_ladder(r):
    now = int(time.time())
    cid = lambda c: "muse-wechat-" + c * 32  # noqa: E731
    base = lambda **kw: dict({"to": OWNER, "kind": "text"}, **kw)  # noqa: E731
    book = {
        "k-sent-fresh": base(client_id=cid("a"), at=now - 86400, status="sent",
                             result="ok", text_hash=_h("fresh")),
        "k-sent-old": base(client_id=cid("b"), at=now - 31 * 86400,
                           status="sent", result="ok", text_hash=_h("old")),
        "k-intent-fresh": base(client_id=cid("c"), at=now - 3600,
                               status="intent", text_hash=_h("intent")),
        "k-intent-8d": base(client_id=cid("d"), at=now - 8 * 86400,
                            status="intent", text_hash=_h("intent8")),
        "k-unknown-fresh": base(client_id=cid("e"), at=now - 86400,
                                status="unknown", first_sent_at=now - 90000,
                                text_hash=_h("unk")),
        "k-unknown-old": base(client_id=cid("f"), at=now - 31 * 86400,
                              status="unknown", text_hash=_h("unkold")),
        "k-legacy-ok": {"client_id": cid("1"), "at": now - 100,
                        "result": "ok"},
        "k-weird-status": base(client_id=cid("2"), at=now - 100,
                               status="frobnicated"),
        "k-not-dict": "garbage",
        "k-no-client": {"status": "sent", "at": now},
        "k-prebinding": {"client_id": cid("3"), "at": now - 50,
                         "status": "sent", "result": "ok"},
        "k-other-recipient": base(client_id=cid("4"), at=now - 50,
                                  status="sent", result="ok",
                                  text_hash=_h("who")),
        "k-expired-pruned-1": base(client_id=cid("5"), at=now - 40 * 86400,
                                   status="sent", result="ok"),
        "k-expired-pruned-2": base(client_id=cid("6"), at=now - 40 * 86400,
                                   status="unknown"),
    }
    r.put("send_ledger.json", book)
    steps = [("k-sent-fresh", "fresh", OWNER), ("k-sent-fresh", "other", OWNER),
             ("k-sent-old", "old", OWNER), ("k-intent-fresh", "intent", OWNER),
             ("k-intent-8d", "intent8", OWNER),
             ("k-unknown-fresh", "unk", OWNER),
             ("k-unknown-old", "unkold", OWNER),
             ("k-legacy-ok", "anything", OWNER),
             ("k-weird-status", "whatever", OWNER),
             ("k-not-dict", "malformed", OWNER),
             ("k-no-client", "noclient", OWNER),
             ("k-prebinding", "free text", OWNER),
             ("k-prebinding", "different free text", "someone-else"),
             ("k-other-recipient", "who", "someone-else"),
             ("k-never-seen", "brand new", OWNER)]
    for key, text, to in steps:
        r.cli("send", to, "ctx-1", text, "--key", key)
    for key, text, to in steps[:6]:               # second pass: now settled
        r.cli("send", to, "ctx-1", text, "--key", key)
    r.cli("send-file", OWNER, "ctx-1", r.write_work("f.bin", b"abc"),
          "--key", "k-sent-fresh")
    r.cli("proactive", OWNER, "fresh", "--key", "k-sent-fresh")
    r.server_view()
    r.snap()


@scenario("warm_state", ledger=15000, quote=10000, seen=2000, audit=1000,
          delivery_pending=100, contacts=3)
def sc_warm_state(r):
    s = r.srv
    # keyed sends of fixture keys: same-text hash differs -> mismatch;
    # an unseen key -> send; a repeat -> already sent
    r.cli("send", OWNER, "ctx-1", "text that does not match", "--key", "7000000000005")
    r.cli("send", OWNER, "ctx-1", "fresh 1", "--key", "W1")
    r.cli("send", OWNER, "ctx-1", "fresh 1", "--key", "W1")
    for i in range(12):
        r.cli("send", OWNER, "ctx-1", f"bulk {i}", "--key", f"WB{i}")
    # quotes against fixture cache entries and cap-pruning on write
    for i, mid in enumerate((8000000000000, 8000000000001, 8000000000007)):
        s.inject(OWNER, item_list=[{"type": 1, "text_item": {"text": f"re {i}"},
                                    "ref_msg": {"message_item": {"msg_id": str(mid)}}}],
                 message_id=9100 + i)
    for i in range(30):
        s.inject(OWNER, f"cap pusher {i}", message_id=9200 + i)
    p = r.cli("poll").payload
    r.cli("commit", stdin=json.dumps(p["commit"]))
    # a batch bigger than the seen cap's headroom
    s.inject_many(60, text_fmt="seen pusher {i}")
    p = r.cli("poll").payload
    r.cli("commit", stdin=json.dumps(p["commit"]))
    r.cli("health", "--offline")
    r.server_view()
    r.snap()


@scenario("prune_caps", ledger=0, quote=9990, seen=1990, audit=995,
          delivery_pending=195, contacts=2)
def sc_prune_caps(r):
    now = int(time.time())
    # An old, never-echoed tail in delivery_pending (flagged no_echo by
    # the first poll), then 190 entries that stay pending for the whole
    # run. The 14 sends below add entries stamped with the clock of the
    # moment, and the cap then evicts the four OLDEST. Those must be four
    # of the 190, whatever the clock does: the guest clock of the box this
    # runs on is stepped by seconds now and then (scenario durations of
    # minus eight seconds have been seen), and a stamp that went backwards
    # between two sends used to change which of the sends' own entries was
    # the oldest - a difference between two identical trees. So the 190 are
    # stamped 60 s back, distinct (their order never depends on a tie), far
    # older than anything a send writes yet well inside the 120 s echo
    # timeout, so none of them is flagged no_echo during the run.
    pend = {f"srv-{i}": {"to": OWNER, "client_id": "muse-wechat-%032x" % i,
                         "at": now - 5000 + i, "kind": "text"}
            for i in range(10)}
    pend.update({f"srv-fresh-{i}": {"to": OWNER,
                                    "client_id": "muse-wechat-%032x" % (i + 99),
                                    "at": now - 60 + i, "kind": "text"}
                 for i in range(190)})
    r.put("delivery_pending.json", pend)
    # quote entries beyond the TTL must go on the next write
    q = json.load(open(os.path.join(r.data, "quote_cache.json"), encoding="utf-8"))
    for i in range(5):
        q["by_id"][f"old-{i}"] = {"text": "stale", "kind": "text",
                                  "from": "user", "at": now - 40 * 86400 - i}
    r.put("quote_cache.json", q)
    s = r.srv
    for i in range(25):
        s.inject(OWNER, f"pusher {i}", message_id=9300 + i)
    p = r.cli("poll").payload
    r.cli("commit", stdin=json.dumps(p["commit"]))
    for i in range(14):
        r.cli("send", OWNER, "ctx-1", f"audit pusher {i}", "--key", f"PC{i}")
    r.cli("poll")
    r.server_view()
    r.snap()


@scenario("hostile_args")
def sc_hostile_args(r):
    """Odd keys, ids and sizes, and bytes a POSIX argv may carry although
    UTF-8 forbids them, in the places where the original release copes: it
    must come out the same, byte for byte, in what it prints, sends and
    stores (the cases where the original crashes are sc_hardening)."""
    r.cli("send", OWNER, "ctx-1", "text", "--key", b"k\xff")
    r.cli("send", OWNER, b"ctx\xff", "text", "--key", "H4")
    r.cli("send", OWNER, "ctx-1", "-", "--key", "H7", stdin=b"a\x00b")
    r.cli("send", OWNER, "ctx-1", "-", "--key", "H8", stdin="x" * 3_000_000)
    r.cli("send", OWNER, "ctx-1", "line1\r\nline2\rline3\n", "--key", "H9")
    r.cli("send", OWNER, "ctx-1", "long key", "--key", "k" * 10000)
    r.cli("send", OWNER, "ctx-1", "nl key", "--key", "a\nb")
    r.cli("send", OWNER, "ctx-1", "sql", "--key", "x'); DROP TABLE ledger; --")
    r.cli("send", OWNER, "ctx-1", "traversal", "--key", "../../etc/passwd")
    r.cli("send", OWNER, "ctx-1", "rtl", "--key", "\u202eevil")
    r.cli("send", OWNER, "ctx-1", "dashes", "--key", "--key")
    r.cli("send", "x'--", "ctx-1", "quote recipient", "--key", "H10")
    r.cli("append-chatlog", stdin=b"\xef\xbb\xbfBOM line\n")
    r.cli("append-chatlog", stdin=b"\x00nul\n")
    r.cli("commit", stdin=b"\xff\xfe not json")
    r.cli("commit", stdin='{"ids": ["\\ud800", "ok"], "cursor": "c1"}')
    r.cli("commit", stdin='{"ids": ["x"], "cursor": "c\\u0000nul"}')
    r.cli("update-offer-check", b"owner\xff")
    r.cli("typing", b"owner\xff", "start")
    r.cli("health", "--offline")
    r.server_view()
    r.snap()


def _push_raw(srv, raw):
    """Queue `raw` as a message exactly as given - not even an object."""
    with srv.cond:
        srv.seq += 1
        srv.inbox.append((srv.seq, raw))
        srv.cond.notify_all()


@scenario("hostile_inbound")
def sc_hostile_inbound(r):
    """What a misbehaving server or sender can put in a message, in the
    cases where the original release copes: the round, the payload, what is
    committed and cached must match exactly. (A message that breaks poll is
    redelivered forever - the cursor never moves past it - which is why the
    cases where the original does break are in sc_hardening.)"""
    s = r.srv

    def round_(label):
        r.note("case", label)
        p = r.cli("poll").payload
        if p:
            r.cli("commit", stdin=json.dumps(p["commit"]))
        else:
            r.cli("commit", stdin=json.dumps({"cursor": f"c{s.seq}", "ids": []}))

    def one(label, **kw):
        s.inject(OWNER, **kw)
        round_(label)

    one("nul", text="NUL \u0000 inside", message_id=9002)
    one("600KB text", text="é" * 300_000, message_id=9003)
    one("message_id string", text="sid", message_id="abc-123")
    one("message_id float", text="fid", message_id=12.5)
    one("message_id bool", text="bid", message_id=True)
    one("message_id list", text="lid", message_id=[1, 2])
    one("message_id huge", text="hid", message_id=10 ** 40)
    one("message_id zero", text="zid", message_id=0)
    one("ctx int", text="ctx", extra={"context_token": 123})
    one("ctx none", text="ctx", extra={"context_token": None})
    one("ctx empty", text="ctx", extra={"context_token": ""})
    one("type string", item_list=[{"type": "1", "text_item": {"text": "t"}}], message_id=9015)
    one("type huge", item_list=[{"type": 10 ** 20}], message_id=9016)
    one("type None", item_list=[{"type": None, "text_item": {"text": "t"}}], message_id=9017)
    one("message_type None", text="mt", message_type=None, message_id=9018)
    one("message_type string", text="mt", message_type="1", message_id=9019)
    nested = {}
    cur = nested
    for _ in range(150):
        cur["message_item"] = {"x": {}}
        cur = cur["message_item"]["x"]
    one("deep ref_msg", item_list=[{"type": 1, "text_item": {"text": "x"}, "ref_msg": nested}], message_id=9020)
    one("ref_msg msg_id int", item_list=[{"type": 1, "text_item": {"text": "x"}, "ref_msg": {"message_item": {"msg_id": 5}}}], message_id=9021)
    one("title not str", item_list=[{"type": 1, "text_item": {"text": "x"}, "ref_msg": {"title": {"a": 1}}}], message_id=9024)
    _push_raw(s, {})
    round_("raw empty dict")
    one("recovered", text="the channel still works", message_id=9099)
    # descriptors a fetch must survive
    key = hashlib.md5(b"hostile").digest()
    b64 = base64.b64encode(key.hex().encode()).decode()
    bad = [
        {"type": 2, "image_item": None},
        {"type": 2, "image_item": {"media": {"aes_key": 5, "full_url": "x"}}},
        {"type": 2, "image_item": {"media": {"aes_key": b64, "full_url": 5}}},
        {"type": 2, "image_item": {"media": {"aes_key": b64, "full_url": "file:///etc/passwd"}}},
        {"type": 2, "image_item": {"media": {"aes_key": b64, "full_url": "http://169.254.169.254/latest"}}},
        {"type": 4, "file_item": {"file_name": "x" * 400 + ".txt", "media": {"aes_key": b64, "full_url": s.put_blob("long", aes_encrypt(b"abc", key))}}},
        {"type": 4, "file_item": {"file_name": "..", "media": {"aes_key": b64, "full_url": s.put_blob("dots", aes_encrypt(b"abc", key))}}},
        {"type": 4, "file_item": {"file_name": "a/b\\c:d*e.txt", "media": {"aes_key": b64, "full_url": s.put_blob("chars", aes_encrypt(b"abc", key))}}},
    ]
    for i, item in enumerate(bad):
        s.inject(OWNER, item_list=[item], message_id=9200 + i)
    p = r.cli("poll").payload
    if p:
        r.cli("commit", stdin=json.dumps(p["commit"]))
        r.put("ilink-pending.json", {"msgs": p["msgs"]}, area="state")
        r.cli("fetch-media")
    r.server_view()
    r.snap()


@scenario("hardening")
def sc_hardening(r):
    """Inputs on which the ORIGINAL release crashes, wedges the channel or
    blames the wrong thing. Each is a hostile() step: the rewrite must keep
    its contract - no traceback, a clean refusal or a normal result, the
    cursor moves past a bad message, nothing is sent that must not be -
    while the original's failures are only reported (as the defects they
    were). What happens AFTER the hostile steps is compared as usual: the
    channel must be exactly as usable as if nothing had happened."""
    s = r.srv
    ok = lambda marker: (lambda res: [] if marker in res.out
                         else [f"no {marker}"])

    # ---- text that is not UTF-8 never reaches the wire or the ledger
    refused = ok("SEND_TEXT_INVALID")
    r.hostile("send: argv text not UTF-8", "send", OWNER, "ctx-1",
              b"bad\xffbytes", "--key", "HD1", rc=(1,), delivered=0,
              check=refused)
    r.hostile("send: stdin text not UTF-8", "send", OWNER, "ctx-1", "-",
              "--key", "HD2", stdin=b"bad\xffstdin", rc=(1,), delivered=0,
              check=refused)
    r.hostile("proactive: stdin text not UTF-8", "proactive", OWNER, "-",
              "--key", "HD3", stdin=b"bad\xffstdin", rc=(1,), delivered=0,
              check=refused)
    # a refusal leaves nothing behind: the same key is still free
    r.cli("send", OWNER, "ctx-1", "valid after refusal", "--key", "HD1")

    # ---- a chatlog byte that is not UTF-8 is kept, not fatal
    def chatlog(name="chatlog.md"):
        with open(os.path.join(r.data, name), "rb") as f:
            return f.read()

    stray = b"stray \xff byte\nsecond line\n"
    r.hostile("append-chatlog: stray byte", "append-chatlog", stdin=stray,
              check=lambda res: [] if "APPEND_OK:2" in res.out
              and chatlog().endswith(stray) else ["bytes not kept"])
    r.hostile("stats with a stray byte", "stats",
              check=ok("STATS chatlog today"))
    month = time.strftime("%Y-%m")
    old = b"[2020-01-02 10:00:00] old \xff line\n"
    new = f"[{month}-02 10:00:00] current ".encode() + b"\xff line\n"
    r.put("chatlog.md", old + new)
    r.hostile("rotate-chatlog: stray bytes", "rotate-chatlog",
              check=lambda res: [] if "ROTATE_OK" in res.out
              and chatlog() == new and chatlog("chatlog-2020-01.md") == old
              else ["bytes not carried through"])

    # ---- an id that is not UTF-8
    def audited(res):
        """The send went out AND its audit row names the recipient."""
        try:
            with open(os.path.join(r.data, "send_audit.jsonl"), "rb") as f:
                rows = [json.loads(ln) for ln in
                        f.read().decode("utf-8").splitlines() if ln.strip()]
        except (OSError, ValueError):
            rows = []
        if any("\udcff" in str(row.get("to")) and row.get("result") == "ok"
               for row in rows):
            return [] if "SEND_OK" in res.out else ["no SEND_OK"]
        return ["send not audited"]

    r.hostile("send: recipient id not UTF-8", "send", b"owner\xff", "ctx-1",
              "to an odd id", "--key", "HD4", delivered=1, check=audited)
    r.hostile("subscribe: id not UTF-8", "subscribe", b"owner\xff",
              check=ok("SUBSCRIBED:"))
    r.hostile("unsubscribe: id not UTF-8", "unsubscribe", b"owner\xff",
              check=ok("UNSUBSCRIBED:"))

    # ---- inbound messages that would wedge poll: the cursor must move past
    def advanced(res):
        p = res.payload
        if not isinstance(p, dict) or not isinstance(p.get("commit"), dict):
            return ["poll gave no payload"]
        return ([] if p["commit"].get("cursor") == f"c{s.seq}"
                else ["cursor not past the message"])

    def bad_round(label, push):
        push()
        res = r.hostile(f"poll: {label}", "poll", check=advanced)
        # The rewrite hands back a commit block. The original wedged, so
        # for it the operator's escape hatch is used (commit past the
        # message); either way the cursor lands in the same place.
        p = res.payload if isinstance(res.payload, dict) else {}
        block = p.get("commit") or {"cursor": f"c{s.seq}", "ids": []}
        r.hostile(f"commit: {label}", "commit", stdin=json.dumps(block),
                  check=ok("COMMIT_OK"))

    def msg(label, **kw):
        bad_round(label, lambda: s.inject(OWNER, **kw))

    msg("lone surrogate text", text="lone \ud800 surrogate", message_id=9001)
    msg("item_list string", item_list="notalist", message_id=9010)
    msg("item_list object", item_list={"type": 1}, message_id=9011)
    msg("items not objects", message_id=9012, item_list=[
        "str", 5, None,
        {"type": 1, "text_item": {"text": "ok in a mixed list"}}])
    msg("text_item not object", item_list=[{"type": 1, "text_item": "oops"}],
        message_id=9013)
    msg("text not a string", message_id=9014,
        item_list=[{"type": 1, "text_item": {"text": 12345}}])
    msg("type is a list", message_id=9015,
        item_list=[{"type": [1], "text_item": {"text": "t"}}])
    msg("type is an object", message_id=9016,
        item_list=[{"type": {"a": 1}, "text_item": {"text": "t"}}])
    msg("ref_msg partial_text junk", message_id=9022, item_list=[
        {"type": 1, "text_item": {"text": "x"},
         "ref_msg": {"message_item": {"msg_id": "1"}, "partial_text": "junk"}}])
    msg("ref_msg message_item junk", message_id=9023, item_list=[
        {"type": 1, "text_item": {"text": "x"},
         "ref_msg": {"message_item": "junk"}}])
    for label, raw in (("raw null", None), ("raw string", "just a string"),
                       ("raw number", 5), ("raw list", [1, 2])):
        bad_round(label, lambda raw=raw: _push_raw(s, raw))
    key = hashlib.md5(b"hostile").digest()
    b64 = base64.b64encode(key.hex().encode()).decode()
    msg("file name with a lone surrogate", message_id=9250, item_list=[
        {"type": 4, "file_item": {
            "file_name": "\ud800.txt",
            "media": {"aes_key": b64, "full_url": s.put_blob(
                "surr", aes_encrypt(b"abc", key))}}}])

    # ---- media descriptors of the wrong shape: poll copes (it always
    # did); fetch-media must say what is wrong in plain words - never leak
    # a Python error text - and must download what is downloadable
    pending = os.path.join(r.state, "ilink-pending.json")

    def entries():
        try:
            with open(pending, encoding="utf-8") as f:
                return {str(m.get("message_id")): m
                        for m in json.load(f).get("msgs", [])}
        except (OSError, ValueError):
            return {}

    def media_ok(res):
        got = entries()
        problems = []
        for mid in ("9301", "9302"):
            e = got.get(mid, {})
            err = str(e.get("media_error", ""))
            if e.get("media_status") == "ready":
                problems.append(f"{mid} claims ready")
            if "attribute" in err or "iterable" in err or "Error" in err:
                problems.append(f"{mid} leaks a Python error: {err}")
        if got.get("9303", {}).get("media_status") != "ready":
            problems.append("a numeric file name was not downloaded")
        return problems

    s.inject(OWNER, message_id=9301, item_list=[
        {"type": 2, "image_item": "str"}])
    s.inject(OWNER, message_id=9302, item_list=[
        {"type": 2, "image_item": {"media": "str"}}])
    s.inject(OWNER, message_id=9303, item_list=[
        {"type": 4, "file_item": {"file_name": 5, "media": {
            "aes_key": b64, "full_url": s.put_blob(
                "fn5", aes_encrypt(b"abc", key))}}}])
    res = r.hostile("poll: odd media descriptors", "poll", check=advanced)
    p = res.payload if isinstance(res.payload, dict) else {}
    r.hostile("commit: odd media descriptors", "commit",
              stdin=json.dumps(p.get("commit") or {"cursor": f"c{s.seq}",
                                                   "ids": []}),
              check=ok("COMMIT_OK"))
    r.put("ilink-pending.json", {"msgs": p.get("msgs", [])}, area="state")
    r.hostile("fetch-media: odd media descriptors", "fetch-media",
              check=media_ok)

    # ---- a getupdates reply of the wrong shape is an error, not a crash
    def sane(res):
        if res.rc == 0:
            cur = (res.payload or {}).get("commit", {}).get("cursor")
            return [] if isinstance(cur, str) else ["cursor is not text"]
        return []

    for label, body in (("null", "null"), ("a list", "[1, 2]"),
                        ("a string", '"oops"'), ("a number", "5"),
                        ("not JSON", "<html>502</html>"), ("empty", ""),
                        ("msgs a string", '{"code":0,"msgs":"oops"}'),
                        ("msgs an object", '{"code":0,"msgs":{"a":1}}'),
                        ("cursor a number",
                         '{"code":0,"msgs":[],"get_updates_buf":5}'),
                        ("cursor a list",
                         '{"code":0,"msgs":[],"get_updates_buf":["c9"]}'),
                        ("code a string", '{"code":"0","msgs":[]}')):
        s.set_faults(P_UPDATES, "raw:" + body)
        r.hostile(f"poll: reply is {label}", "poll", rc=(0, 1), check=sane)

    # ---- afterwards the channel is as usable as ever: this part is
    # compared exactly
    r.note("after the hostile steps", "channel check")
    s.inject(OWNER, text="the channel still works", message_id=9099)
    p = r.cli("poll").payload
    r.cli("commit", stdin=json.dumps(p["commit"]))
    ctx = p["msgs"][0]["context_token"]
    r.cli("send", OWNER, ctx, "and replies still go out", "--key", "9099")
    r.server_view()
    r.snap(files=False, quote=False)


@scenario("corrupt_state")
def sc_corrupt_state(r):
    s = r.srv

    def fresh(**kw):
        r.reset(**kw)

    def send(key="Z1"):
        r.cli("send", OWNER, "ctx-1", "probe", "--key", key)

    # ledger damage
    for label, content in (("garbage", "{not json"), ("list", "[]"),
                           ("string", '"str"'), ("null", "null"),
                           ("entry-not-dict", '{"k": "oops"}'),
                           ("empty", "")):
        fresh()
        r.note("case", f"ledger {label}")
        r.put("send_ledger.json", content)
        send(); send()
        r.cli("health", "--offline")
    # session damage
    for label, content in (("missing", None), ("empty", ""),
                           ("garbage", "{x"), ("no-token", {"cursor": "c1"}),
                           ("empty-token", {"bot_token": "", "cursor": "c1"}),
                           ("token-wrong", {"bot_token": "nope", "cursor": "c1"}),
                           ("list", "[1]")):
        fresh()
        r.note("case", f"session {label}")
        if content is None:
            r.drop("session.json")
        else:
            r.put("session.json", content)
        s.inject(OWNER, "x", message_id=5555)
        r.cli("poll")
        send()
        r.cli("proactive", OWNER, "p", "--key", "Z2")
        r.cli("commit", stdin=json.dumps({"ids": ["1"], "cursor": "c7"}))
        r.cli("typing", OWNER, "start")
        r.cli("health", "--offline")
    # seen / contacts / quote cache / delivery / audit damage
    for fname, content in (("seen_ids.json", "{x"), ("seen_ids.json", '{"a":1}'),
                           ("seen_ids.json", "[1, 2, 3]"),
                           ("contacts.json", "{x"), ("contacts.json", "[]"),
                           ("quote_cache.json", "{x"),
                           ("quote_cache.json", '{"by_id": []}'),
                           ("quote_cache.json", "[]"),
                           ("delivery_pending.json", "{x"),
                           ("delivery_pending.json", "[]"),
                           ("send_audit.jsonl", "garbage\n{\"ts\": 1}\n{partial"),
                           ("token_stale.json", "{x")):
        fresh()
        r.note("case", f"{fname} <- {content[:20]!r}")
        r.put(fname, content)
        s.inject(OWNER, item_list=[{"type": 1, "text_item": {"text": "q"},
                                    "ref_msg": {"message_item": {"msg_id": "1"}}}],
                 message_id=5600)
        p = r.cli("poll").payload
        if p:
            r.cli("commit", stdin=json.dumps(p["commit"]))
        send("Z3")
        r.cli("prune-media", "--dry-run")
        r.cli("health", "--offline")
        r.cli("stats")
    # a pending batch the worker will read
    for label, content in (("garbage", "{x"), ("not-batch", "[]"),
                           ("empty", "")):
        fresh()
        r.note("case", f"pending batch {label}")
        r.put("ilink-pending.json", content, area="state")
        r.cli("fetch-media")
        r.cli("prune-media", "--dry-run")
    r.snap(ledger=False, quote=False)


@scenario("usage_errors")
def sc_usage_errors(r):
    for args in (["login"], ["login", "q", "x"], ["bind", "-5"],
                 ["bind", "abc"], ["send", "a", "b"], ["proactive", "a"],
                 ["typing", "a"], ["send-image", "a", "b"],
                 ["proactive-image", "a"], ["subscribe"], ["unsubscribe"],
                 ["update-to"], ["watchdog", "--max-age-mins", "-1"],
                 ["prune-media", "--max-age-days", "abc"], ["fetch-media", "x"],
                 ["rollback", "--hook-dir"],
                 ["smoke-test", "--bogus"], ["poll", "extra"], ["commit", "x"],
                 ["version-check", "--bogus"], ["unknown-command"], ["-h"],
                 ["--help"], [""]):
        r.cli(*args)
    r.snap(ledger=False, quote=False)


# ---------------------------------------------------------------- driver
def run_pair(sc, trees, verbose):
    name, state, fn = sc
    out = {}

    def one(tree):
        r = Run(tree, state)
        t0 = time.time()
        try:
            fn(r)
        except Exception as e:
            r.log.append({"scenario_error": f"{type(e).__name__}: {e}"})
        secs = time.time() - t0
        info = (r.log, r.markers, r.wire_total, secs, r.defects,
                r.hostile_total)
        r.close()
        return info
    with cf.ThreadPoolExecutor(max_workers=len(trees)) as pool:
        futs = {t.tag: pool.submit(one, t) for t in trees}
        for tag, fut in futs.items():
            out[tag] = fut.result()
    return out


def render(log):
    lines = []
    for i, entry in enumerate(log):
        text = json.dumps(entry, indent=1, sort_keys=True, ensure_ascii=False)
        lines.append(f"## step {i:03d}")
        lines.extend(text.splitlines())
    return lines


def exact_diff(a, b, fromfile, tofile, n=2):
    """difflib.unified_diff with autojunk OFF. By default any line that
    makes up more than 1% of a long transcript (every request carries a
    `"content-type": "application/json",` line) counts as junk and cannot
    anchor a match, so one inserted line turns into a block of unrelated
    -/+ pairs and the ALLOWED line patterns stop lining up with it."""
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    started = False
    for group in sm.get_grouped_opcodes(n):
        if not started:
            started = True
            yield f"--- {fromfile}"
            yield f"+++ {tofile}"
        i1, i2, j1, j2 = group[0][1], group[-1][2], group[0][3], group[-1][4]
        yield f"@@ -{i1 + 1},{i2 - i1} +{j1 + 1},{j2 - j1} @@"
        for tag, a1, a2, b1, b2 in group:
            if tag == "equal":
                for ln in a[a1:a2]:
                    yield " " + ln
                continue
            if tag in ("replace", "delete"):
                for ln in a[a1:a2]:
                    yield "-" + ln
            if tag in ("replace", "insert"):
                for ln in b[b1:b2]:
                    yield "+" + ln


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--oracle", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--only", default="")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--dump", default="", help="write both transcripts here")
    ap.add_argument("--jobs", type=int, default=3,
                    help="scenarios run at once (each runs both trees)")
    ap.add_argument("--max-diff-lines", type=int, default=60)
    args = ap.parse_args()
    if args.list:
        for name, _state, fn in SCENARIOS:
            print(f"{name:20s} {(fn.__doc__ or '').strip()}")
        return 0
    trees = [Tree("oracle", args.oracle), Tree("new", args.new)]
    wanted = {n for n in args.only.split(",") if n}
    todo = [s for s in SCENARIOS if not wanted or s[0] in wanted]
    if args.dump:
        os.makedirs(args.dump, exist_ok=True)
    failures = 0
    t_all = time.time()
    all_markers = Counter()
    hardened = []
    with cf.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futs = [(sc, pool.submit(run_pair, sc, trees, args.verbose))
                for sc in todo]
        for sc, fut in futs:
            name = sc[0]
            res = fut.result()
            (la, ma, wa, ta, da, ha), (lb, mb, wb, tb, db, hb) = \
                res["oracle"], res["new"]
            ra, rb = render(la), render(lb)
            all_markers.update(ma)
            if ha:
                # hostile() steps: the rewrite's own failures are in the
                # transcript diff below; the original's are the point.
                hardened.append((name, ha, da, db))
            if args.dump:
                for tag, lines in (("oracle", ra), ("new", rb)):
                    # errors=: a hostile case may legitimately leave a lone
                    # surrogate in a transcript; show it, do not die on it.
                    with open(os.path.join(args.dump, f"{name}.{tag}.txt"),
                              "w", encoding="utf-8",
                              errors="backslashreplace") as f:
                        f.write("\n".join(lines) + "\n")
            if ra == rb:
                print(f"OK    {name:18s} steps={len(la):3d} wire={wa:3d} "
                      f"(oracle {ta:5.1f}s, new {tb:5.1f}s)")
                continue
            diff = list(exact_diff(ra, rb, "oracle", "new", n=2))
            body = [d for d in diff if d[:1] in "+-"
                    and not d.startswith(("+++", "---"))]
            documented = [d for d in body if any(
                re.search(s, name) and re.search(p, d)
                for s, p, _why in allowed_rules())]
            if len(documented) == len(body):
                print(f"OK*   {name:18s} {len(body)} documented difference(s)")
                continue
            failures += 1
            print(f"DIFF  {name:18s} steps oracle={len(la)} new={len(lb)} "
                  f"changed lines={len(body)}")
            for d in diff[:args.max_diff_lines]:
                print("      " + d)
            if len(diff) > args.max_diff_lines:
                print(f"      ... {len(diff) - args.max_diff_lines} more "
                      f"diff lines (use --dump DIR)")
    for name, total, oracle_defects, _new_defects in hardened:
        print(f"\nhardening report ({name}): the original release breaks "
              f"the contract in {len(oracle_defects)} of {total} hostile "
              f"step(s):")
        for label, problems in oracle_defects:
            print(f"  - {label}: {', '.join(problems)}")
    print(f"\n{len(todo) - failures}/{len(todo)} scenarios identical "
          f"in {time.time() - t_all:.0f}s; markers exercised: "
          + ", ".join(f"{k}x{v}" for k, v in sorted(all_markers.items())))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
