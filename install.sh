#!/usr/bin/env bash
# platform-infra'yı sunucuya kurar: kod /usr/local/lib/platform-infra, komut /usr/local/sbin/platform-site.
# Site açmaz, Nginx'e ve systemd'ye dokunmaz (onlar: platform-site add ... --apply).
# Kullanım: sudo ./install.sh [--apply]   (varsayılan: yalnız plan)
set -euo pipefail

APPLY=0
[[ "${1:-}" == "--apply" ]] && APPLY=1
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST=/usr/local/lib/platform-infra
LINK=/usr/local/sbin/platform-site

run() {
  echo "\$ $*"
  if (( APPLY )); then "$@"; fi
}

if (( APPLY )) && [[ $EUID -ne 0 ]]; then
  echo "hata: --apply root gerektirir (sudo)" >&2
  exit 1
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' \
  || { echo "hata: Python 3.12+ gerekli" >&2; exit 1; }

(( APPLY )) || echo "PLAN (hiçbir şey değişmedi; uygulamak için --apply)"
STAGE="$DEST.new"
run rm -rf "$STAGE"
run install -d -m 0755 -o root -g root "$STAGE"
run cp -r "$SRC/bin" "$SRC/lib" "$SRC/templates" "$STAGE/"
run chown -R root:root "$STAGE"
run chmod -R u=rwX,go=rX "$STAGE"
run find "$STAGE" -name '__pycache__' -prune -exec rm -rf {} +
[[ -d "$DEST" ]] && run rm -rf "$DEST.old" && run mv "$DEST" "$DEST.old"
run mv "$STAGE" "$DEST"
run ln -sfn "$DEST/bin/platform-site" "$LINK"
run ln -sfn "$DEST/bin/platform-node" /usr/local/sbin/platform-node
run install -d -m 0755 -o root -g root /etc/platform /etc/platform/sites
run install -d -m 0711 -o root -g root /etc/platform/secrets
echo "Sonraki adım: sudo platform-site --platform <envanter>/platform.conf --site <envanter>/sites/<alan>.conf add <alan>"
