#!/usr/bin/env python3
"""QR login as the official client does it (release 1.5).

Added on top of the existing confirmed / expired / canceled handling
(see test_login_completion.py, which keeps passing unchanged):

* the QR code is requested with POST {"local_token_list": []} like the
  official client, falling back to the old GET;
* a status containing `need_verifycode` asks for the digits the phone
  shows; they come from `ilink.py login-pin` (or a terminal), ride on the
  next poll as verify_code, and a repeated need_verifycode means "wrong";
* verify_code_blocked refreshes the QR code like expired;
* scaned_but_redirect + redirect_host moves the polling to that host —
  but only to an allowlisted one;
* binded_redirect is "already bound", not a hang;
* a confirmed response without a token is a failure, not a KeyError, and
  the ids of the bot and of the scanning account are saved;
* the saved baseurl is honoured for API calls (validated), while the login
  endpoints always start at the fixed host.

Everything runs against a scripted fake server; nothing touches a network.

Run from the repo root:

    python3 -m unittest discover -s tests -v
"""
import io
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bridge_env import BridgeCase, REAL_API, ilink  # noqa: E402

REAL_SLEEP = time.sleep


class FakeTTY:
    def __init__(self, lines):
        self.lines = list(lines)
        self.reads = 0

    def isatty(self):
        return True

    def readline(self):
        self.reads += 1
        return self.lines.pop(0) if self.lines else ""


class LoginCase(BridgeCase):
    def setUp(self):
        super().setUp()
        self.write_json("session.json", {})   # not logged in yet
        self.statuses = []   # dict | callable(call) -> dict
        self.qrcodes = []
        self.asked = []      # one entry per need_verifycode the fake server sent
        p = mock.patch.object(ilink.time, "sleep", lambda s: REAL_SLEEP(0.002))
        p.start()
        self.addCleanup(p.stop)
        # A runner started from a terminal has a TTY on stdin, and a login
        # that waits for digits would then block on readline(). Every test
        # starts with a quiet, non-interactive stdin; the ones that want a
        # terminal install their own.
        self._stdin = sys.stdin
        sys.stdin = io.StringIO("")
        self.addCleanup(setattr, sys, "stdin", self._stdin)

    def queue_pin(self, digits):
        """`ilink.py login-pin <digits>`, without its output."""
        rc, out, _ = self.run_cmd(ilink.cmd_login_pin, digits)
        self.assertEqual((rc, out.strip()), (0, "LOGIN_PIN_QUEUED"))

    def write_pin_file(self, digits):
        """Queue a PIN from another thread: nothing is printed, so it is safe
        while the login has stdout redirected (redirect_stdout is global)."""
        ilink._atomic_write(ilink._login_pin_path(),
                            ilink._json_writer({"pin": digits, "at": time.time()}))

    def late_pin(self, digits):
        """Patch time.sleep so the PIN is queued only once the server has
        asked for it, i.e. while the login is waiting inside its PIN loop."""
        state = {"done": False}

        def sleeper(_s):
            if self.asked and not state["done"]:
                state["done"] = True
                self.queue_pin(digits)
            REAL_SLEEP(0.002)
        return mock.patch.object(ilink.time, "sleep", sleeper)

    def respond(self, call):
        if "get_bot_qrcode" in call.path:
            return (self.qrcodes.pop(0) if self.qrcodes
                    else {"qrcode": "QR-NEW", "qrcode_img_content": ""})
        if "get_qrcode_status" in call.path:
            if self.statuses:
                nxt = self.statuses.pop(0)
                return nxt(call) if callable(nxt) else nxt
            return {"status": "wait"}
        raise AssertionError(f"unexpected api call: {call}")

    def login(self, wait=10, qr="QR-1"):
        rc, out, _ = self.run_cmd(ilink.cmd_login, qr, wait)
        return rc, out

    def status_calls(self):
        return self.calls_to("/get_qrcode_status")

    CONFIRMED = {"status": "confirmed", "bot_token": "tok-new",
                 "ilink_bot_id": "bot-1@im.bot", "baseurl": "https://x.weixin.qq.com",
                 "ilink_user_id": "scanner-1@im.wechat"}


class FetchQrcode(LoginCase):
    def test_post_with_an_empty_local_token_list_comes_first(self):
        self.qrcodes = [{"qrcode": "Q1", "qrcode_img_content": ""}]
        data = ilink._fetch_qrcode()
        self.assertEqual(data["qrcode"], "Q1")
        self.assertEqual(len(self.calls), 1)
        c = self.calls[0]
        self.assertEqual((c.method, c.path),
                         ("POST", "ilink/bot/get_bot_qrcode?bot_type=3"))
        self.assertEqual(c.body, {"local_token_list": []})
        self.assertIsNone(c.token)

    def test_http_error_falls_back_to_get(self):
        self.script = [urllib.error.HTTPError("u", 405, "Method Not Allowed", {}, None),
                       {"qrcode": "Q2", "qrcode_img_content": ""}]
        data = ilink._fetch_qrcode()
        self.assertEqual(data["qrcode"], "Q2")
        self.assertEqual([c.method for c in self.calls], ["POST", "GET"])
        self.assertIsNone(self.calls[1].body)

    def test_an_answer_without_a_qrcode_falls_back_to_get(self):
        self.script = [{"ret": -1, "errmsg": "bad method"},
                       {"qrcode": "Q3", "qrcode_img_content": ""}]
        self.assertEqual(ilink._fetch_qrcode()["qrcode"], "Q3")
        self.assertEqual([c.method for c in self.calls], ["POST", "GET"])

    def test_a_transport_failure_is_not_retried(self):
        self.script = [urllib.error.URLError("network down")]
        with self.assertRaises(urllib.error.URLError):
            ilink._fetch_qrcode()
        self.assertEqual(len(self.calls), 1)


