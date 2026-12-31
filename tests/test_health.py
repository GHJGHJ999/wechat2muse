#!/usr/bin/env python3
"""Tests for ilink.py's health self-check (cmd_health).

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_health.py

Everything runs against temp dirs with --offline semantics (no network):
no session -> exit 2, fresh session -> exit 0, stale processing claim
(simulated by jumping the clock forward) -> exit 1.
"""
import contextlib
from datetime import datetime, timezone
import io
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-health-")
STATE_DIR = tempfile.mkdtemp(prefix="ilink-test-state-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
os.environ.setdefault("ILINK_SEND_ALLOWLIST", "*")  # test harness: allow fixture recipients
import ilink  # noqa: E402

# When the whole suite runs in one process, another test module may have
# imported ilink first with its own data dir — pin the paths to ours.
ilink.BRIDGE = DATA_DIR
ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")


def run_health():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = ilink.cmd_health(offline=True)
    return code, buf.getvalue()


def write_session(**kw):
    with open(os.path.join(DATA_DIR, "session.json"), "w") as f:
        json.dump(kw, f)


def write_snapshot(version="33", age_seconds=1800, updated_at=None):
    # updated_at=None means "age_seconds ago"; pass updated_at="" to
    # omit the line, or a literal string for a malformed timestamp.
    if updated_at is None:
        updated_at = datetime.fromtimestamp(
            time.time() - age_seconds, tz=timezone.utc).isoformat()
    lines = []
    if version is not None:
        lines.append(f"version: {version}")
    if updated_at:
        lines.append(f"updated_at: {updated_at}")
    lines.append("ttl_hours: 6")
    with open(os.path.join(STATE_DIR, "shared-context.md"), "w") as f:
        f.write("\n".join(lines) + "\n")


class HealthTest(unittest.TestCase):
    def setUp(self):
        # Pin paths per-test: other modules in the suite pin them too.
        ilink.BRIDGE = DATA_DIR
        ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
        ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
        ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
        ilink.SEND_LEDGER_FILE = os.path.join(DATA_DIR, "send_ledger.json")
        os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
        ilink._db_forget_all()  # Windows cannot delete an open database
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        for name in os.listdir(STATE_DIR):
            os.remove(os.path.join(STATE_DIR, name))

    def test_no_session_is_bad(self):
        code, out = run_health()
        self.assertEqual(code, 2)
        self.assertIn("not logged in", out)
        self.assertIn("verdict: BAD", out)

    def test_fresh_session_offline_skip_stays_ok(self):
        # --offline is the operator's explicit request to skip the
        # live probe, so it stays OK. This used to be named
        # test_fresh_session_is_ok and enshrined "probe skipped ->
        # OK" as the normal case; the ONLINE no-ctx skip is now a
        # warning (exit 1) instead — see
        # test_fix4_observability.HealthFix4Test.
        # (review 2026-12-15, round 4, H-03.)
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        code, out = run_health()
        self.assertEqual(code, 0)
        self.assertIn("probe: skipped (--offline)", out)
        self.assertIn("verdict: OK", out)

    def test_commit_pending_fresh_warns(self):
        # A staged commit payload means the daemon could not land the
        # last cursor advance: health must say WARNINGS even though
        # the session is fresh (review 2026-12-10, round 2).
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        staging = os.path.join(STATE_DIR, "ilink-commit-pending.json")
        with open(staging, "w") as f:
            json.dump({"cursor": "BUF-9", "ids": [4242]}, f)
        code, out = run_health()
        self.assertEqual(code, 1)
        self.assertIn("commit pending", out)
        self.assertIn("verdict: WARNINGS", out)

    def test_commit_pending_stale_is_bad(self):
        # Same payload, older than COMMIT_PENDING_STALE_SECS: the
        # daemon has been stuck on it for a while, so it is BAD.
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        staging = os.path.join(STATE_DIR, "ilink-commit-pending.json")
        with open(staging, "w") as f:
            json.dump({"cursor": "BUF-9", "ids": [4242]}, f)
        old = time.time() - (ilink.COMMIT_PENDING_STALE_SECS + 60)
        os.utime(staging, (old, old))
        code, out = run_health()
        self.assertEqual(code, 2)
        self.assertIn("commit pending", out)
        self.assertIn("verdict: BAD", out)

    def test_state_dir_legacy_env_alias(self):
        # health and the example hook once disagreed on the state dir
        # (ILINK_HOOK_STATE_DIR + ~/hooks/state vs ILINK_HOOK_STATE +
        # ~/.ilink-hook-state), so a by-the-book deploy's health read an
        # empty directory forever. Canonical is ILINK_HOOK_STATE_DIR;
        # the legacy name must still be honored on its own.
        legacy = tempfile.mkdtemp(prefix="ilink-test-legacy-state-")
        with open(os.path.join(legacy, "ilink-pending.json"), "w") as f:
            json.dump({"msgs": [{"from_user_id": "u1"}]}, f)
        write_session(bot_token="tok", login_at=int(time.time()))
        with mock.patch.dict(os.environ, {"ILINK_HOOK_STATE": legacy}):
            os.environ.pop("ILINK_HOOK_STATE_DIR", None)
            code, out = run_health()
        self.assertIn("queue: 1 message(s) pending", out)

    def test_pending_messages_are_reported_not_fatal(self):
        write_session(bot_token="tok", login_at=int(time.time()))
        with open(os.path.join(STATE_DIR, "ilink-pending.json"), "w") as f:
            json.dump({"msgs": [{"x": 1}, {"x": 2}]}, f)
        code, out = run_health()
        self.assertEqual(code, 0)
        self.assertIn("2 message(s) pending", out)

    def test_corrupt_pending_queue_warns_not_empty(self):
        # An unparseable pending file is a stuck batch, not a drained
        # queue: health must warn and call it corrupt instead of
        # reporting "nothing pending".
        write_session(bot_token="tok", login_at=int(time.time()))
        with open(os.path.join(STATE_DIR, "ilink-pending.json"), "w") as f:
            f.write("{not json")
        code, out = run_health()
        self.assertEqual(code, 1)
        self.assertIn("pending queue is corrupt", out)
        self.assertIn("verdict: WARNINGS", out)

    def test_misshapen_pending_queue_is_corrupt(self):
        # Same strict shape rule as the hook script's queue_count:
        # top level must be an object and .msgs must be an array. A
        # parseable-but-misshapen file used to report a string's
        # length (or a dict's key count) as phantom backlog.
        for content in ('{"msgs": "invalid"}', '{"msgs": 5}',
                        '{"msgs": {"a": 1}}'):
            with self.subTest(content=content):
                write_session(bot_token="tok", login_at=int(time.time()) - 3600)
                with open(os.path.join(STATE_DIR, "ilink-pending.json"),
                          "w") as f:
                    f.write(content)
                code, out = run_health()
                self.assertEqual(code, 1)
                self.assertIn("pending queue is corrupt", out)

    def test_empty_msgs_array_is_not_corrupt(self):
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        with open(os.path.join(STATE_DIR, "ilink-pending.json"), "w") as f:
            json.dump({"msgs": []}, f)
        code, out = run_health()
        self.assertEqual(code, 0)
        self.assertIn("queue: nothing pending", out)
        self.assertNotIn("pending queue is corrupt", out)

    def test_corrupt_send_ledger_warns(self):
        # Keyed sends fail closed while the ledger is damaged, so
        # health must surface it instead of silently reading it as
        # an empty (never-sent) ledger.
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        with open(os.path.join(DATA_DIR, "send_ledger.json"), "w") as f:
            f.write("garbage{")
        code, out = run_health()
        self.assertEqual(code, 1)
        self.assertIn("send ledger is corrupt", out)
        self.assertIn("verdict: WARNINGS", out)

    def test_stale_processing_claim_warns(self):
        write_session(bot_token="tok", login_at=int(time.time()))
        proc = os.path.join(STATE_DIR, "ilink-processing.json")
        with open(proc, "w") as f:
            json.dump({"msgs": [{"x": 1}]}, f)
        # ctime cannot be backdated; jump the clock forward 11 minutes
        future = time.time() + 660
        with mock.patch.object(ilink.time, "time", return_value=future):
            code, out = run_health()
        self.assertEqual(code, 1)
        self.assertIn("worker may be stuck", out)
        self.assertIn("verdict: WARNINGS", out)

    def test_fresh_processing_claim_is_fine(self):
        write_session(bot_token="tok", login_at=int(time.time()))
        proc = os.path.join(STATE_DIR, "ilink-processing.json")
        with open(proc, "w") as f:
            json.dump({"msgs": [{"x": 1}]}, f)
        code, out = run_health()
        self.assertEqual(code, 0)
        self.assertIn("processing in flight", out)

    def test_missing_snapshot_is_reported_not_fatal(self):
        # A deploy without the snapshot generator is a valid state:
        # health reports the line but does not warn.
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        code, out = run_health()
        self.assertEqual(code, 0)
        self.assertIn("snapshot: missing", out)
        self.assertNotIn("snapshot is stale", out)

    def test_fresh_snapshot_reports_version_and_age(self):
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        write_snapshot(version="33", age_seconds=1800)
        code, out = run_health()
        self.assertEqual(code, 0)
        self.assertIn("snapshot: v33, 30m old", out)

    def test_stale_snapshot_warns(self):
        # Design C6: over 12h without a refresh means the hourly
        # generator may have stopped — health must say so.
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        write_snapshot(version="33", age_seconds=13 * 3600)
        code, out = run_health()
        self.assertEqual(code, 1)
        self.assertIn("snapshot: v33, 13h old", out)
        self.assertIn("snapshot is stale", out)
        self.assertIn("verdict: WARNINGS", out)

    def test_snapshot_without_updated_at_warns(self):
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        write_snapshot(version="33", updated_at="")
        code, out = run_health()
        self.assertEqual(code, 1)
        self.assertIn("snapshot: unreadable", out)
        self.assertIn("no usable updated_at", out)

    def test_snapshot_with_bad_timestamp_warns(self):
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        write_snapshot(version="33", updated_at="not-a-date")
        code, out = run_health()
        self.assertEqual(code, 1)
        self.assertIn("snapshot: unreadable", out)
        self.assertIn("not parseable", out)

    def test_missing_updated_at_uses_mtime_to_show_expiry(self):
        # A header without updated_at used to be reported only as
        # unreadable, hiding that the file itself had expired. Health
        # must show the mtime age and call out the staleness.
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        write_snapshot(version="33", updated_at="")
        path = os.path.join(STATE_DIR, "shared-context.md")
        old = time.time() - 13 * 3600
        os.utime(path, (old, old))
        code, out = run_health()
        self.assertEqual(code, 1)
        self.assertIn("no usable updated_at", out)
        self.assertIn("file mtime 13h old", out)
        self.assertIn("stale (> 12h)", out)
        self.assertIn("verdict: WARNINGS", out)

    def test_bad_timestamp_falls_back_to_mtime_for_expiry(self):
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        write_snapshot(version="33", updated_at="not-a-date")
        path = os.path.join(STATE_DIR, "shared-context.md")
        old = time.time() - 13 * 3600
        os.utime(path, (old, old))
        code, out = run_health()
        self.assertEqual(code, 1)
        self.assertIn("not parseable", out)
        self.assertIn("file mtime 13h old", out)
        self.assertIn("stale (> 12h)", out)

    def test_snapshot_header_tolerates_bom_whitespace_and_bullet(self):
        write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        fresh = datetime.now(timezone.utc).isoformat()
        with open(os.path.join(STATE_DIR, "shared-context.md"),
                  "w", encoding="utf-8") as f:
            f.write("\ufeffversion: 34\n"
                    "  - updated_at: "
                    + fresh + "\nttl_hours: 6\n")
        code, out = run_health()
        self.assertEqual(code, 0)
        self.assertIn("snapshot: v34,", out)
        self.assertNotIn("snapshot: unreadable", out)


class HealthScannerTest(unittest.TestCase):
    """`QR login:` compares the account that scanned the code with the owner
    allowlist. Information only, and the id itself is never printed."""

    SCANNER = "scanner-account-1234@im.wechat"
    OTHER = "somebody-else-5678@im.wechat"
    IN_OWNER = "QR login: scanned by an owner account"
    NOT_OWNER = ("QR login: scanned by an account that is not an owner "
                 "(owner.json lists others)")

    setUp = HealthTest.setUp

    def write_owner(self, data):
        with open(os.path.join(DATA_DIR, "owner.json"), "w") as f:
            if isinstance(data, str):
                f.write(data)
            else:
                json.dump(data, f)

    def health(self, scanner="default"):
        extra = {} if scanner is None else {
            "ilink_user_id": self.SCANNER if scanner == "default" else scanner}
        write_session(bot_token="tok", login_at=int(time.time()) - 3600,
                      **extra)
        return run_health()

    def test_the_scanner_is_the_owner(self):
        self.write_owner({"owner_id": self.SCANNER,
                          "owner_ids": [self.SCANNER]})
        code, out = self.health()
        self.assertEqual(code, 0)
        self.assertIn(self.IN_OWNER, out)
        self.assertNotIn("not an owner", out)

    def test_the_scanner_is_one_of_several_owner_accounts(self):
        self.write_owner({"owner_id": self.OTHER,
                          "owner_ids": [self.OTHER, self.SCANNER]})
        code, out = self.health()
        self.assertEqual(code, 0)
        self.assertIn(self.IN_OWNER, out)

    def test_the_legacy_single_owner_id_counts(self):
        self.write_owner({"owner_id": self.SCANNER})
        self.assertIn(self.IN_OWNER, self.health()[1])

    def test_the_owner_count_is_the_number_of_distinct_accounts(self):
        self.write_owner({"owner_id": self.OTHER,
                          "owner_ids": [self.OTHER, self.SCANNER]})
        self.assertIn("owners: 2 allowlisted", self.health()[1])
        # the primary account listed twice is still one account
        self.write_owner({"owner_id": self.SCANNER,
                          "owner_ids": [self.SCANNER]})
        self.assertIn("owners: 1 allowlisted", self.health()[1])
        os.remove(os.path.join(DATA_DIR, "owner.json"))
        self.assertIn("owners: 0 allowlisted", self.health()[1])

    def test_someone_else_is_the_owner_and_the_verdict_stays_ok(self):
        self.write_owner({"owner_id": self.OTHER, "owner_ids": [self.OTHER]})
        code, out = self.health()
        self.assertEqual(code, 0)
        self.assertIn(self.NOT_OWNER, out)
        self.assertIn("verdict: OK", out)
        self.assertNotIn("WARN:", out)

    def test_neither_id_is_printed(self):
        for owner in (self.SCANNER, self.OTHER):
            with self.subTest(owner=owner):
                self.write_owner({"owner_id": owner, "owner_ids": [owner]})
                out = self.health()[1]
                self.assertNotIn(self.SCANNER, out)
                self.assertNotIn(self.OTHER, out)
                self.assertNotIn("im.wechat", out)

    def test_nothing_to_compare_without_an_owner(self):
        # unbound: no owner.json at all, and an empty allowlist
        self.assertNotIn("QR login", self.health()[1])
        self.write_owner({"owner_ids": []})
        self.assertNotIn("QR login", self.health()[1])

    def test_nothing_to_compare_without_a_recorded_scanner(self):
        self.write_owner({"owner_id": self.OTHER, "owner_ids": [self.OTHER]})
        for scanner in (None, "", 5, ["x"]):
            with self.subTest(scanner=scanner):
                if scanner is None:
                    code, out = self.health(scanner=None)
                else:
                    code, out = self.health(scanner=scanner)
                self.assertEqual(code, 0)
                self.assertNotIn("QR login", out)

    def test_a_damaged_owner_file_is_the_existing_warning_only(self):
        self.write_owner("{not json")
        code, out = self.health()
        self.assertEqual(code, 1)
        self.assertIn("owners: CONFIG ERROR", out)
        self.assertNotIn("QR login", out)


class HealthSettingsTest(unittest.TestCase):
    """The `api:` and `features:` lines: where calls go and what the opt-in
    switches resolve to. These lines never change the verdict themselves;
    only a feature config drift against a live driver snapshot warns."""

    SWITCHES = ("ILINK_CLIENT_IDENTITY", "ILINK_INSTANT_COMMANDS",
                "ILINK_NOTIFY_LIFECYCLE", "ILINK_TYPING_KEEPALIVE",
                "ILINK_TYPING_MAX_SECS", "ILINK_REPLY_TEXT_LIMIT",
                "ILINK_USE_SESSION_BASEURL", "ILINK_HOST_ALLOW")
    DEFAULT_FEATURES = ("features: client_identity=on instant_commands=off "
                        "notify_lifecycle=off typing_keepalive=5s (max 300s) "
                        "reply_limit=4000")

    setUp = HealthTest.setUp

    def health(self, env=None, base_url=None, **session):
        write_session(bot_token="tok", login_at=int(time.time()) - 3600,
                      **session)
        ilink._SESSION_BASEURL_CACHE = (None, None)
        cleared = {k: v for k, v in os.environ.items()
                   if k not in self.SWITCHES}
        with mock.patch.dict(os.environ, cleared, clear=True):
            os.environ.update(env or {})
            with mock.patch.object(ilink, "BASE_URL",
                                   base_url or ilink.DEFAULT_BASE_URL):
                return run_health()

    def line(self, out, prefix):
        found = [ln for ln in out.splitlines() if ln.startswith(prefix)]
        self.assertEqual(len(found), 1, (prefix, out))
        return found[0]

    def test_defaults(self):
        code, out = self.health()
        self.assertEqual(code, 0)
        self.assertEqual(self.line(out, "features:"), self.DEFAULT_FEATURES)
        self.assertEqual(self.line(out, "api:"),
                         "api: https://ilinkai.weixin.qq.com")

    def test_each_switch_shows_in_its_own_place(self):
        # One switch at a time, so a line that ignored its variable (or read
        # another one) cannot pass by luck.
        cases = [
            ({"ILINK_CLIENT_IDENTITY": "0"},
             self.DEFAULT_FEATURES.replace("client_identity=on",
                                           "client_identity=off")),
            ({"ILINK_INSTANT_COMMANDS": "1"},
             self.DEFAULT_FEATURES.replace("instant_commands=off",
                                           "instant_commands=on")),
            ({"ILINK_NOTIFY_LIFECYCLE": "yes"},
             self.DEFAULT_FEATURES.replace("notify_lifecycle=off",
                                           "notify_lifecycle=on")),
            ({"ILINK_TYPING_KEEPALIVE": "0"},
             self.DEFAULT_FEATURES.replace("5s (max 300s)", "off")),
            ({"ILINK_TYPING_KEEPALIVE": "10", "ILINK_TYPING_MAX_SECS": "60"},
             self.DEFAULT_FEATURES.replace("5s (max 300s)", "10s (max 60s)")),
            ({"ILINK_REPLY_TEXT_LIMIT": "1000"},
             self.DEFAULT_FEATURES.replace("reply_limit=4000",
                                           "reply_limit=1000")),
        ]
        for env, expected in cases:
            with self.subTest(env=env):
                code, out = self.health(env)
                self.assertEqual(code, 0)
                self.assertEqual(self.line(out, "features:"), expected)

    def test_values_are_the_ones_the_commands_use(self):
        # The line must report what the code acts on, not a second parse of
        # the variables: out-of-range values show their clamped result.
        code, out = self.health({"ILINK_REPLY_TEXT_LIMIT": "5",
                                 "ILINK_TYPING_KEEPALIVE": "999"})
        self.assertEqual(code, 0)
        features = self.line(out, "features:")
        self.assertIn("reply_limit=500", features)
        self.assertIn("typing_keepalive=60s", features)

    def test_notify_switch_is_one_decision_for_health_and_the_daemon(self):
        # (the notification itself is stubbed: this is about the decision)
        for value in ("1", "true", "YES", " on ", "0", "", "no", "2"):
            with self.subTest(value=value):
                with mock.patch.dict(os.environ,
                                     {"ILINK_NOTIFY_LIFECYCLE": value}), \
                        mock.patch.object(ilink, "_do_notify",
                                          return_value=(True, "NOTIFY_OK")):
                    enabled = ilink._notify_lifecycle_enabled()
                    started = ilink._daemon_notify_lifecycle(STATE_DIR, "start")
                    if started is not None:
                        started.join(5)  # while the stub is still in place
                self.assertEqual(started is not None, enabled)
                self.assertEqual(
                    enabled, value.strip().lower() in ("1", "true", "yes", "on"))

    def test_the_lines_never_change_the_verdict(self):
        # Everything on changes nothing about the exit code ...
        everything = {"ILINK_INSTANT_COMMANDS": "1",
                      "ILINK_NOTIFY_LIFECYCLE": "1",
                      "ILINK_CLIENT_IDENTITY": "0"}
        self.assertEqual(self.health(everything)[0], 0)
        # ... and a real warning stays a warning, with the lines still there.
        with open(os.path.join(STATE_DIR, "ilink-pending.json"), "w") as f:
            f.write("{not json")
        code, out = self.health(everything)
        self.assertEqual(code, 1)
        self.assertIn("verdict: WARNINGS", out)
        self.assertIn("features:", out)
        self.assertNotIn("WARN: features", out)
        self.assertNotIn("WARN: api", out)

    def test_a_failure_while_describing_the_settings_costs_nothing(self):
        with mock.patch.object(ilink, "_health_settings_lines",
                               side_effect=RuntimeError("boom")):
            code, out = self.health()
        self.assertEqual(code, 0)
        self.assertIn("verdict: OK", out)
        self.assertNotIn("features:", out)
        self.assertNotIn("boom", out)

    def test_api_line_names_the_login_host_when_it_is_used(self):
        code, out = self.health(baseurl="https://sh.ilinkai.weixin.qq.com")
        self.assertEqual(code, 0)
        self.assertEqual(
            self.line(out, "api:"),
            "api: https://sh.ilinkai.weixin.qq.com (from the login)")

    def test_api_line_says_so_when_the_saved_host_is_refused(self):
        for bad in ("http://ilinkai.weixin.qq.com", "https://evil.example",
                    "https://ilinkai.weixin.qq.com.evil.net",
                    "https://user:pw@ilinkai.weixin.qq.com",
                    "https://ilinkai.weixin.qq.com:8443", "garbage"):
            with self.subTest(saved=bad):
                code, out = self.health(baseurl=bad)
                self.assertEqual(code, 0)
                self.assertEqual(
                    self.line(out, "api:"),
                    "api: https://ilinkai.weixin.qq.com (saved baseurl refused)")

    def test_api_line_for_the_default_host_saved_by_the_login_is_plain(self):
        code, out = self.health(baseurl="https://ilinkai.weixin.qq.com")
        self.assertEqual(self.line(out, "api:"),
                         "api: https://ilinkai.weixin.qq.com")

    def test_api_line_when_the_login_host_is_switched_off(self):
        code, out = self.health({"ILINK_USE_SESSION_BASEURL": "0"},
                                baseurl="https://sh.ilinkai.weixin.qq.com")
        self.assertEqual(
            self.line(out, "api:"),
            "api: https://ilinkai.weixin.qq.com (session baseurl switched off)")
        # nothing saved, nothing to say about it
        code, out = self.health({"ILINK_USE_SESSION_BASEURL": "0"})
        self.assertEqual(self.line(out, "api:"),
                         "api: https://ilinkai.weixin.qq.com")

    def test_api_line_for_an_operator_override_never_prints_credentials(self):
        code, out = self.health(
            base_url="http://user:hunter2@127.0.0.1:9999/some/path?k=secret")
        self.assertEqual(code, 0)
        self.assertEqual(self.line(out, "api:"),
                         "api: http://127.0.0.1:9999 (ILINK_BASE_URL)")
        for needle in ("hunter2", "user:", "secret", "/some/path"):
            self.assertNotIn(needle, out)

    def test_an_unparseable_override_prints_nothing_of_it(self):
        self.assertEqual(ilink._origin_for_display("http://[::1"), "(unreadable)")
        self.assertEqual(ilink._origin_for_display("http://h:99999"),
                         "(unreadable)")
        self.assertEqual(ilink._origin_for_display("https://a.b:8443/x?y#z"),
                         "https://a.b:8443")

    def write_features(self, name, env, ts=None):
        if ts is None:
            ts = int(time.time())
        with open(os.path.join(STATE_DIR, name), "w", encoding="utf-8") as f:
            json.dump({"driver": "hook" if "hook" in name else "daemon",
                       "ts": ts, "env": env}, f)

    def set_daemon_alive(self, poll="ok"):
        with open(os.path.join(STATE_DIR, "ilink-daemon-heartbeat"), "w"):
            pass
        with open(os.path.join(STATE_DIR, "ilink-daemon-status.json"),
                  "w", encoding="utf-8") as f:
            json.dump({"ts": int(time.time()), "poll": poll,
                       "msgs": 0, "error": ""}, f)

    def test_hook_definition_drift_from_health_process_warns(self):
        # The hook definition enables instant commands; the shell that
        # runs health does not. The features line still reports this
        # process, and the mismatch is a real warning, not silent.
        self.write_features("ilink-hook-features.json",
                            {"ILINK_INSTANT_COMMANDS": "1"})
        code, out = self.health()
        self.assertEqual(code, 1)
        self.assertIn("hook features: client_identity=on "
                      "instant_commands=on", out)
        self.assertIn("WARN: feature config drift:", out)
        self.assertIn("instant_commands (this health process=off, "
                      "hook definition=on)", out)
        self.assertIn("verdict: WARNINGS", out)

    def test_aligned_hook_features_do_not_warn(self):
        self.write_features("ilink-hook-features.json",
                            {"ILINK_INSTANT_COMMANDS": "1"})
        code, out = self.health({"ILINK_INSTANT_COMMANDS": "1"})
        self.assertEqual(code, 0)
        self.assertIn("hook features:", out)
        self.assertNotIn("feature config drift", out)

    def test_daemon_feature_drift_warns_against_health_and_hook(self):
        self.set_daemon_alive()
        self.write_features("ilink-hook-features.json",
                            {"ILINK_INSTANT_COMMANDS": "1"})
        self.write_features("ilink-daemon-features.json",
                            {"ILINK_INSTANT_COMMANDS": "0"})
        code, out = self.health({"ILINK_INSTANT_COMMANDS": "1"})
        self.assertEqual(code, 1)
        self.assertIn("daemon features: client_identity=on "
                      "instant_commands=off", out)
        self.assertIn("instant_commands (this health process=on, "
                      "hook definition=on, daemon=off)", out)

    def test_stale_hook_or_stopped_daemon_snapshot_is_ignored(self):
        self.write_features("ilink-hook-features.json",
                            {"ILINK_INSTANT_COMMANDS": "1"},
                            ts=int(time.time()) - 600)
        self.set_daemon_alive(poll="stopped")
        self.write_features("ilink-daemon-features.json",
                            {"ILINK_INSTANT_COMMANDS": "1"})
        code, out = self.health()
        self.assertEqual(code, 0)
        self.assertNotIn("hook features:", out)
        self.assertNotIn("daemon features:", out)
        self.assertNotIn("feature config drift", out)

    def test_corrupt_feature_snapshot_is_ignored(self):
        with open(os.path.join(STATE_DIR, "ilink-hook-features.json"),
                  "w", encoding="utf-8") as f:
            f.write("{not json")
        code, out = self.health()
        self.assertEqual(code, 0)
        self.assertNotIn("feature config drift", out)


if __name__ == "__main__":
    unittest.main()
