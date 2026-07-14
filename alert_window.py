#!/usr/bin/env python3
"""
Slap — Full-Screen Alert (AppKit/PyObjC)

Strategy:
  1. Fire a native macOS notification banner immediately — those pierce fullscreen
     app spaces and appear as a banner without switching the user's view.
  2. Show a pulsing red fullscreen NSWindow that covers everything on regular
     desktops AND tries to pull the user away from fullscreen apps via activation.

macOS prevents background-launched processes from forcibly overlaying another
app's fullscreen space, so the notification banner is the guaranteed cross-space
signal; the fullscreen window is the dramatic slap once they dismiss/switch.
"""

import sys
import json
import time
import subprocess
import threading
import os
import re
import objc
from pathlib import Path
from datetime import datetime

from AppKit import (
    NSApplication, NSWindow, NSScreen,
    NSTextField, NSButton, NSFont, NSColor, NSImage,
    NSBackingStoreBuffered,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSRunningApplication,
)
from Foundation import NSObject, NSTimer, NSMakeRect, NSMakeSize, NSMakePoint

CONFIG_PATH = Path.home() / '.slap.json'

# ── Flash colors ─────────────────────────────────────────────────────────────
# Named flash colors → base RGB (0-1). The screen pulses between a lighter and
# a darker shade of the chosen base to simulate flashing.
FLASH_COLORS = {
    'red':    (0.80, 0.00, 0.00),
    'orange': (0.95, 0.45, 0.00),
    'yellow': (0.95, 0.78, 0.00),
    'green':  (0.00, 0.62, 0.22),
    'blue':   (0.00, 0.42, 0.90),
    'purple': (0.55, 0.15, 0.78),
    'pink':   (0.95, 0.28, 0.60),
    'white':  (0.92, 0.92, 0.95),
}
DEFAULT_FLASH_COLOR = 'red'


def _shade(rgb, factor):
    """factor < 1 darkens toward black; factor > 1 lightens toward white."""
    r, g, b = rgb
    if factor <= 1.0:
        return (r * factor, g * factor, b * factor)
    t = factor - 1.0
    return (r + (1 - r) * t, g + (1 - g) * t, b + (1 - b) * t)


def _nscolor(rgb, alpha=1.0):
    r, g, b = rgb
    return NSColor.colorWithRed_green_blue_alpha_(r, g, b, alpha)


def pulse_colors_for(name):
    """Return (two NSColors to pulse between, base RGB tuple) for a color name."""
    base = FLASH_COLORS.get((name or '').lower(), FLASH_COLORS[DEFAULT_FLASH_COLOR])
    light = _nscolor(_shade(base, 1.18))   # lighter flash
    dark  = _nscolor(_shade(base, 0.72))   # darker flash
    return [light, dark], base


def text_colors_for(base):
    """Pick readable text colors for the given background base RGB."""
    r, g, b = base
    luminance = 0.299 * r + 0.587 * g + 0.114 * b
    if luminance > 0.6:                       # light background → dark text
        primary = _nscolor((0.10, 0.10, 0.10))
        accent  = _nscolor((0.10, 0.10, 0.10), 0.65)
    else:                                     # dark background → light text
        primary = NSColor.whiteColor()
        accent  = _nscolor((1.0, 1.0, 1.0), 0.78)
    return primary, accent


# ── Config ─────────────────────────────────────────────────────────────────

def load_config():
    d = {'lead_minutes': 2, 'flash_color': DEFAULT_FLASH_COLOR, 'dismissed': {}, 'snoozed': {}}
    if CONFIG_PATH.exists():
        try:
            return {**d, **json.loads(CONFIG_PATH.read_text())}
        except Exception:
            pass
    return d

def save_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2, default=str))
    except Exception:
        pass


# ── Sound ──────────────────────────────────────────────────────────────────

_stop_sound = threading.Event()

def play_sound():
    paths = [
        '/System/Library/Sounds/Glass.aiff',
        '/System/Library/Sounds/Ping.aiff',
        '/System/Library/Sounds/Tink.aiff',
    ]
    snd = next((p for p in paths if os.path.exists(p)), None)
    if not snd:
        return
    def _go():
        while not _stop_sound.is_set():
            subprocess.run(['afplay', snd])
            # Short gap between chimes; check stop flag before sleeping
            for _ in range(6):   # 6 × 0.1 s = 0.6 s gap
                if _stop_sound.is_set():
                    return
                time.sleep(0.1)
    threading.Thread(target=_go, daemon=True).start()

