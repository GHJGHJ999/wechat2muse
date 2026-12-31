# Release checksums and signing

Releases are cut by pushing a `vX.Y.Z` tag (or running the `Release` workflow
with a tag input). `.github/workflows/release.yml` runs the test suite,
computes `SHA256SUMS` for the shipped files, optionally signs it with GPG,
and publishes the assets plus the `<name> sha256:` lines that
`ilink.py update-to` requires (see the publisher note in `AGENTS.md`).

## What is signed, and what the trust anchor is

- `SHA256SUMS` contains SHA-256 digests of `ilink.py`, `AGENTS.md` and the
  five `examples/muse-hook/*.sh` scripts. The same digests appear in the
  release notes as `<name> sha256: <hex>` so `update-to` verifies its
  download before replacing any file.
- **Unsigned mode (default)**: if no signing key is configured, the workflow
  still publishes `SHA256SUMS` and says "unsigned" in the notes. Integrity
  against corruption is covered; authenticity rests on the GitHub account
  that cut the release (unchanged from v1.5.0). The workflow never fails
  merely because signing secrets are absent.
- **Signed mode**: configure the key below and the workflow also publishes
  `SHA256SUMS.asc`, a detached armored GPG signature of `SHA256SUMS`.
- **Strict mode**: set the repository variable
  `RELEASE_REQUIRE_SIGNING=true` (Settings → Secrets and variables →
  Actions → Variables) to make the workflow **fail** rather than publish an
  unsigned release when the key is missing or signing errors.

## One-time setup for the repo owner

1. Generate a dedicated signing key (keep the private key offline / in a
   password manager; do not use your personal everyday key):

   ```bash
   gpg --batch --passphrase '' --quick-generate-key \
     "wechat2muse Release <owner@example.com>" ed25519 sign never
   gpg --armor --export-secret-keys "wechat2muse Release" > release-key.asc
   gpg --armor --export "wechat2muse Release" > release-pubkey.asc
   gpg --fingerprint --with-colons "wechat2muse Release" | grep '^fpr:'
   ```

2. Add repository secrets (Settings → Secrets and variables → Actions →
   Secrets):

   - `RELEASE_SIGNING_KEY` — full ASCII-armored contents of
     `release-key.asc`.
   - `RELEASE_SIGNING_PASSPHRASE` — its passphrase (optional if the key has
     none; the workflow uses `--pinentry-mode loopback`).

3. Publish `release-pubkey.asc` in the repository (e.g. `docs/release-pubkey.asc`)
   or on your profile and tell users its 40-hex fingerprint. The key is
   **not** auto-trusted by the verifier: users must compare the fingerprint
   out of band. A signature made by a signing subkey is also accepted when
   that primary key fingerprint matches.

The workflow imports `RELEASE_SIGNING_KEY` into a temporary `GNUPGHOME`,
signs `SHA256SUMS`, kills `gpg-agent` and deletes that temp directory, so
the signing key never touches the checkout or the published assets.

## Verifying a release

Requires `gh`, `python3` and (for signed releases) `gpg` with the owner's
public key imported (`gpg --import release-pubkey.asc`).

```bash
TAG=v1.6.0
DIR="$(mktemp -d)"
gh release download "$TAG" --repo GHJGHJ999/wechat2muse --dir "$DIR"

# Download the release's source files into $DIR too (SHA256SUMS covers them):
for f in ilink.py AGENTS.md ilink-watch.sh ilink-warm-wait.sh \
         ilink-dispatch.sh ilink-keeper.sh ilink-pending-watchdog.sh; do
  case "$f" in
    *.sh) src="examples/muse-hook/$f" ;;
    *)    src="$f" ;;
  esac
  gh api "repos/GHJGHJ999/wechat2muse/contents/$src?ref=$TAG" \
    --jq '.content' | base64 -d > "$DIR/$f"
done

# Also cross-check the release-notes hashes used by `ilink.py update-to`:
gh release view "$TAG" --repo GHJGHJ999/wechat2muse --json body \
  --jq '.body' > "$DIR/RELEASE_NOTES.md"
python3 scripts/verify_release.py verify --root "$DIR" \
  --sums "$DIR/SHA256SUMS" --notes "$DIR/RELEASE_NOTES.md"

# Signed release (fails closed if fingerprint missing or does not match):
bash scripts/verify-release.sh "$DIR" <40-hex-publisher-fingerprint>
# or: ILINK_RELEASE_KEY_FINGERPRINT=<40-hex> bash scripts/verify-release.sh "$DIR"
```

For an unsigned release, `scripts/verify-release.sh` prints a warning and
still checks the checksums and release-note hashes. If `SHA256SUMS.asc` is
present but no expected fingerprint is supplied, verification **refuses**
the signature rather than accepting an arbitrary key.

## Local dry run (no secrets needed)

```bash
python3 scripts/verify_release.py build --root . --output-dir /tmp/rel-check
python3 scripts/verify_release.py verify --root . --sums /tmp/rel-check/SHA256SUMS
python3 scripts/verify_release.py release-notes \
  --sums /tmp/rel-check/SHA256SUMS --output /tmp/rel-check/RELEASE_NOTES.md
```
