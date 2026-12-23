#!/usr/bin/env python

"""Single-instance handling for the NetworkMgr tray.

Only one tray may run per user and display. The running tray holds an
exclusive ``flock`` on a per-session pid file and listens on a Unix socket
next to it. A second launch finds the lock taken and, rather than starting
a duplicate tray icon, connects to that socket to ask the running tray to
open its Wi-Fi Networks window.

A socket is used instead of a signal on purpose: a pid read from the pid
file can be reused by an unrelated process if the tray exits in between,
and a signal would then reach that process. A connection can only reach
the tray that is listening; if it has exited, the connection just fails.
"""

import fcntl
import os
import re
import socket
import tempfile
import threading
import time

_SYSTEM_RUN_DIR = '/var/run'
_SAFE_CHARS = re.compile(r'[^A-Za-z0-9_.-]')
_SHOW_NETWORKS_REQUEST = b'show-networks\n'

# The listening socket, created right after the lock is taken so requests
# that arrive before GTK starts wait in its backlog instead of failing.
_request_socket = None


class InstanceLockError(Exception):
    """The instance lock could not be created, so uniqueness cannot be ensured."""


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
    """Return a file-name-safe ``<user>-<display>`` tag for this session.

    Shared by everything that must be separate per tray instance: the pid
    file and request socket here, and the tray's rendered VPN icons.
    """
    return _SAFE_CHARS.sub('_', f'{_session_user()}-{_session_display()}')


def pid_file_path():
    """Return the pid file path for the current user and display.

    Root (the normal case: the tray is started through sudo) uses
    /var/run, which only root can write to. A non-root development run
    falls back to XDG_RUNTIME_DIR or the system temporary directory.
    """
    name = session_name()
    if os.geteuid() == 0 and os.access(_SYSTEM_RUN_DIR, os.W_OK):
        run_dir = _SYSTEM_RUN_DIR
    else:
        run_dir = os.environ.get('XDG_RUNTIME_DIR') or tempfile.gettempdir()
    return os.path.join(run_dir, f'networkmgr-{name}.pid')


def socket_path():
    """Return the request socket path that belongs to pid_file_path()."""
    return pid_file_path()[:-len('.pid')] + '.sock'


def _open_pid_file(path):
    return os.open(
        path,
        os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0),
        0o644,
    )


def _create_request_socket():
    """Listen for requests from later launches. Only the lock holder calls this."""
    global _request_socket  # pylint: disable=global-statement
    path = socket_path()
    # We hold the lock, so a socket file left here belongs to a tray that
    # is gone.
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        return
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        old_umask = os.umask(0o177)
        try:
            sock.bind(path)
        finally:
            os.umask(old_umask)
        sock.listen(8)
    except OSError:
        # No request socket (path too long, read-only directory): the tray
        # still runs, later launches just cannot reach it.
        sock.close()
        return
    _request_socket = sock


def acquire_instance_lock():
    """Become the single tray instance for this session.

    Returns:
        int or None: the locked pid file descriptor, which must stay open
            for the life of the process, or None when another tray already
            holds it.

    Raises:
        InstanceLockError: the pid file could not be created, opened or
            written. Starting anyway would allow duplicate trays, so the
            caller must not start one.
    """
    path = pid_file_path()
    try:
        fd = _open_pid_file(path)
    except OSError as err:
        raise InstanceLockError(f'cannot open {path}: {err.strerror or err}') from err
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError as err:
        os.close(fd)
        raise InstanceLockError(f'cannot lock {path}: {err.strerror or err}') from err
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f'{os.getpid()}\n'.encode('ascii'))
    except OSError as err:
        os.close(fd)
        raise InstanceLockError(f'cannot write {path}: {err.strerror or err}') from err
    _create_request_socket()
    return fd


def _lock_is_held():
    """Return True while some tray holds the instance lock."""
    try:
        fd = os.open(pid_file_path(), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    except OSError:
        return False
    try:
        # A shared lock succeeds only when nobody holds the exclusive one.
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def running_instance_pid(wait=2.0):
    """Return the pid of the tray running for this session, if any.

    Informational only (is a tray running?); never use the result to signal
    the process, since the pid can be reused once the tray exits.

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


def ask_running_instance_to_show_networks(wait=2.0):
    """Ask the running tray to open its Wi-Fi Networks window.

    Args:
        wait (float): seconds to keep trying while a tray holds the lock
            but has not created its socket yet (it is starting up).

    Returns:
        bool: True when a running tray accepted the request.
    """
    deadline = time.monotonic() + wait
    while True:
        if not _lock_is_held():
            return False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(2)
                sock.connect(socket_path())
                sock.sendall(_SHOW_NETWORKS_REQUEST)
            return True
        except (FileNotFoundError, ConnectionRefusedError):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        except OSError:
            return False


def serve_requests(on_show_networks):
    """Handle requests from later launches on a background thread.

    Args:
        on_show_networks (callable): called on the serving thread for each
            show-networks request; it must hand off to the GTK thread
            itself (GLib.idle_add).
    """
    sock = _request_socket
    if sock is None:
        return

    def _serve():
        while True:
            try:
                conn, _addr = sock.accept()
            except OSError:
                time.sleep(0.5)
                continue
            with conn:
                try:
                    conn.settimeout(1)
                    data = conn.recv(64)
                except OSError:
                    continue
            if data == _SHOW_NETWORKS_REQUEST:
                on_show_networks()

    threading.Thread(target=_serve, daemon=True).start()
