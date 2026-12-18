#!/usr/bin/env python3
"""`ilink.py reply` (release 1.5): one composed answer, several bubbles, one
process.

The command adds no way of sending — each bubble goes through cmd_send /
cmd_send_media — so what is pinned here is what `reply` itself promises:

* bubbles are parsed the documented way (separator line, media lines, JSON);
* the whole reply is validated before the first bubble leaves;
* keys follow the contract (`<id>` for one bubble, `<id>-1`, `<id>-2`, ...),
  so replaying a reply, or resuming after a failure, never duplicates;
* the queue is checked right before sending (exit 4, nothing sent);
* only an allowlisted owner can be answered;
* typing is stopped at the end, never at the cost of the reply;
* the claim on the batch is renewed while it works.

Everything runs against the fake API of tests/bridge_env.py.

    python3 -m unittest discover -s tests -v
"""
import io
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bridge_env import BridgeCase, ilink  # noqa: E402


class Parsing(unittest.TestCase):
    def test_separator_line_ends_a_bubble(self):
        raw = "one\n<<<bubble>>>\ntwo\nlines\n  <<<bubble>>>  \n\n\nthree\n"
        self.assertEqual(ilink._parse_reply_text(raw),
                         [("text", "one"), ("text", "two\nlines"), ("text", "three")])

    def test_blank_bubbles_are_dropped(self):
        raw = "<<<bubble>>>\n\n<<<bubble>>>\nhello\n<<<bubble>>>\n   \n"
        self.assertEqual(ilink._parse_reply_text(raw), [("text", "hello")])
        self.assertEqual(ilink._parse_reply_text(""), [])
        self.assertEqual(ilink._parse_reply_text("\n\n  \n"), [])

    def test_a_markdown_rule_is_not_a_separator(self):
        raw = "above\n---\nbelow\n***\nend"
        self.assertEqual(ilink._parse_reply_text(raw), [("text", raw)])

    def test_separator_must_stand_alone(self):
        raw = "use <<<bubble>>> to split"
        self.assertEqual(ilink._parse_reply_text(raw), [("text", raw)])

    def test_media_lines_split_the_text(self):
        raw = "before\n<<<image:/tmp/a b.png>>>\nafter\n<<<file:/x/y.pdf>>>\n<<<video:/v.mp4>>>"
        self.assertEqual(ilink._parse_reply_text(raw), [
            ("text", "before"), ("image", "/tmp/a b.png"), ("text", "after"),
            ("file", "/x/y.pdf"), ("video", "/v.mp4")])

    def test_media_directive_must_stand_alone(self):
        for raw in ("see <<<image:/x.png>>> here",       # text before
                    "<<<image:/x.png>>> as a caption",   # text after
                    "<<<audio:/x.wav>>>"):               # not a kind we send
            with self.subTest(raw=raw):
                self.assertEqual(ilink._parse_reply_text(raw), [("text", raw)])

    def test_media_directive_tolerates_blanks_around_it(self):
        self.assertEqual(ilink._parse_reply_text("  <<<image:/x.png>>>  \t"),
                         [("image", "/x.png")])
        self.assertEqual(ilink._parse_reply_text("<<<file: /x y.pdf >>>"),
                         [("file", "/x y.pdf")])

    def test_crlf_and_indentation(self):
        raw = "a\r\n<<<bubble>>>\r\n  indented\r\n    more\r\n"
        self.assertEqual(ilink._parse_reply_text(raw),
                         [("text", "a"), ("text", "  indented\n    more")])

    def test_json_mode(self):
        raw = json.dumps(["a", {"text": "b"}, {"image": "/x.png"}, "  ", {"file": " /f "}])
        self.assertEqual(ilink._parse_reply_json(raw),
                         [("text", "a"), ("text", "b"), ("image", "/x.png"), ("file", "/f")])

    def test_json_mode_rejects_the_rest(self):
        for bad in ('{"a": 1}', "[1]", '[{"text": 1}]', '[{"a": "b"}]',
                    '[{"text": "a", "image": "b"}]', '[{"image": " "}]',
                    "not json", "", "null", '["a", null]'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ilink._parse_reply_json(bad)


class ReplyCase(BridgeCase):
    def reply(self, *argv, stdin=""):
        old = sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            rc, out, _ = self.run_cmd(ilink.main, ["ilink.py", "reply", *argv])
        finally:
            sys.stdin = old
        return rc, out

    def to_owner(self, *argv, stdin=""):
        return self.reply(self.OWNER, *argv, stdin=stdin)

    def sends(self):
        return self.calls_to("/sendmessage")

    def texts(self):
        return [c.body["msg"]["item_list"][0]["text_item"]["text"] for c in self.sends()]

    def ledger(self):
        rc, out, _ = self.run_cmd(ilink.cmd_ledger_dump)
        self.assertEqual(rc, 0)
        return json.loads(out)

    def land(self, name, payload):
        path = self.state_path(name)
        with open(path, "w", encoding="utf-8") as f:
            if isinstance(payload, str):
                f.write(payload)
            else:
                json.dump(payload, f)
        return path

    def typing_statuses(self):
        return [c.body["status"] for c in self.calls_to("/sendtyping")]


class Delivery(ReplyCase):
    def test_one_bubble(self):
        rc, out = self.to_owner("--key", "M1", stdin="hello\nworld\n")
        self.assertEqual(rc, 0, out)
        self.assertIn("REPLY_BUBBLE:1/1:SEND_OK", out)
        self.assertIn("REPLY_OK:1", out)
        self.assertEqual(self.texts(), ["hello\nworld"])
        msg = self.sends()[0].body["msg"]
        self.assertEqual((msg["to_user_id"], msg["context_token"]), (self.OWNER, self.CTX))
        self.assertEqual(list(self.ledger()), ["M1"])
        self.assertEqual(self.typing_statuses(), [2])

    def test_several_bubbles_in_order_with_suffixed_keys(self):
        rc, out = self.to_owner("--key", "M2",
                                stdin="a\n<<<bubble>>>\nb\n<<<bubble>>>\nc\n")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.texts(), ["a", "b", "c"])
        for i in (1, 2, 3):
            self.assertIn(f"REPLY_BUBBLE:{i}/3:SEND_OK", out)
        self.assertEqual(sorted(self.ledger()), ["M2-1", "M2-2", "M2-3"])
        ids = [c.body["msg"]["client_id"] for c in self.sends()]
        self.assertEqual(len(set(ids)), 3)
        # typing stops only after the last bubble has gone
        last_send = max(i for i, c in enumerate(self.calls) if c.endpoint.endswith("/sendmessage"))
        first_typing = min(i for i, c in enumerate(self.calls)
                           if c.endpoint.endswith(("/getconfig", "/sendtyping")))
        self.assertGreater(first_typing, last_send)

    def test_positional_bubbles(self):
        rc, out = self.to_owner("--key", "M3", "one", "two")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.texts(), ["one", "two"])
        self.assertEqual(sorted(self.ledger()), ["M3-1", "M3-2"])

    def test_positional_text_may_carry_separators(self):
        rc, out = self.to_owner("--key", "M3b", "x\n<<<bubble>>>\ny")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.texts(), ["x", "y"])

    def test_json_on_stdin(self):
        rc, out = self.to_owner("--key", "M4", "--json",
                                stdin=json.dumps(["first", {"text": "second"}]))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.texts(), ["first", "second"])

    def test_replaying_a_finished_reply_sends_nothing(self):
        text = "a\n<<<bubble>>>\nb\n<<<bubble>>>\nc"
        self.assertEqual(self.to_owner("--key", "M5", stdin=text)[0], 0)
        before = len(self.sends())
        rc, out = self.to_owner("--key", "M5", stdin=text)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.sends()), before)
        for i in (1, 2, 3):
            self.assertIn(f"REPLY_BUBBLE:{i}/3:SEND_ALREADY_SENT", out)
        self.assertIn("REPLY_OK:3", out)

    def test_a_failed_bubble_stops_the_reply_and_a_retry_resumes_it(self):
        text = "a\n<<<bubble>>>\nb\n<<<bubble>>>\nc"
        self.script = [{"code": 0, "message_id": "m-1"},
                       {"code": 5, "errmsg": "boom"}]
        rc, out = self.to_owner("--key", "M6", stdin=text)
        self.assertEqual(rc, 1, out)
        self.assertIn("REPLY_BUBBLE:1/3:SEND_OK", out)
        self.assertIn("REPLY_BUBBLE:2/3:SEND_FAILED", out)
        self.assertIn("REPLY_FAILED:2/3", out)
        self.assertNotIn("REPLY_OK", out)
        self.assertEqual(len(self.sends()), 2, "bubble 3 must not be attempted")
        self.assertEqual(self.typing_statuses(), [], "typing is left to the retry")
        failed_client_id = self.sends()[1].body["msg"]["client_id"]

        rc, out = self.to_owner("--key", "M6", stdin=text)
        self.assertEqual(rc, 0, out)
        self.assertIn("REPLY_BUBBLE:1/3:SEND_ALREADY_SENT", out)
        self.assertIn("REPLY_BUBBLE:2/3:SEND_OK", out)
        self.assertIn("REPLY_BUBBLE:3/3:SEND_OK", out)
        self.assertEqual(len(self.sends()), 4)
        self.assertEqual(self.sends()[2].body["msg"]["client_id"], failed_client_id,
                         "the retry of a failed bubble reuses its client_id")

    def test_expired_token_stops_the_reply(self):
        self.script = [{"code": -14, "errmsg": "session expired"}]
        rc, out = self.to_owner("--key", "M7", stdin="a\n<<<bubble>>>\nb")
        self.assertIn(rc, (2, 3))
        self.assertTrue("TOKEN_EXPIRED" in out or "TOKEN_STALE" in out, out)
        self.assertIn("REPLY_FAILED:1/2", out)
        self.assertEqual(len(self.sends()), 1)

    def test_same_key_with_other_text_is_refused(self):
        self.assertEqual(self.to_owner("--key", "M8", stdin="first draft")[0], 0)
        rc, out = self.to_owner("--key", "M8", stdin="something else entirely")
        self.assertEqual(rc, 1)
        self.assertIn("KEY_BINDING_MISMATCH", out)
        self.assertEqual(len(self.sends()), 1)


