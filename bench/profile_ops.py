#!/usr/bin/env python3
"""Where does one operation spend its time? (in-process profile)

    python3 profile_ops.py --impl ~/w2m_oracle send   [--warm]
    python3 profile_ops.py --impl ~/w2m_oracle roundtrip [--warm]

Reports wall time per op, how many fsync()/flock()/open() calls it made,
and the top cumulative functions. Network is a loopback mock with zero
latency, so what remains is the bridge's own overhead.
"""
import argparse
import cProfile
import contextlib
import io
import os
import pstats
import statistics
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fixtures  # noqa: E402
import mock_ilink  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("op", choices=["send", "roundtrip", "burst", "media"])
    ap.add_argument("--impl", required=True)
    ap.add_argument("--warm", action="store_true")
    ap.add_argument("--count", type=int, default=2000,
                    help="messages per burst (op=burst)")
    ap.add_argument("--mb", type=int, default=32,
                    help="payload size in MiB (op=media)")
    ap.add_argument("-n", type=int, default=20)
    ap.add_argument("--top", type=int, default=18)
    ap.add_argument("--profile", action="store_true")
    a = ap.parse_args()

    data = tempfile.mkdtemp(prefix="ilink-prof-")
    state = tempfile.mkdtemp(prefix="ilink-prof-state-")
    fixtures.build_state(data, state_dir=state,
                         **(fixtures.WARM if a.warm else fixtures.COLD))
    srv = mock_ilink.MockILink().start()
    os.environ["ILINK_DATA_DIR"] = data
    os.environ["ILINK_HOOK_STATE_DIR"] = state
    os.environ["ILINK_BASE_URL"] = srv.url
    os.environ["ILINK_CDN_BASE_URL"] = srv.url + "/cdn"
    os.environ["ILINK_MEDIA_URL_ALLOW_LOOPBACK"] = "1"  # mock is http://127.0.0.1
    sys.path.insert(0, os.path.expanduser(a.impl))
    import ilink  # noqa: E402
    ilink.BASE_URL = srv.url  # new impl may not read the env var yet
    ilink.CDN_BASE_URL = srv.url + "/cdn"
    blob_path = None
    if a.op == "media":
        blob_path = os.path.join(data, "blob.bin")
        with open(blob_path, "wb") as f:
            f.write(os.urandom(a.mb * 1024 * 1024))

    counts = {"fsync": 0, "flock": 0, "open": 0, "replace": 0}
    t_fsync = [0.0]
    real_fsync, real_open, real_replace = os.fsync, os.open, os.replace

    def fsync(fd):
        t = time.perf_counter()
        try:
            return real_fsync(fd)
        finally:
            counts["fsync"] += 1
            t_fsync[0] += time.perf_counter() - t

    def osopen(*x, **k):
        counts["open"] += 1
        return real_open(*x, **k)

    def osreplace(*x, **k):
        counts["replace"] += 1
        return real_replace(*x, **k)

    os.fsync, os.open, os.replace = fsync, osopen, osreplace
    if getattr(ilink, "fcntl", None) is not None:
        real_flock = ilink.fcntl.flock

        def flock(fd, op):
            counts["flock"] += 1
            return real_flock(fd, op)
        ilink.fcntl.flock = flock

    def one(i):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            if a.op == "send":
                rc = ilink.cmd_send("owner-1", "ctx-1", f"reply number {i} 你好",
                                    key=f"KEY-{i}")
            elif a.op == "media":
                rc = ilink.cmd_send_media("owner-1", "ctx-1", blob_path, 4,
                                          key=f"MEDIA-{i}")
            elif a.op == "burst":
                srv.inject_many(a.count)
                st, payload = ilink._poll_round()
                assert st == "ok", st
                ok, msg = ilink._commit_payload(payload["commit"])
                rc = 0 if ok else 1
            else:
                srv.inject(text=f"hi {i}")
                st, payload = ilink._poll_round()
                assert st == "ok", st
                ok, msg = ilink._commit_payload(payload["commit"])
                rc = 0 if ok else 1
        assert rc == 0, out.getvalue()

    one(-1)  # warm imports / first-touch
    for k in counts:
        counts[k] = 0
    t_fsync[0] = 0.0
    pr = cProfile.Profile() if a.profile else None
    times = []
    if pr:
        pr.enable()
    for i in range(a.n):
        t = time.perf_counter()
        one(i)
        times.append((time.perf_counter() - t) * 1000)
    if pr:
        pr.disable()
    n = a.n
    print(f"impl={a.impl} op={a.op} warm={a.warm}")
    print(f"  per-op wall: median={statistics.median(times):.2f} ms  "
          f"min={min(times):.2f}  max={max(times):.2f}")
    print(f"  per-op: fsync={counts['fsync']/n:.1f} "
          f"(in fsync {t_fsync[0]/n*1000:.2f} ms)  flock={counts['flock']/n:.1f}  "
          f"os.open={counts['open']/n:.1f}  os.replace={counts['replace']/n:.1f}")
    if pr:
        s = io.StringIO()
        pstats.Stats(pr, stream=s).sort_stats("cumulative").print_stats(a.top)
        print("\n".join(s.getvalue().splitlines()[:a.top + 12]))
    srv.stop()


if __name__ == "__main__":
    main()
