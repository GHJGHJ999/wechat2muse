#!/usr/bin/env python3
"""Soak: the resident daemon plus a worker, under sustained and bursty load.

    python3 soak.py --impl ~/w2m_oracle --impl ~/w2m_new \
                    [--secs 90] [--rate 4] [--burst 50] [--burst-at 30] \
                    [--rtt 20] [--connect 40] [--seed 1] [--json out.json]

The topology is production's: a long-running `ilink.py daemon` polls the
mock iLink server, lands batches in ilink-pending.json, lights typing and
commits the cursor; a worker thread plays Muse — it claims the pending
file with an atomic rename (what `mv` does in the hook), composes ONE
reply per batch and sends it through the CLI (`ilink.py send ... --key
<first message id>`), then deletes the processing file. The data
directory starts WARM (15 000 ledger keys, 10 000 quoted originals, ...)
because a bridge that has run for weeks is not an empty directory.

Both implementations get the identical message schedule (seeded Poisson
arrivals + one burst), the same mock server latency and the same worker,
so every difference in the table is the implementation's.

What is measured
  * correctness under load: every injected message is claimed exactly
    once and covered by exactly one reply on the server; no loss, no
    duplicate batch, no duplicate reply;
  * latency per message (ms): inject -> claimed by the worker, inject ->
    cursor committed, inject -> reply accepted by the server;
  * the daemon process over time: RSS (start / end / max and the growth
    slope after warm-up), open file descriptors, threads;
  * CPU: daemon CPU per message, worker (CLI) CPU per reply;
  * a clean SIGTERM exit.

Only time.perf_counter() (CLOCK_MONOTONIC) is used for timing: the WSL
wall clock is stepped by the host and cannot be trusted for durations.
The mock server stamps its records with the same clock.
"""
import argparse
import json
import math
import os
import random
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import bench  # noqa: E402
import fixtures  # noqa: E402
import mock_ilink  # noqa: E402

CLK_TCK = os.sysconf("SC_CLK_TCK")
OWNER = "owner-1"


def proc_sample(pid):
    """(rss_kb, threads, fds, cpu_seconds) of a live process, else None."""
    try:
        with open(f"/proc/{pid}/status") as f:
            st = f.read()
        rss = int(re.search(r"VmRSS:\s+(\d+)", st).group(1))
        threads = int(re.search(r"Threads:\s+(\d+)", st).group(1))
        fds = len(os.listdir(f"/proc/{pid}/fd"))
        with open(f"/proc/{pid}/stat") as f:
            rest = f.read().rsplit(")", 1)[1].split()
        cpu = (int(rest[11]) + int(rest[12])) / CLK_TCK  # utime + stime
        return rss, threads, fds, cpu
    except (OSError, AttributeError, ValueError, IndexError):
        return None


def pctl(xs, p):
    xs = sorted(xs)
    if not xs:
        return float("nan")
    return xs[min(len(xs) - 1, int(math.ceil(p * len(xs))) - 1)]


def slope_per_min(points):
    """Least-squares slope of (t_seconds, value) in value-units per minute."""
    if len(points) < 3:
        return float("nan")
    n = len(points)
    mt = sum(t for t, _ in points) / n
    mv = sum(v for _, v in points) / n
    den = sum((t - mt) ** 2 for t, _ in points)
    if den == 0:
        return float("nan")
    return sum((t - mt) * (v - mv) for t, v in points) / den * 60.0


# ------------------------------------------------------------- schedule
def make_schedule(secs, rate, burst, burst_at, seed):
    """[(offset_s, count)]: Poisson singles plus one burst."""
    rng = random.Random(seed)
    sched, t = [], 0.0
    while True:
        t += rng.expovariate(rate)
        if t >= secs:
            break
        sched.append((t, 1))
    if burst:
        sched.append((burst_at, burst))
    sched.sort()
    return sched