class VerifyPin(LoginCase):
    """ILINK_LOGIN_VERIFY_PIN: ask for the phone PIN up front, as the official
    client's `verifyPin` does — the QR request then carries
    bot_spam_business_data = base64('{"verify_pin":1}')."""

    DATA = "eyJ2ZXJpZnlfcGluIjoxfQ=="   # the value the official release notes give

    def fetch(self, env=None):
        self.qrcodes = [{"qrcode": "Q1", "qrcode_img_content": ""}]
        with mock.patch.dict(os.environ, env or {}):
            if env is None:
                os.environ.pop("ILINK_LOGIN_VERIFY_PIN", None)
            return ilink._fetch_qrcode()

    def test_the_constant_is_the_documented_value_and_decodes_back(self):
        import base64
        self.assertEqual(ilink._VERIFY_PIN_BUSINESS_DATA, self.DATA)
        self.assertEqual(json.loads(base64.b64decode(self.DATA)), {"verify_pin": 1})
        self.assertEqual(base64.b64decode(self.DATA), b'{"verify_pin":1}')

    def test_off_by_default_nothing_is_added(self):
        self.fetch()
        self.assertEqual(self.calls[0].body, {"local_token_list": []})

    def test_the_words_that_switch_it_on(self):
        for word in ("1", "true", "TRUE", "yes", "on", " On ", "1\n"):
            with self.subTest(word=word):
                self.calls.clear()
                self.fetch({"ILINK_LOGIN_VERIFY_PIN": word})
                self.assertEqual(self.calls[0].body,
                                 {"local_token_list": [],
                                  "bot_spam_business_data": self.DATA})

    def test_other_words_leave_it_off(self):
        for word in ("", " ", "0", "false", "no", "off", "2", "enable", "yes please"):
            with self.subTest(word=word):
                self.calls.clear()
                self.fetch({"ILINK_LOGIN_VERIFY_PIN": word})
                self.assertEqual(self.calls[0].body, {"local_token_list": []})

    def test_still_a_post_to_the_same_endpoint_without_a_token(self):
        # (a saved login must not leak into the request for a new one)
        self.write_json("session.json", {"bot_token": "tok-old"})
        self.fetch({"ILINK_LOGIN_VERIFY_PIN": "1"})
        c = self.calls[0]
        self.assertEqual((c.method, c.path),
                         ("POST", "ilink/bot/get_bot_qrcode?bot_type=3"))
        self.assertIsNone(c.token)

    def test_a_refused_post_is_not_papered_over_with_a_plain_get(self):
        # The GET cannot carry the request: a code that quietly lacked the PIN
        # check would be a downgrade of the check that was asked for.
        self.script = [urllib.error.HTTPError("u", 405, "Method Not Allowed", {}, None)]
        with mock.patch.dict(os.environ, {"ILINK_LOGIN_VERIFY_PIN": "1"}):
            with self.assertRaises(urllib.error.HTTPError):
                ilink._fetch_qrcode()
        self.assertEqual([c.method for c in self.calls], ["POST"])

    def test_an_answer_without_a_code_is_not_retried_as_a_get_either(self):
        self.script = [{"ret": -1, "errmsg": "bad method"}]
        with mock.patch.dict(os.environ, {"ILINK_LOGIN_VERIFY_PIN": "1"}):
            data = ilink._fetch_qrcode()
        self.assertEqual(data, {"ret": -1, "errmsg": "bad method"})
        self.assertEqual([c.method for c in self.calls], ["POST"])
        with self.assertRaises(ValueError):          # the caller's clean QR_FAILED
            ilink._print_qrcode(data)

    def test_the_default_still_falls_back_to_get(self):
        self.script = [urllib.error.HTTPError("u", 405, "Method Not Allowed", {}, None),
                       {"qrcode": "Q2", "qrcode_img_content": ""}]
        with mock.patch.dict(os.environ):
            os.environ.pop("ILINK_LOGIN_VERIFY_PIN", None)
            self.assertEqual(ilink._fetch_qrcode()["qrcode"], "Q2")
        self.assertEqual([c.method for c in self.calls], ["POST", "GET"])

    def test_a_refreshed_code_asks_for_the_pin_too(self):
        self.qrcodes = [{"qrcode": "QR-A-0000000000", "qrcode_img_content": ""},
                        {"qrcode": "QR-B-1111111111", "qrcode_img_content": ""}]
        self.statuses = [{"status": "expired"}, dict(self.CONFIRMED)]
        with mock.patch.dict(os.environ, {"ILINK_LOGIN_VERIFY_PIN": "1"}):
            rc, out, _ = self.run_cmd(ilink.cmd_login_new, 10)
        self.assertEqual(rc, 0, out)
        bodies = [c.body for c in self.calls if "get_bot_qrcode" in c.path]
        self.assertEqual(len(bodies), 2)
        for body in bodies:
            self.assertEqual(body["bot_spam_business_data"], self.DATA)

    def test_the_answering_side_does_not_depend_on_the_switch(self):
        # need_verifycode is answered whether or not the PIN was forced
        def asks(call):
            if "verify_code=482913" in call.path:
                return {"status": "scaned"}
            self.asked.append(1)
            return {"status": "need_verifycode"}
        self.qrcodes = [{"qrcode": "QR-A-0000000000", "qrcode_img_content": ""}]
        self.statuses = [{"status": "scaned"}, asks, asks, dict(self.CONFIRMED)]
        with mock.patch.dict(os.environ, {"ILINK_LOGIN_VERIFY_PIN": "1"}), \
                self.late_pin("482913"):
            rc, out, _ = self.run_cmd(ilink.cmd_login_new, 10)
        self.assertEqual(rc, 0, out)
        self.assertIn("LOGIN_PIN_ACCEPTED", out)
        self.assertNotIn("482913", out)


