#!/usr/bin/env python3
"""
Slap — the meeting reminder that slaps your screen so you never miss a call.
Shows a 👋 icon in the menu bar. Fetches Google Calendar via ICS and
launches a full-screen takeover (alert_window.py) when a meeting fires.

Install deps first:  pip3 install rumps --break-system-packages
Configure:           ~/.slap.json
Logs:                ~/.slap.log
"""

import rumps
import threading
import time
import json
import subprocess
import sys
import os
import re
import hashlib
import shutil
import shlex
import urllib.request
import urllib.error
import urllib.parse
import objc
from pathlib import Path
from datetime import datetime, timezone, timedelta

try:
    from zoneinfo import ZoneInfo
except ImportError:
    class ZoneInfo:
        def __init__(self, key):
            self._tz = datetime.now().astimezone().tzinfo
        def fromutc(self, dt):
            return dt.astimezone()

# dateutil's RRULE engine expands recurring meetings (weekly standups, monthly
# reviews, etc.). Without it we degrade to showing only the occurrences the feed
# writes out literally — so it's optional but strongly recommended (setup.sh
# installs it).
try:
    from dateutil.rrule import rrulestr
    _HAVE_RRULE = True
except Exception:
    _HAVE_RRULE = False

# Cocoa drawing primitives for the day-timeline strip at the top of the menu.
from AppKit import (NSView, NSViewWidthSizable, NSColor, NSBezierPath, NSFont,
                    NSGraphicsContext, NSForegroundColorAttributeName,
                    NSFontAttributeName)
from Foundation import NSMakeRect, NSMakePoint, NSMakeSize, NSString

__version__ = "1.2.0"   # bump per release; setup_app.py reads this for the bundle

# Auto-update: the bundled app checks this repo's latest GitHub release and, if
# it's newer, downloads the Slap.zip asset and swaps itself in place.
GITHUB_REPO          = "esaumena/Slap"   # public repo whose releases we auto-update from
UPDATE_ASSET_NAME    = "Slap.zip"
UPDATE_CHECK_INTERVAL = 6 * 3600         # seconds between background checks
UPDATE_STARTUP_DELAY  = 30               # let the app settle before first check

CONFIG_PATH = Path.home() / '.slap.json'
LOG_PATH    = Path.home() / '.slap.log'
ALERT_SCRIPT = Path(__file__).parent / 'alert_window.py'

# argv token stamped on the fullscreen-alert process so the banner's click
# action can find and dismiss it (works whether we run as a script or a bundle).
ALERT_MARKER = 'slap-fullscreen-alert'

def _is_frozen():
    """True when running inside a py2app bundle (vs. a plain .py script)."""
    return bool(getattr(sys, 'frozen', False))

def _app_executable():
    """Path to the *app* launcher we can re-run to boot Slap.

    In a py2app bundle sys.executable is the bundled `python` helper stub, which
    does NOT boot the app — the launcher is Contents/MacOS/Slap (the bundle's
    CFBundleExecutable), which NSBundle reports. As a script it's just python3.
    """
    if _is_frozen():
        try:
            from Foundation import NSBundle
            p = NSBundle.mainBundle().executablePath()
            if p:
                return str(p)
        except Exception:
            pass
        return str(Path(sys.executable).with_name('Slap'))   # sibling fallback
    return sys.executable

def _alert_command(payload):
    """Command that launches the fullscreen alert with the event JSON.

    In a bundle the app launcher re-enters slap.py; we pass --alert so it takes
    the alert role. As a script we run alert_window.py directly.
    """
    if _is_frozen():
        return [_app_executable(), '--alert', ALERT_MARKER, payload]
    return [sys.executable, str(ALERT_SCRIPT), ALERT_MARKER, payload]

NUM_SLOTS = 5   # meeting slots shown in menu
RECUR_HORIZON_DAYS = 60   # how far ahead to expand recurring meetings

# Menu-bar title: the hand carries the meeting you're in, or the one about to
# start, so the next commitment is readable without opening the menu.
TITLE_UPCOMING_WINDOW_MIN = 30   # only preview a meeting starting this soon
TITLE_MAX_NAME = 22              # truncate the name so the menu bar stays sane

# Flash color options shown in the menu bar. The keys must match the names in
# alert_window.FLASH_COLORS; the values are the menu labels (with a color dot).
FLASH_COLOR_LABELS = {
    'red':    'Red',
    'orange': 'Orange',
    'yellow': 'Yellow',
    'green':  'Green',
    'blue':   'Blue',
    'purple': 'Purple',
    'pink':   'Pink',
    'white':  'White',
}


# ── Config ─────────────────────────────────────────────────────────────────

def load_config():
    defaults = {'ics_url': '', 'lead_minutes': 2, 'flash_color': 'red',
                'dismissed': {}, 'snoozed': {}}
    if CONFIG_PATH.exists():
        try:
            return {**defaults, **json.loads(CONFIG_PATH.read_text())}
        except Exception:
            pass
    return defaults

def save_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2, default=str))
    except Exception as e:
        log(f"Config save error: {e}")


# ── Logging ────────────────────────────────────────────────────────────────

def log(msg):
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f"[{ts}] {msg}\n"
    try:
        with open(LOG_PATH, 'a') as f:
            f.write(line)
    except Exception:
        pass
    print(line, end='', file=sys.stderr)


# ── Notification icon (generated once, cached to disk) ─────────────────────

_ICON_PATH = Path.home() / '.slap_icon.png'

def _ensure_icon():
    """Render the 👋 emoji to a PNG and cache it for use as notification icon."""
    if _ICON_PATH.exists():
        return str(_ICON_PATH)
    try:
        from AppKit import (NSImage, NSFont, NSAttributedString,
                            NSBitmapImageRep, NSFontAttributeName)
        from Foundation import NSMakeSize, NSMakePoint
        size = 256
        img = NSImage.alloc().initWithSize_(NSMakeSize(size, size))
        img.lockFocus()
        attrs = {NSFontAttributeName: NSFont.systemFontOfSize_(size * 0.80)}
        s = NSAttributedString.alloc().initWithString_attributes_('👋', attrs)
        s.drawAtPoint_(NSMakePoint(6, 8))
        img.unlockFocus()
        tiff   = img.TIFFRepresentation()
        bitmap = NSBitmapImageRep.imageRepWithData_(tiff)
        png    = bitmap.representationUsingType_properties_(4, None)  # 4 = PNG
        png.writeToFile_atomically_(str(_ICON_PATH), True)
        log(f"Notification icon saved to {_ICON_PATH}")
        return str(_ICON_PATH)
    except Exception as e:
        log(f"Could not generate icon: {e}")
        return None


# ── Notification banner ─────────────────────────────────────────────────────

# terminal-notifier usually lives in Homebrew's bin, which is NOT on the minimal
# PATH that LaunchAgents inherit — so shutil.which() fails when Slap runs as a
# LaunchAgent and we'd silently fall back to osascript. osascript notifications
# are owned by "Script Editor", so clicking one opens Script Editor (confusing).
# Search known absolute locations too, so the clickable banner always wins.
_TN_CANDIDATES = (
    '/opt/homebrew/bin/terminal-notifier',   # Homebrew (Apple Silicon)
    '/usr/local/bin/terminal-notifier',      # Homebrew (Intel)
    '/opt/local/bin/terminal-notifier',      # MacPorts
)

def _find_terminal_notifier():
    tn = shutil.which('terminal-notifier')
    if tn:
        return tn
    return next((p for p in _TN_CANDIDATES if os.path.exists(p)), None)