class Injector(threading.Thread):
    def __init__(self, srv, schedule):
        super().__init__(daemon=True)
        self.srv, self.schedule = srv, schedule
        self.rec = {}          # message_id -> (t_inject, seq)
        self.t0 = None
        self.done = threading.Event()

    def run(self):
        srv = self.srv
        self.t0 = time.perf_counter()
        for off, n in self.schedule:
            delay = self.t0 + off - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            now = time.perf_counter()
            if n == 1:
                mid = srv.inject(from_user=OWNER, text=f"m{len(self.rec)}")
                self.rec[mid] = (now, srv.seq)
            else:
                with srv.cond:
                    first_mid, first_seq = srv.next_msg_id + 1, srv.seq + 1
                srv.inject_many(n, from_user=OWNER)
                for i in range(n):
                    self.rec[first_mid + i] = (now, first_seq + i)
        self.done.set()


class CursorWatcher(threading.Thread):
    """Records when the committed cursor (session.json) reaches each seq."""

    def __init__(self, data):
        super().__init__(daemon=True)
        self.path = os.path.join(data, "session.json")
        self.points = []       # [(t, seq)] strictly increasing seq
        self.stop = False

    def run(self):
        last = -1
        while not self.stop:
            try:
                with open(self.path) as f:
                    c = json.load(f).get("cursor") or "c0"
                n = int(c[1:])
                if n != last:
                    last = n
                    self.points.append((time.perf_counter(), n))
            except (OSError, ValueError):
                pass
            time.sleep(0.001)

    def committed_at(self, seq):
        """First time the cursor was >= seq (None if it never was)."""
        for t, n in self.points:
            if n >= seq:
                return t
        return None


class Worker(threading.Thread):
    """Muse: claim pending (atomic rename), ONE reply per batch via the
    CLI, then drop the processing file."""

    def __init__(self, impl, data, state, srv, compose_s=0.0):
        super().__init__(daemon=True)
        self.impl, self.data, self.state, self.srv = impl, data, state, srv
        self.compose_s = compose_s
        self.pend = os.path.join(state, "ilink-pending.json")
        self.proc = os.path.join(state, "ilink-processing.json")
        self.claims = []       # [(t_claim, [message_id...])]
        self.replies = []      # [(first_id, rc, reply_cli_ms)]
        self.errors = []
        self.stop = False

    def run(self):
        while not self.stop:
            try:
                os.replace(self.pend, self.proc)  # the claim, like `mv`
            except FileNotFoundError:
                time.sleep(0.002)
                continue
            except OSError as e:
                self.errors.append(f"claim: {e}")
                time.sleep(0.01)
                continue
            t_claim = time.perf_counter()
            try:
                with open(self.proc, encoding="utf-8") as f:
                    msgs = json.load(f)["msgs"]
            except (OSError, ValueError, KeyError) as e:
                self.errors.append(f"read batch: {e}")
                continue
            ids = [m.get("message_id") for m in msgs]
            self.claims.append((t_claim, ids))
            if self.compose_s:
                time.sleep(self.compose_s)
            first = ids[0]
            ms, r = bench.run_cli(
                self.impl,
                ["send", msgs[0].get("from_user_id") or OWNER,
                 msgs[-1].get("context_token") or "ctx-1",
                 f"re:{first} ({len(msgs)} msgs)", "--key", str(first)],
                self.data, self.state, self.srv)
            ok = r.returncode == 0 and ("SEND_OK" in r.stdout
                                        or "SEND_ALREADY_SENT" in r.stdout)
            self.replies.append((first, 0 if ok else r.returncode, ms))
            if not ok:
                self.errors.append(f"send rc={r.returncode}: "
                                   f"{(r.stdout + r.stderr)[:200]}")
            try:
                os.remove(self.proc)
            except OSError:
                pass


class Sampler(threading.Thread):
    def __init__(self, pid):
        super().__init__(daemon=True)
        self.pid = pid
        self.samples = []      # [(t, rss_kb, threads, fds, cpu_s)]
        self.stop = False

    def run(self):
        t0 = time.perf_counter()
        while not self.stop:
            s = proc_sample(self.pid)
            if s:
                self.samples.append((time.perf_counter() - t0,) + s)
            end = time.perf_counter() + 1.0
            while not self.stop and time.perf_counter() < end:
                time.sleep(0.05)