class VerifyPinCli(BridgeCase):
    """`--verify-pin` on `qrcode` and `login --new` forces the request for
    that command only, and puts the environment back afterwards."""

    VAR = "ILINK_LOGIN_VERIFY_PIN"

    def dispatch(self, *argv, env=None):
        seen = []

        def spy(name):
            return lambda *a: seen.append((name, *a, os.environ.get(self.VAR))) or 0
        with mock.patch.dict(os.environ, env or {}), \
                mock.patch.object(ilink, "cmd_qrcode", spy("qrcode")), \
                mock.patch.object(ilink, "cmd_login_new", spy("new")):
            if env is None:
                os.environ.pop(self.VAR, None)
            rc, _out, err = self.run_cmd(ilink.main, ["ilink.py", *argv])
            after = os.environ.get(self.VAR)
        return rc, seen, err, after

    def test_qrcode_flag_is_on_during_the_command_and_gone_after(self):
        rc, seen, _err, after = self.dispatch("qrcode", "--verify-pin")
        self.assertEqual((rc, seen, after), (0, [("qrcode", "1")], None))

    def test_qrcode_without_the_flag_is_untouched(self):
        rc, seen, _err, after = self.dispatch("qrcode")
        self.assertEqual((rc, seen, after), (0, [("qrcode", None)], None))

    def test_login_new_flag_in_any_position(self):
        for args, wait in ((("--new", "--verify-pin"), 300),
                           (("--new", "--verify-pin", "7"), 7),
                           (("--new", "7", "--verify-pin"), 7)):
            with self.subTest(args=args):
                rc, seen, _err, after = self.dispatch("login", *args)
                self.assertEqual((rc, seen, after), (0, [("new", wait, "1")], None))

    def test_login_new_without_the_flag_is_untouched(self):
        rc, seen, _err, after = self.dispatch("login", "--new", "7")
        self.assertEqual((rc, seen, after), (0, [("new", 7, None)], None))

    def test_a_value_set_in_the_environment_is_restored_not_deleted(self):
        for before in ("0", "on", ""):
            with self.subTest(before=before):
                rc, seen, _err, after = self.dispatch(
                    "login", "--new", "--verify-pin", env={self.VAR: before})
                self.assertEqual((rc, seen[0][-1], after), (0, "1", before))

    def test_the_flag_does_not_count_as_the_wait(self):
        rc, seen, err, after = self.dispatch("login", "--new", "--verify-pin", "x")
        self.assertEqual((rc, seen, after), (2, [], None))
        self.assertIn("usage: ilink.py login --new [wait_secs] [--verify-pin]", err)

    def test_the_environment_is_restored_when_the_command_raises(self):
        def boom(*_a):
            raise RuntimeError("boom")
        with mock.patch.dict(os.environ), \
                mock.patch.object(ilink, "cmd_qrcode", boom):
            os.environ.pop(self.VAR, None)
            with self.assertRaises(RuntimeError):
                ilink.main(["ilink.py", "qrcode", "--verify-pin"])
            self.assertNotIn(self.VAR, os.environ)


class Confirmed(LoginCase):
    def test_ids_are_saved(self):
        self.statuses = [dict(self.CONFIRMED)]
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertIn("LOGIN_OK", out)
        s = self.read_json("session.json")
        self.assertEqual(s["bot_token"], "tok-new")
        self.assertEqual(s["ilink_bot_id"], "bot-1@im.bot")
        self.assertEqual(s["ilink_user_id"], "scanner-1@im.wechat")
        self.assertEqual(s["baseurl"], "https://x.weixin.qq.com")

    def test_a_relogin_without_ids_drops_the_old_ones(self):
        self.write_json("session.json", {"bot_token": "old", "ilink_user_id": "old-user"})
        self.statuses = [{"status": "confirmed", "bot_token": "tok-2"}]
        rc, _ = self.login()
        self.assertEqual(rc, 0)
        s = self.read_json("session.json")
        self.assertEqual(s["bot_token"], "tok-2")
        self.assertNotIn("ilink_user_id", s)

    def test_confirmed_without_a_token_fails_cleanly(self):
        self.statuses = [{"status": "confirmed"}]
        rc, out = self.login()
        self.assertEqual(rc, 1)
        self.assertIn("LOGIN_FAILED:no_token", out)
        self.assertNotIn("bot_token", self.read_json("session.json"))

    def test_confirmed_with_a_blank_token_fails_cleanly(self):
        for tok in ("", "  ", None, 5, ["x"]):
            self.statuses = [{"status": "confirmed", "bot_token": tok}]
            rc, out = self.login()
            self.assertEqual(rc, 1, tok)
            self.assertIn("LOGIN_FAILED:no_token", out)

    def test_a_response_that_is_not_an_object_is_retried(self):
        self.statuses = [["nope"], "nope", None, dict(self.CONFIRMED)]
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("STATUS_ERROR:unexpected response"), 3)


class BindedRedirect(LoginCase):
    def test_already_bound_with_a_saved_session_is_a_noop_success(self):
        self.write_json("session.json", {"bot_token": "keep-me", "cursor": "C"})
        self.statuses = [{"status": "binded_redirect"}]
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertIn("LOGIN_ALREADY_BOUND", out)
        self.assertNotIn("LOGIN_OK", out)
        self.assertEqual(self.read_json("session.json"),
                         {"bot_token": "keep-me", "cursor": "C"})

    def test_already_bound_without_a_saved_session_cannot_log_in(self):
        self.statuses = [{"status": "binded_redirect"}]
        rc, out = self.login()
        self.assertEqual(rc, 1)
        self.assertIn("LOGIN_FAILED:binded_no_token", out)

    def test_with_a_token_in_the_response_it_is_a_login(self):
        self.statuses = [{"status": "binded_redirect", "bot_token": "tok-b"}]
        rc, out = self.login()
        self.assertEqual(rc, 0)
        self.assertIn("LOGIN_OK", out)
        self.assertEqual(self.read_json("session.json")["bot_token"], "tok-b")

    def test_the_old_binded_status_is_unchanged(self):
        self.write_json("session.json", {"bot_token": "saved"})
        self.statuses = [{"status": "binded"}]
        rc, out = self.login()
        self.assertEqual(rc, 1)   # legacy behaviour: not the official status
        self.assertIn("LOGIN_FAILED:binded_no_token", out)