def _fire_banner(event):
    """
    Send a macOS notification banner — always visible in every space.
    Uses terminal-notifier when available (shows Slap icon + clickable URL).
    Falls back to osascript (no icon control, no click action).
    """
    title    = (event.get('title') or 'Meeting').replace('"', "'")[:80]
    start    = datetime.fromtimestamp(event['start']).strftime('%-I:%M %p')
    join_url = event.get('join_url') or event.get('url')
    icon     = _ensure_icon()

    tn = _find_terminal_notifier()
    if tn:
        cmd = [
            tn,
            '-title',    'Slap 👋',
            '-subtitle', f'🔔  Meeting at {start}',
            '-message',  title,
            '-sound',    'Glass',
        ]
        if icon:
            cmd += ['-contentImage', icon]   # -appIcon is blocked on macOS 12+; contentImage works
        # Clicking the banner must ALSO close the full-screen alert window, or
        # the user is left with a flashing window on top of their desktop after
        # being sent to the meeting. -execute runs a shell command on click:
        # open the meeting (if any), then dismiss the alert window.
        dismiss = f"pkill -f {shlex.quote(ALERT_MARKER)}"
        if join_url:
            cmd += ['-execute', f"open {shlex.quote(join_url)}; {dismiss}"]
        else:
            cmd += ['-execute', dismiss]
        subprocess.Popen(cmd)
        return

    # ── osascript fallback (no custom icon, no click-to-open) ──
    log("tip: install terminal-notifier for a Slap icon + clickable notifications  →  brew install terminal-notifier")
    escaped = title.replace('"', "'")
    script  = (f'display notification "Starting at {start}" '
               f'with title "👋 Slap — {escaped}" '
               f'sound name "Glass"')
    subprocess.Popen(['osascript', '-e', script])


# ── ICS Fetch & Parse ──────────────────────────────────────────────────────

def fetch_ics(ics_url, etag=None, last_modified=None):
    """
    Fetch + parse the ICS feed using HTTP conditional requests, so an unchanged
    calendar costs almost nothing (the server replies 304 Not Modified and we
    skip the download + parse entirely).

    Returns (status, events, etag, last_modified):
      'modified'     → events is the freshly parsed list
      'not_modified' → events is None (caller keeps what it already has)
      'error'        → events is None
    The returned etag/last_modified should be fed back into the next call.
    """
    req = urllib.request.Request(ics_url, headers={'User-Agent': 'MeetingReminder/1.0'})
    if etag:
        req.add_header('If-None-Match', etag)
    if last_modified:
        req.add_header('If-Modified-Since', last_modified)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            text   = resp.read().decode('utf-8', errors='replace')
            n_etag = resp.headers.get('ETag')
            n_lm   = resp.headers.get('Last-Modified')
        events = parse_ics(text, _calendar_owner(ics_url))
        log(f"Fetched {len(events)} events (feed changed)")
        return 'modified', events, n_etag or etag, n_lm or last_modified
    except urllib.error.HTTPError as e:
        if e.code == 304:
            log("ICS unchanged (304) — skipped re-parse")
            return 'not_modified', None, etag, last_modified
        log(f"Fetch HTTP error: {e}")
        return 'error', None, etag, last_modified
    except Exception as e:
        log(f"Fetch error: {e}")
        return 'error', None, etag, last_modified

def _calendar_owner(ics_url):
    """The email whose calendar the feed is, from Google's /calendar/ical/<email>/ path."""
    m = re.search(r'/ical/([^/]+)/', ics_url or '')
    return urllib.parse.unquote(m.group(1)).lower() if m else None


def _rsvp_tag(e):
    """Suffix marking a meeting you answered Maybe or No to, or haven't answered."""
    if e.get('maybe'):
        return "  · Maybe"
    if e.get('declined'):
        return "  · Declined"
    return "  · Not answered" if e.get('unanswered') else ""


def parse_ics(text, owner=None):
    text = re.sub(r'\r?\n[ \t]', '', text)
    records = []
    for raw in re.split(r'BEGIN:VEVENT', text)[1:]:
        block = raw.split('END:VEVENT')[0]
        props = {}
        status        = None
        transp        = None    # TRANSP:TRANSPARENT → shown as free / tentative
        exdates       = []      # occurrences the organizer cancelled/removed
        rrule_str     = None    # recurrence rule (RRULE) if this is a series master
        recurrence_id = None    # set → this block overrides one occurrence
        partstat      = None    # the owner's RSVP (ACCEPTED, TENTATIVE, …)
        for line in block.splitlines():
            if ':' not in line:
                continue
            kf, _, val = line.partition(':')
            kn = kf.strip().upper().split(';')[0]
            if kn == 'STATUS':
                status = val.strip().upper()
            elif kn == 'TRANSP':
                transp = val.strip().upper()
            elif kn == 'ATTENDEE' and owner and val.strip().lower() == f'mailto:{owner}':
                m = re.search(r';PARTSTAT=([A-Z-]+)', kf.upper())
                partstat = m.group(1) if m else None
            elif kn == 'RRULE':
                rrule_str = val.strip()
            elif kn == 'RECURRENCE-ID':
                recurrence_id = _parse_dt(kf.strip().upper(), val.strip())
            elif kn == 'EXDATE':
                # An EXDATE line may hold several comma-separated datetimes,
                # and there may be multiple EXDATE lines — collect them all.
                for part in val.split(','):
                    dt = _parse_dt(kf.strip().upper(), part.strip())
                    if dt:
                        exdates.append(dt)
            elif kn in ('DTSTART','DTEND','SUMMARY','UID','LOCATION','URL',
                        'DESCRIPTION','X-GOOGLE-CONFERENCE'):
                props[kn] = (kf.strip().upper(), val.strip())

        # Skip events the organizer cancelled outright.
        if status == 'CANCELLED':
            continue

        start_dt = _parse_dt(*props['DTSTART']) if 'DTSTART' in props else None
        end_dt   = _parse_dt(*props['DTEND'])   if 'DTEND'   in props else None
        if not start_dt:   # no start, or an all-day (VALUE=DATE) event
            continue

        uid         = props['UID'][1]         if 'UID'      in props else hashlib.md5(str(props).encode()).hexdigest()
        title       = _unescape(props['SUMMARY'][1]     if 'SUMMARY'     in props else '(No title)')
        location    = _unescape(props['LOCATION'][1]    if 'LOCATION'    in props else '') or None
        url         = props['URL'][1]                   if 'URL'         in props else None
        description = _unescape(props['DESCRIPTION'][1] if 'DESCRIPTION' in props else '') or None
        conf_url    = props['X-GOOGLE-CONFERENCE'][1]   if 'X-GOOGLE-CONFERENCE' in props else None
        duration    = (end_dt - start_dt).total_seconds() if end_dt else 3600
        join_url    = _best_join_url(conf_url, description, location, url)

        records.append({
            'uid': uid, 'title': title, 'start_dt': start_dt, 'duration': duration,
            'location': location, 'url': url, 'join_url': join_url,
            'free': transp == 'TRANSPARENT',
            'maybe': partstat == 'TENTATIVE',   # RSVP'd "Maybe"
            'declined': partstat == 'DECLINED',
            'unanswered': partstat == 'NEEDS-ACTION',
            'rrule': rrule_str, 'recurrence_id': recurrence_id, 'exdates': exdates,
        })

    return _build_events(records)


def _expand_rrule(rrule_str, dtstart, window_start, window_end):
    """Return every occurrence of an RRULE within [window_start, window_end]."""
    try:
        rule = rrulestr(rrule_str, dtstart=dtstart)
        ws = window_start.astimezone(dtstart.tzinfo)
        we = window_end.astimezone(dtstart.tzinfo)
        return list(rule.between(ws, we, inc=True))
    except Exception as e:
        log(f"RRULE expand failed ({rrule_str[:50]}): {e}")
        # Fall back to the literal start if it happens to fall in the window.
        return [dtstart] if window_start <= dtstart <= window_end else []


