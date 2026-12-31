#!/usr/bin/env python3
"""ILINK_BIND_SCANNER_ONLY: the bind window admits only the account that
scanned the login QR code (opt-in). Unset, the first sender in the window
still becomes the owner, as before.

A stranger who writes during a strict window is queued in
unknown_senders.json, never made the owner. With no scanned account id
recorded, a strict window is refused outright (BIND_NO_SCANNER) rather
than opened for whoever writes first.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_bind_scanner_only.py

All ids are fake fixtures.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-bindscan-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
os.environ.setdefault("ILINK_SEND_ALLOWLIST", "*")  # test harness: allow fixture recipients
import ilink  # noqa: E402

SCANNER = "scanner-1@im.wechat"
STRANGER = "stranger-2@im.wechat"
SWITCH = "ILINK_BIND_SCANNER_ONLY"


def make_msg(mid, sender, ctx=None):
    return {
        "message_id": mid,
        "message_type": 1,
        "from_user_id": sender,
        "context_token": ctx or f"ctx-{sender}",
        "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
    }


class FakeAPI:
    """Serves queued getupdates payloads, then empty polls; accepts every
    welcome bubble."""

    def __init__(self):
        self.payloads = []
        self.calls = 0

    def __call__(self, method, path, body=None, token=None, timeout=None):
        self.calls += 1
        if "getupdates" in path:
            if self.payloads:
                return self.payloads.pop(0)
            return {"msgs": [], "get_updates_buf": "BUF-1"}
        if "sendmessage" in path:
            return {"code": 0, "message_id": 1000 + self.calls}
        raise AssertionError(f"unexpected api path: {path}")


def run_bind(wait_secs=5):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = ilink.cmd_bind(wait_secs)
    return code, buf.getvalue()


def read_json(name):
    path = os.path.join(DATA_DIR, name)
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


class BindScannerOnlyTest(unittest.TestCase):
    def setUp(self):
        # Pin paths per-test, the same set the bind suite pins: other
        # modules in the suite pin them too.
        ilink.BRIDGE = DATA_DIR
        ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
        ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
        ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
        ilink.SEND_LEDGER_FILE = os.path.join(DATA_DIR, "send_ledger.json")
        ilink.SEND_LEDGER_LOCK_FILE = os.path.join(DATA_DIR, "send_ledger.lock")
        ilink.SEND_AUDIT_FILE = os.path.join(DATA_DIR, "send_audit.jsonl")
        ilink.SEND_APP_ERROR_STREAK_FILE = os.path.join(
            DATA_DIR, "send_app_error_streak.json")
        ilink.DOWNLINK_DEAD_STATE_FILE = os.path.join(
            DATA_DIR, "downlink_dead.json")
        ilink.TOKEN_STALE_FILE = os.path.join(DATA_DIR, "token_stale.json")
        ilink.DELIVERY_PENDING_FILE = os.path.join(
            DATA_DIR, "delivery_pending.json")
        ilink._db_forget_all()  # Windows cannot delete an open database
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
        self.write_session({"bot_token": "tok", "cursor": "BUF-1",
                            "ilink_user_id": SCANNER})
        self.api = FakeAPI()
        orig_api = ilink.api
        ilink.api = self.api
        self.addCleanup(setattr, ilink, "api", orig_api)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(SWITCH, None)

    def write_session(self, session):
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump(session, f)

    def strict(self):
        os.environ[SWITCH] = "1"

    def test_scanner_claims_window_stranger_is_only_queued(self):
        self.strict()
        self.api.payloads = [{
            "msgs": [make_msg(1, STRANGER), make_msg(2, SCANNER, "ctx-S")],
            "get_updates_buf": "BUF-2",
        }]
        code, out = run_bind(wait_secs=5)
        self.assertEqual(code, 0)
        self.assertIn(f"BIND_OK:{SCANNER}", out)
        self.assertEqual(read_json("owner.json")["owner_id"], SCANNER)
        self.assertNotIn(STRANGER, read_json("owner.json").get("owner_ids", []))
        self.assertIn(STRANGER, read_json("unknown_senders.json"))

    def test_stranger_first_does_not_take_the_window(self):
        # Same batch order as above, the stranger first: the default mode
        # would have made them the owner; the strict mode must not.
        self.strict()
        self.api.payloads = [{
            "msgs": [make_msg(1, STRANGER), make_msg(2, SCANNER, "ctx-S")],
            "get_updates_buf": "BUF-2",
        }]
        code, _ = run_bind(wait_secs=5)
        self.assertEqual(code, 0)
        self.assertEqual(read_json("owner.json")["owner_id"], SCANNER)

    def test_strangers_only_window_times_out_and_binds_nobody(self):
        self.strict()
        self.api.payloads = [{
            "msgs": [make_msg(1, STRANGER), make_msg(2, "stranger-3")],
            "get_updates_buf": "BUF-2",
        }]
        code, out = run_bind(wait_secs=1)
        self.assertEqual(code, 3)
        self.assertIn("BIND_TIMEOUT", out)
        self.assertFalse(os.path.exists(os.path.join(DATA_DIR, "owner.json")))
        self.assertIn(STRANGER, read_json("unknown_senders.json"))

    def test_strict_window_refused_without_a_scanned_account_id(self):
        self.strict()
        self.write_session({"bot_token": "tok", "cursor": "BUF-1"})
        code, out = run_bind(wait_secs=5)
        self.assertEqual(code, 1)
        self.assertIn("BIND_NO_SCANNER", out)
        self.assertEqual(self.api.calls, 0)  # no window was ever opened
        self.assertFalse(os.path.exists(os.path.join(DATA_DIR, "owner.json")))

    def test_default_mode_first_sender_still_wins(self):
        # The switch is off: behaviour unchanged, the first sender binds
        # even when a different account scanned the QR code.
        self.api.payloads = [{
            "msgs": [make_msg(1, STRANGER), make_msg(2, SCANNER, "ctx-S")],
            "get_updates_buf": "BUF-2",
        }]
        code, out = run_bind(wait_secs=5)
        self.assertEqual(code, 0)
        self.assertIn(f"BIND_OK:{STRANGER}", out)
        self.assertEqual(read_json("owner.json")["owner_id"], STRANGER)

    def test_switch_parses_like_other_opt_ins(self):
        for value, on in (("1", True), ("true", True), (" YES ", True),
                          ("on", True), ("0", False), ("", False),
                          ("no", False), ("2", False)):
            os.environ[SWITCH] = value
            self.assertIs(ilink._bind_scanner_only_enabled(), on, value)
        os.environ.pop(SWITCH, None)
        self.assertFalse(ilink._bind_scanner_only_enabled())


if __name__ == "__main__":
    unittest.main()
