#!/usr/bin/env python3
"""Tests for the keep-alive HTTP transport behind ilink.api() and for the
ILINK_BASE_URL / ILINK_CDN_BASE_URL endpoint override.

api() used to open a fresh connection per call (urllib.request.urlopen).
It now reuses HTTP/1.1 connections — but the contract callers depend on is
unchanged and pinned here against REAL sockets (a loopback HTTP server and
a self-signed TLS server, not mocks):

- the request on the wire is what urlopen sent (method, target incl. query,
  JSON body, auth headers, User-Agent, Content-Length);
- failures surface as the exception types urlopen raised (URLError for
  connect/send errors and TLS verification, HTTPError for status >= 300,
  TimeoutError for a hung response), so every existing `except` keeps
  working; a redirect is a failure, never followed (issue #21: the bot
  token must not be re-sent to a Location target);
- a connection the peer has closed is detected BEFORE the request is
  written; if the race is lost anyway, an idempotent call is retried once
  on a fresh connection while sendmessage is NEVER silently re-sent (its
  same-client_id retry belongs to the caller and its audit trail);
- anything unusual (proxy configured, other scheme, credentials in the
  URL) takes the legacy urllib path, which api() runs through
  _API_OPENER: urlopen's handlers with redirects refused;
- concurrent callers never share a connection or each other's responses.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_http_transport.py
"""
import base64
import contextlib
import datetime
import http.client
import http.server
import io
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-http-")
STATE_DIR = tempfile.mkdtemp(prefix="ilink-test-http-state-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
os.environ.setdefault("ILINK_SEND_ALLOWLIST", "*")  # test harness: allow fixture recipients
import ilink  # noqa: E402

try:
    import cryptography  # noqa: F401
    HAVE_CRYPTO = True
except ImportError:  # pragma: no cover - cryptography is a hard dependency
    HAVE_CRYPTO = False


# --------------------------------------------------------------------------
# A small real HTTP/1.1 server (optionally TLS) that records what it saw.
# --------------------------------------------------------------------------
class _HTTPD(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request, client_address):  # keep stderr quiet
        pass


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive

    def log_message(self, fmt, *args):
        pass

    def setup(self):
        super().setup()
        self.n_on_conn = 0
        self.conn_id = self.server.state.new_connection(self)

    def handle(self):
        if self.server.state.tls:  # handshake in the worker thread
            try:
                self.connection.do_handshake()
            except (OSError, ssl.SSLError):
                return
            self.server.state.note_handshake()
        super().handle()

    def do_GET(self):
        self._serve()

    do_POST = do_GET

    # -- helpers -----------------------------------------------------
    def _reply(self, status, body, ctype="application/json", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=200, extra=None):
        self._reply(status, json.dumps(obj).encode(), extra=extra)

    def _serve(self):
        st = self.server.state
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        path = self.path.split("?", 1)[0]
        rec = {"method": self.command, "target": self.path, "path": path,
               "headers": {k.lower(): v for k, v in self.headers.items()},
               "body": body, "conn": self.conn_id}
        with st.lock:
            st.requests.append(rec)
        self.n_on_conn += 1
        self._route(path, rec)
        if st.close_after_requests and self.n_on_conn >= st.close_after_requests:
            # Silent close: no "Connection: close" header, exactly what an
            # idle-timeout on the real server looks like to a pooled client.
            self.close_connection = True

    def _route(self, path, rec):
        st = self.server.state
        if path == "/hang":
            time.sleep(st.hang_secs)
            return self._json({"late": True})
        if path.startswith("/status/"):
            code = int(path.rsplit("/", 1)[1])
            return self._json({"err": code}, status=code)
        if path == "/close":
            self.close_connection = True
            return self._json({"closing": True}, extra={"Connection": "close"})
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/echo")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        if path == "/chunked":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            payload = json.dumps({"chunked": True, "pad": "y" * 300}).encode()
            for i in range(0, len(payload), 100):
                piece = payload[i:i + 100]
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
            self.wfile.write(b"0\r\n\r\n")
            return None
        if path == "/big":
            return self._json({"pad": "x" * 5000})
        if path == "/truncated":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b'{"par')
            self.wfile.flush()
            self.close_connection = True
            return None
        if path == "/garbage":
            return self._reply(200, b"not json at all")
        if path == "/http10":
            # An HTTP/1.0-style answer: body ends at close, no Content-Length.
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"http10": true}')
            return None
        return self._json({"echo": True, "method": rec["method"],
                           "target": rec["target"], "conn": rec["conn"],
                           "body": rec["body"].decode("utf-8", "replace")})


