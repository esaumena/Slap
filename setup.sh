#!/bin/bash
# Slap — macOS Setup
# Run this once to configure and register the app as a login item.

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/slap.py"
PLIST_LABEL="com.slap"
PLIST_PATH="$HOME/Library/LaunchAgents/$PLIST_LABEL.plist"
CONFIG_PATH="$HOME/.slap.json"
LOG_PATH="$HOME/.slap.log"

# ── Colours ────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; RESET='\033[0m'

header() { echo -e "\n${CYAN}${BOLD}$1${RESET}"; }
ok()     { echo -e "  ${GREEN}✓${RESET}  $1"; }
warn()   { echo -e "  ${YELLOW}⚠${RESET}  $1"; }
err()    { echo -e "  ${RED}✗${RESET}  $1"; }

# ── Banner ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${BOLD}╔══════════════════════════════════════════╗${RESET}"
echo -e "${BOLD}║     📅  Slap — Setup         ║${RESET}"
echo -e "${BOLD}╚══════════════════════════════════════════╝${RESET}"

# ── Check Python 3 ─────────────────────────────────────────────────────────
header "Checking Python 3…"
if ! command -v python3 &>/dev/null; then
    err "Python 3 is not installed."
    echo "     Install it from https://www.python.org/downloads/mac-osx/"
    echo "     (Or via Homebrew: brew install python)"
    exit 1
fi
PYTHON=$(command -v python3)
PY_VER=$(python3 --version 2>&1)
ok "$PY_VER found at $PYTHON"

# ── Check tkinter ───────────────────────────────────────────────────────────
header "Checking tkinter…"
if ! python3 -c "import tkinter" 2>/dev/null; then
    warn "tkinter is not available with your Python install."
    echo ""
    echo "     Fix options:"
    echo "     • Install Python from python.org (includes tkinter)"
    echo "     • Or: brew install python-tk"
    echo ""
    read -rp "     Press Enter to continue anyway, or Ctrl+C to abort: "
else
    ok "tkinter available"
fi

# ── Install rumps (menu bar) ────────────────────────────────────────────────
header "Installing rumps (menu bar library)…"
if python3 -c "import rumps" 2>/dev/null; then
    ok "rumps already installed"
else
    echo "     Running: pip3 install rumps"
    if pip3 install rumps --break-system-packages --quiet 2>/dev/null || \
       pip3 install rumps --quiet 2>/dev/null; then
        ok "rumps installed"
    else
        err "Could not install rumps automatically."
        echo "     Try manually: pip3 install rumps"
        echo "     Or: pip3 install rumps --break-system-packages"
        read -rp "     Press Enter to continue anyway, or Ctrl+C to abort: "
    fi
fi

# ── Install python-dateutil (expands recurring meetings) ─────────────────────
header "Installing recurring-meeting support (python-dateutil)…"
if python3 -c "import dateutil" 2>/dev/null; then
    ok "python-dateutil already installed"
else
    echo "     Running: pip3 install python-dateutil"
    if pip3 install python-dateutil --break-system-packages --quiet 2>/dev/null || \
       pip3 install python-dateutil --quiet 2>/dev/null; then
        ok "python-dateutil installed"
    else
        warn "Could not install python-dateutil — recurring meetings will only"
        echo "     show the occurrences your calendar writes out explicitly."
    fi
fi

# ── Install SystemConfiguration binding (network-reconnect sync trigger) ─────
# Optional: Slap still works without it (wake + adaptive sync), it just won't
# re-sync the instant your network reconnects.
header "Installing network-reconnect support…"
if python3 -c "import SystemConfiguration" 2>/dev/null; then
    ok "SystemConfiguration already installed"
else
    echo "     Running: pip3 install pyobjc-framework-SystemConfiguration"
    if pip3 install pyobjc-framework-SystemConfiguration --break-system-packages --quiet 2>/dev/null || \
       pip3 install pyobjc-framework-SystemConfiguration --quiet 2>/dev/null; then
        ok "SystemConfiguration installed"
    else
        warn "Could not install SystemConfiguration — network-reconnect sync will be disabled."
        echo "     (Wake-from-sleep + adaptive sync still work.)"
    fi
fi

# ── Google Calendar ICS URL ─────────────────────────────────────────────────
header "Google Calendar ICS URL"
echo ""
echo "     You need the private ICS URL for your Google Calendar."
echo ""
echo -e "     ${BOLD}Steps:${RESET}"
echo "     1. Go to  https://calendar.google.com"
echo "     2. Click the gear icon (⚙) → Settings"
echo "     3. In the left sidebar, click your calendar name"
echo "     4. Scroll down to 'Integrate calendar'"
echo "     5. Copy the URL labelled 'Secret address in iCal format'"
echo ""
echo -e "     ${YELLOW}Keep this URL private — it gives read access to your calendar.${RESET}"
echo ""

# Pre-fill if config already exists
EXISTING_URL=""
if [[ -f "$CONFIG_PATH" ]]; then
    EXISTING_URL=$(python3 -c "import json; d=json.load(open('$CONFIG_PATH')); print(d.get('ics_url',''))" 2>/dev/null || true)
fi

if [[ -n "$EXISTING_URL" ]]; then
    echo "     Existing URL found. Press Enter to keep it, or paste a new one."
    read -rp "     ICS URL [keep existing]: " ICS_URL
    ICS_URL="${ICS_URL:-$EXISTING_URL}"
else
    read -rp "     Paste your ICS URL: " ICS_URL
fi

