"""The differential harness decides whether a release may ship, so the small
helpers that decide what it compares are pinned here. Each test guards a way
the harness did lie, or could: a diff that lines up wrongly and slips past
the allow-list, an "allowed" difference that is honoured when it must not
be, a clock-dependent word that makes two identical trees differ.

(The harness itself - both trees, every scenario - is run by hand, see
CONTRIBUTING.md; these tests only cover its pure helpers.)
"""
import os
import sys
import types
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "bench"))
import differential  # noqa: E402


def make_norm():
    run = types.SimpleNamespace(
        data="/tmp/dif-d", state="/tmp/dif-s", work="/tmp/dif-w",
        root="/tmp/dif-r", tree=types.SimpleNamespace(path="/tmp/dif-t"),
        srv=types.SimpleNamespace(port=4321))
    return differential.Norm(run)


def changed(diff):
    return [d for d in diff if d[:1] in "+-"
            and not d.startswith(("+++", "---"))]


def block(i, new):
    """One request's header block in a transcript. `new` adds the two
    identity keys and drops `connection`."""
    lines = [f"## step {i:03d}", ' "headers": {',
             '  "authorizationtype": "ilink_bot_token",']
    if new:
        lines += ['  "content-type": "application/json",',
                  '  "ilink-app-clientversion": "132106",',
                  '  "ilink-app-id": "bot",']
    else:
        lines += ['  "connection": "close",',
                  '  "content-type": "application/json",']
    return lines + ['  "names": [', '   "accept-encoding",',
                    '   "authorization",', "  ]", " }"]


class ExactDiffTest(unittest.TestCase):
    def test_identical_transcripts_have_no_diff(self):
        a = [ln for i in range(30) for ln in block(i, False)]
        self.assertEqual(list(differential.exact_diff(a, list(a), "o", "n")),
                         [])

    def test_a_repetitive_transcript_still_lines_up(self):
        # 40 near-identical request blocks (400 lines): with difflib's
        # default autojunk the repeated lines cannot anchor a match and the
        # diff degrades into unrelated -/+ blocks (210 changed lines here
        # instead of the true 120), which no per-line allow-list can match.
        n = 40
        a = [ln for i in range(n) for ln in block(i, False)]
        b = [ln for i in range(n) for ln in block(i, True)]
        body = changed(differential.exact_diff(a, b, "o", "n"))
        self.assertEqual(len(body), 3 * n)
        self.assertEqual(sorted(set(d for d in body if d[0] == "-")),
                         ['-  "connection": "close",'])
        self.assertEqual(sum(1 for d in body if d[0] == "-"), n)
        self.assertEqual(
            sorted(set(d for d in body if d[0] == "+")),
            ['+  "ilink-app-clientversion": "132106",',
             '+  "ilink-app-id": "bot",'])

    def test_a_real_difference_is_never_hidden(self):
        a = [ln for i in range(40) for ln in block(i, False)]
        b = list(a)
        self.assertEqual(a[214], '  "content-type": "application/json",')
        b[214] = '  "content-type": "text/plain",'
        diff = list(differential.exact_diff(a, b, "o", "n", n=2))
        self.assertEqual(changed(diff),
                         ['-  "content-type": "application/json",',
                          '+  "content-type": "text/plain",'])
        # a unified diff: file header, hunk header, two lines of context
        # on each side of the change
        self.assertEqual(diff[:2], ["--- o", "+++ n"])
        self.assertTrue(diff[2].startswith("@@ -213,5 +213,5 @@"), diff[2])
        self.assertEqual(diff[3:], [
            " " + a[212], " " + a[213],
            "-" + a[214], "+" + b[214],
            " " + a[215], " " + a[216]])


