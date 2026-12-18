"""Instant commands: /ping /echo /status /help answered by the bridge itself.

The feature is opt-in (ILINK_INSTANT_COMMANDS=1) and changes what the worker
sees, so the tests care as much about what must NOT happen as about what does:
off means byte-for-byte the old behaviour, and every way an answer can fail
leaves the message on its normal way to the worker.
"""

import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bridge_env import BridgeCase, ilink  # noqa: E402


def tidy(text, **item):
    """A message dict as _poll_round sees it after _tidy_msg."""
    entry = {"type": 1, "text_item": {"text": text}}
    entry.update(item)
    return ilink._tidy_msg({"message_id": "m", "message_type": 1,
                            "from_user_id": "o", "item_list": [entry]})


class Parsing(unittest.TestCase):
    def cmd(self, text, **item):
        return ilink._instant_command(tidy(text, **item))

    def test_the_four_commands(self):
        for text, want in (("/ping", ("ping", "")), (" /PING ", ("ping", "")),
                           ("／ping", ("ping", "")), ("/Ping\n", ("ping", "")),
                           ("/status", ("status", "")), ("/help", ("help", "")),
                           ("/echo hi", ("echo", "hi")),
                           ("/echo   spaced  out  ", ("echo", "spaced  out")),
                           ("/echo\u3000全角空格", ("echo", "全角空格")),
                           ("/echo line one\nline two", ("echo", "line one\nline two")),
                           ("/echo", ("echo", ""))):
            with self.subTest(text=text):
                self.assertEqual(self.cmd(text), want)

    def test_only_exact_commands_count(self):
        for text in ("ping", "/pingpong", "/unknown", "//ping", "/", "/ 1", "",
                     "  ", "hello /ping", "/status of project X?", "/help me",
                     "/ping please", "/ping\nsecond line", "/echo" + " x" * 1100):
            with self.subTest(text=text[:40]):
                self.assertIsNone(self.cmd(text))

    def test_the_echo_length_limit_is_inclusive(self):
        self.assertEqual(self.cmd("/echo " + "x" * ilink.INSTANT_ECHO_MAX_CHARS)[0], "echo")
        self.assertIsNone(self.cmd("/echo " + "x" * (ilink.INSTANT_ECHO_MAX_CHARS + 1)))

    def test_other_shapes_are_not_commands(self):
        base = {"message_id": "m", "message_type": 1, "from_user_id": "o"}
        text = {"type": 1, "text_item": {"text": "/ping"}}
        for name, msg in (
                ("two items", dict(base, item_list=[text, text])),
                ("no items", dict(base, item_list=[])),
                ("no list", dict(base)),
                ("a voice transcript", dict(base, item_list=[
                    {"type": 3, "voice_item": {"text": "/ping"}}])),
                ("a file named like one", dict(base, item_list=[
                    {"type": 4, "file_item": {"file_name": "/ping"}}])),
                ("a quote", dict(base, item_list=[dict(text, ref_msg={
                    "title": "x", "message_item": {"msg_id": "1"}})])),
                ("no text item", dict(base, item_list=[{"type": 1}])),
                ("null text", dict(base, item_list=[
                    {"type": 1, "text_item": {"text": None}}])),
                ("type as text", dict(base, item_list=[
                    {"type": "1", "text_item": {"text": "/ping"}}]))):
            with self.subTest(name):
                self.assertIsNone(ilink._instant_command(ilink._tidy_msg(msg)))

    def test_the_switch(self):
        with mock.patch.dict(os.environ):      # restored on exit
            os.environ.pop("ILINK_INSTANT_COMMANDS", None)
            self.assertFalse(ilink._instant_commands_enabled())
            for value in ("1", "true", "YES", "On", " 1 "):
                with self.subTest(value=value):
                    os.environ["ILINK_INSTANT_COMMANDS"] = value
                    self.assertTrue(ilink._instant_commands_enabled())
            for value in ("", "0", "off", "false", "no", "2", "enabled", "y"):
                with self.subTest(value=value):
                    os.environ["ILINK_INSTANT_COMMANDS"] = value
                    self.assertFalse(ilink._instant_commands_enabled())