_TLS_CACHE = {}


def _tls_material():
    """A self-signed certificate valid for 127.0.0.1 only, generated once."""
    if _TLS_CACHE:
        return _TLS_CACHE
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ilink-test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None),
                           critical=True)
            .sign(key, hashes.SHA256()))
    d = tempfile.mkdtemp(prefix="ilink-test-tls-")
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    cert_path = os.path.join(d, "cert.pem")
    key_path = os.path.join(d, "key.pem")
    with open(cert_path, "wb") as f:
        f.write(cert_pem)
    with open(key_path, "wb") as f:
        f.write(key_pem)
    _TLS_CACHE.update(cert_path=cert_path, key_path=key_path,
                      cert_pem=cert_pem.decode())
    return _TLS_CACHE


class _Server:
    def __init__(self, tls=False, close_after_requests=0, hang_secs=1.0):
        self.tls = tls
        self.close_after_requests = close_after_requests
        self.hang_secs = hang_secs
        self.lock = threading.Lock()
        self.requests = []
        self.connections = 0
        self.handshakes = 0
        self.handlers = []
        self.httpd = _HTTPD(("127.0.0.1", 0), _Handler)
        self.httpd.state = self
        self.client_context = None
        if tls:
            mat = _tls_material()
            sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            sctx.load_cert_chain(mat["cert_path"], mat["key_path"])
            self.httpd.socket = sctx.wrap_socket(
                self.httpd.socket, server_side=True,
                do_handshake_on_connect=False)
            self.client_context = ssl.create_default_context(
                cadata=mat["cert_pem"])
        self.port = self.httpd.server_address[1]
        scheme = "https" if tls else "http"
        self.base_url = f"{scheme}://127.0.0.1:{self.port}"
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02},
            daemon=True)
        self.thread.start()

    def new_connection(self, handler):
        with self.lock:
            self.connections += 1
            self.handlers.append(handler)
            return self.connections

    def drop_all_connections(self):
        """Close every open connection from the server side (what an idle
        timeout on the real endpoint does to a pooled client)."""
        with self.lock:
            handlers = list(self.handlers)
        for h in handlers:
            try:
                h.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def note_handshake(self):
        with self.lock:
            self.handshakes += 1

    def paths(self):
        with self.lock:
            return [r["path"] for r in self.requests]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _wait_until(pred, timeout=3.0, step=0.005):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def _pooled_conn():
    with ilink._POOL._lock:
        return ilink._POOL._idle[0][1] if ilink._POOL._idle else None


class TransportCase(unittest.TestCase):
    """Points ilink.BASE_URL at a private local server for each test."""
    TLS = False
    SERVER_KW = {}

    def setUp(self):
        self.srv = _Server(tls=self.TLS, **self.SERVER_KW)
        self.addCleanup(self.srv.close)
        saved = {a: getattr(ilink, a) for a in (
            "BASE_URL", "_ssl_ctx", "_proxy_applies", "_peer_closed",
            "HTTP_IDLE_REUSE_SECS", "HTTP_POOL_MAX_IDLE",
            "API_MAX_RESPONSE_BYTES")}
        self._stats0 = dict(ilink.HTTP_STATS)

        def restore():
            ilink._POOL.clear()
            for a, v in saved.items():
                setattr(ilink, a, v)
        self.addCleanup(restore)
        ilink.BASE_URL = self.srv.base_url
        ilink._proxy_applies = lambda scheme, netloc: False
        if self.TLS:
            ilink._ssl_ctx = self.srv.client_context
        ilink._POOL.clear()

    def stat(self, name):
        return ilink.HTTP_STATS[name] - self._stats0[name]

    def call(self, path="echo", body=None, method="POST", timeout=5, token="T"):
        return ilink.api(method, path, body, token=token, timeout=timeout)

    def paths(self):
        return self.srv.paths()


