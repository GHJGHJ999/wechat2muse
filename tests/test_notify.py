"""Lifecycle notifications: ilink/bot/msg/notifystart and notifystop.

The official client sends them when a channel client starts and stops and only
logs a failure. The bridge treats them the same way: they are decorative, so
the tests care that a refusal, a crash or a hang of that endpoint can never
change what the bridge does with real traffic, and that nothing is sent unless
the operator asked for it.
"""

import os
import sys
import threading
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bridge_env import BridgeCase, ilink  # noqa: E402

needs_flock = unittest.skipUnless(ilink.fcntl is not None,
                                  "the daemon needs flock (POSIX)")


class NotifyCase(BridgeCase):
    def notifications(self):
        return [c for c in self.calls
                if c.endpoint.endswith(("/notifystart", "/notifystop"))]

    def run_argv(self, *argv):
        return self.run_cmd(ilink.main, ["ilink.py", *argv])

    def daemon_log(self):
        try:
            with open(self.state_path(ilink.DAEMON_LOG_NAME), encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def run_daemon(self, **env):
        """One daemon round, hermetic: no real keepalive thread."""
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(ilink, "_daemon_start_typing_keepalive",
                                  return_value=None):
            return self.run_cmd(ilink.cmd_daemon, state_dir=self.state, once=True)


class OnTheWire(NotifyCase):
    def test_start_and_stop_use_the_official_endpoints(self):
        for word in ("start", "stop"):
            with self.subTest(word=word):
                del self.calls[:]
                ok, message = ilink._do_notify(word)
                self.assertTrue(ok, message)
                self.assertEqual(message, f"NOTIFY_OK:{word}")
                self.assertEqual(len(self.calls), 1)
                call = self.calls[0]
                self.assertEqual(call.method, "POST")
                self.assertEqual(call.endpoint, f"ilink/bot/msg/notify{word}")

    def test_the_body_is_base_info_and_nothing_else(self):
        ilink._do_notify("start")
        body = self.calls[0].body
        self.assertEqual(list(body), ["base_info"])
        self.assertEqual(body["base_info"], ilink._base_info())
        self.assertTrue(body["base_info"].get("channel_version"))

    def test_it_is_authenticated_and_bounded(self):
        ilink._do_notify("stop")
        call = self.calls[0]
        self.assertEqual(call.token, self.TOKEN)
        self.assertEqual(call.timeout, ilink.NOTIFY_API_TIMEOUT_SECS)
        self.assertEqual(ilink.NOTIFY_API_TIMEOUT_SECS, 10)   # the official client's

    def test_an_empty_answer_is_a_success(self):
        for answer in ({}, {"ret": 0}, {"ret": 0, "errmsg": ""},
                       {"ret": 0, "errmsg": "ok", "extra": [1]}):
            with self.subTest(answer=answer):
                self.script[:] = [answer]
                self.assertEqual(ilink._do_notify("start"), (True, "NOTIFY_OK:start"))


class WhenItFails(NotifyCase):
    def test_a_bad_word_sends_nothing(self):
        for word in ("pause", "", "START", "Start", None, 1):
            with self.subTest(word=word):
                self.assertEqual(ilink._do_notify(word), (False, "NOTIFY_BAD_ARG"))
        self.assertEqual(self.calls, [])

    def test_no_token_sends_nothing(self):
        self.write_json("session.json", {"cursor": "x"})
        self.assertEqual(ilink._do_notify("start"), (False, "NO_TOKEN"))
        self.assertEqual(self.calls, [])

    def test_an_error_code_in_any_field_is_a_failure(self):
        for answer in ({"ret": 5, "errmsg": "nope"}, {"errcode": 3}, {"code": 7},
                       {"ret": -1}, {"ret": 0, "errcode": 9}):
            with self.subTest(answer=answer):
                self.script[:] = [answer]
                ok, message = ilink._do_notify("start")
                self.assertFalse(ok)
                self.assertTrue(message.startswith("NOTIFY_FAILED:"), message)

    def test_an_answer_that_is_not_an_object_is_a_failure(self):
        for answer in ([], [1], "ok", None, 0):
            with self.subTest(answer=answer):
                self.script[:] = [answer]
                ok, message = ilink._do_notify("stop")
                self.assertFalse(ok)
                self.assertTrue(message.startswith("NOTIFY_FAILED:"), message)

    def test_the_failure_text_is_bounded(self):
        self.script[:] = [{"ret": 5, "errmsg": "x" * 5000}]
        ok, message = ilink._do_notify("start")
        self.assertFalse(ok)
        self.assertLessEqual(len(message), len("NOTIFY_FAILED:") + 200)

    def test_a_transport_error_is_reported_never_raised(self):
        for exc in (ConnectionRefusedError("down"), TimeoutError("slow"),
                    urllib.error.URLError("dns"), OSError("reset"),
                    ValueError("not json"), RuntimeError("anything")):
            with self.subTest(exc=type(exc).__name__):
                self.script[:] = [exc]
                ok, message = ilink._do_notify("start")
                self.assertFalse(ok)
                self.assertTrue(message.startswith("NOTIFY_ERROR:"), message)

    def test_a_stale_session_answer_does_not_touch_the_stale_bookkeeping(self):
        before = self.read_json("session.json")
        self.script[:] = [{"ret": -14, "errmsg": "session expired"}]
        ok, message = ilink._do_notify("start")
        self.assertFalse(ok)
        self.assertTrue(message.startswith("NOTIFY_FAILED:"), message)
        self.assertIsNone(ilink._TOKEN_STALE_MEM_FIRST_SEEN)
        self.assertEqual(self.read_json("session.json"), before)
        self.assertEqual(ilink.load_session().get("bot_token"), self.TOKEN)

    def test_it_writes_nothing_to_disk(self):
        listing = sorted(os.listdir(self.bridge))
        session = self.read_json("session.json")
        contacts = self.read_json("contacts.json")
        ilink._do_notify("start")
        self.script[:] = [{"ret": 5}]
        ilink._do_notify("stop")
        self.script[:] = [OSError("x")]
        ilink._do_notify("start")
        self.assertEqual(sorted(os.listdir(self.bridge)), listing)
        self.assertEqual(self.read_json("session.json"), session)
        self.assertEqual(self.read_json("contacts.json"), contacts)
        self.assertFalse(os.path.exists(ilink.SEND_AUDIT_FILE))


class TheCommand(NotifyCase):
    def test_it_prints_the_marker_and_exits_zero(self):
        for word in ("start", "stop"):
            with self.subTest(word=word):
                rc, out, err = self.run_argv("notify", word)
                self.assertEqual((rc, out, err), (0, f"NOTIFY_OK:{word}\n", ""))

    def test_a_refused_notification_exits_one(self):
        self.script[:] = [{"ret": 3, "errmsg": "no"}]
        rc, out, _ = self.run_argv("notify", "start")
        self.assertEqual(rc, 1)
        self.assertTrue(out.startswith("NOTIFY_FAILED:"), out)

    def test_a_dead_endpoint_exits_one(self):
        self.script[:] = [ConnectionRefusedError("down")]
        rc, out, _ = self.run_argv("notify", "stop")
        self.assertEqual(rc, 1)
        self.assertTrue(out.startswith("NOTIFY_ERROR:"), out)

    def test_no_session_exits_one(self):
        os.unlink(self.path("session.json"))
        rc, out, _ = self.run_argv("notify", "start")
        self.assertEqual((rc, out), (1, "NO_TOKEN\n"))
        self.assertEqual(self.calls, [])

    def test_a_bad_argument_exits_two_and_sends_nothing(self):
        rc, out, _ = self.run_argv("notify", "restart")
        self.assertEqual((rc, out), (2, "NOTIFY_BAD_ARG\n"))
        self.assertEqual(self.calls, [])

    def test_a_missing_argument_is_a_usage_error(self):
        rc, out, err = self.run_argv("notify")
        self.assertEqual(rc, 2)
        self.assertIn("usage: ilink.py notify <start|stop>", err)
        self.assertEqual(out, "")
        self.assertEqual(self.calls, [])

    def test_it_is_documented(self):
        rc, _, err = self.run_argv("no-such-command")
        self.assertEqual(rc, 2)
        self.assertIn("notify", err)
        self.assertIn("ilink.py notify <start|stop>", ilink.__doc__)


class TheSwitch(NotifyCase):
    def lifecycle(self, value, word="start"):
        """Run the opt-in helper once with the switch set to `value` (None =
        unset) and wait for its thread."""
        env = {} if value is None else {"ILINK_NOTIFY_LIFECYCLE": value}
        with mock.patch.dict(os.environ, env):
            thread = ilink._daemon_notify_lifecycle(self.state, word)
        if thread is not None:
            thread.join(5)
        return thread

    def test_it_is_off_unless_asked_for(self):
        for value in (None, "", "0", "no", "off", "false", "2", "enable", "y"):
            with self.subTest(value=value):
                self.assertIsNone(self.lifecycle(value))
        self.assertEqual(self.notifications(), [])
        self.assertEqual(self.daemon_log(), "")

    def test_the_usual_on_words_turn_it_on(self):
        for value in ("1", "true", "YES", " on ", "True"):
            with self.subTest(value=value):
                del self.calls[:]
                thread = self.lifecycle(value)
                self.assertIsNotNone(thread)
                self.assertEqual(len(self.notifications()), 1)

    def test_the_word_decides_the_endpoint(self):
        self.lifecycle("1", "stop")
        self.assertEqual([c.endpoint for c in self.notifications()],
                         ["ilink/bot/msg/notifystop"])

    def test_the_outcome_is_logged(self):
        self.lifecycle("1", "start")
        self.script[:] = [{"ret": 4, "errmsg": "no"}]
        self.lifecycle("1", "stop")
        log = self.daemon_log()
        self.assertIn("NOTIFY_START: NOTIFY_OK:start", log)
        self.assertIn("NOTIFY_STOP: NOTIFY_FAILED:", log)

    def test_a_crash_inside_the_thread_is_logged_not_raised(self):
        with mock.patch.object(ilink, "_do_notify", side_effect=RuntimeError("boom")):
            thread = self.lifecycle("1")
        self.assertIsNotNone(thread)
        self.assertFalse(thread.is_alive())
        self.assertIn("NOTIFY_START: NOTIFY_ERROR:RuntimeError", self.daemon_log())

    def test_the_log_line_is_bounded(self):
        self.script[:] = [{"ret": 5, "errmsg": "y" * 5000}]
        self.lifecycle("1")
        for line in self.daemon_log().splitlines():
            self.assertLess(len(line), 260, line[:80])

    def test_it_never_holds_the_caller_longer_than_asked(self):
        gate = threading.Event()
        self.addCleanup(gate.set)              # frees the parked threads first
        self.respond = lambda call: gate.wait(30) and {"ret": 0}
        with mock.patch.dict(os.environ, {"ILINK_NOTIFY_LIFECYCLE": "1"}):
            began = time.monotonic()
            thread = ilink._daemon_notify_lifecycle(self.state, "start")
            self.assertLess(time.monotonic() - began, 2)            # wait=0: no wait
            self.assertTrue(thread.is_alive())
            self.assertTrue(thread.daemon)                           # never pins the exit
            began = time.monotonic()
            other = ilink._daemon_notify_lifecycle(self.state, "stop", wait=0.3)
            took = time.monotonic() - began
        self.assertGreaterEqual(took, 0.25)
        self.assertLess(took, 5)
        self.assertTrue(other.is_alive())


@needs_flock
class InTheDaemon(NotifyCase):
    """One daemon round (once=True) with the switch on or off. The fake server
    answers by endpoint, never by the order of calls: the start notification
    runs in its own thread, so the order in which it and the long poll reach the
    server is not something a test may depend on."""

    def serve(self, poll=None, notify=None):
        """poll / notify: callables(call), or None for the stock answers."""
        real = self.respond

        def respond(call):
            if call.endpoint.endswith(("/notifystart", "/notifystop")):
                return notify(call) if notify else {"ret": 0}
            if call.endpoint.endswith("/getupdates") and poll:
                return poll(call)
            return real(call)
        self.respond = respond

    def words(self):
        return [c.endpoint.rsplit("/", 1)[-1] for c in self.notifications()]

    def order_in_log(self, *needles):
        log = self.daemon_log()
        positions = [log.find(n) for n in needles]
        self.assertNotIn(-1, positions, log)
        self.assertEqual(positions, sorted(positions), log)

    def test_by_default_the_daemon_says_nothing(self):
        rc, out, _ = self.run_daemon()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.notifications(), [])
        self.assertNotIn("NOTIFY_", self.daemon_log())
        self.assertEqual(len(self.calls_to("/getupdates")), 1)

    def test_a_switch_that_is_not_an_on_word_leaves_it_off(self):
        for value in ("0", "off", "", "2"):
            with self.subTest(value=value):
                rc, out, _ = self.run_daemon(ILINK_NOTIFY_LIFECYCLE=value)
                self.assertEqual(rc, 0, out)
        self.assertEqual(self.notifications(), [])

    def test_switched_on_it_announces_start_then_stop(self):
        rc, out, _ = self.run_daemon(ILINK_NOTIFY_LIFECYCLE="1")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.words(), ["notifystart", "notifystop"])
        self.order_in_log("DAEMON_START", "NOTIFY_START: NOTIFY_OK:start",
                          "NOTIFY_STOP: NOTIFY_OK:stop", "DAEMON_STOP")

    def test_a_graceful_stop_request_sends_the_stop(self):
        def poll(call):
            ilink._daemon_stop_requested = True    # what SIGTERM does
            return {"code": 0, "msgs": [], "get_updates_buf": "B1"}
        self.serve(poll=poll)
        with mock.patch.dict(os.environ, {"ILINK_NOTIFY_LIFECYCLE": "1"}), \
                mock.patch.object(ilink, "_daemon_start_typing_keepalive",
                                  return_value=None):
            rc, out, _ = self.run_cmd(ilink.cmd_daemon, state_dir=self.state)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.words(), ["notifystart", "notifystop"])
        self.assertEqual(len(self.calls_to("/getupdates")), 1)

    def test_a_failed_round_still_ends_with_the_stop(self):
        def poll(call):
            raise ConnectionResetError("reset")
        self.serve(poll=poll)
        rc, out, _ = self.run_daemon(ILINK_NOTIFY_LIFECYCLE="1")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.words(), ["notifystart", "notifystop"])
        self.assertIn("POLL_ERROR", self.daemon_log())

    def test_even_a_crash_of_the_loop_ends_with_the_stop(self):
        with mock.patch.object(ilink, "_daemon_queue_count",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.run_daemon(ILINK_NOTIFY_LIFECYCLE="1")
        self.assertEqual(self.words(), ["notifystart", "notifystop"])
        self.assertIn("DAEMON_STOP", self.daemon_log())

    def test_a_refusing_endpoint_changes_nothing_else(self):
        self.serve(poll=lambda call: {"code": 0, "get_updates_buf": "B9",
                                      "msgs": [self.text_msg("m1", "hello")]},
                   notify=lambda call: {"ret": 7, "errmsg": "go away"})
        rc, out, _ = self.run_daemon(ILINK_NOTIFY_LIFECYCLE="1")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read_json("session.json")["cursor"], "B9")
        self.assertTrue(os.path.exists(self.state_path("ilink-pending.json")))
        log = self.daemon_log()
        self.assertIn("NOTIFY_START: NOTIFY_FAILED:", log)
        self.assertIn("NOTIFY_STOP: NOTIFY_FAILED:", log)

    def test_a_crashing_endpoint_changes_nothing_else(self):
        def notify(call):
            raise ConnectionRefusedError("down")
        self.serve(poll=lambda call: {"code": 0, "get_updates_buf": "B5",
                                      "msgs": [self.text_msg("m2", "hi")]},
                   notify=notify)
        rc, out, _ = self.run_daemon(ILINK_NOTIFY_LIFECYCLE="1")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read_json("session.json")["cursor"], "B5")
        self.assertTrue(os.path.exists(self.state_path("ilink-pending.json")))
        self.assertIn("NOTIFY_START: NOTIFY_ERROR:", self.daemon_log())

    def test_a_hanging_endpoint_stalls_neither_polling_nor_the_exit(self):
        gate = threading.Event()
        self.addCleanup(gate.set)                  # frees the parked threads first
        self.serve(notify=lambda call: gate.wait(30) and {"ret": 0})
        with mock.patch.object(ilink, "DAEMON_NOTIFY_STOP_WAIT_SECS", 0.3):
            began = time.monotonic()
            rc, out, _ = self.run_daemon(ILINK_NOTIFY_LIFECYCLE="1")
            took = time.monotonic() - began
        self.assertEqual(rc, 0, out)
        self.assertLess(took, 10)                  # two bounded waits, not 30 s
        self.assertEqual(len(self.calls_to("/getupdates")), 1)
        self.assertIn("DAEMON_STOP", self.daemon_log())

    def test_the_stop_does_not_overtake_a_slow_start(self):
        seen = []
        slow = threading.Event()
        self.addCleanup(slow.set)

        def notify(call):
            word = call.endpoint.rsplit("/", 1)[-1]
            if word == "notifystart":
                slow.wait(0.4)                     # slow, but inside the bounded join
            seen.append(word)
            return {"ret": 0}
        self.serve(notify=notify)
        with mock.patch.object(ilink, "DAEMON_NOTIFY_STOP_WAIT_SECS", 3):
            rc, out, _ = self.run_daemon(ILINK_NOTIFY_LIFECYCLE="1")
        self.assertEqual(rc, 0, out)
        self.assertEqual(seen, ["notifystart", "notifystop"])

    def test_a_stop_needs_a_start_before_it(self):
        # the switch is read when the daemon starts; a daemon that did not
        # announce itself does not announce its end either
        with mock.patch.object(ilink, "_daemon_notify_lifecycle",
                               return_value=None) as helper:
            rc, out, _ = self.run_daemon(ILINK_NOTIFY_LIFECYCLE="1")
        self.assertEqual(rc, 0, out)
        self.assertEqual([c.args[1] for c in helper.call_args_list], ["start"])
        self.assertEqual(self.notifications(), [])


if __name__ == "__main__":
    unittest.main()