if [[ -z "$ICS_URL" ]]; then
    err "No URL provided. Exiting."
    exit 1
fi

# Quick sanity check
if [[ "$ICS_URL" != *"calendar.google.com"* ]]; then
    warn "URL doesn't look like a Google Calendar address — continuing anyway."
fi
ok "ICS URL set"

# ── Lead time ───────────────────────────────────────────────────────────────
header "Alert timing"
echo ""
echo "     How many minutes BEFORE each meeting should the alert fire?"
echo "     (0 = exactly at start time)"
echo ""
read -rp "     Minutes before [2]: " LEAD
LEAD="${LEAD:-2}"
if ! [[ "$LEAD" =~ ^[0-9]+$ ]]; then
    warn "Invalid number, defaulting to 2"
    LEAD=2
fi
ok "Will alert ${LEAD} minute(s) before each meeting"

# ── Write config ─────────────────────────────────────────────────────────────
header "Saving config…"

# Preserve existing dismissed/snoozed state if config exists
python3 - <<PYEOF
import json, sys
from pathlib import Path

config_path = Path("$CONFIG_PATH")
cfg = {}
if config_path.exists():
    try:
        cfg = json.loads(config_path.read_text())
    except Exception:
        pass

cfg['ics_url']      = """$ICS_URL"""
cfg['lead_minutes'] = int("$LEAD")
cfg.setdefault('dismissed', {})
cfg.setdefault('snoozed', {})

config_path.write_text(json.dumps(cfg, indent=2))
print("Config written to $CONFIG_PATH")
PYEOF
ok "Config saved to $CONFIG_PATH"

# ── Test the ICS fetch ────────────────────────────────────────────────────────
header "Testing calendar connection…"
FETCH_RESULT=$(python3 - <<PYEOF 2>&1
import urllib.request, sys
try:
    req = urllib.request.Request("$ICS_URL", headers={'User-Agent': 'MeetingReminder/1.0'})
    with urllib.request.urlopen(req, timeout=15) as r:
        text = r.read().decode('utf-8', errors='replace')
    # Count VEVENT blocks
    count = text.count('BEGIN:VEVENT')
    print(f"OK:{count}")
except Exception as e:
    print(f"ERR:{e}")
PYEOF
)

if [[ "$FETCH_RESULT" == OK:* ]]; then
    COUNT="${FETCH_RESULT#OK:}"
    ok "Connected! Found $COUNT event(s) in your calendar"
else
    warn "Could not fetch calendar: ${FETCH_RESULT#ERR:}"
    echo "     The app will keep retrying every 5 minutes when running."
fi

# ── Create LaunchAgent plist ─────────────────────────────────────────────────
header "Registering as a login item…"
mkdir -p "$HOME/Library/LaunchAgents"

cat > "$PLIST_PATH" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$PLIST_LABEL</string>

    <key>ProgramArguments</key>
    <array>
        <string>$PYTHON</string>
        <string>$SCRIPT_PATH</string>
    </array>

    <!-- Start immediately and restart if it ever crashes -->
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>

    <!-- Needs a display to show windows -->
    <key>EnvironmentVariables</key>
    <dict>
        <key>DISPLAY</key>
        <string>:0</string>
    </dict>

    <key>StandardOutPath</key>
    <string>$LOG_PATH</string>
    <key>StandardErrorPath</key>
    <string>$LOG_PATH</string>
</dict>
</plist>
PLIST

ok "LaunchAgent plist created at $PLIST_PATH"

# ── Load the agent ─────────────────────────────────────────────────────────
header "Starting Slap…"

# Unload if already running
launchctl unload "$PLIST_PATH" 2>/dev/null || true
sleep 1

if launchctl load "$PLIST_PATH" 2>/dev/null; then
    ok "Slap is now running in the background"
else
    # macOS 12+ uses bootstrap
    if launchctl bootstrap gui/$(id -u) "$PLIST_PATH" 2>/dev/null; then
        ok "Slap is now running (bootstrap)"
    else
        warn "Could not auto-start. You can start it manually:"
        echo "     python3 \"$SCRIPT_PATH\" &"
    fi
fi

# ── Done ────────────────────────────────────────────────────────────────────
echo ""
echo -e "${BOLD}╔══════════════════════════════════════════╗${RESET}"
echo -e "${BOLD}║  ✅  Slap is ready!                       ║${RESET}"
echo -e "${BOLD}║                                           ║${RESET}"
echo -e "${BOLD}║  • Runs silently in the background        ║${RESET}"
echo -e "${BOLD}║  • Auto-starts on every login             ║${RESET}"
echo -e "${BOLD}║  • 5–9am: syncs hourly                    ║${RESET}"
echo -e "${BOLD}║  • 9am–4pm (weekdays): syncs every 15min  ║${RESET}"
echo -e "${BOLD}║  • After 4pm: no syncing                  ║${RESET}"
echo -e "${BOLD}║                                           ║${RESET}"
echo -e "${BOLD}║  Logs: ~/.slap.log            ║${RESET}"
echo -e "${BOLD}║                                           ║${RESET}"
echo -e "${BOLD}║  To stop:                                 ║${RESET}"
echo -e "${BOLD}║    launchctl unload $PLIST_PATH           ║${RESET}"
echo -e "${BOLD}║                                           ║${RESET}"
echo -e "${BOLD}║  To uninstall:  run uninstall.sh          ║${RESET}"
echo -e "${BOLD}╚══════════════════════════════════════════╝${RESET}"
echo ""
