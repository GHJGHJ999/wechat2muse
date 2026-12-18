#!/usr/bin/env python3
"""Steady-state data-directory fixtures for benchmarks and simulations.

A bridge that has been running for weeks is not an empty directory: the
send ledger keeps 30 days of keys, the quote cache holds up to 10 000
originals, seen_ids keeps 2 000 ids, the audit log 1 000 lines. Cost
that only shows once those files are full is exactly what a fresh-dir
micro-benchmark misses, so every benchmark can ask for a "warm" state.

Files are written in the ON-DISK FORMAT OF THE ORIGINAL RELEASE
(plain JSON), on purpose: the new implementation must load an old data
directory untouched, and the same fixture then feeds both the oracle
and the rewrite.
"""
import hashlib
import json
import os
import random
import time

_WORDS = ("好的", "收到", "明天", "下午", "会议", "项目", "进度", "确认", "文档",
          "发给我", "谢谢", "稍等", "已经", "处理", "看一下", "这个", "问题")


def _sentence(rng, n=12):
    return "".join(rng.choice(_WORDS) for _ in range(n))


def build_state(data_dir, ledger=0, quote=0, seen=0, audit=0, contacts=1,
                delivery_pending=0, owner="owner-1", token="tok-bench",
                state_dir=None, seed=7):
    """Create/refresh a data dir. Returns a dict of what was written."""
    rng = random.Random(seed)
    os.makedirs(data_dir, exist_ok=True)
    now = int(time.time())

    def dump(name, obj):
        with open(os.path.join(data_dir, name), "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.chmod(os.path.join(data_dir, name), 0o600)

    dump("session.json", {"bot_token": token, "cursor": "c0"})
    dump("owner.json", {"owner_id": owner, "owner_ids": [owner]})
    dump("contacts.json", {
        (owner if i == 0 else f"user-{i}"): {
            "context_token": f"ctx-{i}", "updated_at": now}
        for i in range(max(1, contacts))})

    if ledger:
        book = {}
        for i in range(ledger):
            key = str(7_000_000_000_000 + i)
            book[key] = {
                "client_id": "muse-wechat-" + hashlib.md5(key.encode()).hexdigest(),
                "at": now - rng.randint(0, 25 * 86400), "status": "sent",
                "result": "ok", "to": owner, "kind": "text",
                "text_hash": hashlib.sha256(key.encode()).hexdigest()}
        dump("send_ledger.json", book)

    if quote:
        by_id = {}
        for i in range(quote):
            by_id[str(8_000_000_000_000 + i)] = {
                "text": _sentence(rng), "kind": "text",
                "from": "user" if i % 2 else "bot",
                "at": now - rng.randint(0, 25 * 86400)}
        dump("quote_cache.json", {"by_id": by_id, "by_svr": {}})

    if seen:
        dump("seen_ids.json", [str(9_000_000_000_000 + i) for i in range(seen)])

    if audit:
        with open(os.path.join(data_dir, "send_audit.jsonl"), "w") as f:
            for i in range(audit):
                f.write(json.dumps({
                    "ts": now - (audit - i) * 60, "direction": "send",
                    "to": owner, "client_id": f"muse-wechat-{i:032x}",
                    "result": "ok", "attempt": 1, "elapsed_ms": 180}) + "\n")
        os.chmod(os.path.join(data_dir, "send_audit.jsonl"), 0o600)

    if delivery_pending:
        dump("delivery_pending.json", {
            f"srv-{i}": {"to": owner, "client_id": f"muse-wechat-{i:032x}",
                         "at": now - rng.randint(0, 100), "kind": "text"}
            for i in range(delivery_pending)})

    if state_dir:
        os.makedirs(state_dir, exist_ok=True)
        log = os.path.join(state_dir, "ilink-daemon.log")
        with open(log, "w") as f:  # a full, rotated daemon log
            for i in range(500):
                f.write(f"[2026-12-18 10:{i % 60:02d}:00] received 1 message(s)\n")
    return {"ledger": ledger, "quote": quote, "seen": seen, "audit": audit}


WARM = dict(ledger=15000, quote=10000, seen=2000, audit=1000,
            delivery_pending=100, contacts=3)
COLD = dict(ledger=0, quote=0, seen=0, audit=0)
