#!/bin/bash
# Package dist/Slap.app into dist/Slap.zip — the asset the auto-updater downloads.
#   ./make_zip.sh        (expects dist/Slap.app to exist)
set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="$DIR/dist/Slap.app"
OUT="$DIR/dist/Slap.zip"

[ -d "$APP" ] || { echo "✗ $APP not found — run: python3 setup_app.py py2app"; exit 1; }

rm -f "$OUT"
# ditto keeps the bundle faithful (symlinks, resource forks); --keepParent so the
# archive contains Slap.app at its root.
ditto -c -k --sequesterRsrc --keepParent "$APP" "$OUT"
echo "✓ Built $OUT"
ls -lh "$OUT"
