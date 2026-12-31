#!/usr/bin/env python3
"""A process killed in the middle of an atomic write leaves a
"<file>.tmp-<pid>-<thread>" behind. The crash campaign
(bench/chaos.py) showed it happens at about one crash point in three
for a daemon round. The daemon now removes such leftovers when it
starts — but only the ones that cannot belong to a live write.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_orphan_tmp.py
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ["ILINK_DATA_DIR"] = tempfile.mkdtemp(prefix="ilink-test-orphan-")
os.environ.setdefault("ILINK_SEND_ALLOWLIST", "*")  # test harness: allow fixture recipients
import ilink  # noqa: E402

HOUR = 3600
# Windows never probes a pid (os.kill(pid, 0) would terminate it there), so
# it never sweeps either; the tests that need a sweep to happen are POSIX-only.
POSIX = unittest.skipIf(os.name == "nt", "pid probing is POSIX-only")


def dead_pid():
    """The id of a process that has certainly exited."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def touch(path, age_secs=0, data=b"x"):
    with open(path, "wb") as f:
        f.write(data)
    t = time.time() - age_secs
    os.utime(path, (t, t))
    return path


class SweepOrphanTmpTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-orphan-")
        self.dead = dead_pid()

    def names(self, d=None):
        return sorted(os.listdir(d or self.dir))

    @POSIX
    def test_an_old_file_of_a_dead_writer_goes(self):
        touch(os.path.join(self.dir, f"pending.json.tmp-{self.dead}-139"), 2 * HOUR)
        touch(os.path.join(self.dir, f"x.bin.tmp-{self.dead}"), 2 * HOUR)
        self.assertEqual(ilink._sweep_orphan_tmp(self.dir), 2)
        self.assertEqual(self.names(), [])

    @POSIX
    def test_a_young_file_stays_even_when_its_writer_is_gone(self):
        # A write takes milliseconds, but the age gate is what protects a
        # writer in another pid namespace that this process cannot see.
        keep = f"pending.json.tmp-{self.dead}-139"
        touch(os.path.join(self.dir, keep), 10)
        self.assertEqual(ilink._sweep_orphan_tmp(self.dir), 0)
        self.assertEqual(self.names(), [keep])

    @POSIX
    def test_an_old_file_of_a_live_writer_stays(self):
        keep = f"pending.json.tmp-{os.getpid()}-139"
        touch(os.path.join(self.dir, keep), 5 * HOUR)
        self.assertEqual(ilink._sweep_orphan_tmp(self.dir), 0)
        self.assertEqual(self.names(), [keep])

    def test_only_our_temp_names_are_touched(self):
        keep = ["session.json", "notes.tmp", "a.tmp-abc", "a.tmp-12-xy",
                f"tmp-{self.dead}", f"a.tmpx-{self.dead}", f"a.tmp-{self.dead}-"]
        for name in keep:
            touch(os.path.join(self.dir, name), 9 * HOUR)
        self.assertEqual(ilink._sweep_orphan_tmp(self.dir), 0)
        self.assertEqual(self.names(), sorted(keep))

    @POSIX
    def test_a_directory_or_a_link_with_that_name_is_left_alone(self):
        os.mkdir(os.path.join(self.dir, f"d.tmp-{self.dead}"))
        os.utime(os.path.join(self.dir, f"d.tmp-{self.dead}"),
                 (time.time() - 9 * HOUR,) * 2)
        target = touch(os.path.join(self.dir, "target"), 9 * HOUR)
        link = os.path.join(self.dir, f"l.tmp-{self.dead}-1")
        try:
            os.symlink(target, link)
            # age the LINK itself, not what it points to
            os.utime(link, (time.time() - 9 * HOUR,) * 2, follow_symlinks=False)
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("symlinks (or their timestamps) unavailable")
        self.assertEqual(ilink._sweep_orphan_tmp(self.dir), 0)
        self.assertTrue(os.path.isdir(os.path.join(self.dir, f"d.tmp-{self.dead}")))
        self.assertTrue(os.path.islink(link))
        self.assertTrue(os.path.exists(target))

    @POSIX
    def test_several_directories_and_a_missing_one(self):
        other = tempfile.mkdtemp(prefix="ilink-orphan2-")
        touch(os.path.join(self.dir, f"a.tmp-{self.dead}-1"), 2 * HOUR)
        touch(os.path.join(other, f"b.tmp-{self.dead}-1"), 2 * HOUR)
        gone = os.path.join(self.dir, "no-such-dir")
        self.assertEqual(ilink._sweep_orphan_tmp(self.dir, gone, other), 2)

    @POSIX
    def test_the_age_gate_is_configurable(self):
        touch(os.path.join(self.dir, f"a.tmp-{self.dead}-1"), 120)
        self.assertEqual(ilink._sweep_orphan_tmp(self.dir), 0)
        self.assertEqual(ilink._sweep_orphan_tmp(self.dir, min_age=60), 1)

    @POSIX
    def test_an_unremovable_file_is_skipped_not_fatal(self):
        touch(os.path.join(self.dir, f"a.tmp-{self.dead}-1"), 2 * HOUR)
        touch(os.path.join(self.dir, f"b.tmp-{self.dead}-1"), 2 * HOUR)
        real = os.unlink

        def flaky(path, *a, **k):
            if os.path.basename(path).startswith("a."):
                raise PermissionError("nope")
            return real(path, *a, **k)

        with mock.patch.object(os, "unlink", side_effect=flaky):
            self.assertEqual(ilink._sweep_orphan_tmp(self.dir), 1)
        self.assertEqual(self.names(), [f"a.tmp-{self.dead}-1"])

    def test_a_pid_too_large_to_signal_is_treated_as_gone_or_kept_never_a_crash(self):
        touch(os.path.join(self.dir, f"a.tmp-{10 ** 30}-1"), 2 * HOUR)
        ilink._sweep_orphan_tmp(self.dir)  # must not raise

    def test_windows_never_probes_a_pid(self):
        # os.kill(pid, 0) TERMINATES the process on Windows.
        keep = f"a.tmp-{self.dead}-1"
        touch(os.path.join(self.dir, keep), 2 * HOUR)
        with mock.patch.object(ilink, "_IS_WINDOWS", True), \
                mock.patch.object(os, "kill", side_effect=AssertionError("signalled")):
            self.assertEqual(ilink._sweep_orphan_tmp(self.dir), 0)
        self.assertEqual(self.names(), [keep])

    @POSIX
    def test_pid_alive(self):
        self.assertTrue(ilink._pid_alive(os.getpid()))
        self.assertFalse(ilink._pid_alive(self.dead))
        with mock.patch.object(os, "kill", side_effect=PermissionError("not ours")):
            self.assertTrue(ilink._pid_alive(4242))