class Validation(ReplyCase):
    def test_nothing_to_send(self):
        for stdin in ("", "\n  \n", "<<<bubble>>>\n<<<bubble>>>"):
            rc, out = self.to_owner("--key", "V1", stdin=stdin)
            self.assertEqual(rc, 1, stdin)
            self.assertIn("REPLY_EMPTY", out)
        self.assertEqual(self.sends(), [])

    def test_a_bad_bubble_refuses_the_whole_reply(self):
        for last in ("--oops", "bad \udcff byte"):
            self.calls.clear()
            rc, out = self.to_owner("--key", "V2",
                                    stdin=f"fine\n<<<bubble>>>\nalso fine\n<<<bubble>>>\n{last}")
            self.assertEqual(rc, 1, last)
            self.assertRegex(out, r"REPLY_REFUSED:SEND_TEXT_\w+:3/3")
            self.assertEqual(self.sends(), [], "no bubble may leave before validation passes")
        self.assertEqual(self.ledger(), {})

    def test_too_many_bubbles(self):
        stdin = "\n<<<bubble>>>\n".join(str(i) for i in range(ilink.REPLY_MAX_BUBBLES + 1))
        rc, out = self.to_owner("--key", "V3", stdin=stdin)
        self.assertEqual(rc, 2)
        self.assertIn("REPLY_TOO_MANY", out)
        self.assertEqual(self.sends(), [])
        ok = "\n<<<bubble>>>\n".join(str(i) for i in range(ilink.REPLY_MAX_BUBBLES))
        self.assertEqual(self.to_owner("--key", "V3b", stdin=ok)[0], 0)

    def test_bad_json(self):
        rc, out = self.to_owner("--key", "V4", "--json", stdin='{"not": "a list"}')
        self.assertEqual(rc, 2)
        self.assertIn("REPLY_BAD_INPUT", out)
        rc, out = self.to_owner("--key", "V4", "--json", "text", stdin="")
        self.assertEqual(rc, 2)
        self.assertIn("--json reads the bubbles from stdin", out)
        self.assertEqual(self.sends(), [])

    def test_missing_media_file_is_caught_before_anything_is_sent(self):
        rc, out = self.to_owner("--key", "V5",
                                stdin="hello\n<<<image:/no/such/pic.png>>>\nbye")
        self.assertEqual(rc, 1)
        self.assertIn("REPLY_MEDIA_MISSING:2/3:pic.png", out)
        self.assertEqual(self.sends(), [])

    def test_media_bubbles_go_through_cmd_send_media(self):
        pic = self.path("pic.png")
        with open(pic, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")
        doc = self.path("note.pdf")
        with open(doc, "wb") as f:
            f.write(b"%PDF-1.4")
        seen = []

        def fake_media(to, ctx, path, media_type, playtime_ms=0, key=None):
            seen.append((to, ctx, path, media_type, key))
            print("SEND_OK")
            return 0
        with mock.patch.object(ilink, "cmd_send_media", fake_media):
            rc, out = self.to_owner(
                "--key", "V6",
                stdin=f"look\n<<<image:{pic}>>>\n<<<file:{doc}>>>\nnice?")
        self.assertEqual(rc, 0, out)
        self.assertEqual(seen, [(self.OWNER, self.CTX, pic, 2, "V6-2"),
                                (self.OWNER, self.CTX, doc, 4, "V6-3")])
        self.assertEqual(self.texts(), ["look", "nice?"])
        self.assertEqual(sorted(self.ledger()), ["V6-1", "V6-4"])
        self.assertIn("REPLY_OK:4", out)

    def test_a_failing_media_bubble_stops_the_reply(self):
        pic = self.path("pic.png")
        with open(pic, "wb") as f:
            f.write(b"x")

        def failing_media(*a, **k):
            print("MEDIA_NOT_IMAGE:pic.png is not a recognised image")
            print("a second line of detail")
            return 1
        with mock.patch.object(ilink, "cmd_send_media", failing_media):
            rc, out = self.to_owner("--key", "V7",
                                    stdin=f"look\n<<<image:{pic}>>>\nnice?")
        self.assertEqual(rc, 1)
        self.assertIn("REPLY_BUBBLE:2/3:MEDIA_NOT_IMAGE", out)
        self.assertIn("a second line of detail", out)
        self.assertIn("REPLY_FAILED:2/3", out)
        self.assertEqual(self.texts(), ["look"])

    def test_a_zero_exit_without_a_delivery_marker_is_not_a_delivery(self):
        # exit 0 alone proves nothing: only SEND_OK / SEND_ALREADY_SENT do
        def odd_send(*a, **k):
            print("SOMETHING_ELSE")
            return 0
        with mock.patch.object(ilink, "cmd_send", odd_send):
            rc, out = self.to_owner("--key", "V9", "hello")
        self.assertEqual(rc, 1)
        self.assertIn("REPLY_BUBBLE:1/1:SOMETHING_ELSE", out)
        self.assertIn("REPLY_FAILED:1/1", out)
        self.assertNotIn("REPLY_OK", out)


class QueueGuard(ReplyCase):
    def test_waiting_messages_stop_the_reply(self):
        self.land("ilink-pending.json", {"msgs": [{"message_id": "n1"}, {"message_id": "n2"}]})
        rc, out = self.to_owner("--key", "G1", stdin="the answer")
        self.assertEqual(rc, 4)
        self.assertIn("REPLY_STALE:2", out)
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.ledger(), {}, "a refused reply leaves no intent behind")

    def test_no_guard_sends_anyway(self):
        self.land("ilink-pending.json", {"msgs": [{"message_id": "n1"}]})
        rc, out = self.to_owner("--key", "G2", "--no-guard", stdin="the answer")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.texts(), ["the answer"])

    def test_an_empty_or_missing_queue_does_not_block(self):
        self.assertEqual(self.to_owner("--key", "G3", stdin="x")[0], 0)
        self.land("ilink-pending.json", {"msgs": []})
        self.assertEqual(self.to_owner("--key", "G4", stdin="y")[0], 0)
        self.land("ilink-pending.json", "")
        self.assertEqual(self.to_owner("--key", "G5", stdin="z")[0], 0)

    def test_an_unreadable_queue_does_not_block_and_is_left_alone(self):
        path = self.land("ilink-pending.json", "{not json")
        rc, out = self.to_owner("--key", "G6", stdin="x")
        self.assertEqual(rc, 0, out)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")
        self.assertEqual([n for n in os.listdir(self.state) if "corrupt" in n], [],
                         "a send must not quarantine the hook's queue")
        self.assertEqual(ilink._pending_msgs_readonly(self.state), None)

    def test_pending_count(self):
        self.assertEqual(ilink._pending_msgs_readonly(self.state), 0)
        self.land("ilink-pending.json", {"msgs": [1, 2, 3]})
        self.assertEqual(ilink._pending_msgs_readonly(self.state), 3)
        self.land("ilink-pending.json", {"msgs": "no"})
        self.assertIsNone(ilink._pending_msgs_readonly(self.state))
        self.land("ilink-pending.json", [1])
        self.assertIsNone(ilink._pending_msgs_readonly(self.state))

    def test_the_claim_on_the_batch_is_renewed(self):
        proc = self.land("ilink-processing.json", {"msgs": [{"message_id": "p1"}]})
        old = time.time() - 3600
        os.utime(proc, (old, old))
        rc, out = self.to_owner("--key", "G7", stdin="a\n<<<bubble>>>\nb")
        self.assertEqual(rc, 0, out)
        self.assertGreater(os.stat(proc).st_mtime, time.time() - 120)

    def test_no_processing_file_is_fine(self):
        self.assertFalse(os.path.exists(self.state_path("ilink-processing.json")))
        self.assertEqual(self.to_owner("--key", "G8", stdin="x")[0], 0)


