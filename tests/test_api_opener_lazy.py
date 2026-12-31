#!/usr/bin/env python3
"""The api() opener is built on first use, not at import (regression guard).

Building urllib's opener creates the default TLS context, which parses the
system CA bundle: about 1.5 ms in every CLI process. Only the legacy path and
the login redirect need it, so an ordinary `send` must not pay for it.

* importing ilink leaves _API_OPENER unbuilt (checked in a fresh interpreter);
* the attribute still resolves for tests and tooling, built once, and carries
  the no-redirect handler (issue #21).

Run from the repo root:

    python3 -m unittest discover -s tests -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bridge_env import ilink  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


class ApiOpenerLazy(unittest.TestCase):
    def test_import_does_not_build_the_opener(self):
        env = dict(os.environ,
                   ILINK_DATA_DIR=tempfile.mkdtemp(prefix="ilink-lazy-"),
                   ILINK_HOOK_STATE_DIR=tempfile.mkdtemp(prefix="ilink-lazy-st-"))
        code = (f"import sys; sys.path.insert(0, {json.dumps(ROOT)}); "
                "import ilink; "
                "print('built' if '_API_OPENER' in vars(ilink) else 'lazy')")
        r = subprocess.run([sys.executable, "-c", code], env=env,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "lazy", r.stdout + r.stderr)

    def test_attribute_resolves_once_with_the_no_redirect_handler(self):
        opener = ilink._API_OPENER
        self.assertIs(ilink._API_OPENER, opener)
        self.assertTrue(any(isinstance(h, ilink._NoRedirectHandler)
                            for h in opener.handlers))


if __name__ == "__main__":
    unittest.main()