def stop_sound():
    _stop_sound.set()


# ── Emoji helpers ───────────────────────────────────────────────────────────

def meeting_emoji(title):
    t = (title or '').lower()
    if re.search(r'standup|scrum|daily',   t): return '🏃'
    if re.search(r'1.?1|check.?in',        t): return '👥'
    if re.search(r'interview',             t): return '🤝'
    if re.search(r'retro',                 t): return '🔁'
    if re.search(r'planning|sprint',       t): return '📋'
    if re.search(r'backlog',               t): return '📝'
    if re.search(r'demo',                  t): return '🎤'
    if re.search(r'town.?hall|all.?hands', t): return '🏛'
    if re.search(r'roadmap',               t): return '🗺'
    if re.search(r'sync|team|eng',         t): return '⚡'
    return '📅'

def emoji_to_nsimage(emoji, size=128):
    try:
        from AppKit import NSAttributedString, NSFontAttributeName
        img = NSImage.alloc().initWithSize_(NSMakeSize(size, size))
        img.lockFocus()
        attrs = {NSFontAttributeName: NSFont.systemFontOfSize_(size * 0.82)}
        s = NSAttributedString.alloc().initWithString_attributes_(emoji, attrs)
        s.drawAtPoint_(NSMakePoint(4, 6))
        img.unlockFocus()
        return img
    except Exception:
        return None


# ── Window controller ───────────────────────────────────────────────────────

class SlapAlert(NSObject):

    def initWithEvent_(self, event):
        self = objc.super(SlapAlert, self).init()
        if self is None:
            return None
        self.event      = event
        self._join_url  = event.get('join_url') or event.get('url')
        self._pulse_idx = 0
        self._window    = None
        self._timer     = None

        # Resolve flash color from config → pulse shades + readable text colors
        color_name = load_config().get('flash_color', DEFAULT_FLASH_COLOR)
        self._pulse_colors, base = pulse_colors_for(color_name)
        self._text_primary, self._text_accent = text_colors_for(base)
        return self

    def applicationDidFinishLaunching_(self, _note):
        self._build_window()

        # Pulse timer
        self._timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.65, self, 'pulse:', None, True)

        # Delayed activation — give the run-loop one tick to settle, then
        # forcefully steal focus which switches the user away from any space
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.05, self, 'activate:', None, False)

        play_sound()

    def activate_(self, _timer):
        """Force-activate our app, pulling the user away from any fullscreen space."""
        app = NSApplication.sharedApplication()
        # Try both activation APIs (the second works better on macOS 14+)
        app.activateIgnoringOtherApps_(True)
        try:
            NSRunningApplication.currentApplication().activateWithOptions_(2)
        except Exception:
            pass
        self._window.orderFrontRegardless()

    # ── Build UI ────────────────────────────────────────────────────────────

    def _build_window(self):
        screen = NSScreen.mainScreen()
        frame  = screen.frame()
        W = frame.size.width
        H = frame.size.height
        cx = W / 2
        cy = H / 2

        win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            frame,
            0,                       # NSWindowStyleMaskBorderless
            NSBackingStoreBuffered,
            False,
        )
        win.setBackgroundColor_(self._pulse_colors[0])
        win.setLevel_(1000)          # NSScreenSaverWindowLevel
        # CanJoinAllSpaces → window lives on every regular space
        win.setCollectionBehavior_(NSWindowCollectionBehaviorCanJoinAllSpaces)
        win.setCanHide_(False)
        win.setDelegate_(self)
        self._window = win

        cv    = win.contentView()
        lw    = W * 0.82
        lx    = (W - lw) / 2
        primary = self._text_primary
        accent  = self._text_accent

        start_str = datetime.fromtimestamp(self.event['start']).strftime('%-I:%M %p')
        emoji_str = meeting_emoji(self.event['title'])

        _lbl(cv, emoji_str,             90, False, primary, lx, cy + 175, lw, 110)
        _lbl(cv, '🔔   MEETING TIME',  14, False, accent,  lx, cy + 135, lw,  30)
        _lbl(cv, self.event['title'],   50, True,  primary, lx, cy +  22, lw, 110)
        _lbl(cv, start_str,             22, False, accent,  lx, cy -  16, lw,  40)

        bw, bh = 260, 52
        _btn(cv, '✓   Got it — Dismiss',
             cx - bw/2, cy - 108, bw, bh, self, 'dismiss:')

        sx = cx - 158
        for m in [2, 5, 10]:
            b = _btn(cv, f'⏱  {m} min', sx, cy - 175, 96, 40, self, 'snooze:')
            b.setTag_(m)
            sx += 107

        if self._join_url:
            _btn(cv, '🔗   Join Meeting',
                 cx - 140, cy - 248, 280, 52, self, 'joinMeeting:')

    # ── Pulse ───────────────────────────────────────────────────────────────

    def pulse_(self, _timer):
        self._pulse_idx = (self._pulse_idx + 1) % len(self._pulse_colors)
        self._window.setBackgroundColor_(self._pulse_colors[self._pulse_idx])
        self._window.orderFrontRegardless()

    # ── Window delegate ─────────────────────────────────────────────────────

    def windowShouldClose_(self, _sender):
        return False

    # ── Button actions ──────────────────────────────────────────────────────

    def dismiss_(self, _sender):
        self._quit()

    def snooze_(self, sender):
        mins = int(sender.tag())
        cfg  = load_config()
        uid  = self.event['uid']
        cfg.setdefault('snoozed',   {})[uid] = time.time() + mins * 60
        cfg.setdefault('dismissed', {}).pop(uid, None)
        save_config(cfg)
        self._quit()

    def joinMeeting_(self, _sender):
        if self._join_url:
            subprocess.run(['open', self._join_url])
        self._quit()

    def _quit(self):
        stop_sound()
        if self._timer:
            self._timer.invalidate()
        NSApplication.sharedApplication().terminate_(None)


