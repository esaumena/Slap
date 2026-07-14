"""
Build a standalone Slap.app that bundles Python + all libraries, so a new
person can just drag it to Applications and open it — no Terminal, no pip.

Build:   python3 setup_app.py py2app
Output:  dist/Slap.app
"""

import re
from pathlib import Path
from setuptools import setup

APP = ['slap.py']

# Single source of truth for the version: the __version__ string in slap.py.
# Parse it (don't import slap.py — that would pull in AppKit at build time).
_src = Path(__file__).with_name('slap.py').read_text()
VERSION = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', _src, re.M).group(1)

# alert_window.py is re-entered as a module by the bundled binary (slap.py
# --alert), so it must be included even though it isn't imported at top level.
OPTIONS = {
    'argv_emulation': False,          # we parse sys.argv ourselves (--alert)
    'includes': [
        'alert_window',
        'rumps',
        'dateutil', 'dateutil.rrule',
        'objc', 'PyObjCTools.AppHelper',
        'AppKit', 'Foundation', 'CoreFoundation', 'SystemConfiguration',
    ],
    'packages': ['dateutil'],
    'plist': {
        'CFBundleName': 'Slap',
        'CFBundleDisplayName': 'Slap',
        'CFBundleIdentifier': 'com.slap',
        'CFBundleShortVersionString': VERSION,
        'CFBundleVersion': VERSION,
        'LSUIElement': True,          # menu-bar app: no Dock icon, no app menu
        'LSMinimumSystemVersion': '12.0',
        'NSHighResolutionCapable': True,
        'NSHumanReadableCopyright': 'Slap',
    },
}

setup(
    name='Slap',
    app=APP,
    options={'py2app': OPTIONS},
    setup_requires=['py2app'],
)
