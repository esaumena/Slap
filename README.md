# 👋 Slap — Meeting Reminder for macOS

Slap lives in your menu bar and fires a full-screen alert when a meeting is about to start, so you never miss a call. It syncs your Google Calendar via a private ICS link — no OAuth, no third-party accounts.

---

## What it does

- Shows a **👋 icon in the menu bar** that reads out the meeting you're in (`👋 Sprint Planning 5min left`) or the one about to start (`👋 Design Review in 22min`)
- Opens onto a horizontal **day timeline** and your next meetings
- Fires a **pulsing full-screen alert** with sound when a meeting is due
- Sends a **macOS notification banner** that appears even in a fullscreen app (Chrome, VS Code, etc.)
- Clicking a meeting or the **Join Meeting** button opens the Google Meet / Zoom link directly
- Expands **recurring meetings**, hides **cancelled** ones, and stacks **overlapping** ones
- Supports **Snooze** (2, 5, 10 min) and **Dismiss**
- Auto-starts on login and runs silently in the background
- **Updates itself automatically** — new versions install in the background, no re-download needed

---

## Install (no Terminal needed)

1. **Download** `Slap.zip` and double-click it to unzip — you'll get **Slap.app**.
2. **Drag `Slap.app` into your Applications folder.**
3. **Right-click `Slap.app` → Open**, then click **Open** in the dialog.
   *(This one-time step is only needed because the app isn't signed by Apple. After the first open, it launches normally.)*
4. A **setup window** appears — paste your Google Calendar link (see below) and click **Save**.
5. Done — the **👋** appears in your menu bar and Slap starts automatically at every login.

> Everything is bundled inside the app — you do **not** need to install Python or anything else.

### Getting your Google Calendar link

Slap reads your calendar through a private iCal (ICS) link — no login or OAuth.

1. Go to [calendar.google.com](https://calendar.google.com)
2. Click the gear icon ⚙ → **Settings**
3. In the left sidebar, click your calendar name under **Settings for my calendars**
4. Scroll to **Integrate calendar**
5. Copy the **Secret address in iCal format**

> Keep this link private — anyone with it can read your calendar.
> You can change it anytime from **👋 → Settings → Set Calendar URL…**

---

## Using Slap

The menu is organized into two submenus plus the essentials:

| Menu | Item | What it does |
|---|---|---|
| — | **Menu bar title** | The meeting in progress (`👋 Sprint Planning 5min left`), or the next one if it starts within 30 min (`👋 Design Review in 22min`). Just **👋** otherwise. Blocks you've marked *free* are ignored, and long names are truncated |
| — | **Day timeline** | The strip at the top: meeting blocks, free gaps, and a live “now” line for the next 4 hours |
| — | **Next meetings** | Your upcoming meetings; click one to open its link |
| **Preferences** | Pause Alerts | Silence alerts temporarily |
| **Preferences** | Alert Timing | How far ahead to alert: right on time up to 10 min before |
| **Preferences** | Flash Color | The color the screen pulses (red, orange, yellow, green, blue, purple, pink, white) |
| **Settings** | Set Calendar URL… | Paste or change your calendar link |
| **Settings** | Fetch Now | Sync your calendar immediately |
| **Settings** | Test Alert | Fire a test full-screen alert |
| **Settings** | Restart Slap | Cleanly restart the app |
| — | **Quit** | Stop Slap |

The bottom of the menu shows a small status line: whether Slap is running or paused, and when it last synced.

---

## Sync schedule

Slap doesn't sync on a fixed clock — the cadence **adapts to your next meeting**, tightening up as one approaches and relaxing when you're free:

| Next meeting is… | Sync frequency |
|---|---|
| Less than 30 min away | Every 2 minutes |
| 30 min – 2 hours away | Every 10 minutes |
| More than 2 hours away (or nothing upcoming) | Every 30 minutes |

It also re-syncs the instant your Mac **wakes from sleep** or your **network reconnects**, and uses conditional requests so an unchanged calendar costs almost nothing. Use **Settings → Fetch Now** to force an immediate sync.

---

## Uninstall

1. Quit Slap (**👋 → Quit**).
2. Drag **Slap.app** from Applications to the Trash.
3. Remove the login item and leftover files:
   - Open **System Settings → General → Login Items** and remove Slap if listed, or delete `~/Library/LaunchAgents/com.slap.plist`.
   - Delete config/logs: `~/.slap.json`, `~/.slap.log`, `~/.slap_icon.png`.

---

## Troubleshooting

**“Slap can't be opened because Apple cannot check it for malware.”**
Right-click the app → **Open** (instead of double-clicking). This is the one-time Gatekeeper step for unsigned apps. You can also allow it under **System Settings → Privacy & Security → Open Anyway**.

**No 👋 icon after opening**
Open it again from Applications. If it still doesn't appear, check the log: `cat ~/.slap.log`.

**Alert fires but I don't see it on my fullscreen space**
macOS won't let a background app overlay another app's fullscreen space, so Slap fires a notification banner (which always appears). Click it to open the meeting, or leave fullscreen to see the full alert.

**Meeting link opens Google Calendar instead of Meet/Zoom**
Some events embed the link in the description. Slap scans it automatically — it'll be picked up after the next **Fetch Now**.

---

## For developers (run from source)

The app is a standard Python menu-bar app. To run from source instead of the bundle:

```bash
pip3 install rumps python-dateutil pyobjc-framework-SystemConfiguration --break-system-packages
brew install terminal-notifier   # optional: nicer, clickable banners
./setup.sh                        # prompts for your ICS URL and registers the login item
```

To build the standalone app:

```bash
pip3 install py2app --break-system-packages
python3 setup_app.py py2app       # → dist/Slap.app
```

### Releasing an update

Installed copies auto-update from this repo's **latest GitHub release** (they poll
every few hours and download the `Slap.zip` asset). Set `GITHUB_REPO` in `slap.py`
once, then per release:

```bash
# 1. bump the version
#    edit slap.py → __version__ = "1.1.0"   (setup_app.py reads it automatically)

# 2. build the bundle + both artifacts
python3 setup_app.py py2app
./make_dmg.sh        # → dist/Slap.dmg  (first-time human install)
./make_zip.sh        # → dist/Slap.zip  (what the auto-updater downloads)

# 3. publish — the tag must be the version
gh release create v1.1.0 dist/Slap.zip dist/Slap.dmg --notes "What changed…"
```

Within a few hours every running copy checks the release, sees the newer version,
swaps its bundle in place, and relaunches onto it. The unsigned-app quarantine flag
is stripped during install, so no Gatekeeper prompt reappears on update.

| File | Purpose |
|---|---|
| `slap.py` | Main app — menu bar, calendar sync, timeline, alert scheduling |
| `alert_window.py` | Full-screen alert window (run in a separate process) |
| `setup_app.py` | py2app build config for `Slap.app` (reads `__version__` from `slap.py`) |
| `make_dmg.sh` | Build the drag-to-Applications `Slap.dmg` |
| `make_zip.sh` | Build `Slap.zip` (the auto-update download asset) |
| `setup.sh` | Dev setup: installs deps, prompts for URL, registers the login item |
| `uninstall.sh` | Remove the login item |
