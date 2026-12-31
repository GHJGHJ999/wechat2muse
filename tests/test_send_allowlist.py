#!/usr/bin/env python3
"""Recipient allowlist for send / proactive (and their media variants).

Default is deny-by-default: only the accounts bound in owner.json
(@owners). Explicit ILINK_SEND_ALLOWLIST can narrow, extend or (with '*')
open the policy. A refusal must happen before the ledger, the proactive
queue or the network are touched, and must never feed the downlink-dead
app_error streak.
"""
import io
import json
import os
import time
import unittest

from bridge_env import BridgeCase, ilink


class SendAllowlistTests(BridgeCase):
    STRANGER = "stranger@im.wechat"

    def set_policy(self, value):
        if value is None:
            os.environ.pop("ILINK_SEND_ALLOWLIST", None)
        else:
            os.environ["ILINK_SEND_ALLOWLIST"] = value

    def audit_rows(self):
        path = ilink.SEND_AUDIT_FILE
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_default_denies_unknown_recipient_for_send_and_proactive(self):
        self.set_policy(None)
        rc, out, _ = self.run_cmd(ilink.cmd_send, self.STRANGER,
                                  self.CTX, "hi")
        self.assertEqual(rc, 1)
        self.assertIn("SEND_RECIPIENT_DENIED", out)
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.STRANGER, "brief")
        self.assertEqual(rc, 1)
        self.assertIn("PROACTIVE_RECIPIENT_DENIED", out)
        self.assertEqual(self.calls_to("/sendmessage"), [])
        self.assertEqual(self.audit_rows()[-1]["result"], "refused")
        self.assertEqual(self.audit_rows()[-1]["error"],
                         "recipient_not_allowed")

    def test_default_allows_bound_owner(self):
        self.set_policy(None)
        rc, out, _ = self.run_cmd(ilink.cmd_send, self.OWNER, self.CTX, "hi")
        self.assertEqual(rc, 0, out)
        self.assertIn("SEND_OK", out)
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.OWNER, "brief")
        self.assertEqual(rc, 0, out)
        self.assertIn("PROACTIVE_OK", out)

    def test_explicit_ids_allow_only_listed_recipients(self):
        self.write_json("contacts.json", {
            self.OWNER: {"context_token": self.CTX},
            self.STRANGER: {"context_token": self.CTX}})
        self.set_policy(self.STRANGER)
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.STRANGER, "brief")
        self.assertEqual(rc, 0, out)
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.OWNER, "brief")
        self.assertEqual(rc, 1)
        self.assertIn("PROACTIVE_RECIPIENT_DENIED", out)
        self.assertEqual(len(self.calls_to("/sendmessage")), 1)

    def test_at_owners_expands_owner_json(self):
        self.set_policy("@owners")
        rc, out, _ = self.run_cmd(ilink.cmd_send, self.OWNER, self.CTX, "hi")
        self.assertEqual(rc, 0, out)
        rc, out, _ = self.run_cmd(ilink.cmd_send, self.STRANGER,
                                  self.CTX, "hi")
        self.assertEqual(rc, 1)
        self.assertIn("SEND_RECIPIENT_DENIED", out)

    def test_explicit_star_allows_any_recipient(self):
        self.write_json("contacts.json", {
            self.STRANGER: {"context_token": self.CTX}})
        self.set_policy("*")
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.STRANGER, "brief")
        self.assertEqual(rc, 0, out)
        self.assertIn("PROACTIVE_OK", out)

    def test_corrupt_owner_config_fails_closed_under_default(self):
        self.set_policy(None)
        self.write_json("owner.json", {"owner_id": None})
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.OWNER, "brief")
        self.assertEqual(rc, 1)
        self.assertIn("PROACTIVE_RECIPIENT_DENIED", out)
        self.assertEqual(self.calls_to("/sendmessage"), [])

    def test_media_paths_enforce_allowlist(self):
        self.set_policy(None)
        img = os.path.join(self._dir, "tiny.png")
        with open(img, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nnot-really-an-image-but-never-read")
        rc, out, _ = self.run_cmd(ilink.cmd_send_media, self.STRANGER,
                                  self.CTX, img, 2)
        self.assertEqual(rc, 1)
        self.assertIn("SEND_RECIPIENT_DENIED", out)
        rc, out, _ = self.run_cmd(ilink.cmd_proactive_media, self.STRANGER,
                                  img, 2)
        self.assertEqual(rc, 1)
        self.assertIn("PROACTIVE_RECIPIENT_DENIED", out)
        self.assertEqual(self.calls_to("/sendmessage"), [])

    def test_refusal_does_not_create_ledger_intent_or_queue(self):
        self.set_policy(None)
        self.write_json("contacts.json", {
            self.STRANGER: {"context_token": self.CTX,
                            "updated_at": int(time.time())}})
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.STRANGER,
                                  "briefing", key="k-denied")
        self.assertEqual(rc, 1)
        self.assertIn("PROACTIVE_RECIPIENT_DENIED", out)
        self.assertFalse(os.path.exists(ilink.CONTEXT_QUEUE_FILE))
        # No intent was persisted, so a later allowed send with the same key
        # is not blocked by a phantom intent.
        self.set_policy("*")
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.STRANGER,
                                  "now allowed", key="k-denied")
        self.assertEqual(rc, 0, out)
        rows = self.audit_rows()
        self.assertEqual([r["result"] for r in rows],
                         ["refused", "ok"])

    def test_queued_issue_discarded_if_recipient_no_longer_allowed(self):
        os.environ["ILINK_SEND_ALLOWLIST"] = "*"
        self.write_json("contacts.json", {
            self.STRANGER: {"context_token": "ctx-old",
                            "updated_at": 1000000000}})
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.STRANGER, "brief")
        self.assertEqual(rc, 0, out)
        self.assertIn("PROACTIVE_QUEUED", out)
        self.set_policy(None)  # owner-only now
        rc, out, _ = self.run_cmd(ilink.cmd_proactive_queue, "flush",
                                  self.STRANGER)
        self.assertEqual(rc, 0, out)  # discarded, not sent
        self.assertEqual(self.calls_to("/sendmessage"), [])
        self.assertEqual(ilink._load_proactive_queue(), {})
        self.assertIn("recipient_not_allowed",
                      [r.get("error") for r in self.audit_rows()])

    def test_flush_rechecks_allowlist_after_config_change(self):
        os.environ["ILINK_SEND_ALLOWLIST"] = "*"
        self.write_json("contacts.json", {
            self.STRANGER: {"context_token": "ctx-old",
                            "updated_at": 1000000000}})
        self.run_cmd(ilink.cmd_proactive, self.STRANGER, "queued brief")
        # Simulate an inbound refresh that would trigger poll's flush.
        ilink._contacts_merge({self.STRANGER: {"context_token": "ctx-new",
                                               "updated_at": 2000000000}})
        self.set_policy(None)
        self.assertEqual(ilink._flush_proactive_queue(self.STRANGER), 0)
        self.assertEqual(self.calls_to("/sendmessage"), [])


if __name__ == "__main__":
    unittest.main()