class Pin(LoginCase):
    def setUp(self):
        super().setUp()
        self.on_ask = None   # called (once per ask) when the server asks

    def accepted_flow(self, digits="482913"):
        """wait, scaned, need_verifycode, (digits sent) scaned, confirmed."""
        def asks(call):
            if f"verify_code={digits}" in call.path:
                return {"status": "scaned"}
            self.asked.append(1)
            if self.on_ask:
                self.on_ask()
            return {"status": "need_verifycode"}
        self.statuses = [{"status": "wait"}, {"status": "scaned"}, asks, asks,
                         dict(self.CONFIRMED)]

    def test_pin_queued_before_login_is_used_and_consumed(self):
        self.accepted_flow()
        rc, out, _ = self.run_cmd(ilink.cmd_login_pin, "482 913")
        self.assertEqual((rc, out.strip()), (0, "LOGIN_PIN_QUEUED"))
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        for marker in ("LOGIN_PIN_REQUIRED", "LOGIN_PIN_ACCEPTED", "LOGIN_OK"):
            self.assertIn(marker, out)
        self.assertNotIn("LOGIN_PIN_WRONG", out)
        self.assertNotIn("482913", out, "the PIN must never be printed")
        paths = [c.path for c in self.status_calls()]
        self.assertEqual(len(paths), 5)
        self.assertNotIn("verify_code", paths[2])      # asked without digits
        self.assertTrue(paths[3].endswith("&verify_code=482913"), paths[3])
        self.assertNotIn("verify_code", paths[4])      # dropped once accepted
        self.assertFalse(os.path.exists(ilink._login_pin_path()))

    def test_pin_arriving_while_login_waits(self):
        self.accepted_flow("135790")
        with self.late_pin("135790"):
            rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.asked), 1)
        self.assertIn("LOGIN_PIN_REQUIRED", out)
        self.assertIn("LOGIN_PIN_ACCEPTED", out)
        self.assertNotIn("135790", out)

    def test_wrong_pin_asks_again(self):
        def asks(call):
            if "verify_code=111111" in call.path:
                self.queue_pin("222222")   # the user reads the phone again
                return {"status": "need_verifycode"}   # still asking: wrong
            if "verify_code=222222" in call.path:
                return {"status": "scaned"}
            return {"status": "need_verifycode"}
        self.statuses = [asks, asks, asks, dict(self.CONFIRMED)]
        self.queue_pin("111111")
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("LOGIN_PIN_REQUIRED"), 1)
        self.assertEqual(out.count("LOGIN_PIN_WRONG"), 1)
        self.assertEqual(out.count("LOGIN_PIN_ACCEPTED"), 1)
        self.assertNotIn("111111", out)
        self.assertNotIn("222222", out)

    def test_any_status_containing_need_verifycode_asks(self):
        def asks(call):
            return ({"status": "confirmed_but_need_verifycode"}
                    if "verify_code=" not in call.path else dict(self.CONFIRMED))
        self.statuses = [asks, asks]
        self.queue_pin("9999")
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertIn("LOGIN_PIN_REQUIRED", out)

    def test_no_pin_means_the_login_times_out(self):
        self.statuses = [{"status": "need_verifycode"}]
        rc, out = self.login(wait=1)
        self.assertEqual(rc, 1)
        self.assertIn("LOGIN_PIN_REQUIRED", out)
        self.assertIn("LOGIN_TIMEOUT", out)
        self.assertEqual(len(self.status_calls()), 1,
                         "must not hammer the server while waiting for digits")

    def test_a_pin_that_lands_at_the_deadline_is_still_used(self):
        # The file is looked at once more before giving up, so digits that
        # arrive in the last instant are not thrown away.
        past = time.monotonic() - 1
        self.queue_pin("123456")
        pin, _, _ = self.run_cmd(ilink._login_wait_pin, past, False)
        self.assertEqual(pin, "123456")
        pin, _, _ = self.run_cmd(ilink._login_wait_pin, past, False)
        self.assertIsNone(pin)

    def test_stale_pin_file_is_ignored_and_removed(self):
        self.write_json(ilink.LOGIN_PIN_FILE_NAME,
                        {"pin": "123456",
                         "at": time.time() - ilink.LOGIN_PIN_MAX_AGE_SECS - 5})
        self.assertIsNone(ilink._take_login_pin())
        self.assertFalse(os.path.exists(ilink._login_pin_path()))

    def test_pin_from_the_future_or_garbage_is_ignored(self):
        for payload in ({"pin": "123456", "at": time.time() + 3600},
                        {"pin": "12ab56", "at": time.time()},
                        {"pin": "12", "at": time.time()},
                        {"pin": 123456, "at": time.time()},
                        {"at": time.time()}, {"pin": "123456"}, [1, 2], "x"):
            self.write_json(ilink.LOGIN_PIN_FILE_NAME, payload)
            self.assertIsNone(ilink._take_login_pin(), payload)
        with open(ilink._login_pin_path(), "w") as f:
            f.write("{not json")
        self.assertIsNone(ilink._take_login_pin())

    def test_pin_is_claimed_exactly_once(self):
        self.queue_pin("123456")
        self.assertEqual(ilink._take_login_pin(), "123456")
        self.assertIsNone(ilink._take_login_pin())
        leftovers = [n for n in os.listdir(self.bridge) if "login_pin" in n]
        self.assertEqual(leftovers, [])

    def test_pin_file_is_private(self):
        self.queue_pin("123456")
        if os.name == "posix":
            mode = os.stat(ilink._login_pin_path()).st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_invalid_pins_are_refused_before_anything_is_written(self):
        for bad in ("", "abc", "12", "1234567890123", "12 3x",
                    "\u0663\u0663\u0663\u0663", "12;34"):
            rc, out, _ = self.run_cmd(ilink.cmd_login_pin, bad)
            self.assertEqual(rc, 2, bad)
            self.assertIn("LOGIN_PIN_INVALID", out)
            self.assertFalse(os.path.exists(ilink._login_pin_path()), bad)

    def test_pin_normalisation(self):
        self.assertEqual(ilink._normalize_pin(" 482-913\n"), "482913")
        self.assertEqual(ilink._normalize_pin("0042"), "0042")  # zeros survive
        self.assertEqual(ilink._normalize_pin(None), "")
        self.assertEqual(ilink._normalize_pin(482913), "")

    def test_main_joins_split_digits(self):
        rc, _, _ = self.run_cmd(ilink.main, ["ilink.py", "login-pin", "482", "913"])
        self.assertEqual(rc, 0)
        self.assertEqual(ilink._take_login_pin(), "482913")
        rc, _, _ = self.run_cmd(ilink.main, ["ilink.py", "login-pin"])
        self.assertEqual(rc, 2)

    # -- a terminal on stdin ------------------------------------------------
    def test_terminal_prompt_like_the_official_client(self):
        self.accepted_flow("654321")
        sys.stdin = FakeTTY(["12ab\n", "\n", "654321\n"])  # setUp restores it
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("LOGIN_PIN_INVALID"), 1)  # "12ab", not "\n"
        self.assertIn("LOGIN_PIN_ACCEPTED", out)

    def test_terminal_eof_falls_back_to_the_pin_file(self):
        self.accepted_flow("777000")
        tty = FakeTTY([])   # EOF at once: nobody is typing
        sys.stdin = tty
        with self.late_pin("777000"):
            rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.asked, [1])
        self.assertEqual(tty.reads, 1, "after EOF the terminal is left alone")

    def test_an_unusable_stdin_is_treated_as_no_terminal(self):
        class NoIsatty:
            def isatty(self):
                raise ValueError("I/O operation on closed file")

        class BrokenRead(FakeTTY):
            def readline(self):
                self.reads += 1
                raise OSError("EIO")
        for stdin in (None, NoIsatty(), BrokenRead([])):
            with self.subTest(stdin=type(stdin).__name__):
                self.asked.clear()
                self.accepted_flow("246810")
                sys.stdin = stdin
                with self.late_pin("246810"):
                    rc, out = self.login()
                self.assertEqual(rc, 0, out)

    def open_pty(self):
        if not hasattr(os, "openpty"):
            self.skipTest("needs a POSIX pseudo-terminal")
        try:
            master, slave = os.openpty()
        except OSError as e:
            self.skipTest(f"no pseudo-terminal here: {e}")
        self.addCleanup(os.close, master)
        tty = os.fdopen(slave, "r")
        self.addCleanup(tty.close)
        self.assertTrue(tty.isatty())
        # A regression that blocks in readline() must fail the test, not hang
        # the whole suite: after a while a blank line is typed for it.
        nudge = threading.Timer(15, os.write, args=(master, b"\n"))
        nudge.daemon = True
        nudge.start()
        self.addCleanup(nudge.cancel)
        return master, tty

    def test_real_pty_nobody_typing_still_sees_the_pin_file(self):
        # What an agent harness does: run `login` on a PTY and deliver the
        # digits with `login-pin` from another command. A blocking readline()
        # would sit there until the deadline.
        _, tty = self.open_pty()
        self.accepted_flow("135792")

        def deliver_later():
            timer = threading.Timer(0.8, self.write_pin_file, args=("135792",))
            timer.daemon = True
            self.addCleanup(timer.cancel)
            timer.start()
        self.on_ask = deliver_later
        sys.stdin = tty
        t0 = time.monotonic()
        rc, out = self.login(wait=30)
        self.assertEqual(rc, 0, out)
        self.assertLess(time.monotonic() - t0, 10, "must not block on the terminal")
        self.assertIn("LOGIN_PIN_ACCEPTED", out)

    def test_real_pty_digits_typed_by_a_person(self):
        master, tty = self.open_pty()
        self.accepted_flow("864209")
        sys.stdin = tty
        os.write(master, b"864209\n")
        rc, out = self.login(wait=30)
        self.assertEqual(rc, 0, out)
        self.assertIn("LOGIN_PIN_ACCEPTED", out)
        self.assertTrue(self.status_calls()[3].path.endswith("&verify_code=864209"))

    def test_the_old_guessed_verify_flow_still_works(self):
        # test_login_completion.test_verify_code_resubmitted covers the
        # stdin variant; this pins that the new branch did not swallow it.
        self.statuses = [{"status": "verify_code", "need_verify_code": True},
                         dict(self.CONFIRMED)]
        sys.stdin = io.StringIO("555444\n")
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertIn("VERIFY_CODE_REQUIRED", out)
        self.assertTrue(self.status_calls()[1].path.endswith("&verify_code=555444"))


