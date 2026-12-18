#!/usr/bin/env python3
"""Media path A/B: interleaved repetitions, medians, and a phase split.

The single-sample `sendfile_*mb_ms` of bench.py cannot tell a real change
from noise on a 250 ms operation that moves 32 MiB around. This script
alternates the two implementations round by round (so drift hits both
equally), runs each N times and reports median / min / max.

    python3 bench_media.py --oracle ~/w2m_oracle --new ~/w2m_new [-n 9] [--mb 32]

Everything runs against the loopback mock; nothing touches a real host.
"""
import argparse
import os
import shutil
import statistics
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import bench  # noqa: E402
import fixtures  # noqa: E402
import mock_ilink  # noqa: E402


def one_send(impl, payload_path, data, state, srv, key):
    ms, r = bench.run_cli(impl, ["send-file", "owner-1", "ctx-1", payload_path,
                                 "--key", key], data, state, srv)
    if r.returncode != 0 or "SEND_OK" not in r.stdout:
        raise RuntimeError((impl, r.stdout[-300:], r.stderr[-300:]))
    return ms


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--oracle", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("-n", type=int, default=9)
    ap.add_argument("--mb", type=int, default=32)
    a = ap.parse_args()
    impls = {"oracle": os.path.expanduser(a.oracle), "new": os.path.expanduser(a.new)}

    srv = mock_ilink.MockILink().start()
    dirs = {}
    for name in impls:
        data = tempfile.mkdtemp(prefix=f"bm-{name}-")
        state = tempfile.mkdtemp(prefix=f"bm-{name}-s-")
        fixtures.build_state(data, state_dir=state)
        dirs[name] = (data, state)
    payload_path = os.path.join(tempfile.mkdtemp(prefix="bm-payload-"), "blob.bin")
    with open(payload_path, "wb") as f:
        f.write(os.urandom(a.mb * 1024 * 1024))

    times = {name: [] for name in impls}
    try:
        for name, impl in impls.items():  # warm pyc + page cache
            one_send(impl, payload_path, *dirs[name], srv, f"warm-{name}")
        for i in range(a.n):
            order = list(impls) if i % 2 == 0 else list(reversed(list(impls)))
            for name in order:
                times[name].append(one_send(impls[name], payload_path,
                                            *dirs[name], srv, f"k{i}-{name}"))
    finally:
        srv.stop()
        for data, state in dirs.values():
            shutil.rmtree(data, ignore_errors=True)
            shutil.rmtree(state, ignore_errors=True)
        shutil.rmtree(os.path.dirname(payload_path), ignore_errors=True)

    print(f"send-file {a.mb} MiB, n={a.n}, interleaved")
    for name, ts in times.items():
        print(f"  {name:7s} median {statistics.median(ts):7.1f} ms   "
              f"min {min(ts):7.1f}   max {max(ts):7.1f}")
    ratio = statistics.median(times["oracle"]) / statistics.median(times["new"])
    print(f"  oracle/new (median) = {ratio:.2f}x")


if __name__ == "__main__":
    main()
