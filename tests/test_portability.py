#!/usr/bin/env python3
"""Things that must not depend on the platform or on the locale.

State files are UTF-8, whatever the process's default encoding is.
The atomic writer has always written UTF-8; the readers (and chatlog
append) used the *default* encoding. Where that default is not UTF-8 —
a Windows code page such as GBK, or a Linux locale that is neither UTF-8
nor C — a pending batch with Chinese text could be written and then not
read back, and a batch that cannot be read is quarantined as corrupt
after its cursor has been committed: the messages are gone. These tests
run the code in a child interpreter forced into such a locale (the
precondition is probed, so they cannot pass vacuously) and check that
every path round-trips non-ASCII text byte-exactly.

Also here: the retry that keeps a Windows write from failing on a
destination another process momentarily has open, and `_db_forget_all`
(an open database file cannot be deleted or renamed on Windows).

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_portability.py
"""
import contextlib
import gc
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import warnings
import weakref
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-portability-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ.setdefault("ILINK_SEND_ALLOWLIST", "*")  # test harness: allow fixture recipients
import ilink  # noqa: E402

CURRENT_MONTH = time.strftime("%Y-%m", time.localtime())

# A default encoding that is neither UTF-8 nor able to hold Chinese text:
# the C locale with every UTF-8 escape hatch closed on POSIX; on Windows
# the ANSI code page is used whatever LC_ALL says, once UTF-8 mode is off.
HOSTILE = {
    "PYTHONUTF8": "0",
    "PYTHONCOERCECLOCALE": "0",
    "LC_ALL": "C",
    "LANG": "C",
    "PYTHONIOENCODING": "utf-8",  # stdout only: the default for open() stays hostile
    "PYTHONDONTWRITEBYTECODE": "1",
}
PROBE = """
import os, sys, tempfile
p = os.path.join(tempfile.mkdtemp(), "probe")
try:
    with open(p, "w") as f:
        f.write("\\u7528\\u6237")
    with open(p, "rb") as f:
        print(f.read() != "\\u7528\\u6237".encode("utf-8"))
except UnicodeEncodeError:
    print(True)
"""


def hostile_env(data_dir):
    env = dict(os.environ)
    for k in ("PYTHONUTF8", "PYTHONCOERCECLOCALE", "LC_ALL", "LANG",
              "LC_CTYPE", "PYTHONIOENCODING"):
        env.pop(k, None)
    env.update(HOSTILE)
    env["ILINK_DATA_DIR"] = data_dir
    env["ILINK_HOOK_STATE_DIR"] = data_dir
    return env


def default_encoding_is_hostile():
    out = subprocess.run([sys.executable, "-c", PROBE], env=hostile_env(DATA_DIR),
                         capture_output=True, text=True, timeout=60)
    return out.returncode == 0 and out.stdout.strip() == "True"


class HostileLocaleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not default_encoding_is_hostile():
            raise unittest.SkipTest(
                "cannot force a non-UTF-8 default encoding on this platform")

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-locale-")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def child(self, body):
        """Run `body` in a hostile-locale interpreter with ilink imported
        and the data dir pinned to self.dir; returns stdout bytes."""
        script = os.path.join(self.dir, "child.py")
        header = textwrap.dedent("""\
            import json, os, sys, time
            sys.path.insert(0, %r)
            import ilink
        """) % ROOT
        with open(script, "w", encoding="utf-8") as f:  # source is UTF-8 by definition
            f.write(header + textwrap.dedent(body))
        out = subprocess.run([sys.executable, script],
                             env=hostile_env(self.dir), capture_output=True,
                             timeout=120)
        self.assertEqual(out.returncode, 0,
                         out.stderr.decode("utf-8", "replace")[-1500:])
        return out.stdout

    def read_bytes(self, name):
        with open(os.path.join(self.dir, name), "rb") as f:
            return f.read()

    # -- the message queue: a batch that cannot be read is lost -------------
    def test_a_landed_batch_with_chinese_text_is_read_back_not_quarantined(self):
        text = "\u4f60\u597d\uff0c\u4e16\u754c \U0001F642"
        out = self.child("""
            state = os.environ["ILINK_HOOK_STATE_DIR"]
            msgs = [{"message_id": "m1", "from_user_id": "u1",
                     "text": "\\u4f60\\u597d\\uff0c\\u4e16\\u754c \\U0001F642"}]
            assert ilink._daemon_land_batch(state, {"msgs": msgs})
            print(ilink._daemon_queue_count(state))
        """)
        self.assertEqual(out.strip(), b"1")
        self.assertEqual([n for n in os.listdir(self.dir) if ".corrupt-" in n], [])
        raw = self.read_bytes("ilink-pending.json")
        self.assertEqual(json.loads(raw.decode("utf-8"))["msgs"][0]["text"], text)
        self.assertIn(text.encode("utf-8"), raw)  # written as UTF-8, not escaped

    def test_the_batch_a_shell_hook_moved_is_read_as_utf_8(self):
        # The hook scripts write and `mv` these files; they know nothing of
        # Python's locale. Whatever wrote the bytes, they are UTF-8.
        batch = {"msgs": [{"message_id": "m2", "text": "\u7528\u6237\uff1a\u4f60\u597d"}]}
        with open(os.path.join(self.dir, "ilink-pending.json"), "wb") as f:
            f.write(json.dumps(batch, ensure_ascii=False).encode("utf-8"))
        out = self.child("""
            print(ilink._daemon_queue_count(os.environ["ILINK_HOOK_STATE_DIR"]))
        """)
        self.assertEqual(out.strip(), b"1")
        self.assertEqual([n for n in os.listdir(self.dir) if ".corrupt-" in n], [])

    # -- chatlog.md ---------------------------------------------------------
    def test_chatlog_append_and_trim_keep_utf_8_and_plain_newlines(self):
        self.child("""
            ilink.CHATLOG_MAX_LINES = 3
            for i in range(5):
                assert ilink.cmd_append_chatlog(
                    "[2026-12-01 10:0%d] \\u7528\\u6237\\uff1a\\u7b2c%d\\u6761" % (i, i)) == 0
        """)
        want = "".join("[2026-12-01 10:0%d] \u7528\u6237\uff1a\u7b2c%d\u6761\n" % (i, i)
                       for i in (2, 3, 4)).encode("utf-8")
        self.assertEqual(self.read_bytes("chatlog.md"), want)

    def test_chatlog_rotation_archives_chinese_lines_byte_exactly(self):
        old = "[2000-01-05 10:00] \u7528\u6237\uff1a\u65e7\u6d88\u606f\n"
        new = "[%s-02 10:00] \u7528\u6237\uff1a\u672c\u6708\u6d88\u606f\n" % CURRENT_MONTH
        with open(os.path.join(self.dir, "chatlog.md"), "wb") as f:
            f.write((old + new).encode("utf-8"))
        self.child("""
            assert ilink.cmd_rotate_chatlog() == 0
        """)
        self.assertEqual(self.read_bytes("chatlog-2000-01.md"), old.encode("utf-8"))
        self.assertEqual(self.read_bytes("chatlog.md"), new.encode("utf-8"))

    def test_rotation_merges_into_an_existing_chinese_archive_without_duplicates(self):
        # A rotation that crashed after writing the archive but before
        # replacing chatlog.md is retried: the archive is read back and
        # only the lines it lacks are added.
        a = "[2000-01-05 10:00] \u7528\u6237\uff1a\u7532\n"
        b = "[2000-01-06 10:00] \u7528\u6237\uff1a\u4e59\n"
        with open(os.path.join(self.dir, "chatlog-2000-01.md"), "wb") as f:
            f.write(a.encode("utf-8"))
        with open(os.path.join(self.dir, "chatlog.md"), "wb") as f:
            f.write((a + b).encode("utf-8"))
        self.child("""
            assert ilink.cmd_rotate_chatlog() == 0
        """)
        self.assertEqual(self.read_bytes("chatlog-2000-01.md"), (a + b).encode("utf-8"))
        self.assertEqual(self.read_bytes("chatlog.md"), b"")

    # -- daemon.py's LLM history (the example driver) -----------------------
    def test_the_example_drivers_history_round_trips_chinese_and_emoji(self):
        out = self.child("""
            sys.path.insert(0, %r)
            import daemon
            hist = {"u1": [{"role": "user", "content": "\\u4f60\\u597d \\U0001F642"}]}
            daemon._history = hist
            daemon._save_history()
            daemon._history = None
            daemon._load_history()
            print(daemon._history == hist)
        """ % ROOT)
        self.assertEqual(out.strip(), b"True")
        want = json.dumps({"u1": [{"role": "user", "content": "\u4f60\u597d \U0001F642"}]},
                          ensure_ascii=False).encode("utf-8")
        self.assertEqual(self.read_bytes("llm_history.json"), want)

    # -- update-to's contract diff reads AGENTS.md, which is not ASCII ------
    def test_the_contract_diff_can_read_the_local_agents_md(self):
        out = self.child("""
            with open(os.path.join(%r, "AGENTS.md"), encoding="utf-8") as f:
                text = f.read()
            ilink._github_get_text = lambda url, *a, **k: text
            print(ilink._check_contract_without_compare(
                "abc", os.path.join(%r, "ilink.py")))
        """ % (ROOT, ROOT))
        self.assertEqual(out.strip(), b"('CONTRACT:unchanged', None)")


class ChatlogTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-chatlog-")
        self.addCleanup(self._cleanup)
        patcher = mock.patch.object(ilink, "BRIDGE", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = os.path.join(self.dir, "chatlog.md")

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def append(self, text):
        with contextlib.redirect_stdout(io.StringIO()):
            return ilink.cmd_append_chatlog(text)

    def test_lines_are_appended_with_a_plain_newline_on_every_platform(self):
        self.assertEqual(self.append("a\nb"), 0)
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"a\nb\n")

    def test_the_chatlog_is_opened_as_utf_8_without_newline_translation(self):
        # Observable on every platform (the translation itself only
        # happens on Windows): the append must not turn "\n" into "\r\n"
        # while the trim/rotate rewrites keep "\n".
        seen = []
        real_open = open

        def spy(file, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if os.fspath(file) == self.path and mode == "a":
                seen.append((kwargs.get("encoding"), kwargs.get("newline")))
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", spy):
            self.append("x")
        self.assertEqual(seen, [("utf-8", "")])

    def test_a_chatlog_that_is_not_utf_8_does_not_fail_a_successful_append(self):
        # A stray byte (written by hand, or by another tool): the append
        # that just succeeded must not become a traceback, and the cap
        # still holds. Every byte that is kept is kept as it was (see
        # test_hostile_input for the full round trip).
        junk = b"\xff\xfe not utf-8\n" * 10
        with open(self.path, "wb") as f:
            f.write(junk)
        with mock.patch.object(ilink, "CHATLOG_MAX_LINES", 3):
            self.assertEqual(self.append("fresh line"), 0)
        newest = (junk.splitlines(True) + [b"fresh line\n"])[-3:]
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"".join(newest))


