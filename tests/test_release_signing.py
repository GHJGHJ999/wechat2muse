#!/usr/bin/env python3
"""Release checksum + optional GPG signature generation and verification."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "scripts"))
import ilink  # noqa: E402
import verify_release as vr  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "verify_release.py")
GPG = shutil.which("gpg")


class ReleaseSigningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-release-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.files = {}
        for name in vr.ARTIFACTS:
            path = os.path.join(self.tmp, name)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(f"# {name}\nprint('release content for {name}')\n")
            self.files[name] = path
        self.sums, self.mapping = vr.build_sums(self.tmp)
        self.sums_path = os.path.join(self.tmp, "SHA256SUMS")
        with open(self.sums_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(self.sums)

    def test_build_and_verify_sums(self):
        self.assertEqual(len(self.mapping), len(vr.ARTIFACTS))
        self.assertEqual(vr.verify_sums(self.tmp, self.sums), [])
        with open(self.files["ilink.py"], "a", encoding="utf-8") as f:
            f.write("tampered\n")
        errors = vr.verify_sums(self.tmp, self.sums)
        self.assertEqual(len(errors), 1)
        self.assertIn("hash mismatch: ilink.py", errors[0])

    def test_missing_required_artifact_is_not_silently_accepted(self):
        os.remove(self.files["AGENTS.md"])
        errors = vr.verify_sums(self.tmp, self.sums)
        self.assertTrue(any("missing file: AGENTS.md" in e for e in errors))

    def test_parse_sums_rejects_malformed_or_unsafe_lines(self):
        for bad in ("not a checksum line", "abc  ilink.py",
                    "a" * 64 + "  ../escape",
                    self.sums.splitlines()[0] + "\n" + self.sums.splitlines()[0]):
            with self.subTest(bad=bad[:40]):
                with self.assertRaises(ValueError):
                    vr.parse_sums(bad)

    def test_publisher_notes_feed_update_to_hash_parser(self):
        for signed in (False, True):
            with self.subTest(signed=signed):
                notes = vr.publisher_notes(self.sums, signed)
                self.assertEqual(vr.verify_notes(notes, self.sums), [])
                rel = {"body": notes}
                for name in vr.ARTIFACTS:
                    parser = (ilink._release_ilink_sha256
                              if name == "ilink.py"
                              else lambda h, release=rel, n=name:
                              ilink._release_sha256(h, n, release=release))
                    self.assertEqual(parser("v9.9.9", release=rel),
                                     self.mapping[name])
                self.assertIn("Signature" if signed else "unsigned", notes)

    def test_verify_notes_detects_hash_tampering(self):
        notes = vr.publisher_notes(self.sums, False).replace(
            self.mapping["ilink.py"], "0" * 64)
        errors = vr.verify_notes(notes, self.sums)
        self.assertTrue(any("ilink.py" in e for e in errors))

    def test_sign_gpg_fail_safe_and_strict_mode(self):
        out = os.path.join(self.tmp, "SHA256SUMS.asc")
        self.assertFalse(vr.sign_gpg(self.sums_path, out, ""))
        self.assertFalse(os.path.exists(out))
        with self.assertRaises(RuntimeError):
            vr.sign_gpg(self.sums_path, out, "", require_signing=True)

    @unittest.skipUnless(GPG, "gpg not installed")
    def test_gpg_sign_and_fingerprint_pinning(self):
        home = tempfile.mkdtemp(prefix="ilink-release-key-")
        try:
            env = dict(os.environ, GNUPGHOME=vr._gpg_home(home, GPG))
            subprocess.run(
                [GPG, "--batch", "--passphrase", "",
                 "--quick-generate-key", "wechat2muse Test Release",
                 "ed25519", "sign", "never"],
                env=env, check=True, capture_output=True)
            listing = subprocess.run(
                [GPG, "--batch", "--list-secret-keys", "--with-colons"],
                env=env, check=True, capture_output=True, text=True).stdout
            fpr = [ln.split(":")[9] for ln in listing.splitlines()
                   if ln.startswith("fpr:")][0]
            armored = subprocess.run(
                [GPG, "--batch", "--armor", "--export-secret-keys", fpr],
                env=env, check=True, capture_output=True, text=True).stdout
            pub = subprocess.run(
                [GPG, "--batch", "--armor", "--export", fpr],
                env=env, check=True, capture_output=True, text=True).stdout
            verify_home = tempfile.mkdtemp(prefix="ilink-release-verify-")
            try:
                subprocess.run([GPG, "--batch", "--import"],
                               input=pub.encode("utf-8"),
                               env=dict(os.environ, GNUPGHOME=vr._gpg_home(
                                   verify_home, GPG)),
                               check=True, capture_output=True)
                out = os.path.join(self.tmp, "SHA256SUMS.asc")
                self.assertTrue(vr.sign_gpg(self.sums_path, out, armored))
                self.assertTrue(os.path.isfile(out))
                self.assertEqual(vr.verify_gpg(self.sums_path, out, fpr,
                                               gnupghome=verify_home), [])
                self.assertTrue(vr.verify_gpg(self.sums_path, out, "0" * 40,
                                              gnupghome=verify_home))
                with open(self.sums_path, "a", encoding="utf-8") as f:
                    f.write("# tampered after signing\n")
                self.assertTrue(vr.verify_gpg(self.sums_path, out, fpr,
                                              gnupghome=verify_home))
            finally:
                try:
                    subprocess.run([GPG, "--homedir", vr._gpg_home(
                        verify_home, GPG), "--kill", "gpg-agent"],
                        capture_output=True, timeout=5)
                except Exception:
                    pass
                shutil.rmtree(verify_home, ignore_errors=True)
        finally:
            try:
                subprocess.run([GPG, "--homedir", vr._gpg_home(home, GPG),
                                "--kill", "gpg-agent"],
                               capture_output=True, timeout=5)
            except Exception:
                pass
            shutil.rmtree(home, ignore_errors=True)

    def test_cli_build_verify_and_notes(self):
        out_dir = os.path.join(self.tmp, "dist")
        rc = subprocess.run(
            [sys.executable, SCRIPT, "build", "--root", self.tmp,
             "--output-dir", out_dir], capture_output=True, text=True)
        self.assertEqual(rc.returncode, 0, rc.stderr)
        sums = os.path.join(out_dir, "SHA256SUMS")
        notes = os.path.join(out_dir, "RELEASE_NOTES.md")
        rc = subprocess.run(
            [sys.executable, SCRIPT, "release-notes", "--sums", sums,
             "--output", notes], capture_output=True, text=True)
        self.assertEqual(rc.returncode, 0, rc.stderr)
        rc = subprocess.run(
            [sys.executable, SCRIPT, "verify", "--root", self.tmp,
             "--sums", sums, "--notes", notes],
            capture_output=True, text=True)
        self.assertEqual(rc.returncode, 0, rc.stderr)
        self.assertIn("VERIFY_OK", rc.stdout)


if __name__ == "__main__":
    unittest.main()
