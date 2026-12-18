#!/usr/bin/env python3
"""A faithful in-process mock of the iLink HTTP API (stdlib only).

Used by the benchmarks and the simulation/chaos experiments in this
directory. It is deliberately NOT a unit-test stub: it speaks real
HTTP/1.1 over loopback (keep-alive capable), models long polling, the
server-side ``client_id`` dedupe, bot-message echoes, typing tickets,
the media CDN (upload + Range download) and — importantly for latency
experiments — the cost of *new connections* versus *requests on a warm
connection*, so connection reuse shows up in measurements the way it
would against a real TLS endpoint.

Latency model (all optional, default 0):
  rtt_ms      every request waits this long before it is answered
              (one network round trip)
  connect_ms  every NEW TCP connection waits this long before its
              first request is read (TCP + TLS handshake round trips)

Fault injection (``faults``): a dict path -> list of fault names that
are consumed one per request, in order:
  "drop_before"  close the socket without processing the request
  "drop_after"   PROCESS the request, then close without replying
                 (the dangerous "server accepted it but no receipt"
                 case the send ledger exists for)
  "http500"      answer 500
  "code:-14"     answer {"code": -14} (token expired)
  "slow:<secs>"  sleep before processing
  "raw:<body>"   answer 200 with exactly <body> (any JSON shape, or none)
  "nomsgid", "ret-2", "ret-2+id"   the send-receipt ambiguities
"""
import base64
import http.server
import json
import socket
import socketserver
import threading
import time
import urllib.parse


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256

    def __init__(self, addr, handler, mock):
        self.mock = mock
        super().__init__(addr, handler)

    def get_request(self):
        sock, addr = super().get_request()
        m = self.mock
        if m.nodelay:
            # What a real HTTP server does: without it, http.server's
            # two-write responses (headers, then body) hit Nagle +
            # delayed ACK and stall 40 ms per request on a persistent
            # connection (a fresh connection hides it: its first
            # segments are ACKed at once). See MockILink(nodelay=...).
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        with m.cond:
            m.connections += 1
        if m.connect_ms:
            # Emulate TCP+TLS handshake round trips on a new connection.
            time.sleep(m.connect_ms / 1000.0)
        return sock, addr

    def handle_error(self, request, client_address):  # keep stderr quiet
        pass


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive

    def log_message(self, fmt, *args):
        pass

    # -- plumbing ----------------------------------------------------
    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(n) if n else b""
        # Fewer bytes than announced = the peer went away mid-request.
        self.body_truncated = len(data) < n
        return data

    def _reply(self, status, body=b"", headers=None, ctype="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, status=200, headers=None):
        try:
            body = json.dumps(obj, ensure_ascii=False).encode()
        except UnicodeEncodeError:
            # A hostile payload (a lone surrogate) cannot be written as
            # raw UTF-8; the escaped form is what a real server sends.
            body = json.dumps(obj, ensure_ascii=True).encode()
        self._reply(status, body, headers)

    def _drop(self):
        self.close_connection = True
        try:
            self.connection.shutdown(2)
        except OSError:
            pass
        self.connection.close()

    def do_POST(self):
        self._dispatch()

    def do_GET(self):
        self._dispatch()

    def _dispatch(self):
        m = self.server.mock
        body = self._read_body()
        if self.body_truncated:
            # The client died (or gave up) between the headers and the
            # body — a SIGKILL in the chaos storms lands there now and
            # then. A real server never acts on half a request; treating
            # the empty remainder as an empty message made this harness
            # record a phantom send (`text: None`).
            with m.cond:
                m.truncated_requests += 1
            return self._drop()
        path = urllib.parse.urlparse(self.path).path.lstrip("/")
        t_in = time.perf_counter()
        with m.cond:
            m.requests += 1
            # What the client put on the wire, in arrival order (raw JSON
            # for the API; just the size for bulk CDN bodies). The
            # differential tests compare these across implementations.
            m.trace.append((path, self.headers.get("Authorization"),
                            body if path.startswith("ilink/") else len(body)))
            # Same index as the trace entry. The differential harness
            # compares the header NAMES (and a few fixed values) so an
            # added or dropped header cannot slip through unnoticed.
            m.htrace.append({k.lower(): v for k, v in self.headers.items()})
            fault = None
            plan = m.faults.get(path)
            if plan:
                fault = plan.pop(0)
        if fault and fault.startswith("slow:"):
            time.sleep(float(fault.split(":", 1)[1]))
            fault = None
        if fault == "drop_before":
            m._note(path, t_in, "fault:drop_before")
            return self._drop()
        if m.rtt_ms:
            time.sleep(m.rtt_ms / 1000.0)
        if fault == "http500":
            m._note(path, t_in, "fault:http500")
            return self._json({"error": "boom"}, status=500)
        if fault and fault.startswith("code:"):
            n = int(fault.split(":", 1)[1])
            m._note(path, t_in, f"fault:code{n}")
            return self._json({"code": n, "errmsg": "session expired"
                               if n == -14 else "application error"})
        if fault and fault.startswith("raw:"):
            # A 200 whose body is exactly what follows "raw:" - valid JSON
            # of the wrong shape, or not JSON at all: the envelope fuzz.
            m._note(path, t_in, "fault:raw")
            return self._reply(200, fault[4:].encode("utf-8"))
        if fault == "nomsgid":
            # Success code, no message_id: the "silent drop" signature.
            m._note(path, t_in, "fault:nomsgid")
            return self._json({"code": 0})
        if fault == "ret-2":
            # The stale-context_token signature: nothing was accepted.
            m._note(path, t_in, "fault:ret-2")
            return self._json({"code": 0, "ret": -2, "errmsg": "prepare failed"})
        try:
            payload = json.loads(body) if body and path.startswith("ilink/") else None
        except ValueError:
            return self._json({"code": -1, "errmsg": "bad json"}, status=400)
        handler = getattr(m, "_h_" + path.replace("/", "_"), None)
        if handler is None and path.startswith("cdn/"):
            handler = getattr(m, "_h_" + path.split("/", 1)[0] + "_" + path.split("/")[1], None)
        if handler is None:
            m._note(path, t_in, "404")
            return self._json({"code": -1, "errmsg": "no such endpoint"}, status=404)
        result = handler(self, payload, body)
        if fault == "ret-2+id" and isinstance(result, dict):
            # Accepted (recorded) yet flagged ret=-2: whether that means
            # "delivered" is exactly the ambiguity the client must not
            # resolve by sending a second bubble.
            result = dict(result, ret=-2, errmsg="prepare failed")
        if fault == "drop_after":
            m._note(path, t_in, "fault:drop_after")
            return self._drop()
        if result is not None:  # handler replied itself when it returns None
            self._json(result)


class MockILink:
    def __init__(self, rtt_ms=0.0, connect_ms=0.0, longpoll_s=2.0,
                 bot_token="tok-bench", echo_delay_s=None, host="127.0.0.1",
                 nodelay=True):
        """nodelay=True (default) models a competent server. nodelay=False
        keeps http.server's naive pattern — response headers and body in
        two send() calls on a Nagle-enabled socket — which is a stress
        scenario for any client that reuses connections (see ilink.py
        _quickack)."""
        self.nodelay = nodelay
        self.rtt_ms = rtt_ms
        self.connect_ms = connect_ms
        self.longpoll_s = longpoll_s
        self.bot_token = bot_token
        self.echo_delay_s = echo_delay_s
        self.cond = threading.Condition()
        self.inbox = []            # [(seq, msg)]
        self.seq = 0
        self.next_msg_id = 1000
        self.sent = []             # accepted sendmessage payloads (deduped)
        self.by_client_id = {}     # client_id -> message_id (server dedupe)
        self.send_attempts = 0     # every sendmessage request that was processed
        self.typing = []           # [(t, ticket, status)]
        self.served = []           # [(t, n_msgs, cursor)]
        self.getupdates_calls = [] # [(t, cursor_in)]
        self.log = []              # [(t, path, note)]
        self.blobs = {}
        self.connections = 0
        self.requests = 0
        self.truncated_requests = 0  # peer vanished before the body arrived
        self.malformed_sends = 0     # sendmessage without a msg object
        self.trace = []            # [(path, authorization, raw body | size)]
        self.htrace = []           # parallel to trace: {lower-cased header: value}
        self.faults = {}
        self.dedupe = True
        self._stop = False
        self._srv = _Server((host, 0), _Handler, self)
        self.port = self._srv.server_address[1]
        self.url = f"http://{host}:{self.port}"
        self._thread = None

    # -- lifecycle ---------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._srv.serve_forever,
                                        kwargs={"poll_interval": 0.05},
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop = True
        with self.cond:
            self.cond.notify_all()
        self._srv.shutdown()
        self._srv.server_close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()

    # -- helpers -----------------------------------------------------
    def _note(self, path, t, note=""):
        with self.cond:
            self.log.append((t, path, note))

    def set_faults(self, path, *faults):
        with self.cond:
            self.faults[path] = list(faults)

    def inject(self, from_user="owner-1", text="hello", context_token=None,
               message_id=None, item_list=None, message_type=1, extra=None):
        """Queue an inbound message; wakes any long poll. Returns its id."""
        with self.cond:
            self.seq += 1
            if message_id is None:
                self.next_msg_id += 1
                message_id = self.next_msg_id
            msg = {
                "message_id": message_id,
                "message_type": message_type,
                "from_user_id": from_user,
                "context_token": context_token or f"ctx-{from_user}-{self.seq}",
                "item_list": item_list if item_list is not None else
                [{"type": 1, "text_item": {"text": text}}],
            }
            if extra:
                msg.update(extra)
            self.inbox.append((self.seq, msg))
            self.cond.notify_all()
        return message_id

    def inject_many(self, n, from_user="owner-1", text_fmt="msg {i}"):
        with self.cond:
            for i in range(n):
                self.seq += 1
                self.next_msg_id += 1
                self.inbox.append((self.seq, {
                    "message_id": self.next_msg_id, "message_type": 1,
                    "from_user_id": from_user,
                    "context_token": f"ctx-{from_user}-{self.seq}",
                    "item_list": [{"type": 1, "text_item":
                                   {"text": text_fmt.format(i=i)}}]}))
            self.cond.notify_all()

    # -- iLink handlers ----------------------------------------------
    def _auth_ok(self, h):
        return h.headers.get("Authorization") == f"Bearer {self.bot_token}"

    def _h_ilink_bot_getupdates(self, h, p, raw):
        if not self._auth_ok(h):
            return {"code": -14, "errmsg": "bad token"}
        cur = int(((p or {}).get("get_updates_buf") or "c0")[1:] or 0)
        t_call = time.perf_counter()
        deadline = t_call + self.longpoll_s
        with self.cond:
            self.getupdates_calls.append((t_call, cur))
            while True:
                batch = [(s, m) for s, m in self.inbox if s > cur][:2000]
                if batch or self._stop:
                    break
                left = deadline - time.perf_counter()
                if left <= 0:
                    break
                self.cond.wait(timeout=left)
            new_cur = batch[-1][0] if batch else cur
            t_serve = time.perf_counter()
            if batch:
                self.served.append((t_serve, len(batch), new_cur))
        return {"code": 0, "msgs": [m for _, m in batch],
                "get_updates_buf": f"c{new_cur}"}

    def _h_ilink_bot_sendmessage(self, h, p, raw):
        if not self._auth_ok(h):
            return {"code": -14, "errmsg": "bad token"}
        msg = (p or {}).get("msg") or {}
        if not msg:
            # Nothing to send: a real server refuses it, it never records
            # a blank message.
            with self.cond:
                self.malformed_sends += 1
            h._json({"code": -1, "errmsg": "no msg"}, status=400)
            return None
        cid = msg.get("client_id")
        with self.cond:
            self.send_attempts += 1
            if self.dedupe and cid in self.by_client_id:
                return {"code": 0, "message_id": self.by_client_id[cid]}
            self.next_msg_id += 1
            mid = f"srv-{self.next_msg_id}"
            if cid:
                self.by_client_id[cid] = mid
            rec = {"t": time.perf_counter(), "message_id": mid,
                   "to": msg.get("to_user_id"), "client_id": cid,
                   "item_list": msg.get("item_list"),
                   "context_token": msg.get("context_token"),
                   "text": ((msg.get("item_list") or [{}])[0]
                            .get("text_item") or {}).get("text")}
            self.sent.append(rec)
        if self.echo_delay_s is not None:
            threading.Timer(self.echo_delay_s, self._echo, args=(rec,)).start()
        return {"code": 0, "message_id": mid}

    def _echo(self, rec):
        self.inject(from_user="bot", message_id=rec["message_id"],
                    message_type=2, item_list=rec["item_list"])

    def _h_ilink_bot_getconfig(self, h, p, raw):
        if not self._auth_ok(h):
            return {"code": -14}
        return {"typing_ticket": "TICKET-" + str((p or {}).get("ilink_user_id"))}

    def _h_ilink_bot_sendtyping(self, h, p, raw):
        if not self._auth_ok(h):
            return {"code": -14}
        with self.cond:
            self.typing.append((time.perf_counter(), (p or {}).get("typing_ticket"),
                                (p or {}).get("status")))
            self.cond.notify_all()
        return {"ret": 0}

    def _h_ilink_bot_getuploadurl(self, h, p, raw):
        if not self._auth_ok(h):
            return {"code": -14}
        key = (p or {}).get("filekey") or "k"
        return {"upload_full_url": f"{self.url}/cdn/upload?filekey={key}"}

    # -- CDN ---------------------------------------------------------
    def _h_cdn_upload(self, h, p, raw):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(h.path).query)
        key = (q.get("filekey") or ["k"])[0]
        with self.cond:
            self.blobs[key] = raw
        h._reply(200, b"{}", headers={"x-encrypted-param": f"dl-{key}"})
        return None

    def _h_cdn_download(self, h, p, raw):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(h.path).query)
        key = (q.get("encrypted_query_param") or q.get("key") or [""])[0]
        key = key[3:] if key.startswith("dl-") else key
        data = self.blobs.get(key)
        if data is None:
            h._reply(404, b"no blob")
            return None
        rng = h.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start = int(rng[6:].split("-")[0] or 0)
            part = data[start:]
            h._reply(206, part, ctype="application/octet-stream",
                     headers={"Content-Range": f"bytes {start}-{len(data)-1}/{len(data)}"})
        else:
            h._reply(200, data, ctype="application/octet-stream")
        return None

    def put_blob(self, key, data):
        with self.cond:
            self.blobs[key] = data
        return f"{self.url}/cdn/download?key={key}"

    # -- introspection ------------------------------------------------
    def sent_texts(self):
        with self.cond:
            return [r["text"] for r in self.sent]

    def wait_for(self, pred, timeout=10.0, step=0.002):
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            with self.cond:
                if pred(self):
                    return True
            time.sleep(step)
        return False


def make_session(data_dir, token="tok-bench", cursor="c0", owner="owner-1"):
    """Write a logged-in, owner-bound data directory (no QR scan needed)."""
    import os
    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, "session.json"), "w") as f:
        json.dump({"bot_token": token, "cursor": cursor}, f)
    with open(os.path.join(data_dir, "owner.json"), "w") as f:
        json.dump({"owner_id": owner, "owner_ids": [owner]}, f)


if __name__ == "__main__":  # manual smoke: python mock_ilink.py
    with MockILink(longpoll_s=0.2) as m:
        print("mock iLink on", m.url)
        m.inject(text="ping")
        import urllib.request
        req = urllib.request.Request(
            m.url + "/ilink/bot/getupdates",
            data=json.dumps({"get_updates_buf": ""}).encode(),
            headers={"Authorization": "Bearer tok-bench",
                     "Content-Type": "application/json"}, method="POST")
        print(json.loads(urllib.request.urlopen(req).read()))