class InstantCase(BridgeCase):
    def setUp(self):
        super().setUp()
        os.environ["ILINK_INSTANT_COMMANDS"] = "1"

    # -- helpers -------------------------------------------------------------
    def msg(self, mid, text, **extra):
        return self.text_msg(mid, text, **extra)

    def poll(self, *msgs, buf="B1", then=()):
        """One poll round that serves `msgs`; `then` are the responses to the
        calls that follow it (the replies the bridge sends)."""
        self.script[:] = [{"code": 0, "msgs": list(msgs), "get_updates_buf": buf},
                          *then]
        (status, payload), _out, err = self.run_cmd(ilink._poll_round)
        self.err = err
        return status, payload

    def replies(self):
        return [c.body["msg"]["item_list"][0]["text_item"]["text"]
                for c in self.calls_to("/sendmessage")]

    def queued(self, payload):
        return [m["message_id"] for m in payload["msgs"]]

    def ledger(self):
        rc, out, _ = self.run_cmd(ilink.cmd_ledger_dump)
        return json.loads(out)


class Switch(InstantCase):
    def test_off_the_command_goes_to_the_worker_like_any_message(self):
        for value in (None, "", "0", "off"):
            with self.subTest(value=value):
                self.calls[:] = []
                if value is None:
                    os.environ.pop("ILINK_INSTANT_COMMANDS", None)
                else:
                    os.environ["ILINK_INSTANT_COMMANDS"] = value
                ilink.save_seen([])
                status, payload = self.poll(self.msg("m1", "/ping"))
                self.assertEqual(status, "ok")
                self.assertEqual(self.queued(payload), ["m1"])
                self.assertEqual(payload["msgs"][0]["text"], "/ping")
                self.assertNotIn("instant", payload)
                self.assertEqual(self.calls_to("/sendmessage"), [])

    def test_off_the_payload_has_exactly_the_old_shape(self):
        os.environ.pop("ILINK_INSTANT_COMMANDS", None)
        _status, payload = self.poll(self.msg("m1", "hello"))
        self.assertEqual(sorted(payload), ["commit", "filtered", "msgs"])


