#!/usr/bin/env python3
"""The hooks start the bridge as a module, with the import path of a script.

ilink-watch.sh and ilink-dispatch.sh carry one identical block (between the
"bridge invocation" markers) that decides how ilink.py is run:

* a plain ilink.py runs through runpy from its own directory, so CPython
  caches its bytecode (a script is recompiled on every run, 60-80 ms here);
* sys.path[0] is that directory, exactly as for a script, so a decoy ilink.py
  in the hook's working directory is never imported;
* any other ILINK_CLIENT file name runs as a script, as before.

Needs bash (skipped without it). Run from the repo root:
    python3 -m unittest discover -s tests -v
"""
import glob
import json
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
HOOK_DIR = os.path.join(ROOT, "examples", "muse-hook")
BEGIN = "# --- bridge invocation"
END = "# --- end bridge invocation ---"

# A stand-in bridge: reports how it was started, then exits with STUB_RC.
STUB = (
    "import json, os, sys\n"
    "print(json.dumps({'name': __name__, 'file': __file__,\n"
    "                  'path0': sys.path[0], 'argv': sys.argv[1:],\n"
    "                  'cwd': os.getcwd()}))\n"
    "sys.exit(int(os.environ.get('STUB_RC', '0')))\n"
)


def helper_block(script):
    with open(os.path.join(HOOK_DIR, script), encoding="utf-8") as f:
        text = f.read()
    i = text.index(BEGIN)
    return text[i:text.index(END, i) + len(END)]


def run_helper(script, bridge, args, cwd, client=None, rc=None):
    """Run the block from <script>, then `"${ILINK_CMD[@]}" <args>`."""
    env = dict(os.environ)
    env.pop("ILINK_CLIENT", None)
    env.pop("ILINK_DATA_DIR", None)
    if client is not None:
        env["ILINK_CLIENT"] = client
    if rc is not None:
        env["STUB_RC"] = str(rc)
    snippet = ('set -euo pipefail\nBRIDGE="$1"; shift\n'
               + helper_block(script)
               + '\n"${ILINK_CMD[@]}" "$@"\n')
    return subprocess.run(["bash", "-c", snippet, "bash", bridge] + args,
                          cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=60)


def report(proc):
    return json.loads(proc.stdout.strip().splitlines()[-1])


@unittest.skipUnless(shutil.which("bash") and shutil.which("python3"),
                     "needs bash and python3")
class BridgeInvocation(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-modemode-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.bridge = os.path.join(self.dir, "bridge")
        self.cwd = os.path.join(self.dir, "cwd")
        os.makedirs(self.bridge)
        os.makedirs(self.cwd)
        with open(os.path.join(self.bridge, "ilink.py"), "w") as f:
            f.write(STUB)

    def test_plain_client_runs_as_module_and_caches_bytecode(self):
        r = run_helper("ilink-watch.sh", self.bridge, ["poll"], self.cwd)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = report(r)
        self.assertEqual(out["name"], "__main__")
        self.assertEqual(out["file"], os.path.join(self.bridge, "ilink.py"))
        self.assertEqual(out["path0"], self.bridge)
        self.assertEqual(out["argv"], ["poll"])
        self.assertEqual(out["cwd"], self.cwd)
        self.assertTrue(glob.glob(os.path.join(
            self.bridge, "__pycache__", "ilink.cpython-*.pyc")),
            "module mode must leave a bytecode cache next to ilink.py")

    def test_decoy_in_working_directory_is_never_imported(self):
        with open(os.path.join(self.cwd, "ilink.py"), "w") as f:
            f.write("print('DECOY'); raise SystemExit(9)\n")
        r = run_helper("ilink-dispatch.sh", self.bridge, ["warm-typing"],
                       self.cwd)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("DECOY", r.stdout)
        self.assertEqual(report(r)["file"],
                         os.path.join(self.bridge, "ilink.py"))

    def test_custom_client_with_identifier_name_runs_as_module(self):
        other = os.path.join(self.dir, "other")
        os.makedirs(other)
        alt = os.path.join(other, "alt.py")
        with open(alt, "w") as f:
            f.write(STUB)
        r = run_helper("ilink-watch.sh", self.bridge, ["health"], self.cwd,
                       client=alt)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = report(r)
        self.assertEqual(out["file"], alt)
        self.assertEqual(out["path0"], other)

    def test_client_with_other_file_name_runs_as_script(self):
        other = os.path.join(self.dir, "other")
        os.makedirs(other)
        v2 = os.path.join(other, "ilink-v2.py")
        with open(v2, "w") as f:
            f.write(STUB)
        r = run_helper("ilink-watch.sh", self.bridge, ["stats"], self.cwd,
                       client=v2)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = report(r)
        self.assertEqual(out["file"], v2)
        self.assertEqual(out["name"], "__main__")
        self.assertFalse(os.path.isdir(os.path.join(other, "__pycache__")),
                         "a script run must not write a bytecode cache")

    def test_exit_code_passes_through(self):
        r = run_helper("ilink-watch.sh", self.bridge, ["health"], self.cwd,
                       rc=7)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)

    def test_missing_client_fails_like_a_script(self):
        missing = os.path.join(self.bridge, "missing.py")
        r = run_helper("ilink-watch.sh", self.bridge, ["poll"], self.cwd,
                       client=missing)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_helper_block_is_identical_in_both_hook_scripts(self):
        self.assertEqual(helper_block("ilink-watch.sh"),
                         helper_block("ilink-dispatch.sh"))

    def test_no_call_site_starts_the_bridge_by_path_any_more(self):
        for script in ("ilink-watch.sh", "ilink-dispatch.sh"):
            with open(os.path.join(HOOK_DIR, script), encoding="utf-8") as f:
                text = f.read()
            self.assertNotIn('python3 "${ILINK_CLIENT:-$BRIDGE/ilink.py}"',
                             text, script)


if __name__ == "__main__":
    unittest.main()