def _build_events(records):
    """Turn parsed VEVENT records into concrete meeting occurrences.

    Expands recurring masters (RRULE) into individual occurrences within a
    look-ahead window, drops EXDATE-cancelled occurrences, and lets an explicit
    RECURRENCE-ID override replace the generated occurrence it modifies.
    """
    now          = datetime.now(timezone.utc)
    window_start = now - timedelta(days=1)
    window_end   = now + timedelta(days=RECUR_HORIZON_DAYS)

    # Occurrences replaced by an explicit override, keyed by (uid, start-second).
    overridden = {(r['uid'], round(r['recurrence_id'].timestamp()))
                  for r in records if r['recurrence_id'] is not None}

    events = {}   # (uid, rounded start) → event dict; dedupes twin blocks

    def emit(r, start_dt, is_override):
        # Only keep occurrences in the look-ahead window. window_start is a day
        # back so a meeting already in progress still shows; everything else is
        # the feed's years of history / far-future instances, which we drop.
        if not (window_start <= start_dt <= window_end):
            return
        ts  = start_dt.timestamp()
        key = (r['uid'], round(ts))
        existing = events.get(key)
        # Prefer an override block over a plain generated/twin occurrence — it
        # carries the authoritative per-instance details.
        if existing is None or (is_override and not existing['_override']):
            events[key] = {'uid': r['uid'], 'title': r['title'], 'start': ts,
                           'end': ts + r['duration'], 'location': r['location'],
                           'url': r['url'], 'join_url': r['join_url'],
                           'free': r.get('free', False), 'maybe': r.get('maybe', False),
                           'declined': r.get('declined', False),
                           'unanswered': r.get('unanswered', False),
                           '_override': is_override}

    for r in records:
        exd = {round(d.timestamp()) for d in r['exdates']}
        if r['rrule'] and _HAVE_RRULE and r['recurrence_id'] is None:
            # Series master — expand into occurrences across the window.
            for occ in _expand_rrule(r['rrule'], r['start_dt'], window_start, window_end):
                ts = round(occ.timestamp())
                if ts in exd:                          # cancelled occurrence
                    continue
                if (r['uid'], ts) in overridden:       # replaced by an override
                    continue
                emit(r, occ, is_override=False)
        else:
            # A single event, an override instance, or (no RRULE engine) the
            # literal master start. Honor EXDATE on the literal start too.
            if round(r['start_dt'].timestamp()) in exd:
                continue
            emit(r, r['start_dt'], is_override=r['recurrence_id'] is not None)

    result = sorted(events.values(), key=lambda e: e['start'])
    for e in result:
        e.pop('_override', None)
    return result


def _best_join_url(conf_url, description, location, url):
    """Return the best clickable meeting link we can find, in priority order."""
    # 1. Explicit conference property (Google adds this)
    if conf_url:
        return conf_url
    # 2. Scan description + location for known conferencing URLs
    haystack = ' '.join(filter(None, [description, location])).replace('\\n', ' ')
    patterns = [
        r'https://meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}\b',
        r'https?://[\w.-]+\.zoom\.us/[^\s<>"\'\\]+',
        r'https?://teams\.microsoft\.com/l/meetup-join/[^\s<>"\'\\]+',
        r'https?://[\w.-]+\.webex\.com/[^\s<>"\'\\]+',
    ]
    for pat in patterns:
        m = re.search(pat, haystack)
        if m:
            return m.group(0).rstrip('.,;)')
    # 3. URL field if it's a conference link
    if url and any(s in url for s in ('meet.google', 'zoom.us', 'teams.microsoft', 'webex')):
        return url
    # 4. Location if it looks like a raw URL
    if location and location.startswith('http'):
        return location
    # 5. Calendar event URL as last resort
    return url