class Answering(InstantCase):
    def test_ping_is_answered_and_not_queued(self):
        status, payload = self.poll(self.msg("m1", "/ping", context_token="ctx-fresh"))
        self.assertEqual(status, "ok")
        self.assertEqual(payload["msgs"], [])
        self.assertEqual(payload["instant"], 1)
        self.assertEqual(payload["commit"], {"cursor": "B1", "ids": ["m1"]})
        [call] = self.calls_to("/sendmessage")
        sent = call.body["msg"]
        self.assertEqual(sent["to_user_id"], self.OWNER)
        self.assertEqual(sent["context_token"], "ctx-fresh")   # the message's own
        self.assertTrue(sent["item_list"][0]["text_item"]["text"].startswith("pong"))
        self.assertTrue(sent["client_id"].startswith("muse-wechat-"))

    def test_the_reply_is_keyless_and_leaves_no_ledger_entry(self):
        self.poll(self.msg("m1", "/ping"))
        self.assertEqual(self.ledger(), {})

    def test_the_id_is_recorded_as_seen_before_any_commit(self):
        self.poll(self.msg("m1", "/ping"))
        self.assertIn("m1", ilink.load_seen())

    def test_the_owner_contact_is_still_refreshed(self):
        self.poll(self.msg("m1", "/ping", context_token="ctx-new"))
        self.assertEqual(self.read_json("contacts.json")[self.OWNER]["context_token"],
                         "ctx-new")

    def test_a_mixed_batch_queues_only_what_is_for_muse(self):
        status, payload = self.poll(self.msg("m1", "/ping"), self.msg("m2", "write the report"),
                                    self.msg("m3", "/help"))
        self.assertEqual(self.queued(payload), ["m2"])
        self.assertEqual(payload["instant"], 2)
        self.assertEqual(payload["commit"]["ids"], ["m1", "m2", "m3"])
        texts = self.replies()
        self.assertEqual(len(texts), 2)
        self.assertTrue(texts[0].startswith("pong"))
        self.assertIn("/echo", texts[1])

    def test_echo(self):
        self.poll(self.msg("m1", "/echo hello 世界"))
        self.assertEqual(self.replies(), ["hello 世界"])

    def test_echo_without_text_says_how_to_use_it(self):
        self.poll(self.msg("m1", "/echo"))
        self.assertEqual(self.replies(), ["用法：/echo 要回显的文字"])

    def test_the_commands_are_case_insensitive_and_accept_a_fullwidth_slash(self):
        status, payload = self.poll(self.msg("m1", "/PING"), self.msg("m2", "／Status"))
        self.assertEqual(payload["msgs"], [])
        self.assertEqual(len(self.replies()), 2)

    def test_help_lists_every_command(self):
        self.poll(self.msg("m1", "/help"))
        [text] = self.replies()
        for name in ilink._INSTANT_COMMANDS:
            self.assertIn("/" + name, text)

    def test_an_unknown_command_and_a_command_with_words_go_to_the_worker(self):
        status, payload = self.poll(self.msg("m1", "/deploy now"), self.msg("m2", "/status of X?"),
                                    self.msg("m3", "/ping"))
        self.assertEqual(self.queued(payload), ["m1", "m2"])
        self.assertEqual(len(self.replies()), 1)

    def test_the_per_round_cap(self):
        ids = [f"m{i}" for i in range(7)]
        status, payload = self.poll(*[self.msg(i, "/ping") for i in ids])
        self.assertEqual(payload["instant"], ilink.INSTANT_MAX_PER_ROUND)
        self.assertEqual(len(self.replies()), ilink.INSTANT_MAX_PER_ROUND)
        # the rest are not lost: they go to the worker as ordinary messages
        self.assertEqual(self.queued(payload), ids[ilink.INSTANT_MAX_PER_ROUND:])
        self.assertEqual(payload["commit"]["ids"], ids)

    def test_a_stranger_gets_no_answer(self):
        status, payload = self.poll(self.msg("m1", "/ping", sender="stranger@im.wechat"))
        self.assertEqual(payload["msgs"], [])
        self.assertEqual(payload["filtered"]["dropped"], 1)
        self.assertNotIn("instant", payload)
        self.assertEqual(self.calls_to("/sendmessage"), [])
        self.assertNotIn("m1", ilink.load_seen())     # recorded at commit, as ever

    def test_a_second_owner_account_is_answered(self):
        other = "owner-2@im.wechat"
        self.write_json("owner.json", {"owner_id": self.OWNER,
                                       "owner_ids": [self.OWNER, other]})
        self.poll(self.msg("m1", "/ping", sender=other))
        [call] = self.calls_to("/sendmessage")
        self.assertEqual(call.body["msg"]["to_user_id"], other)

    def test_media_and_quotes_are_never_commands(self):
        quote = self.msg("m2", "/ping")
        quote["item_list"][0]["ref_msg"] = {"title": "t", "message_item": {"msg_id": "z"}}
        image = {"message_id": "m1", "message_type": 1, "from_user_id": self.OWNER,
                 "context_token": "ctx-1",
                 "item_list": [{"type": 2, "image_item": {}}]}
        status, payload = self.poll(image, quote)
        self.assertEqual(self.queued(payload), ["m1", "m2"])
        self.assertEqual(self.calls_to("/sendmessage"), [])

    def test_a_message_without_an_id_or_a_context_token_goes_to_the_worker(self):
        no_id = self.msg("x", "/ping")
        del no_id["message_id"]
        no_ctx = self.msg("m2", "/ping")
        del no_ctx["context_token"]
        status, payload = self.poll(no_id, no_ctx)
        self.assertEqual(len(payload["msgs"]), 2)
        self.assertEqual(self.calls_to("/sendmessage"), [])


