#!/usr/bin/env bash
# Development helper for Windows + WSL: copy this checkout into WSL's ext4
# (honest fsync/IO numbers: the /mnt/c 9p mount is not representative) and
# build the baseline "oracle" next to it.
#
#   ~/w2m_base    pristine copy of the ORIGINAL release the rewrite is
#                 measured against (create it once: `cp -r <that checkout>
#                 ~/w2m_base`; this script never modifies it)
#   ~/w2m_oracle  the original + two env overrides (ILINK_BASE_URL /
#                 ILINK_CDN_BASE_URL) so the same bench driver can aim the
#                 ORIGINAL code at the mock server. Nothing else differs.
#   ~/w2m_new     the checkout this script lives in (the tree under test)
#
# Native Linux/macOS developers do not need it: point the bench drivers'
# --impl / --oracle / --new at any two checkouts. W2M_SRC overrides which
# tree is copied (default: the repo this script belongs to).
set -eu
SRC=${W2M_SRC:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}

if [ ! -d "$HOME/w2m_base" ]; then
  echo "w2m_base missing: copy the original release to ~/w2m_base first" >&2
  exit 1
fi

rm -rf "$HOME/w2m_oracle"
cp -r "$HOME/w2m_base" "$HOME/w2m_oracle"
python3 - "$HOME/w2m_oracle/ilink.py" <<'PY'
import sys
p = sys.argv[1]
s = open(p, encoding="utf-8").read()
a = 'BASE_URL = "https://ilinkai.weixin.qq.com"\n'
b = 'CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"\n'
assert s.count(a) == 1 and s.count(b) == 1
s = s.replace(a, 'BASE_URL = os.environ.get("ILINK_BASE_URL", "https://ilinkai.weixin.qq.com")\n')
s = s.replace(b, 'CDN_BASE_URL = os.environ.get("ILINK_CDN_BASE_URL", "https://novac2c.cdn.weixin.qq.com/c2c")\n')
open(p, "w", encoding="utf-8").write(s)
PY

rm -rf "$HOME/w2m_new"
mkdir -p "$HOME/w2m_new"
cp -r "$SRC"/. "$HOME/w2m_new"/
find "$HOME/w2m_new" -type f \( -name '*.py' -o -name '*.sh' -o -name '*.md' -o -name '*.service' -o -name '*.yml' \) -exec sed -i 's/\r$//' {} +
find "$HOME/w2m_new" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "synced: oracle=$(wc -c < "$HOME/w2m_oracle/ilink.py")B new=$(wc -c < "$HOME/w2m_new/ilink.py")B"
diff <(cat "$HOME/w2m_base/ilink.py") <(cat "$HOME/w2m_oracle/ilink.py") | grep -c '^[<>]' | xargs echo "oracle diff lines (expect 4):"
