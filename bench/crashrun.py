#!/usr/bin/env python3
"""Run ONE ilink.py command with a crash point armed.

    python3 crashrun.py <impl-dir> <crash-at> <out-file> <ilink args...>

Every call that makes state durable or crosses the network is a *crash
point*: fsync, rename/replace/unlink (before AND after), an HTTP request
leaving the process (before it is sent, and after it is sent but before
any reply is read), the response arriving, and each SQLite BEGIN/COMMIT
(before, and after the COMMIT). Points are counted in the main thread
only (the typing indicator runs on a helper thread and is decorative).

  crash-at = N > 0   the N-th point kills this process on the spot with
                     os._exit(137): no finally block, no atexit hook, no
                     buffer flush — what SIGKILL / the OOM killer / a
                     container stop leaves behind. (The OS page cache
                     survives a process death, so this models process
                     crashes, not power loss.)
  crash-at = 0       run normally and write {"hits": n, "points": [...]}
                     to <out-file>, so a campaign knows how many points a
                     command has and what each one is.

When it crashes, the child leaves {"crashed_at": N, "label": "..."} in
<out-file> first, so a campaign can verify that point N is the same
point on every run (the schedule must be deterministic for "crash at
every point" to mean anything).

Nothing here changes what ilink.py does; the only deviation is that
time.sleep is capped at 50 ms, so a retry back-off (5 s between the two
send attempts) does not make a campaign of hundreds of runs crawl.
"""
import http.client
import json
import os
import re
import sqlite3
import sys
import threading
import time

impl, crash_at, out_file = sys.argv[1], int(sys.argv[2]), sys.argv[3]
args = sys.argv[4:]
sys.path.insert(0, impl)

hits = 0
points = []
_MAIN = threading.main_thread()


def point(label):
    global hits
    if threading.current_thread() is not _MAIN:
        return
    hits += 1
    points.append(label)
    if crash_at and hits == crash_at:
        with open(out_file, "w") as f:
            json.dump({"crashed_at": hits, "label": label}, f)
        os._exit(137)


def _base(p):
    """The file a path call touches, with a temp-file suffix normalised."""
    try:
        name = os.path.basename(os.fspath(p))
    except TypeError:
        return "?"
    name = re.sub(r"\.tmp-\d+(-\d+)?$", ".tmp", name)
    return re.sub(r"^\d{9,}_[0-9a-f]+", "<media>", name)  # <epoch>_<random>.ext


def _dst(src, dst, *a, **k):
    return _base(dst)


def _target(path, *a, **k):
    return _base(path)


def _endpoint(conn, method, url, *a, **k):
    """sendmessage, getupdates, upload, ... : the last path segment."""
    return str(url).split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]


def _guard(owner, name, label, before=True, after=False, namer=None):
    real = getattr(owner, name)

    def wrapper(*a, **k):
        what = label
        if namer is not None:
            try:
                what = f"{label}:{namer(*a, **k)}"
            except Exception:  # noqa: BLE001 - a label must never break a call
                what = label
        if before:
            point(what + ":before")
        result = real(*a, **k)
        if after:
            point(what + ":after")
        return result

    wrapper.__name__ = getattr(real, "__name__", name)
    setattr(owner, name, wrapper)


_guard(os, "fsync", "fsync")
_guard(os, "replace", "replace", after=True, namer=_dst)
_guard(os, "rename", "rename", after=True, namer=_dst)
_guard(os, "unlink", "unlink", after=True, namer=_target)
_guard(os, "remove", "remove", after=True, namer=_target)
_guard(http.client.HTTPConnection, "request", "http.request", after=True,
       namer=_endpoint)
_guard(http.client.HTTPConnection, "getresponse", "http.response",
       before=False, after=True)

_real_sleep = time.sleep
time.sleep = lambda s: _real_sleep(min(s, 0.05))


class _CrashConn(sqlite3.Connection):
    def execute(self, sql, *a):
        head = sql.lstrip()[:8].upper()
        if head.startswith("BEGIN"):
            point("sql.BEGIN:before")
        elif head.startswith("COMMIT"):
            point("sql.COMMIT:before")
            result = super().execute(sql, *a)
            point("sql.COMMIT:after")
            return result
        return super().execute(sql, *a)


_real_connect = sqlite3.connect


def _connect(*a, **k):
    k.setdefault("factory", _CrashConn)
    return _real_connect(*a, **k)


sqlite3.connect = _connect

import ilink  # noqa: E402  (after the guards are armed)


def _finish(rc):
    if not crash_at:
        with open(out_file, "w") as f:
            json.dump({"hits": hits, "points": points}, f)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(rc if isinstance(rc, int) else 0)


getattr(ilink, "_tolerant_stdio", lambda: None)()  # absent in older trees
try:
    code = ilink.main(["ilink.py"] + args)
except SystemExit as e:
    code = e.code if isinstance(e.code, int) else 1
_finish(code)