class WhenAnAnswerFails(InstantCase):
    def test_a_refused_send_leaves_the_message_for_the_worker(self):
        status, payload = self.poll(self.msg("m1", "/ping"),
                                    then=[{"code": 5, "msg": "server says no"}])
        self.assertEqual(self.queued(payload), ["m1"])
        self.assertNotIn("instant", payload)
        self.assertNotIn("m1", ilink.load_seen())
        self.assertIn("INSTANT_REPLY_FAILED:SEND_FAILED", self.err)

    def test_a_network_error_leaves_the_message_for_the_worker(self):
        with mock.patch.object(ilink.time, "sleep", lambda s: None):
            status, payload = self.poll(self.msg("m1", "/ping"),
                                        then=[OSError("down"), OSError("down")])
        self.assertEqual(self.queued(payload), ["m1"])
        self.assertNotIn("m1", ilink.load_seen())
        self.assertIn("INSTANT_REPLY_FAILED:SEND_ERROR", self.err)

    def test_an_expired_token_leaves_the_message_for_the_worker(self):
        status, payload = self.poll(self.msg("m1", "/ping"),
                                    then=[{"code": -14, "msg": "expired"}])
        self.assertEqual(status, "ok")
        self.assertEqual(self.queued(payload), ["m1"])

    def test_a_zero_exit_without_the_delivery_marker_is_not_an_answer(self):
        def odd_send(*a, **k):
            print("SOMETHING_ELSE")
            return 0
        with mock.patch.object(ilink, "cmd_send", odd_send):
            status, payload = self.poll(self.msg("m1", "/ping"))
        self.assertEqual(self.queued(payload), ["m1"])
        self.assertNotIn("m1", ilink.load_seen())
        self.assertIn("INSTANT_REPLY_FAILED:SOMETHING_ELSE", self.err)

    def test_a_failure_does_not_stop_the_next_command(self):
        status, payload = self.poll(self.msg("m1", "/ping"), self.msg("m2", "/help"),
                                    then=[{"code": 5, "msg": "no"}])
        self.assertEqual(self.queued(payload), ["m1"])
        self.assertEqual(payload["instant"], 1)

    def test_a_reply_the_guard_refuses_is_not_sent(self):
        status, payload = self.poll(self.msg("m1", "/echo --force"))
        self.assertEqual(self.queued(payload), ["m1"])
        self.assertEqual(self.calls_to("/sendmessage"), [])
        # turned away before the send path was even entered: not a "refused" send
        self.assertFalse(os.path.exists(ilink.SEND_AUDIT_FILE))

    def test_a_builder_that_raises_costs_nothing(self):
        with mock.patch.dict(ilink._INSTANT_COMMANDS,
                             {"ping": lambda m, a: 1 / 0}):
            status, payload = self.poll(self.msg("m1", "/ping"))
        self.assertEqual(self.queued(payload), ["m1"])
        self.assertIn("INSTANT_REPLY_FAILED:ZeroDivisionError", self.err)

    def test_not_being_able_to_record_the_id_changes_nothing_else(self):
        with mock.patch.object(ilink, "mark_seen", return_value=False):
            status, payload = self.poll(self.msg("m1", "/ping"))
        self.assertEqual(payload["msgs"], [])
        self.assertEqual(payload["instant"], 1)


