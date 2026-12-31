#!/usr/bin/env bash
# Verify a downloaded wechat2muse release (checksums, release-note hashes,
# and the detached GPG signature when present).
#
# Usage:
#   gh release download <tag> --repo GHJGHJ999/wechat2muse --dir /tmp/rel
#   bash scripts/verify-release.sh /tmp/rel [expected-gpg-fingerprint]
#
# The fingerprint (40 hex chars) can also be given via
# ILINK_RELEASE_KEY_FINGERPRINT. If SHA256SUMS.asc is present, a fingerprint
# is REQUIRED and a missing/untrusted key is refused (fail closed).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="${1:?usage: verify-release.sh <artifact-dir> [expected-gpg-fingerprint]}"
EXPECTED="${2:-${ILINK_RELEASE_KEY_FINGERPRINT:-}}"

if [ ! -f "$DIR/SHA256SUMS" ]; then
  echo "VERIFY_FAILED: $DIR/SHA256SUMS not found" >&2
  exit 1
fi

python3 "$ROOT/scripts/verify_release.py" verify --root "$DIR" \
  --sums "$DIR/SHA256SUMS"

if [ -f "$DIR/SHA256SUMS.asc" ]; then
  if [ -z "$EXPECTED" ]; then
    echo "SIGNATURE_FAILED: signed release; provide the publisher's 40-char GPG fingerprint" >&2
    echo "  (as 2nd argument or ILINK_RELEASE_KEY_FINGERPRINT)" >&2
    exit 1
  fi
  python3 "$ROOT/scripts/verify_release.py" verify-gpg \
    --sums "$DIR/SHA256SUMS" --sig "$DIR/SHA256SUMS.asc" \
    --fingerprint "$EXPECTED"
else
  echo "WARNING: SHA256SUMS.asc absent; integrity checksums only, not authenticated" >&2
fi

echo "RELEASE_VERIFY_OK: $DIR"
