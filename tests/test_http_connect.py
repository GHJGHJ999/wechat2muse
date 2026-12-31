#!/usr/bin/env python3
"""Tests for the bounded, address-racing connect behind ilink.api().

socket.create_connection() tries a host's addresses one after another and
gives each the whole request timeout, so a name whose first address goes
nowhere stalled every new connection by up to 40 s. ilink.py now

    - bounds the connect phase (TCP, plus the TLS handshake for https) by
      ILINK_CONNECT_TIMEOUT (default 10 s) — the request keeps its own
      timeout once the connection is up;
    - races the addresses of a multi-address name the way RFC 8305
      describes (the next one starts when the previous attempt failed or
      after 250 ms; first to complete wins; losers are closed);
    - leaves a single-address host on exactly the path create_connection
      takes, and gives the stock classes back with ILINK_CONNECT_HEDGE=0.

Everything here runs against REAL loopback sockets. A "dead" address is a
listener whose accept queue is full, so the kernel silently drops further
SYNs (Linux; those tests are skipped elsewhere); a "refused" one is a port
nobody listens on. Fabricated getaddrinfo() answers (several addresses on
the same loopback host, different ports) stand in for a multi-address name.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_http_connect.py
"""
import errno
import gc
import http.server
import json
import os
import selectors
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import warnings
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-connect-")
STATE_DIR = tempfile.mkdtemp(prefix="ilink-test-connect-state-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
os.environ.setdefault("ILINK_SEND_ALLOWLIST", "*")  # test harness: allow fixture recipients
import ilink  # noqa: E402

LINUX = sys.platform.startswith("linux")
HAVE_PROC_FD = os.path.isdir("/proc/self/fd")
_REAL_GETADDRINFO = socket.getaddrinfo


def _infos(*ports, family=socket.AF_INET):
    """getaddrinfo()-shaped answers: the same loopback host, one entry per
    port — each port plays the part of one address of a multi-address name."""
    host = "::1" if family == socket.AF_INET6 else "127.0.0.1"
    return [(family, socket.SOCK_STREAM, 6, "", (host, p)) for p in ports]


def _fake_getaddrinfo(table):
    def fake(host, port, *args, **kwargs):
        if host in table:
            return list(table[host])
        return _REAL_GETADDRINFO(host, port, *args, **kwargs)
    return fake


class _Listener:
    """A loopback listener: the kernel completes connects for it."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]

    def saw_connection(self, wait=0.3):
        self.sock.settimeout(wait)
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return False
        conn.close()
        return True

    def close(self):
        self.sock.close()


class _BlackHole:
    """A loopback listener that silently swallows new connections: its
    accept queue is full, so the kernel drops every further SYN and the
    connecting side waits, as it would for an unreachable address."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(0)
        self.port = self.sock.getsockname()[1]
        self.filler = socket.socket()
        self.filler.settimeout(2.0)
        self.filler.connect(("127.0.0.1", self.port))  # fills the queue
        probe = socket.socket()
        probe.settimeout(0.1)  # a loopback connect that works is instant
        try:
            probe.connect(("127.0.0.1", self.port))
        except OSError:
            return  # dropped, as intended
        finally:
            probe.close()
        self.close()
        raise unittest.SkipTest("cannot build a black-hole listener here")

    def close(self):
        self.filler.close()
        self.sock.close()


def _refused_port():
    """A port nobody listens on (connect is refused at once)."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _open_fds():
    return len(os.listdir("/proc/self/fd"))


class ConnectCase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)  # an exported switch must not leak in
        env.start()
        self.addCleanup(env.stop)
        for name in ("ILINK_CONNECT_HEDGE", "ILINK_CONNECT_TIMEOUT"):
            os.environ.pop(name, None)

    def listener(self):
        lst = _Listener()
        self.addCleanup(lst.close)
        return lst

    def black_hole(self):
        bh = _BlackHole()
        self.addCleanup(bh.close)
        return bh

    def race(self, *args, **kwargs):
        sock = ilink._race_connect(*args, **kwargs)
        self.addCleanup(sock.close)
        return sock


# --------------------------------------------------------------------------
class InterleaveTests(unittest.TestCase):
    A4 = (socket.AF_INET, 1, 6, "", ("192.0.2.1", 80))
    B4 = (socket.AF_INET, 1, 6, "", ("192.0.2.2", 80))
    C4 = (socket.AF_INET, 1, 6, "", ("192.0.2.3", 80))
    A6 = (socket.AF_INET6, 1, 6, "", ("2001:db8::1", 80, 0, 0))
    B6 = (socket.AF_INET6, 1, 6, "", ("2001:db8::2", 80, 0, 0))

    def test_empty(self):
        self.assertEqual(ilink._interleave_families([]), [])

    def test_one_family_keeps_the_resolver_order(self):
        infos = [self.A4, self.B4, self.C4]
        self.assertEqual(ilink._interleave_families(infos), infos)

    def test_families_alternate_starting_with_the_first_result(self):
        got = ilink._interleave_families([self.A6, self.B6, self.A4, self.B4])
        self.assertEqual(got, [self.A6, self.A4, self.B6, self.B4])

    def test_the_first_result_decides_which_family_leads(self):
        got = ilink._interleave_families([self.A4, self.A6, self.B4, self.C4])
        self.assertEqual(got, [self.A4, self.A6, self.B4, self.C4])
        got = ilink._interleave_families([self.A6, self.A4, self.B4, self.C4])
        self.assertEqual(got, [self.A6, self.A4, self.B4, self.C4])

    def test_the_longer_family_finishes_the_list(self):
        got = ilink._interleave_families([self.A4, self.B4, self.C4, self.A6])
        self.assertEqual(got, [self.A4, self.A6, self.B4, self.C4])

    def test_every_address_is_kept_and_the_input_is_untouched(self):
        infos = [self.A6, self.A4, self.B4, self.B6, self.C4]
        before = list(infos)
        got = ilink._interleave_families(infos)
        self.assertEqual(infos, before)
        self.assertEqual(sorted(map(repr, got)), sorted(map(repr, infos)))
        self.assertEqual(len(got), len(infos))


# --------------------------------------------------------------------------
class SettingsTests(unittest.TestCase):
    def cap(self, value):
        with mock.patch.dict(os.environ, {"ILINK_CONNECT_TIMEOUT": value}):
            return ilink._connect_timeout_cap()

    def hedge(self, value):
        with mock.patch.dict(os.environ, {"ILINK_CONNECT_HEDGE": value}):
            return ilink._connect_hedge_enabled()

    def test_defaults(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("ILINK_CONNECT_TIMEOUT", None)
            os.environ.pop("ILINK_CONNECT_HEDGE", None)
            self.assertEqual(ilink._connect_timeout_cap(), 10.0)
            self.assertTrue(ilink._connect_hedge_enabled())
        self.assertEqual(ilink.CONNECT_ATTEMPT_DELAY_SECS, 0.25)

    def test_cap_is_clamped_and_junk_reads_as_the_default(self):
        self.assertEqual(self.cap("2.5"), 2.5)
        self.assertEqual(self.cap(" 7 "), 7.0)
        self.assertEqual(self.cap("0.2"), 1.0)
        self.assertEqual(self.cap("0"), 1.0)
        self.assertEqual(self.cap("-5"), 1.0)
        self.assertEqual(self.cap("1000"), 60.0)
        for junk in ("", "abc", "nan", "1,5"):
            self.assertEqual(self.cap(junk), 10.0, junk)

    def test_only_off_words_switch_the_race_off(self):
        for word in ("0", "false", "False", "no", "off", " OFF ", " 0 "):
            self.assertFalse(self.hedge(word), word)
        for word in ("", "1", "true", "yes", "on", "anything", "2"):
            self.assertTrue(self.hedge(word), word)

    def test_connection_in_progress_codes(self):
        self.assertIn(errno.EINPROGRESS, ilink._CONNECT_IN_PROGRESS)
        self.assertIn(errno.EWOULDBLOCK, ilink._CONNECT_IN_PROGRESS)
        self.assertNotIn(errno.ECONNREFUSED, ilink._CONNECT_IN_PROGRESS)
        self.assertNotIn(0, ilink._CONNECT_IN_PROGRESS)


# --------------------------------------------------------------------------
class RaceTests(ConnectCase):
    def test_a_failure_starts_the_next_address_at_once(self):
        good = self.listener()
        t0 = time.monotonic()
        # A 3 s stagger would show: the refused attempt must not wait for it.
        sock = self.race(_infos(_refused_port(), good.port), 5.0, 3.0, None)
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(sock.getpeername()[1], good.port)

    def test_an_immediate_failure_starts_the_next_address_at_once(self):
        # connect_ex() itself reports the error (no network, bad route ...).
        good = self.listener()
        real = socket.socket.connect_ex

        def connect_ex(sock, addr):
            if addr[1] == 1:
                return errno.ENETUNREACH
            return real(sock, addr)

        with mock.patch.object(socket.socket, "connect_ex", connect_ex):
            t0 = time.monotonic()
            sock = self.race(_infos(1, good.port), 5.0, 3.0, None)
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(sock.getpeername()[1], good.port)

    def test_an_immediate_failure_with_nothing_else_is_raised(self):
        with mock.patch.object(socket.socket, "connect_ex",
                               lambda s, a: errno.ENETUNREACH):
            with self.assertRaises(OSError) as ctx:
                ilink._race_connect(_infos(1, 2), 5.0, 0.2, None)
        self.assertEqual(ctx.exception.errno, errno.ENETUNREACH)

    def test_a_slow_first_address_is_overtaken_after_the_delay(self):
        bh, good = self.black_hole(), self.listener()
        t0 = time.monotonic()
        sock = self.race(_infos(bh.port, good.port), 5.0, 0.3, None)
        took = time.monotonic() - t0
        self.assertGreaterEqual(took, 0.25)
        self.assertLess(took, 2.0)
        self.assertEqual(sock.getpeername()[1], good.port)

    def test_the_first_address_wins_and_the_second_is_never_tried(self):
        first, second = self.listener(), self.listener()
        sock = self.race(_infos(first.port, second.port), 5.0, 1.0, None)
        self.assertEqual(sock.getpeername()[1], first.port)
        self.assertFalse(second.saw_connection(0.3))

    def test_a_late_winner_beats_a_slower_earlier_attempt(self):
        # first: dead; second: starts after the delay and wins; third: never.
        bh, good, spare = (self.black_hole(), self.listener(),
                           self.listener())
        sock = self.race(_infos(bh.port, good.port, spare.port), 5.0, 0.2,
                         None)
        self.assertEqual(sock.getpeername()[1], good.port)
        self.assertFalse(spare.saw_connection(0.3))

    def test_the_deadline_ends_the_wait(self):
        bh = self.black_hole()
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            ilink._race_connect(_infos(bh.port), 0.5, 0.25, None)
        took = time.monotonic() - t0
        self.assertGreaterEqual(took, 0.45)
        self.assertLess(took, 2.0)

    def test_every_address_dead_times_out_once_not_per_address(self):
        a, b = self.black_hole(), self.black_hole()
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            ilink._race_connect(_infos(a.port, b.port), 0.6, 0.2, None)
        self.assertLess(time.monotonic() - t0, 2.0)  # not 2 x 0.6 + ...

    def test_all_refused_reports_the_last_error(self):
        t0 = time.monotonic()
        with self.assertRaises(ConnectionRefusedError):
            ilink._race_connect(
                _infos(_refused_port(), _refused_port()), 5.0, 0.25, None)
        self.assertLess(time.monotonic() - t0, 1.5)

    def test_a_pending_attempt_at_the_deadline_is_a_timeout_not_the_old_error(self):
        bh = self.black_hole()
        with self.assertRaises(TimeoutError):
            ilink._race_connect(_infos(_refused_port(), bh.port), 0.5, 0.1,
                                None)

    def test_no_addresses(self):
        with self.assertRaises(OSError):
            ilink._race_connect([], 1.0, 0.25, None)

    def test_the_winner_is_returned_blocking(self):
        good = self.listener()
        sock = self.race(_infos(good.port), 5.0, 0.25, None)
        self.assertIsNone(sock.gettimeout())

    def test_source_address_is_bound(self):
        good = self.listener()
        src = _refused_port()  # a free local port
        sock = self.race(_infos(good.port), 5.0, 0.25, ("127.0.0.1", src))
        self.assertEqual(sock.getsockname(), ("127.0.0.1", src))

    def test_an_unusable_source_address_fails_the_attempt(self):
        good = self.listener()
        with self.assertRaises(OSError):
            ilink._race_connect(_infos(good.port), 5.0, 0.25,
                                ("203.0.113.77", 0))  # not a local address

    @unittest.skipUnless(HAVE_PROC_FD, "needs /proc/self/fd")
    def test_no_socket_outlives_the_race(self):
        good, other = self.listener(), self.listener()
        refused = _refused_port()
        bh = self.black_hole() if LINUX else None

        def scenarios():
            s = ilink._race_connect(_infos(refused, good.port), 5.0, 3.0, None)
            s.close()
            s = ilink._race_connect(_infos(good.port, other.port), 5.0, 0.2,
                                    None)
            s.close()
            if bh is not None:
                s = ilink._race_connect(_infos(bh.port, good.port, other.port),
                                        5.0, 0.2, None)
                s.close()
                with self.assertRaises(TimeoutError):
                    ilink._race_connect(_infos(bh.port, bh.port), 0.4, 0.1,
                                        None)
            with self.assertRaises(ConnectionRefusedError):
                ilink._race_connect(_infos(refused, refused), 5.0, 0.1, None)

        scenarios()  # warm-up: lazily opened descriptors settle
        before = _open_fds()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            scenarios()
            gc.collect()  # a socket dropped unclosed would be reported here
        self.assertEqual(_open_fds(), before)
        self.assertEqual([str(w.message) for w in caught
                          if issubclass(w.category, ResourceWarning)], [])


# --------------------------------------------------------------------------
# A deterministic model of the network and of the clock: the real-socket
# tests above prove the race on the kernel's TCP stack, this one pins the
# exact schedule (which address starts when, who is closed, what is raised)
# without sleeping and including the asynchronous failures a loopback
# kernel never reports (a refusal that arrives after the connect started).
class _FakeSock:
    def __init__(self, sim, family):
        self.sim = sim
        self.family = family
        self.sockaddr = None
        self.so_error = 0
        self.blocking = None
        self.bound = None
        self.closed = False
        sim.made.append(self)

    def setblocking(self, flag):
        self.blocking = flag

    def bind(self, addr):
        self.bound = addr

    def connect_ex(self, sockaddr):
        sim = self.sim
        self.sockaddr = sockaddr
        sim.started.append((round(sim.now - sim.t0, 6), sockaddr))
        kind, after = sim.script[sockaddr]
        if kind == "now_ok":
            return 0
        if kind == "now_error":
            return errno.ENETUNREACH
        if kind == "raise":
            raise OverflowError("port must be 0-65535")
        if kind != "hang":
            self.so_error = {"ok": 0, "refuse": errno.ECONNREFUSED,
                             "reset": errno.ECONNRESET}[kind]
            sim.due.append((sim.now + after, self))
        return errno.EINPROGRESS

    def getsockopt(self, level, option):
        assert (level, option) == (socket.SOL_SOCKET, socket.SO_ERROR)
        return self.so_error

    def close(self):
        self.closed = True
        self.sim.closed.append(self)


class _FakeSelector:
    def __init__(self, sim):
        self.sim = sim
        self.registered = []
        self.closed = False

    def register(self, sock, events):
        assert events == selectors.EVENT_WRITE
        self.registered.append(sock)

    def unregister(self, sock):
        self.registered.remove(sock)

    def select(self, timeout):
        sim = self.sim
        # What select()/poll() do with a socket closed behind their back.
        if any(s.closed for s in self.registered):
            raise ValueError("a closed socket is still registered")
        due = [(t, s) for t, s in sim.due if s in self.registered]
        if due and min(t for t, _ in due) - sim.now <= timeout:
            sim.now = max(sim.now, min(t for t, _ in due))
            ready = [s for t, s in due if t <= sim.now + 1e-9]
            sim.due = [(t, s) for t, s in sim.due if s not in ready]
            return [(types.SimpleNamespace(fileobj=s), selectors.EVENT_WRITE)
                    for s in ready]
        sim.now += max(timeout, 0)
        return []

    def close(self):
        self.closed = True


class _Sim:
    def __init__(self, script):
        self.script = script  # {sockaddr: (kind, seconds until it completes)}
        self.t0 = self.now = 1000.0
        self.started, self.closed, self.made, self.due = [], [], [], []
        self.selector = None

    def elapsed(self):
        return round(self.now - self.t0, 6)

    def run(self, addrs, timeout=5.0, delay=0.25, source=None):
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", a) for a in addrs]

        def make_selector():
            self.selector = _FakeSelector(self)
            return self.selector

        with mock.patch.object(ilink.time, "monotonic", lambda: self.now), \
                mock.patch.object(ilink.socket, "socket",
                                  lambda family, socktype, proto:
                                  _FakeSock(self, family)), \
                mock.patch.object(ilink.selectors, "DefaultSelector",
                                  make_selector):
            return ilink._race_connect(infos, timeout, delay, source)


A, B, C, D = (("192.0.2.%d" % n, 80) for n in (1, 2, 3, 4))


class SimulatedRaceTests(unittest.TestCase):
    def won(self, script, addrs, **kw):
        sim = _Sim(script)
        winner = sim.run(addrs, **kw)
        self.assertIs(winner.blocking, True)
        self.assertFalse(winner.closed)
        self.assertTrue(sim.selector.closed)
        self.assertNotIn(winner, sim.selector.registered)
        return sim, winner

    def failed(self, script, addrs, exc, **kw):
        sim = _Sim(script)
        with self.assertRaises(exc) as ctx:
            sim.run(addrs, **kw)
        self.assertTrue(sim.selector.closed)
        self.assertTrue(all(s.closed for s in sim.made))  # nothing left open
        return sim, ctx.exception

    def test_the_next_address_starts_after_the_delay(self):
        sim, win = self.won({A: ("hang", 0), B: ("ok", 0.05)}, [A, B])
        self.assertEqual(sim.started, [(0.0, A), (0.25, B)])
        self.assertEqual(win.sockaddr, B)
        self.assertEqual(sim.elapsed(), 0.3)
        self.assertEqual([s.sockaddr for s in sim.closed], [A])

    def test_the_first_address_wins_before_the_delay_and_nothing_else_starts(self):
        sim, win = self.won({A: ("ok", 0.05), B: ("ok", 0.05)}, [A, B])
        self.assertEqual(sim.started, [(0.0, A)])
        self.assertEqual(win.sockaddr, A)
        self.assertEqual(sim.elapsed(), 0.05)
        self.assertEqual(sim.closed, [])

    def test_a_failure_the_selector_reports_starts_the_next_address_at_once(self):
        sim, win = self.won({A: ("refuse", 0.1), B: ("ok", 0.05)}, [A, B])
        self.assertEqual(sim.started, [(0.0, A), (0.1, B)])  # not at 0.25
        self.assertEqual(win.sockaddr, B)
        self.assertEqual(sim.elapsed(), 0.15)
        self.assertEqual([s.sockaddr for s in sim.closed], [A])

    def test_an_immediate_failure_starts_the_next_address_at_once(self):
        sim, win = self.won({A: ("now_error", 0), B: ("ok", 0.05)}, [A, B])
        self.assertEqual(sim.started, [(0.0, A), (0.0, B)])
        self.assertEqual(win.sockaddr, B)
        self.assertEqual(sim.elapsed(), 0.05)

    def test_an_immediate_failure_while_another_attempt_is_pending(self):
        sim, win = self.won({A: ("hang", 0), B: ("now_error", 0),
                             C: ("ok", 0.05)}, [A, B, C])
        # B starts with the delay, fails at once; C must not wait for another 0.25.
        self.assertEqual(sim.started, [(0.0, A), (0.25, B), (0.25, C)])
        self.assertEqual(win.sockaddr, C)
        self.assertEqual(sim.elapsed(), 0.3)
        self.assertEqual({s.sockaddr for s in sim.closed}, {A, B})

    def test_a_failure_while_another_attempt_is_still_pending(self):
        # A is still waiting when B (started at 0.25) is refused at 0.30:
        # C must start at 0.30, not at B's start + the delay (0.50).
        sim, win = self.won({A: ("hang", 0), B: ("refuse", 0.05),
                             C: ("ok", 0.05)}, [A, B, C])
        self.assertEqual(sim.started, [(0.0, A), (0.25, B), (0.3, C)])
        self.assertEqual(win.sockaddr, C)
        self.assertEqual(sim.elapsed(), 0.35)
        self.assertEqual({s.sockaddr for s in sim.closed}, {A, B})

    def test_an_unexpected_error_closes_every_socket_and_propagates(self):
        # Not an OSError: nothing may be left open, the error is not swallowed.
        sim, err = self.failed({A: ("hang", 0), B: ("raise", 0)}, [A, B],
                               OverflowError)
        self.assertEqual(sim.started, [(0.0, A), (0.25, B)])
        self.assertEqual(len(sim.made), 2)  # B's fresh socket was closed too

    def test_an_address_that_connects_at_once_wins_and_closes_the_pending_one(self):
        sim, win = self.won({A: ("hang", 0), B: ("now_ok", 0)}, [A, B])
        self.assertEqual(sim.started, [(0.0, A), (0.25, B)])
        self.assertEqual(win.sockaddr, B)
        self.assertEqual([s.sockaddr for s in sim.closed], [A])
        sim, win = self.won({A: ("now_ok", 0), B: ("hang", 0)}, [A, B])
        self.assertEqual(sim.started, [(0.0, A)])
        self.assertEqual(sim.elapsed(), 0.0)
        self.assertEqual(sim.selector.registered, [])

    def test_the_first_to_complete_wins_not_the_first_to_start(self):
        sim, win = self.won({A: ("ok", 0.4), B: ("ok", 0.05)}, [A, B])
        self.assertEqual(win.sockaddr, B)
        self.assertEqual(sim.elapsed(), 0.3)
        self.assertEqual([s.sockaddr for s in sim.closed], [A])

    def test_dead_addresses_are_stepped_through_at_the_delay(self):
        sim, win = self.won({A: ("hang", 0), B: ("hang", 0), C: ("ok", 0.01)},
                            [A, B, C])
        self.assertEqual(sim.started, [(0.0, A), (0.25, B), (0.5, C)])
        self.assertEqual(win.sockaddr, C)
        self.assertEqual(sim.elapsed(), 0.51)
        self.assertEqual({s.sockaddr for s in sim.closed}, {A, B})

    def test_two_completions_in_one_batch_the_first_one_wins(self):
        # A completes at 0.30; B starts at 0.25 and completes at 0.30 too.
        sim, win = self.won({A: ("ok", 0.3), B: ("ok", 0.05)}, [A, B])
        self.assertEqual(win.sockaddr, A)
        self.assertEqual([s.sockaddr for s in sim.closed], [B])

    def test_a_failure_and_a_win_in_one_batch(self):
        sim, win = self.won({A: ("refuse", 0.3), B: ("ok", 0.05)}, [A, B])
        self.assertEqual(win.sockaddr, B)
        self.assertEqual([s.sockaddr for s in sim.closed], [A])

    def test_the_deadline_cuts_the_stagger(self):
        sim, err = self.failed({A: ("hang", 0), B: ("hang", 0)}, [A, B],
                               TimeoutError, timeout=0.1, delay=0.25)
        self.assertEqual(sim.started, [(0.0, A)])  # B was never started
        self.assertEqual(sim.elapsed(), 0.1)

    def test_every_address_dead_runs_into_the_deadline_with_all_started(self):
        sim, err = self.failed(
            {a: ("hang", 0) for a in (A, B, C, D)}, [A, B, C, D],
            TimeoutError, timeout=1.0, delay=0.25)
        self.assertEqual(sim.started,
                         [(0.0, A), (0.25, B), (0.5, C), (0.75, D)])
        self.assertEqual(sim.elapsed(), 1.0)

    def test_when_everything_fails_the_last_error_is_raised(self):
        sim, err = self.failed({A: ("refuse", 0.1), B: ("reset", 0.05)},
                               [A, B], ConnectionResetError)
        self.assertEqual(err.errno, errno.ECONNRESET)
        self.assertEqual(sim.started, [(0.0, A), (0.1, B)])
        self.assertEqual(sim.elapsed(), 0.15)

    def test_an_immediate_error_is_the_error_raised_when_nothing_else_works(self):
        sim, err = self.failed({A: ("refuse", 0.02), B: ("now_error", 0)},
                               [A, B], OSError, delay=0.05)
        self.assertEqual(err.errno, errno.ENETUNREACH)  # B came last
        self.assertEqual(sim.started, [(0.0, A), (0.02, B)])

    def test_a_pending_attempt_at_the_deadline_beats_an_earlier_error(self):
        sim, err = self.failed({A: ("refuse", 0.05), B: ("hang", 0)}, [A, B],
                               TimeoutError, timeout=0.5, delay=0.25)
        self.assertEqual(sim.started, [(0.0, A), (0.05, B)])

    def test_the_source_address_is_bound_before_each_connect(self):
        sim, win = self.won({A: ("hang", 0), B: ("ok", 0.05)}, [A, B],
                            source=("192.0.2.99", 0))
        self.assertEqual([s.bound for s in sim.made],
                         [("192.0.2.99", 0), ("192.0.2.99", 0)])
        sim, win = self.won({A: ("ok", 0.05)}, [A])
        self.assertEqual([s.bound for s in sim.made], [None])

    def test_every_socket_is_non_blocking_until_it_wins(self):
        sim, win = self.won({A: ("hang", 0), B: ("ok", 0.05)}, [A, B])
        self.assertEqual([(s.sockaddr, s.blocking) for s in sim.made],
                         [(A, False), (B, True)])


# --------------------------------------------------------------------------
class CreateConnectionTests(ConnectCase):
    def with_addresses(self, infos):
        return mock.patch.object(
            socket, "getaddrinfo", _fake_getaddrinfo({"multi.test": infos}))

    def test_one_address_does_not_race(self):
        good = self.listener()
        boom = mock.Mock(side_effect=AssertionError("raced a single address"))
        with self.with_addresses(_infos(good.port)), \
                mock.patch.object(ilink, "_race_connect", boom):
            sock = ilink._hedged_create_connection(("multi.test", 80), 7.0)
        self.addCleanup(sock.close)
        self.assertEqual(sock.gettimeout(), 7.0)
        self.assertEqual(sock.getpeername()[1], good.port)
        boom.assert_not_called()

    def test_one_address_refused(self):
        with self.with_addresses(_infos(_refused_port())):
            with self.assertRaises(ConnectionRefusedError):
                ilink._hedged_create_connection(("multi.test", 80), 7.0)

    @unittest.skipUnless(LINUX, "needs a black-hole listener")
    def test_one_address_obeys_the_timeout_it_is_given(self):
        bh = self.black_hole()
        t0 = time.monotonic()
        with self.with_addresses(_infos(bh.port)):
            with self.assertRaises(TimeoutError):
                ilink._hedged_create_connection(("multi.test", 80), 0.5)
        self.assertLess(time.monotonic() - t0, 2.0)

    def test_one_address_source_address(self):
        good = self.listener()
        src = _refused_port()  # a free local port
        with self.with_addresses(_infos(good.port)):
            sock = ilink._hedged_create_connection(
                ("multi.test", 80), 5.0, ("127.0.0.1", src))
        self.addCleanup(sock.close)
        self.assertEqual(sock.getsockname(), ("127.0.0.1", src))

    def test_one_address_leaves_no_socket_behind_on_failure(self):
        if not HAVE_PROC_FD:
            self.skipTest("needs /proc/self/fd")
        dead = _refused_port()
        with self.with_addresses(_infos(dead)):
            for _ in range(2):
                with self.assertRaises(ConnectionRefusedError):
                    ilink._hedged_create_connection(("multi.test", 80), 2.0)
            before = _open_fds()
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                for _ in range(5):
                    with self.assertRaises(ConnectionRefusedError):
                        ilink._hedged_create_connection(
                            ("multi.test", 80), 2.0)
                gc.collect()  # a socket dropped unclosed would be reported
        self.assertEqual(_open_fds(), before)
        self.assertEqual([str(w.message) for w in caught
                          if issubclass(w.category, ResourceWarning)], [])

    @unittest.skipUnless(LINUX, "needs a black-hole listener")
    def test_several_addresses_race_and_the_timeout_is_restored(self):
        bh, good = self.black_hole(), self.listener()
        with self.with_addresses(_infos(bh.port, good.port)), \
                mock.patch.object(ilink, "CONNECT_ATTEMPT_DELAY_SECS", 0.2):
            t0 = time.monotonic()
            sock = ilink._hedged_create_connection(("multi.test", 80), 9.0)
            took = time.monotonic() - t0
        self.addCleanup(sock.close)
        self.assertLess(took, 2.0)
        self.assertEqual(sock.gettimeout(), 9.0)
        self.assertEqual(sock.getpeername()[1], good.port)

    def test_the_race_gets_the_interleaved_list_the_delay_and_the_timeout(self):
        v6a, v6b = _infos(1, family=socket.AF_INET6)[0], _infos(
            2, family=socket.AF_INET6)[0]
        v4a = _infos(3)[0]
        seen = {}
        sentinel = mock.Mock()

        def fake_race(infos, timeout, delay, source):
            seen.update(infos=infos, timeout=timeout, delay=delay,
                        source=source)
            return sentinel

        with self.with_addresses([v6a, v6b, v4a]), \
                mock.patch.object(ilink, "_race_connect", fake_race):
            out = ilink._hedged_create_connection(
                ("multi.test", 80), 6.0, ("127.0.0.1", 0))
        self.assertIs(out, sentinel)
        self.assertEqual(seen["infos"], [v6a, v4a, v6b])
        self.assertEqual(seen["timeout"], 6.0)
        self.assertEqual(seen["delay"], ilink.CONNECT_ATTEMPT_DELAY_SECS)
        self.assertEqual(seen["source"], ("127.0.0.1", 0))
        sentinel.settimeout.assert_called_once_with(6.0)

    def test_resolver_errors_pass_through_unchanged(self):
        err = socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        with mock.patch.object(socket, "getaddrinfo", side_effect=err):
            with self.assertRaises(socket.gaierror) as ctx:
                ilink._hedged_create_connection(("nowhere.test", 80), 5.0)
        self.assertIs(ctx.exception, err)

    def test_an_empty_answer_is_an_error(self):
        with self.with_addresses([]):
            with self.assertRaises(OSError):
                ilink._hedged_create_connection(("multi.test", 80), 5.0)

    def test_no_timeout_means_the_stock_function(self):
        stock = mock.Mock(return_value="stock-socket")
        with mock.patch.object(socket, "create_connection", stock):
            out = ilink._hedged_create_connection(("host.test", 80), None,
                                                  ("127.0.0.1", 0))
            self.assertEqual(out, "stock-socket")
            stock.assert_called_once_with(("host.test", 80), None,
                                          ("127.0.0.1", 0))
            stock.reset_mock()
            ilink._hedged_create_connection(("host.test", 80))
            stock.assert_called_once_with(("host.test", 80),
                                          socket._GLOBAL_DEFAULT_TIMEOUT, None)


# --------------------------------------------------------------------------
class ConnectionClassTests(ConnectCase):
    def new(self, scheme="http", port=1, timeout=30, **env):
        with mock.patch.dict(os.environ, env):
            return ilink._new_connection(scheme, "127.0.0.1", port, timeout)

    def test_the_pool_opens_the_bounded_classes_by_default(self):
        http_conn = self.new("http")
        self.assertIsInstance(http_conn, ilink._BoundedHTTPConnection)
        if ilink._ssl is not None:
            https_conn = self.new("https")
            self.assertIsInstance(https_conn, ilink._BoundedHTTPSConnection)
            self.assertEqual(https_conn.timeout, 30)

    def test_the_switch_gives_the_stock_classes_back(self):
        import http.client
        for word in ("0", "off", "false", "no"):
            conn = self.new("http", ILINK_CONNECT_HEDGE=word)
            self.assertIs(type(conn), http.client.HTTPConnection, word)
            if ilink._ssl is not None:
                conn = self.new("https", ILINK_CONNECT_HEDGE=word)
                self.assertIs(type(conn), http.client.HTTPSConnection, word)

    def test_connects_are_counted_as_before(self):
        before = ilink.HTTP_STATS["connects"]
        self.new("http")
        self.new("http", ILINK_CONNECT_HEDGE="0")
        self.assertEqual(ilink.HTTP_STATS["connects"], before + 2)

    def test_the_request_timeout_is_back_once_connected(self):
        good = self.listener()
        conn = self.new("http", port=good.port, timeout=30)
        self.addCleanup(conn.close)
        conn.connect()
        self.assertEqual(conn.timeout, 30)
        self.assertEqual(conn.sock.gettimeout(), 30)

    def test_a_request_timeout_below_the_cap_is_left_alone(self):
        good = self.listener()
        conn = self.new("http", port=good.port, timeout=3,
                        ILINK_CONNECT_TIMEOUT="10")
        self.addCleanup(conn.close)
        conn.connect()
        self.assertEqual(conn.timeout, 3)
        self.assertEqual(conn.sock.gettimeout(), 3)

    def test_nagle_stays_off(self):
        good = self.listener()
        conn = self.new("http", port=good.port)
        self.addCleanup(conn.close)
        conn.connect()
        self.assertTrue(conn.sock.getsockopt(socket.IPPROTO_TCP,
                                             socket.TCP_NODELAY))

    @unittest.skipUnless(LINUX, "needs a black-hole listener")
    def test_a_short_request_timeout_still_bounds_the_connect(self):
        bh = self.black_hole()  # the default cap (10 s) is above 1 s
        conn = self.new("http", port=bh.port, timeout=1)
        self.addCleanup(conn.close)
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            conn.connect()
        took = time.monotonic() - t0
        self.assertGreaterEqual(took, 0.9)
        self.assertLess(took, 3.0)

    @unittest.skipUnless(LINUX, "needs a black-hole listener")
    def test_no_request_timeout_means_the_cap_bounds_the_connect(self):
        bh, good = self.black_hole(), self.listener()
        with mock.patch.dict(os.environ, {"ILINK_CONNECT_TIMEOUT": "1"}):
            slow = self.new("http", port=bh.port, timeout=None)
            self.addCleanup(slow.close)
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                slow.connect()
            took = time.monotonic() - t0
            fine = self.new("http", port=good.port, timeout=None)
            self.addCleanup(fine.close)
            fine.connect()
        self.assertGreaterEqual(took, 0.9)
        self.assertLess(took, 3.0)
        self.assertIsNone(slow.timeout)
        self.assertIsNone(fine.timeout)
        self.assertIsNone(fine.sock.gettimeout())  # back to "no timeout"

    @unittest.skipUnless(LINUX, "needs a black-hole listener")
    def test_the_connect_phase_is_bounded_by_the_cap(self):
        bh = self.black_hole()
        conn = self.new("http", port=bh.port, timeout=6)
        self.addCleanup(conn.close)
        with mock.patch.dict(os.environ, {"ILINK_CONNECT_TIMEOUT": "1"}):
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                conn.connect()
            took = time.monotonic() - t0
        self.assertGreaterEqual(took, 0.9)
        self.assertLess(took, 4.0)  # the 1 s cap, not the 6 s request timeout
        self.assertEqual(conn.timeout, 6)  # restored for the next attempt

    @unittest.skipUnless(LINUX, "needs a black-hole listener")
    def test_the_switch_restores_the_unbounded_connect(self):
        bh = self.black_hole()
        env = {"ILINK_CONNECT_TIMEOUT": "1"}
        with mock.patch.dict(os.environ, env):
            on = ilink._new_connection("http", "127.0.0.1", bh.port, 1.8)
            self.addCleanup(on.close)
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                on.connect()
            capped = time.monotonic() - t0
        env["ILINK_CONNECT_HEDGE"] = "0"
        with mock.patch.dict(os.environ, env):
            off = ilink._new_connection("http", "127.0.0.1", bh.port, 1.8)
            self.addCleanup(off.close)
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                off.connect()
            whole = time.monotonic() - t0
        self.assertLess(capped, 1.5)       # the 1 s cap, not the 1.8 s timeout
        self.assertGreaterEqual(whole, 1.7)  # the whole request timeout

    @unittest.skipUnless(LINUX and ilink._ssl is not None,
                         "needs a black-hole-style TLS peer")
    def test_the_tls_handshake_is_bounded_too(self):
        # A peer that completes TCP and then never speaks TLS.
        mute = self.listener()
        url = f"https://127.0.0.1:{mute.port}/x"
        with mock.patch.dict(os.environ, {"ILINK_CONNECT_TIMEOUT": "1"}), \
                mock.patch.object(ilink, "_proxy_applies",
                                  lambda scheme, netloc: False):
            t0 = time.monotonic()
            with self.assertRaises(urllib.error.URLError) as ctx:
                ilink._http_json("POST", url, b"{}", {}, 6, False)
            took = time.monotonic() - t0
        self.assertEqual(ilink.transport_error_kind(ctx.exception), "timeout")
        self.assertGreaterEqual(took, 0.9)
        self.assertLess(took, 4.0)  # the 1 s cap, not the 6 s request timeout


# --------------------------------------------------------------------------
class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        self.server.hits += 1  # before the reply: the test reads it after
        body = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _HTTPD(http.server.ThreadingHTTPServer):
    daemon_threads = True
    hits = 0

    def handle_error(self, request, client_address):
        pass


class EndToEndTests(ConnectCase):
    def server(self):
        httpd = _HTTPD(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=httpd.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()

        def stop():
            httpd.shutdown()
            httpd.server_close()
        self.addCleanup(stop)
        return httpd

    def setUp(self):
        super().setUp()
        ilink._POOL.clear()
        self.addCleanup(ilink._POOL.clear)
        patcher = mock.patch.object(ilink, "_proxy_applies",
                                    lambda scheme, netloc: False)
        patcher.start()
        self.addCleanup(patcher.stop)

    @unittest.skipUnless(LINUX, "needs a black-hole listener")
    def test_api_gets_through_a_dead_first_address(self):
        bh = self.black_hole()
        httpd = self.server()
        good_port = httpd.server_address[1]
        table = {"multi.test": _infos(bh.port, good_port)}
        before = dict(ilink.HTTP_STATS)
        with mock.patch.object(socket, "getaddrinfo",
                               _fake_getaddrinfo(table)):
            t0 = time.monotonic()
            out = ilink.api("POST", "ilink/bot/getconfig", {"a": 1},
                            token="T", timeout=30,
                            base_url="http://multi.test:9")
            took = time.monotonic() - t0
        self.assertEqual(out, {"ok": True})
        self.assertLess(took, 3.0)  # a sequential connect would take 30 s
        self.assertEqual(httpd.hits, 1)
        self.assertEqual(ilink.HTTP_STATS["connects"], before["connects"] + 1)

    def test_a_dead_first_address_that_refuses_costs_nothing(self):
        httpd = self.server()
        table = {"multi.test": _infos(_refused_port(),
                                      httpd.server_address[1])}
        with mock.patch.object(socket, "getaddrinfo",
                               _fake_getaddrinfo(table)):
            t0 = time.monotonic()
            out = ilink.api("POST", "x", {}, token="T", timeout=30,
                            base_url="http://multi.test:9")
            took = time.monotonic() - t0
        self.assertEqual(out, {"ok": True})
        self.assertLess(took, 2.0)

    def test_the_connection_is_pooled_and_reused_after_a_race(self):
        httpd = self.server()
        table = {"multi.test": _infos(_refused_port(),
                                      httpd.server_address[1])}
        before = dict(ilink.HTTP_STATS)
        with mock.patch.object(socket, "getaddrinfo",
                               _fake_getaddrinfo(table)):
            for _ in range(3):
                ilink.api("POST", "x", {}, token="T", timeout=30,
                          base_url="http://multi.test:9")
        self.assertEqual(httpd.hits, 3)
        self.assertEqual(ilink.HTTP_STATS["connects"], before["connects"] + 1)
        self.assertEqual(ilink.HTTP_STATS["reused"], before["reused"] + 2)

    def test_single_address_hosts_work_as_before(self):
        httpd = self.server()
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        out = ilink.api("POST", "x", {}, token="T", timeout=5, base_url=url)
        self.assertEqual(out, {"ok": True})

    def test_the_kill_switch_path_still_works(self):
        httpd = self.server()
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        with mock.patch.dict(os.environ, {"ILINK_CONNECT_HEDGE": "0"}):
            out = ilink.api("POST", "x", {}, token="T", timeout=5,
                            base_url=url)
        self.assertEqual(out, {"ok": True})

    def test_a_refused_connection_is_still_a_refused_urlerror(self):
        url = f"http://127.0.0.1:{_refused_port()}"
        with self.assertRaises(urllib.error.URLError) as ctx:
            ilink.api("POST", "x", {}, token="T", timeout=5, base_url=url)
        self.assertEqual(ilink.transport_error_kind(ctx.exception), "refused")

    def test_a_name_that_does_not_resolve_is_still_a_dns_urlerror(self):
        err = socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        with mock.patch.object(socket, "getaddrinfo", side_effect=err):
            with self.assertRaises(urllib.error.URLError) as ctx:
                ilink.api("POST", "x", {}, token="T", timeout=5,
                          base_url="http://nowhere.test:9")
        self.assertEqual(ilink.transport_error_kind(ctx.exception), "dns")


if __name__ == "__main__":
    unittest.main()