# --------------------------------------------------------------------------
class RequestOnTheWireTests(TransportCase):
    def test_request_matches_what_urlopen_sent(self):
        out = self.call("ilink/bot/getconfig", {"a": 1, "名": "é"}, token="TOK")
        self.assertTrue(out["echo"])
        rec = self.srv.requests[0]
        self.assertEqual(rec["method"], "POST")
        self.assertEqual(rec["path"], "/ilink/bot/getconfig")
        self.assertEqual(json.loads(rec["body"]), {"a": 1, "名": "é"})
        h = rec["headers"]
        self.assertEqual(h["authorization"], "Bearer TOK")
        self.assertEqual(h["authorizationtype"], "ilink_bot_token")
        self.assertEqual(h["content-type"], "application/json")
        self.assertEqual(h["content-length"], str(len(rec["body"])))
        self.assertTrue(base64.b64decode(h["x-wechat-uin"]).isdigit())
        self.assertTrue(h["user-agent"].startswith("Python-urllib/"))
        self.assertEqual(h["accept-encoding"], "identity")
        self.assertEqual(h["host"], f"127.0.0.1:{self.srv.port}")

    def test_get_keeps_the_query_string_and_sends_no_body(self):
        self.call("ilink/bot/get_bot_qrcode?bot_type=3&x=a%20b", method="GET",
                  token=None)
        rec = self.srv.requests[0]
        self.assertEqual(rec["method"], "GET")
        self.assertEqual(rec["target"], "/ilink/bot/get_bot_qrcode?bot_type=3&x=a%20b")
        self.assertEqual(rec["body"], b"")
        self.assertNotIn("authorization", rec["headers"])

    def test_every_call_gets_a_fresh_uin_header(self):
        for _ in range(5):
            self.call()
        uins = {r["headers"]["x-wechat-uin"] for r in self.srv.requests}
        self.assertGreater(len(uins), 1)


class ReuseTests(TransportCase):
    def test_sequential_calls_share_one_connection(self):
        for _ in range(6):
            self.assertTrue(self.call()["echo"])
        self.assertEqual(self.srv.connections, 1)
        self.assertEqual(self.stat("connects"), 1)
        self.assertEqual(self.stat("reused"), 5)
        self.assertEqual({r["conn"] for r in self.srv.requests}, {1})

    def test_server_connection_close_is_honoured(self):
        self.call("close")
        self.assertIsNone(_pooled_conn())  # not pooled
        self.call()
        self.assertEqual(self.srv.connections, 2)

    def test_http10_style_answer_is_not_pooled(self):
        self.assertEqual(self.call("http10"), {"http10": True})
        self.assertIsNone(_pooled_conn())
        self.assertTrue(self.call()["echo"])

    def test_idle_cap_closes_instead_of_reusing(self):
        ilink.HTTP_IDLE_REUSE_SECS = 0
        for _ in range(3):
            self.call()
            time.sleep(0.01)
        self.assertEqual(self.srv.connections, 3)

    def test_chunked_response(self):
        out = self.call("chunked")
        self.assertTrue(out["chunked"])
        self.assertEqual(len(out["pad"]), 300)
        self.assertIsNotNone(_pooled_conn())  # chunked keeps the connection

    def test_timeout_is_applied_per_call_on_a_reused_connection(self):
        self.call(timeout=30)
        self.srv.hang_secs = 1.5
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.call("hang", timeout=0.3)
        self.assertLess(time.monotonic() - started, 1.2)


