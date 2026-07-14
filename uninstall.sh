#!/bin/bash
# Slap — Uninstall

PLIST_LABEL="com.slap"
PLIST_PATH="$HOME/Library/LaunchAgents/$PLIST_LABEL.plist"

echo ""
echo "Removing Slap…"

launchctl unload "$PLIST_PATH" 2>/dev/null || \
launchctl bootout gui/$(id -u) "$PLIST_PATH" 2>/dev/null || true

if [[ -f "$PLIST_PATH" ]]; then
    rm "$PLIST_PATH"
    echo "  ✓  LaunchAgent removed"
fi

echo ""
echo "  Config (~/.slap.json) and logs (~/.slap.log)"
echo "  were left in place. Delete them manually if you want a clean removal."
echo ""
echo "  Done."
echo ""