class Blocked(LoginCase):
    def test_blocked_refreshes_the_qr_code_and_drops_the_digits(self):
        self.queue_pin("123456")
        self.qrcodes = [{"qrcode": "QR-2", "qrcode_img_content": ""}]

        def ask_then_block(call):
            return ({"status": "verify_code_blocked"}
                    if "verify_code=123456" in call.path
                    else {"status": "need_verifycode"})
        self.statuses = [ask_then_block, ask_then_block,
                         {"status": "scaned"}, dict(self.CONFIRMED)]
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertIn("LOGIN_PIN_BLOCKED", out)
        self.assertIn("QR_CODE:QR-2", out)
        self.assertEqual(len(self.calls_to("/get_bot_qrcode")), 1)
        later = [c.path for c in self.status_calls()][2:]
        self.assertTrue(all("qrcode=QR-2" in p for p in later), later)
        self.assertTrue(all("verify_code" not in p for p in later), later)

    def test_blocked_forever_gives_up_after_three_refreshes(self):
        self.statuses = [{"status": "verify_code_blocked"}] * 6
        rc, out = self.login()
        self.assertEqual(rc, 1)
        self.assertIn("LOGIN_FAILED:verify_code_blocked", out)
        self.assertEqual(len(self.calls_to("/get_bot_qrcode")), 3)

    def test_expired_message_is_unchanged(self):
        self.statuses = [{"status": "expired"}] * 6
        rc, out = self.login()
        self.assertEqual(rc, 1)
        self.assertIn("LOGIN_FAILED:expired", out)