class DelayedAckTests(TransportCase):
    """The test server writes response headers and body in two send()
    calls on a Nagle-enabled socket — the pattern that stalls a client
    on a PERSISTENT connection for the 40 ms delayed-ACK timer
    (measured: 44 ms per request vs 0.25 ms). The pool must not turn a
    handshake saving into that stall."""

    def test_quickack_is_armed_after_the_request_is_written(self):
        calls = []
        real = ilink._quickack
        ilink._quickack = lambda sock: (calls.append(
            ("armed", sock is not None)), real(sock))
        self.addCleanup(setattr, ilink, "_quickack", real)
        self.call()
        self.call()
        self.assertEqual(calls, [("armed", True), ("armed", True)])

    @unittest.skipUnless(hasattr(socket, "TCP_QUICKACK"), "Linux-only kernel flag")
    def test_reused_connection_does_not_stall_on_delayed_ack(self):
        self.call()  # connect
        samples = []
        for _ in range(25):
            t = time.perf_counter()
            self.call()
            samples.append((time.perf_counter() - t) * 1000)
        samples.sort()
        median = samples[len(samples) // 2]
        # 44 ms without the flag, well under 5 ms with it; the bound is
        # loose on purpose (loaded CI) yet far below the stall.
        self.assertLess(median, 20.0, f"median {median:.1f} ms: {samples}")
        self.assertEqual(self.srv.connections, 1)

    def test_quickack_failure_is_harmless(self):
        class Sock:
            def setsockopt(self, *a):
                raise OSError("not supported")

        with mock.patch.object(ilink, "_TCP_QUICKACK", 12345):  # any platform
            ilink._quickack(Sock())  # must not raise
            ilink._quickack(None)


class ErrorSemanticsTests(TransportCase):
    def test_http_error_statuses_are_httperror(self):
        for code in (400, 401, 403, 404, 429, 500, 502, 503):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self.call(f"status/{code}")
            e = cm.exception
            self.assertEqual(e.code, code)
            self.assertEqual(json.loads(e.read()), {"err": code})
            self.assertIn(str(code), str(e))
            self.assertIsNotNone(e.headers)

    def test_connection_survives_an_error_status(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.call("status/500")
        self.assertTrue(self.call()["echo"])
        self.assertEqual(self.srv.connections, 1)

    def test_connection_refused_is_urlerror(self):
        self.srv.close()  # nothing listens on the port any more
        with self.assertRaises(urllib.error.URLError) as cm:
            self.call(timeout=2)
        self.assertIsInstance(cm.exception.reason, OSError)
        # The transient-upload classifier keys on exactly this type.
        self.assertTrue(ilink._is_transient_upload_error(cm.exception))

    def test_hung_response_raises_timeout_and_pool_stays_clean(self):
        self.srv.hang_secs = 1.0
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.call("hang", timeout=0.3)
        self.assertLess(time.monotonic() - started, 0.9)
        self.assertIsNone(_pooled_conn())  # a timed-out connection is dropped
        self.assertTrue(self.call()["echo"])

    def test_truncated_body_is_incompleteread_and_connection_dropped(self):
        with self.assertRaises(http.client.IncompleteRead):
            self.call("truncated")
        self.assertIsNone(_pooled_conn())
        self.assertTrue(self.call()["echo"])

    def test_non_json_body_is_valueerror_and_connection_still_pooled(self):
        with self.assertRaises(ValueError):
            self.call("garbage")
        self.assertIsNotNone(_pooled_conn())
        self.assertTrue(self.call()["echo"])
        self.assertEqual(self.srv.connections, 1)

    def test_response_size_cap(self):
        ilink.API_MAX_RESPONSE_BYTES = 1000
        with self.assertRaises(ValueError) as cm:
            self.call("big")
        self.assertIn("larger than", str(cm.exception))
        self.assertIsNone(_pooled_conn())
        ilink.API_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
        self.assertEqual(len(self.call("big")["pad"]), 5000)


class StaleConnectionTests(TransportCase):
    SERVER_KW = {"close_after_requests": 1}

    def _pool_one_dead_connection(self):
        """One call, after which the server silently closes the TCP
        connection: the pool now holds a connection whose peer is gone."""
        self.assertTrue(self.call()["echo"])
        conn = _pooled_conn()
        self.assertIsNotNone(conn)
        self.assertTrue(_wait_until(lambda: ilink._peer_closed(conn.sock)),
                        "server never closed the idle connection")
        return conn

    def test_closed_idle_connection_is_detected_before_sending(self):
        self._pool_one_dead_connection()
        self.assertTrue(self.call()["echo"])
        # Not even a failed attempt: the probe found the dead connection.
        self.assertEqual(self.stat("retried"), 0)
        self.assertEqual(self.stat("connects"), 2)
        self.assertEqual(len(self.srv.requests), 2)

    def test_lost_race_is_retried_once_for_an_idempotent_call(self):
        self._pool_one_dead_connection()
        ilink._peer_closed = lambda sock: False  # the race: probe says alive
        self.assertTrue(self.call("ilink/bot/getconfig", {})["echo"])
        self.assertEqual(self.stat("retried"), 1)
        # The dead attempt never reached a handler: exactly two requests
        # were ever processed (the first call and the retried one).
        self.assertEqual(self.paths(), ["/echo", "/ilink/bot/getconfig"])

    def test_the_retry_never_draws_another_possibly_dead_connection(self):
        # Two idle connections, both closed by the server behind our back:
        # the retry must open a FRESH connection, not take the second
        # corpse out of the pool and fail with it.
        self.srv.close_after_requests = 0
        self.srv.hang_secs = 0.3
        barrier = threading.Barrier(2)

        def slow():
            barrier.wait(5)
            self.call("hang")

        ts = [threading.Thread(target=slow) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(len(ilink._POOL._idle), 2)
        conns = [c for _, c, _ in ilink._POOL._idle]
        self.srv.drop_all_connections()
        self.assertTrue(_wait_until(
            lambda: all(ilink._peer_closed(c.sock) for c in conns)))
        ilink._peer_closed = lambda sock: False  # lose the race twice over
        self.assertTrue(self.call("ilink/bot/getconfig", {})["echo"])
        self.assertEqual(self.stat("retried"), 1)

    def test_sendmessage_is_never_silently_retried(self):
        self._pool_one_dead_connection()
        ilink._peer_closed = lambda sock: False
        body = {"msg": {"client_id": "muse-wechat-x", "to_user_id": "u"}}
        with self.assertRaises((ConnectionError, OSError,
                                http.client.HTTPException,
                                urllib.error.URLError)):
            self.call("ilink/bot/sendmessage", body)
        self.assertEqual(self.stat("retried"), 0)
        self.assertNotIn("/ilink/bot/sendmessage", self.paths())
        # The dead connection was discarded, not returned to the pool, so
        # the CALLER's own same-client_id retry gets a fresh connection.
        self.assertIsNone(_pooled_conn())
        self.assertTrue(self.call("ilink/bot/sendmessage", body)["echo"])
        self.assertEqual(self.paths().count("/ilink/bot/sendmessage"), 1)

    def test_fresh_connection_failures_are_not_retried(self):
        # No pooled connection: a failure here is the caller's to handle.
        self.srv.hang_secs = 1.0
        with self.assertRaises(TimeoutError):
            self.call("hang", timeout=0.2)
        self.assertEqual(self.stat("retried"), 0)

    def test_a_timeout_on_a_reused_connection_is_not_a_stale_connection(self):
        # A slow server is not a dead connection: retrying would double the
        # wait and could process the request twice. One attempt, one error.
        self.srv.close_after_requests = 0
        self.call()
        self.assertIsNotNone(_pooled_conn())
        self.srv.hang_secs = 1.0
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.call("hang", timeout=0.3)
        self.assertLess(time.monotonic() - started, 0.9)
        self.assertEqual(self.stat("retried"), 0)
        self.assertEqual(self.paths().count("/hang"), 1)


class PeerClosedProbeTests(unittest.TestCase):
    def _pair(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        return a, b

    def test_idle_open_socket_is_alive(self):
        a, _ = self._pair()
        self.assertFalse(ilink._peer_closed(a))

    def test_peer_close_is_detected(self):
        a, b = self._pair()
        b.close()
        self.assertTrue(ilink._peer_closed(a))

    def test_unexpected_bytes_make_it_unusable(self):
        a, b = self._pair()
        b.sendall(b"HTTP/1.1 200 junk")
        self.assertTrue(ilink._peer_closed(a))

    def test_closed_local_socket_is_unusable(self):
        a, _ = self._pair()
        a.close()
        self.assertTrue(ilink._peer_closed(a))

    @unittest.skipUnless(hasattr(__import__("select"), "poll"), "no select.poll here")
    def test_select_fallback_agrees_when_poll_is_missing(self):
        import select
        a, b = self._pair()
        real_poll = select.poll
        del select.poll
        try:
            self.assertFalse(ilink._peer_closed(a))
            b.close()
            self.assertTrue(ilink._peer_closed(a))
        finally:
            select.poll = real_poll


class LegacyPathTests(TransportCase):
    def test_redirect_is_refused_on_the_pool_path(self):
        # Issue #21: a 302 is never followed, so the bearer token is never
        # re-sent to the Location target. The pool meets the 302 first and
        # raises HTTPError; nothing is replayed and /echo is never contacted.
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.call("redirect")
        self.assertEqual(cm.exception.code, 302)
        self.assertEqual(self.stat("legacy"), 0)
        self.assertEqual(self.paths(), ["/redirect"])

    def test_redirect_is_refused_on_the_legacy_path(self):
        # The same rule when api() takes the legacy urllib path (a proxy,
        # userinfo or another scheme): _API_OPENER refuses the redirect.
        # Pin a proxy-free opener so the test is hermetic, as urlopen's
        # global opener would otherwise snapshot the environment's proxies.
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), ilink._NoRedirectHandler())
        ilink._proxy_applies = lambda scheme, netloc: True
        with mock.patch.object(ilink, "_API_OPENER", opener):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self.call("redirect")
        self.assertEqual(cm.exception.code, 302)
        self.assertEqual(self.stat("legacy"), 1)
        self.assertEqual(self.paths(), ["/redirect"])

    def test_api_opener_carries_the_no_redirect_handler(self):
        self.assertTrue(any(isinstance(h, ilink._NoRedirectHandler)
                            for h in ilink._API_OPENER.handlers))

    def test_proxy_configured_takes_the_legacy_path(self):
        seen = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"via": "legacy"}'

        def fake_open(req, timeout=None):
            seen["req"] = req
            seen["timeout"] = timeout
            return Resp()

        ilink._proxy_applies = lambda scheme, netloc: True
        with mock.patch.object(ilink._API_OPENER, "open", fake_open):
            out = self.call("ilink/bot/getconfig", {"k": "v"}, token="TOK",
                            timeout=17)
        self.assertEqual(out, {"via": "legacy"})
        req = seen["req"]
        self.assertEqual(seen["timeout"], 17)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, self.srv.base_url + "/ilink/bot/getconfig")
        self.assertEqual(json.loads(req.data), {"k": "v"})
        self.assertEqual(req.get_header("Authorization"), "Bearer TOK")
        self.assertEqual(req.get_header("Authorizationtype"), "ilink_bot_token")
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertEqual(self.stat("legacy"), 1)
        self.assertEqual(self.srv.connections, 0)  # the pool was bypassed

    def test_unsupported_scheme_takes_the_legacy_path(self):
        ilink.BASE_URL = "ftp://example.invalid"
        called = {}

        def fake_open(req, timeout=None):
            called["url"] = req.full_url
            raise urllib.error.URLError("stub")

        with mock.patch.object(ilink._API_OPENER, "open", fake_open):
            with self.assertRaises(urllib.error.URLError):
                self.call("x")
        self.assertEqual(called["url"], "ftp://example.invalid/x")

    def test_userinfo_in_the_url_takes_the_legacy_path(self):
        ilink.BASE_URL = f"http://u:p@127.0.0.1:{self.srv.port}"
        with mock.patch.object(ilink._API_OPENER, "open",
                               side_effect=urllib.error.URLError("stub")) as m:
            with self.assertRaises(urllib.error.URLError):
                self.call("x")
        self.assertEqual(m.call_count, 1)


