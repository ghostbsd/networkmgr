#!/usr/bin/env python

"""Name of the desktop session a NetworkMgr tray belongs to.

The tray normally runs as root through sudo, so several users or displays
can each have their own tray. Files that must stay separate per tray (the
instance lock and request socket, the rendered VPN icons) are named after
this session tag.
"""

import os
import re

_SAFE_CHARS = re.compile(r'[^A-Za-z0-9_.-]')


def _session_user():
    """Return the desktop user, even when running under sudo."""
    return (
        os.environ.get('SUDO_USER')
        or os.environ.get('USER')
        or os.environ.get('LOGNAME')
        or str(os.getuid())
    ).strip()


def _session_display():
    """Return the X11 or Wayland display this process draws on."""
    return (
        os.environ.get('DISPLAY')
        or os.environ.get('WAYLAND_DISPLAY')
        or 'nodisplay'
    ).strip()


def session_name():
    """Return a file-name-safe ``<user>-<display>`` tag for this session."""
    return _SAFE_CHARS.sub('_', f'{_session_user()}-{_session_display()}')