class Recipient(ReplyCase):
    def test_only_an_owner_is_answered(self):
        rc, out = self.reply("stranger@im.wechat", "--key", "R1", stdin="hi")
        self.assertEqual(rc, 1)
        self.assertIn("REPLY_NOT_OWNER", out)
        self.assertEqual(self.sends(), [])

    def test_unbound_bridge_answers_nobody(self):
        os.remove(self.path("owner.json"))
        rc, out = self.to_owner("--key", "R2", stdin="hi")
        self.assertEqual(rc, 1)
        self.assertIn("REPLY_NOT_OWNER", out)

    def test_a_damaged_allowlist_fails_closed(self):
        with open(self.path("owner.json"), "w") as f:
            f.write("{broken")
        rc, out = self.to_owner("--key", "R3", stdin="hi")
        self.assertEqual(rc, 1)
        self.assertIn("OWNER_CONFIG_ERROR", out)
        self.assertEqual(self.sends(), [])

    def test_every_account_of_the_owner_works(self):
        second = "owner-2@im.wechat"
        self.write_json("owner.json", {"owner_id": self.OWNER,
                                       "owner_ids": [self.OWNER, second]})
        self.write_json("contacts.json", {second: {"context_token": "ctx-2"}})
        rc, out = self.reply(second, "--key", "R4", stdin="hi")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.sends()[0].body["msg"]["context_token"], "ctx-2")

    def test_no_session_no_reply(self):
        self.write_json("session.json", {})
        rc, out = self.to_owner("--key", "R5", stdin="hi")
        self.assertEqual(rc, 1)
        self.assertIn("NO_TOKEN", out)


