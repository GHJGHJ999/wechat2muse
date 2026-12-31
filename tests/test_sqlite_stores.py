#!/usr/bin/env python3
"""Tests for the SQLite-backed send ledger and quote cache, and for the
storage primitives they rest on (capped logs, durable/non-durable
atomic writes, lock backoff).

The ledger used to be one JSON file that every keyed send loaded,
mutated and rewrote whole. It is a SQLite database now, so a send
touches only its own key — but the GUARANTEES are the old ones and are
pinned here:

- a keyed send's intent is on disk (one durable transaction) before the
  API call, and one key means one client_id across processes;
- a damaged ledger fails CLOSED: the file is never repaired, moved or
  replaced behind the operator's back, and sends refuse;
- merely looking at a ledger never creates one (health's "ledger gone
  but the audit survives" detection depends on it);
- a pre-SQLite send_ledger.json / quote_cache.json is imported
  losslessly, merged (never replacing newer state with older) and set
  aside as .migrated; `rollback` hands the stores back in that shape;
- the quote cache stays best-effort: corrupt -> empty + warning, never
  an exception in poll/send, but the media prune refuses to run on it.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_sqlite_stores.py
"""
import contextlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-sqlite-")
STATE_DIR = tempfile.mkdtemp(prefix="ilink-test-sqlite-state-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
os.environ.setdefault("ILINK_SEND_ALLOWLIST", "*")  # test harness: allow fixture recipients
import ilink  # noqa: E402

PATH_ATTRS = ("BRIDGE", "SESSION_FILE", "CONTACTS_FILE", "SEEN_FILE",
              "SEND_AUDIT_FILE", "SEND_LEDGER_FILE", "SEND_LEDGER_LOCK_FILE",
              "DELIVERY_PENDING_FILE", "QUOTE_CACHE_FILE",
              "QUOTE_CACHE_LOCK_FILE", "TOKEN_STALE_FILE", "MEDIA_DIR",
              "LEDGER_CORRUPT_STATE_FILE")

JUNK = b"this is definitely not a sqlite database\n" * 50


def _write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f)


def _entry(status="sent", age=0, **extra):
    ent = {"client_id": f"muse-wechat-{status}-{age}-{len(extra)}",
           "at": int(time.time()) - age, "status": status,
           "to": "u1", "kind": "text", "text_hash": "h"}
    ent.update(extra)
    return ent


