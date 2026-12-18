#!/usr/bin/env python3
"""Error handling the official client does and the bridge did not (1.5).

* -14 (stale/expired session) arrives in `code`, `ret` or `errcode`;
  the bridge read `code` only.
* A poll answered with an error and no messages is an error: it used to
  pass for an empty poll, and the daemon — which re-polls an "ok" round
  at once — would hammer a server that is refusing it.
* The long-poll HTTP timeout follows the server's longpolling_timeout_ms
  instead of a hard-coded 40 s.
* Transport failures are named (dns / refused / reset / tls / timeout /
  http_<n> / ...), so an operator can tell them apart at a glance.
* getconfig / sendtyping use the official 10 s timeout.

Run from the repo root:

    python3 -m unittest discover -s tests -v
"""
import http.client
import json
import os
import socket
import ssl
import sys
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bridge_env import BridgeCase, ilink  # noqa: E402


class StaleCodes(BridgeCase):
    def test_minus14_in_any_of_the_three_fields(self):
        for body in ({"code": -14}, {"ret": -14}, {"errcode": -14},
                     {"code": 0, "ret": -14}, {"ret": 0, "errcode": -14},
                     {"code": 7, "errcode": -14}, {"code": -14.0}):
            self.assertTrue(ilink.is_stale_response(body), body)

    def test_not_stale(self):
        for body in ({}, {"code": 0}, {"ret": -2}, {"errcode": 5},
                     {"code": "-14"}, {"ret": True}, {"code": None},
                     {"code": -13}, [], None, "-14", 14, {"errmsg": "-14"}):
            self.assertFalse(ilink.is_stale_response(body), body)

    def test_api_error_code_picks_the_first_nonzero_number(self):
        self.assertEqual(ilink.api_error_code({"code": 0, "ret": 3}), 3)
        self.assertEqual(ilink.api_error_code({"code": 9, "ret": 3}), 9)
        self.assertEqual(ilink.api_error_code({"errcode": -1}), -1)
        self.assertEqual(ilink.api_error_code({"code": "5"}), 0)
        self.assertEqual(ilink.api_error_code({"ret": True}), 0)
        self.assertEqual(ilink.api_error_code(None), 0)
        self.assertEqual(ilink.api_error_code([1]), 0)

    def test_send_classification(self):
        c = ilink._classify_send_response
        for body in ({"ret": -14}, {"errcode": -14}, {"code": -14},
                     {"code": 0, "ret": -14, "message_id": "m"}):
            self.assertEqual(c(body), "token_expired", body)
        # -2 "prepare failed" with code 0 stays an ordinary 'ok' outcome:
        # proactive's tokenless retry keys on exactly that combination.
        self.assertEqual(c({"code": 0, "ret": -2, "message_id": "m"}), "ok")
        self.assertEqual(c({"code": 1}), "app_error")
        self.assertEqual(c({"code": 0, "message_id": "m"}), "ok")
        self.assertEqual(c({"code": 0}, require_message_id=True), "app_error")
        self.assertEqual(c(None), "app_error")

    def test_poll_reports_stale_for_ret_and_errcode(self):
        for field in ("code", "ret", "errcode"):
            if os.path.exists(ilink.TOKEN_STALE_FILE):
                os.remove(ilink.TOKEN_STALE_FILE)
            self.script = [{field: -14}]
            status, payload = ilink._poll_round()
            self.assertEqual(status, "token_stale", field)
            self.assertIsNone(payload)

    def test_poll_after_the_window_is_expired_for_ret(self):
        import time
        with open(ilink.TOKEN_STALE_FILE, "w") as f:
            json.dump({"first_seen": int(time.time()) - ilink.TOKEN_STALE_WINDOW - 5}, f)
        self.script = [{"ret": -14}]
        status, _ = ilink._poll_round()
        self.assertEqual(status, "token_expired")

    def test_send_ret_minus14_is_reported_like_code_minus14(self):
        self.script = [{"ret": -14}]
        rc, out, _ = self.run_cmd(ilink.cmd_send, self.OWNER, self.CTX, "hi")
        self.assertEqual(rc, 3, out)
        self.assertTrue(out.startswith("TOKEN_STALE"), out)

    def test_bind_window_sees_ret_minus14(self):
        os.remove(self.path("owner.json"))
        self.script = [{"errcode": -14}]
        rc, out, _ = self.run_cmd(ilink.cmd_bind, 5)
        self.assertEqual(rc, 2, out)
        self.assertIn("TOKEN_EXPIRED", out)


