#!/usr/bin/env python3
"""Simulated (fake-server) verification of the three 1.5 wire features.

This file records the reproducible local evidence for:
  1. typing 5-second renewal,
  2. 4000-character message splitting,
  3. notifystart / notifystop.

It is NOT real-server proof: no credentials or network access were used.
The manual real-server checklist lives in docs/REAL_SERVER_VERIFICATION.md.
"""
import os
import unittest

from bridge_env import BridgeCase, ilink


class V15SimulatedVerification(BridgeCase):
    def typing_calls(self):
        return [c for c in self.calls
                if c.endpoint.endswith("/sendtyping")]

    def test_typing_five_second_renewal_simulation(self):
        self.assertEqual(ilink._typing_keepalive_secs(), 5.0)
        self.assertEqual(ilink._typing_max_secs(), 300.0)
        # A long reply in flight: one typing session, periodic start
        # refreshes every 5s, then a stop when the work is done.
        now = [1000.0]
        events = []
        send = lambda to, word, record=False: (
            events.append((now[0], word)) or (True, "ok"))
        with open(self.state_path("ilink-processing.json"), "w") as f:
            f.write("{}")
        ilink._typing_session_write(self.OWNER)
        send(self.OWNER, "start")  # the initial indicator on batch landing
        keeper = ilink._TypingKeepalive(self.state, 5.0, 300.0,
                                        send=send, mono=lambda: now[0])
        for t in (1000.0, 1002.0, 1005.0, 1010.0, 1015.0):
            now[0] = t
            keeper.tick()
        self.assertEqual([t for t, w in events if w == "start"],
                         [1000.0, 1005.0, 1010.0, 1015.0])
        os.remove(self.state_path("ilink-processing.json"))
        now[0] = 1017.0
        keeper.tick()
        self.assertEqual(events[-1], (1017.0, "stop"))
        self.assertIsNone(ilink._typing_session_read())

    def test_typing_keepalive_off_switch(self):
        os.environ["ILINK_TYPING_KEEPALIVE"] = "off"
        self.assertFalse(ilink._typing_keepalive_secs())

    def test_four_thousand_character_splitting_simulation(self):
        self.assertEqual(ilink._reply_text_limit(), 4000)
        long_text = "段落一。\n\n" + ("这是长回答的一小部分。" * 600)
        self.assertGreater(ilink._utf16_units(long_text), 4000)
        rc, out, _ = self.run_cmd(ilink.cmd_reply, self.OWNER, [long_text],
                                  "m-split", guard=False, typing_stop=False)
        self.assertEqual(rc, 0, out)
        self.assertIn("REPLY_SPLIT:", out)
        sends = self.calls_to("/sendmessage")
        self.assertGreaterEqual(len(sends), 2)
        for c in sends:
            txt = c.body["msg"]["item_list"][0]["text_item"]["text"]
            self.assertLessEqual(ilink._utf16_units(txt), 4000)

    def test_notify_lifecycle_default_off_and_opt_in_wire_calls(self):
        self.assertFalse(ilink._notify_lifecycle_enabled())
        self.assertIsNone(
            ilink._daemon_notify_lifecycle(self.state, "start", wait=0.1))
        self.assertEqual(len(self.calls_to("/notifystart")), 0)
        os.environ["ILINK_NOTIFY_LIFECYCLE"] = "1"
        self.assertTrue(ilink._notify_lifecycle_enabled())
        t = ilink._daemon_notify_lifecycle(self.state, "start", wait=2.0)
        if t is not None:
            t.join(2.0)
        self.assertEqual(len(self.calls_to("/notifystart")), 1)
        t = ilink._daemon_notify_lifecycle(self.state, "stop", wait=2.0)
        if t is not None:
            t.join(2.0)
        self.assertEqual(len(self.calls_to("/notifystop")), 1)

    def test_conservative_defaults_for_new_security_and_queue_switches(self):
        os.environ.pop("ILINK_SEND_ALLOWLIST", None)
        os.environ.pop("ILINK_PROACTIVE_QUEUE", None)
        self.assertEqual(ilink._send_allowlist(),
                         ("ids", frozenset([self.OWNER])))
        self.assertTrue(ilink._proactive_queue_enabled())
        self.assertEqual(ilink._context_ttl_secs(), 86400)
        self.assertEqual(ilink._context_warn_secs(), 3600)


if __name__ == "__main__":
    unittest.main()
