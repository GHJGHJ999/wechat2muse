#!/usr/bin/env python3
"""Benchmark driver: the same experiments against any ilink.py checkout.

    python3 bench.py --impl ~/w2m_oracle --impl ~/w2m_new [--only b1,b2] \
                     [--json out.json] [--quick]

Every implementation is driven exactly as production drives it: as a
subprocess (`python3 ilink.py <cmd>`), aimed at the in-process mock iLink
server through ILINK_BASE_URL. State directories live on the local
filesystem (/tmp), never on /mnt/c, so fsync costs are honest.

Experiments
  b1  CLI cold start (no network, no state)
  b2  keyed text send, local overhead, cold vs steady-state data dir
  b3  daemon: message served -> pending landed / typing lit / cursor
      committed, at zero and at realistic network latency
  b4  daemon: burst of N queued messages landed + committed
  b5  media: send-file / inbound media download throughput
"""
import argparse
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fixtures  # noqa: E402
import mock_ilink  # noqa: E402

PY = sys.executable


def env_for(impl, data, state, srv):
    e = dict(os.environ)
    e.update({
        "ILINK_DATA_DIR": data,
        "ILINK_HOOK_STATE_DIR": state,
        "ILINK_BASE_URL": srv.url if srv else "http://127.0.0.1:9",
        "ILINK_CDN_BASE_URL": (srv.url + "/cdn") if srv else "http://127.0.0.1:9/cdn",
        "ILINK_MEDIA_URL_ALLOW_LOOPBACK": "1",
        "PYTHONDONTWRITEBYTECODE": "",
    })
    # Hard guard: a benchmarked process must NEVER reach a real host. If a
    # build ignores ILINK_BASE_URL it falls through to a real hostname, and
    # these dead proxies make that fail locally instead of leaving the box
    # (loopback is exempt, so the mock server is unaffected).
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        e[k] = "http://127.0.0.1:9"
    e["NO_PROXY"] = e["no_proxy"] = "127.0.0.1,localhost"
    e.pop("PYTHONPATH", None)
    return e


def run_cli(impl, args, data, state, srv, stdin=None):
    t = time.perf_counter()
    r = subprocess.run([PY, os.path.join(impl, "ilink.py")] + args,
                       env=env_for(impl, data, state, srv), input=stdin,
                       capture_output=True, text=True, cwd=impl)
    return (time.perf_counter() - t) * 1000, r


def med(xs):
    return statistics.median(xs) if xs else float("nan")


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else float("nan")


# -------------------------------------------------------------- b1
def b1_startup(impl, n):
    data = tempfile.mkdtemp(prefix="b1-")
    state = tempfile.mkdtemp(prefix="b1s-")
    fixtures.build_state(data)
    run_cli(impl, ["bogus"], data, state, None)  # warm any .pyc cache
    ts = [run_cli(impl, ["bogus"], data, state, None)[0] for _ in range(n)]
    shutil.rmtree(data, ignore_errors=True)
    shutil.rmtree(state, ignore_errors=True)
    return {"cli_cold_start_ms": med(ts), "cli_cold_start_p90_ms": pct(ts, .9)}


# -------------------------------------------------------------- b2
def b2_send(impl, n, warm):
    srv = mock_ilink.MockILink().start()
    data = tempfile.mkdtemp(prefix="b2-")
    state = tempfile.mkdtemp(prefix="b2s-")
    fixtures.build_state(data, state_dir=state,
                         **(fixtures.WARM if warm else fixtures.COLD))
    run_cli(impl, ["send", "owner-1", "ctx-1", "warmup text", "--key", "WARMUP"],
            data, state, srv)
    ts = []
    for i in range(n):
        ms, r = run_cli(impl, ["send", "owner-1", "ctx-1", f"reply {i} 你好",
                               "--key", f"K{i}"], data, state, srv)
        assert r.returncode == 0 and "SEND_OK" in r.stdout, (r.stdout, r.stderr)
        ts.append(ms)
    # exactly-once check: every key reached the server exactly once
    texts = srv.sent_texts()
    assert len(texts) == n + 1, (len(texts), n + 1)
    srv.stop()
    shutil.rmtree(data, ignore_errors=True)
    shutil.rmtree(state, ignore_errors=True)
    tag = "warm" if warm else "cold"
    return {f"send_{tag}_ms": med(ts), f"send_{tag}_p90_ms": pct(ts, .9)}