class ProxyDecisionTests(unittest.TestCase):
    """_proxy_applies() must agree with what urllib's ProxyHandler would
    do. Pinned against the ENVIRONMENT rules only (getproxies_environment /
    proxy_bypass_environment) so a developer's Windows registry proxy
    cannot change the outcome."""

    @contextlib.contextmanager
    def env(self, **extra):
        clean = {k: v for k, v in os.environ.items()
                 if "proxy" not in k.lower()}
        clean.update(extra)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, clean, clear=True))
            stack.enter_context(mock.patch.object(
                urllib.request, "getproxies",
                urllib.request.getproxies_environment))
            stack.enter_context(mock.patch.object(
                urllib.request, "proxy_bypass",
                urllib.request.proxy_bypass_environment))
            yield

    def test_no_proxy_configured(self):
        with self.env():
            self.assertFalse(ilink._proxy_applies("https", "ilinkai.weixin.qq.com"))

    def test_proxy_configured_for_the_scheme(self):
        with self.env(https_proxy="http://proxy.invalid:3128"):
            self.assertTrue(ilink._proxy_applies("https", "ilinkai.weixin.qq.com"))
            self.assertFalse(ilink._proxy_applies("http", "ilinkai.weixin.qq.com"))

    def test_no_proxy_exempts_a_host(self):
        with self.env(https_proxy="http://proxy.invalid:3128",
                      no_proxy="127.0.0.1,.internal.example"):
            self.assertFalse(ilink._proxy_applies("https", "127.0.0.1:8443"))
            self.assertFalse(ilink._proxy_applies("https", "a.internal.example"))
            self.assertTrue(ilink._proxy_applies("https", "ilinkai.weixin.qq.com"))

    def test_undeterminable_means_proxy(self):
        with mock.patch.object(urllib.request, "getproxies",
                               side_effect=RuntimeError("boom")):
            self.assertTrue(ilink._proxy_applies("https", "h"))


