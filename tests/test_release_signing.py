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
# Real checkout layout, independent of verify_release.ARTIFACT_PATHS.
CHECKOUT_LAYOUT = {
    "ilink.py": "ilink.py",
    "AGENTS.md": "AGENTS.md",
    "ilink-watch.sh": "examples/muse-hook/ilink-watch.sh",
    "ilink-warm-wait.sh": "examples/muse-hook/ilink-warm-wait.sh",
    "ilink-dispatch.sh": "examples/muse-hook/ilink-dispatch.sh",
    "ilink-keeper.sh": "examples/muse-hook/ilink-keeper.sh",
    "ilink-pending-watchdog.sh": "examples/muse-hook/ilink-pending-watchdog.sh",
}


class ReleaseSigningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-release-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.files = {}
        for name, rel in CHECKOUT_LAYOUT.items():
            path = os.path.join(self.tmp, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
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

    def test_build_sums_matches_real_checkout_layout(self):
        sums, mapping = vr.build_sums(ROOT)
        self.assertEqual(set(mapping), set(CHECKOUT_LAYOUT))
        self.assertEqual(vr.verify_sums(ROOT, sums), [])
        notes = vr.publisher_notes(sums, False)
        self.assertEqual(vr.verify_notes(notes, sums), [])

    def test_verify_sums_accepts_flat_download_dir(self):
        flat = os.path.join(self.tmp, "flat")
        os.makedirs(flat)
        for name, path in self.files.items():
            shutil.copy2(path, os.path.join(flat, name))
        shutil.copy2(self.sums_path, os.path.join(flat, "SHA256SUMS"))
        self.assertEqual(vr.verify_sums(flat, self.sums), [])

    def test_build_sums_fails_on_missing_artifact(self):
        os.remove(self.files["ilink-watch.sh"])
        with self.assertRaises(FileNotFoundError):
            vr.build_sums(self.tmp)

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

    @unittest.skipUnless(GPG, "gpg not installed")
    def test_gpg_subkey_signature_accepts_primary_fingerprint(self):
        homes = [tempfile.mkdtemp(prefix="ilink-release-key-"),
                 tempfile.mkdtemp(prefix="ilink-release-verify-")]
        try:
            home, verify_home = homes
            env = dict(os.environ, GNUPGHOME=vr._gpg_home(home, GPG))
            subprocess.run(
                [GPG, "--batch", "--passphrase", "",
                 "--quick-generate-key", "wechat2muse Subkey Release",
                 "ed25519", "sign", "never"],
                env=env, check=True, capture_output=True)
            listing = subprocess.run(
                [GPG, "--batch", "--list-secret-keys", "--with-colons"],
                env=env, check=True, capture_output=True, text=True).stdout
            primary = [ln.split(":")[9] for ln in listing.splitlines()
                       if ln.startswith("fpr:")][0]
            subprocess.run(
                [GPG, "--batch", "--passphrase", "",
                 "--quick-add-key", primary, "ed25519", "sign", "never"],
                env=env, check=True, capture_output=True)
            listing = subprocess.run(
                [GPG, "--batch", "--list-secret-keys", "--with-colons"],
                env=env, check=True, capture_output=True, text=True).stdout
            sub = [ln.split(":")[9] for ln in listing.splitlines()
                   if ln.startswith("fpr:")][-1]
            pub = subprocess.run(
                [GPG, "--batch", "--armor", "--export", primary],
                env=env, check=True, capture_output=True, text=True).stdout
            subprocess.run([GPG, "--batch", "--import"],
                           input=pub.encode("utf-8"),
                           env=dict(os.environ, GNUPGHOME=vr._gpg_home(
                               verify_home, GPG)),
                           check=True, capture_output=True)
            out = os.path.join(self.tmp, "SHA256SUMS.asc")
            subprocess.run(
                [GPG, "--batch", "--yes", "--pinentry-mode", "loopback",
                 "--passphrase", "", "--armor", "--detach-sign",
                 "--local-user", sub + "!", "--output", out, self.sums_path],
                env=env, check=True, capture_output=True)
            self.assertEqual(vr.verify_gpg(self.sums_path, out, sub,
                                           gnupghome=verify_home), [])
            self.assertEqual(vr.verify_gpg(self.sums_path, out, primary,
                                           gnupghome=verify_home), [])
            self.assertTrue(vr.verify_gpg(self.sums_path, out, "0" * 40,
                                          gnupghome=verify_home))
        finally:
            for h in homes:
                try:
                    subprocess.run([GPG, "--homedir", vr._gpg_home(h, GPG),
                                    "--kill", "gpg-agent"],
                                   capture_output=True, timeout=5)
                except Exception:
                    pass
                shutil.rmtree(h, ignore_errors=True)

    def _workflow_step_run(self, name):
        with open(os.path.join(ROOT, ".github", "workflows", "release.yml"),
                  encoding="utf-8") as f:
            lines = f.read().splitlines()
        start = next(i for i, ln in enumerate(lines)
                     if ln.strip() == f"- name: {name}")
        run_idx = next(i for i in range(start, len(lines))
                       if lines[i].strip() == "run: |")
        indent = len(lines[run_idx]) - len(lines[run_idx].lstrip())
        block = []
        for ln in lines[run_idx + 1:]:
            if ln.strip() and len(ln) - len(ln.lstrip()) <= indent:
                break
            block.append(ln[indent + 2:] if ln.startswith(" " * (indent + 2))
                         else ln)
        return "\n".join(block)

    @unittest.skipUnless(shutil.which("bash"), "bash not installed")
    def test_workflow_tag_input_is_validated_without_shell_interpolation(self):
        script = self._workflow_step_run("Resolve tag")
        self.assertNotIn("${{", script)
        out = os.path.join(self.tmp, "GITHUB_OUTPUT")
        for tag, ok in (("v1.6.0", True), ("v1.6.0-rc.1", True),
                        ('v1"; touch /tmp/ilink-pwned; :', False),
                        ("v1.6.0\nvalue=evil", False),
                        ("v1.6.0; id", False), ("1.6.0", False)):
            with self.subTest(tag=tag[:30]):
                with open(out, "w", encoding="utf-8"):
                    pass
                proc = subprocess.run(
                    ["bash", "-c", "set -e\n" + script],
                    env=dict(os.environ, EVENT_NAME="workflow_dispatch",
                             TAG_INPUT=tag, GITHUB_OUTPUT=out),
                    capture_output=True, text=True)
                self.assertEqual(proc.returncode == 0, ok, proc.stderr)
                if ok:
                    with open(out, encoding="utf-8") as f:
                        self.assertEqual(f.read().strip(), f"value={tag}")

    def test_workflow_rerun_updates_notes_and_removes_stale_signature(self):
        script = self._workflow_step_run("Publish GitHub release and assets")
        self.assertIn("gh release edit", script)
        self.assertIn("--notes-file dist/RELEASE_NOTES.md", script)
        self.assertIn("gh release delete-asset", script)
        self.assertIn("SHA256SUMS.asc", script)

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