class ScanRedirect(LoginCase):
    def polled_bases(self):
        return [c.extra.get("base_url") for c in self.status_calls()]

    def test_polling_moves_to_the_redirect_host(self):
        self.statuses = [{"status": "scaned_but_redirect",
                          "redirect_host": "SZ.weixin.qq.com"},
                         {"status": "scaned"}, dict(self.CONFIRMED)]
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertIn("LOGIN_REDIRECT_HOST:sz.weixin.qq.com", out)
        self.assertEqual(self.polled_bases(),
                         [None, "https://sz.weixin.qq.com", "https://sz.weixin.qq.com"])

    def test_missing_redirect_host_keeps_the_current_host(self):
        self.statuses = [{"status": "scaned_but_redirect"}, dict(self.CONFIRMED)]
        rc, out = self.login()
        self.assertEqual(rc, 0)
        self.assertEqual(self.polled_bases(), [None, None])

    def test_hosts_outside_the_allowlist_are_refused(self):
        for bad in ("evil.example.com", "qq.com.evil.net", "evilqq.com",
                    "weixin.qq.com@evil.com", "10.0.0.1", "localhost",
                    "sz.weixin.qq.com:8443", "sz.weixin.qq.com/path",
                    "https://sz.weixin.qq.com", "a b.qq.com", "", " ", 5, None,
                    ["x.qq.com"], "x.qq.com\r\nHost: evil", "-x.qq.com", ".qq.com"):
            self.calls.clear()
            self.statuses = [{"status": "scaned_but_redirect", "redirect_host": bad},
                             dict(self.CONFIRMED)]
            rc, out = self.login()
            self.assertEqual(rc, 0, (bad, out))
            self.assertEqual(self.polled_bases(), [None, None], bad)
            if isinstance(bad, str) and bad.strip():
                self.assertIn("LOGIN_REDIRECT_REFUSED", out, bad)
                self.assertNotIn("\r", out)

    def test_the_operator_can_extend_the_allowlist(self):
        os.environ["ILINK_HOST_ALLOW"] = "corp.example.org, .other.example.net"
        self.statuses = [{"status": "scaned_but_redirect", "redirect_host": "idc1.corp.example.org"},
                         dict(self.CONFIRMED)]
        rc, out = self.login()
        self.assertEqual(rc, 0)
        self.assertEqual(self.polled_bases()[1], "https://idc1.corp.example.org")

    def test_a_refreshed_qr_code_starts_at_the_fixed_host_again(self):
        self.statuses = [{"status": "scaned_but_redirect", "redirect_host": "sz.weixin.qq.com"},
                         {"status": "expired"}, dict(self.CONFIRMED)]
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.polled_bases(), [None, "https://sz.weixin.qq.com", None])

    def test_pin_polls_follow_the_redirect_host_too(self):
        self.queue_pin("123456")
        self.statuses = [{"status": "scaned_but_redirect", "redirect_host": "sz.weixin.qq.com"},
                         {"status": "need_verifycode"},
                         {"status": "scaned"}, dict(self.CONFIRMED)]
        rc, out = self.login()
        self.assertEqual(rc, 0, out)
        calls = self.status_calls()
        self.assertTrue(calls[2].path.endswith("&verify_code=123456"))
        self.assertEqual(calls[2].extra.get("base_url"), "https://sz.weixin.qq.com")


