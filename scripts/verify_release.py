#!/usr/bin/env python3
"""Build, sign and verify wechat2muse release checksums (stdlib only).

`SHA256SUMS` uses the standard `sha256sum` two-space format. The release
notes ALSO carry `<filename> sha256: <hex>` lines because `ilink.py
update-to` verifies those (AGENTS.md publisher note). GPG signing is
optional and fail-safe: when `RELEASE_SIGNING_KEY` is configured the
workflow signs `SHA256SUMS` into `SHA256SUMS.asc`; otherwise it publishes
checksums only and says so plainly. With `RELEASE_REQUIRE_SIGNING=true`
the workflow fails instead of publishing an unsigned release.
"""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile

ARTIFACTS = (
    "ilink.py",
    "AGENTS.md",
    "ilink-watch.sh",
    "ilink-warm-wait.sh",
    "ilink-dispatch.sh",
    "ilink-keeper.sh",
    "ilink-pending-watchdog.sh",
)
# SHA256SUMS (and downloaded release dirs) use flat basenames, while the
# hook scripts live under examples/muse-hook/ in the checkout.
ARTIFACT_PATHS = {
    name: f"examples/muse-hook/{name}"
    for name in ARTIFACTS if name.endswith(".sh")
}
SHA_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})  (.+)$")
PUB_HASH_RE = re.compile(r"([^\s]+)\s+sha256:\s*([0-9a-fA-F]{64})",
                         re.IGNORECASE)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def artifact_path(root, name):
    """Checkout path for a SHA256SUMS label; accept flat release dirs too."""
    rel = ARTIFACT_PATHS.get(name, name)
    mapped = os.path.join(root, rel)
    if os.path.isfile(mapped):
        return mapped
    if rel != name:
        flat = os.path.join(root, name)
        if os.path.isfile(flat):
            return flat
    return mapped


def build_sums(root):
    """Return (sums_text, mapping label -> digest) for every ARTIFACTS entry.

    Fail loudly instead of silently omitting an artifact whose checkout path
    does not match ARTIFACT_PATHS.
    """
    entries = []
    missing = []
    for name in ARTIFACTS:
        path = os.path.join(root, ARTIFACT_PATHS.get(name, name))
        if os.path.isfile(path):
            entries.append((sha256_file(path), name))
        else:
            missing.append(path)
    if missing:
        raise FileNotFoundError("missing release artifact(s): "
                                + ", ".join(missing))
    return "".join(f"{digest}  {name}\n" for digest, name in entries), dict(
        (name, digest) for digest, name in entries)