def _parse_dt(key_str, val):
    if 'VALUE=DATE' in key_str and 'DATE-TIME' not in key_str:
        return None
    val = val.strip()
    if not val or 'T' not in val:
        return None
    tz = None
    m = re.search(r'TZID=([^;:]+)', key_str)
    if m:
        try:
            tz = ZoneInfo(m.group(1).strip())
        except Exception:
            tz = datetime.now().astimezone().tzinfo
    try:
        if val.endswith('Z'):
            return datetime.strptime(val, '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
        dt = datetime.strptime(val[:15], '%Y%m%dT%H%M%S')
        return dt.replace(tzinfo=tz or datetime.now().astimezone().tzinfo)
    except Exception:
        return None

def _mins_until(seconds):
    """Whole minutes, rounded up — a countdown should never read '0min' while
    there's still time on the clock."""
    return int(seconds // 60) + (1 if seconds % 60 else 0)

def _unescape(s):
    return s.replace('\\,',',').replace('\\n','\n').replace('\\;',';').replace('\\\\','\\').strip()


# ── System wake / network triggers ───────────────────────────────────────────

def start_system_triggers(checker):
    """
    Sync immediately when the Mac wakes from sleep or the network comes back,
    instead of waiting out the adaptive interval. Returns a list of objects that
    must be kept alive for the observers to stay registered. Each trigger
    degrades gracefully if its framework is unavailable.
    """
    keep_alive = []

    # — Wake from sleep (NSWorkspace) —
    try:
        from AppKit import NSWorkspace
        from Foundation import NSObject

        class _WakeObserver(NSObject):
            def initWithChecker_(self, chk):
                self = objc.super(_WakeObserver, self).init()
                if self is None:
                    return None
                self._chk = chk
                return self

            def didWake_(self, _note):
                log("System woke from sleep — syncing")
                self._chk.trigger_fetch()

        obs = _WakeObserver.alloc().initWithChecker_(checker)
        nc  = NSWorkspace.sharedWorkspace().notificationCenter()
        nc.addObserver_selector_name_object_(
            obs, 'didWake:', 'NSWorkspaceDidWakeNotification', None)
        keep_alive.append(obs)
        log("Wake-from-sleep sync trigger active")
    except Exception as e:
        log(f"Wake trigger unavailable: {e}")

    # — Network reconnect (SCNetworkReachability) —
    try:
        from SystemConfiguration import (
            SCNetworkReachabilityCreateWithName,
            SCNetworkReachabilitySetCallback,
            SCNetworkReachabilityScheduleWithRunLoop,
            kSCNetworkReachabilityFlagsReachable,
        )
        from CoreFoundation import CFRunLoopGetCurrent, kCFRunLoopCommonModes

        state = {'reachable': None}

        def _reach_cb(_target, flags, _info):
            try:
                reachable = bool(flags & kSCNetworkReachabilityFlagsReachable)
                was = state['reachable']
                state['reachable'] = reachable
                # Only sync on a real offline→online transition. The first
                # callback (fired when we schedule) has was=None and is skipped.
                if reachable and was is False:
                    log("Network reconnected — syncing")
                    checker.trigger_fetch()
            except Exception as e:
                log(f"Reachability callback error: {e}")

        ref = SCNetworkReachabilityCreateWithName(None, b'calendar.google.com')
        if (ref is not None
                and SCNetworkReachabilitySetCallback(ref, _reach_cb, None)
                and SCNetworkReachabilityScheduleWithRunLoop(
                    ref, CFRunLoopGetCurrent(), kCFRunLoopCommonModes)):
            keep_alive.extend([ref, _reach_cb])   # keep ref + callback alive
            log("Network-reconnect sync trigger active")
        else:
            log("Could not schedule network reachability watcher")
    except Exception as e:
        log("Network trigger unavailable "
            f"(pip install pyobjc-framework-SystemConfiguration): {e}")

    return keep_alive


# ── Day-timeline strip (custom-drawn menu view) ─────────────────────────────

TIMELINE_WINDOW_HOURS = 4     # how much of the day the strip spans
TIMELINE_LOOKBACK_MIN = 20    # start the window slightly before "now"

# Timeline layout. Overlapping meetings stack into lanes; the strip grows as
# tall as it needs so every meeting stays visible.
_TL_TOP   = 6.0 + 15.0 + 13.0   # padding + caption row + hour-tick row
_TL_GAP   = 3.0                 # vertical gap between lanes
_TL_BELOW = 16.0                # room under the bar for free-time tags

def _tl_lane_h(lane_count):
    # A lone lane gets a chunky bar; stacked lanes get thinner rows.
    return 30.0 if lane_count <= 1 else 15.0

def _tl_bar_h(lane_count):
    return lane_count * _tl_lane_h(lane_count) + (lane_count - 1) * _TL_GAP

def _tl_total_h(lane_count):
    return _TL_TOP + _tl_bar_h(lane_count) + _TL_BELOW

class TimelineView(NSView):
    """A horizontal slice of the day drawn at the top of the menu: meetings as
    blocks, empty track as free time, a live 'now' line, and free-gap tags."""

    def initWithFrame_(self, frame):
        self = objc.super(TimelineView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._meetings  = []
        self._now       = 0
        self._win       = (0, 0)
        self._day_label = ""
        self._hover     = -1     # index of the meeting under the cursor, or -1
        self._blocks    = []     # (x1, y1, x2, y2, idx) rects for hover hit-test
        return self

    def isFlipped(self):
        return True   # top-left origin, so y grows downward like the layout math

    @objc.python_method
    def _text(self, s, x, y, size, color, bold=False, right=False, center=False, max_w=None):
        font  = NSFont.boldSystemFontOfSize_(size) if bold else NSFont.systemFontOfSize_(size)
        attrs = {NSFontAttributeName: font, NSForegroundColorAttributeName: color}
        s = s or ""
        if max_w and NSString.stringWithString_(s).sizeWithAttributes_(attrs).width > max_w:
            while len(s) > 1 and NSString.stringWithString_(s + "…").sizeWithAttributes_(attrs).width > max_w:
                s = s[:-1]
            s = s + "…"
        ns = NSString.stringWithString_(s)
        if right or center:
            w = ns.sizeWithAttributes_(attrs).width
            x = x - (w if right else w / 2)
        ns.drawAtPoint_withAttributes_(NSMakePoint(x, y), attrs)

    # ── hover (tracking areas fire reliably inside a menu) ──
    def mouseEntered_(self, event):
        try:
            ui  = event.trackingArea().userInfo()
            idx = int(ui.objectForKey_('idx')) if ui else -1
        except Exception:
            idx = -1
        if idx != self._hover:
            self._hover = idx
            self.setNeedsDisplay_(True)

    def mouseExited_(self, event):
        if self._hover != -1:
            self._hover = -1
            self.setNeedsDisplay_(True)

    @objc.python_method
    def _rebuild_tracking(self):
        from AppKit import (NSTrackingArea, NSTrackingMouseEnteredAndExited,
                            NSTrackingActiveAlways)
        for ta in list(self.trackingAreas()):
            self.removeTrackingArea_(ta)
        opts = NSTrackingMouseEnteredAndExited | NSTrackingActiveAlways
        for (x1, y1, x2, y2, idx) in self._blocks:
            ta = NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
                NSMakeRect(x1, y1, x2 - x1, y2 - y1), opts, self, {'idx': idx})
            self.addTrackingArea_(ta)

    def drawRect_(self, _dirty):
        # Guard: a drawing exception must never take down the app.
        try:
            self._draw()
        except Exception as e:
            log(f"Timeline draw error: {e}")

    @objc.python_method
    def _draw(self):
        def c(r, g, b, a):
            return NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, a)

        W = self.bounds().size.width
        padX, topPad, capH, tickH = 12.0, 6.0, 15.0, 13.0
        lane_count = max(1, getattr(self, '_lane_count', 1))
        laneH   = _tl_lane_h(lane_count)
        laneGap = _TL_GAP
        barH    = _tl_bar_h(lane_count)
        barX, barY, barW = padX, _TL_TOP, W - 2 * padX
        ws, we = self._win
        span = max(1.0, we - ws)
        def px(ts):
            return barX + (ts - ws) / span * barW

        col_track     = c(1, 1, 1, 0.06)
        col_meet      = c(0.231, 0.510, 0.965, 1.0)
        col_meet_lbl  = c(0.92, 0.95, 1.0, 1.0)
        col_free_fill = c(0.31, 0.75, 0.53, 0.12)
        col_free_edge = c(0.47, 0.67, 0.98, 0.85)
        col_free_txt  = c(0.35, 0.78, 0.56, 1.0)
        col_now       = c(1.0, 0.42, 0.35, 1.0)
        col_meet_hi   = c(0.40, 0.62, 1.0, 1.0)
        col_maybe     = c(0.231, 0.510, 0.965, 0.30)   # RSVP'd "Maybe": see-through fill
        col_declined  = c(1, 1, 1, 0.14)               # declined: faint grey
        col_unanswered    = c(0.96, 0.65, 0.14, 1.0)   # not answered yet: amber
        col_unanswered_hi = c(1.0, 0.76, 0.35, 1.0)
        col_dim       = c(1, 1, 1, 0.60)
        col_faint     = c(1, 1, 1, 0.34)

        # caption: name only the meeting that's happening now (●) or starting
        # within 10 min (▸); otherwise blank. No date — the OS menu bar has it.
        SOON = 10 * 60
        hover = getattr(self, '_hover', -1)
        label, is_current = None, False
        if 0 <= hover < len(self._meetings):
            m = self._meetings[hover]
            label = m['title'] + _rsvp_tag(m)
        else:
            ordered = sorted(self._meetings, key=lambda m: m['start'])
            cur  = next((m for m in ordered if m['start'] <= self._now < m['end']), None)
            soon = next((m for m in ordered if 0 <= m['start'] - self._now <= SOON), None)
            focus = cur or soon
            if focus:
                label, is_current = focus['title'], cur is not None
        if label:
            self._text(("● " if is_current else "▸ ") + label, padX, topPad, 12.0,
                       c(1, 1, 1, 0.90) if is_current else c(1, 1, 1, 0.70),
                       bold=True, max_w=W - 2 * padX)

        # hour ticks, aligned to local clock hours
        t = datetime.fromtimestamp(ws).replace(minute=0, second=0, microsecond=0)
        if t.timestamp() < ws:
            t = t + timedelta(hours=1)
        while t.timestamp() <= we:
            h = t.hour
            self._text(f"{(h % 12) or 12}{'a' if h < 12 else 'p'}",
                       px(t.timestamp()), topPad + capH, 10.0, col_faint, center=True)
            t = t + timedelta(hours=1)

        # track
        track = NSMakeRect(barX, barY, barW, barH)
        tpath = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(track, 7, 7)
        col_track.set(); tpath.fill()

        # free-time fills + meeting blocks, clipped to the rounded track
        NSGraphicsContext.saveGraphicsState()
        tpath.addClip()

        busy = sorted((max(m['start'], ws), min(m['end'], we)) for m in self._meetings
                      if not (m.get('free') or m.get('declined'))
                      and m['end'] > ws and m['start'] < we)
        cur, gaps = ws, []
        for a, b in busy:
            if a > cur:
                gaps.append((cur, a))
            cur = max(cur, b)
        if cur < we:
            gaps.append((cur, we))
        for a, b in gaps:
            col_free_fill.set()
            NSBezierPath.bezierPathWithRect_(NSMakeRect(px(a), barY, px(b) - px(a), barH)).fill()

        self._blocks = []
        for idx, m in enumerate(self._meetings):
            if m['end'] <= ws or m['start'] >= we:
                continue
            x  = px(max(m['start'], ws))
            w  = max(px(min(m['end'], we)) - x, 3.0)
            ly = barY + m.get('lane', 0) * (laneH + laneGap)
            r  = NSMakeRect(x + 1, ly + 2, w - 2, laneH - 4)
            bp = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(r, 4, 4)
            hot = (idx == hover)
            if m.get('free'):
                (col_meet_hi if hot else col_free_edge).set()
                bp.setLineWidth_(2.0 if hot else 1.5)
                try:
                    bp.setLineDash_count_phase_([3.0, 2.0], 2, 0.0)
                except Exception:
                    pass
                bp.stroke()
            elif m.get('declined'):
                (col_meet_hi if hot else col_declined).set(); bp.fill()
            elif m.get('maybe'):
                col_maybe.set(); bp.fill()
                (col_meet_hi if hot else col_meet).set()
                bp.setLineWidth_(2.0 if hot else 1.0)
                bp.stroke()
            elif m.get('unanswered'):
                (col_unanswered_hi if hot else col_unanswered).set(); bp.fill()
            else:
                (col_meet_hi if hot else col_meet).set(); bp.fill()
            self._blocks.append((x + 1, ly + 2, x + 1 + (w - 2), ly + 2 + (laneH - 4), idx))

        NSGraphicsContext.restoreGraphicsState()
        # Register hover regions for the blocks we just drew.
        self._rebuild_tracking()

        # free-gap tags below the bar (only for gaps worth mentioning)
        for a, b in gaps:
            if (b - a) >= 45 * 60:
                hh, mm = divmod(int((b - a) / 60), 60)
                s = ((f"{hh}h" if hh else "") + (f" {mm}m" if mm else "")).strip() + " free"
                self._text(s, (px(a) + px(b)) / 2, barY + barH + 3, 9.5, col_free_txt, center=True)

        # 'now' line, drawn last so it sits above everything
        if ws <= self._now <= we:
            nx = px(self._now)
            col_now.set()
            NSBezierPath.bezierPathWithRect_(NSMakeRect(nx - 1, barY - 3, 2, barH + 6)).fill()
            NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(nx - 3.5, barY - 6.5, 7, 7)).fill()