# ── Layout helpers ──────────────────────────────────────────────────────────

def _lbl(parent, text, font_size, bold, color, x, y, w, h):
    tf = NSTextField.alloc().initWithFrame_(NSMakeRect(x, y, w, h))
    tf.setStringValue_(text)
    tf.setBezeled_(False)
    tf.setDrawsBackground_(False)
    tf.setEditable_(False)
    tf.setSelectable_(False)
    tf.setAlignment_(2)
    tf.setFont_(NSFont.boldSystemFontOfSize_(font_size) if bold
                else NSFont.systemFontOfSize_(font_size))
    tf.setTextColor_(color)
    tf.setLineBreakMode_(4)
    parent.addSubview_(tf)
    return tf

def _btn(parent, title, x, y, w, h, target, action):
    b = NSButton.alloc().initWithFrame_(NSMakeRect(x, y, w, h))
    b.setTitle_(title)
    b.setBezelStyle_(4)
    b.setTarget_(target)
    b.setAction_(action)
    parent.addSubview_(b)
    return b


# ── Entry point ─────────────────────────────────────────────────────────────

def run_alert(event):
    """Show the fullscreen slap for one meeting event and run until dismissed.

    Fullscreen AppKit window — covers everything on regular desktops and tries
    to pull the user away from fullscreen app spaces via activation. (The
    notification banner is fired by slap.py before this process is spawned.)
    """
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(0)

    icon = emoji_to_nsimage('👋')
    if icon:
        app.setApplicationIconImage_(icon)

    ctrl = SlapAlert.alloc().initWithEvent_(event)
    app.setDelegate_(ctrl)
    app.run()


def event_from_argv(argv):
    """Pull the event JSON out of argv — it's the last arg that parses as JSON,
    so a leading marker token (used to identify the process) is ignored."""
    for a in reversed(argv[1:]):
        try:
            return json.loads(a)
        except Exception:
            continue
    return None


if __name__ == '__main__':
    ev = event_from_argv(sys.argv)
    if ev is None:
        print("Usage: alert_window.py [marker] '<event_json>'", file=sys.stderr)
        sys.exit(1)
    run_alert(ev)