class Context(ReplyCase):
    def test_the_cached_token_is_used_and_an_explicit_one_wins(self):
        self.to_owner("--key", "C1", stdin="x")
        self.assertEqual(self.sends()[0].body["msg"]["context_token"], self.CTX)
        self.to_owner("--key", "C2", "--ctx", "explicit-ctx", stdin="y")
        self.assertEqual(self.sends()[1].body["msg"]["context_token"], "explicit-ctx")

    def test_without_any_token_nothing_is_sent_or_recorded(self):
        self.write_json("contacts.json", {})
        rc, out = self.to_owner("--key", "C3", stdin="x")
        self.assertEqual(rc, 1)
        self.assertIn("NO_CONTEXT_TOKEN", out)
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.ledger(), {})


class Typing(ReplyCase):
    def test_no_typing_stop_flag(self):
        rc, out = self.to_owner("--key", "T1", "--no-typing-stop", stdin="x")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.calls_to("/sendtyping"), [])
        self.assertEqual(self.calls_to("/getconfig"), [])

    def test_a_typing_failure_never_fails_the_reply(self):
        def respond(call):
            if call.endpoint.endswith(("/getconfig", "/sendtyping")):
                raise OSError("typing endpoint down")
            return BridgeCase.respond(self, call)
        self.respond = respond
        rc, out = self.to_owner("--key", "T2", stdin="x")
        self.assertEqual(rc, 0, out)
        self.assertIn("REPLY_OK:1", out)
        self.assertEqual(self.texts(), ["x"])