class PollServerErrors(BridgeCase):
    def test_error_without_messages_is_a_poll_error(self):
        self.script = [{"ret": 3, "errmsg": "busy"}]
        status, payload = ilink._poll_round()
        self.assertEqual(status, "poll_error")
        self.assertEqual(payload["error"], "server error 3: busy")

    def test_error_without_errmsg(self):
        self.script = [{"errcode": -1, "msgs": [], "get_updates_buf": "B"}]
        status, payload = ilink._poll_round()
        self.assertEqual((status, payload["error"]), ("poll_error", "server error -1"))

    def test_the_cursor_does_not_move_on_a_server_error(self):
        self.script = [{"code": 5, "get_updates_buf": "NEW"}]
        ilink._poll_round()
        self.assertEqual(self.read_json("session.json")["cursor"], "")

    def test_messages_are_always_processed_whatever_the_code(self):
        self.script = [{"code": 5, "ret": 1, "msgs": [self.text_msg(1, "hello")],
                        "get_updates_buf": "B1"}]
        status, payload = ilink._poll_round()
        self.assertEqual(status, "ok")
        self.assertEqual(len(payload["msgs"]), 1)
        self.assertEqual(payload["commit"]["cursor"], "B1")

    def test_success_shapes_stay_ok(self):
        for body in ({"code": 0, "ret": 0, "errcode": 0, "msgs": []},
                     {"msgs": []}, {"code": "0", "msgs": []},
                     {"ret": True, "msgs": []}, {"code": None, "msgs": []},
                     {"ret": 0, "msgs": [], "get_updates_buf": "B"}):
            self.script = [body]
            status, _ = ilink._poll_round()
            self.assertEqual(status, "ok", body)

    def test_a_server_error_does_not_clear_the_stale_marker(self):
        import time
        with open(ilink.TOKEN_STALE_FILE, "w") as f:
            json.dump({"first_seen": int(time.time()) - 60}, f)
        self.script = [{"ret": 3, "msgs": []}]
        ilink._poll_round()
        self.assertTrue(os.path.exists(ilink.TOKEN_STALE_FILE))

    def test_cmd_poll_prints_the_error_and_commits_nothing(self):
        self.script = [{"ret": 3, "errmsg": "busy"}]
        rc, out, err = self.run_cmd(ilink.cmd_poll)
        self.assertNotEqual(rc, 0)
        self.assertIn("POLL_ERROR", out + err)
        self.assertIn("server error 3", out + err)


class LongPollHint(BridgeCase):
    def poll_with(self, hint):
        self.script = [{"code": 0, "msgs": [], "longpolling_timeout_ms": hint}]
        ilink._poll_round()
        self.calls.clear()
        self.script = [{"code": 0, "msgs": []}]
        ilink._poll_round()
        return self.calls_to("/getupdates")[0].timeout

    def test_default_is_the_old_40_seconds(self):
        self.script = [{"code": 0, "msgs": []}]
        ilink._poll_round()
        self.assertEqual(self.calls_to("/getupdates")[0].timeout, 40.0)

    def test_the_servers_35s_hint_gives_hint_plus_margin(self):
        self.assertEqual(self.poll_with(35000), 40.0)

    def test_a_longer_hint_is_honoured(self):
        self.assertEqual(self.poll_with(60000), 65.0)

    def test_clamped_to_the_documented_range(self):
        self.assertEqual(self.poll_with(1000), ilink.LONGPOLL_TIMEOUT_MIN_SECS)
        self.assertEqual(self.poll_with(300000), ilink.LONGPOLL_TIMEOUT_MAX_SECS)

    def test_nonsense_hints_are_ignored(self):
        for bad in (999, 300001, "35000", True, None, -5, 0, [35000],
                    float("nan"), float("inf")):
            ilink._longpoll_timeout_secs = ilink.LONGPOLL_TIMEOUT_DEFAULT_SECS
            self.assertEqual(self.poll_with(bad), 40.0, bad)

    def test_the_hint_survives_an_empty_answer_without_the_field(self):
        self.assertEqual(self.poll_with(60000), 65.0)
        self.script = [{"code": 0, "msgs": []}]
        ilink._poll_round()
        self.assertEqual(ilink._longpoll_timeout(), 65.0)