class AllowedRulesTest(unittest.TestCase):
    def rules(self, value):
        env = dict(os.environ)
        env.pop("ILINK_CLIENT_IDENTITY", None)
        if value is not None:
            env["ILINK_CLIENT_IDENTITY"] = value
        with mock.patch.dict(os.environ, env, clear=True):
            return differential.allowed_rules()

    def test_identity_entries_are_honoured_only_while_the_switch_is_on(self):
        for value in (None, "1", "", " 1 ", "yes"):
            self.assertEqual(
                self.rules(value),
                differential.ALLOWED + differential.IDENTITY_ALLOWED, value)
        for value in ("0", " 0 "):
            self.assertEqual(self.rules(value), differential.ALLOWED, value)

    def test_no_identity_rule_hides_in_the_always_allowed_list(self):
        # If one did, the ILINK_CLIENT_IDENTITY=0 run could not fail when
        # the kill switch leaks, which is the whole point of that run.
        for _scenario, pattern, _why in differential.ALLOWED:
            for needle in ("channel_version", "bot_agent", '"identity"',
                           "ilink-app"):
                self.assertNotIn(needle, pattern)

    def test_every_rule_is_a_three_tuple_with_a_reason(self):
        for rules in (differential.ALLOWED, differential.IDENTITY_ALLOWED):
            for rule in rules:
                self.assertEqual(len(rule), 3, rule)
                scenario, pattern, why = rule
                self.assertTrue(scenario and pattern and why.strip(), rule)

    def matches(self, name, line, value=None):
        env = dict(os.environ)
        env.pop("ILINK_CLIENT_IDENTITY", None)
        if value is not None:
            env["ILINK_CLIENT_IDENTITY"] = value
        with mock.patch.dict(os.environ, env, clear=True):
            return any(differential.re.search(s, name)
                       and differential.re.search(p, line)
                       for s, p, _why in differential.allowed_rules())

    def test_the_identity_lines_are_allowed_exactly_when_identity_is_on(self):
        lines = ['+     "bot_agent": "wechat2muse/1.5.0",',
                 '+     "channel_version": "2.4.10/wechat2muse-1.5.0"',
                 '-     "channel_version": "2.4.10"',
                 '-    "identity": "absent",',
                 '+    "identity": "declared",']
        for line in lines:
            self.assertTrue(self.matches("text_sends", line), line)
            self.assertFalse(self.matches("text_sends", line, "0"), line)

    def test_odd_identity_values_are_never_allowed(self):
        # an odd pair is rendered as a list, not as the word "declared"
        self.assertFalse(self.matches("text_sends", '+    "identity": ['))
        self.assertFalse(self.matches("text_sends", '+    "identity": "odd",'))
        self.assertFalse(self.matches(
            "text_sends", '+     "channel_version": "2.4.11/wechat2muse-1.5.0"'))
        for agent in ("somebodyelse", "somebody-else", "wechat2muse2"):
            self.assertFalse(self.matches(
                "text_sends", f'+     "bot_agent": "{agent}/1.5.0",'), agent)


class NormalisationTest(unittest.TestCase):
    def test_ages_are_clock_dependent_and_collapse(self):
        n = make_norm()
        self.assertEqual(n.text("daemon heartbeat: 0s old"),
                         "daemon heartbeat: <AGE> old")
        self.assertEqual(n.text("daemon status: stopped (1s ago)"),
                         "daemon status: stopped (<AGE> ago)")
        self.assertEqual(n.text("auth: logged in (QR scanned 12m ago)"),
                         "auth: logged in (QR scanned <AGE> ago)")
        self.assertEqual(n.text("auth: logged in (QR scanned 3d ago)"),
                         "auth: logged in (QR scanned <AGE> ago)")
        self.assertEqual(n.text("WATCHDOG_OK:heartbeat 3h old"),
                         "WATCHDOG_OK:heartbeat <AGE> old")

    def test_only_ages_collapse(self):
        n = make_norm()
        for text in ("waited 5s before retrying", "5 seconds old",
                     "queue: 2 message(s) pending", "retry in 30s"):
            self.assertEqual(n.text(text), text)

    def test_the_usage_line_is_compared_without_the_commands_the_original_lacks(self):
        n = make_norm()
        usage = ("usage: ilink.py <command> [args]  (commands: qrcode login "
                 "login-pin bind poll send reply proactive typing notify "
                 "warm-typing ledger-dump daemon)")
        self.assertEqual(
            n.text(usage),
            "usage: ilink.py <command> [args]  (commands: qrcode login "
            "bind poll send proactive typing warm-typing daemon)")

    def test_usage_words_are_removed_whole_only(self):
        n = make_norm()
        usage = ("usage: ilink.py <command> [args]  (commands: reply-all "
                 "notify-me login-pins xreply send)")
        self.assertEqual(n.text(usage), usage)
        # and only on the usage line
        self.assertEqual(n.text("the reply notify login-pin words"),
                         "the reply notify login-pin words")

    def test_a_port_and_the_scratch_dirs_are_placeholders(self):
        n = make_norm()
        self.assertEqual(n.text("api: http://127.0.0.1:4321 (x)"),
                         "api: http://127.0.0.1:<PORT> (x)")
        self.assertEqual(n.text("/tmp/dif-d/session.json"),
                         "<DATA>/session.json")


