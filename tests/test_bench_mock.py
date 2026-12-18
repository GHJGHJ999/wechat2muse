"""The benchmark / chaos harness is only as good as its mock server.

A chaos storm SIGKILLs the client at random, and now and then the kill
lands between a request's headers and its body. A real server never acts
on half a request; the mock used to treat the empty remainder as an empty
message and recorded a phantom send (`text: None`), which a storm then
reported as an exactly-once violation that no code under test had caused.
These tests pin the mock's behaviour so a harness bug cannot masquerade as
a product bug again.
"""
import http.client
import json
import os
import socket
import sys
import time
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "bench"))
import mock_ilink  # noqa: E402

TOKEN = "tok-bench"


def wait_until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class MockServerTest(unittest.TestCase):
    def setUp(self):
        self.srv = mock_ilink.MockILink(longpoll_s=0.1, bot_token=TOKEN).start()
        self.addCleanup(self.srv.stop)

    def post(self, body, path="/ilink/bot/sendmessage"):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", path, body=body, headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json"})
        resp = conn.getresponse()
        return resp.status, resp.read()

    def test_a_complete_send_is_recorded_with_its_text(self):
        status, raw = self.post(json.dumps({"msg": {
            "to_user_id": "u1", "client_id": "c1",
            "item_list": [{"type": 1, "text_item": {"text": "hi"}}]}}))
        self.assertEqual(status, 200)
        self.assertIn("message_id", json.loads(raw))
        self.assertEqual(self.srv.sent_texts(), ["hi"])
        self.assertEqual(self.srv.truncated_requests, 0)

    def test_headers_without_the_body_are_not_a_message(self):
        # What the server sees when the client dies between its two
        # send() calls: a Content-Length it will never get the bytes for.
        sock = socket.create_connection(("127.0.0.1", self.srv.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(
            b"POST /ilink/bot/sendmessage HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer " + TOKEN.encode() + b"\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 80\r\n\r\n")
        sock.shutdown(socket.SHUT_WR)  # the client is gone
        self.assertTrue(
            wait_until(lambda: self.srv.truncated_requests == 1),
            "the server never noticed the missing body")
        self.assertEqual(self.srv.sent, [])
        self.assertEqual(self.srv.send_attempts, 0)
        self.assertEqual(self.srv.malformed_sends, 0)
        self.assertEqual(sock.recv(4096), b"",
                         "the connection must be dropped, not answered")

    def test_a_half_delivered_body_is_not_a_message_either(self):
        sock = socket.create_connection(("127.0.0.1", self.srv.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(
            b"POST /ilink/bot/sendmessage HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer " + TOKEN.encode() + b"\r\n"
            b"Content-Length: 200\r\n\r\n"
            b'{"msg": {"client_id": "c9", "item_list": [{"type": 1, "te')
        sock.shutdown(socket.SHUT_WR)
        self.assertTrue(wait_until(lambda: self.srv.truncated_requests == 1))
        self.assertEqual(self.srv.sent, [])

    def test_a_send_without_a_message_is_refused_and_counted(self):
        status, raw = self.post(json.dumps({"base_info": {}}))
        self.assertEqual(status, 400)
        self.assertEqual(self.srv.malformed_sends, 1)
        self.assertEqual(self.srv.sent, [])
        self.assertEqual(self.srv.send_attempts, 0)

    def test_the_server_keeps_working_after_a_dropped_request(self):
        sock = socket.create_connection(("127.0.0.1", self.srv.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(b"POST /ilink/bot/sendmessage HTTP/1.1\r\n"
                     b"Authorization: Bearer " + TOKEN.encode() + b"\r\n"
                     b"Content-Length: 10\r\n\r\n")
        sock.shutdown(socket.SHUT_WR)
        self.assertTrue(wait_until(lambda: self.srv.truncated_requests == 1))
        status, _ = self.post(json.dumps({"msg": {
            "client_id": "c2",
            "item_list": [{"type": 1, "text_item": {"text": "after"}}]}}))
        self.assertEqual(status, 200)
        self.assertEqual(self.srv.sent_texts(), ["after"])

    def test_header_trace_runs_in_step_with_the_request_trace(self):
        # The differential harness zips the two lists: one entry per
        # request, same order, header names lower-cased.
        self.post(json.dumps({"msg": {
            "client_id": "c1",
            "item_list": [{"type": 1, "text_item": {"text": "a"}}]}}))
        self.post(b"{}", path="/ilink/bot/getconfig")
        self.assertEqual([t[0] for t in self.srv.trace],
                         ["ilink/bot/sendmessage", "ilink/bot/getconfig"])
        self.assertEqual(len(self.srv.htrace), len(self.srv.trace))
        for hdrs in self.srv.htrace:
            self.assertEqual(hdrs["content-type"], "application/json")
            self.assertTrue(all(k == k.lower() for k in hdrs), hdrs)
            self.assertIn("content-length", hdrs)


if __name__ == "__main__":
    unittest.main()