def parse_sums(text):
    """Parse sha256sum-format lines -> {filename: hex}. Raises ValueError."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = SHA_LINE_RE.match(line)
        if not m:
            raise ValueError(f"malformed SHA256SUMS line: {line[:120]}")
        name = m.group(2).strip()
        if name.startswith("*"):  # sha256sum binary marker
            name = name[1:]
        if "/" in name or name in (".", ".."):
            raise ValueError(f"unsafe path in SHA256SUMS: {name}")
        if name in out:
            raise ValueError(f"duplicate SHA256SUMS entry: {name}")
        out[name] = m.group(1).lower()
    return out


def verify_sums(root, text, required=ARTIFACTS):
    """Verify every listed file and every required artifact. Returns errors."""
    errors = []
    try:
        listed = parse_sums(text)
    except ValueError as e:
        return [str(e)]
    for name in required:
        if name not in listed:
            errors.append(f"missing from SHA256SUMS: {name}")
    for name, expected in listed.items():
        path = artifact_path(root, name)
        if not os.path.isfile(path):
            errors.append(f"missing file: {name}")
            continue
        actual = sha256_file(path)
        if actual != expected:
            errors.append(f"hash mismatch: {name} "
                          f"(expected {expected}, got {actual})")
    return errors


def publisher_notes(sums_text, signed):
    """Release notes body compatible with `ilink.py update-to`."""
    lines = [
        "**Publisher checksums** (`update-to` verifies the `sha256:` lines)",
        "",
        "```",
    ]
    for line in sums_text.splitlines():
        if line.strip():
            digest, name = line.split("  ", 1)
            lines.append(f"{name} sha256: {digest}")
    lines += ["```", ""]
    if signed:
        lines += [
            "**Signature**: `SHA256SUMS.asc` is a detached GPG signature of "
            "`SHA256SUMS`. Verify it with the publisher's public key before "
            "trusting the checksums; see `docs/RELEASE_SIGNING.md`.",
        ]
    else:
        lines += [
            "**Signature**: unsigned (no `RELEASE_SIGNING_KEY` configured). "
            "Checksums are integrity-only; the trust anchor remains the "
            "GitHub account that cut the release.",
        ]
    lines += [
        "",
        "Verify locally: `bash scripts/verify-release.sh <downloaded-dir> "
        "[expected-gpg-fingerprint]`.",
    ]
    return "\n".join(lines) + "\n"


def notes_hash_for(notes_body, filename):
    """Return the last `<filename> sha256:` hash in release notes, or None."""
    found = re.findall(
        re.escape(filename) + r"\s+sha256:\s*([0-9a-fA-F]{64})",
        notes_body or "", re.IGNORECASE)
    return found[-1].lower() if found else None


def verify_notes(notes_body, sums_text):
    """Every `<name> sha256:` line in notes must agree with SHA256SUMS."""
    listed = parse_sums(sums_text)
    errors = []
    for name, digest in PUB_HASH_RE.findall(notes_body or ""):
        want = listed.get(name)
        if want is None:
            errors.append(f"release notes mention unknown artifact: {name}")
        elif want != digest.lower():
            errors.append(f"release notes hash mismatch for {name}")
    for name in listed:
        if notes_hash_for(notes_body, name) != listed[name]:
            errors.append(f"release notes missing/wrong hash for {name}")
    return errors


def _gpg_home(home, gpg_bin="gpg"):
    """Git Bash's gpg needs a POSIX homedir even when Python uses nt paths."""
    if os.name == "nt" and shutil.which("cygpath"):
        p = subprocess.run(["cygpath", "-u", home],
                           capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.strip()
    return home


def _gpg_base_args(gpg_bin="gpg", gnupghome=None):
    args = [gpg_bin, "--batch", "--yes"]
    if gnupghome:
        args += ["--homedir", _gpg_home(gnupghome, gpg_bin)]
    return args


def sign_gpg(sums_path, out_path, armored_key, passphrase=None,
             gpg_bin="gpg", require_signing=False):
    """Sign SHA256SUMS with an armored private key. Returns True if signed.

    When no key is configured: False when require_signing is off (fail-safe
    unsigned release), else raises RuntimeError (strict mode). The key is
    imported into a temporary GNUPGHOME that is deleted afterwards.
    """
    if not (armored_key or "").strip():
        if require_signing:
            raise RuntimeError(
                "RELEASE_REQUIRE_SIGNING=true but RELEASE_SIGNING_KEY is "
                "missing")
        return False
    home = tempfile.mkdtemp(prefix="ilink-release-gpg-")
    try:
        args = _gpg_base_args(gpg_bin, home)
        subprocess.run(args + ["--import"], input=armored_key.encode("utf-8"),
                       check=True, capture_output=True)
        fpr = subprocess.run(
            args + ["--list-secret-keys", "--with-colons"],
            check=True, capture_output=True, text=True).stdout
        matches = re.findall(r"^fpr:::::::::([0-9A-Fa-f]{40}):$", fpr, re.M)
        if not matches:
            raise RuntimeError("no secret key found in RELEASE_SIGNING_KEY")
        cmd = args + ["--pinentry-mode", "loopback", "--armor",
                      "--detach-sign", "--local-user", matches[0],
                      "--passphrase", passphrase or "",
                      "--output", out_path, sums_path]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"gpg detach-sign failed: "
                               f"{(proc.stderr or proc.stdout).strip()[:300]}")
        return True
    finally:
        # gpg-agent outlives the temp dir; kill it so secrets do not linger.
        try:
            subprocess.run([gpg_bin, "--homedir", _gpg_home(home, gpg_bin),
                            "--kill", "gpg-agent"],
                           capture_output=True, timeout=5)
        except Exception:
            pass
        shutil.rmtree(home, ignore_errors=True)


