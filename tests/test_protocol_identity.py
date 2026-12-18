#!/usr/bin/env python3
"""Client identity (release 1.5): what the bridge declares to the server.

The official client (Tencent/openclaw-weixin, docs/protocol.md) sends
iLink-App-Id / iLink-App-ClientVersion headers and base_info
{channel_version, bot_agent} on every call; the bridge sent neither header
and no bot_agent. Pinned here:

* the headers and base_info have exactly the documented shape;
* the numeric part of channel_version stays the upstream stable version,
  the bridge's own version rides in the free suffix after "/";
* ILINK_CLIENT_IDENTITY=0 restores the exact pre-1.5 wire format;
* overrides are validated, never trusted blindly;
* every request body that carries base_info gets it from one helper.

Run from the repo root:

    python3 -m unittest discover -s tests -v
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bridge_env import BridgeCase, ilink  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
BOT_AGENT_GRAMMAR = re.compile(
    r"^[A-Za-z0-9_.\-]{1,32}/[A-Za-z0-9_.+\-]{1,32}"
    r"( \([\x20-\x27\x2A-\x7E]{1,64}\))?"
    r"( [A-Za-z0-9_.\-]{1,32}/[A-Za-z0-9_.+\-]{1,32}"
    r"( \([\x20-\x27\x2A-\x7E]{1,64}\))?)*$")


class Headers(BridgeCase):
    def test_app_headers_are_present_and_documented(self):
        h = ilink.headers("tok")
        self.assertEqual(h["iLink-App-Id"], "bot")
        # 2.4.10 -> 0x00MMNNPP = (2 << 16) | (4 << 8) | 10
        self.assertEqual(h["iLink-App-ClientVersion"], str((2 << 16) | (4 << 8) | 10))
        self.assertEqual(h["iLink-App-ClientVersion"], "132106")

    def test_the_existing_headers_are_unchanged(self):
        h = ilink.headers("tok")
        self.assertEqual(h["Content-Type"], "application/json")
        self.assertEqual(h["AuthorizationType"], "ilink_bot_token")
        self.assertEqual(h["Authorization"], "Bearer tok")
        import base64
        uin = base64.b64decode(h["X-WECHAT-UIN"]).decode()
        self.assertTrue(uin.isdigit() and 0 <= int(uin) <= 0xFFFFFFFF)

    def test_no_authorization_without_a_token(self):
        self.assertNotIn("Authorization", ilink.headers())
        self.assertIn("iLink-App-Id", ilink.headers())

    def test_kill_switch_restores_the_old_header_set(self):
        os.environ["ILINK_CLIENT_IDENTITY"] = "0"
        h = ilink.headers("tok")
        self.assertEqual(sorted(h), ["Authorization", "AuthorizationType",
                                     "Content-Type", "X-WECHAT-UIN"])

    def test_client_version_uint_packs_three_bytes(self):
        self.assertEqual(ilink._client_version_uint("3.0.1"), 0x030001)
        self.assertEqual(ilink._client_version_uint("v2.4.10"), 0x02040A)
        self.assertEqual(ilink._client_version_uint("1.255.7/host-1.0"), 0x01FF07)
        self.assertEqual(ilink._client_version_uint("3.0.1/hermes-1.2.0"), 0x030001)
        self.assertEqual(ilink._client_version_uint("nonsense"), 0)
        self.assertEqual(ilink._client_version_uint("3.0"), 0)

    def test_a_version_component_above_255_cannot_corrupt_its_neighbour(self):
        # 0x00MMNNPP: each number owns one byte.
        self.assertEqual(ilink._client_version_uint("1.2.300"),
                         (1 << 16) | (2 << 8) | (300 & 0xFF))


class BaseInfo(BridgeCase):
    def test_default_shape(self):
        info = ilink._base_info()
        self.assertEqual(set(info), {"channel_version", "bot_agent"})
        self.assertEqual(
            info["channel_version"],
            f"{ilink.CHANNEL_VERSION}/wechat2muse-{ilink.VERSION}")
        self.assertEqual(info["bot_agent"], f"wechat2muse/{ilink.VERSION}")

    def test_the_server_sees_the_upstream_version_in_the_first_three_numbers(self):
        m = re.match(r"^(\d+)\.(\d+)\.(\d+)", ilink._base_info()["channel_version"])
        self.assertIsNotNone(m)
        self.assertEqual(".".join(m.groups()), ilink.CHANNEL_VERSION)

    def test_bot_agent_obeys_the_documented_grammar(self):
        agent = ilink._base_info()["bot_agent"]
        self.assertTrue(agent.isascii())
        self.assertLessEqual(len(agent.encode()), 256)
        self.assertRegex(agent, BOT_AGENT_GRAMMAR)

    def test_kill_switch_is_byte_identical_to_1_4(self):
        os.environ["ILINK_CLIENT_IDENTITY"] = "0"
        self.assertEqual(ilink._base_info(),
                         {"channel_version": ilink.CHANNEL_VERSION})

    def test_each_call_returns_a_fresh_dict(self):
        a = ilink._base_info()
        a["x"] = 1
        self.assertNotIn("x", ilink._base_info())

    def test_channel_version_override_is_validated(self):
        os.environ["ILINK_CHANNEL_VERSION"] = "3.0.1/hermes-1.2.0"
        self.assertEqual(ilink._base_info()["channel_version"],
                         "3.0.1/hermes-1.2.0")
        self.assertEqual(ilink.headers()["iLink-App-ClientVersion"],
                         str(0x030001))
        for bad in ("hermes-1.2.0", "3.0", "3..1", "unknown", "",
                    "3.0.1\r\nX-Evil: 1", "3.0.1/\u00e9", "9" * 80):
            os.environ["ILINK_CHANNEL_VERSION"] = bad
            self.assertEqual(
                ilink._base_info()["channel_version"],
                f"{ilink.CHANNEL_VERSION}/wechat2muse-{ilink.VERSION}",
                f"a bad override must be ignored: {bad!r}")

    def test_channel_version_override_works_with_the_kill_switch(self):
        os.environ["ILINK_CLIENT_IDENTITY"] = "0"
        os.environ["ILINK_CHANNEL_VERSION"] = "3.0.1"
        self.assertEqual(ilink._base_info(), {"channel_version": "3.0.1"})
        self.assertNotIn("iLink-App-Id", ilink.headers())

    def test_bot_agent_override_is_sanitised(self):
        os.environ["ILINK_BOT_AGENT"] = "Muse/2.0 (prod; eu) wechat2muse/1.5"
        self.assertEqual(ilink._base_info()["bot_agent"],
                         "Muse/2.0 (prod; eu) wechat2muse/1.5")
        os.environ["ILINK_BOT_AGENT"] = "Muse/2.0 evil\r\nX: y not-a-token"
        self.assertEqual(ilink._base_info()["bot_agent"], "Muse/2.0")
        os.environ["ILINK_BOT_AGENT"] = "no tokens at all"
        self.assertEqual(ilink._base_info()["bot_agent"],
                         f"wechat2muse/{ilink.VERSION}")
        os.environ["ILINK_BOT_AGENT"] = "\u4e2d\u6587/1.0"
        self.assertEqual(ilink._base_info()["bot_agent"],
                         f"wechat2muse/{ilink.VERSION}")

    def test_bot_agent_is_capped_at_256_bytes(self):
        os.environ["ILINK_BOT_AGENT"] = " ".join(f"Tool{i}/1.0.{i}" for i in range(80))
        agent = ilink._base_info()["bot_agent"]
        self.assertLessEqual(len(agent.encode()), 256)
        self.assertRegex(agent, BOT_AGENT_GRAMMAR)
        self.assertTrue(agent.startswith("Tool0/1.0.0 Tool1/1.0.1"))

    def test_sanitiser_rejects_non_strings(self):
        self.assertEqual(ilink._sanitize_bot_agent(None), "")
        self.assertEqual(ilink._sanitize_bot_agent(5), "")


class OnTheWire(BridgeCase):
    """Every authenticated request body gets base_info from the helper."""

    def test_no_literal_channel_version_dict_is_left_in_the_source(self):
        with open(os.path.join(ROOT, "ilink.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn('{"channel_version": CHANNEL_VERSION}', src)
        n_info = len(re.findall(r'"base_info":', src))
        n_helper = len(re.findall(r'"base_info": _base_info\(\)', src))
        self.assertGreaterEqual(n_info, 10)
        self.assertEqual(n_info, n_helper,
                         "every base_info must come from _base_info()")

    def test_send_poll_and_typing_bodies_carry_the_identity(self):
        rc, out, _ = self.run_cmd(ilink.cmd_send, self.OWNER, self.CTX, "hi")
        self.assertEqual(rc, 0, out)
        sent = self.calls_to("/sendmessage")[0]
        self.assertEqual(sent.body["base_info"], ilink._base_info())

        self.calls.clear()
        status, _payload = ilink._poll_round()
        self.assertEqual(status, "ok")
        polled = self.calls_to("/getupdates")[0]
        self.assertEqual(polled.body["base_info"], ilink._base_info())

        self.calls.clear()
        ok, msg = ilink._do_typing(self.OWNER, "start")
        self.assertTrue(ok, msg)
        for suffix in ("/getconfig", "/sendtyping"):
            c = self.calls_to(suffix)[0]
            self.assertEqual(c.body["base_info"], ilink._base_info())

    def test_kill_switch_reaches_the_wire(self):
        os.environ["ILINK_CLIENT_IDENTITY"] = "0"
        self.run_cmd(ilink.cmd_send, self.OWNER, self.CTX, "hi")
        sent = self.calls_to("/sendmessage")[0]
        self.assertEqual(sent.body["base_info"],
                         {"channel_version": ilink.CHANNEL_VERSION})


if __name__ == "__main__":
    unittest.main()
