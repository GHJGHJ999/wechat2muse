#!/usr/bin/env python3
"""State-size sweep: how does each operation scale with the send ledger?

    python3 scaling.py --impl ~/w2m_oracle --impl ~/w2m_new \
                       [--sizes 1000,15000,100000,500000] [--json out.json]

The send ledger is the one store that grows without a hard cap (30 days of
keys; a busy bot sends thousands of replies a day). The original release
loads and rewrites the whole thing on every send, so its cost is O(n).
This driver builds a data directory with N ledger keys (everything else at
its realistic steady-state size) and times, per implementation:

  first    first in-process send after start (includes any one-time work,
           e.g. the new tree's JSON -> SQLite migration of an old ledger)
  send     in-process `cmd_send --key`: the algorithmic cost, no interpreter
           start-up, median of 25
  cli      the same send as production runs it: a fresh `python3 ilink.py
           send` process, median of 10 (adds the interpreter + compile floor)
  poll     in-process poll round + commit of one new message, median of 25
  rss      peak resident set of the in-process child

Each in-process measurement runs in its own child process (so one size's
garbage never inflates the next size's memory number).
"""
import argparse
import contextlib
import io
import json
import os
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import bench  # noqa: E402
import fixtures  # noqa: E402
import mock_ilink  # noqa: E402

PY = sys.executable


def vm_hwm_kb(status_path):
    """Peak resident set (VmHWM) of a process, in KiB. NOT ru_maxrss: a
    forked child inherits its parent's high-water mark, and this harness
    holds a big fixture in memory while it spawns the processes it times.
    VmHWM belongs to the process's own address space, reset by exec."""
    try:
        with open(status_path) as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


def run_cli_hwm(impl, args, data, state, srv):
    """Run one CLI command; return (rc, stdout, peak_rss_kb). The peak is
    the last VmHWM sampled (every ms) before the process exited."""
    p = subprocess.Popen(
        [PY, os.path.join(impl, "ilink.py")] + args,
        env=bench.env_for(impl, data, state, srv), cwd=impl,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    hwm = 0
    while p.poll() is None:
        hwm = max(hwm, vm_hwm_kb(f"/proc/{p.pid}/status"))
        time.sleep(0.001)
    out = p.stdout.read()
    return p.returncode, out, hwm


def child_main(impl, data, state):
    """In-process timings; prints one JSON line."""
    srv = mock_ilink.MockILink().start()
    env = bench.env_for(impl, data, state, srv)
    os.environ.update(env)
    sys.path.insert(0, impl)
    import ilink  # noqa: E402

    def send(i):
        out = io.StringIO()
        t = time.perf_counter()
        with contextlib.redirect_stdout(out):
            rc = ilink.cmd_send("owner-1", "ctx-1", f"reply {i} 你好",
                                key=f"SCALE-{i}")
        ms = (time.perf_counter() - t) * 1000
        assert rc == 0, out.getvalue()
        return ms

    def poll(i):
        srv.inject(text=f"hi {i}")
        t = time.perf_counter()
        st, payload = ilink._poll_round()
        assert st == "ok", st
        ok, msg = ilink._commit_payload(payload["commit"])
        ms = (time.perf_counter() - t) * 1000
        assert ok, msg
        return ms

    base = vm_hwm_kb("/proc/self/status")
    first = send(-1)
    first_rss = vm_hwm_kb("/proc/self/status")
    sends = [send(i) for i in range(25)]
    poll(-1)
    polls = [poll(i) for i in range(25)]
    print(json.dumps({
        "first_ms": first,
        "send_ms": statistics.median(sends),
        "send_max_ms": max(sends),
        "poll_ms": statistics.median(polls),
        "rss_kb": vm_hwm_kb("/proc/self/status"),
        "rss_base_kb": base, "rss_first_kb": first_rss}))
    srv.stop()


def measure(impl, n_ledger):
    data = tempfile.mkdtemp(prefix="scale-")
    state = tempfile.mkdtemp(prefix="scales-")
    try:
        t = time.perf_counter()
        fixtures.build_state(data, state_dir=state,
                             **dict(fixtures.WARM, ledger=n_ledger))
        build_s = time.perf_counter() - t
        r = subprocess.run([PY, os.path.abspath(__file__), "--child", impl,
                            data, state], capture_output=True, text=True,
                           timeout=1800)
        if r.returncode != 0:
            raise RuntimeError(f"child failed: {r.stdout[-400:]}{r.stderr[-800:]}")
        res = json.loads(r.stdout.strip().splitlines()[-1])
        srv = mock_ilink.MockILink().start()
        cli = []
        for i in range(10):
            ms, rr = bench.run_cli(
                impl, ["send", "owner-1", "ctx-1", f"cli {i}", "--key",
                       f"SCALE-CLI-{i}"], data, state, srv)
            assert rr.returncode == 0 and "SEND_OK" in rr.stdout, (
                rr.stdout, rr.stderr)
            cli.append(ms)
        # Peak memory of ONE production-style send, after the first-use
        # work above is done.
        rc, out, hwm = run_cli_hwm(
            impl, ["send", "owner-1", "ctx-1", "cli rss", "--key",
                   "SCALE-CLI-RSS"], data, state, srv)
        assert rc == 0 and "SEND_OK" in out, out
        res["cli_rss_kb"] = hwm
        srv.stop()
        res["cli_ms"] = statistics.median(cli)
        res["fixture_s"] = build_s
        res["ledger"] = n_ledger
        return res
    finally:
        shutil.rmtree(data, ignore_errors=True)
        shutil.rmtree(state, ignore_errors=True)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child_main(*sys.argv[2:5])
        return 0
    ap = argparse.ArgumentParser()
    ap.add_argument("--impl", action="append", required=True)
    ap.add_argument("--sizes", default="1000,15000,100000,500000")
    ap.add_argument("--json")
    a = ap.parse_args()
    impls = [os.path.abspath(os.path.expanduser(i)) for i in a.impl]
    sizes = [int(x) for x in a.sizes.split(",")]
    rows = {}
    for n in sizes:
        for impl in impls:
            print(f"[scaling] ledger={n:>7} {impl} ...", flush=True)
            rows[(n, impl)] = measure(impl, n)
    cols = (("first_ms", "first send (ms)"), ("send_ms", "send, in-process (ms)"),
            ("cli_ms", "send, CLI (ms)"), ("poll_ms", "poll+commit (ms)"),
            ("cli_rss_kb", "send, CLI peak RSS (MiB)"),
            ("rss_kb", "in-process child peak RSS incl. first-use work (MiB)"))
    for key, label in cols:
        print(f"\n{label}:")
        head = f"  {'ledger keys':>12}" + "".join(
            f"{os.path.basename(i):>16}" for i in impls)
        if len(impls) == 2:
            head += f"{'ratio':>10}"
        print(head)
        for n in sizes:
            vals = [rows[(n, i)][key] / (1024.0 if key.endswith("rss_kb") else 1.0)
                    for i in impls]
            line = f"  {n:>12}" + "".join(f"{v:>16.2f}" for v in vals)
            if len(vals) == 2 and vals[1]:
                line += f"{vals[0] / vals[1]:>9.1f}x"
            print(line)
    if a.json:
        with open(a.json, "w") as f:
            json.dump({f"{n}|{i}": v for (n, i), v in rows.items()}, f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