# ── Checker ────────────────────────────────────────────────────────────────

class SlapChecker:
    CHECK_INTERVAL = 20

    # Adaptive fetch cadence — the interval is chosen by how soon the next
    # meeting starts, so it tightens up as a meeting nears and relaxes when
    # you're free (no more fixed time-of-day windows / weekend blind spots).
    IMMINENT_INTERVAL = 2  * 60    # next meeting < 30 min away
    NEAR_INTERVAL     = 10 * 60    # next meeting 30 min – 2 h away
    FAR_INTERVAL      = 30 * 60    # > 2 h away, or nothing upcoming

    def __init__(self, on_alert, on_sync):
        self.on_alert  = on_alert
        self.on_sync   = on_sync
        self.events    = []
        self.last_sync = None
        self._etag          = None      # HTTP validators for conditional fetch
        self._last_modified = None
        self._wake          = threading.Event()   # set → fetch loop syncs now

    def start(self):
        threading.Thread(target=self._fetch_loop, daemon=True).start()
        threading.Thread(target=self._check_loop, daemon=True).start()

    def trigger_fetch(self):
        """Wake the fetch loop to sync immediately (system wake / network back)."""
        self._wake.set()

    def do_fetch(self, force=False):
        """Sync now (conditional unless forced). Safe to call from any thread."""
        cfg = load_config()
        url = cfg.get('ics_url', '').strip()
        if not url:
            log("No ICS URL in config.")
            return
        etag = None if force else self._etag
        lm   = None if force else self._last_modified
        status, events, self._etag, self._last_modified = fetch_ics(url, etag, lm)
        if status == 'modified':
            self.events    = events
            self.last_sync = datetime.now().strftime('%-I:%M %p')
            self.on_sync()
        elif status == 'not_modified':
            # Feed unchanged, but record that we successfully checked just now
            self.last_sync = datetime.now().strftime('%-I:%M %p')
            self.on_sync()
        # 'error' → keep the events + last_sync we already had

    def _next_fetch_interval(self):
        """Seconds until the next sync, based on how soon the next meeting is."""
        now      = time.time()
        upcoming = [e['start'] for e in self.events if e['start'] > now]
        if not upcoming:
            return self.FAR_INTERVAL
        secs = min(upcoming) - now
        if   secs <= 30 * 60:  return self.IMMINENT_INTERVAL
        elif secs <= 2 * 3600: return self.NEAR_INTERVAL
        else:                  return self.FAR_INTERVAL

    def _fetch_loop(self):
        while True:
            self.do_fetch()
            interval = self._next_fetch_interval()
            log(f"Next sync in {interval // 60}m (or sooner on wake / network)")
            # Interruptible sleep: returns early if trigger_fetch() is called
            if self._wake.wait(timeout=interval):
                self._wake.clear()
                log("Sync triggered early (wake / network reconnect)")

    def _check_loop(self):
        time.sleep(6)   # let first fetch complete
        while True:
            self._check_alerts()
            time.sleep(self.CHECK_INTERVAL)

    def _check_alerts(self):
        cfg   = load_config()
        lead  = cfg.get('lead_minutes', 2) * 60
        now   = time.time()
        today = datetime.now().strftime('%Y-%m-%d')

        for e in self.events:
            uid = e['uid']
            if e['start'] < now - 120:                              continue
            if cfg.get('dismissed', {}).get(uid) == today:          continue
            if now < cfg.get('snoozed', {}).get(uid, 0):            continue
            if e.get('maybe') or e.get('declined'):                 continue
            if now >= e['start'] - lead:
                cfg.setdefault('dismissed', {})[uid] = today
                save_config(cfg)
                self.on_alert(e)
                break


# ── Menu Bar App ───────────────────────────────────────────────────────────