class OnlyOnce(InstantCase):
    def test_a_refetched_message_is_not_answered_again(self):
        # the process died after the reply but before the cursor commit
        self.poll(self.msg("m1", "/ping"))
        status, payload = self.poll(self.msg("m1", "/ping"))
        self.assertEqual(payload["msgs"], [])
        self.assertNotIn("instant", payload)
        self.assertEqual(payload["commit"]["ids"], [])
        self.assertEqual(len(self.replies()), 1)

    def test_a_refetched_message_whose_answer_failed_is_tried_again(self):
        status, payload = self.poll(self.msg("m1", "/ping"), then=[{"code": 5, "msg": "no"}])
        self.assertEqual(self.queued(payload), ["m1"])     # went to the worker
        # the batch was never committed: the server hands it out again
        status, payload = self.poll(self.msg("m1", "/ping"))
        self.assertEqual(payload["msgs"], [])
        self.assertEqual(payload["instant"], 1)

    def test_committing_afterwards_is_harmless(self):
        status, payload = self.poll(self.msg("m1", "/ping"))
        ok, message = ilink._commit_payload(payload["commit"])
        self.assertEqual((ok, message), (True, "COMMIT_OK"))
        self.assertEqual(self.read_json("session.json")["cursor"], "B1")
        self.assertEqual(ilink.load_seen().count("m1"), 1)


class Latency(InstantCase):
    def lag_line(self, **extra):
        self.calls[:] = []
        self.poll(self.msg("m1", "/ping", **extra))
        [text] = self.replies()
        ilink.save_seen([])
        return text

    def test_a_credible_timestamp_is_reported(self):
        text = self.lag_line(create_time_ms=int(time.time() * 1000) - 250)
        self.assertEqual(text.splitlines()[0], "pong ✅")
        self.assertRegex(text, r"⏱ 消息送达约 \d+ ms")

    def test_echo_carries_it_too(self):
        self.poll(self.msg("m1", "/echo hi", create_time_ms=int(time.time() * 1000) - 80))
        [text] = self.replies()
        self.assertTrue(text.startswith("hi\n\n⏱ 消息送达约 "), text)

    def test_a_timestamp_that_cannot_be_right_is_left_out(self):
        now = int(time.time() * 1000)
        for stamp in (None, "", "soon", now + 60_000, now - 3_600_000, -5, True,
                      float("nan"), [1], {"a": 1}):
            with self.subTest(stamp=stamp):
                text = self.lag_line(create_time_ms=stamp)
                self.assertEqual(text, "pong ✅")

    def test_a_numeric_string_timestamp_is_accepted(self):
        text = self.lag_line(create_time_ms=str(int(time.time() * 1000) - 100))
        self.assertIn("⏱", text)


class Status(InstantCase):
    def status(self):
        self.calls[:] = []
        self.poll(self.msg("m1", "/status"))
        [text] = self.replies()
        ilink.save_seen([])
        return text

    def put(self, name, text="{}"):
        with open(self.state_path(name), "w", encoding="utf-8") as f:
            f.write(text)

    def test_nobody_listening(self):
        text = self.status()
        self.assertIn(f"v{ilink.VERSION}", text)
        self.assertIn("排队消息：0 条", text)
        self.assertIn("未检测到唤醒钩子的心跳", text)

    def test_the_hook_is_alive_and_the_worker_is_not_parked(self):
        self.put("ilink-heartbeat", "")
        self.assertIn("空闲，有新消息时会被唤醒", self.status())

    def test_a_stale_hook_heartbeat_does_not_count(self):
        self.put("ilink-heartbeat", "")
        old = time.time() - 3600
        os.utime(self.state_path("ilink-heartbeat"), (old, old))
        self.assertIn("未检测到唤醒钩子的心跳", self.status())

    def test_a_parked_worker(self):
        now = time.time()
        self.put("ilink-warm.json", json.dumps({"heartbeat": now - 3, "until": now + 600}))
        self.assertIn("待命中，随时接手", self.status())

    def test_a_parked_worker_whose_heartbeat_stopped_is_not_parked(self):
        now = time.time()
        self.put("ilink-warm.json", json.dumps({"heartbeat": now - 120, "until": now + 600}))
        self.assertNotIn("待命", self.status())
        self.put("ilink-warm.json", json.dumps({"heartbeat": now, "until": now - 1}))
        self.assertNotIn("待命", self.status())
        self.put("ilink-warm.json", "{broken")
        self.assertNotIn("待命", self.status())

    def test_a_batch_being_worked_on(self):
        self.put("ilink-processing.json", '{"msgs": [{}]}')
        self.assertIn("正在处理上一批消息", self.status())

    def test_the_queue_depth(self):
        self.put("ilink-pending.json", json.dumps({"msgs": [{}, {}, {}]}))
        self.assertIn("排队消息：3 条", self.status())
        self.put("ilink-pending.json", "{broken")
        self.assertIn("排队消息：未知", self.status())

    def test_uptime_appears_once_it_means_something(self):
        with mock.patch.object(ilink, "_PROCESS_STARTED", time.monotonic() - 5):
            self.assertNotIn("已运行", self.status())
        with mock.patch.object(ilink, "_PROCESS_STARTED", time.monotonic() - 7500):
            self.assertIn("已运行：2小时5分", self.status())
        with mock.patch.object(ilink, "_PROCESS_STARTED", time.monotonic() - 200000):
            self.assertIn("已运行：2天7小时", self.status())
        with mock.patch.object(ilink, "_PROCESS_STARTED", time.monotonic() - 125):
            self.assertIn("已运行：2分钟", self.status())

    def test_it_says_nothing_secret(self):
        self.put("ilink-heartbeat", "")
        text = self.status()
        for secret in (self.TOKEN, self.CTX, self.OWNER, "bot_token", "tok-"):
            self.assertNotIn(secret, text)


