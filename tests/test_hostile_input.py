#!/usr/bin/env python3
"""Hostile input: whatever a misbehaving server, a sender or an operator's
shell can hand the bridge, it must neither wedge the channel nor die with
a traceback after it has already done its work.

Two failure shapes were found by running the same scripted sessions
against the original release and the rewrite (bench/differential.py):

* A malformed inbound message made `poll` raise. A poll that raises never
  commits, so the cursor stayed put and the SAME message came back on every
  round: one bad message from the server (or one odd message a sender could
  craft) stopped everything behind it, for good, until somebody edited the
  mailbox by hand. Lone surrogates (JSON can spell "\\ud800"; UTF-8 cannot
  store it), items that are not objects, an item_list that is a string, a
  reply that is not even an object: all of them wedged it.
* Bytes that are not UTF-8 in argv or on stdin (a POSIX shell may pass any
  byte) arrive as lone surrogates, and the first print, file write, SQLite
  bind or HTTP body that met one raised UnicodeEncodeError - usually AFTER
  the command's side effects (a subscription written, a message sent).

What is pinned here: the server's JSON is scrubbed once, where it enters;
every shape of malformed item/message/reply still yields a batch the
cursor can move past; text that cannot be sent is refused cleanly before
anything is touched; the chatlog carries stray bytes through append, trim
and rotation unchanged; ANY str is a valid ledger key (the old JSON ledger
accepted them, so the SQLite one must); an audit row for an odd recipient
is written, not lost; and stdout/stderr never raise on what they print.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_hostile_input.py
"""
import contextlib
import http.server
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-hostile-")
STATE_DIR = tempfile.mkdtemp(prefix="ilink-test-hostile-state-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
os.environ.setdefault("ILINK_SEND_ALLOWLIST", "*")  # test harness: allow fixture recipients
import ilink  # noqa: E402

PATH_ATTRS = ("BRIDGE", "SESSION_FILE", "CONTACTS_FILE", "CONTACTS_LOCK_FILE",
              "SEEN_FILE", "SEND_AUDIT_FILE", "SEND_LEDGER_FILE",
              "SEND_LEDGER_LOCK_FILE", "DELIVERY_PENDING_FILE",
              "DELIVERY_PENDING_LOCK_FILE", "QUOTE_CACHE_FILE",
              "QUOTE_CACHE_LOCK_FILE", "TOKEN_STALE_FILE", "MEDIA_DIR",
              "LEDGER_CORRUPT_STATE_FILE")
POSIX = os.name == "posix"


def _run(func, *args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(*args, **kwargs)
    return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    """A private data dir per test with every path global pinned to it (and
    put back afterwards: other test modules rely on the import-time
    values), cached database handles dropped before the dir goes."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-hostile-")
        self._saved = {a: getattr(ilink, a) for a in PATH_ATTRS}
        d = self.dir
        ilink.BRIDGE = d
        ilink.SESSION_FILE = os.path.join(d, "session.json")
        ilink.CONTACTS_FILE = os.path.join(d, "contacts.json")
        ilink.CONTACTS_LOCK_FILE = os.path.join(d, "contacts.lock")
        ilink.SEEN_FILE = os.path.join(d, "seen_ids.json")
        ilink.SEND_AUDIT_FILE = os.path.join(d, "send_audit.jsonl")
        ilink.SEND_LEDGER_FILE = os.path.join(d, "send_ledger.json")
        ilink.SEND_LEDGER_LOCK_FILE = os.path.join(d, "send_ledger.lock")
        ilink.DELIVERY_PENDING_FILE = os.path.join(d, "delivery_pending.json")
        ilink.DELIVERY_PENDING_LOCK_FILE = os.path.join(d, "delivery_pending.lock")
        ilink.QUOTE_CACHE_FILE = os.path.join(d, "quote_cache.json")
        ilink.QUOTE_CACHE_LOCK_FILE = os.path.join(d, "quote_cache.lock")
        ilink.TOKEN_STALE_FILE = os.path.join(d, "token_stale.json")
        ilink.LEDGER_CORRUPT_STATE_FILE = os.path.join(d, "ledger_corrupt.json")
        ilink.MEDIA_DIR = os.path.join(d, "media")
        os.makedirs(ilink.MEDIA_DIR, exist_ok=True)
        self.addCleanup(self._restore)

    def _restore(self):
        for db in (ilink._ledger_db_path(), ilink._quote_db_path()):
            ilink._db_forget(db)
        for a, v in self._saved.items():
            setattr(ilink, a, v)
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.dir, name)

    def write(self, name, content):
        mode = "wb" if isinstance(content, bytes) else "w"
        kw = {} if isinstance(content, bytes) else {"encoding": "utf-8"}
        with open(self.path(name), mode, **kw) as f:
            f.write(content)

    def read(self, name):
        with open(self.path(name), "rb") as f:
            return f.read()

    def child_env(self):
        env = dict(os.environ)
        env["ILINK_DATA_DIR"] = self.dir
        env["ILINK_HOOK_STATE_DIR"] = STATE_DIR
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def cli(self, *args, stdin=None):
        """The real command line, in a child process (bytes arguments are
        passed as given on POSIX)."""
        p = subprocess.run([sys.executable, os.path.join(ROOT, "ilink.py")]
                           + list(args), env=self.child_env(), input=stdin,
                           capture_output=True, timeout=120)
        return (p.returncode, p.stdout.decode("utf-8", "replace"),
                p.stderr.decode("utf-8", "replace"))


# --------------------------------------------------------------------------
# What the server sends is scrubbed where it enters
# --------------------------------------------------------------------------
class ServerJsonTests(unittest.TestCase):
    def test_a_lone_surrogate_escape_becomes_the_replacement_character(self):
        data = ilink._loads_server_json('{"text": "a\\ud800b", "n": 1}')
        self.assertEqual(data, {"text": "a\ufffdb", "n": 1})

    def test_dict_keys_and_nested_values_are_scrubbed_too(self):
        data = ilink._loads_server_json(
            '{"k\\udc00": [{"x": "\\udfff", "ok": "fine"}, 5, null]}')
        self.assertEqual(data, {"k\ufffd": [{"x": "\ufffd", "ok": "fine"},
                                            5, None]})

    def test_a_valid_surrogate_pair_is_one_character_not_two_replacements(self):
        data = ilink._loads_server_json('{"t": "\\ud83d\\ude42"}')
        self.assertEqual(data, {"t": "\U0001F642"})

    def test_everything_scrubbed_encodes_as_utf8(self):
        data = ilink._loads_server_json(
            '{"a": ["\\ud800", {"\\udc00": "\\ud83d"}], "b": "\\ude42x"}')
        json.dumps(data, ensure_ascii=False).encode("utf-8")  # must not raise

    def test_bytes_that_are_not_utf8_are_replaced_not_fatal(self):
        data = ilink._loads_server_json(b'{"t": "a\xffb"}')
        self.assertEqual(data, {"t": "a\ufffdb"})

    def test_ordinary_responses_pass_through_untouched(self):
        raw = json.dumps({"code": 0, "msgs": [{"text": "你好 🙂", "n": [1, 2.5]}],
                          "get_updates_buf": "c1"}, ensure_ascii=False)
        self.assertEqual(ilink._loads_server_json(raw), json.loads(raw))
        self.assertEqual(ilink._loads_server_json(raw.encode("utf-8")),
                         json.loads(raw))

    def test_scrubbing_walks_only_responses_that_spell_a_surrogate(self):
        # The common case must stay a plain json.loads.
        with mock.patch.object(ilink, "_scrub_surrogates") as walk:
            ilink._loads_server_json('{"t": "plain \\u4f60\\u597d"}')
            walk.assert_not_called()
            ilink._loads_server_json('{"t": "\\ud800"}')
            walk.assert_called_once()

    def test_invalid_json_still_raises_as_before(self):
        for bad in ("", "not json", "{", b"\xff\xfe"):
            with self.assertRaises(ValueError):
                ilink._loads_server_json(bad)


# --------------------------------------------------------------------------
# Item / message tidying
# --------------------------------------------------------------------------
class TidyTests(unittest.TestCase):
    def test_a_well_formed_item_is_returned_unchanged(self):
        item = {"type": 4, "file_item": {"file_name": "a.txt", "media": {
            "aes_key": "k", "full_url": "http://x"}},
            "ref_msg": {"message_item": {"msg_id": "7"}, "title": "t"}}
        self.assertEqual(ilink._tidy_item(json.loads(json.dumps(item))), item)

    def test_an_item_that_is_not_an_object_becomes_an_unknown_item(self):
        for junk in ("str", 5, None, [1], True, 1.5):
            self.assertEqual(ilink._tidy_item(junk), {})

    def test_sub_objects_that_are_not_objects_become_empty_ones(self):
        for name in ilink._ITEM_OBJECTS:
            item = ilink._tidy_item({"type": 1, name: "oops"})
            self.assertEqual(item[name], {}, name)
        # an absent or null sub-object is left alone
        self.assertEqual(ilink._tidy_item({"type": 1}), {"type": 1})
        self.assertEqual(ilink._tidy_item({"type": 1, "text_item": None}),
                         {"type": 1, "text_item": None})

    def test_text_like_fields_become_text(self):
        item = ilink._tidy_item({"type": 1, "text_item": {"text": 12345}})
        self.assertEqual(item["text_item"]["text"], "12345")
        item = ilink._tidy_item({"type": 3, "voice_item": {"text": 1.5}})
        self.assertEqual(item["voice_item"]["text"], "1.5")
        for junk in (None, True, [1], {"a": 1}):
            item = ilink._tidy_item({"type": 1, "text_item": {"text": junk}})
            self.assertEqual(item["text_item"]["text"], "")
        item = ilink._tidy_item({"type": 4, "file_item": {"file_name": 5}})
        self.assertEqual(item["file_item"]["file_name"], "5")

    def test_an_unhashable_type_becomes_the_unknown_type(self):
        for junk in ([1], {"a": 1}):
            self.assertEqual(ilink._tidy_item({"type": junk})["type"], 0)

    def test_a_media_descriptor_that_is_not_an_object_is_emptied(self):
        item = ilink._tidy_item({"type": 2, "image_item": {"media": "str"}})
        self.assertEqual(item["image_item"]["media"], {})

    def test_a_quote_whose_parts_are_not_objects_is_emptied(self):
        item = ilink._tidy_item({"type": 1, "ref_msg": {
            "message_item": "junk", "partial_text": ["x"], "title": "kept"}})
        self.assertEqual(item["ref_msg"], {"message_item": {},
                                           "partial_text": {},
                                           "title": "kept"})

    def test_a_malformed_item_list_is_one_unreadable_item_not_nothing(self):
        # a message that arrived must not vanish
        for junk in ("notalist", {"type": 1}, 5, True):
            m = ilink._tidy_msg({"message_id": 1, "item_list": junk})
            self.assertEqual(m["item_list"], [{}], junk)

    def test_a_missing_or_empty_item_list_stays_as_it_was(self):
        self.assertNotIn("item_list", ilink._tidy_msg({"message_id": 1}))
        for empty in ([], None, "", 0):
            self.assertEqual(
                ilink._tidy_msg({"item_list": empty})["item_list"], empty)


# --------------------------------------------------------------------------
# poll must always hand the cursor something it can move past
# --------------------------------------------------------------------------
BASE_MSG = {"message_id": 4242, "message_type": 1, "from_user_id": "u1",
            "context_token": "ctx-1",
            "item_list": [{"type": 1, "text_item": {"text": "hello"}}]}

MALFORMED = {
    "item_list is a string": {"item_list": "notalist"},
    "item_list is an object": {"item_list": {"type": 1}},
    "items are not objects": {"item_list": [
        "str", 5, None, {"type": 1, "text_item": {"text": "ok in a mix"}}]},
    "text_item is not an object": {"item_list": [
        {"type": 1, "text_item": "oops"}]},
    "text is a number": {"item_list": [
        {"type": 1, "text_item": {"text": 12345}}]},
    "type is a list": {"item_list": [
        {"type": [1], "text_item": {"text": "t"}}]},
    "type is an object": {"item_list": [
        {"type": {"a": 1}, "text_item": {"text": "t"}}]},
    "ref_msg.partial_text is junk": {"item_list": [
        {"type": 1, "text_item": {"text": "x"},
         "ref_msg": {"message_item": {"msg_id": "1"}, "partial_text": "j"}}]},
    "ref_msg.message_item is junk": {"item_list": [
        {"type": 1, "text_item": {"text": "x"},
         "ref_msg": {"message_item": "junk"}}]},
    "media descriptor is junk": {"item_list": [
        {"type": 2, "image_item": "str"},
        {"type": 2, "image_item": {"media": "str"}},
        {"type": 4, "file_item": {"file_name": 5, "media": 7}}]},
    "voice_item is junk": {"item_list": [{"type": 3, "voice_item": [1]}]},
}


class PollBase(Base):
    PATCH_API = True  # False: talk to a real (local) HTTP server instead

    def setUp(self):
        super().setUp()
        self.write("session.json", json.dumps(
            {"bot_token": "tok", "cursor": "BUF-1"}))
        self.write("owner.json", json.dumps({"owner_id": "u1"}))
        self.reply = None
        if self.PATCH_API:
            patcher = mock.patch.object(ilink, "api", self._api)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _api(self, *args, **kwargs):
        return self.reply

    def poll(self, reply):
        self.reply = reply
        return _run(ilink.cmd_poll)

    def cursor(self):
        with open(self.path("session.json"), encoding="utf-8") as f:
            return json.load(f)["cursor"]

    def commit(self, block):
        with mock.patch("sys.stdin", io.StringIO(json.dumps(block))):
            return _run(ilink.cmd_commit)


class PollHostileMessageTests(PollBase):
    def test_every_malformed_message_still_yields_a_committable_batch(self):
        for label, change in MALFORMED.items():
            with self.subTest(label):
                msg = dict(BASE_MSG, message_id=hash(label) % 10**6)
                msg.update(change)
                rc, out, err = self.poll(
                    {"msgs": [msg], "get_updates_buf": "BUF-2"})
                self.assertEqual(rc, 0, err)
                self.assertNotIn("Traceback", err)
                payload = json.loads(out)
                out.encode("utf-8")  # what the hook reads must be UTF-8
                self.assertEqual(payload["commit"]["cursor"], "BUF-2")
                self.assertEqual(payload["commit"]["ids"],
                                 [str(msg["message_id"])])
                # ... and the commit moves the cursor past it for good
                self.assertEqual(self.commit(payload["commit"])[1].strip(),
                                 "COMMIT_OK")
                self.assertEqual(self.cursor(), "BUF-2")
                self.write("session.json", json.dumps(
                    {"bot_token": "tok", "cursor": "BUF-1"}))

    def test_a_message_that_arrived_is_never_dropped_for_being_malformed(self):
        for label in ("item_list is a string", "items are not objects"):
            change = MALFORMED[label]
            msg = dict(BASE_MSG, message_id=len(label))
            msg.update(change)
            _, out, _ = self.poll({"msgs": [msg], "get_updates_buf": "B"})
            self.assertGreaterEqual(len(json.loads(out)["msgs"]), 1, label)

    def test_a_mixed_item_list_keeps_its_good_item(self):
        msg = dict(BASE_MSG, **MALFORMED["items are not objects"])
        _, out, _ = self.poll({"msgs": [msg], "get_updates_buf": "B"})
        texts = [m.get("text") for m in json.loads(out)["msgs"]]
        self.assertIn("ok in a mix", texts)
        kinds = [m["kind"] for m in json.loads(out)["msgs"]]
        self.assertEqual(kinds.count("unknown_0"), 3)  # the three junk items

    def test_a_number_where_text_belongs_is_spelled_out(self):
        msg = dict(BASE_MSG, **MALFORMED["text is a number"])
        _, out, _ = self.poll({"msgs": [msg], "get_updates_buf": "B"})
        self.assertEqual(json.loads(out)["msgs"][0]["text"], "12345")

    def test_things_in_msgs_that_are_not_messages_are_skipped(self):
        reply = {"msgs": [None, "s", 5, [1, 2], {}, dict(BASE_MSG)],
                 "get_updates_buf": "BUF-2"}
        rc, out, err = self.poll(reply)
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual([m["text"] for m in payload["msgs"]], ["hello"])
        self.assertEqual(payload["commit"]["cursor"], "BUF-2")
        self.assertEqual(payload["commit"]["ids"], ["4242"])

    def test_msgs_that_is_not_a_list_is_an_empty_batch(self):
        for junk in ("oops", {"a": 1}, 5, True, None):
            rc, out, err = self.poll({"msgs": junk, "get_updates_buf": "BUF-2"})
            self.assertEqual(rc, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["msgs"], [], junk)
            self.assertEqual(payload["commit"],
                             {"cursor": "BUF-2", "ids": []}, junk)

    def test_a_reply_that_is_not_an_object_is_a_poll_error_not_a_crash(self):
        for junk in (None, [1, 2], "oops", 5, True):
            rc, out, err = self.poll(junk)
            self.assertEqual(rc, 1, junk)
            self.assertIn("POLL_ERROR:unexpected response", out)
            self.assertEqual(self.cursor(), "BUF-1", "the cursor must not move")

    def test_a_cursor_that_is_not_text_keeps_the_old_cursor(self):
        # A non-string cursor could never be committed (the commit block
        # insists on text) and would wedge every later poll.
        for junk in (5, ["c9"], {"a": 1}, "", None, True):
            rc, out, _ = self.poll({"msgs": [], "get_updates_buf": junk})
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["commit"]["cursor"], "BUF-1", junk)

    def test_the_text_of_a_malformed_message_reaches_the_worker_readable(self):
        msg = dict(BASE_MSG, message_id=1)
        msg["item_list"] = [{"type": 1, "text_item": {"text": "a\ufffdb"}}]
        _, out, _ = self.poll({"msgs": [msg], "get_updates_buf": "B"})
        self.assertEqual(json.loads(out)["msgs"][0]["text"], "a\ufffdb")


class _RawServer:
    """Answers every POST with exactly the bytes it is given."""

    def __init__(self):
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                outer.requests.append(self.path)
                body = outer.body
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST

        self.body = b"{}"
        self.requests = []
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever,
                         kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class PollOverTheWireTests(PollBase):
    """The same, through the real HTTP client: bytes in, payload out."""
    PATCH_API = False

    def setUp(self):
        super().setUp()
        self.srv = _RawServer()
        self.addCleanup(self.srv.close)
        saved = (ilink.BASE_URL, ilink._proxy_applies)
        ilink.BASE_URL = self.srv.url
        ilink._proxy_applies = lambda *a, **k: False
        ilink._POOL.clear()

        def restore():
            ilink.BASE_URL, ilink._proxy_applies = saved
            ilink._POOL.clear()
        self.addCleanup(restore)

    def poll_wire(self, body):
        self.srv.body = body
        return _run(ilink.cmd_poll)

    def test_a_lone_surrogate_in_a_message_no_longer_wedges_the_channel(self):
        body = (b'{"msgs": [{"message_id": 9001, "message_type": 1,'
                b' "from_user_id": "u1", "context_token": "c",'
                b' "item_list": [{"type": 1, "text_item":'
                b' {"text": "lone \\ud800 surrogate"}}]}],'
                b' "get_updates_buf": "BUF-2"}')
        rc, out, err = self.poll_wire(body)
        self.assertEqual(rc, 0, err)
        out.encode("utf-8")
        payload = json.loads(out)
        self.assertEqual(payload["msgs"][0]["text"], "lone \ufffd surrogate")
        self.assertEqual(self.commit(payload["commit"])[1].strip(), "COMMIT_OK")
        self.assertEqual(self.cursor(), "BUF-2")
        # the quote cache learned the message too (it used to fail on it)
        self.assertEqual(ilink._load_quote_cache()["by_id"]["9001"]["text"],
                         "lone \ufffd surrogate")

    def test_a_file_name_with_a_lone_surrogate_is_clean_in_the_batch(self):
        body = (b'{"msgs": [{"message_id": 9250, "message_type": 1,'
                b' "from_user_id": "u1", "context_token": "c",'
                b' "item_list": [{"type": 4, "file_item":'
                b' {"file_name": "\\ud800.txt", "media": {}}}]}],'
                b' "get_updates_buf": "BUF-2"}')
        rc, out, err = self.poll_wire(body)
        self.assertEqual(rc, 0, err)
        entry = json.loads(out)["msgs"][0]
        self.assertEqual(entry["file_name"], "\ufffd.txt")
        self.assertEqual(entry["media_item"]["file_item"]["file_name"],
                         "\ufffd.txt")

    def test_replies_of_the_wrong_shape_are_errors_not_tracebacks(self):
        for body in (b"null", b"[1, 2]", b'"oops"', b"5",
                     b"<html>502</html>", b"",
                     b'{"code":0,"msgs":"oops"}', b'{"code":0,"msgs":{"a":1}}',
                     b'{"code":0,"msgs":[],"get_updates_buf":5}',
                     b'{"code":"0","msgs":[]}'):
            with self.subTest(body=body):
                rc, out, err = self.poll_wire(body)
                self.assertNotIn("Traceback", err)
                self.assertIn(rc, (0, 1))
                if rc == 0:
                    self.assertIsInstance(
                        json.loads(out)["commit"]["cursor"], str)
                else:
                    self.assertIn("POLL_ERROR", out)


# --------------------------------------------------------------------------
# Text that is not UTF-8 is refused before anything is touched
# --------------------------------------------------------------------------
class SendTextTests(Base):
    def setUp(self):
        super().setUp()
        self.write("session.json", json.dumps(
            {"bot_token": "tok", "cursor": "c"}))
        calls = []
        self.calls = calls

        def api(*a, **k):
            calls.append(a)
            return {"code": 0, "message_id": "srv-1"}
        patcher = mock.patch.object(ilink, "api", api)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_lone_surrogate_is_invalid_text(self):
        self.assertEqual(ilink._validate_send_text("bad\udcffbytes"),
                         "SEND_TEXT_INVALID")
        self.assertEqual(ilink._validate_send_text("\ud800"),
                         "SEND_TEXT_INVALID")

    def test_valid_text_is_still_valid(self):
        for ok in ("hello", "你好 🙂", "tab\tnewline\n", "a" * 100000,
                   "\U0001F642", "NUL\x00inside"):
            self.assertIsNone(ilink._validate_send_text(ok), ok)
        self.assertEqual(ilink._validate_send_text(""), "SEND_TEXT_EMPTY")
        self.assertEqual(ilink._validate_send_text("--flag"),
                         "SEND_TEXT_LOOKS_LIKE_FLAG")

    def test_send_refuses_such_text_before_the_ledger_and_the_network(self):
        for key in (None, "K1"):
            rc, out, err = _run(ilink.cmd_send, "u1", "ctx", "bad\udcffbytes",
                                key=key)
            self.assertEqual(rc, 1)
            self.assertIn("SEND_TEXT_INVALID: refusing to send text that is "
                          "not valid UTF-8", out)
            self.assertEqual(self.calls, [])
        self.assertFalse(os.path.exists(ilink._ledger_db_path()),
                         "a refusal must not create a ledger")

    def test_proactive_refuses_it_too(self):
        rc, out, _ = _run(ilink.cmd_proactive, "u1", "bad\udcffbytes", key="K2")
        self.assertEqual((rc, self.calls), (1, []))
        self.assertIn("SEND_TEXT_INVALID", out)

    def test_the_refusal_is_audited_and_the_key_stays_free(self):
        _run(ilink.cmd_send, "u1", "ctx", "bad\udcffbytes", key="K3")
        rows = [json.loads(ln) for ln in
                self.read("send_audit.jsonl").decode("utf-8").splitlines()]
        self.assertEqual([(r["result"], r["error"]) for r in rows],
                         [("refused", "SEND_TEXT_INVALID")])
        rc, out, _ = _run(ilink.cmd_send, "u1", "ctx", "fine now", key="K3")
        self.assertEqual((rc, out.strip()), (0, "SEND_OK"))

    def test_the_old_refusals_read_as_they_always_did(self):
        rc, out, _ = _run(ilink.cmd_send, "u1", "ctx", "   ")
        self.assertEqual(rc, 1)
        self.assertIn("SEND_TEXT_EMPTY: refusing to send empty or flag-like "
                      "text", out)
        rc, out, _ = _run(ilink.cmd_send, "u1", "ctx", "--oops")
        self.assertIn("SEND_TEXT_LOOKS_LIKE_FLAG: refusing to send empty or "
                      "flag-like text", out)

    def test_stdin_with_a_stray_byte_arrives_as_a_surrogate_not_an_error(self):
        stream = io.TextIOWrapper(io.BytesIO(b"bad\xffstdin"), encoding="utf-8")
        with mock.patch("sys.stdin", stream):
            text = ilink._read_stdin_text()
        self.assertEqual(text, "bad\udcffstdin")
        self.assertEqual(ilink._validate_send_text(text), "SEND_TEXT_INVALID")

    def test_stdin_that_is_clean_is_read_exactly(self):
        stream = io.TextIOWrapper(io.BytesIO("你好\r\n🙂".encode("utf-8")),
                                  encoding="utf-8", newline="")
        with mock.patch("sys.stdin", stream):
            self.assertEqual(ilink._read_stdin_text(), "你好\r\n🙂")

    def test_a_stdin_object_without_reconfigure_is_still_read(self):
        with mock.patch("sys.stdin", io.StringIO("plain")):
            self.assertEqual(ilink._read_stdin_text(), "plain")

    def test_stdin_dash_send_refuses_invalid_bytes_cleanly(self):
        stream = io.TextIOWrapper(io.BytesIO(b"bad\xffstdin"), encoding="utf-8")
        with mock.patch("sys.stdin", stream):
            rc, out, err = _run(ilink.cmd_send, "u1", "ctx", "-", key="K4")
        self.assertEqual(rc, 1)
        self.assertIn("SEND_TEXT_INVALID", out)
        self.assertEqual(self.calls, [])


# --------------------------------------------------------------------------
# The chatlog keeps what it cannot decode
# --------------------------------------------------------------------------
class ChatlogBytesTests(Base):
    STRAY = b"stray \xff byte\nsecond line\n"

    def append(self, raw):
        stream = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")
        with mock.patch("sys.stdin", stream):
            return _run(ilink.cmd_append_chatlog)

    def test_append_keeps_a_stray_byte_verbatim(self):
        rc, out, _ = self.append(self.STRAY)
        self.assertEqual((rc, out.strip()), (0, "APPEND_OK:2"))
        self.assertEqual(self.read("chatlog.md"), self.STRAY)

    def test_append_after_stray_bytes_still_works(self):
        self.write("chatlog.md", self.STRAY)
        rc, out, _ = self.append("你好\n".encode("utf-8"))
        self.assertEqual((rc, out.strip()), (0, "APPEND_OK:1"))
        self.assertEqual(self.read("chatlog.md"),
                         self.STRAY + "你好\n".encode("utf-8"))

    def test_trimming_the_oldest_lines_keeps_stray_bytes_in_the_rest(self):
        lines = [f"line {i} \xe9\n".encode("latin-1") for i in range(10)]
        self.write("chatlog.md", b"".join(lines))
        with mock.patch.object(ilink, "CHATLOG_MAX_LINES", 4):
            rc, out, _ = self.append(b"newest\n")
        self.assertEqual(rc, 0)
        self.assertEqual(self.read("chatlog.md"),
                         b"".join(lines[-3:]) + b"newest\n")

    def test_rotation_carries_stray_bytes_into_the_archive_unchanged(self):
        month = time.strftime("%Y-%m", time.localtime())
        old = b"[2020-01-02 10:00:00] old \xff line\n"
        new = f"[{month}-02 10:00:00] current ".encode() + b"\xff line\n"
        self.write("chatlog.md", old + new)
        rc, out, _ = _run(ilink.cmd_rotate_chatlog)
        self.assertEqual(rc, 0)
        self.assertIn("ROTATE_OK", out)
        self.assertEqual(self.read("chatlog.md"), new)
        self.assertEqual(self.read("chatlog-2020-01.md"), old)
        # and a second rotation, with the archive now holding a stray byte
        # too, is still idempotent (it reads the archive back)
        self.write("chatlog.md", old + new)
        rc, out, _ = _run(ilink.cmd_rotate_chatlog)
        self.assertEqual(rc, 0)
        self.assertEqual(self.read("chatlog-2020-01.md"), old,
                         "the crashed-retry dedupe must see the stray byte")

    def test_stats_survives_a_stray_byte(self):
        today = time.strftime("%Y-%m-%d", time.localtime())
        self.write("chatlog.md",
                   f"[{today} 10:00:00] 用户：hi ".encode("utf-8") + b"\xff\n")
        rc, out, _ = _run(ilink.cmd_stats)
        self.assertEqual(rc, 0)
        self.assertIn("chatlog today: 1 user / 0 bot lines", out)

    def test_a_clean_chatlog_is_still_byte_exact(self):
        rc, _, _ = self.append("[2026-12-10 10:00] 用户：你好 🙂\r\n"
                               .encode("utf-8"))
        self.assertEqual(rc, 0)
        # splitlines() drops the CR: lines end in a plain newline, as ever
        self.assertEqual(self.read("chatlog.md"),
                         "[2026-12-10 10:00] 用户：你好 🙂\n".encode("utf-8"))


# --------------------------------------------------------------------------
# The ledger: any str is a key
# --------------------------------------------------------------------------
ODD_KEYS = [
    "", "plain", "k" * 10000, "你好", "emoji \U0001F642", "tab\tnl\n",
    "NUL\x00inside", "quote'\"; DROP TABLE ledger; --", "\u202eRTL",
    "k\udcff", "\ud800", "\udfff", "\ud800\udc00",  # the last: two halves
    "lead\udcff\udcfe\udcfdtail", "\uf8ff", "\uf8ff\uf8ff", "x\uf8ffy",
    "\uf8ffu0041", "\uf8ffud800", "\uf8ffu", "\uf8ffu00zz", "e\uf8ff\udcffe",
    "\ud83d\ude42",  # a high and a low half, not a valid pair once split
]


class LedgerKeyTests(Base):
    def test_encoding_round_trips_every_odd_key(self):
        for key in ODD_KEYS:
            with self.subTest(key=key):
                stored = ilink._kenc(key)
                stored.encode("utf-8")  # SQLite can bind it
                self.assertEqual(ilink._kdec(stored), key)

    def test_ordinary_keys_are_stored_verbatim(self):
        for key in ("", "A1", "muse-1234", "你好", "emoji \U0001F642",
                    "k" * 500, "tab\tnl\n", "NUL\x00inside"):
            self.assertEqual(ilink._kenc(key), key)

    def test_the_encoding_is_injective(self):
        rng = random.Random(7)
        alphabet = ["a", "b", "\uf8ff", "u", "0", "d", "8", "\udcff", "\ud800",
                    "é", "你", "\U0001F642"]
        seen = {}
        for _ in range(20000):
            key = "".join(rng.choice(alphabet)
                          for _ in range(rng.randrange(0, 8)))
            stored = ilink._kenc(key)
            stored.encode("utf-8")
            self.assertEqual(ilink._kdec(stored), key)
            self.assertEqual(seen.setdefault(stored, key), key,
                             "two keys encoded to the same row")

    def test_a_stored_key_nobody_escaped_is_read_back_as_it_is(self):
        # a hand-edited database, or a future format: never raise
        for odd in ("\uf8ffq", "\uf8ffu12", "trailing\uf8ff", "\uf8ffu12G4"):
            self.assertEqual(ilink._kdec(odd), odd)

    def test_the_ledger_stores_finds_and_deletes_every_odd_key(self):
        ent = {"client_id": "muse-wechat-x", "at": int(time.time()),
               "status": "sent", "to": "u", "kind": "text", "text_hash": "h"}
        book = ilink._load_send_ledger()
        for i, key in enumerate(ODD_KEYS):
            book[key] = dict(ent, client_id=f"c{i}")
        ilink._write_send_ledger(book)
        book = ilink._load_send_ledger()
        self.assertEqual(set(book.to_dict()), set(ODD_KEYS))
        for i, key in enumerate(ODD_KEYS):
            self.assertEqual(book[key]["client_id"], f"c{i}", repr(key))
        self.assertEqual(len(book), len(ODD_KEYS))
        for key in ODD_KEYS:
            del book[key]
        ilink._write_send_ledger(book)
        self.assertEqual(ilink._load_send_ledger().to_dict(), {})

    def test_the_stored_rows_are_valid_utf8_text(self):
        book = ilink._load_send_ledger()
        book["k\udcff"] = {"client_id": "c", "at": int(time.time()),
                           "status": "sent"}
        ilink._write_send_ledger(book)
        import sqlite3
        con = sqlite3.connect(ilink._ledger_db_path())
        try:
            (stored,) = con.execute("SELECT key FROM ledger").fetchone()
        finally:
            con.close()
        self.assertEqual(stored, "k\uf8ffudcff")

    def test_a_legacy_json_ledger_with_such_keys_imports_losslessly(self):
        legacy = {"k\udcff": {"client_id": "c1", "at": int(time.time()),
                              "status": "sent"},
                  "\uf8ffu0041": {"client_id": "c2", "at": int(time.time()),
                                  "status": "sent"},
                  "plain": {"client_id": "c3", "at": int(time.time()),
                            "status": "sent"}}
        with open(ilink.SEND_LEDGER_FILE, "w", encoding="utf-8") as f:
            json.dump(legacy, f)  # ensure_ascii: spells \udcff
        book = ilink._load_send_ledger()
        self.assertEqual(book.to_dict(), legacy)
        self.assertEqual(book["k\udcff"]["client_id"], "c1")
        self.assertTrue(os.path.exists(ilink.SEND_LEDGER_FILE + ".migrated"))

    def test_the_rollback_export_hands_such_keys_back_to_an_older_release(self):
        # rollback writes the legacy send_ledger.json an old release reads;
        # raw UTF-8 cannot spell a lone surrogate, the \udcXX escape can
        now = int(time.time())
        book = ilink._load_send_ledger()
        book["k\udcff"] = {"client_id": "c1", "at": now, "status": "sent"}
        book["名字"] = {"client_id": "c2", "at": now, "status": "sent"}
        ilink._write_send_ledger(book)
        lines = ilink._export_legacy_stores()
        self.assertIn("LEDGER_EXPORTED:2", lines)
        with open(ilink.SEND_LEDGER_FILE, encoding="utf-8") as f:
            exported = json.load(f)
        self.assertEqual(set(exported), {"k\udcff", "名字"})

    def test_the_whole_ledger_replace_keeps_such_keys(self):
        now = int(time.time())
        book = {"k\udcff": {"client_id": "c1", "at": now, "status": "sent"},
                "ok": {"client_id": "c2", "at": now, "status": "sent"}}
        ilink._ledger_replace_all(book)
        self.assertEqual(ilink._load_send_ledger().to_dict(), book)

    def test_a_keyed_send_with_a_non_utf8_key_is_exactly_once(self):
        self.write("session.json", json.dumps({"bot_token": "tok"}))
        sent = []

        def api(method, path, body=None, **kw):
            sent.append(body["msg"]["client_id"])
            return {"code": 0, "message_id": "srv-1"}
        with mock.patch.object(ilink, "api", api):
            first = _run(ilink.cmd_send, "u1", "ctx", "hello", key="k\udcff")
            again = _run(ilink.cmd_send, "u1", "ctx", "hello", key="k\udcff")
            other = _run(ilink.cmd_send, "u1", "ctx", "hello", key="k\udcfe")
            moved = _run(ilink.cmd_send, "u1", "ctx", "different",
                         key="k\udcff")
        self.assertEqual(first[1].strip(), "SEND_OK")
        self.assertEqual(again[1].strip(), "SEND_ALREADY_SENT")
        self.assertEqual(other[1].strip(), "SEND_OK")
        self.assertIn("KEY_BINDING_MISMATCH", moved[1])
        self.assertEqual(len(sent), 2)
        self.assertNotEqual(sent[0], sent[1])

    def test_ledger_dump_prints_such_a_key_and_finds_it_again(self):
        book = ilink._load_send_ledger()
        book["k\udcff"] = {"client_id": "c", "at": int(time.time()),
                           "status": "sent"}
        ilink._write_send_ledger(book)
        rc, out, _ = _run(ilink.cmd_ledger_dump, "k\udcff")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["client_id"], "c")


# --------------------------------------------------------------------------
# The audit log and the console never raise on what they are given
# --------------------------------------------------------------------------
class AuditAndConsoleTests(Base):
    def test_an_audit_row_for_an_odd_recipient_is_written_not_lost(self):
        ilink._audit_send("send", "owner\udcff", "cid-1", "ok", elapsed_ms=3)
        rows = [json.loads(ln) for ln in
                self.read("send_audit.jsonl").decode("utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["to"], "owner\udcff")  # lossless
        self.assertEqual(rows[0]["result"], "ok")

    def test_audit_rows_of_ordinary_ids_are_unchanged(self):
        ilink._audit_send("send", "o9cq@im.wechat", "cid-2", "ok")
        ilink._audit_send("send", "名字 🙂", "cid-3", "ok")
        rows = [json.loads(ln) for ln in
                self.read("send_audit.jsonl").decode("utf-8").splitlines()]
        self.assertEqual([r["to"] for r in rows], ["o9cq@im.wechat", "名字 🙂"])

    def test_the_capped_log_keeps_working_after_such_a_row(self):
        path = self.path("capped.log")
        for i in range(8):
            ilink._append_capped_log(path, f"row {i} \udcff\n", 5)
        lines = self.read("capped.log").decode("utf-8").splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[-1], "row 7 \\udcff")

    def test_tolerant_stdio_turns_an_unencodable_print_into_an_escape(self):
        buf = io.BytesIO()
        stream = io.TextIOWrapper(buf, encoding="utf-8", newline="\n")
        with mock.patch("sys.stdout", stream), mock.patch("sys.stderr", stream):
            with self.assertRaises(UnicodeEncodeError):
                print("x\udcffy")
                stream.flush()
        buf = io.BytesIO()
        stream = io.TextIOWrapper(buf, encoding="utf-8", newline="\n")
        with mock.patch("sys.stdout", stream), mock.patch("sys.stderr", stream):
            ilink._tolerant_stdio()
            print("x\udcffy \u4f60\u597d")
            stream.flush()
        self.assertEqual(buf.getvalue(), "x\\udcffy 你好\n".encode("utf-8"))

    def test_tolerant_stdio_survives_streams_that_cannot_be_reconfigured(self):
        with mock.patch("sys.stdout", io.StringIO()), \
                mock.patch("sys.stderr", None):
            ilink._tolerant_stdio()  # must not raise


# --------------------------------------------------------------------------
# End to end, through the real command line
# --------------------------------------------------------------------------
class CommandLineTests(Base):
    def setUp(self):
        super().setUp()
        self.write("session.json", json.dumps(
            {"bot_token": "tok", "cursor": "c"}))
        # A local server that accepts every send, so the commands run for
        # real and never get near the actual iLink host.
        self.srv = _RawServer()
        self.srv.body = b'{"code": 0, "message_id": "srv-1"}'
        self.addCleanup(self.srv.close)

    def child_env(self):
        env = super().child_env()
        for k in list(env):
            if k.lower().endswith("_proxy"):
                del env[k]
        env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
        env["ILINK_BASE_URL"] = self.srv.url
        return env

    def test_send_text_from_stdin_that_is_not_utf8_is_refused_cleanly(self):
        rc, out, err = self.cli("send", "u1", "ctx", "-", "--key", "S1",
                                stdin=b"bad\xffstdin")
        self.assertEqual(rc, 1, err)
        self.assertIn("SEND_TEXT_INVALID", out)
        self.assertNotIn("Traceback", err)

    def test_proactive_text_from_stdin_that_is_not_utf8_is_refused_cleanly(self):
        rc, out, err = self.cli("proactive", "u1", "-", stdin=b"bad\xffstdin")
        self.assertEqual(rc, 1, err)
        self.assertIn("SEND_TEXT_INVALID", out)
        self.assertNotIn("Traceback", err)

    def test_append_chatlog_from_stdin_that_is_not_utf8_keeps_the_bytes(self):
        rc, out, err = self.cli("append-chatlog", stdin=b"a \xff b\n")
        self.assertEqual((rc, out.strip()), (0, "APPEND_OK:1"), err)
        self.assertEqual(self.read("chatlog.md"), b"a \xff b\n")

    @unittest.skipUnless(POSIX, "argv carries arbitrary bytes only on POSIX")
    def test_an_argument_that_is_not_utf8_never_ends_in_a_traceback(self):
        cases = [
            ("subscribe", b"owner\xff"),
            ("unsubscribe", b"owner\xff"),
            ("update-offer-check", b"owner\xff"),
            ("typing", b"owner\xff", "start"),
            ("ledger-dump", "--key", b"k\xff"),
        ]
        for case in cases:
            with self.subTest(case=case):
                rc, out, err = self.cli(*case)
                self.assertNotIn("Traceback", err)
                self.assertNotIn("Error", err.replace("LEDGER_NO_ENTRY", ""))

    @unittest.skipUnless(POSIX, "argv carries arbitrary bytes only on POSIX")
    def test_subscribe_echoes_an_odd_id_as_an_escape_after_acting(self):
        rc, out, err = self.cli("subscribe", b"owner\xff")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "SUBSCRIBED:owner\\udcff")

    @unittest.skipUnless(POSIX, "argv carries arbitrary bytes only on POSIX")
    def test_a_keyed_send_with_a_non_utf8_key_works_from_the_command_line(self):
        # The old JSON ledger took such keys; the SQLite one must too:
        # sent once, deduped on the repeat, visible in the dump.
        rc, out, err = self.cli("send", "u1", "ctx", "hello", "--key", b"k\xff")
        self.assertEqual((rc, out.strip()), (0, "SEND_OK"), err)
        rc, out, err = self.cli("send", "u1", "ctx", "hello", "--key", b"k\xff")
        self.assertEqual((rc, out.strip()), (0, "SEND_ALREADY_SENT"), err)
        rc, out, err = self.cli("ledger-dump")
        self.assertEqual(rc, 0, err)
        self.assertEqual(list(json.loads(out)), ["k\udcff"])
        rc, out, err = self.cli("ledger-dump", "--key", b"k\xff")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["status"], "sent")
        self.assertEqual(len(self.srv_calls()), 1, "sent exactly once")

    def srv_calls(self):
        return self.srv.requests

    def test_a_clean_keyed_send_still_works_end_to_end(self):
        rc, out, err = self.cli("send", "u1", "ctx", "hello", "--key", "plain")
        self.assertEqual((rc, out.strip()), (0, "SEND_OK"), err)
        rc, out, _ = self.cli("send", "u1", "ctx", "hello", "--key", "plain")
        self.assertEqual(out.strip(), "SEND_ALREADY_SENT")

    def test_a_clean_command_prints_what_it_always_printed(self):
        rc, out, err = self.cli("append-chatlog", stdin="你好 🙂\n".encode("utf-8"))
        self.assertEqual((rc, out.strip()), (0, "APPEND_OK:1"))
        rc, out, _ = self.cli("subscribe", "名字")
        self.assertEqual(out.strip(), "SUBSCRIBED:名字")


if __name__ == "__main__":
    unittest.main()