class SlapApp(rumps.App):

    ICON_ACTIVE = "👋"   # paused state shows in the menu text, not the icon

    def __init__(self):
        self._paused = False

        # ── Fixed menu items we'll update dynamically ──
        self._status_item = rumps.MenuItem(f"👋 Slap is running · v{__version__}", callback=None)
        self._status_item.set_callback(None)

        # 3 meeting slots, each preceded by a day-divider header that only
        # appears when that meeting falls on a later day than the one above it
        # (so a Monday meeting doesn't read as if it's happening today).
        self._slots = []
        self._day_headers = []
        for _ in range(NUM_SLOTS):
            hdr = rumps.MenuItem("", callback=None)
            hdr.set_callback(None)
            hdr._menuitem.setHidden_(True)
            self._day_headers.append(hdr)

            item = rumps.MenuItem("", callback=None)
            item.set_callback(None)
            self._slots.append(item)

        self._sync_item   = rumps.MenuItem("  Last synced: never", callback=None)
        self._sync_item.set_callback(None)

        self._pause_item  = rumps.MenuItem("Pause Alerts",  callback=self._toggle_pause)
        self._fetch_item  = rumps.MenuItem("Fetch Now",     callback=self._on_fetch)
        self._test_item   = rumps.MenuItem("Test Alert",    callback=self._on_test)
        self._restart_item = rumps.MenuItem("Restart Slap", callback=self._on_restart)
        self._quit_item   = rumps.MenuItem("Quit",          callback=self._on_quit)

        # ── Flash color submenu ──
        current_color = load_config().get('flash_color', 'red')
        self._color_items = {}
        self._color_menu  = rumps.MenuItem("Flash Color")
        for name, label in FLASH_COLOR_LABELS.items():
            item = rumps.MenuItem(
                label, callback=lambda _, n=name: self._set_flash_color(n))
            item.state = (name == current_color)
            self._color_items[name] = item
            self._color_menu.add(item)

        # ── Alert timing submenu (how far ahead an alert fires) ──
        current_lead = load_config().get('lead_minutes', 2)
        self._timing_items = {}
        self._timing_menu  = rumps.MenuItem("Alert Timing")
        for mins, label in ((0, 'Right on time'), (1, '1 min before'),
                            (2, '2 min before'), (5, '5 min before'),
                            (10, '10 min before')):
            item = rumps.MenuItem(
                label, callback=lambda _, m=mins: self._set_lead(m))
            item.state = (mins == current_lead)
            self._timing_items[mins] = item
            self._timing_menu.add(item)

        # ── Preferences: how alerts behave ──
        self._prefs_menu = rumps.MenuItem("Preferences")
        self._prefs_menu.add(self._pause_item)
        self._prefs_menu.add(self._timing_menu)
        self._prefs_menu.add(self._color_menu)

        # ── Settings: actions & maintenance ──
        self._seturl_item = rumps.MenuItem("Set Calendar URL…", callback=self._prompt_for_url)
        self._settings_menu = rumps.MenuItem("Settings")
        self._settings_menu.add(self._seturl_item)
        self._settings_menu.add(self._fetch_item)
        self._settings_menu.add(self._test_item)
        self._settings_menu.add(None)
        self._settings_menu.add(self._restart_item)

        # Day-timeline strip lives at the very top, above the meeting list.
        self._timeline_item = rumps.MenuItem("Day timeline", callback=None)

        menu = [
            self._timeline_item,
            None,
            rumps.MenuItem("NEXT MEETINGS", callback=None),
            *[m for hdr, slot in zip(self._day_headers, self._slots)
                for m in (hdr, slot)],
            None,
            self._prefs_menu,
            self._settings_menu,
            self._quit_item,
            None,
            self._status_item,
            self._sync_item,
        ]

        super().__init__(self.ICON_ACTIVE, menu=menu, quit_button=None)

        # Attach the custom-drawn timeline. The view replaces the item's text;
        # WidthSizable lets it stretch to the menu's width.
        tv = TimelineView.alloc().initWithFrame_(NSMakeRect(0, 0, 360, 80))
        tv.setAutoresizingMask_(NSViewWidthSizable)
        self._timeline_view = tv
        self._timeline_item._menuitem.setView_(tv)

        # Checker
        self.checker = SlapChecker(
            on_alert=self._fire_alert,
            on_sync=self._refresh_menu_safe,
        )
        self.checker.start()

        # Sync immediately on wake-from-sleep / network reconnect.
        # Kept on self so the observers aren't garbage-collected.
        self._sys_triggers = start_system_triggers(self.checker)

        # Paint the menu right away so it shows "Loading…" instead of blank
        # slots until the first fetch lands.
        self._refresh_menu()

        # Refresh menu every 30s
        rumps.Timer(lambda _: self._refresh_menu(), 30).start()

        # First run with no calendar yet → pop the setup window automatically
        # (once the run loop is going, on the main thread).
        if not load_config().get('ics_url', '').strip():
            def _first_run():
                from PyObjCTools import AppHelper
                AppHelper.callAfter(lambda: self._prompt_for_url(first_run=True))
            t = threading.Timer(1.0, _first_run)
            t.daemon = True
            t.start()

        # Background auto-updater (no-op unless we're a managed bundle).
        threading.Thread(target=_update_loop, args=(self,), daemon=True).start()

    # ── Auto-update hooks ────────────────────────────────────────────────────

    def _safe_to_update(self):
        """Don't swap+relaunch mid-alert or right before a meeting fires."""
        if subprocess.run(['pgrep', '-f', ALERT_MARKER],
                          capture_output=True).returncode == 0:
            return False
        lead = load_config().get('lead_minutes', 2) * 60
        now  = time.time()
        soon = max(lead, 120) + 60
        return not any(0 <= (e['start'] - now) <= soon for e in self.checker.events)

    def _relaunch_for_update(self, version):
        """Clean-quit relaunch onto the freshly-swapped bundle (main thread)."""
        def go():
            log(f"Relaunching onto {version}")
            self._sync_item.title = f"   Updating to {version}…"
            if self._launchd_keepalive():
                rumps.quit_application()            # launchd boots the new bundle
            else:
                try:
                    subprocess.Popen([_app_executable()], start_new_session=True)
                except Exception as e:
                    log(f"Update relaunch spawn failed: {e}")
                rumps.quit_application()
        from PyObjCTools import AppHelper
        AppHelper.callAfter(go)

    # ── Alert ──────────────────────────────────────────────────────────────

    def _fire_alert(self, event):
        if self._paused:
            log(f"Alert suppressed (paused): {event['title']}")
            return
        log(f"Firing alert: {event['title']}")
        # 1. Notification banner — pierces fullscreen spaces immediately
        _fire_banner(event)
        # 2. Full-screen takeover window (a separate process; the same binary in
        #    a bundle, alert_window.py as a script).
        cmd = _alert_command(json.dumps(event))
        log(f"  alert cmd={cmd[0]} frozen={_is_frozen()}")
        try:
            with open(LOG_PATH, 'a') as lf:
                subprocess.Popen(cmd, stdout=lf, stderr=lf)
        except Exception as e:
            log(f"Failed to launch alert window: {e}")

    # ── Menu-bar title ─────────────────────────────────────────────────────

    @staticmethod
    def _short_title(title):
        t = ' '.join(title.split())
        return (t[:TITLE_MAX_NAME - 1] + '…') if len(t) > TITLE_MAX_NAME else t

    def _title_text(self, now):
        """What the menu bar reads: the meeting in progress, else the one about
        to start, else just the hand.

        Blocks marked free (TRANSP:TRANSPARENT) and meetings you declined are
        skipped — focus holds and FYI blocks shouldn't squat in the menu bar all
        afternoon.
        """
        busy = [e for e in self.checker.events if not (e.get('free') or e.get('declined'))]

        live = [e for e in busy if e['start'] <= now < e['end']]
        if live:
            e = min(live, key=lambda e: e['end'])      # the one ending soonest
            return (f"{self.ICON_ACTIVE} {self._short_title(e['title'])} "
                    f"{_mins_until(e['end'] - now)}min left")

        soon = [e for e in busy
                if now < e['start'] <= now + TITLE_UPCOMING_WINDOW_MIN * 60]
        if soon:
            e = min(soon, key=lambda e: e['start'])
            return (f"{self.ICON_ACTIVE} {self._short_title(e['title'])} "
                    f"in {_mins_until(e['start'] - now)}min")

        return self.ICON_ACTIVE

    def _refresh_title(self, now=None):
        self.title = self._title_text(time.time() if now is None else now)

    # ── Menu refresh ───────────────────────────────────────────────────────

    @staticmethod
    def _day_divider_label(meeting_date, today):
        """Header text for a day divider, e.g. 'Tomorrow · Jul 11' or
        'Monday · Jul 14'."""
        delta = (meeting_date - today).days
        if delta == 1:
            name = 'Tomorrow'
        elif delta <= 7:
            name = meeting_date.strftime('%A')          # Monday, Tuesday…
        else:
            name = meeting_date.strftime('%A, %b %-d')   # further out
        return f"{name} · {meeting_date.strftime('%b %-d')}"

    def _refresh_menu_safe(self):
        """Run _refresh_menu on the main thread.

        on_sync fires from the background fetch thread, but mutating menu-bar UI
        (NSMenuItem titles, setHidden_, callbacks) off the main thread is unsafe
        and can hard-crash the process — which showed up as a restart crash-loop.
        Marshal the refresh onto the main run loop instead.
        """
        try:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(self._refresh_menu)
        except Exception:
            self._refresh_menu()   # last resort — better a risky refresh than none

    def _refresh_timeline(self, now):
        """Feed the timeline strip the meetings in its look-ahead window."""
        view = getattr(self, '_timeline_view', None)
        if view is None:
            return
        win_start = now - TIMELINE_LOOKBACK_MIN * 60
        win_end   = win_start + TIMELINE_WINDOW_HOURS * 3600
        meetings  = [
            {'start': e['start'], 'end': e['end'], 'title': e['title'],
             'free': e.get('free', False), 'maybe': e.get('maybe', False),
             'declined': e.get('declined', False),
             'unanswered': e.get('unanswered', False)}
            for e in self.checker.events
            if e['end'] > win_start and e['start'] < win_end
        ]

        # Assign lanes so overlapping meetings stack instead of colliding: reuse
        # the first lane that's free by this meeting's start, else open a new one.
        # No cap — every meeting gets a visible lane.
        lane_end = []
        for m in sorted(meetings, key=lambda m: m['start']):
            lane = next((i for i, end in enumerate(lane_end) if m['start'] >= end - 1), None)
            if lane is None:
                lane = len(lane_end)
                lane_end.append(m['end'])
            else:
                lane_end[lane] = m['end']
            m['lane'] = lane
        lane_count = max(1, len(lane_end))

        view._meetings   = meetings
        view._lane_count = lane_count
        view._now        = now
        view._win        = (win_start, win_end)
        view._day_label  = datetime.fromtimestamp(now).strftime('%a · %b %-d')

        # Grow/shrink the strip so all lanes fit (preserve the stretched width).
        fr, total_h = view.frame(), _tl_total_h(lane_count)
        if abs(fr.size.height - total_h) > 0.5:
            view.setFrameSize_(NSMakeSize(fr.size.width, total_h))
        view.setNeedsDisplay_(True)

    def _refresh_menu(self):
        now      = time.time()
        self._refresh_timeline(now)
        self._refresh_title(now)
        upcoming = sorted(
            [e for e in self.checker.events if e['end'] > now],
            key=lambda e: e['start']
        )[:NUM_SLOTS]

        # Decide what an empty list means: still loading the first fetch, no URL
        # configured, or genuinely no upcoming meetings.
        cfg_url = load_config().get('ics_url', '').strip()
        loading = (bool(cfg_url) and self.checker.last_sync is None
                   and not self.checker.events)
        if loading:
            empty_msg = "Loading meetings…"
        elif not cfg_url:
            empty_msg = "   No ICS URL — run setup.sh"
        else:
            empty_msg = "   No upcoming meetings"

        today     = datetime.fromtimestamp(now).date()
        prev_date = today   # meetings on `today` need no divider
        for i, slot in enumerate(self._slots):
            hdr = self._day_headers[i]
            if i < len(upcoming):
                e    = upcoming[i]
                dt   = datetime.fromtimestamp(e['start'])
                # Show a day divider when this meeting rolls over to a later day
                # than the one above it.
                if dt.date() != prev_date:
                    hdr.title = self._day_divider_label(dt.date(), today)
                    hdr._menuitem.setHidden_(False)
                else:
                    hdr._menuitem.setHidden_(True)
                prev_date = dt.date()

                t    = dt.strftime('%-I:%M %p')
                name = e['title'][:34] + ('…' if len(e['title']) > 34 else '')
                # Add "in Xm" indicator for meetings within 60 min
                diff_min = _mins_until(e['start'] - now)
                badge = f"  ⚡in {diff_min}m" if 0 < diff_min <= 60 else ""
                url = e.get('join_url') or 'https://calendar.google.com'
                slot.title = f"   {t}  {name}{_rsvp_tag(e)}{badge}"
                slot.set_callback(lambda _, u=url: subprocess.Popen(['open', u]))
            else:
                hdr._menuitem.setHidden_(True)
                slot.title = "   —" if upcoming else (empty_msg if i == 0 else "")
                slot.set_callback(None)

        if loading:
            self._sync_item.title = "   Loading…"
        elif not cfg_url:
            self._sync_item.title = "   No ICS URL — run setup.sh"
        else:
            self._sync_item.title = f"   Last synced: {self.checker.last_sync or 'never'}"

    # ── Callbacks ──────────────────────────────────────────────────────────

    def _prompt_for_url(self, _=None, first_run=False):
        """Native dialog to paste the Google Calendar secret iCal (ICS) URL, then
        validate it before saving — replaces the terminal prompt from setup.sh."""
        cfg = load_config()
        if first_run:
            message = ("Welcome to Slap 👋\n\n"
                       "Paste your Google Calendar link to get started:\n"
                       "Google Calendar → Settings → (your calendar) →\n"
                       "“Integrate calendar” → “Secret address in iCal format.”")
        else:
            message = ("Paste your Google Calendar secret address in iCal format.\n\n"
                       "Google Calendar → Settings → (your calendar) →\n"
                       "“Integrate calendar” → “Secret address in iCal format.”")
        win = rumps.Window(
            message=message, title="Slap — Calendar Setup",
            default_text=cfg.get('ics_url', ''),
            ok="Save", cancel="Cancel", dimensions=(380, 90))
        resp = win.run()
        if not (resp.clicked and resp.text.strip()):
            return
        url = resp.text.strip()

        # Validate by actually fetching before we commit — a wrong link should
        # get clear feedback, not a silently empty calendar.
        self._sync_item.title = "   Checking calendar…"

        def check():
            status, _events, _etag, _lm = fetch_ics(url)
            def done():
                if status in ('modified', 'not_modified'):
                    c = load_config()
                    c['ics_url'] = url
                    save_config(c)
                    self.checker._etag = self.checker._last_modified = None
                    log("Calendar URL saved & validated")
                    self._sync_item.title = "   Loading…"
                    threading.Thread(
                        target=lambda: self.checker.do_fetch(force=True), daemon=True).start()
                else:
                    rumps.alert(
                        title="Couldn't read that calendar",
                        message="Slap couldn't load a calendar from that link. "
                                "Make sure you copied the “Secret address in iCal "
                                "format” and try again.")
                    self._prompt_for_url(first_run=first_run)   # re-ask
            from PyObjCTools import AppHelper
            AppHelper.callAfter(done)

        threading.Thread(target=check, daemon=True).start()

    def _on_fetch(self, _):
        self._fetch_item.title = "Fetching…"
        def do():
            self.checker.do_fetch(force=True)   # manual fetch bypasses the cache
            # Reset the label on the main thread (see _refresh_menu_safe).
            def reset():
                self._fetch_item.title = "Fetch Now"
            try:
                from PyObjCTools import AppHelper
                AppHelper.callAfter(reset)
            except Exception:
                reset()
        threading.Thread(target=do, daemon=True).start()

    def _on_test(self, _):
        fake = {
            'uid':      'slap-test-alert',
            'title':    'Test Meeting — Slap is working! 🎉',
            'start':    time.time(),
            'end':      time.time() + 3600,
            'location': None,
            'url':      None,
            'join_url': None,
        }
        self._fire_alert(fake)

    def _set_flash_color(self, name):
        cfg = load_config()
        cfg['flash_color'] = name
        save_config(cfg)
        # Update checkmarks so only the chosen color is ticked
        for n, item in self._color_items.items():
            item.state = (n == name)
        log(f"Flash color set to {name}")

    def _set_lead(self, mins):
        cfg = load_config()
        cfg['lead_minutes'] = mins
        save_config(cfg)
        for m, item in self._timing_items.items():
            item.state = (m == mins)
        log(f"Alert lead time set to {mins} min")

    def _toggle_pause(self, _):
        self._paused = not self._paused
        if self._paused:
            self._pause_item.title  = "Resume Alerts"
            self._status_item.title = f"👋 Slap is paused · v{__version__}"
            log("Alerts paused")
        else:
            self._pause_item.title  = "Pause Alerts"
            self._status_item.title = f"👋 Slap is running · v{__version__}"
            log("Alerts resumed")
        # Pausing silences alerts, not the meeting readout — repaint, don't wipe.
        self._refresh_title()

    LAUNCHD_LABEL = 'com.slap'

    def _launchd_keepalive(self):
        """True if launchd will relaunch us on exit (KeepAlive LaunchAgent)."""
        plist = Path.home() / 'Library' / 'LaunchAgents' / f'{self.LAUNCHD_LABEL}.plist'
        if not plist.exists():
            return False
        try:
            import plistlib
            with open(plist, 'rb') as f:
                return bool(plistlib.load(f).get('KeepAlive'))
        except Exception:
            return False

    def _on_restart(self, _):
        log("🔄 Slap restarting from menu bar")
        self._restart_item.title = "Restarting…"

        # Preferred path: a clean Cocoa quit. launchd's KeepAlive then relaunches
        # us through the plist (pyenv shim + correct environment) — a single,
        # clean restart. We deliberately do NOT use `launchctl kickstart -k`: its
        # hard SIGKILL races with our own teardown, leaving the NSStatusBar item
        # half-released so the successor collides with it and crash-loops for a
        # few launchd throttle cycles before settling.
        if self._launchd_keepalive():
            rumps.quit_application()   # launchd brings us right back
            return

        # Fallback for a hand-launched (non-launchd) Slap: spawn a detached fresh
        # process, then quit this one.
        try:
            subprocess.Popen([sys.executable, os.path.abspath(__file__)],
                             start_new_session=True)
        except Exception as e:
            log(f"Restart respawn failed: {e}")
            self._restart_item.title = "Restart Slap"
            return
        rumps.quit_application()

    def _on_quit(self, _):
        log("👋 Slap quit from menu bar")
        rumps.quit_application()


