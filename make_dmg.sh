#!/bin/bash
# Build a proper drag-to-Applications DMG for Slap.
#   ./make_dmg.sh              (expects dist/Slap.app to exist)
# Output: dist/Slap.dmg
#
# Uses a blank read-write image + copy-in (rather than `hdiutil create
# -srcfolder`, which reports "Resource busy" on a freshly built .app), then
# arranges the window and converts to a compressed read-only image.
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="$DIR/dist/Slap.app"
VOL="Slap"
MOUNT="/Volumes/$VOL"
RW="$DIR/dist/Slap_rw.dmg"
OUT="$DIR/dist/Slap.dmg"
BG="$DIR/dist/.dmg_bg.png"
PY="/Users/esaumena/.pyenv/versions/3.13.13/bin/python3"

[ -d "$APP" ] || { echo "✗ $APP not found — run: python3 setup_app.py py2app"; exit 1; }

# Clean any prior mount/images
[ -d "$MOUNT" ] && hdiutil detach "$MOUNT" -force >/dev/null 2>&1 || true
rm -f "$RW" "$OUT"

echo "▸ Generating background…"
"$PY" - "$BG" <<'PYEOF' || echo "  (background skipped)"
import sys
from AppKit import (NSImage, NSColor, NSBezierPath, NSFont, NSAttributedString,
                    NSFontAttributeName, NSForegroundColorAttributeName, NSBitmapImageRep)
from Foundation import NSMakeSize, NSMakePoint, NSMakeRect
W, H = 600, 400
img = NSImage.alloc().initWithSize_(NSMakeSize(W, H)); img.lockFocus()
NSColor.colorWithSRGBRed_green_blue_alpha_(0.11, 0.12, 0.15, 1.0).set()
NSBezierPath.bezierPathWithRect_(NSMakeRect(0, 0, W, H)).fill()
ay = 400 - 215   # line up with the icon row (Finder y=185 from top)
NSColor.colorWithSRGBRed_green_blue_alpha_(0.30, 0.52, 0.96, 0.95).set()
shaft = NSBezierPath.bezierPath(); shaft.setLineWidth_(6)
shaft.moveToPoint_(NSMakePoint(252, ay)); shaft.lineToPoint_(NSMakePoint(346, ay)); shaft.stroke()
head = NSBezierPath.bezierPath()
head.moveToPoint_(NSMakePoint(360, ay)); head.lineToPoint_(NSMakePoint(342, ay + 11))
head.lineToPoint_(NSMakePoint(342, ay - 11)); head.closePath(); head.fill()
def text(s, cx, y, size, rgba, bold=True):
    f = NSFont.boldSystemFontOfSize_(size) if bold else NSFont.systemFontOfSize_(size)
    at = NSAttributedString.alloc().initWithString_attributes_(
        s, {NSFontAttributeName: f,
            NSForegroundColorAttributeName: NSColor.colorWithSRGBRed_green_blue_alpha_(*rgba)})
    at.drawAtPoint_(NSMakePoint(cx - at.size().width / 2, y))
text("👋  Install Slap", W / 2, H - 66, 26, (0.95, 0.96, 0.98, 1.0))
text("Drag Slap into the Applications folder", W / 2, 34, 14, (0.72, 0.74, 0.80, 1.0), bold=False)
img.unlockFocus()
bmp = NSBitmapImageRep.imageRepWithData_(img.TIFFRepresentation())
bmp.representationUsingType_properties_(4, None).writeToFile_atomically_(sys.argv[1], True)
PYEOF

APP_MB="$(du -sm "$APP" | awk '{print $1}')"
SIZE=$((APP_MB + 60))

echo "▸ Creating ${SIZE}MB read-write image…"
hdiutil create -size "${SIZE}m" -fs HFS+ -volname "$VOL" -ov "$RW" >/dev/null

echo "▸ Mounting + copying app in…"
DEV="$(hdiutil attach -readwrite -noverify -noautoopen "$RW" | egrep '^/dev/' | head -1 | awk '{print $1}')"
sleep 1
cp -R "$APP" "$MOUNT/Slap.app"
ln -s /Applications "$MOUNT/Applications"
if [ -f "$BG" ]; then
    mkdir -p "$MOUNT/.background"
    cp "$BG" "$MOUNT/.background/bg.png"
fi

echo "▸ Arranging window…"
# Best-effort — Finder scripting can be blocked by automation permissions.
osascript <<EOF || echo "  (window layout skipped — DMG still works)"
with timeout of 120 seconds
  tell application "Finder"
    tell disk "$VOL"
      open
      delay 1
      set current view of container window to icon view
      set toolbar visible of container window to false
      set statusbar visible of container window to false
      set the bounds of container window to {200, 120, 800, 520}
      set opts to the icon view options of container window
      set arrangement of opts to not arranged
      set icon size of opts to 100
      try
        set background picture of opts to file ".background:bg.png"
      end try
      set position of item "Slap.app" of container window to {160, 185}
      set position of item "Applications" of container window to {440, 185}
      delay 1
      close
    end tell
  end tell
end timeout
EOF
sync
sleep 1

echo "▸ Finalizing (compressed)…"
hdiutil detach "$DEV" >/dev/null || hdiutil detach "$MOUNT" -force >/dev/null 2>&1
hdiutil convert "$RW" -format UDZO -imagekey zlib-level=9 -o "$OUT" -ov >/dev/null
rm -f "$RW" "$BG"

echo "✓ Built $OUT"
ls -lh "$OUT"
