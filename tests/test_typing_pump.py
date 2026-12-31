#!/usr/bin/env python3
"""Tests for the daemon's background typing indicator (_TypingPump).

The "typing..." indicator is decorative, yet it used to be a synchronous
getconfig + sendtyping round trip between landing a batch and committing
its cursor, so every inbound message paid the network latency (and, on a
stalled endpoint, up to the request timeout) before the cursor moved.
The daemon now hands it to a single background worker. Pinned here:

- start() never blocks on the network;
- one slot, latest wins: a burst never piles up threads or calls;
- nothing the indicator does can break the reply flow (exceptions are
  swallowed, the worker keeps serving);
- the daemon commits the cursor WHILE the indicator is still in flight,
  and a stopping daemon waits for it only for a bounded time;
- _daemon_land_batch keeps its inline behaviour for direct callers.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_typing_pump.py
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-pump-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-pump-state-")
os.environ.setdefault("ILINK_SEND_ALLOWLIST", "*")  # test harness: allow fixture recipients
import ilink  # noqa: E402

PATH_ATTRS = ("BRIDGE", "SESSION_FILE", "CONTACTS_FILE", "SEEN_FILE",
              "SEND_AUDIT_FILE", "SEND_LEDGER_FILE", "SEND_LEDGER_LOCK_FILE",
              "DELIVERY_PENDING_FILE", "QUOTE_CACHE_FILE",
              "QUOTE_CACHE_LOCK_FILE", "TOKEN_STALE_FILE", "MEDIA_DIR",
              "LEDGER_CORRUPT_STATE_FILE")

OWNER_MSG = {
    "message_id": 4242, "message_type": 1, "from_user_id": "u1",
    "context_token": "ctx-1",
    "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
}


def wait_until(pred, timeout=5.0, step=0.005):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


class PumpUnitTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.gate = threading.Event()
        self.entered = threading.Event()
        saved = ilink._do_typing
        self.addCleanup(setattr, ilink, "_do_typing", saved)

        def fake(sender, word):
            self.calls.append((sender, word))
            self.entered.set()
            self.gate.wait(10)
            return True, "TYPING_OK"
        ilink._do_typing = fake
        self.pump = ilink._TypingPump()
        self.addCleanup(self.gate.set)  # never leave a worker parked

    def test_start_returns_while_the_network_call_is_still_blocked(self):
        t0 = time.monotonic()
        self.pump.start("u1")
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertTrue(self.entered.wait(5))
        self.assertEqual(self.calls, [("u1", "start")])
        self.gate.set()
        self.pump.drain(5)

    @staticmethod
    def workers():
        return sum(1 for t in threading.enumerate() if t.name == "ilink-typing")

    def test_latest_request_wins_and_no_threads_pile_up(self):
        self.pump.start("A")
        self.assertTrue(self.entered.wait(5))
        for sender in ("B", "C", "D"):  # arrive while A is in flight
            self.pump.start(sender)
        self.assertEqual(self.workers(), 1)  # never more than one worker
        self.gate.set()
        self.pump.drain(5)
        self.assertEqual([s for s, _ in self.calls], ["A", "D"])
        self.assertTrue(wait_until(lambda: self.workers() == 0))

    def test_a_finished_worker_is_replaced_on_the_next_start(self):
        self.gate.set()
        self.pump.start("u1")
        self.pump.drain(5)
        self.pump.start("u2")
        self.pump.drain(5)
        self.assertEqual([s for s, _ in self.calls], ["u1", "u2"])

    def test_exceptions_are_swallowed_and_the_worker_keeps_serving(self):
        self.gate.set()
        order = []

        def flaky(sender, word):
            order.append(sender)
            if sender == "bad":
                raise RuntimeError("boom")
            return True, "TYPING_OK"
        ilink._do_typing = flaky
        self.pump.start("bad")
        self.pump.drain(5)
        self.pump.start("good")
        self.pump.drain(5)
        self.assertEqual(order, ["bad", "good"])

    def test_a_request_racing_the_workers_exit_is_never_lost(self):
        self.gate.set()
        served = []
        ilink._do_typing = lambda s, w: served.append(s) or (True, "ok")
        for i in range(300):
            self.pump.start(f"s{i}")
            if i % 7 == 0:
                time.sleep(0.0005)
        self.pump.drain(5)
        self.assertTrue(wait_until(lambda: self.pump._thread is None))
        self.assertGreaterEqual(len(served), 1)
        self.assertEqual(served[-1], "s299")  # the last request always runs

    def test_a_request_landing_exactly_as_the_worker_exits_is_served(self):
        """Deterministic version of the race above. The only interleaving
        that can lose a request is: the worker has decided "nothing left"
        and released the lock, a start() slips in, and the worker then
        exits. A lock that parks the worker right after that release
        puts start() exactly there: the exit decision and clearing the
        thread slot must be one step under the lock, so start() sees "no
        worker" and spawns a new one."""
        self.gate.set()
        served = []

        class ParkingLock:
            def __init__(self, inner):
                self.inner = inner
                self.armed = False
                self.parked = threading.Event()
                self.resume = threading.Event()

            def __enter__(self):
                self.inner.acquire()
                return self

            def __exit__(self, *exc):
                self.inner.release()
                if self.armed and threading.current_thread().name == "ilink-typing":
                    self.armed = False
                    self.parked.set()
                    self.resume.wait(10)

        lock = ParkingLock(self.pump._lock)
        self.pump._lock = lock

        def call(sender, word):
            served.append(sender)
            lock.armed = True  # park the worker after its next lock section
            return True, "TYPING_OK"
        ilink._do_typing = call
        self.addCleanup(lock.resume.set)
        self.pump.start("x")
        self.assertTrue(lock.parked.wait(5), "worker never reached its exit")
        self.pump.start("y")  # lands in the window after the exit decision
        lock.resume.set()
        self.assertTrue(wait_until(lambda: served == ["x", "y"]),
                        f"a request was lost in the exit window: {served}")
        self.pump.drain(5)

    def test_drain_is_bounded_and_idle_drain_is_instant(self):
        t0 = time.monotonic()
        self.pump.drain(5)  # nothing in flight
        self.assertLess(time.monotonic() - t0, 0.2)
        self.pump.start("u1")
        self.assertTrue(self.entered.wait(5))
        t0 = time.monotonic()
        self.pump.drain(0.3)  # worker is parked on the gate
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertLess(elapsed, 1.5)