# -------------------------------------------------------------- b3
class FsWatcher(threading.Thread):
    """Timestamps (perf_counter) of file-system events in the state dir."""

    def __init__(self, state, data):
        super().__init__(daemon=True)
        self.state, self.data = state, data
        self.pending_at = []
        self.cursors = []     # (t, cursor)
        self.stop = False
        self._last_cursor = None
        self._pending_seen = False

    def run(self):
        pend = os.path.join(self.state, "ilink-pending.json")
        sess = os.path.join(self.data, "session.json")
        while not self.stop:
            try:
                if os.path.getsize(pend) > 0:
                    if not self._pending_seen:
                        self._pending_seen = True
                        self.pending_at.append(time.perf_counter())
                else:
                    self._pending_seen = False
            except OSError:
                self._pending_seen = False
            try:
                with open(sess) as f:
                    c = json.load(f).get("cursor")
                if c != self._last_cursor:
                    self._last_cursor = c
                    self.cursors.append((time.perf_counter(), c))
            except (OSError, ValueError):
                pass
            time.sleep(0.0005)


def start_daemon(impl, data, state, srv):
    return subprocess.Popen(
        [PY, os.path.join(impl, "ilink.py"), "daemon", "--state-dir", state],
        env=env_for(impl, data, state, srv), cwd=impl,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def b3_daemon_latency(impl, n, rtt_ms, connect_ms, warm):
    srv = mock_ilink.MockILink(rtt_ms=rtt_ms, connect_ms=connect_ms,
                               longpoll_s=5.0).start()
    data = tempfile.mkdtemp(prefix="b3-")
    state = tempfile.mkdtemp(prefix="b3s-")
    fixtures.build_state(data, state_dir=state,
                         **(fixtures.WARM if warm else fixtures.COLD))
    w = FsWatcher(state, data)
    w.start()
    proc = start_daemon(impl, data, state, srv)
    try:
        if not srv.wait_for(lambda s: len(s.getupdates_calls) >= 1, 15):
            raise RuntimeError("daemon never polled")
        time.sleep(0.4)
        land, typing, commit = [], [], []
        pend = os.path.join(state, "ilink-pending.json")
        for i in range(n):
            n_served = len(srv.served)
            n_typing = len(srv.typing)
            n_pend = len(w.pending_at)
            n_cur = len(w.cursors)
            srv.inject(text=f"hello {i}")
            srv.wait_for(lambda s: len(s.served) > n_served, 15)
            t_served = srv.served[n_served][0]
            ok = srv.wait_for(lambda s: len(s.typing) > n_typing, 15)
            deadline = time.perf_counter() + 15
            while (len(w.pending_at) <= n_pend or len(w.cursors) <= n_cur + 0
                   or w.cursors[-1][1] != srv.served[n_served][2] and False):
                if time.perf_counter() > deadline:
                    break
                time.sleep(0.001)
            # wait until the cursor advances to the served cursor
            want = f"c{srv.served[n_served][2]}"
            while time.perf_counter() < deadline and not any(
                    c == want for _, c in w.cursors):
                time.sleep(0.001)
            t_land = w.pending_at[n_pend] if len(w.pending_at) > n_pend else None
            t_ty = srv.typing[n_typing][0] if ok else None
            t_cm = next((t for t, c in w.cursors if c == want), None)
            if t_land:
                land.append((t_land - t_served) * 1000)
            if t_ty:
                typing.append((t_ty - t_served) * 1000)
            if t_cm:
                commit.append((t_cm - t_served) * 1000)
            # play the worker: claim and finish so the daemon polls again
            try:
                os.replace(pend, os.path.join(state, "ilink-processing.json"))
                os.remove(os.path.join(state, "ilink-processing.json"))
            except OSError:
                pass
            # wait for the daemon to be polling again
            ncalls = len(srv.getupdates_calls)
            srv.wait_for(lambda s: len(s.getupdates_calls) > ncalls, 15)
        conns, reqs = srv.connections, srv.requests
    finally:
        w.stop = True
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        srv.stop()
        shutil.rmtree(data, ignore_errors=True)
        shutil.rmtree(state, ignore_errors=True)
    tag = f"rtt{int(rtt_ms)}_{'warm' if warm else 'cold'}"
    return {f"daemon_{tag}_landed_ms": med(land),
            f"daemon_{tag}_typing_ms": med(typing),
            f"daemon_{tag}_committed_ms": med(commit),
            f"daemon_{tag}_conn_per_req": round(conns / max(1, reqs), 3)}


# -------------------------------------------------------------- b4
def b4_burst(impl, count, warm):
    srv = mock_ilink.MockILink(longpoll_s=5.0).start()
    data = tempfile.mkdtemp(prefix="b4-")
    state = tempfile.mkdtemp(prefix="b4s-")
    fixtures.build_state(data, state_dir=state,
                         **(fixtures.WARM if warm else fixtures.COLD))
    w = FsWatcher(state, data)
    w.start()
    proc = start_daemon(impl, data, state, srv)
    try:
        srv.wait_for(lambda s: len(s.getupdates_calls) >= 1, 15)
        time.sleep(0.4)
        srv.inject_many(count)
        srv.wait_for(lambda s: len(s.served) >= 1, 15)
        t_served = srv.served[0][0]
        want = f"c{srv.served[0][2]}"
        deadline = time.perf_counter() + 60
        while time.perf_counter() < deadline and not any(
                c == want for _, c in w.cursors):
            time.sleep(0.001)
        t_cm = next((t for t, c in w.cursors if c == want), None)
        t_land = w.pending_at[0] if w.pending_at else None
        landed = None
        try:
            with open(os.path.join(state, "ilink-pending.json")) as f:
                landed = len(json.load(f)["msgs"])
        except (OSError, ValueError):
            pass
    finally:
        w.stop = True
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        srv.stop()
        shutil.rmtree(data, ignore_errors=True)
        shutil.rmtree(state, ignore_errors=True)
    tag = f"{count}_{'warm' if warm else 'cold'}"
    return {f"burst{tag}_landed_ms": (t_land - t_served) * 1000 if t_land else float("nan"),
            f"burst{tag}_committed_ms": (t_cm - t_served) * 1000 if t_cm else float("nan"),
            f"burst{tag}_msgs_landed": landed}


# -------------------------------------------------------------- b5
def b5_media(impl, size_mb):
    import base64
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7
    srv = mock_ilink.MockILink().start()
    data = tempfile.mkdtemp(prefix="b5-")
    state = tempfile.mkdtemp(prefix="b5s-")
    fixtures.build_state(data, state_dir=state)
    payload = os.urandom(size_mb * 1024 * 1024)
    fpath = os.path.join(data, "blob.bin")
    with open(fpath, "wb") as f:
        f.write(payload)
    ms, r = run_cli(impl, ["send-file", "owner-1", "ctx-1", fpath, "--key", "M1"],
                    data, state, srv)
    assert r.returncode == 0 and "SEND_OK" in r.stdout, (r.stdout, r.stderr)
    res = {f"sendfile_{size_mb}mb_ms": ms}
    # inbound media: server stores ciphertext; daemon downloads + decrypts
    key = os.urandom(16)
    padder = PKCS7(128).padder()
    ct = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    blob = ct.update(padder.update(payload) + padder.finalize()) + ct.finalize()
    url = srv.put_blob("inb", blob)
    w = FsWatcher(state, data)
    w.start()
    proc = start_daemon(impl, data, state, srv)
    try:
        srv.wait_for(lambda s: len(s.getupdates_calls) >= 1, 15)
        time.sleep(0.4)
        item = {"type": 4, "file_item": {"file_name": "x.bin", "media": {
            "aes_key": base64.b64encode(key).decode(), "full_url": url}}}
        srv.inject(item_list=[item])
        srv.wait_for(lambda s: len(s.served) >= 1, 15)
        t0 = srv.served[0][0]
        pend = os.path.join(state, "ilink-pending.json")
        deadline = time.perf_counter() + 120
        t_ready = None
        while time.perf_counter() < deadline:
            try:
                with open(pend) as f:
                    m = json.load(f)["msgs"][0]
                if m.get("media_status") == "ready":
                    t_ready = time.perf_counter()
                    assert os.path.getsize(m["media_path"]) == len(payload)
                    break
            except (OSError, ValueError, KeyError, IndexError):
                pass
            time.sleep(0.005)
        res[f"inbound_media_{size_mb}mb_ms"] = ((t_ready - t0) * 1000
                                                 if t_ready else float("nan"))
    finally:
        w.stop = True
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        srv.stop()
        shutil.rmtree(data, ignore_errors=True)
        shutil.rmtree(state, ignore_errors=True)
    return res


# -------------------------------------------------------------- main
def repeated(fn, k):
    """Run an experiment k times and report the per-metric median: the
    single-shot experiments (burst, media) are otherwise at the mercy of
    one scheduler hiccup."""
    runs = [fn() for _ in range(k)]
    out = {}
    for key in runs[0]:
        vals = [r[key] for r in runs if isinstance(r.get(key), (int, float))
                and r[key] == r[key]]
        out[key] = med(vals) if vals else runs[-1][key]
    return out


def run_all(impl, only, quick):
    out = {}
    n_cli = 8 if quick else 25
    k = 1 if quick else 5
    if "b1" in only:
        out.update(b1_startup(impl, 10 if quick else 30))
    if "b2" in only:
        out.update(b2_send(impl, n_cli, warm=False))
        out.update(b2_send(impl, n_cli, warm=True))
    if "b3" in only:
        out.update(b3_daemon_latency(impl, 4 if quick else 8, 0, 0, warm=True))
        out.update(b3_daemon_latency(impl, 3 if quick else 6, 40, 80, warm=True))
    if "b4" in only:
        out.update(repeated(
            lambda: b4_burst(impl, 500 if quick else 2000, warm=True), k))
    if "b5" in only:
        out.update(repeated(lambda: b5_media(impl, 8 if quick else 32), k))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--impl", action="append", required=True)
    ap.add_argument("--only", default="b1,b2,b3,b4,b5")
    ap.add_argument("--json")
    ap.add_argument("--quick", action="store_true")
    a = ap.parse_args()
    only = set(a.only.split(","))
    results = {}
    for impl in a.impl:
        impl = os.path.expanduser(impl)
        print(f"=== {impl}", flush=True)
        results[impl] = run_all(impl, only, a.quick)
        for k, v in results[impl].items():
            print(f"  {k:<38} {v if not isinstance(v, float) else round(v, 2)}",
                  flush=True)
    if len(a.impl) == 2:
        base, new = [results[os.path.expanduser(i)] for i in a.impl]
        print("\n=== speedup (baseline / new)")
        for k in base:
            b, n = base[k], new.get(k)
            if (isinstance(b, (int, float)) and isinstance(n, (int, float))
                    and k.endswith("_ms") and n == n and b == b and n > 0):
                print(f"  {k:<38} {b:10.2f} -> {n:9.2f}   x{b / n:7.1f}")
    if a.json:
        with open(a.json, "w") as f:
            json.dump(results, f, indent=2)


if __name__ == "__main__":
    main()
