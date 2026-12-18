"""The typing keepalive: the indicator stays lit while Muse works on a batch.

Three layers, tested separately and then together:

  * the session record (typing_session.json) that _do_typing keeps in step;
  * the keeper's decisions, driven tick by tick on a fake clock;
  * the daemon wiring, ending with one run through a real cmd_daemon loop.

Nothing here talks to a network: every API call is the BridgeCase recorder.
"""

import io
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bridge_env import BridgeCase, ilink  # noqa: E402


def wait_until(predicate, timeout=10.0, step=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class Clock:
    """Monotonic and wall clocks the test moves by hand."""

    def __init__(self):
        self.t = 1000.0
        self.wall_offset = 5_000_000.0

    def mono(self):
        return self.t

    def wall(self):
        return self.t + self.wall_offset

    def advance(self, secs):
        self.t += secs


# --------------------------------------------------------------------------
# the record
# --------------------------------------------------------------------------
class SessionRecord(BridgeCase):
    def record(self):
        return ilink._typing_session_read()

    def test_start_writes_the_record_and_stop_removes_it(self):
        self.assertIsNone(self.record())
        before = time.time()
        ok, _ = ilink._do_typing(self.OWNER, "start")
        self.assertTrue(ok)
        to, since = self.record()
        self.assertEqual(to, self.OWNER)
        self.assertTrue(before - 1 <= since <= time.time() + 1)
        ok, _ = ilink._do_typing(self.OWNER, "stop")
        self.assertTrue(ok)
        self.assertIsNone(self.record())
        self.assertFalse(os.path.exists(ilink.TYPING_SESSION_FILE))

    def test_a_new_start_replaces_the_record(self):
        with mock.patch.object(ilink.time, "time", return_value=1_700_000_000.0):
            ilink._do_typing(self.OWNER, "start")
        self.assertEqual(self.record(), (self.OWNER, 1_700_000_000.0))
        with mock.patch.object(ilink.time, "time", return_value=1_700_000_060.0):
            ilink._do_typing(self.OWNER, "start")
        self.assertEqual(self.record(), (self.OWNER, 1_700_000_060.0))

    def test_stop_removes_the_record_even_when_the_network_call_fails(self):
        ilink._do_typing(self.OWNER, "start")
        self.script = [OSError("network is down")]
        ok, message = ilink._do_typing(self.OWNER, "stop")
        self.assertFalse(ok)
        self.assertTrue(message.startswith("TYPING_ERROR"), message)
        self.assertIsNone(self.record())

    def test_stop_removes_the_record_before_it_touches_the_network(self):
        # a keepalive tick that fires while the stop is on the wire must find
        # no record, or it would light the indicator the stop is cancelling
        ilink._do_typing(self.OWNER, "start")
        seen = []

        def spy(call):
            seen.append((call.endpoint.rsplit("/", 1)[-1],
                         os.path.exists(ilink.TYPING_SESSION_FILE)))
            return self.respond(call)
        self.script = [spy, spy]
        self.calls[:] = []
        ilink._do_typing(self.OWNER, "stop")
        self.assertTrue(seen)
        self.assertEqual({present for _name, present in seen}, {False}, seen)

    def test_a_stop_for_somebody_else_keeps_the_record(self):
        ilink._do_typing(self.OWNER, "start")
        ilink._do_typing("someone-else@im.wechat", "stop")
        self.assertEqual(self.record()[0], self.OWNER)

    def test_record_false_leaves_the_record_alone(self):
        ilink._do_typing(self.OWNER, "start")
        _, since = self.record()
        ilink._do_typing(self.OWNER, "stop", record=False)
        self.assertEqual(self.record(), (self.OWNER, since))
        ilink._typing_session_clear()
        ilink._do_typing(self.OWNER, "start", record=False)
        self.assertIsNone(self.record())

    def test_without_a_token_nothing_is_recorded(self):
        self.write_json("session.json", {"cursor": ""})
        ok, message = ilink._do_typing(self.OWNER, "start")
        self.assertEqual((ok, message), (False, "NO_TOKEN"))
        self.assertIsNone(self.record())

    def test_a_bad_status_word_records_nothing(self):
        self.assertEqual(ilink._do_typing(self.OWNER, "bogus"),
                         (False, "TYPING_BAD_STATUS"))
        self.assertIsNone(self.record())

    def test_a_failed_start_still_leaves_the_record_for_the_keeper(self):
        # the keeper retries a refused or lost start; three misses and it stops
        self.script = [{"ret": 0, "typing_ticket": "t"}, {"ret": 1},
                       {"ret": 0, "typing_ticket": "t2"}, {"ret": 1}]
        ok, message = ilink._do_typing(self.OWNER, "start")
        self.assertFalse(ok)
        self.assertTrue(message.startswith("TYPING_FAILED"), message)
        self.assertEqual(self.record()[0], self.OWNER)

    def test_the_command_line_keeps_the_record_too(self):
        rc, out, _ = self.run_cmd(ilink.main, ["ilink.py", "typing", self.OWNER, "start"])
        self.assertEqual((rc, out.strip()), (0, "TYPING_OK"))
        self.assertEqual(self.record()[0], self.OWNER)
        rc, out, _ = self.run_cmd(ilink.main, ["ilink.py", "typing", self.OWNER, "stop"])
        self.assertEqual((rc, out.strip()), (0, "TYPING_OK"))
        self.assertIsNone(self.record())

    def test_unusable_records_read_as_none(self):
        for text in ("", "not json", "[]", "null", "42", '"to"', "{}",
                     '{"to": "u"}', '{"since": 5}',
                     '{"to": "", "since": 5}', '{"to": 7, "since": 5}',
                     '{"to": "u", "since": "5"}', '{"to": "u", "since": true}',
                     '{"to": "u", "since": null}', '{"to": "u", "since": -1}',
                     '{"to": "u", "since": 0}', '{"to": "u", "since": 1e30}',
                     '{"to": "u", "since": NaN}', '{"to": "u", "since": Infinity}'):
            with self.subTest(text=text):
                with open(ilink.TYPING_SESSION_FILE, "w", encoding="utf-8") as f:
                    f.write(text)
                self.assertIsNone(ilink._typing_session_read())

    def test_a_good_record_reads_back(self):
        with open(ilink.TYPING_SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump({"to": "u@im.wechat", "since": 123}, f)
        self.assertEqual(ilink._typing_session_read(), ("u@im.wechat", 123.0))

    def test_clear_is_selective(self):
        ilink._do_typing(self.OWNER, "start")
        _, since = self.record()
        ilink._typing_session_clear("other")
        self.assertIsNotNone(self.record())
        ilink._typing_session_clear(self.OWNER, since + 1)
        self.assertIsNotNone(self.record())
        ilink._typing_session_clear(self.OWNER, since)
        self.assertIsNone(self.record())
        ilink._typing_session_clear(self.OWNER, since)   # nothing there: quiet

    def test_clear_removes_a_damaged_record_for_anyone(self):
        with open(ilink.TYPING_SESSION_FILE, "w", encoding="utf-8") as f:
            f.write("{broken")
        ilink._typing_session_clear(self.OWNER, 5.0)
        self.assertFalse(os.path.exists(ilink.TYPING_SESSION_FILE))

    def test_an_unwritable_record_never_breaks_typing(self):
        nowhere = os.path.join(self.bridge, "no-such-dir", "typing_session.json")
        with mock.patch.object(ilink, "TYPING_SESSION_FILE", nowhere):
            ok, message = ilink._do_typing(self.OWNER, "start")
            self.assertEqual((ok, message), (True, "TYPING_OK"))
            self.assertIsNone(ilink._typing_session_read())
            ok, message = ilink._do_typing(self.OWNER, "stop")
            self.assertEqual((ok, message), (True, "TYPING_OK"))


# --------------------------------------------------------------------------
# the settings
# --------------------------------------------------------------------------
class Settings(BridgeCase):
    def keepalive(self, value):
        if value is None:
            os.environ.pop("ILINK_TYPING_KEEPALIVE", None)
        else:
            os.environ["ILINK_TYPING_KEEPALIVE"] = value
        return ilink._typing_keepalive_secs()

    def cap(self, value):
        if value is None:
            os.environ.pop("ILINK_TYPING_MAX_SECS", None)
        else:
            os.environ["ILINK_TYPING_MAX_SECS"] = value
        return ilink._typing_max_secs()

    def test_default_is_the_official_cadence(self):
        self.assertEqual(self.keepalive(None), 5.0)
        self.assertEqual(self.keepalive(""), 5.0)
        self.assertEqual(self.keepalive("   "), 5.0)

    def test_a_number_is_taken_within_bounds(self):
        self.assertEqual(self.keepalive("3"), 3.0)
        self.assertEqual(self.keepalive("  7.5 "), 7.5)
        self.assertEqual(self.keepalive("1"), ilink.TYPING_KEEPALIVE_MIN_SECS)
        self.assertEqual(self.keepalive("500"), ilink.TYPING_KEEPALIVE_LIMIT_SECS)
        self.assertEqual(self.keepalive("inf"), ilink.TYPING_KEEPALIVE_LIMIT_SECS)

    def test_the_off_switch(self):
        for value in ("0", "0.0", "-1", "-inf", "off", "OFF", "False", "no",
                      "disable", "Disabled"):
            with self.subTest(value=value):
                self.assertIsNone(self.keepalive(value))

    def test_nonsense_means_the_default_not_off(self):
        for value in ("abc", "5s", "nan", "NaN", "1,5", "0x10", "--5"):
            with self.subTest(value=value):
                self.assertEqual(self.keepalive(value), 5.0)

    def test_the_cap(self):
        self.assertEqual(self.cap(None), 300.0)
        self.assertEqual(self.cap("45"), 45.0)
        self.assertEqual(self.cap("1"), ilink.TYPING_MAX_MIN_SECS)
        self.assertEqual(self.cap("99999"), ilink.TYPING_MAX_LIMIT_SECS)
        for value in ("", "abc", "nan", "off"):
            with self.subTest(value=value):
                self.assertEqual(self.cap(value), 300.0)


# --------------------------------------------------------------------------
# the keeper's decisions
# --------------------------------------------------------------------------
class KeeperCase(BridgeCase):
    PERIOD = 5.0
    MAX = 300.0

    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.sent = []          # (to, word, record) of every call the keeper makes
        self.results = []       # queued (ok, message) results, or callables
        self.logs = []
        self.keeper = self.make()

    def make(self, period=None, max_secs=None, **clocks):
        return ilink._TypingKeepalive(
            self.state, period or self.PERIOD, max_secs or self.MAX,
            send=self.fake_send, log=self.logs.append,
            mono=clocks.get("mono", self.clock.mono),
            wall=clocks.get("wall", self.clock.wall))

    def fake_send(self, to, word, record=True):
        self.sent.append((to, word, record))
        if self.results:
            nxt = self.results.pop(0)
            return nxt(to, word) if callable(nxt) else nxt
        return True, "TYPING_OK"

    # -- the world the keeper looks at --------------------------------------
    def begin(self, age=0.0, to=None):
        """Record a typing session that began `age` seconds ago."""
        with open(ilink.TYPING_SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump({"to": to or self.OWNER, "since": self.clock.wall() - age}, f)

    def wait_batch(self, n=1):
        with open(self.state_path("ilink-pending.json"), "w", encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": f"m{i}"} for i in range(n)]}, f)

    def claim_batch(self):
        """What the worker does: mv pending processing."""
        os.replace(self.state_path("ilink-pending.json"),
                   self.state_path("ilink-processing.json"))

    def finish_batch(self):
        for name in ("ilink-pending.json", "ilink-processing.json"):
            try:
                os.unlink(self.state_path(name))
            except FileNotFoundError:
                pass

    def tick(self, advance=0.0):
        self.clock.advance(advance)
        self.keeper.tick()

    def words(self):
        return [w for _to, w, _rec in self.sent]


class KeeperDecisions(KeeperCase):
    def test_nothing_happens_without_a_record(self):
        self.wait_batch()
        for _ in range(3):
            self.tick(10)
        self.assertEqual(self.sent, [])

    def test_it_repeats_the_start_once_per_period_while_messages_wait(self):
        self.wait_batch()
        self.begin()
        self.tick()                      # the start that wrote the record was just sent
        self.assertEqual(self.sent, [])
        self.tick(4.9)
        self.assertEqual(self.sent, [])
        self.tick(0.2)                   # 5.1 s after it
        self.assertEqual(self.sent, [(self.OWNER, "start", False)])
        self.tick(0.0)
        self.tick(4.0)
        self.assertEqual(len(self.sent), 1)
        self.tick(1.5)
        self.assertEqual(self.words(), ["start", "start"])
        self.assertIsNotNone(ilink._typing_session_read())

    def test_its_calls_never_touch_the_record(self):
        # record=False on every call: it repeats a start, it does not make one
        self.wait_batch()
        self.begin()
        self.tick()
        self.tick(5)
        self.finish_batch()
        self.tick(5)
        self.assertEqual(self.words(), ["start", "stop"])
        self.assertEqual({rec for _to, _w, rec in self.sent}, {False})

    def test_a_claimed_batch_is_work_in_flight(self):
        self.wait_batch()
        self.begin()
        self.tick()
        self.claim_batch()
        self.tick(5)
        self.tick(5)
        self.assertEqual(self.words(), ["start", "start"])

    def test_an_unreadable_queue_counts_as_work(self):
        with open(self.state_path("ilink-pending.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        self.begin()
        self.tick()
        self.tick(5)
        self.assertEqual(self.words(), ["start"])
        # and the look left the damaged file where it was
        self.assertTrue(os.path.exists(self.state_path("ilink-pending.json")))
        self.assertEqual([n for n in os.listdir(self.state) if "corrupt" in n], [])

    def test_when_the_work_is_over_it_stops_the_indicator_and_the_record(self):
        self.wait_batch()
        self.begin()
        self.tick()
        self.tick(5)
        self.finish_batch()
        self.tick(1)
        self.assertEqual(self.words(), ["start", "stop"])
        self.assertIsNone(ilink._typing_session_read())
        self.assertEqual(self.logs, [])        # the ordinary ending is not logged
        self.tick(30)
        self.assertEqual(len(self.sent), 2)    # and it stays over

    def test_a_batch_that_was_never_there_ends_at_the_first_look(self):
        self.begin()
        self.tick()
        self.assertEqual(self.sent, [(self.OWNER, "stop", False)])
        self.assertIsNone(ilink._typing_session_read())

    def test_the_cap_ends_it(self):
        self.wait_batch()
        self.begin()
        for _ in range(int(self.MAX / 5) + 3):
            self.tick(5)
        starts = self.words().count("start")
        self.assertEqual(starts, int(self.MAX / 5) - 1)       # 5 s ... 295 s
        self.assertEqual(self.words()[-1], "stop")
        self.assertEqual(self.words().count("stop"), 1)
        self.assertIsNone(ilink._typing_session_read())
        self.assertEqual(len(self.logs), 1)
        self.assertTrue(self.logs[0].startswith("TYPING_KEEPALIVE_CAP"), self.logs)

    def test_failures_in_a_row_end_it_without_a_stop(self):
        self.wait_batch()
        self.begin()
        self.results = [(False, "TYPING_ERROR:down")] * 3
        for _ in range(6):
            self.tick(5)
        self.assertEqual(self.words(), ["start", "start", "start"])
        self.assertIsNone(ilink._typing_session_read())
        self.assertEqual(len(self.logs), 1)
        self.assertTrue(self.logs[0].startswith("TYPING_KEEPALIVE_GAVE_UP"), self.logs)
        self.assertIn("TYPING_ERROR:down", self.logs[0])

    def test_a_success_resets_the_failure_count(self):
        self.wait_batch()
        self.begin()
        fail, ok = (False, "x"), (True, "ok")
        self.results = [fail, fail, ok, fail, fail, ok]
        for _ in range(6):
            self.tick(5)
        self.assertEqual(self.words(), ["start"] * 6)
        self.assertIsNotNone(ilink._typing_session_read())
        self.assertEqual(self.logs, [])

    def test_a_send_that_raises_counts_as_a_failure(self):
        self.wait_batch()
        self.begin()

        def boom(to, word):
            raise RuntimeError("kaboom")
        self.results = [boom, boom, boom]
        for _ in range(4):
            self.tick(5)                       # never raises into the caller
        self.assertEqual(self.words(), ["start", "start", "start"])
        self.assertIn("kaboom", self.logs[0])

    def test_a_stop_that_lands_during_the_refresh_is_honoured(self):
        self.wait_batch()
        self.begin()
        self.tick()

        def stopped_meanwhile(to, word):
            os.unlink(ilink.TYPING_SESSION_FILE)   # the worker's stop, mid-refresh
            return True, "TYPING_OK"
        self.results = [stopped_meanwhile]
        self.tick(5)
        self.assertEqual(self.words(), ["start", "stop"])   # undo the relight
        self.assertIsNone(self.keeper._kept)
        self.tick(5)
        self.assertEqual(len(self.sent), 2)

    def test_a_new_session_during_the_refresh_is_left_alone(self):
        self.wait_batch()
        self.begin()
        self.tick()

        def replaced(to, word):
            self.begin()                           # a new batch landed meanwhile
            return True, "TYPING_OK"
        self.results = [replaced]
        self.tick(5)
        self.assertEqual(self.words(), ["start"])  # no stop: the new one wants it lit
        self.tick(5)                               # the new session is picked up
        self.assertEqual(self.keeper._kept.since, ilink._typing_session_read()[1])
        self.tick(5)
        self.assertEqual(self.words(), ["start", "start", "start"])

    def test_a_record_left_by_an_earlier_run_is_dropped_without_a_call(self):
        self.wait_batch()
        self.begin(age=self.MAX + 1)
        self.tick()
        self.assertEqual(self.sent, [])
        self.assertIsNone(ilink._typing_session_read())

    def test_a_record_from_before_a_restart_is_refreshed_at_once(self):
        self.wait_batch()
        self.begin(age=12)
        self.tick()
        self.assertEqual(self.words(), ["start"])

    def test_the_cap_counts_from_when_the_session_began(self):
        self.wait_batch()
        self.begin(age=self.MAX - 12)
        self.tick()                 # refresh now (older than a period)
        self.tick(5)                # 8 s left of the cap: still going
        self.assertEqual(self.words(), ["start", "start"])
        self.tick(5)
        self.tick(5)                # over the cap
        self.assertEqual(self.words()[-1], "stop")
        self.assertIsNone(ilink._typing_session_read())

    def test_a_new_session_restarts_the_cap(self):
        self.wait_batch()
        self.begin()
        for _ in range(int(self.MAX / 5) - 6):
            self.tick(5)
        self.begin()                # same user, new batch: its own allowance
        for _ in range(int(self.MAX / 5) - 6):
            self.tick(5)
        self.assertEqual(self.words().count("stop"), 0)
        self.assertIsNotNone(ilink._typing_session_read())

    def test_a_record_dated_in_the_future_does_not_stall_it(self):
        # the wall clock was stepped back after the record was written
        self.wait_batch()
        self.begin(age=-3600)
        self.tick()
        self.assertEqual(self.sent, [])
        self.tick(5)
        self.assertEqual(self.words(), ["start"])

    def test_the_wall_clock_is_not_consulted_after_the_first_look(self):
        calls = []
        keeper = self.make(wall=lambda: calls.append(1) or self.clock.wall())
        self.keeper = keeper
        self.wait_batch()
        self.begin()
        self.tick()
        n = len(calls)
        for _ in range(5):
            self.tick(5)
        self.assertEqual(len(calls), n)

    def test_a_record_that_vanishes_ends_the_look(self):
        self.wait_batch()
        self.begin()
        self.tick()
        self.assertIsNotNone(self.keeper._kept)
        os.unlink(ilink.TYPING_SESSION_FILE)       # somebody else stopped it
        self.tick(5)
        self.assertIsNone(self.keeper._kept)
        self.assertEqual(self.sent, [])

    def test_the_session_follows_the_user_it_was_made_for(self):
        self.wait_batch()
        self.begin(to="second@im.wechat")
        self.tick()
        self.tick(5)
        self.assertEqual(self.sent, [("second@im.wechat", "start", False)])


class RealDefaults(BridgeCase):
    """The keeper's defaults: the real _do_typing and the real clocks."""

    def test_it_talks_through_do_typing_without_recording(self):
        keeper = ilink._TypingKeepalive(self.state, 5.0, 300.0)
        with open(self.state_path("ilink-pending.json"), "w", encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": "m"}]}, f)
        ilink._do_typing(self.OWNER, "start")
        # age the record by 20 s so a refresh is due at the first look
        with open(ilink.TYPING_SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump({"to": self.OWNER, "since": time.time() - 20}, f)
        self.calls[:] = []
        keeper.tick()
        sends = self.calls_to("/sendtyping")
        self.assertEqual([c.body["status"] for c in sends], [1])
        self.assertEqual(sends[0].body["ilink_user_id"], self.OWNER)
        self.assertEqual(ilink._typing_session_read()[0], self.OWNER)  # untouched


# --------------------------------------------------------------------------
# the thread
# --------------------------------------------------------------------------
class KeeperThread(KeeperCase):
    def test_the_thread_refreshes_until_it_is_stopped(self):
        keeper = self.make(period=0.1, max_secs=60,
                           mono=time.monotonic, wall=time.time)
        self.wait_batch()
        with open(ilink.TYPING_SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump({"to": self.OWNER, "since": time.time()}, f)
        def keepers():
            return [t.name for t in threading.enumerate()].count("ilink-typing-keepalive")
        before = keepers()
        keeper.start()
        keeper.start()                          # a second start is harmless
        self.assertTrue(wait_until(lambda: len(self.sent) >= 3, 10),
                        "the thread never refreshed")
        self.assertEqual(keepers(), before + 1)
        keeper.stop(5)
        self.assertFalse(keeper._thread.is_alive())
        count = len(self.sent)
        time.sleep(0.4)
        self.assertEqual(len(self.sent), count)
        # stopping leaves the record: a restarted daemon picks it up again
        self.assertIsNotNone(ilink._typing_session_read())

    def test_stop_before_start_is_harmless(self):
        self.keeper.stop(1)
        self.keeper.start()
        self.assertTrue(wait_until(lambda: not self.keeper._thread.is_alive(), 3))

    def test_a_failing_look_is_logged_and_the_thread_lives_on(self):
        keeper = self.make(period=0.1, max_secs=60)
        with mock.patch.object(ilink, "_typing_session_read",
                               side_effect=RuntimeError("disk on fire")):
            keeper.start()
            self.assertTrue(wait_until(lambda: len(self.logs) >= 2, 10))
            self.assertTrue(keeper._thread.is_alive())
            keeper.stop(5)
        self.assertTrue(self.logs[0].startswith("TYPING_KEEPALIVE_ERROR: RuntimeError"),
                        self.logs)
        self.assertLessEqual(max(len(line) for line in self.logs), 200)


# --------------------------------------------------------------------------
# with `reply`
# --------------------------------------------------------------------------
class WithReply(KeeperCase):
    def reply(self, *argv, stdin="hello"):
        old = sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            rc, out, _ = self.run_cmd(ilink.main, ["ilink.py", "reply", self.OWNER, *argv])
        finally:
            sys.stdin = old
        return rc, out

    def test_reply_ends_the_keepalive(self):
        self.wait_batch()
        self.claim_batch()
        ilink._do_typing(self.OWNER, "start")      # as the daemon does at landing
        wall = time.time()
        self.clock.wall_offset = wall - self.clock.t
        self.tick()
        self.tick(5)
        self.assertEqual(self.words(), ["start"])  # still working: kept lit
        rc, out = self.reply("--key", "K1")
        self.assertEqual(rc, 0, out)
        self.assertIsNone(ilink._typing_session_read())
        self.tick(5)
        self.tick(5)
        self.assertEqual(self.words(), ["start"])  # nothing after the reply

    def test_an_interim_reply_can_leave_it_lit(self):
        self.wait_batch()
        self.claim_batch()
        ilink._do_typing(self.OWNER, "start")
        self.clock.wall_offset = time.time() - self.clock.t
        self.tick()
        rc, out = self.reply("--key", "K2", "--no-typing-stop", stdin="on it")
        self.assertEqual(rc, 0, out)
        self.assertIsNotNone(ilink._typing_session_read())
        self.tick(5)
        self.tick(5)
        self.assertEqual(self.words(), ["start", "start"])
        self.finish_batch()
        self.tick(1)
        self.assertEqual(self.words()[-1], "stop")


# --------------------------------------------------------------------------
# the daemon
# --------------------------------------------------------------------------
class Wiring(BridgeCase):
    def daemon_log(self):
        try:
            with open(os.path.join(self.state, ilink.DAEMON_LOG_NAME),
                      encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    def test_the_helper_starts_a_keeper_with_the_settings(self):
        os.environ["ILINK_TYPING_KEEPALIVE"] = "7"
        os.environ["ILINK_TYPING_MAX_SECS"] = "90"
        keeper = ilink._daemon_start_typing_keepalive(self.state)
        try:
            self.assertEqual((keeper.period, keeper.max_secs), (7.0, 90.0))
            self.assertTrue(keeper._thread.is_alive())
            self.assertIn("TYPING_KEEPALIVE: every 7s, at most 90s per batch",
                          self.daemon_log())
        finally:
            keeper.stop(5)

    def test_the_helper_respects_the_off_switch(self):
        os.environ["ILINK_TYPING_KEEPALIVE"] = "off"
        with mock.patch.object(ilink, "_TypingKeepalive",
                               side_effect=AssertionError("must not be built")):
            self.assertIsNone(ilink._daemon_start_typing_keepalive(self.state))
        self.assertIn("TYPING_KEEPALIVE: off", self.daemon_log())

    def test_a_keeper_that_cannot_start_never_stops_the_daemon(self):
        with mock.patch.object(ilink, "_TypingKeepalive",
                               side_effect=RuntimeError("no threads left")):
            self.assertIsNone(ilink._daemon_start_typing_keepalive(self.state))
        self.assertIn("TYPING_KEEPALIVE_START_FAILED:no threads left", self.daemon_log())


@unittest.skipUnless(ilink.fcntl is not None, "the daemon needs flock (POSIX)")
class DaemonRun(BridgeCase):
    def stub(self):
        events = []

        class Stub:
            def __init__(self, state_dir, period, max_secs, log=None):
                events.append(("init", state_dir, period, max_secs))

            def start(self):
                events.append(("start",))

            def stop(self, timeout=None):
                events.append(("stop", timeout))
        return Stub, events

    def test_the_keeper_lives_exactly_as_long_as_the_daemon(self):
        Stub, events = self.stub()
        with mock.patch.object(ilink, "_TypingKeepalive", Stub):
            rc, out, _ = self.run_cmd(ilink.cmd_daemon, state_dir=self.state, once=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(events, [("init", self.state, 5.0, 300.0), ("start",),
                                  ("stop", ilink.DAEMON_TYPING_DRAIN_SECS)])

    def test_switched_off_no_keeper_is_built(self):
        os.environ["ILINK_TYPING_KEEPALIVE"] = "0"
        with mock.patch.object(ilink, "_TypingKeepalive",
                               side_effect=AssertionError("must not be built")):
            rc, out, _ = self.run_cmd(ilink.cmd_daemon, state_dir=self.state, once=True)
        self.assertEqual(rc, 0, out)

    def test_the_whole_chain_from_landing_to_the_end_of_the_work(self):
        # a real daemon loop, a real keeper thread, a fake server: the indicator
        # is lit at landing, refreshed while the batch waits and while it is
        # worked on, and cancelled when the worker is done.
        os.environ["ILINK_TYPING_KEEPALIVE"] = "0.3"
        saved = ilink.TYPING_KEEPALIVE_MIN_SECS
        ilink.TYPING_KEEPALIVE_MIN_SECS = 0.1
        self.addCleanup(setattr, ilink, "TYPING_KEEPALIVE_MIN_SECS", saved)
        # the daemon thread prints its banner: keep it out of the test output
        stdout_patch = mock.patch.object(sys, "stdout", io.StringIO())
        stdout_patch.start()
        self.addCleanup(stdout_patch.stop)
        served = []

        def getupdates(call):
            time.sleep(0.05)
            if not served:
                served.append(1)
                return {"code": 0, "msgs": [self.text_msg("m1", "do the thing")],
                        "get_updates_buf": "BUF-1"}
            return {"code": 0, "msgs": [], "get_updates_buf": "BUF-1"}

        def respond(call):
            if call.endpoint.endswith("/getupdates"):
                return getupdates(call)
            return BridgeCase.respond(self, call)
        self.respond = respond

        result = {}
        runner = threading.Thread(
            target=lambda: result.setdefault(
                "rc", ilink.cmd_daemon(state_dir=self.state, once=False)))
        runner.start()
        self.addCleanup(runner.join, 10)
        self.addCleanup(setattr, ilink, "_daemon_stop_requested", False)

        def statuses():
            return [c.body["status"] for c in self.calls_to("/sendtyping")]
        try:
            self.assertTrue(wait_until(lambda: statuses()[:1] == [1], 10),
                            "typing was never lit at landing")
            self.assertTrue(os.path.exists(self.state_path("ilink-pending.json")))
            self.assertTrue(wait_until(lambda: statuses().count(1) >= 3, 10),
                            f"no refreshes while the batch waits: {statuses()}")
            # the worker claims the batch: still being worked on, still refreshed
            os.replace(self.state_path("ilink-pending.json"),
                       self.state_path("ilink-processing.json"))
            seen = statuses().count(1)
            self.assertTrue(wait_until(lambda: statuses().count(1) >= seen + 2, 10),
                            "no refreshes while the batch is worked on")
            # the worker finishes without stopping the indicator itself
            os.unlink(self.state_path("ilink-processing.json"))
            self.assertTrue(wait_until(lambda: statuses()[-1:] == [2], 10),
                            f"never cancelled: {statuses()}")
            self.assertIsNone(ilink._typing_session_read())
            settled = len(statuses())
            time.sleep(0.6)
            self.assertEqual(len(statuses()), settled, "kept calling after the end")
        finally:
            ilink._daemon_stop_requested = True
            runner.join(15)
        self.assertFalse(runner.is_alive())
        self.assertEqual(result.get("rc"), 0)


if __name__ == "__main__":
    unittest.main()
