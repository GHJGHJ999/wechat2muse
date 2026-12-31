#!/usr/bin/env python3
"""Start-up cost guards and the decorator that used to need `inspect`.

Every CLI invocation compiles ilink.py and runs its module body, so what
is imported at module level is paid by every `send`, `poll` and `commit`.
`inspect` alone was ~4 ms (5%) of a whole `send`, imported only to find
the position of one argument in `_keyed_send_locked`. The decorator now
reads it from the code object once, at decoration time. Pinned here:

- the module level does not import `inspect` again;
- the decorator finds `key` positionally, by keyword, keyword-only, and
  treats missing / empty / None as "no key", exactly like the
  `inspect.signature(...).bind_partial(...)` version did;
- a bad call (too many arguments) still fails inside the wrapped
  function, not in the wrapper.

Run from the repo root:

    python3 -m unittest discover -s tests -v
"""
import ast
import contextlib
import io
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.setdefault("ILINK_DATA_DIR", tempfile.mkdtemp(prefix="ilink-test-startup-"))
os.environ.setdefault("ILINK_HOOK_STATE_DIR",
                      tempfile.mkdtemp(prefix="ilink-test-startup-state-"))
os.environ.setdefault("ILINK_SEND_ALLOWLIST", "*")  # test harness: allow fixture recipients
import ilink  # noqa: E402

ILINK_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ilink.py")

# Modules that cost real start-up time for features most invocations do
# not use. They may be imported inside the function that needs them,
# never at module level.
LAZY_ONLY = {"inspect"}


class ModuleLevelImports(unittest.TestCase):
    def test_lazy_only_modules_are_not_imported_at_module_level(self):
        with open(ILINK_SRC, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        imported = set()
        for node in tree.body:  # module level only (try/if blocks included below)
            for sub in ast.walk(node) if isinstance(node, (ast.Try, ast.If)) else [node]:
                if isinstance(sub, ast.Import):
                    imported.update(a.name.split(".")[0] for a in sub.names)
                elif isinstance(sub, ast.ImportFrom) and sub.module:
                    imported.add(sub.module.split(".")[0])
        self.assertEqual(imported & LAZY_ONLY, set(),
                         "heavy module imported at module level: it is paid by "
                         "every CLI start; import it inside the function")


class KeyedSendDecorator(unittest.TestCase):
    def setUp(self):
        self.locked = []
        self.audits = []
        for name, repl in (
                ("_inflight_lock_for_key",
                 lambda key: self.locked.append(key) or contextlib.nullcontext()),
                ("_send_ledger_lock", lambda: contextlib.nullcontext()),
                ("_audit_send", lambda *a, **k: self.audits.append((a, k)))):
            saved = getattr(ilink, name)
            self.addCleanup(setattr, ilink, name, saved)
            setattr(ilink, name, repl)

    @staticmethod
    def make(sig_src):
        ns = {}
        exec(f"def cmd_send({sig_src}):\n    return ('ran', locals())", ns)
        return ilink._keyed_send_locked(ns["cmd_send"])

    def test_key_as_the_last_positional_argument(self):
        f = self.make("to, ctx, text, key=None")
        self.assertEqual(f("u", "c", "t", "K1")[0], "ran")
        self.assertEqual(self.locked, ["K1"])

    def test_key_as_a_keyword(self):
        f = self.make("to, ctx, text, key=None")
        f("u", "c", "t", key="K2")
        f(to="u", ctx="c", text="t", key="K3")
        self.assertEqual(self.locked, ["K2", "K3"])

    def test_keyword_only_key(self):
        f = self.make("to, *, key=None")
        f("u", key="K4")
        f("u")
        self.assertEqual(self.locked, ["K4"])

    def test_no_key_none_and_empty_run_without_the_lock_path(self):
        f = self.make("to, ctx, text, key=None")
        f("u", "c", "t")
        f("u", "c", "t", None)
        f("u", "c", "t", key="")
        f("u", "c", "t", "")
        self.assertEqual(self.locked, [])

    def test_a_function_without_a_key_parameter(self):
        f = self.make("to, text")
        self.assertEqual(f("u", "t")[0], "ran")
        self.assertEqual(self.locked, [])

    def test_a_bad_call_fails_inside_the_function_not_in_the_wrapper(self):
        f = self.make("to, key=None")
        with self.assertRaises(TypeError) as cm:
            f("u", "K", "one-too-many")
        self.assertIn("cmd_send", str(cm.exception))  # the wrapped function's own error

    def test_a_failing_ledger_lock_aborts_with_lock_error(self):
        def boom():
            raise OSError("no lock")
        ilink._send_ledger_lock = boom  # restored by setUp's cleanup
        f = self.make("to, key=None")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = f("u", "K")
        self.assertEqual(rc, 1)
        self.assertEqual(out.getvalue().strip(), "LOCK_ERROR:no lock")
        self.assertEqual(self.locked, [])
        self.assertEqual(self.audits[0][0][2:4], (None, "lock_error"))

    def test_the_real_send_commands_expose_key_where_the_cli_passes_it(self):
        for name in ("cmd_send", "cmd_proactive", "cmd_send_media",
                     "cmd_proactive_media"):
            code = getattr(ilink, name).__wrapped__.__code__
            self.assertIn("key", code.co_varnames[:code.co_argcount], name)


if __name__ == "__main__":
    unittest.main()