# ── Bundle install / hand-off ───────────────────────────────────────────────

LAUNCHD_LABEL = 'com.slap'

def _launch_agent_plist(exe):
    """LaunchAgent that runs the bundled app in the background at login and
    relaunches it if it exits (which powers the clean-quit Restart)."""
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array><string>{exe}</string></array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>SLAP_MANAGED</key><string>1</string>
        <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardOutPath</key><string>{LOG_PATH}</string>
    <key>StandardErrorPath</key><string>{LOG_PATH}</string>
</dict>
</plist>
'''

def ensure_managed():
    """When launched from Finder as a bundle, (re)install the login-item service
    and hand off to launchd. Returns True if the caller should exit.

    - Dev script runs: skip (setup.sh's LaunchAgent, or a direct run, owns it).
    - We ARE the managed instance (SLAP_MANAGED=1): run normally.
    - A Finder double-click: write the plist, (re)bootstrap it, then exit so the
      single launchd-managed copy is the one that stays running.
    """
    if not _is_frozen() or os.environ.get('SLAP_MANAGED') == '1':
        return False
    try:
        plist = Path.home() / 'Library' / 'LaunchAgents' / f'{LAUNCHD_LABEL}.plist'
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(_launch_agent_plist(_app_executable()))
        uid = os.getuid()
        subprocess.run(['launchctl', 'bootout', f'gui/{uid}/{LAUNCHD_LABEL}'],
                       capture_output=True)
        subprocess.run(['launchctl', 'bootstrap', f'gui/{uid}', str(plist)],
                       capture_output=True)
        log(f"Background service installed → {sys.executable}")
        return True
    except Exception as e:
        log(f"ensure_managed failed ({e}); running in the foreground instead")
        return False


# ── Auto-update (GitHub Releases → in-place swap → clean relaunch) ───────────

def _version_tuple(s):
    """'v1.10.2' → (1, 10, 2); non-numeric parts are ignored so comparisons
    are stable even with odd tags."""
    nums = re.findall(r'\d+', (s or '').strip())
    return tuple(int(n) for n in nums) or (0,)

def _latest_release():
    """Query the repo's latest GitHub release. Returns (version, asset_url, notes)
    or None. Mirrors fetch_ics's networking style."""
    if '/' not in GITHUB_REPO or GITHUB_REPO.startswith('OWNER'):
        return None   # repo not configured yet
    url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    req = urllib.request.Request(url, headers={
        'User-Agent': 'Slap', 'Accept': 'application/vnd.github+json'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode('utf-8', errors='replace'))
        version = data.get('tag_name') or data.get('name') or ''
        asset_url = next((a['browser_download_url'] for a in data.get('assets', [])
                          if a.get('name') == UPDATE_ASSET_NAME), None)
        if not version or not asset_url:
            return None
        return version, asset_url, data.get('body') or ''
    except Exception as e:
        log(f"Update check failed: {e}")
        return None

def _check_for_update():
    """Return (version, asset_url, notes) only if the release is newer than us."""
    rel = _latest_release()
    if rel and _version_tuple(rel[0]) > _version_tuple(__version__):
        return rel
    return None

def _apply_update(asset_url):
    """Download the release zip and swap it in for the running bundle. Returns
    True on success (caller should relaunch). Rolls back on any failure."""
    import tempfile, zipfile
    from Foundation import NSBundle
    app_path = NSBundle.mainBundle().bundlePath()
    if not app_path or not app_path.endswith('.app'):
        log("Update: can't resolve installed .app path — skipping")
        return False
    app_path = str(app_path)
    tmp = tempfile.mkdtemp(prefix='slap-update-')
    zip_path = os.path.join(tmp, 'Slap.zip')
    try:
        req = urllib.request.Request(asset_url, headers={'User-Agent': 'Slap'})
        with urllib.request.urlopen(req, timeout=60) as resp, open(zip_path, 'wb') as f:
            shutil.copyfileobj(resp, f)
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(tmp)
        new_app = next((os.path.join(root, d)
                        for root, dirs, _ in os.walk(tmp)
                        for d in dirs if d == 'Slap.app'), None)
        # Sanity: the new bundle must have a launcher, or we don't touch anything.
        if not new_app or not os.path.exists(os.path.join(new_app, 'Contents/MacOS/Slap')):
            log("Update: downloaded bundle looks incomplete — aborting")
            return False
        subprocess.run(['xattr', '-dr', 'com.apple.quarantine', new_app],
                       capture_output=True)

        incoming = app_path + '.incoming'
        backup   = app_path + '.old'
        subprocess.run(['rm', '-rf', incoming, backup], capture_output=True)
        # ditto preserves the bundle faithfully; then swap with two fast renames.
        r = subprocess.run(['ditto', new_app, incoming], capture_output=True, text=True)
        if r.returncode != 0:
            log(f"Update: ditto failed: {r.stderr.strip()}")
            return False
        os.rename(app_path, backup)
        try:
            os.rename(incoming, app_path)
        except Exception as e:
            os.rename(backup, app_path)   # restore if the second rename fails
            log(f"Update: swap failed, rolled back: {e}")
            return False
        subprocess.run(['rm', '-rf', backup], capture_output=True)
        log(f"Update: installed new build at {app_path}")
        return True
    except Exception as e:
        log(f"Update: failed ({e})")
        return False
    finally:
        subprocess.run(['rm', '-rf', tmp], capture_output=True)

def _update_loop(app):
    """Background: periodically check for and (fully automatically) install a
    newer release, then relaunch. Only runs in a managed bundle."""
    if not (_is_frozen() and os.environ.get('SLAP_MANAGED') == '1'):
        return
    time.sleep(UPDATE_STARTUP_DELAY)
    while True:
        try:
            cfg = load_config()
            if cfg.get('auto_update', True):
                rel = _check_for_update()
                if rel and app._safe_to_update():
                    version, asset_url, _notes = rel
                    log(f"Update available: {version} (have {__version__}) — installing")
                    if _apply_update(asset_url):
                        app._relaunch_for_update(version)
                        return
                cfg['last_update_check'] = time.time()
                save_config(cfg)
        except Exception as e:
            log(f"Update loop error: {e}")
        time.sleep(UPDATE_CHECK_INTERVAL)


# ── Entry Point ────────────────────────────────────────────────────────────

def main():
    # Alert role: the same binary re-invoked to show one fullscreen slap.
    if '--alert' in sys.argv:
        import alert_window
        event = alert_window.event_from_argv(sys.argv)
        if event is not None:
            alert_window.run_alert(event)
        return

    # Bundle launched from Finder → install the login item and let launchd
    # take over as the single background instance.
    if ensure_managed():
        return

    # Normal role: the menu-bar app.
    log(f"👋 Slap started (frozen={_is_frozen()}, app={_app_executable()})")
    threading.Thread(target=_ensure_icon, daemon=True).start()
    SlapApp().run()


if __name__ == '__main__':
    main()