class LoginNew(LoginCase):
    """`login --new`: the whole login in one command. The QR code's id stays
    inside the process, so it works when output is a pipe (where `qrcode`
    prints only a prefix of the id, on purpose)."""

    FULL_ID = "QR-FULL-ID-0123456789abcdef"
    PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
           "AAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")

    def setUp(self):
        super().setUp()
        self.qrcodes = [{"qrcode": self.FULL_ID, "qrcode_img_content": self.PNG}]

    def login_new(self, wait=10):
        rc, out, _ = self.run_cmd(ilink.cmd_login_new, wait)
        return rc, out

    def test_fetch_print_wait_save_in_one_go(self):
        self.statuses = [{"status": "wait"}, {"status": "scaned"},
                         dict(self.CONFIRMED)]
        rc, out = self.login_new()
        self.assertEqual(rc, 0, out)
        lines = out.splitlines()
        marks = [next(i for i, ln in enumerate(lines) if ln.startswith(p))
                 for p in ("QR_IMAGE:", "LOGIN_WAITING:10", "SCAN_STATUS:wait",
                           "LOGIN_OK")]
        self.assertEqual(marks, sorted(marks), out)
        self.assertEqual(self.read_json("session.json")["bot_token"], "tok-new")
        self.assertTrue(os.path.exists(self.path("qrcode.png")))

    def test_the_code_is_requested_like_the_two_step_flow_does(self):
        self.statuses = [dict(self.CONFIRMED)]
        self.login_new()
        first = self.calls[0]
        self.assertEqual((first.method, first.path),
                         ("POST", "ilink/bot/get_bot_qrcode?bot_type=3"))
        self.assertEqual(first.body, {"local_token_list": []})

    def test_the_full_id_drives_the_polls_but_is_not_printed_on_a_pipe(self):
        self.statuses = [dict(self.CONFIRMED)]
        rc, out = self.login_new()
        self.assertEqual(rc, 0, out)
        self.assertNotIn(self.FULL_ID, out)
        self.assertIn("QR_CODE:QR-FULL-...", out)
        self.assertTrue(
            self.status_calls()[0].path.endswith("qrcode=" + self.FULL_ID),
            self.status_calls()[0].path)

    def test_the_wait_is_the_one_asked_for(self):
        # (a confirmation is on offer: a login that waited longer than asked
        # would find it and succeed)
        self.statuses = [dict(self.CONFIRMED)]
        rc, out = self.login_new(wait=0)
        self.assertEqual(rc, 1)
        self.assertIn("LOGIN_WAITING:0", out)
        self.assertIn("LOGIN_TIMEOUT", out)
        self.assertEqual(self.status_calls(), [])
        self.assertNotIn("bot_token", self.read_json("session.json"))

    def test_a_code_that_cannot_be_fetched_is_a_clean_failure(self):
        self.script = [urllib.error.URLError("network down")]
        rc, out = self.login_new()
        self.assertEqual(rc, 1)
        self.assertIn("QR_FAILED:URLError", out)
        self.assertNotIn("LOGIN_WAITING", out)
        self.assertEqual(self.status_calls(), [])

    def test_an_answer_without_a_usable_code_is_a_clean_failure(self):
        self.qrcodes = [{"ret": 0}, {"ret": 0}]   # neither the POST nor the GET
        rc, out = self.login_new()
        self.assertEqual(rc, 1)
        self.assertIn("QR_FAILED:ValueError", out)
        self.assertNotIn("LOGIN_WAITING", out)
        self.assertEqual(self.status_calls(), [])

    def test_the_pin_step_works_inside_the_one_command(self):
        def asks(call):
            if "verify_code=482913" in call.path:
                return {"status": "scaned"}
            self.asked.append(1)
            return {"status": "need_verifycode"}
        self.statuses = [{"status": "wait"}, {"status": "scaned"}, asks, asks,
                         dict(self.CONFIRMED)]
        with self.late_pin("482913"):
            rc, out = self.login_new()
        self.assertEqual(rc, 0, out)
        for marker in ("LOGIN_WAITING", "LOGIN_PIN_REQUIRED",
                       "LOGIN_PIN_ACCEPTED", "LOGIN_OK"):
            self.assertIn(marker, out)
        self.assertNotIn("482913", out, "the PIN must never be printed")

    def test_a_refreshed_code_is_shown_and_followed(self):
        self.qrcodes = [
            {"qrcode": "QR-A-0000000000", "qrcode_img_content": self.PNG},
            {"qrcode": "QR-B-1111111111", "qrcode_img_content": self.PNG}]
        self.statuses = [{"status": "expired"}, dict(self.CONFIRMED)]
        rc, out = self.login_new()
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("QR_IMAGE:"), 2)
        paths = [c.path for c in self.status_calls()]
        self.assertTrue(paths[0].endswith("qrcode=QR-A-0000000000"), paths)
        self.assertTrue(paths[1].endswith("qrcode=QR-B-1111111111"), paths)

    class Spy(io.StringIO):
        """A pipe: what a reader can see is what has been flushed."""
        flushed = ""

        def flush(self):
            self.flushed = self.getvalue()

    def test_the_image_path_reaches_a_pipe_reader_at_once(self):
        # A reader waiting on a pipe sees nothing of block-buffered output,
        # and the person has to scan before anything else can happen.
        spy = self.Spy()
        with mock.patch.object(sys, "stdout", spy):
            ilink._print_qrcode({"qrcode": self.FULL_ID,
                                 "qrcode_img_content": self.PNG})
        self.assertIn("QR_IMAGE:", spy.flushed)
        self.assertIn("QR_CODE:", spy.flushed)

    def test_everything_is_out_before_the_first_poll_blocks(self):
        # The first status request is a long poll (up to 35 s): by then the
        # reader must already have the image path and the waiting line.
        spy, seen = self.Spy(), {}

        def first_poll(call):
            seen["visible"] = spy.flushed
            return dict(self.CONFIRMED)
        self.statuses = [first_poll]
        with mock.patch.object(sys, "stdout", spy):
            rc = ilink.cmd_login_new(10)
        self.assertEqual(rc, 0)
        self.assertIn("QR_IMAGE:", seen["visible"])
        self.assertIn("LOGIN_WAITING:10", seen["visible"])


class LoginNewCli(BridgeCase):
    """Dispatch: `login --new [wait_secs]` is new; `login <qrcode> [wait]` and
    the bare-`login` usage error are exactly as before."""

    def dispatch(self, *args):
        seen = []
        with mock.patch.object(
                ilink, "cmd_login_new",
                lambda wait=300: seen.append(("new", wait)) or 0), \
                mock.patch.object(
                    ilink, "cmd_login",
                    lambda qr, wait=300: seen.append(("old", qr, wait)) or 0):
            rc, _out, err = self.run_cmd(ilink.main, ["ilink.py", "login", *args])
        return rc, seen, err

    def test_new_with_the_default_and_with_a_wait(self):
        self.assertEqual(self.dispatch("--new")[:2], (0, [("new", 300)]))
        self.assertEqual(self.dispatch("--new", "7")[:2], (0, [("new", 7)]))
        self.assertEqual(self.dispatch("--new", "0")[:2], (0, [("new", 0)]))

    def test_a_bad_wait_is_a_usage_error_and_runs_nothing(self):
        for bad in ("x", "-1", "1.5", ""):
            with self.subTest(wait=bad):
                rc, seen, err = self.dispatch("--new", bad)
                self.assertEqual((rc, seen), (2, []))
                self.assertIn("usage: ilink.py login --new [wait_secs]", err)

    def test_new_takes_no_qrcode_argument(self):
        rc, seen, err = self.dispatch("--new", "QR-1")
        self.assertEqual((rc, seen), (2, []))
        self.assertIn("login --new [wait_secs]", err)

    def test_only_the_exact_flag_selects_the_new_flow(self):
        # everything else stays what it always was: a QR code id
        for odd in ("--newer", "--new-x", "--NEW", "-new", "new"):
            with self.subTest(first=odd):
                self.assertEqual(self.dispatch(odd)[:2],
                                 (0, [("old", odd, 300)]))

    def test_the_two_step_form_is_unchanged(self):
        self.assertEqual(self.dispatch("QR-1")[:2], (0, [("old", "QR-1", 300)]))
        self.assertEqual(self.dispatch("QR-1", "5")[:2],
                         (0, [("old", "QR-1", 5)]))
        rc, seen, err = self.dispatch("QR-1", "x")
        self.assertEqual((rc, seen), (2, []))
        self.assertIn("usage: ilink.py login <qrcode> [wait_secs]", err)

    def test_bare_login_is_still_a_usage_error(self):
        rc, seen, err = self.dispatch()
        self.assertEqual((rc, seen), (2, []))
        self.assertIn("usage: ilink.py login <qrcode> [wait_secs]", err)