def verify_gpg(sums_path, sig_path, expected_fingerprint, gpg_bin="gpg",
               gnupghome=None):
    """Verify a detached GPG signature and pin it to expected_fingerprint.

    Returns a list of errors (empty means valid). Never accepts a signature
    from an untrusted/imported key: the signing key fingerprint must match
    the one the operator explicitly configured.
    """
    want = re.sub(r"\s+", "", (expected_fingerprint or "")).upper()
    if len(want) != 40 or not re.fullmatch(r"[0-9A-F]{40}", want):
        return ["expected GPG fingerprint must be 40 hex characters"]
    cmd = [gpg_bin, "--batch", "--status-fd", "1"]
    if gnupghome:
        cmd += ["--homedir", _gpg_home(gnupghome, gpg_bin)]
    cmd += ["--verify", sig_path, sums_path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except Exception as e:
        return [f"gpg --verify unavailable: {e}"]
    if proc.returncode != 0:
        return ["gpg signature invalid: "
                f"{(proc.stderr or proc.stdout).strip()[:300]}"]
    lines = [ln for ln in proc.stdout.splitlines()
             if ln.startswith("[GNUPG:] ")]
    good = any(ln.startswith("[GNUPG:] GOODSIG ") for ln in lines)
    validsig = []
    for ln in lines:
        if not ln.startswith("[GNUPG:] VALIDSIG "):
            continue
        fields = ln.split()[2:]
        if len(fields) < 3:
            continue
        validsig.append(fields[0].upper())
        # For a subkey-signed release, VALIDSIG's 10th status field
        # (ln.split()[11]) is the primary key fingerprint published by the
        # owner; fields[0] is the signing (sub)key fingerprint.
        if len(fields) >= 10:
            validsig.append(fields[9].upper())
    if not good:
        return ["gpg reported no GOODSIG"]
    if not validsig:
        return ["gpg reported no VALIDSIG fingerprint"]
    if want not in validsig:
        return [f"signing key fingerprint {validsig[0]} does not match "
                f"expected {want}"]
    return []


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build")
    b.add_argument("--root", default=".")
    b.add_argument("--output-dir", default="dist")

    s = sub.add_parser("sign-gpg")
    s.add_argument("--sums", required=True)
    s.add_argument("--output", required=True)
    s.add_argument("--key", default=os.environ.get("RELEASE_SIGNING_KEY", ""))
    s.add_argument("--passphrase",
                   default=os.environ.get("RELEASE_SIGNING_PASSPHRASE", ""))
    s.add_argument("--require", action="store_true",
                   default=os.environ.get("RELEASE_REQUIRE_SIGNING", "")
                   .strip().lower() in ("1", "true", "yes", "on"))

    n = sub.add_parser("release-notes")
    n.add_argument("--sums", required=True)
    n.add_argument("--signature", default="")
    n.add_argument("--output", required=True)

    v = sub.add_parser("verify")
    v.add_argument("--root", required=True)
    v.add_argument("--sums", required=True)
    v.add_argument("--notes", default="")

    vg = sub.add_parser("verify-gpg")
    vg.add_argument("--sums", required=True)
    vg.add_argument("--sig", required=True)
    vg.add_argument("--fingerprint", required=True)

    a = p.parse_args(argv)
    if a.cmd == "build":
        text, _ = build_sums(a.root)
        os.makedirs(a.output_dir, exist_ok=True)
        out = os.path.join(a.output_dir, "SHA256SUMS")
        with open(out, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        print(f"WROTE {out} ({len(text.splitlines())} checksums)")
        return 0
    if a.cmd == "sign-gpg":
        try:
            ok = sign_gpg(a.sums, a.output, a.key, a.passphrase,
                          require_signing=a.require)
        except RuntimeError as e:
            print(f"SIGNING_FAILED: {e}", file=sys.stderr)
            return 1
        print(f"SIGNED {a.output}" if ok
              else "SIGNING_SKIPPED: no RELEASE_SIGNING_KEY configured")
        return 0
    if a.cmd == "release-notes":
        with open(a.sums, encoding="utf-8") as f:
            text = f.read()
        body = publisher_notes(text, bool(a.signature)
                               and os.path.isfile(a.signature))
        with open(a.output, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
        print(f"WROTE {a.output}")
        return 0
    if a.cmd == "verify":
        with open(a.sums, encoding="utf-8") as f:
            text = f.read()
        errors = verify_sums(a.root, text)
        if a.notes:
            with open(a.notes, encoding="utf-8") as f:
                errors += verify_notes(f.read(), text)
        for e in errors:
            print(f"VERIFY_FAILED: {e}", file=sys.stderr)
        if errors:
            return 1
        print("VERIFY_OK")
        return 0
    if a.cmd == "verify-gpg":
        errors = verify_gpg(a.sums, a.sig, a.fingerprint)
        for e in errors:
            print(f"SIGNATURE_FAILED: {e}", file=sys.stderr)
        if errors:
            return 1
        print("SIGNATURE_OK")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