def _run(func, *args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(*args, **kwargs)
    return code, out.getvalue(), err.getvalue()


class StoreTestCase(unittest.TestCase):
    """A private data dir per test, every path global pinned to it and
    put back afterwards (other test modules rely on the import-time
    values), cached database handles dropped before the dir goes."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-sqlite-")
        self._saved = {a: getattr(ilink, a) for a in PATH_ATTRS}
        d = self.dir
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
        self.addCleanup(self._restore)

    def _restore(self):
        for db in (ilink._ledger_db_path(), ilink._quote_db_path()):
            ilink._db_forget(db)
        for a, v in self._saved.items():
            setattr(ilink, a, v)
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def child_env(self):
        env = dict(os.environ)
        env["ILINK_DATA_DIR"] = self.dir
        env["ILINK_HOOK_STATE_DIR"] = STATE_DIR
        return env


# --------------------------------------------------------------------------
# The ledger: import, merge, fail-closed, hygiene
# --------------------------------------------------------------------------
class LedgerImportTests(StoreTestCase):
    def test_legacy_json_is_imported_losslessly_once_and_set_aside(self):
        legacy = {
            "a": _entry("sent"),
            # the pre-intent shape: no status, result ok -> still "sent"
            "b": {"client_id": "c-b", "at": int(time.time()), "result": "ok"},
            # a malformed row must round-trip untouched
            "odd": "not-a-dict",
        }
        _write_json(ilink.SEND_LEDGER_FILE, legacy)
        self.assertEqual(ilink._load_send_ledger().to_dict(), legacy)
        self.assertFalse(os.path.exists(ilink.SEND_LEDGER_FILE))
        self.assertTrue(os.path.exists(ilink.SEND_LEDGER_FILE + ".migrated"))
        self.assertTrue(os.path.exists(ilink._ledger_db_path()))
        # a second load imports nothing again and still sees everything
        self.assertEqual(ilink._load_send_ledger().to_dict(), legacy)
        # the legacy success shape still dedupes
        self.assertEqual(ilink._check_send_ledger("b")["client_id"], "c-b")

    def test_reimport_merges_and_the_later_entry_wins(self):
        now = int(time.time())
        newer = {"client_id": "c-new", "at": now, "status": "sent"}
        older = {"client_id": "c-old", "at": now - 100, "status": "intent"}
        book = ilink._load_send_ledger()
        book["k"] = newer
        book["keep"] = newer
        ilink._write_send_ledger(book)
        # a rollback / restored backup leaves an OLDER copy of k and a
        # key the database lacks
        _write_json(ilink.SEND_LEDGER_FILE, {"k": older, "extra": older})
        got = ilink._load_send_ledger().to_dict()
        self.assertEqual(got["k"], newer)      # never newer -> older
        self.assertEqual(got["extra"], older)  # history only ever added
        self.assertIn("keep", got)
        # ... and a NEWER copy in the legacy file does win
        newest = {"client_id": "c-newest", "at": now + 50, "status": "sent"}
        _write_json(ilink.SEND_LEDGER_FILE, {"k": newest})
        self.assertEqual(ilink._load_send_ledger().to_dict()["k"], newest)

    def test_corrupt_legacy_file_fails_closed_and_stays_put(self):
        with open(ilink.SEND_LEDGER_FILE, "w", encoding="utf-8") as f:
            f.write("{not json")
        with self.assertRaises(ilink.LedgerCorrupt):
            ilink._load_send_ledger()
        with self.assertRaises(ilink.LedgerCorrupt):
            ilink._resolve_send_intent("k", to="u1", kind="text",
                                       text_hash="h")
        with open(ilink.SEND_LEDGER_FILE, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")
        self.assertFalse(os.path.exists(ilink.SEND_LEDGER_FILE + ".migrated"))

    def test_legacy_file_that_is_not_an_object_fails_closed(self):
        _write_json(ilink.SEND_LEDGER_FILE, ["not", "an", "object"])
        with self.assertRaises(ilink.LedgerCorrupt):
            ilink._load_send_ledger()
        self.assertTrue(os.path.exists(ilink.SEND_LEDGER_FILE))

    def test_corrupt_database_fails_closed_and_stays_put(self):
        db = ilink._ledger_db_path()
        with open(db, "wb") as f:
            f.write(JUNK)
        with self.assertRaises(ilink.LedgerCorrupt):
            ilink._load_send_ledger()
        with self.assertRaises(ilink.LedgerCorrupt):
            ilink._resolve_send_intent("k", to="u1", kind="text",
                                       text_hash="h")
        with open(db, "rb") as f:
            self.assertEqual(f.read(), JUNK)  # not repaired, not replaced
        self.assertEqual(
            [n for n in os.listdir(self.dir) if ".corrupt-" in n], [])
        code, out, err = _run(ilink.cmd_ledger_dump)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")  # stdout stays pure JSON, or empty
        self.assertIn("LEDGER_CORRUPT", err)

    def test_the_documented_recovery_works(self):
        # AGENTS.md: inspect, move the database away, sends resume.
        db = ilink._ledger_db_path()
        with open(db, "wb") as f:
            f.write(JUNK)
        with self.assertRaises(ilink.LedgerCorrupt):
            ilink._resolve_send_intent("k", to="u1", kind="text",
                                       text_hash="h")
        os.replace(db, db + ".bad")
        cid, already = ilink._resolve_send_intent("k", to="u1", kind="text",
                                                  text_hash="h")
        self.assertFalse(already)
        self.assertTrue(cid.startswith("muse-wechat-"))

    def test_looking_never_creates_a_ledger_or_a_cache(self):
        book = ilink._load_send_ledger()
        self.assertIsNone(book.get("nope"))
        self.assertEqual(len(book), 0)
        self.assertEqual(book.to_dict(), {})
        self.assertFalse(ilink._ledger_exists())
        cache = ilink._load_quote_cache()
        self.assertIsNone(cache["by_id"].get("nope"))
        self.assertEqual(len(cache["by_id"]), 0)
        self.assertEqual(os.listdir(self.dir), ["media"])

    def test_stale_wal_beside_a_missing_database_is_not_resurrected(self):
        book = ilink._load_send_ledger()
        book["ghost"] = _entry("sent")
        ilink._write_send_ledger(book)
        db = ilink._ledger_db_path()
        wal = db + "-wal"
        self.assertTrue(os.path.exists(wal))  # handle open: not checkpointed
        with open(wal, "rb") as f:
            stale = f.read()
        self.assertTrue(stale)
        ilink._db_forget(db)
        for suffix in ("", "-wal", "-shm"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(db + suffix)
        with open(wal, "wb") as f:  # a leftover of "the previous database"
            f.write(stale)
        book = ilink._load_send_ledger()
        book["fresh"] = _entry("sent")
        ilink._write_send_ledger(book)
        self.assertEqual(sorted(ilink._load_send_ledger().to_dict()),
                         ["fresh"])

    @unittest.skipIf(os.name == "nt",
                     "Windows cannot rename a file that is open")
    def test_database_moved_away_is_reopened_not_read_through_a_ghost(self):
        ilink._resolve_send_intent("k1", to="u1", kind="text", text_hash="h")
        db = ilink._ledger_db_path()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(db + suffix):
                os.replace(db + suffix, db + suffix + ".moved")
        self.assertIsNone(ilink._load_send_ledger().get("k1"))
        _, already = ilink._resolve_send_intent(
            "k2", to="u1", kind="text", text_hash="h")
        self.assertFalse(already)
        self.assertTrue(os.path.exists(db))  # the new key went to a NEW file
        self.assertEqual(sorted(ilink._load_send_ledger().to_dict()), ["k2"])

    @unittest.skipIf(os.name != "posix", "POSIX permission bits")
    def test_database_is_created_private(self):
        ilink._resolve_send_intent("k", to="u1", kind="text", text_hash="h")
        mode = stat.S_IMODE(os.stat(ilink._ledger_db_path()).st_mode)
        self.assertEqual(mode & 0o077, 0, oct(mode))


class _FlakyConn:
    """A real connection that fails statements containing `fail_on`
    with an error that is neither 'corrupt' nor 'busy' (a full disk)."""

    def __init__(self, conn, fail_on):
        self.conn, self.fail_on = conn, fail_on

    def _guard(self, sql):
        if self.fail_on in sql:
            raise sqlite3.OperationalError("database or disk is full")

    def execute(self, sql, params=()):
        self._guard(sql)
        return self.conn.execute(sql, params)

    def executemany(self, sql, seq):
        self._guard(sql)
        return self.conn.executemany(sql, seq)


class LedgerTransactionTests(StoreTestCase):
    def test_commit_is_one_transaction_the_prune_rolls_back_with_it(self):
        book = ilink._load_send_ledger()
        book["old"] = _entry("sent", age=40 * 86400)  # past the 30-day TTL
        ilink._write_send_ledger(book)
        book = ilink._load_send_ledger()
        ilink._prune_send_ledger(book, int(time.time()), keep_unconfirmed=True)
        book["new"] = _entry("sent")
        real = book._conn
        book._conn = _FlakyConn(real, "INSERT OR REPLACE")
        with self.assertRaises(sqlite3.OperationalError):
            ilink._write_send_ledger(book)
        after = ilink._load_send_ledger().to_dict()
        self.assertIn("old", after)      # the prune did not survive alone
        self.assertNotIn("new", after)
        # the same book retries cleanly once the fault is gone
        book._conn = real
        ilink._write_send_ledger(book)
        after = ilink._load_send_ledger().to_dict()
        self.assertNotIn("old", after)
        self.assertIn("new", after)

    def test_an_unconfirmed_intent_survives_the_send_path_prune(self):
        # M-09: other keys' retryable intents must outlive a prune run
        # inside someone else's send, however old they are.
        book = ilink._load_send_ledger()
        book["stale-intent"] = _entry("intent", age=20 * 86400)
        book["stale-sent"] = _entry("sent", age=40 * 86400)
        ilink._write_send_ledger(book)
        now = int(time.time())
        # as the send path sees the book once the prune is staged ...
        view = ilink._prune_send_ledger(ilink._load_send_ledger(), now,
                                        keep_unconfirmed=True)
        self.assertIn("stale-intent", view)
        self.assertNotIn("stale-sent", view)
        # ... while the plain cleanup drops the expired intent as well
        view = ilink._prune_send_ledger(ilink._load_send_ledger(), now)
        self.assertNotIn("stale-intent", view)
        self.assertNotIn("stale-sent", view)
        # and what really reaches the disk through a send's own write
        ilink._mark_send_ledger_sent("other", "c-other", to="u1",
                                     kind="text", text_hash="h")
        got = ilink._load_send_ledger().to_dict()
        self.assertIn("stale-intent", got)
        self.assertNotIn("stale-sent", got)
        self.assertIn("other", got)

    def test_binding_mismatch_is_still_refused(self):
        cid, _ = ilink._resolve_send_intent("k", to="u1", kind="text",
                                            text_hash="h1")
        with self.assertRaises(ilink.SendKeyBindingMismatch):
            ilink._resolve_send_intent("k", to="u1", kind="text",
                                       text_hash="h2")
        # the same binding reuses the same client_id
        again, already = ilink._resolve_send_intent(
            "k", to="u1", kind="text", text_hash="h1")
        self.assertEqual(again, cid)
        self.assertFalse(already)

    def test_a_locked_database_reports_busy_not_corrupt(self):
        ilink._resolve_send_intent("seed", to="u1", kind="text",
                                   text_hash="h")
        blocker = sqlite3.connect(ilink._ledger_db_path(),
                                  isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")  # holds the write lock
        try:
            with mock.patch.object(ilink, "LOCK_ACQUIRE_TIMEOUT", 0.05):
                ilink._db_forget(ilink._ledger_db_path())  # reconnect, 50ms
                with self.assertRaises(TimeoutError):
                    ilink._resolve_send_intent(
                        "k", to="u1", kind="text", text_hash="h")
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()
        # and nothing was lost or damaged by the contention
        _, already = ilink._resolve_send_intent(
            "k", to="u1", kind="text", text_hash="h")
        self.assertFalse(already)


class CrossProcessTests(StoreTestCase):
    def _spawn(self, code, *args, **kw):
        return subprocess.Popen(
            [sys.executable, "-c", textwrap.dedent(code), ROOT, *map(str, args)],
            env=self.child_env(), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, **kw)

    @unittest.skipUnless(ilink.fcntl, "the inter-process exclusion around "
                         "an intent is flock; without it (Windows) the "
                         "bridge is single-process by design")
    def test_one_key_is_one_client_id_across_processes(self):
        code = """
            import sys, time
            sys.path.insert(0, sys.argv[1])
            import ilink
            while time.time() < float(sys.argv[2]):
                pass
            cid, already = ilink._resolve_send_intent(
                "shared", to="u1", kind="text", text_hash="h")
            print(cid, already)
        """
        start = time.time() + 1.5
        procs = [self._spawn(code, start) for _ in range(5)]
        outs = [p.communicate(timeout=60) for p in procs]
        for p, (out, err) in zip(procs, outs):
            self.assertEqual(p.returncode, 0, err)
        ids = {out.split()[0] for out, _ in outs}
        self.assertEqual(len(ids), 1, outs)
        ledger = ilink._load_send_ledger().to_dict()
        self.assertEqual(list(ledger), ["shared"])
        self.assertEqual(ledger["shared"]["client_id"], ids.pop())

    def test_parallel_writers_lose_nothing(self):
        code = """
            import sys
            sys.path.insert(0, sys.argv[1])
            import ilink
            w = sys.argv[2]
            for i in range(15):
                cid, _ = ilink._resolve_send_intent(
                    f"w{w}-{i}", to="u1", kind="text", text_hash="h")
                ilink._mark_send_ledger_sent(
                    f"w{w}-{i}", cid, to="u1", kind="text", text_hash="h")
        """
        procs = [self._spawn(code, w) for w in range(4)]
        for p in procs:
            _, err = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, err)
        ledger = ilink._load_send_ledger().to_dict()
        self.assertEqual(len(ledger), 60)
        self.assertTrue(all(e["status"] == "sent" for e in ledger.values()))

    def test_sigkill_never_loses_an_intent_that_was_reported_committed(self):
        code = """
            import sys
            sys.path.insert(0, sys.argv[1])
            import ilink
            i = 0
            while True:
                cid, _ = ilink._resolve_send_intent(
                    f"k{i}", to="u1", kind="text", text_hash="h")
                print(i, cid, flush=True)
                i += 1
        """
        proc = self._spawn(code)
        reported = []
        for line in proc.stdout:
            i, cid = line.split()
            reported.append((int(i), cid))
            if len(reported) >= 25:
                break
        proc.kill()
        proc.wait(timeout=30)
        stderr = proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()
        self.assertGreaterEqual(len(reported), 25, stderr)
        book = ilink._load_send_ledger()
        for i, cid in reported:  # printed after the commit returned
            self.assertEqual(book[f"k{i}"]["client_id"], cid)
        conn = sqlite3.connect(ilink._ledger_db_path())
        try:
            self.assertEqual(
                conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()
        # a retry of a reported key reuses its client_id
        cid, already = ilink._resolve_send_intent(
            "k0", to="u1", kind="text", text_hash="h")
        self.assertEqual(cid, reported[0][1])
        self.assertFalse(already)


class LedgerDumpTests(StoreTestCase):
    def test_dump_is_the_legacy_shape(self):
        book = ilink._load_send_ledger()
        book["a"] = _entry("sent", note="中文")
        book["b"] = _entry("intent")
        ilink._write_send_ledger(book)
        code, out, err = _run(ilink.cmd_ledger_dump)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), book.to_dict())
        self.assertIn("中文", out)  # not \u-escaped: readable by operators

    def test_dump_one_key_and_a_missing_key(self):
        book = ilink._load_send_ledger()
        book["a"] = _entry("sent")
        ilink._write_send_ledger(book)
        code, out, _ = _run(ilink.cmd_ledger_dump, key="a")
        self.assertEqual((code, json.loads(out)), (0, book["a"]))
        code, out, err = _run(ilink.cmd_ledger_dump, key="zzz")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("LEDGER_NO_ENTRY:zzz", err)

    def test_dump_of_an_empty_ledger_is_an_empty_object(self):
        code, out, _ = _run(ilink.cmd_ledger_dump)
        self.assertEqual((code, json.loads(out)), (0, {}))
        self.assertFalse(ilink._ledger_exists())  # and created nothing

    def test_dump_can_feed_an_older_release(self):
        book = ilink._load_send_ledger()
        book["a"] = _entry("sent")
        ilink._write_send_ledger(book)
        _, out, _ = _run(ilink.cmd_ledger_dump)
        with open(ilink.SEND_LEDGER_FILE, "w", encoding="utf-8") as f:
            f.write(out)
        # an older release reads it as the plain JSON object it expects;
        # this one folds it back in unchanged
        self.assertEqual(ilink._load_send_ledger().to_dict(), book.to_dict())

    def test_cli_dispatch_and_usage(self):
        code, out, _ = _run(ilink.main, ["ilink.py", "ledger-dump"])
        self.assertEqual((code, json.loads(out)), (0, {}))
        code, _, err = _run(ilink.main, ["ilink.py", "ledger-dump", "--key"])
        self.assertEqual(code, 2)
        self.assertIn("--key needs a value", err)


class RollbackExportTests(StoreTestCase):
    def _script(self):
        d = tempfile.mkdtemp(prefix="ilink-rb-script-")
        self.addCleanup(__import__("shutil").rmtree, d, True)
        script = os.path.join(d, "ilink.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        with open(script + ".bak-v1.0.0", "w", encoding="utf-8") as f:
            f.write("x = 2\n")
        return script

    def test_rollback_hands_the_stores_back_in_the_old_shape(self):
        book = ilink._load_send_ledger()
        book["a"] = _entry("sent")
        book["b"] = _entry("intent")
        ilink._write_send_ledger(book)
        ilink._quote_cache_upsert(
            {"m1": {"text": "hi", "kind": "text", "from": "user",
                    "at": int(time.time())}}, {"s1": "m1"})
        script = self._script()
        code, out, _ = _run(ilink.cmd_rollback, script_path=script)
        self.assertEqual(code, 0, out)
        self.assertIn("LEDGER_EXPORTED:2", out)
        self.assertIn("QUOTE_CACHE_EXPORTED:1", out)
        with open(script, encoding="utf-8") as f:
            self.assertEqual(f.read(), "x = 2\n")
        # exactly what the old release reads
        with open(ilink.SEND_LEDGER_FILE, encoding="utf-8") as f:
            self.assertEqual(json.load(f), book.to_dict())
        with open(ilink.QUOTE_CACHE_FILE, encoding="utf-8") as f:
            cache = json.load(f)
        self.assertEqual(cache["by_id"]["m1"]["text"], "hi")
        self.assertEqual(cache["by_svr"], {"s1": "m1"})
        # roll forward again: folded back in, nothing lost or doubled
        self.assertEqual(ilink._load_send_ledger().to_dict(), book.to_dict())
        self.assertTrue(os.path.exists(ilink.SEND_LEDGER_FILE + ".migrated"))

    def test_rollback_refuses_when_the_ledger_cannot_be_exported(self):
        with open(ilink._ledger_db_path(), "wb") as f:
            f.write(JUNK)
        script = self._script()
        code, out, _ = _run(ilink.cmd_rollback, script_path=script)
        self.assertEqual(code, 1)
        self.assertIn("ROLLBACK_FAILED:ledger-export", out)
        self.assertIn("ledger-dump", out)
        with open(script, encoding="utf-8") as f:
            self.assertEqual(f.read(), "x = 1\n")  # nothing was swapped
        self.assertEqual(
            [n for n in os.listdir(os.path.dirname(script))
             if "pre-rollback" in n], [])

    def test_rollback_without_stores_has_nothing_to_export(self):
        script = self._script()
        code, out, _ = _run(ilink.cmd_rollback, script_path=script)
        self.assertEqual(code, 0, out)
        self.assertNotIn("EXPORTED", out)
        self.assertFalse(os.path.exists(ilink.SEND_LEDGER_FILE))


# --------------------------------------------------------------------------
# The quote cache
# --------------------------------------------------------------------------
class QuoteCacheStoreTests(StoreTestCase):
    def _ent(self, text="t", age=0, **extra):
        ent = {"text": text, "kind": "text", "from": "user",
               "at": int(time.time()) - age}
        ent.update(extra)
        return ent

    def test_legacy_cache_is_imported_and_set_aside(self):
        _write_json(ilink.QUOTE_CACHE_FILE, {
            "by_id": {"1": self._ent("one"), "2": self._ent("two")},
            "by_svr": {"s1": "1", "dangling": "does-not-exist"}})
        cache = ilink._load_quote_cache()
        self.assertEqual(cache["by_id"]["1"]["text"], "one")
        self.assertEqual(dict(cache["by_svr"]), {"s1": "1"})
        self.assertEqual(sorted(cache["by_id"]), ["1", "2"])
        self.assertFalse(os.path.exists(ilink.QUOTE_CACHE_FILE))
        self.assertTrue(os.path.exists(ilink.QUOTE_CACHE_FILE + ".migrated"))

    def test_ttl_drops_expired_entries_on_write(self):
        ilink._quote_cache_upsert({
            "old": self._ent("old", age=ilink.QUOTE_CACHE_TTL + 3600),
            "new": self._ent("new")})
        self.assertEqual(sorted(ilink._load_quote_cache()["by_id"]), ["new"])

    def test_cap_evicts_the_oldest_with_their_svr_mappings(self):
        with mock.patch.object(ilink, "QUOTE_CACHE_CAP", 5):
            ilink._quote_cache_upsert(
                {str(i): self._ent(f"m{i}", age=100 - i) for i in range(8)},
                {f"s{i}": str(i) for i in range(8)})
        cache = ilink._load_quote_cache()
        self.assertEqual(sorted(cache["by_id"]), ["3", "4", "5", "6", "7"])
        self.assertEqual(sorted(cache["by_svr"]),
                         ["s3", "s4", "s5", "s6", "s7"])

    def test_a_mapping_to_an_unknown_message_is_dropped(self):
        ilink._quote_cache_upsert({"a": self._ent()}, {"sX": "nobody"})
        self.assertNotIn("sX", ilink._load_quote_cache()["by_svr"])

    def test_upsert_replaces_the_whole_entry_like_dict_update(self):
        ilink._quote_cache_upsert({"a": self._ent("v1", media_path="/x")})
        ilink._quote_cache_upsert({"a": self._ent("v2")})
        ent = ilink._load_quote_cache()["by_id"]["a"]
        self.assertEqual(ent["text"], "v2")
        self.assertNotIn("media_path", ent)

    def test_media_patch_merges_and_is_protected_from_prune(self):
        ilink._quote_cache_upsert({"a": self._ent("keep me")})
        ilink._quote_cache_set_media_path("a", "/media/pic.jpg")
        ent = ilink._load_quote_cache()["by_id"]["a"]
        self.assertEqual((ent["text"], ent["media_path"]),
                         ("keep me", "/media/pic.jpg"))
        paths, names = ilink._quote_referenced_media_paths()
        self.assertIn(os.path.abspath("/media/pic.jpg"), paths)
        self.assertIn("pic.jpg", names)
        # a patch for an unknown message is a no-op, never an insert
        ilink._quote_cache_set_media_path("ghost", "/media/x.jpg")
        self.assertNotIn("ghost", ilink._load_quote_cache()["by_id"])

    def test_corrupt_database_degrades_to_empty_and_heals(self):
        with open(ilink._quote_db_path(), "wb") as f:
            f.write(JUNK)
        code, _, err = _run(
            lambda: ilink._load_quote_cache()["by_id"].get("1") is None)
        self.assertTrue(code)  # the lookup answered "absent", no exception
        self.assertIn("treating as empty", err)
        ilink._quote_cache_upsert({"1": self._ent("after")})
        self.assertEqual(ilink._load_quote_cache()["by_id"]["1"]["text"],
                         "after")
        self.assertTrue([n for n in os.listdir(self.dir)
                         if n.startswith("quote_cache.db.corrupt-")])

    def test_the_media_prune_refuses_an_unreadable_cache_and_touches_nothing(self):
        with open(ilink._quote_db_path(), "wb") as f:
            f.write(JUNK)
        with self.assertRaises(ValueError):
            ilink._quote_referenced_media_paths()
        with open(ilink._quote_db_path(), "rb") as f:
            self.assertEqual(f.read(), JUNK)
        self.assertEqual([n for n in os.listdir(self.dir) if ".corrupt-" in n],
                         [])

    def test_corrupt_legacy_file_is_set_aside_with_a_warning(self):
        with open(ilink.QUOTE_CACHE_FILE, "w", encoding="utf-8") as f:
            f.write("{nope")
        code, _, err = _run(
            lambda: ilink._load_quote_cache()["by_id"].get("1") is None)
        self.assertTrue(code)
        self.assertIn("corrupt quote cache", err)
        self.assertTrue([n for n in os.listdir(self.dir)
                         if n.startswith("quote_cache.json.corrupt-")])

    def test_the_view_is_lazy_until_the_first_lookup(self):
        with mock.patch.object(ilink, "_quote_conn_or_none",
                               wraps=ilink._quote_conn_or_none) as opened:
            view = ilink._load_quote_cache()
            self.assertEqual(opened.call_count, 0)
            view["by_id"].get("x")
            self.assertEqual(opened.call_count, 1)


# --------------------------------------------------------------------------
# Storage primitives
# --------------------------------------------------------------------------
class PrimitiveTests(StoreTestCase):
    def test_capped_log_keeps_the_newest_lines(self):
        path = os.path.join(self.dir, "cap.log")
        for i in range(12):
            ilink._append_capped_log(path, f"line {i}\n", 5)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read().splitlines(),
                             [f"line {i}" for i in range(7, 12)])

    def test_capped_log_holds_its_cap_after_a_foreign_append(self):
        path = os.path.join(self.dir, "cap.log")
        for i in range(5):
            ilink._append_capped_log(path, f"line {i}\n", 5)
        with open(path, "a", encoding="utf-8") as f:  # another process, behind our back
            f.write("foreign 1\nforeign 2\nforeign 3\n")
        ilink._append_capped_log(path, "mine\n", 5)
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[-2:], ["foreign 3", "mine"])

    def test_capped_log_survives_the_file_being_replaced(self):
        path = os.path.join(self.dir, "cap.log")
        for i in range(4):
            ilink._append_capped_log(path, f"old {i}\n", 5)
        os.replace(path, path + ".rotated")  # rotated away
        ilink._append_capped_log(path, "fresh\n", 5)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "fresh\n")
        for i in range(5):  # and it still caps afterwards
            ilink._append_capped_log(path, f"n{i}\n", 5)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 5)

    @unittest.skipIf(os.name != "posix", "POSIX permission bits")
    def test_capped_log_is_private_and_tightens_an_old_one(self):
        path = os.path.join(self.dir, "cap.log")
        with open(path, "w", encoding="utf-8") as f:
            f.write("old\n")
        os.chmod(path, 0o644)
        ilink._append_capped_log(path, "new\n", 5)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_atomic_write_fsyncs_by_default_and_not_when_non_durable(self):
        path = os.path.join(self.dir, "w.json")
        with mock.patch.object(os, "fsync", wraps=os.fsync) as fs:
            ilink._atomic_write(path, lambda f: f.write("x"))
        self.assertGreaterEqual(fs.call_count, 1)
        with mock.patch.object(os, "fsync", wraps=os.fsync) as fs:
            ilink._atomic_write(path, lambda f: f.write("y"), durable=False)
        self.assertEqual(fs.call_count, 0)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "y")

    def test_atomic_write_never_translates_newlines(self):
        # Windows' text mode would write "\r\n"; a file that is read
        # back and written again (a trimmed log) then grew a "\r" per
        # pass. State files are byte-exact on every platform.
        path = os.path.join(self.dir, "nl.txt")
        ilink._atomic_write(path, lambda f: f.write("a\nb\n"))
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"a\nb\n")

    def test_json_writer_matches_json_dump(self):
        obj = {"a": [1, 2, {"b": "中文"}], "c": None}
        for kw in ({}, {"ensure_ascii": False}):
            path = os.path.join(self.dir, "j.json")
            ilink._atomic_write(path, ilink._json_writer(obj, **kw))
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), json.dumps(obj, **kw))

    @unittest.skipIf(ilink.fcntl is None, "needs fcntl")
    def test_flock_backoff_acquires_soon_after_release(self):
        path = os.path.join(self.dir, "x.lock")
        holder = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        waiter = os.open(path, os.O_RDWR)
        ilink.fcntl.flock(holder, ilink.fcntl.LOCK_EX)
        threading.Timer(0.15, ilink.fcntl.flock,
                        (holder, ilink.fcntl.LOCK_UN)).start()
        try:
            t = time.monotonic()
            self.assertTrue(ilink._flock_with_timeout(waiter, timeout=5))
            waited = time.monotonic() - t
            self.assertGreaterEqual(waited, 0.12)
            self.assertLess(waited, 0.6)  # the old fixed 100ms naps: ~0.2
        finally:
            os.close(waiter)
            os.close(holder)

    @unittest.skipIf(ilink.fcntl is None, "needs fcntl")
    def test_flock_still_times_out(self):
        path = os.path.join(self.dir, "x.lock")
        holder = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        waiter = os.open(path, os.O_RDWR)
        ilink.fcntl.flock(holder, ilink.fcntl.LOCK_EX)
        try:
            t = time.monotonic()
            self.assertFalse(ilink._flock_with_timeout(waiter, timeout=0.2))
            self.assertLess(time.monotonic() - t, 1.0)
        finally:
            os.close(waiter)
            os.close(holder)


class PreflightSqliteTests(StoreTestCase):
    def test_probe_passes_here_and_leaves_nothing_behind(self):
        ok, detail = ilink._sqlite_probe(self.dir)
        self.assertTrue(ok, detail)
        self.assertIn("SQLite", detail)
        self.assertEqual(
            [n for n in os.listdir(self.dir) if n.startswith(".preflight-")],
            [])

    def test_probe_reports_a_missing_module(self):
        with mock.patch.object(ilink, "_sqlite",
                               side_effect=ImportError("no _sqlite3")):
            ok, detail = ilink._sqlite_probe(self.dir)
        self.assertFalse(ok)
        self.assertIn("sqlite3", detail)

    def test_probe_reports_an_unwritable_directory(self):
        ok, detail = ilink._sqlite_probe(os.path.join(self.dir, "missing"))
        self.assertFalse(ok)

    def test_preflight_has_a_sqlite_line_and_fails_when_it_fails(self):
        with mock.patch("urllib.request.urlopen", return_value=object()):
            code, out, _ = _run(ilink.cmd_preflight)
        self.assertEqual(code, 0, out)
        self.assertIn("PREFLIGHT sqlite: PASS", out)
        with mock.patch("urllib.request.urlopen", return_value=object()), \
                mock.patch.object(ilink, "_sqlite_probe",
                                  return_value=(False, "boom")):
            code, out, _ = _run(ilink.cmd_preflight)
        self.assertEqual(code, 1)
        self.assertIn("PREFLIGHT_FAILED: sqlite", out)


# --------------------------------------------------------------------------
# The daemon pays one-time store costs at startup
# --------------------------------------------------------------------------
class DaemonWarmTests(StoreTestCase):
    def test_warm_imports_a_legacy_cache_before_any_message(self):
        _write_json(ilink.QUOTE_CACHE_FILE, {
            "by_id": {"1": {"text": "hi", "kind": "text",
                            "at": int(time.time())}},
            "by_svr": {"s1": "1"}})
        ilink._daemon_warm_stores(self.dir)
        self.assertFalse(os.path.exists(ilink.QUOTE_CACHE_FILE))
        self.assertTrue(os.path.exists(ilink._quote_db_path()))
        self.assertEqual(ilink._load_quote_cache()["by_id"]["1"]["text"], "hi")

    def test_warm_never_raises_on_a_broken_cache(self):
        with open(ilink._quote_db_path(), "wb") as f:
            f.write(JUNK)
        with contextlib.redirect_stderr(io.StringIO()):
            ilink._daemon_warm_stores(self.dir)  # must not raise
        with mock.patch.object(ilink, "_quote_conn",
                               side_effect=RuntimeError("boom")):
            ilink._daemon_warm_stores(self.dir)
        with open(os.path.join(self.dir, "ilink-daemon.log"), encoding="utf-8") as f:
            self.assertIn("QUOTE_CACHE_WARM_FAILED", f.read())

    @unittest.skipUnless(ilink.fcntl, "the daemon's driver lock is flock; "
                         "it refuses to start without it (Windows)")
    def test_the_daemon_warms_the_stores_at_startup(self):
        state = os.path.join(self.dir, "state")
        os.makedirs(state)
        with mock.patch.object(ilink, "_daemon_warm_stores") as warm, \
                mock.patch.object(ilink, "_poll_round",
                                  return_value=("poll_error",
                                                {"error": "stop"})):
            code, out, _ = _run(ilink.cmd_daemon, state_dir=state, once=True)
        ilink._daemon_stop_requested = False
        self.assertEqual(code, 0, out)
        warm.assert_called_once_with(state)


if __name__ == "__main__":
    unittest.main()
