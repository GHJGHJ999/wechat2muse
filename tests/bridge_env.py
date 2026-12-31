#!/usr/bin/env python3
"""Shared fixture for the protocol-conformance tests (release 1.5).

Not a test module (no tests are collected from it); the new test files
import BridgeCase from here instead of repeating the same forty lines of
path re-pointing:

* every path constant ilink.py derives from BRIDGE is moved into a fresh
  temporary directory for the length of one test and restored afterwards
  (the list is discovered, not hard-coded, so a constant added later is
  covered automatically);
* the hook state directory is a fresh temporary directory too;
* ilink.api is replaced by a recorder: every call is kept in self.calls
  and answered by self.respond(), which a test overrides (or scripts with
  self.script) to play the server;
* a logged-in session, a bound owner and a cached context token exist, so
  a test starts from "deployed and bound" unless it removes them.

Nothing here ever opens a socket.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
_BOOT_DATA = tempfile.mkdtemp(prefix="ilink-env-boot-")
os.environ.setdefault("ILINK_DATA_DIR", _BOOT_DATA)
os.environ.setdefault("ILINK_HOOK_STATE_DIR",
                      tempfile.mkdtemp(prefix="ilink-env-boot-state-"))
import ilink  # noqa: E402

# The real transport function, captured before any test can replace it, for
# tests that exercise api() itself (its URL rules) with the network patched
# out one level lower.
REAL_API = ilink.api

# Every uppercase module constant that names a file or directory inside the
# data directory. Discovered by name, not by prefix: several older test
# modules re-point ilink.BRIDGE (and some of the files) to their own
# directory at import time, so by the time this module is imported the
# constants no longer share one prefix. Each is a direct child of BRIDGE,
# so the basename is all that is needed to re-root it.
PATH_ATTRS = tuple(sorted(
    name for name, val in vars(ilink).items()
    if name.isupper() and isinstance(val, str) and os.path.isabs(val)
    and (name == "BRIDGE" or name.endswith(("_FILE", "_DIR")))))

# Environment variables a test may set; restored after every test.
ENV_KEYS = (
    "ILINK_SEND_ALLOWLIST", "ILINK_PROACTIVE_QUEUE",
    "ILINK_CONTEXT_TOKEN_TTL", "ILINK_CONTEXT_WARN_BEFORE",
    "ILINK_HOOK_STATE_DIR", "ILINK_CLIENT_IDENTITY", "ILINK_CHANNEL_VERSION",
    "ILINK_BOT_AGENT", "ILINK_INSTANT_COMMANDS", "ILINK_NOTIFY_LIFECYCLE",
    "ILINK_TYPING_KEEPALIVE", "ILINK_TYPING_MAX_SECS", "ILINK_USE_SESSION_BASEURL",
    "ILINK_HOST_ALLOW", "ILINK_BASE_URL", "ILINK_PROGRESS",
    "ILINK_REPLY_TEXT_LIMIT", "ILINK_LOGIN_VERIFY_PIN", "ILINK_CONNECT_HEDGE",
    "ILINK_CONNECT_TIMEOUT", "ILINK_BIND_SCANNER_ONLY",
)


class Call:
    """One recorded ilink.api() call."""

    def __init__(self, method, path, body, token, timeout, extra):
        self.method = method
        self.path = path
        self.body = body
        self.token = token
        self.timeout = timeout
        self.extra = extra

    @property
    def endpoint(self):
        return self.path.split("?", 1)[0]

    def __repr__(self):
        return f"Call({self.method} {self.path} {self.body!r})"


class BridgeCase(unittest.TestCase):
    OWNER = "owner-1@im.wechat"
    CTX = "ctx-1"
    TOKEN = "tok-test"
    MEDIA_URL_LOOPBACK = False

    def setUp(self):
        super().setUp()
        ilink._db_forget_all()
        self._dir = tempfile.mkdtemp(prefix="ilink-t15-")
        self.bridge = os.path.join(self._dir, "bridge")
        self.state = os.path.join(self._dir, "state")
        os.makedirs(self.bridge)
        os.makedirs(self.state)
        self._saved_attrs = {}
        for name in PATH_ATTRS:
            old = getattr(ilink, name)
            self._saved_attrs[name] = old
            setattr(ilink, name,
                    self.bridge if name == "BRIDGE"
                    else os.path.join(self.bridge, os.path.basename(old)))
        os.makedirs(ilink.MEDIA_DIR, exist_ok=True)
        self._saved_env = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["ILINK_HOOK_STATE_DIR"] = self.state
        # Conformance tests exercise arbitrary fixture recipients; the
        # whitelist itself is tested separately in test_send_allowlist.py.
        os.environ["ILINK_SEND_ALLOWLIST"] = "*"
        self._saved_misc = {
            "api": ilink.api,
            "stop": ilink._daemon_stop_requested,
            "stale": ilink._TOKEN_STALE_MEM_FIRST_SEEN,
            "longpoll": ilink._longpoll_timeout_secs,
            "base_url": ilink.BASE_URL,
            "sess_cache": ilink._SESSION_BASEURL_CACHE,
        }
        ilink._daemon_stop_requested = False
        ilink._TOKEN_STALE_MEM_FIRST_SEEN = None
        ilink._longpoll_timeout_secs = ilink.LONGPOLL_TIMEOUT_DEFAULT_SECS
        ilink.BASE_URL = ilink.DEFAULT_BASE_URL
        ilink._SESSION_BASEURL_CACHE = (None, None)
        self.calls = []
        self.script = []   # queue of responses (dict or callable) per call
        self._sent_ids = 0
        ilink.api = self._fake_api
        self.write_json("session.json", {"bot_token": self.TOKEN, "cursor": ""})
        self.write_json("owner.json", {"owner_id": self.OWNER,
                                       "owner_ids": [self.OWNER]})
        self.write_json("contacts.json",
                        {self.OWNER: {"context_token": self.CTX}})
        self.addCleanup(self._restore)

    # -- plumbing -----------------------------------------------------------
    def _restore(self):
        ilink._daemon_stop_requested = self._saved_misc["stop"]
        ilink._TOKEN_STALE_MEM_FIRST_SEEN = self._saved_misc["stale"]
        ilink._longpoll_timeout_secs = self._saved_misc["longpoll"]
        ilink.BASE_URL = self._saved_misc["base_url"]
        ilink._SESSION_BASEURL_CACHE = self._saved_misc["sess_cache"]
        ilink.api = self._saved_misc["api"]
        ilink._db_forget_all()
        for name, old in self._saved_attrs.items():
            setattr(ilink, name, old)
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self._dir, ignore_errors=True)

    def _fake_api(self, method, path, body=None, token=None, timeout=40,
                  **extra):
        call = Call(method, path, body, token, timeout, extra)
        self.calls.append(call)
        if self.script:
            nxt = self.script.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt(call) if callable(nxt) else nxt
        return self.respond(call)

    def respond(self, call):
        """Default server: everything succeeds."""
        ep = call.endpoint
        if ep.endswith("/sendmessage"):
            self._sent_ids += 1
            return {"code": 0, "message_id": f"srv-{self._sent_ids}"}
        if ep.endswith("/getconfig"):
            return {"ret": 0, "typing_ticket": "ticket-1"}
        if ep.endswith("/sendtyping"):
            return {"ret": 0}
        if ep.endswith("/getupdates"):
            return {"code": 0, "msgs": [], "get_updates_buf": "BUF-0"}
        if ep.endswith("/notifystart") or ep.endswith("/notifystop"):
            return {"ret": 0}
        return {"code": 0}

    # -- helpers --------------------------------------------------------------
    def path(self, name):
        return os.path.join(self.bridge, name)

    def write_json(self, name, obj):
        with open(self.path(name), "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def read_json(self, name):
        with open(self.path(name), encoding="utf-8") as f:
            return json.load(f)

    def state_path(self, name):
        return os.path.join(self.state, name)

    def calls_to(self, suffix):
        return [c for c in self.calls if c.endpoint.endswith(suffix)]

    def run_cmd(self, fn, *args, **kwargs):
        """(return code, stdout, stderr) of fn(*args)."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = fn(*args, **kwargs)
        return rc, out.getvalue(), err.getvalue()

    @staticmethod
    def text_msg(message_id, text, sender=None, ctx="ctx-1", **extra):
        m = {"message_id": message_id, "message_type": 1,
             "from_user_id": sender or BridgeCase.OWNER,
             "context_token": ctx,
             "item_list": [{"type": 1, "text_item": {"text": text}}]}
        m.update(extra)
        return m


if __name__ == "__main__":
    print("bridge_env is a helper module, not a test.", file=sys.stderr)