class ReplaceFileTests(unittest.TestCase):
    """_replace_file: os.replace, retried on Windows only."""

    def flaky(self, failures, exc=PermissionError(13, "busy")):
        real = os.replace
        state = {"left": failures, "calls": 0}

        def replace(src, dst):
            state["calls"] += 1
            if state["left"] > 0:
                state["left"] -= 1
                raise exc
            return real(src, dst)
        return replace, state

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-replace-")
        self.addCleanup(self._cleanup)
        self.src = os.path.join(self.dir, "src")
        self.dst = os.path.join(self.dir, "dst")
        with open(self.src, "w", encoding="utf-8") as f:
            f.write("new")
        with open(self.dst, "w", encoding="utf-8") as f:
            f.write("old")

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def read_dst(self):
        with open(self.dst, encoding="utf-8") as f:
            return f.read()

    def test_a_busy_destination_is_retried_on_windows(self):
        replace, state = self.flaky(3)
        with mock.patch.object(ilink, "_IS_WINDOWS", True), \
                mock.patch.object(os, "replace", replace):
            ilink._replace_file(self.src, self.dst)
        self.assertEqual(state["calls"], 4)
        self.assertEqual(self.read_dst(), "new")

    def test_a_destination_that_stays_busy_fails_after_the_deadline(self):
        replace, state = self.flaky(10 ** 9)
        started = time.monotonic()
        with mock.patch.object(ilink, "_IS_WINDOWS", True), \
                mock.patch.object(ilink, "_REPLACE_RETRY_SECS", 0.15), \
                mock.patch.object(os, "replace", replace):
            with self.assertRaises(PermissionError):
                ilink._replace_file(self.src, self.dst)
        self.assertGreaterEqual(time.monotonic() - started, 0.15)
        self.assertLess(time.monotonic() - started, 5)
        self.assertGreater(state["calls"], 2)
        self.assertLess(state["calls"], 40)  # backs off: no busy spin
        self.assertEqual(self.read_dst(), "old")  # never half-replaced

    def test_the_wait_backs_off_and_is_capped(self):
        replace, state = self.flaky(12)
        slept = []
        with mock.patch.object(ilink, "_IS_WINDOWS", True), \
                mock.patch.object(os, "replace", replace), \
                mock.patch.object(ilink.time, "sleep", slept.append):
            ilink._replace_file(self.src, self.dst)
        self.assertEqual(slept[:6], [0.001, 0.002, 0.004, 0.008, 0.016, 0.032])
        self.assertEqual(set(slept[6:]), {0.05})
        self.assertEqual(len(slept), 12)

    def test_only_permission_errors_are_retried(self):
        replace, state = self.flaky(1, FileNotFoundError(2, "gone"))
        with mock.patch.object(ilink, "_IS_WINDOWS", True), \
                mock.patch.object(os, "replace", replace):
            with self.assertRaises(FileNotFoundError):
                ilink._replace_file(self.src, self.dst)
        self.assertEqual(state["calls"], 1)

    def test_elsewhere_a_failure_is_final_and_immediate(self):
        replace, state = self.flaky(1)
        with mock.patch.object(ilink, "_IS_WINDOWS", False), \
                mock.patch.object(os, "replace", replace):
            with self.assertRaises(PermissionError):
                ilink._replace_file(self.src, self.dst)
        self.assertEqual(state["calls"], 1)

    def test_the_atomic_writer_uses_it(self):
        replace, state = self.flaky(2)
        with mock.patch.object(ilink, "_IS_WINDOWS", True), \
                mock.patch.object(os, "replace", replace):
            ilink._atomic_write(self.dst, lambda f: f.write("written"))
        self.assertEqual(self.read_dst(), "written")
        self.assertEqual(state["calls"], 3)
        self.assertEqual([n for n in os.listdir(self.dir) if ".tmp-" in n], [])


class DbForgetAllTests(unittest.TestCase):
    """Windows cannot delete or rename an open database file, so whoever
    wipes the data dir must be able to let go of every connection."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-forget-")
        self.addCleanup(self._cleanup)
        p = mock.patch.object(ilink, "SEND_LEDGER_FILE",
                              os.path.join(self.dir, "send_ledger.json"))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(ilink._db_forget_all)
        self.tracked = []

        class Tracked(sqlite3.Connection):  # a subclass can be weakly referenced
            pass

        real_connect = sqlite3.connect

        def connect(*args, **kwargs):
            kwargs["factory"] = Tracked
            conn = real_connect(*args, **kwargs)
            self.tracked.append(weakref.ref(conn))
            return conn
        p2 = mock.patch.object(sqlite3, "connect", connect)
        p2.start()
        self.addCleanup(p2.stop)

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_every_cached_connection_of_this_thread_is_closed(self):
        conn = ilink._ledger_conn()
        conn.execute("SELECT 1")
        ilink._db_forget_all()
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")  # closed
        os.remove(ilink._ledger_db_path())  # and the file can go (Windows)

    def test_a_dead_threads_connection_is_released_too(self):
        # A thread's connection normally dies with the thread. If anything
        # keeps it in a reference cycle it lingers until the cycle
        # collector runs — long enough to block a delete on Windows.
        gc.disable()
        self.addCleanup(gc.enable)

        def worker():
            conn = ilink._ledger_conn()
            cycle = [conn]
            cycle.append(cycle)

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        self.assertEqual(len(self.tracked), 1)
        self.assertIsNotNone(self.tracked[0](), "setup: connection should linger")
        with warnings.catch_warnings():  # freed without close(): that is the point
            warnings.simplefilter("ignore", ResourceWarning)
            ilink._db_forget_all()
        self.assertIsNone(self.tracked[0](), "connection still alive after forget_all")


if __name__ == "__main__":
    unittest.main()