class ConcurrencyTests(TransportCase):
    def test_threads_never_share_a_connection_or_a_response(self):
        errors = []
        n_threads, n_calls = 8, 25

        def worker(tid):
            try:
                for i in range(n_calls):
                    tag = f"{tid}-{i}"
                    out = self.call("echo", {"tag": tag})
                    if json.loads(out["body"])["tag"] != tag:
                        errors.append(f"crossed response for {tag}")
            except Exception as e:  # noqa: BLE001
                errors.append(f"{type(e).__name__}: {e}")

        threads = [threading.Thread(target=worker, args=(t,))
                   for t in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(len(self.srv.requests), n_threads * n_calls)
        # Connections are reused (the idle cap may evict and reopen some,
        # so there is no tight bound — but far fewer than one per call).
        self.assertLess(self.srv.connections, n_threads * n_calls // 2)
        self.assertLessEqual(len(ilink._POOL._idle), ilink.HTTP_POOL_MAX_IDLE)

    def test_pool_never_keeps_more_than_the_idle_cap(self):
        ilink.HTTP_POOL_MAX_IDLE = 2
        barrier = threading.Barrier(5)
        errs = []

        def worker():
            try:
                barrier.wait(5)
                self.call()
            except Exception as e:  # noqa: BLE001
                errs.append(e)

        ts = [threading.Thread(target=worker) for _ in range(5)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(errs, [])
        self.assertLessEqual(len(ilink._POOL._idle), 2)


class PoolUnitTests(unittest.TestCase):
    def test_default_tls_context_verifies_certificates_and_hostnames(self):
        saved = ilink._ssl_ctx
        self.addCleanup(setattr, ilink, "_ssl_ctx", saved)
        ilink._ssl_ctx = None
        ctx = ilink._ssl_context()
        self.assertIs(ctx.check_hostname, True)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertIs(ilink._ssl_context(), ctx)  # built once, then cached

    def test_fork_child_abandons_connections_without_closing_them(self):
        pool = ilink._ConnPool()

        class Conn:
            sock = object()
            closed = False

            def close(self):
                self.closed = True

        c = Conn()
        pool._idle.append((("http", "h", 80), c, time.monotonic()))
        pool._after_fork_in_child()
        self.assertEqual(pool._idle, [])
        self.assertFalse(c.closed)  # the parent's socket must stay intact
        self.assertTrue(pool._lock.acquire(False))  # lock is usable again
        pool._lock.release()

    def test_take_matches_the_key_and_clear_closes_the_rest(self):
        pool = ilink._ConnPool()

        class Conn:
            def __init__(self):
                self.sock = socket.socket()
                self.closed = False

            def close(self):
                self.closed = True
                self.sock.close()

        a, b = Conn(), Conn()
        pool.give(("http", "a", 1), a)
        pool.give(("http", "b", 1), b)
        self.assertIs(pool.take(("http", "missing", 1)), None)
        with mock.patch.object(ilink, "_peer_closed", lambda s: False):
            self.assertIs(pool.take(("http", "b", 1)), b)
        self.assertFalse(a.closed)
        pool.clear()
        self.assertTrue(a.closed)
        b.close()  # taken out of the pool: the test owns it now


# --------------------------------------------------------------------------
@unittest.skipUnless(HAVE_CRYPTO, "needs cryptography to mint a test certificate")
class TlsTransportTests(TransportCase):
    TLS = True

    def test_https_roundtrip_and_reuse_over_one_handshake(self):
        for _ in range(5):
            self.assertTrue(self.call("ilink/bot/getupdates", {"b": 1})["echo"])
        self.assertEqual(self.srv.handshakes, 1)
        self.assertEqual(self.srv.connections, 1)
        self.assertEqual(self.stat("reused"), 4)

    def test_closed_tls_connection_is_detected(self):
        self.srv.close_after_requests = 1
        self.assertTrue(self.call()["echo"])
        conn = _pooled_conn()
        self.assertTrue(_wait_until(lambda: ilink._peer_closed(conn.sock)))
        self.assertTrue(self.call()["echo"])
        self.assertEqual(self.stat("retried"), 0)
        self.assertEqual(self.srv.handshakes, 2)

    def test_untrusted_certificate_is_a_urlerror_not_a_silent_success(self):
        ilink._ssl_ctx = ssl.create_default_context()  # knows no test CA
        with self.assertRaises(urllib.error.URLError) as cm:
            self.call()
        self.assertIsInstance(cm.exception.reason, ssl.SSLCertVerificationError)
        self.assertEqual(len(self.srv.requests), 0)  # nothing was sent

    def test_hostname_mismatch_is_refused(self):
        # The certificate only names 127.0.0.1; reaching it as "localhost"
        # must fail verification (hostname checking is on).
        ilink.BASE_URL = f"https://localhost:{self.srv.port}"
        with self.assertRaises(urllib.error.URLError) as cm:
            self.call()
        self.assertIsInstance(cm.exception.reason, ssl.SSLCertVerificationError)

    def test_tls_error_after_reuse_is_still_classified(self):
        self.assertTrue(self.call()["echo"])
        with self.assertRaises(urllib.error.HTTPError):
            self.call("status/503")
        self.assertTrue(self.call()["echo"])
        self.assertEqual(self.srv.handshakes, 1)


# --------------------------------------------------------------------------
class EndpointOverrideTests(unittest.TestCase):
    VAR = "ILINK_BASE_URL"

    def resolve(self, value, default="https://default.example"):
        env = {k: v for k, v in os.environ.items() if k != self.VAR}
        if value is not None:
            env[self.VAR] = value
        with mock.patch.dict(os.environ, env, clear=True):
            return ilink._endpoint_from_env(self.VAR, default)

    def refuse(self, value):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                self.resolve(value)
        self.assertEqual(cm.exception.code, 2, value)
        self.assertIn(f"ILINK_ENDPOINT_INVALID:{self.VAR}:", err.getvalue())
        return err.getvalue()

    def test_unset_and_blank_mean_default(self):
        self.assertEqual(self.resolve(None), "https://default.example")
        self.assertEqual(self.resolve(""), "https://default.example")
        self.assertEqual(self.resolve("   "), "https://default.example")

    def test_accepted_forms(self):
        for given, want in (
            ("https://gw.example", "https://gw.example"),
            ("https://gw.example/", "https://gw.example"),
            (" https://gw.example:8443/a/b/ ", "https://gw.example:8443/a/b"),
            ("http://127.0.0.1:8080", "http://127.0.0.1:8080"),
            ("http://127.9.9.9", "http://127.9.9.9"),
            ("http://[::1]:9", "http://[::1]:9"),
            ("http://localhost:5000/cdn", "http://localhost:5000/cdn"),
            ("HTTPS://GW.EXAMPLE/Path", "https://gw.example/Path"),
        ):
            self.assertEqual(self.resolve(given), want, given)

    def test_refused_forms_are_fatal_not_ignored(self):
        for bad in (
            "http://example.com",            # plain http off the loopback
            "http://10.0.0.5",
            "http://localhost.evil.example",
            "ftp://example.com",
            "file:///etc/passwd",
            "gw.example",                    # no scheme
            "localhost:8080",
            "https://",
            "https://user:pw@gw.example",    # token must not ride in userinfo
            "https://gw.example?x=1",
            "https://gw.example#frag",
            "https://gw.example:99999",
            "https://gw.example:abc",
        ):
            self.refuse(bad)

    def test_the_message_names_the_reason(self):
        self.assertIn("loopback", self.refuse("http://example.com"))
        self.assertIn("userinfo", self.refuse("https://u:p@gw.example"))

    def test_module_level_fail_closed_in_a_fresh_interpreter(self):
        env = dict(os.environ)
        env["ILINK_DATA_DIR"] = tempfile.mkdtemp(prefix="ilink-ep-")
        env["PYTHONPATH"] = ROOT
        env["ILINK_BASE_URL"] = "http://example.com"
        r = subprocess.run([sys.executable, "-c", "import ilink"], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("ILINK_ENDPOINT_INVALID:ILINK_BASE_URL:", r.stderr)
        env["ILINK_BASE_URL"] = "https://gw.example/"
        env["ILINK_CDN_BASE_URL"] = "http://127.0.0.1:7/cdn"
        r = subprocess.run(
            [sys.executable, "-c",
             "import ilink; print(ilink.BASE_URL, ilink.CDN_BASE_URL)"],
            env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["https://gw.example",
                                            "http://127.0.0.1:7/cdn"])
        env["ILINK_CDN_BASE_URL"] = "http://cdn.example"
        r = subprocess.run([sys.executable, "-c", "import ilink"], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn("ILINK_ENDPOINT_INVALID:ILINK_CDN_BASE_URL:", r.stderr)

    def test_default_endpoints_are_the_production_hosts(self):
        self.assertEqual(ilink.DEFAULT_BASE_URL, "https://ilinkai.weixin.qq.com")
        self.assertEqual(ilink.DEFAULT_CDN_BASE_URL,
                         "https://novac2c.cdn.weixin.qq.com/c2c")


if __name__ == "__main__":
    unittest.main()