class CommandLine(ReplyCase):
    def run_argv(self, *argv):
        rc, out, err = self.run_cmd(ilink.main, ["ilink.py", *argv])
        return rc, out, err

    def test_usage_errors(self):
        cases = [("reply",), ("reply", self.OWNER), ("reply", "--key", "K"),
                 ("reply", self.OWNER, "--key"), ("reply", self.OWNER, "--key", "K", "--ctx"),
                 ("reply", self.OWNER, "--key", "K", "--bogus", "text")]
        for argv in cases:
            with self.subTest(argv=argv):
                rc, out, err = self.run_argv(*argv)
                self.assertEqual(rc, 2)
                self.assertIn("usage: ilink.py reply", err)
        self.assertEqual(self.calls, [])

    def test_option_order_is_free(self):
        rc, out, _ = self.run_argv("reply", "--key", "O1", self.OWNER, "--no-typing-stop", "hello")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.texts(), ["hello"])

    def test_text_starting_with_dashes_goes_through_stdin(self):
        rc, out = self.to_owner("--key", "O2", stdin="--help is a flag\n")
        self.assertEqual(rc, 1)
        self.assertIn("SEND_TEXT_LOOKS_LIKE_FLAG", out)
        self.assertEqual(self.sends(), [])

    def test_a_lone_dash_reads_stdin(self):
        rc, out = self.to_owner("--key", "O3", "-", stdin="from stdin")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.texts(), ["from stdin"])

    def test_listed_in_the_unknown_command_usage(self):
        rc, _, err = self.run_argv("no-such-command")
        self.assertEqual(rc, 2)
        for name in ("reply", "login-pin"):
            self.assertIn(name, err)


if __name__ == "__main__":
    unittest.main()