class WireTest(unittest.TestCase):
    ENTRY = ("ilink/bot/sendmessage", f"Bearer {differential.TOKEN}", b"{}")
    BASE = {"content-type": "application/json",
            "authorizationtype": "ilink_bot_token",
            "authorization": "Bearer secret", "host": "127.0.0.1:1",
            "content-length": "2", "x-wechat-uin": "abc",
            "accept-encoding": "identity", "user-agent": "Python-urllib/3"}

    def headers_of(self, **extra):
        h = dict(self.BASE)
        h.update(extra)
        return make_norm().wire(self.ENTRY, h)["headers"]

    def test_no_identity_headers_and_no_connection_header(self):
        h = self.headers_of()
        self.assertEqual(h["identity"], "absent")
        self.assertEqual(h["connection"], "-")
        self.assertEqual(h["content-type"], "application/json")
        self.assertEqual(h["authorizationtype"], "ilink_bot_token")

    def test_the_declared_identity_is_summarised_not_listed(self):
        h = self.headers_of(**{"ilink-app-id": "bot",
                               "ilink-app-clientversion": "132106"})
        self.assertEqual(h["identity"], "declared")
        self.assertNotIn("ilink-app-id", h["names"])
        self.assertNotIn("ilink-app-clientversion", h["names"])

    def test_any_other_identity_value_is_reported_verbatim(self):
        for ident in ({"ilink-app-id": "bot2",
                       "ilink-app-clientversion": "132106"},
                      {"ilink-app-id": "bot",
                       "ilink-app-clientversion": "132107"},
                      {"ilink-app-id": "bot"},
                      {"ilink-app-clientversion": "132106"}):
            h = self.headers_of(**ident)
            self.assertNotIn(h["identity"], ("absent", "declared"), ident)

    def test_connection_close_is_visible(self):
        self.assertEqual(self.headers_of(connection="close")["connection"],
                         "close")

    def test_a_stray_header_shows_up_in_the_names(self):
        h = self.headers_of(**{"x-extra": "1"})
        self.assertIn("x-extra", h["names"])

    def test_the_bearer_token_is_not_copied_into_the_transcript(self):
        wire = make_norm().wire(self.ENTRY, dict(self.BASE))
        self.assertNotIn("secret", repr(wire))

    def test_the_wire_entry_without_headers_has_none(self):
        self.assertNotIn("headers", make_norm().wire(self.ENTRY))


class SnapshotScopeTest(unittest.TestCase):
    def test_the_typing_session_record_is_new_state_not_a_comparison(self):
        hit = [p for p in differential.NEW_STATE
               if p.search("typing_session.json")]
        self.assertTrue(hit)
        self.assertTrue(any(p.search("state/typing_session.json")
                            for p in differential.NEW_STATE))
        for other in ("my_typing_session.json", "typing_session.json.bak",
                      "owner.json", "session.json"):
            self.assertFalse(any(p.search(other)
                                 for p in differential.NEW_STATE), other)

    def test_feature_snapshots_are_new_state_not_a_comparison(self):
        for name in ("ilink-hook-features.json",
                     "ilink-daemon-features.json"):
            self.assertTrue(any(p.search(f"state/{name}")
                                for p in differential.NEW_STATE), name)
        for other in ("ilink-other-features.json",
                      "ilink-hook-features.json.bak",
                      "hook-features.json"):
            self.assertFalse(any(p.search(other)
                                 for p in differential.NEW_STATE), other)


if __name__ == "__main__":
    unittest.main()