class DaemonStartTest(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.mkdtemp(prefix="ilink-orphan-data-")
        self.state = tempfile.mkdtemp(prefix="ilink-orphan-state-")
        self.media = os.path.join(self.data, "media")
        os.mkdir(self.media)
        self.dead = dead_pid()
        patches = [mock.patch.object(ilink, "BRIDGE", self.data),
                   mock.patch.object(ilink, "MEDIA_DIR", self.media)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    @POSIX
    def test_the_daemon_start_sweeps_data_state_and_media_and_says_so(self):
        for d, name in ((self.data, "session.json"), (self.state, "ilink-pending.json"),
                        (self.media, "1797_ab12cd.jpg")):
            touch(os.path.join(d, f"{name}.tmp-{self.dead}-7"), 3 * HOUR)
        touch(os.path.join(self.data, "session.json"), 0, b"{}")
        ilink._daemon_sweep_orphans(self.state)
        for d in (self.data, self.state, self.media):
            self.assertFalse([n for n in os.listdir(d) if ".tmp-" in n], d)
        self.assertTrue(os.path.exists(os.path.join(self.data, "session.json")))
        with open(os.path.join(self.state, "ilink-daemon.log"), encoding="utf-8") as f:
            self.assertIn("SWEPT_TMP: removed 3 orphaned temp file(s)", f.read())

    def test_a_quiet_start_writes_nothing_to_the_log(self):
        ilink._daemon_sweep_orphans(self.state)
        self.assertFalse(os.path.exists(os.path.join(self.state, "ilink-daemon.log")))

    def test_a_failing_sweep_never_stops_the_daemon(self):
        with mock.patch.object(ilink, "_sweep_orphan_tmp",
                               side_effect=RuntimeError("boom")):
            ilink._daemon_sweep_orphans(self.state)  # must not raise
        with open(os.path.join(self.state, "ilink-daemon.log"), encoding="utf-8") as f:
            self.assertIn("SWEEP_TMP_FAILED", f.read())


if __name__ == "__main__":
    unittest.main()