# ------------------------------------------------------------- one run
def run_one(impl, args):
    srv = mock_ilink.MockILink(rtt_ms=args.rtt, connect_ms=args.connect,
                               longpoll_s=5.0).start()
    data = tempfile.mkdtemp(prefix="soak-")
    state = tempfile.mkdtemp(prefix="soaks-")
    fixtures.build_state(data, state_dir=state, **fixtures.WARM)
    schedule = make_schedule(args.secs, args.rate, args.burst, args.burst_at,
                             args.seed)
    inj = Injector(srv, schedule)
    watcher = CursorWatcher(data)
    worker = Worker(impl, data, state, srv, compose_s=args.compose / 1000.0)
    out = {"impl": impl, "violations": [], "scheduled": sum(n for _, n in schedule)}
    proc = None
    try:
        proc = bench.start_daemon(impl, data, state, srv)
        if not srv.wait_for(lambda s: len(s.getupdates_calls) >= 1, 20):
            raise RuntimeError("daemon never polled")
        time.sleep(0.5)
        sampler = Sampler(proc.pid)
        watcher.start()
        worker.start()
        sampler.start()
        ru0 = resource.getrusage(resource.RUSAGE_CHILDREN)
        t_start = time.perf_counter()
        inj.start()
        inj.done.wait(args.secs + 30)

        def answered():
            with srv.cond:
                texts = [r["text"] for r in srv.sent]
            ids = set()
            for t in texts:
                m = re.match(r"re:(\d+) ", t or "")
                if m:
                    ids.add(int(m.group(1)))
            covered = set()
            for _, batch in list(worker.claims):
                if batch and batch[0] in ids:
                    covered.update(batch)
            return covered

        deadline = time.perf_counter() + args.drain
        while time.perf_counter() < deadline:
            if len(answered() & set(inj.rec)) >= len(inj.rec):
                break
            time.sleep(0.05)
        t_end = time.perf_counter()
        out["load_s"] = t_end - t_start

        # ---- stop everything; the daemon must exit cleanly on SIGTERM
        worker.stop = True
        worker.join(30)
        ru1 = resource.getrusage(resource.RUSAGE_CHILDREN)
        last = proc_sample(proc.pid)
        sampler.stop = True
        watcher.stop = True
        t_term = time.perf_counter()
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(15)
            out["sigterm_exit_s"] = time.perf_counter() - t_term
            out["exit_code"] = proc.returncode
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            out["sigterm_exit_s"] = float("inf")
            out["exit_code"] = "killed"
            out["violations"].append("daemon ignored SIGTERM for 15 s")
        ru2 = resource.getrusage(resource.RUSAGE_CHILDREN)
        sampler.join(3)
        watcher.join(3)

        # ---- correctness
        injected = set(inj.rec)
        claimed = [i for _, batch in worker.claims for i in batch]
        dup = sorted({i for i in claimed if claimed.count(i) > 1})
        lost_before_claim = sorted(injected - set(claimed))
        with srv.cond:
            sent = list(srv.sent)
            attempts = srv.send_attempts
        reply_ids = {}
        for r in sent:
            m = re.match(r"re:(\d+) ", r["text"] or "")
            if m:
                reply_ids.setdefault(int(m.group(1)), []).append(r)
        dup_replies = sorted(k for k, v in reply_ids.items() if len(v) > 1)
        covered = set()
        batch_of = {}
        for t_claim, batch in worker.claims:
            for i in batch:
                batch_of[i] = (t_claim, batch[0])
            if batch and batch[0] in reply_ids:
                covered.update(batch)
        unanswered = sorted(injected - covered)
        foreign = sorted(set(claimed) - injected)
        if dup:
            out["violations"].append(f"{len(dup)} message(s) claimed twice")
        if lost_before_claim:
            out["violations"].append(
                f"{len(lost_before_claim)} message(s) never claimed")
        if dup_replies:
            out["violations"].append(f"{len(dup_replies)} duplicate reply(ies)")
        if unanswered:
            out["violations"].append(f"{len(unanswered)} message(s) unanswered")
        if foreign:
            out["violations"].append(f"{len(foreign)} unknown message(s)")
        if worker.errors:
            out["violations"].append(f"worker errors: {worker.errors[:2]}")

        # ---- latency
        claim_l, commit_l, reply_l = [], [], []
        for mid, (t_inj, seq) in inj.rec.items():
            if mid in batch_of:
                claim_l.append((batch_of[mid][0] - t_inj) * 1000)
                t_cm = watcher.committed_at(seq)
                if t_cm is not None:
                    commit_l.append((t_cm - t_inj) * 1000)
                first = batch_of[mid][1]
                if first in reply_ids:
                    reply_l.append((reply_ids[first][0]["t"] - t_inj) * 1000)
        out.update(
            injected=len(injected), claimed=len(set(claimed)),
            answered=len(covered & injected), batches=len(worker.claims),
            max_batch=max((len(b) for _, b in worker.claims), default=0),
            server_requests=srv.requests, server_connections=srv.connections,
            send_attempts=attempts, replies_sent=len(sent),
            claim_ms=claim_l, commit_ms=commit_l, reply_ms=reply_l,
            reply_cli_ms=[ms for _, _, ms in worker.replies])

        # ---- the daemon process over time
        warm_cut = min(15.0, args.secs / 4.0)
        s = [x for x in sampler.samples]
        late = [x for x in s if x[0] >= warm_cut]
        out["samples"] = len(s)
        if s:
            out["rss_first_kb"] = s[0][1]
            out["rss_last_kb"] = s[-1][1]
            out["rss_max_kb"] = max(x[1] for x in s)
            out["rss_slope_kb_min"] = slope_per_min(
                [(x[0], x[1]) for x in late])
            out["fds_min"], out["fds_max"] = (min(x[3] for x in s),
                                               max(x[3] for x in s))
            out["threads_min"], out["threads_max"] = (min(x[2] for x in s),
                                                       max(x[2] for x in s))
        cpu_send = (ru1.ru_utime + ru1.ru_stime) - (ru0.ru_utime + ru0.ru_stime)
        cpu_daemon = (ru2.ru_utime + ru2.ru_stime) - (ru1.ru_utime + ru1.ru_stime)
        out["cpu_send_s"] = cpu_send
        out["cpu_daemon_s"] = cpu_daemon
        out["cpu_daemon_proc_s"] = last[3] if last else float("nan")
        out["throughput_note"] = (
            f"{len(injected)} msgs in {len(worker.claims)} batches")
    finally:
        worker.stop = True
        watcher.stop = True
        if proc is not None and proc.poll() is None:
            proc.kill()
        try:
            with open(os.path.join(state, "ilink-daemon.log"),
                      encoding="utf-8", errors="replace") as f:
                out["daemon_log_tail"] = f.read().splitlines()[-12:]
        except OSError:
            out["daemon_log_tail"] = []
        srv.stop()
        shutil.rmtree(data, ignore_errors=True)
        shutil.rmtree(state, ignore_errors=True)
    return out