class _DaemonBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-pump-")
        self.bridge = os.path.join(self.dir, "bridge")
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.bridge)
        os.makedirs(self.state)
        self.saved_paths = {a: getattr(ilink, a) for a in PATH_ATTRS}
        d = self.bridge
        ilink.BRIDGE = d
        ilink.SESSION_FILE = os.path.join(d, "session.json")
        ilink.CONTACTS_FILE = os.path.join(d, "contacts.json")
        ilink.SEEN_FILE = os.path.join(d, "seen_ids.json")
        ilink.SEND_AUDIT_FILE = os.path.join(d, "send_audit.jsonl")
        ilink.SEND_LEDGER_FILE = os.path.join(d, "send_ledger.json")
        ilink.SEND_LEDGER_LOCK_FILE = os.path.join(d, "send_ledger.lock")
        ilink.DELIVERY_PENDING_FILE = os.path.join(d, "delivery_pending.json")
        ilink.QUOTE_CACHE_FILE = os.path.join(d, "quote_cache.json")
        ilink.QUOTE_CACHE_LOCK_FILE = os.path.join(d, "quote_cache.lock")
        ilink.TOKEN_STALE_FILE = os.path.join(d, "token_stale.json")
        ilink.LEDGER_CORRUPT_STATE_FILE = os.path.join(d, "ledger_corrupt.json")
        ilink.MEDIA_DIR = os.path.join(d, "media")
        os.makedirs(ilink.MEDIA_DIR, exist_ok=True)
        self.saved_api = ilink.api
        self.saved_state_env = os.environ.get("ILINK_HOOK_STATE_DIR")
        os.environ["ILINK_HOOK_STATE_DIR"] = self.state
        with open(os.path.join(d, "session.json"), "w") as f:
            json.dump({"bot_token": "tok", "cursor": "BUF-0"}, f)
        with open(os.path.join(d, "owner.json"), "w") as f:
            json.dump({"owner_id": "u1", "owner_ids": ["u1"]}, f)
        with open(os.path.join(d, "contacts.json"), "w") as f:
            json.dump({"u1": {"context_token": "ctx-1"}}, f)
        self.addCleanup(self._restore)

    def _restore(self):
        ilink._daemon_stop_requested = False
        for db in (ilink._ledger_db_path(), ilink._quote_db_path()):
            ilink._db_forget(db)
        ilink.api = self.saved_api
        for a, v in self.saved_paths.items():
            setattr(ilink, a, v)
        if self.saved_state_env is None:
            os.environ.pop("ILINK_HOOK_STATE_DIR", None)
        else:
            os.environ["ILINK_HOOK_STATE_DIR"] = self.saved_state_env
        shutil.rmtree(self.dir, ignore_errors=True)

    def cursor(self):
        with open(os.path.join(self.bridge, "session.json")) as f:
            return json.load(f)["cursor"]


