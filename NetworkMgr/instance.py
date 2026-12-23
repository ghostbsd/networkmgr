#!/usr/bin/env python

"""Single-instance handling for the NetworkMgr tray.

Only one tray may run per user and display. The running tray holds an
exclusive ``flock`` on a per-session pid file. A second launch finds the
lock taken and, rather than starting a duplicate tray icon, asks the
running one to open its Wi-Fi Networks window by sending it ``SIGUSR1``.

This is what lets the "NetworkMgr" entry under Applications -> Internet
both start the tray when it is not running and bring up the network list
of the tray that already is.
"""

import fcntl
import os
import re
import signal
import tempfile
import time

SHOW_NETWORKS_SIGNAL = signal.SIGUSR1

_SYSTEM_RUN_DIR = '/var/run'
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


_early_request = False


def _early_handler(_signum, _frame):
    global _early_request
    _early_request = True


def install_early_signal_handler():
    """Catch a show-networks request that arrives before GTK is running.

    The default action of SIGUSR1 is to terminate the process, so this must
    be installed before the instance lock is taken: from that moment other
    launches may signal this process. The tray later replaces it with a
    GLib handler and asks early_request_received() what it missed.
    """
    signal.signal(SHOW_NETWORKS_SIGNAL, _early_handler)


def early_request_received():
    """Return True if a show-networks request arrived before GTK started."""
    return _early_request


def pid_file_path():
    """Return the pid file path for the current user and display.

    Root (the normal case: the tray is started through sudo) uses
    /var/run, which only root can write to. A non-root development run
    falls back to XDG_RUNTIME_DIR or the system temporary directory.
    """
    name = _SAFE_CHARS.sub('_', f'{_session_user()}-{_session_display()}')
    if os.geteuid() == 0 and os.access(_SYSTEM_RUN_DIR, os.W_OK):
        run_dir = _SYSTEM_RUN_DIR
    else:
        run_dir = os.environ.get('XDG_RUNTIME_DIR') or tempfile.gettempdir()
    return os.path.join(run_dir, f'networkmgr-{name}.pid')


def _open_pid_file(path):
    return os.open(
        path,
        os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0),
        0o644,
    )


def acquire_instance_lock():
    """Become the single tray instance for this session.

    Returns:
        int or None: the locked pid file descriptor, which must stay open
            for the life of the process, or None when another tray already
            holds the lock.
    """
    try:
        fd = _open_pid_file(pid_file_path())
    except OSError:
        # Cannot create the lock (read-only filesystem, odd permissions):
        # do not stop the tray from starting over it.
        return -1
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, f'{os.getpid()}\n'.encode('ascii'))
    return fd


def running_instance_pid(wait=2.0):
    """Return the pid of the tray running for this session, if any.

    Args:
        wait (float): seconds to wait for a tray that holds the lock but
            has not written its pid yet.

    Returns:
        int or None: the running tray's pid, or None when none is running.
    """
    try:
        fd = os.open(pid_file_path(), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    except OSError:
        return None
    try:
        try:
            # A shared lock succeeds only when nobody holds the exclusive one.
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            pass
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return None
        deadline = time.monotonic() + wait
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            data = os.read(fd, 32).decode('ascii', errors='ignore').strip()
            if data.isdigit() and int(data) > 1:
                return int(data)
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)
    finally:
        os.close(fd)


def ask_running_instance_to_show_networks():
    """Ask the running tray to open its Wi-Fi Networks window.

    Returns:
        bool: True when a running tray was found and signalled.
    """
    pid = running_instance_pid()
    if pid is None:
        return False
    try:
        os.kill(pid, SHOW_NETWORKS_SIGNAL)
    except OSError:
        return False
    return True