class TransportKinds(BridgeCase):
    def test_kinds(self):
        cases = [
            (urllib.error.URLError(socket.gaierror(-2, "Name or service not known")), "dns"),
            (urllib.error.URLError(ConnectionRefusedError(111, "refused")), "refused"),
            (urllib.error.URLError(ConnectionResetError(104, "reset")), "reset"),
            (ConnectionResetError(104, "reset"), "reset"),
            (BrokenPipeError(32, "pipe"), "reset"),
            (http.client.RemoteDisconnected("closed"), "reset"),
            (urllib.error.URLError(ssl.SSLError(1, "handshake failure")), "tls"),
            (ssl.SSLError(1, "bad record mac"), "tls"),
            (TimeoutError("timed out"), "timeout"),
            (socket.timeout("timed out"), "timeout"),
            (urllib.error.URLError(socket.timeout("timed out")), "timeout"),
            (urllib.error.HTTPError("http://x/", 502, "Bad Gateway", {}, None), "http_502"),
            (urllib.error.HTTPError("http://x/", 429, "Too Many", {}, None), "http_429"),
            (http.client.IncompleteRead(b"ab", 5), "bad_response"),
            (http.client.BadStatusLine("x"), "bad_response"),
            (json.JSONDecodeError("Expecting value", "", 0), "bad_response"),
            (ValueError("API response larger than 1 bytes"), "bad_response"),
            (OSError(101, "Network is unreachable"), "network"),
            (ssl.SSLError("The read operation timed out"), "timeout"),
            (urllib.error.URLError("some string reason"), "network"),
            (KeyError("boom"), "error"),
        ]
        for exc, kind in cases:
            self.assertEqual(ilink.transport_error_kind(exc), kind, repr(exc))

    def test_description_is_kind_colon_text(self):
        exc = urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))
        self.assertTrue(ilink.describe_transport_error(exc).startswith("dns: "))
        self.assertIn("Name or service not known",
                      ilink.describe_transport_error(exc))

    def test_never_raises(self):
        class Evil(Exception):
            def __str__(self):
                raise RuntimeError("no str for you")
        # transport_error_kind must not call str(); describe may, but the
        # kind itself is always available.
        self.assertEqual(ilink.transport_error_kind(Evil()), "error")

    def test_poll_error_text_names_the_failure(self):
        self.script = [urllib.error.URLError(
            socket.gaierror(-2, "Name or service not known"))]
        status, payload = ilink._poll_round()
        self.assertEqual(status, "poll_error")
        self.assertTrue(payload["error"].startswith("dns: "), payload)

        self.script = [TimeoutError("timed out")]
        status, payload = ilink._poll_round()
        self.assertTrue(payload["error"].startswith("timeout: "), payload)

        self.script = [urllib.error.HTTPError("http://x/", 503, "Unavailable", {}, None)]
        status, payload = ilink._poll_round()
        self.assertTrue(payload["error"].startswith("http_503: "), payload)


class TypingTimeouts(BridgeCase):
    def test_official_ten_seconds(self):
        self.assertEqual(ilink.TYPING_API_TIMEOUT_SECS, 10)
        ok, msg = ilink._do_typing(self.OWNER, "start")
        self.assertTrue(ok, msg)
        for suffix in ("/getconfig", "/sendtyping"):
            self.assertEqual(self.calls_to(suffix)[0].timeout, 10, suffix)

    def test_retry_path_uses_it_too(self):
        # First sendtyping fails (stale ticket) -> forced getconfig -> retry.
        script = [
            {"ret": 0, "typing_ticket": "t1"},   # getconfig
            {"ret": 7},                          # sendtyping rejects
            {"ret": 0, "typing_ticket": "t2"},   # getconfig (forced)
            {"ret": 0},                          # sendtyping ok
        ]
        self.script = script
        ok, msg = ilink._do_typing(self.OWNER, "start")
        self.assertTrue(ok, msg)
        self.assertEqual([c.timeout for c in self.calls], [10, 10, 10, 10])


if __name__ == "__main__":
    unittest.main()