class LandBatchTests(_DaemonBase):
    PAYLOAD = {"msgs": [dict(OWNER_MSG)],
               "commit": {"cursor": "BUF-1", "ids": ["4242"]}}

    def setUp(self):
        super().setUp()
        self.typed = []
        saved = ilink._do_typing
        self.addCleanup(setattr, ilink, "_do_typing", saved)
        ilink._do_typing = lambda to, w: self.typed.append((to, w)) or (True, "ok")

    def test_default_is_the_inline_call_direct_callers_rely_on(self):
        self.assertTrue(ilink._daemon_land_batch(self.state, self.PAYLOAD))
        self.assertEqual(self.typed, [("u1", "start")])

    def test_runner_replaces_the_inline_call(self):
        runs = []
        self.assertTrue(ilink._daemon_land_batch(
            self.state, self.PAYLOAD, start_typing=runs.append))
        self.assertEqual(runs, ["u1"])
        self.assertEqual(self.typed, [])  # not called inline as well

    def test_runner_is_not_used_for_a_non_owner_sender(self):
        msg = dict(OWNER_MSG, from_user_id="stranger")
        runs = []
        ilink._daemon_land_batch(
            self.state, {"msgs": [msg], "commit": {"cursor": "B", "ids": ["1"]}},
            start_typing=runs.append)
        self.assertEqual(runs, [])
        self.assertEqual(self.typed, [])

    def test_the_batch_is_durably_landed_before_the_runner_is_called(self):
        seen_at_call = []

        def runner(sender):
            with open(os.path.join(self.state, "ilink-pending.json")) as f:
                seen_at_call.append(json.load(f))
        ilink._daemon_land_batch(self.state, self.PAYLOAD, start_typing=runner)
        self.assertEqual(len(seen_at_call), 1)
        self.assertEqual(seen_at_call[0]["msgs"][0]["message_id"], 4242)


