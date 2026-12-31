#!/usr/bin/env python3
"""Smarter context_token expiry handling (proactive briefings).

context_token expires in roughly one day and can only be refreshed by an
inbound WeChat message. These tests pin: advance warning, queue + merge
while expired (by age or by server signature), automatic flush of the
latest merged issue on the next inbound poll, idempotency across crashes,
and the opt-out switch.
"""
import json
import os
import time
import unittest
from unittest import mock

from bridge_env import BridgeCase, ilink


class ContextExpiryTests(BridgeCase):
    def set_contact(self, age, ctx="ctx-old"):
        self.write_json("contacts.json", {
            self.OWNER: {"context_token": ctx,
                         "updated_at": int(time.time() - age)}})

    def sent_texts(self):
        return [c.body["msg"]["item_list"][0]["text_item"]["text"]
                for c in self.calls_to("/sendmessage")]

    def sent_ctxs(self):
        return [c.body["msg"].get("context_token")
                for c in self.calls_to("/sendmessage")]

    def test_status_classification(self):
        os.environ["ILINK_CONTEXT_TOKEN_TTL"] = "1000"
        os.environ["ILINK_CONTEXT_WARN_BEFORE"] = "100"
        self.write_json("contacts.json", {})
        self.assertEqual(ilink._context_token_status(self.OWNER)["state"],
                         "unknown")
        for age, want in ((10, "fresh"), (950, "expiring"),
                          (1000, "expired"), (5000, "expired")):
            with self.subTest(age=age):
                self.set_contact(age)
                self.assertEqual(
                    ilink._context_token_status(self.OWNER)["state"], want)

    def test_advance_warning_is_emitted_once_and_send_still_succeeds(self):
        os.environ["ILINK_CONTEXT_TOKEN_TTL"] = "1000"
        os.environ["ILINK_CONTEXT_WARN_BEFORE"] = "100"
        self.set_contact(950)
        rc, out, err = self.run_cmd(ilink.cmd_proactive, self.OWNER, "brief")
        self.assertEqual(rc, 0, out)
        self.assertIn("PROACTIVE_OK", out)
        self.assertIn("CONTEXT_TOKEN_EXPIRING", err)
        self.assertIn("expires in ~", err)
        rc, out, err2 = self.run_cmd(ilink.cmd_proactive, self.OWNER, "brief 2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(err2), 0)  # throttled

    def test_expired_briefings_are_queued_and_merged(self):
        os.environ["ILINK_CONTEXT_TOKEN_TTL"] = "100"
        self.set_contact(500)
        rc, out, err = self.run_cmd(ilink.cmd_proactive, self.OWNER,
                                    "morning briefing")
        self.assertEqual(rc, 0, out)
        self.assertIn("PROACTIVE_QUEUED:1", out)
        self.assertIn("CONTEXT_TOKEN_EXPIRED", err)
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.OWNER,
                                  "weather alert")
        self.assertEqual(rc, 0, out)
        self.assertIn("PROACTIVE_QUEUED:2", out)
        self.assertEqual(self.calls_to("/sendmessage"), [])
        q = ilink._load_proactive_queue()
        self.assertEqual(q[self.OWNER]["items"],
                         ["morning briefing", "weather alert"])
        with open(ilink.SEND_AUDIT_FILE, encoding="utf-8") as f:
            rows = [json.loads(ln) for ln in f]
        self.assertEqual([r["result"] for r in rows], ["queued", "queued"])

    def test_inbound_refresh_auto_flushes_latest_merged_issue(self):
        os.environ["ILINK_CONTEXT_TOKEN_TTL"] = "100"
        self.set_contact(500)
        self.run_cmd(ilink.cmd_proactive, self.OWNER, "morning briefing")
        self.run_cmd(ilink.cmd_proactive, self.OWNER, "weather alert")
        self.calls[:] = []
        self.script[:] = [{
            "code": 0, "msgs": [self.text_msg("m1", "hi", ctx="ctx-fresh")],
            "get_updates_buf": "BUF-1"}]
        (_status, payload), _out, _err = self.run_cmd(ilink._poll_round)
        self.assertEqual(payload["msgs"][0]["text"], "hi")
        self.assertEqual(self.sent_texts(),
                         ["morning briefing\n\nweather alert"])
        self.assertEqual(self.sent_ctxs(), ["ctx-fresh"])
        self.assertEqual(ilink._load_proactive_queue(), {})
        self.assertIn("CONTEXT_QUEUE_FLUSHED", self._last_stderr)

    def run_cmd(self, fn, *args, **kwargs):
        # Keep the last stderr for flush assertions (BridgeCase.run_cmd
        # returns it too, but this makes poll-round checks read cleanly).
        rc, out, err = super().run_cmd(fn, *args, **kwargs)
        self._last_stderr = err
        return rc, out, err

    def test_server_confirmed_expiry_queues_after_tokenless_retry(self):
        self.set_contact(1)  # local age says fresh; server says stale
        self.script[:] = [
            {"code": 0, "ret": -2, "errmsg": ""},
            {"code": 0, "ret": -2, "errmsg": "prepare failed"}]
        rc, out, err = self.run_cmd(ilink.cmd_proactive, self.OWNER, "digest")
        self.assertEqual(rc, 0, out)
        self.assertIn("RETRY_WITHOUT_TOKEN", out)
        self.assertIn("PROACTIVE_QUEUED:1", out)
        self.assertIn("CONTEXT_TOKEN_EXPIRED", err)
        self.assertEqual(ilink._load_proactive_queue()[self.OWNER]["items"],
                         ["digest"])
        # The refreshed inbound message delivers it once.
        self.calls[:] = []
        self.script[:] = [{
            "code": 0, "msgs": [self.text_msg("m2", "ok", ctx="ctx-new")],
            "get_updates_buf": "BUF-2"}]
        self.run_cmd(ilink._poll_round)
        self.assertEqual(self.sent_texts(), ["digest"])
        self.assertEqual(self.sent_ctxs(), ["ctx-new"])

    def test_permanent_app_error_is_not_queued(self):
        self.set_contact(1)
        self.script[:] = [{"code": 0, "errcode": -1, "message_id": "srv-x"}]
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.OWNER, "digest")
        self.assertEqual(rc, 1)
        self.assertIn("PROACTIVE_FAILED", out)
        self.assertEqual(ilink._load_proactive_queue(), {})

    def test_errcode_prepare_failed_is_not_queued(self):
        self.set_contact(1)
        data = {"code": 0, "errcode": -1, "errmsg": "prepare failed"}
        self.assertFalse(ilink._is_context_token_expiry_response(data))
        self.script[:] = [data, data]
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.OWNER, "digest")
        self.assertEqual(rc, 1)
        self.assertIn("PROACTIVE_FAILED", out)
        self.assertNotIn("PROACTIVE_QUEUED", out)
        self.assertEqual(ilink._load_proactive_queue(), {})

    def test_server_confirmed_expiry_warns_when_local_status_is_fresh(self):
        self.set_contact(1)
        self.script[:] = [{"code": 0, "ret": -2, "errmsg": "prepare failed"},
                          {"code": 0, "ret": -2, "errmsg": "prepare failed"}]
        rc, out, err = self.run_cmd(ilink.cmd_proactive, self.OWNER, "digest")
        self.assertEqual(rc, 0, out)
        self.assertIn("PROACTIVE_QUEUED:1", out)
        self.assertIn("CONTEXT_TOKEN_EXPIRED", err)
        self.assertIn("reported expired by the server", err)

    def test_briefing_queued_during_inflight_flush_gets_fresh_batch(self):
        self.set_contact(1)
        real_capture = ilink._capture_stdout
        real_queue = ilink._queue_proactive

        def queue_during_send(fn, *args, **kwargs):
            real_queue(self.OWNER, "C")
            return real_capture(fn, *args, **kwargs)

        self.assertEqual(real_queue(self.OWNER, "A"), 1)
        old_batch = ilink._load_proactive_queue()[self.OWNER]["batch_id"]
        with mock.patch.object(ilink, "_capture_stdout",
                               side_effect=queue_during_send):
            rc, _, err = self.run_cmd(ilink._flush_proactive_queue, self.OWNER)
        self.assertEqual(rc, 1)
        self.assertIn("CONTEXT_QUEUE_FLUSHED_PARTIAL", err)
        self.assertEqual(self.sent_texts(), ["A"])
        q = ilink._load_proactive_queue()
        self.assertEqual(q[self.OWNER]["items"], ["C"])
        self.assertNotEqual(q[self.OWNER]["batch_id"], old_batch)
        # Next flush sends C under the fresh key: no KEY_BINDING_MISMATCH.
        rc, _, err2 = self.run_cmd(ilink._flush_proactive_queue, self.OWNER)
        self.assertEqual(rc, 1)
        self.assertEqual(self.sent_texts(), ["A", "C"])
        self.assertEqual(ilink._load_proactive_queue(), {})
        self.assertNotIn("CONTEXT_QUEUE_DEFERRED", err2)

    def test_login_token_expired_is_not_queued(self):
        self.set_contact(500)
        self.script[:] = [{"code": -14, "errmsg": "token expired"}]
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.OWNER, "digest")
        self.assertNotEqual(rc, 0)
        self.assertNotIn("PROACTIVE_QUEUED", out)
        self.assertEqual(ilink._load_proactive_queue(), {})

    def test_replay_after_crash_uses_ledger_key_without_duplicate(self):
        os.environ["ILINK_CONTEXT_TOKEN_TTL"] = "100"
        self.set_contact(500)
        self.run_cmd(ilink.cmd_proactive, self.OWNER, "brief")
        batch_id = ilink._load_proactive_queue()[self.OWNER]["batch_id"]
        self.calls[:] = []
        self.assertEqual(ilink._flush_proactive_queue(self.OWNER), 1)
        self.assertEqual(self.sent_texts(), ["brief"])
        # Crash between send and queue removal: queue restored, next
        # flush reuses the same batch key -> SEND_ALREADY_SENT.
        q = ilink._load_proactive_queue()
        q[self.OWNER] = {"items": ["brief"], "updated_at": 1,
                         "batch_id": batch_id}
        ilink._save_proactive_queue_unlocked(q)
        self.assertEqual(ilink._flush_proactive_queue(self.OWNER), 1)
        self.assertEqual(len(self.calls_to("/sendmessage")), 1)
        self.assertEqual(ilink._load_proactive_queue(), {})
        # A fresh batch with identical text gets a new batch_id and is sent.
        self.assertEqual(ilink._queue_proactive(self.OWNER, "brief"), 1)
        self.assertEqual(ilink._flush_proactive_queue(self.OWNER), 1)
        self.assertEqual(len(self.calls_to("/sendmessage")), 2)

    def test_queue_caps_trim_oldest_and_keep_latest(self):
        os.environ["ILINK_CONTEXT_TOKEN_TTL"] = "1"
        self.set_contact(100)
        with mock.patch.object(ilink, "CONTEXT_QUEUE_MAX_ITEMS", 2):
            for i in range(4):
                self.run_cmd(ilink.cmd_proactive, self.OWNER, f"brief-{i}")
        self.assertEqual(ilink._load_proactive_queue()[self.OWNER]["items"],
                         ["brief-2", "brief-3"])

    def test_queue_switch_off_keeps_legacy_send_behaviour(self):
        os.environ["ILINK_PROACTIVE_QUEUE"] = "0"
        os.environ["ILINK_CONTEXT_TOKEN_TTL"] = "1"
        self.set_contact(100)
        # Fake server still accepts the stale ctx: legacy behavior sends.
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.OWNER, "brief")
        self.assertEqual(rc, 0, out)
        self.assertIn("PROACTIVE_OK", out)
        self.assertEqual(ilink._load_proactive_queue(), {})
        # On server-confirmed expiry it still reports PROACTIVE_FAILED.
        self.calls[:] = []
        self.script[:] = [{"code": 0, "ret": -2, "errmsg": ""},
                          {"code": 0, "ret": -2, "errmsg": ""}]
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.OWNER, "brief")
        self.assertEqual(rc, 1)
        self.assertIn("PROACTIVE_FAILED", out)

    def test_health_informational_line_shows_expiry_and_queue(self):
        os.environ["ILINK_CONTEXT_TOKEN_TTL"] = "100"
        self.set_contact(500)
        self.run_cmd(ilink.cmd_proactive, self.OWNER, "brief")
        rc, out, _ = self.run_cmd(ilink.cmd_health, True)
        self.assertIn(rc, (0, 1), out)  # audit-without-ledger is a separate WARN
        line = [ln for ln in out.splitlines() if ln.startswith("context_token:")]
        self.assertEqual(len(line), 1)
        self.assertIn("expired", line[0])
        self.assertIn("proactive_queue=1", line[0])

    def test_proactive_queue_cli_status_and_clear(self):
        os.environ["ILINK_CONTEXT_TOKEN_TTL"] = "100"
        self.set_contact(500)
        self.run_cmd(ilink.cmd_proactive, self.OWNER, "brief")
        rc, out, _ = self.run_cmd(ilink.cmd_proactive_queue, "status")
        self.assertEqual(rc, 0)
        self.assertIn(f"PROACTIVE_QUEUE:{self.OWNER}:1 item(s)", out)
        rc, out, _ = self.run_cmd(ilink.cmd_proactive_queue, "clear",
                                  self.OWNER)
        self.assertEqual(rc, 0)
        self.assertIn("PROACTIVE_QUEUE_CLEARED", out)
        self.assertEqual(ilink._load_proactive_queue(), {})


if __name__ == "__main__":
    unittest.main()