class Surroundings(InstantCase):
    def test_the_hook_side_command_prints_the_payload_without_the_answered_ones(self):
        self.script[:] = [{"code": 0, "get_updates_buf": "B1", "msgs": [
            self.msg("m1", "/ping"), self.msg("m2", "hello")]}]
        rc, out, _ = self.run_cmd(ilink.cmd_poll)
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual([m["message_id"] for m in payload["msgs"]], ["m2"])
        self.assertEqual(payload["instant"], 1)

    @unittest.skipUnless(ilink.fcntl is not None, "the daemon needs flock (POSIX)")
    def test_the_daemon_answers_without_landing_or_lighting_typing(self):
        self.script[:] = [{"code": 0, "get_updates_buf": "B1",
                           "msgs": [self.msg("m1", "/ping")]}]
        rc, out, _ = self.run_cmd(ilink.cmd_daemon, state_dir=self.state, once=True)
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.exists(self.state_path("ilink-pending.json")))
        self.assertEqual(self.calls_to("/sendtyping"), [])
        self.assertEqual(self.calls_to("/getconfig"), [])
        self.assertEqual(len(self.calls_to("/sendmessage")), 1)
        self.assertEqual(self.read_json("session.json")["cursor"], "B1")
        self.assertIn("m1", ilink.load_seen())
        with open(self.state_path(ilink.DAEMON_LOG_NAME), encoding="utf-8") as f:
            log = f.read()
        self.assertIn("INSTANT: the bridge answered 1 command(s) itself", log)
        self.assertNotIn("received", log)

    @unittest.skipUnless(ilink.fcntl is not None, "the daemon needs flock (POSIX)")
    def test_the_daemon_lands_only_the_rest_of_a_mixed_batch(self):
        self.script[:] = [{"code": 0, "get_updates_buf": "B1", "msgs": [
            self.msg("m1", "/ping"), self.msg("m2", "do the thing")]}]
        with mock.patch.object(ilink, "_daemon_start_typing_keepalive", return_value=None):
            rc, out, _ = self.run_cmd(ilink.cmd_daemon, state_dir=self.state, once=True)
        self.assertEqual(rc, 0, out)
        with open(self.state_path("ilink-pending.json"), encoding="utf-8") as f:
            landed = json.load(f)
        self.assertEqual([m["message_id"] for m in landed["msgs"]], ["m2"])
        self.assertEqual(len(self.calls_to("/sendmessage")), 1)


if __name__ == "__main__":
    unittest.main()