@unittest.skipUnless(ilink.fcntl is not None, "the daemon needs flock (POSIX)")
class DaemonLoopTests(_DaemonBase):
    def make_api(self, gate, log):
        script = [{"code": 0, "msgs": [dict(OWNER_MSG)],
                   "get_updates_buf": "BUF-1"}]

        def fake_api(method, path, body=None, token=None, timeout=40):
            log.append(path)
            if path == "ilink/bot/getupdates":
                if script:
                    return script.pop(0)
                return {"code": 0, "msgs": [],
                        "get_updates_buf": (body or {}).get("get_updates_buf", "")}
            if path == "ilink/bot/getconfig":
                return {"typing_ticket": "TICKET-1"}
            if path == "ilink/bot/sendtyping":
                gate["entered"].set()
                gate["release"].wait(15)
                return {"ret": 0}
            raise AssertionError(f"unexpected api call: {path}")
        return fake_api

    def run_daemon(self, out):
        with contextlib.redirect_stdout(out):
            return ilink.cmd_daemon(state_dir=self.state, once=True)

    def test_the_cursor_commits_while_typing_is_still_in_flight(self):
        gate = {"entered": threading.Event(), "release": threading.Event()}
        log = []
        ilink.api = self.make_api(gate, log)
        self.addCleanup(gate["release"].set)
        result = {}
        out = io.StringIO()
        t = threading.Thread(
            target=lambda: result.setdefault("code", self.run_daemon(out)))
        t.start()
        self.assertTrue(gate["entered"].wait(10), "typing never started")
        # sendtyping is parked on the network; the commit must NOT be.
        self.assertTrue(wait_until(lambda: self.cursor() == "BUF-1"),
                        "cursor commit waited for the typing indicator")
        with open(ilink.SEEN_FILE) as f:
            self.assertIn("4242", json.load(f))
        self.assertTrue(os.path.exists(os.path.join(self.state, "ilink-pending.json")))
        # The commit is stage -> seen -> cursor -> drop the staging file;
        # the last step trails the cursor by a moment, so wait for it
        # (still while sendtyping is parked: the gate is not released).
        staging = os.path.join(self.state, ilink.DAEMON_COMMIT_PENDING_NAME)
        self.assertTrue(wait_until(lambda: not os.path.exists(staging)),
                        "the commit never finished while typing was parked")
        self.assertFalse(gate["release"].is_set())
        gate["release"].set()
        t.join(20)
        self.assertFalse(t.is_alive())
        self.assertEqual(result.get("code"), 0)
        self.assertEqual(log.count("ilink/bot/sendtyping"), 1)
        self.assertIn("DAEMON_STOP", out.getvalue())

    def test_a_stopping_daemon_lets_an_in_flight_typing_call_finish(self):
        log = []

        def api(method, path, body=None, token=None, timeout=40):
            if path == "ilink/bot/getupdates":
                if "got" not in log:
                    log.append("got")
                    return {"code": 0, "msgs": [dict(OWNER_MSG)],
                            "get_updates_buf": "BUF-1"}
                return {"code": 0, "msgs": [], "get_updates_buf": "BUF-1"}
            if path == "ilink/bot/getconfig":
                return {"typing_ticket": "TICKET-1"}
            if path == "ilink/bot/sendtyping":
                time.sleep(0.4)  # far longer than the commit takes
                log.append("typing-done")
                return {"ret": 0}
            raise AssertionError(path)
        ilink.api = api
        self.assertEqual(self.run_daemon(io.StringIO()), 0)
        # cmd_daemon(once) returned: it must have waited for the call
        # (a daemon that exits mid-request would drop the indicator).
        self.assertIn("typing-done", log)

    def test_a_stalled_typing_call_cannot_hold_the_shutdown_hostage(self):
        saved = ilink.DAEMON_TYPING_DRAIN_SECS
        ilink.DAEMON_TYPING_DRAIN_SECS = 0.3
        self.addCleanup(setattr, ilink, "DAEMON_TYPING_DRAIN_SECS", saved)
        gate = {"entered": threading.Event(), "release": threading.Event()}
        ilink.api = self.make_api(gate, [])
        self.addCleanup(gate["release"].set)  # unpark the daemon thread
        t0 = time.monotonic()
        code = self.run_daemon(io.StringIO())
        elapsed = time.monotonic() - t0
        self.assertEqual(code, 0)
        self.assertLess(elapsed, 5.0)  # the call is parked for 15 s
        self.assertEqual(self.cursor(), "BUF-1")  # and the batch is committed

    def test_typing_failures_never_reach_the_reply_flow(self):
        log = []

        def api(method, path, body=None, token=None, timeout=40):
            log.append(path)
            if path == "ilink/bot/getupdates":
                if len([p for p in log if p == path]) == 1:
                    return {"code": 0, "msgs": [dict(OWNER_MSG)],
                            "get_updates_buf": "BUF-1"}
                return {"code": 0, "msgs": [], "get_updates_buf": "BUF-1"}
            raise OSError("network is down")  # getconfig / sendtyping
        ilink.api = api
        code = self.run_daemon(io.StringIO())
        self.assertEqual(code, 0)
        self.assertEqual(self.cursor(), "BUF-1")
        with open(os.path.join(self.state, "ilink-pending.json")) as f:
            self.assertEqual(len(json.load(f)["msgs"]), 1)


if __name__ == "__main__":
    unittest.main()