class ApiOrigin(BridgeCase):
    """api() URL rules, one level above the socket."""

    def setUp(self):
        super().setUp()
        self.urls = []

        def fake_http_json(method, url, data, hdrs, timeout, idempotent):
            self.urls.append(url)
            return {"code": 0}
        p = mock.patch.object(ilink, "_http_json", fake_http_json)
        p.start()
        self.addCleanup(p.stop)

    def url_for(self, path, **kw):
        self.urls.clear()
        REAL_API("POST", path, {}, token="t", **kw)
        return self.urls[0]

    def set_baseurl(self, value):
        s = self.read_json("session.json")
        s["baseurl"] = value
        self.write_json("session.json", s)

    DEFAULT = "https://ilinkai.weixin.qq.com"

    def test_default(self):
        self.assertEqual(self.url_for("ilink/bot/getupdates"),
                         self.DEFAULT + "/ilink/bot/getupdates")

    def test_a_valid_saved_baseurl_is_used_for_api_calls(self):
        self.set_baseurl("https://hk.weixin.qq.com")
        self.assertEqual(self.url_for("ilink/bot/getupdates"),
                         "https://hk.weixin.qq.com/ilink/bot/getupdates")
        self.assertEqual(self.url_for("ilink/bot/sendmessage"),
                         "https://hk.weixin.qq.com/ilink/bot/sendmessage")

    def test_trailing_slash_and_case_are_normalised(self):
        self.set_baseurl("https://HK.Weixin.QQ.com/")
        self.assertEqual(self.url_for("ilink/bot/getconfig"),
                         "https://hk.weixin.qq.com/ilink/bot/getconfig")

    def test_login_endpoints_always_start_at_the_fixed_host(self):
        self.set_baseurl("https://hk.weixin.qq.com")
        self.assertEqual(self.url_for("ilink/bot/get_bot_qrcode?bot_type=3"),
                         self.DEFAULT + "/ilink/bot/get_bot_qrcode?bot_type=3")
        self.assertEqual(self.url_for("ilink/bot/get_qrcode_status?qrcode=x"),
                         self.DEFAULT + "/ilink/bot/get_qrcode_status?qrcode=x")

    def test_an_explicit_base_url_wins(self):
        self.set_baseurl("https://hk.weixin.qq.com")
        self.assertEqual(self.url_for("ilink/bot/get_qrcode_status?qrcode=x",
                                      base_url="https://sz.weixin.qq.com"),
                         "https://sz.weixin.qq.com/ilink/bot/get_qrcode_status?qrcode=x")

    def test_unsafe_saved_baseurls_are_ignored(self):
        for bad in ("http://hk.weixin.qq.com", "https://evil.example.com",
                    "https://hk.weixin.qq.com:8443", "https://hk.weixin.qq.com/c2c",
                    "https://u:p@hk.weixin.qq.com", "https://hk.weixin.qq.com?x=1",
                    "https://qq.com.evil.net", "https://10.1.2.3", "ftp://hk.weixin.qq.com",
                    "", "   ", None, 5, ["https://hk.weixin.qq.com"], "hk.weixin.qq.com",
                    "https://hk.weixin.qq.com#frag", "https://"):
            self.set_baseurl(bad)
            self.assertEqual(self.url_for("ilink/bot/getupdates"),
                             self.DEFAULT + "/ilink/bot/getupdates", bad)

    def test_port_443_is_fine(self):
        self.set_baseurl("https://hk.weixin.qq.com:443")
        self.assertEqual(self.url_for("ilink/bot/getupdates"),
                         "https://hk.weixin.qq.com/ilink/bot/getupdates")

    def test_kill_switch(self):
        self.set_baseurl("https://hk.weixin.qq.com")
        os.environ["ILINK_USE_SESSION_BASEURL"] = "0"
        self.assertEqual(self.url_for("ilink/bot/getupdates"),
                         self.DEFAULT + "/ilink/bot/getupdates")

    def test_an_operator_override_beats_the_saved_baseurl(self):
        self.set_baseurl("https://hk.weixin.qq.com")
        ilink.BASE_URL = "http://127.0.0.1:9999"
        self.assertEqual(self.url_for("ilink/bot/getupdates"),
                         "http://127.0.0.1:9999/ilink/bot/getupdates")

    def test_the_cache_follows_the_file(self):
        self.set_baseurl("https://hk.weixin.qq.com")
        self.assertIn("hk.weixin", self.url_for("ilink/bot/getupdates"))
        self.set_baseurl("https://sz.weixin.qq.com/")
        self.assertIn("sz.weixin", self.url_for("ilink/bot/getupdates"))
        os.remove(ilink.SESSION_FILE)
        self.assertEqual(self.url_for("ilink/bot/getupdates"),
                         self.DEFAULT + "/ilink/bot/getupdates")

    def test_a_corrupt_session_file_is_not_fatal(self):
        with open(ilink.SESSION_FILE, "w") as f:
            f.write("{not json")
        self.assertEqual(self.url_for("ilink/bot/getupdates"),
                         self.DEFAULT + "/ilink/bot/getupdates")

    def test_host_allowed(self):
        ok = ilink._host_allowed
        for host in ("ilinkai.weixin.qq.com", "qq.com", "a.b.c.qq.com", "X.WECHAT.COM",
                     "xn--abc.qq.com", "ilink-ai2.weixin.qq.com", "sz.qq.com."):
            self.assertTrue(ok(host), host)
        for host in ("", None, "qq.com.evil.net", "evilqq.com", "localhost", "1.2.3.4",
                     "qq", "a" * 64 + ".qq.com", "a..qq.com", "a_b.qq.com", "a b.qq.com",
                     "evil.com", "\u00e9.qq.com", "x.qq.com/x", "x.qq.com:1"):
            self.assertFalse(ok(host), host)


if __name__ == "__main__":
    unittest.main()
