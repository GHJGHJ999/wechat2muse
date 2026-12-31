#!/usr/bin/env python3
"""A non-zero errcode on a send is a refusal (community fork NewFuture 3.3.1).

_classify_send_response used to read `code` (and `ret`, for the proactive
tokenless retry) only. A sendmessage answer with HTTP 200, no non-zero
`code`, and a non-zero numeric `errcode` was 'ok' as soon as it carried a
message_id, so the bridge recorded a refused send as sent. Now:

* a non-zero numeric errcode is 'app_error', message_id or not;
* -14 in errcode is still token expiry (the stale check runs first);
* only real JSON numbers count, as for code / ret (api_error_code);
* ret keeps its own precedence: ret -2 with a message_id stays 'ok', so
  the proactive tokenless-retry rule is unchanged.

Run from the repo root:

    python3 -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bridge_env import BridgeCase, ilink  # noqa: E402


def classify(body, require_message_id=True):
    return ilink._classify_send_response(
        body, require_message_id=require_message_id)


class ErrcodeClassification(unittest.TestCase):
    def test_nonzero_errcode_with_message_id_is_refused(self):
        body = {"code": 0, "errcode": -1, "message_id": "m1"}
        self.assertEqual(classify(body), "app_error")
        self.assertEqual(classify(body, require_message_id=False), "app_error")

    def test_positive_errcode_is_refused_too(self):
        self.assertEqual(
            classify({"code": 0, "errcode": 7, "message_id": "m1"}),
            "app_error")

    def test_zero_or_absent_errcode_keeps_success(self):
        self.assertEqual(
            classify({"code": 0, "errcode": 0, "message_id": "m1"}), "ok")
        self.assertEqual(
            classify({"code": 0, "errcode": 0.0, "message_id": "m1"}), "ok")
        self.assertEqual(
            classify({"ret": 0, "errcode": None, "message_id": "m1"}), "ok")
        self.assertEqual(classify({"code": 0, "message_id": "m1"}), "ok")

    def test_non_numeric_errcode_is_ignored_like_other_code_keys(self):
        # _num(): numeric strings and bools are not codes (see
        # api_error_code and is_stale_response), so they neither refuse
        # nor change the outcome. Pinned so a change here is deliberate.
        self.assertEqual(
            classify({"code": 0, "errcode": "7", "message_id": "m1"}), "ok")
        self.assertEqual(
            classify({"code": 0, "errcode": True, "message_id": "m1"}), "ok")

    def test_minus14_errcode_is_still_token_expiry(self):
        self.assertEqual(
            classify({"code": 0, "errcode": -14, "message_id": "m1"}),
            "token_expired")
        self.assertEqual(classify({"errcode": -14}), "token_expired")

    def test_ret_precedence_is_unchanged(self):
        # ret -2 with a message_id stays 'ok' and gets no tokenless retry:
        # the H-07 rule (a message_id means delivered) is not widened.
        body = {"code": 0, "ret": -2, "message_id": "m1"}
        self.assertEqual(classify(body), "ok")
        self.assertFalse(ilink._proactive_needs_tokenless_retry(body, True))

    def test_refused_send_with_message_id_gets_no_tokenless_retry(self):
        body = {"code": 0, "errcode": -1, "message_id": "m1"}
        self.assertFalse(ilink._proactive_needs_tokenless_retry(body, True))

    def test_errcode_without_message_id_keeps_the_tokenless_retry(self):
        # Kept from before errcode was checked: a stale-token signature may
        # arrive in errcode, and the tokenless retry is what rescues it.
        body = {"code": 0, "errcode": -2, "errmsg": "prepare failed"}
        self.assertTrue(ilink._proactive_needs_tokenless_retry(body, True))


class ErrcodeSends(BridgeCase):
    def test_keyed_send_refused_by_errcode_is_failure_not_sent(self):
        self.script = [{"code": 0, "errcode": -1, "message_id": "srv-x"}]
        rc, out, _ = self.run_cmd(ilink.cmd_send, self.OWNER, self.CTX,
                                  "hi", key="k-errcode")
        self.assertEqual(rc, 1, out)
        self.assertIn("SEND_FAILED", out)
        self.assertNotIn("SEND_OK", out)
        self.assertNotEqual(
            ilink._load_send_ledger().to_dict()["k-errcode"]["status"],
            "sent")

    def test_retry_after_errcode_refusal_reuses_the_client_id(self):
        # The refused attempt left an intent, so the retry reuses its
        # client_id and the server-side dedupe still covers a send that
        # did go out.
        self.script = [{"code": 0, "errcode": -1, "message_id": "srv-x"}]
        self.run_cmd(ilink.cmd_send, self.OWNER, self.CTX, "hi",
                     key="k-errcode-retry")
        rc, out, _ = self.run_cmd(ilink.cmd_send, self.OWNER, self.CTX,
                                  "hi", key="k-errcode-retry")
        self.assertEqual(rc, 0, out)
        self.assertIn("SEND_OK", out)
        sends = self.calls_to("/sendmessage")
        self.assertEqual(len(sends), 2)
        self.assertEqual(sends[0].body["msg"]["client_id"],
                         sends[1].body["msg"]["client_id"])

    def test_refusal_is_audited_as_app_error(self):
        self.script = [{"code": 0, "errcode": 5, "message_id": "srv-x"}]
        with mock.patch.object(ilink, "_audit_send",
                               wraps=ilink._audit_send) as audit:
            self.run_cmd(ilink.cmd_send, self.OWNER, self.CTX, "hi")
        results = [c.args[3] for c in audit.call_args_list
                   if c.args[0] == "send"]
        self.assertEqual(results, ["app_error"])

    def test_proactive_refused_by_errcode_fails_without_tokenless_retry(self):
        self.script = [{"code": 0, "errcode": -1, "message_id": "srv-x"}]
        rc, out, _ = self.run_cmd(ilink.cmd_proactive, self.OWNER, "hello")
        self.assertEqual(rc, 1, out)
        self.assertIn("PROACTIVE_FAILED", out)
        self.assertNotIn("RETRY_WITHOUT_TOKEN", out)
        self.assertEqual(len(self.calls_to("/sendmessage")), 1)

    def test_errcode_minus14_on_send_reports_token_status(self):
        self.script = [{"code": 0, "errcode": -14, "message_id": "srv-x"}]
        rc, out, _ = self.run_cmd(ilink.cmd_send, self.OWNER, self.CTX,
                                  "hi", key="k-errcode-stale")
        self.assertEqual(rc, 3, out)
        self.assertTrue(out.startswith("TOKEN_STALE"), out)
        self.assertNotIn("SEND_FAILED", out)


if __name__ == "__main__":
    unittest.main()