# ------------------------------------------------------------- report
def fmt_ms(xs):
    if not xs:
        return "      n/a"
    return (f"p50 {pctl(xs, .5):8.1f}  p90 {pctl(xs, .9):8.1f}  "
            f"p99 {pctl(xs, .99):8.1f}  max {max(xs):8.1f}")


def report(results):
    for r in results:
        print(f"\n=== {r['impl']}")
        print(f"  load phase            : {r['load_s']:.1f} s, "
              f"{r['injected']} messages in {r['batches']} batches "
              f"(largest batch {r['max_batch']})")
        print(f"  answered / injected   : {r['answered']} / {r['injected']}"
              f"   (claimed {r['claimed']}, replies on server "
              f"{r['replies_sent']}, send attempts {r['send_attempts']})")
        print(f"  inject -> claimed  ms : {fmt_ms(r['claim_ms'])}")
        print(f"  inject -> commit   ms : {fmt_ms(r['commit_ms'])}")
        print(f"  inject -> reply    ms : {fmt_ms(r['reply_ms'])}")
        print(f"  worker CLI send    ms : {fmt_ms(r['reply_cli_ms'])}")
        if "rss_first_kb" in r:
            print(f"  daemon RSS MiB        : first {r['rss_first_kb']/1024:.1f}"
                  f"  last {r['rss_last_kb']/1024:.1f}"
                  f"  max {r['rss_max_kb']/1024:.1f}"
                  f"  slope after warm-up {r['rss_slope_kb_min']:+.1f} KiB/min")
            print(f"  daemon FDs / threads  : fds {r['fds_min']}..{r['fds_max']}"
                  f"  threads {r['threads_min']}..{r['threads_max']}")
        n = max(1, r["injected"])
        print(f"  CPU                   : daemon {r['cpu_daemon_s']:.2f} s "
              f"({r['cpu_daemon_s']/n*1000:.2f} ms/msg), worker CLI "
              f"{r['cpu_send_s']:.2f} s ({r['cpu_send_s']/max(1, r['batches'])*1000:.1f} ms/reply)")
        print(f"  connections/requests  : {r['server_connections']}/"
              f"{r['server_requests']}")
        print(f"  SIGTERM exit          : {r['sigterm_exit_s']:.2f} s "
              f"(rc {r['exit_code']})")
        print("  violations            : "
              + ("none" if not r["violations"] else "; ".join(r["violations"])))
        if r["violations"]:
            for line in r.get("daemon_log_tail", []):
                print("    | " + line)
    if len(results) == 2:
        a, b = results
        print("\n=== comparison (first / second)")

        def ratio(x, y):
            return f"{x / y:6.1f}x" if y and not math.isnan(x) and not math.isnan(y) else "   n/a"
        for label, key, p in (("claimed p50", "claim_ms", .5),
                              ("claimed p99", "claim_ms", .99),
                              ("commit  p50", "commit_ms", .5),
                              ("commit  p99", "commit_ms", .99),
                              ("reply   p50", "reply_ms", .5),
                              ("reply   p99", "reply_ms", .99),
                              ("reply   max", "reply_ms", 1.0)):
            x = pctl(a[key], p) if p < 1.0 else (max(a[key]) if a[key] else float("nan"))
            y = pctl(b[key], p) if p < 1.0 else (max(b[key]) if b[key] else float("nan"))
            print(f"  {label}: {x:9.1f} ms -> {y:9.1f} ms   {ratio(x, y)}")
        na, nb = max(1, a["injected"]), max(1, b["injected"])
        print(f"  daemon CPU/msg  : {a['cpu_daemon_s']/na*1000:8.2f} ms -> "
              f"{b['cpu_daemon_s']/nb*1000:8.2f} ms   "
              f"{ratio(a['cpu_daemon_s']/na, b['cpu_daemon_s']/nb)}")
        ca = a["cpu_send_s"] / max(1, a["batches"])
        cb = b["cpu_send_s"] / max(1, b["batches"])
        print(f"  worker CPU/reply: {ca*1000:8.1f} ms -> {cb*1000:8.1f} ms   {ratio(ca, cb)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--impl", action="append", required=True)
    ap.add_argument("--secs", type=float, default=90.0)
    ap.add_argument("--rate", type=float, default=4.0, help="Poisson msgs/s")
    ap.add_argument("--burst", type=int, default=50)
    ap.add_argument("--burst-at", type=float, default=30.0)
    ap.add_argument("--rtt", type=float, default=20.0)
    ap.add_argument("--connect", type=float, default=40.0)
    ap.add_argument("--compose", type=float, default=0.0,
                    help="worker 'thinking' time per batch, ms")
    ap.add_argument("--drain", type=float, default=40.0)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--json")
    args = ap.parse_args()
    results = []
    for impl in args.impl:
        impl = os.path.abspath(os.path.expanduser(impl))
        print(f"[soak] {impl}: {args.secs:.0f} s at {args.rate}/s + burst of "
              f"{args.burst} at t={args.burst_at:.0f}s, rtt {args.rtt} ms, "
              f"connect {args.connect} ms", flush=True)
        results.append(run_one(impl, args))
    report(results)
    if args.json:
        with open(args.json, "w") as f:
            json.dump(results, f, indent=1)
    return 1 if any(r["violations"] for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
