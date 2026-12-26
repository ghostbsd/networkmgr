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
import hashlib
import os
import socket
import subprocess
import tempfile
import threading
import time

from NetworkMgr.session import session_name

_SYSTEM_RUN_DIR = '/var/run'
_SHOW_NETWORKS_REQUEST = b'show-networks\n'
# Sent back once the window has been scheduled, so the launcher only
# reports success for a request the tray really took.
_SHOW_NETWORKS_ACK = b'ok\n'
# Longest Unix socket path that fits sockaddr_un.sun_path with its NUL:
# 104 bytes on FreeBSD, 108 on Linux. Kept below both.
_SOCKET_PATH_MAX = 100

# The listening socket, created right after the lock is taken so requests
# that arrive before GTK starts wait in its backlog instead of failing.
_request_socket = None


class InstanceLockError(Exception):
    """The instance lock could not be created, so uniqueness cannot be ensured."""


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
    """Return the request socket path that belongs to pid_file_path().

    Normally the pid file name with .sock. A long user or display name, or
    a long XDG_RUNTIME_DIR, can push that past what a Unix socket address
    holds. Then a short name made from a hash of the session (and uid) is
    used, in the same directory if it fits there, else in the system
    temporary directory. The tray and later launches compute the same path.
    """
    pid_path = pid_file_path()
    path = pid_path[:-len('.pid')] + '.sock'
    if len(os.fsencode(path)) <= _SOCKET_PATH_MAX:
        return path
    tag = f'{os.geteuid()}-{session_name()}'
    short = f'networkmgr-{hashlib.sha256(tag.encode("utf-8")).hexdigest()[:16]}.sock'
    path = os.path.join(os.path.dirname(pid_path), short)
    if len(os.fsencode(path)) <= _SOCKET_PATH_MAX:
        return path
    return os.path.join(tempfile.gettempdir(), short)


def _open_pid_file(path):
    return os.open(
        path,
        os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0),
        0o644,
    )


def _create_request_socket():
    """Listen for requests from later launches. Only the lock holder calls this.

    Raises:
        InstanceLockError: the socket could not be created. A tray without
            it would hold the lock while no later launch can reach it, so
            `networkmgr --show-networks` could never open the window.
    """
    global _request_socket  # pylint: disable=global-statement
    path = socket_path()
    if len(os.fsencode(path)) > _SOCKET_PATH_MAX:
        raise InstanceLockError(f'socket path too long: {path}')
    # We hold the lock, so a socket file left here belongs to a tray that
    # is gone.
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as err:
        raise InstanceLockError(
            f'cannot remove old socket {path}: {err.strerror or err}'
        ) from err
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        old_umask = os.umask(0o177)
        try:
            sock.bind(path)
        finally:
            os.umask(old_umask)
        sock.listen(8)
    except OSError as err:
        sock.close()
        raise InstanceLockError(
            f'cannot listen on {path}: {err.strerror or err}'
        ) from err
    _request_socket = sock


def acquire_instance_lock():
    """Become the single tray instance for this session.

    Returns:
        int or None: the locked pid file descriptor, which must stay open
            for the life of the process, or None when another tray already
            holds it.

    Raises:
        InstanceLockError: the pid file could not be created, opened or
            written, or the request socket could not be created. Starting
            anyway would allow duplicate trays, or a tray later launches
            cannot reach, so the caller must not start one.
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
    try:
        _create_request_socket()
    except InstanceLockError:
        # Give the lock back: this process will not run as the tray.
        os.close(fd)
        raise
    return fd


def release_instance_lock(fd):
    """Give up the lock taken by acquire_instance_lock() without running.

    Closes and removes the request socket, then releases the lock, so the
    next launch can become the tray.
    """
    global _request_socket  # pylint: disable=global-statement
    if _request_socket is not None:
        try:
            _request_socket.close()
        except OSError:
            pass
        _request_socket = None
        try:
            os.unlink(socket_path())
        except OSError:
            pass
    try:
        os.close(fd)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Trays from releases before the instance lock. They hold no lock, so they
# can only be found by looking at the process list.

_PS_TIMEOUT = 5


def _is_networkmgr_tray_cmd(cmd):
    """Return True if a command line runs the networkmgr tray script."""
    if not cmd or 'networkmgr_configuration' in cmd:
        return False
    words = cmd.split()
    idx = 0
    while idx < len(words):
        word = os.path.basename(words[idx])
        if word in ('sudo', 'env') or word.startswith('python'):
            idx += 1
            while idx < len(words) and words[idx].startswith('-'):
                idx += 1
        else:
            break
    if idx >= len(words) or os.path.basename(words[idx]) != 'networkmgr':
        return False
    # A launcher asking for the window is not a tray (no old release had
    # this option, so a legacy tray never carries it).
    return not any(w in ('-s', '--show-networks') for w in words[idx + 1:])


def _process_env(pid):
    """Return a process's environment (procstat on FreeBSD, /proc on Linux)."""
    env = {}
    proc_env = f'/proc/{pid}/environ'
    if os.path.isfile(proc_env):
        try:
            with open(proc_env, 'rb') as handle:
                raw = handle.read()
            for entry in raw.split(b'\0'):
                if b'=' in entry:
                    key, value = entry.decode('utf-8', errors='replace').split('=', 1)
                    env[key] = value
            return env
        except OSError:
            pass
    try:
        res = subprocess.run(
            ['/usr/bin/procstat', '-e', str(pid)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, check=False, timeout=_PS_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return env
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) >= 3 and '=' in parts[2]:
                key, value = parts[2].split('=', 1)
                env[key] = value
    return env


def legacy_tray_pid():
    """Return the pid of an older-release tray running for this session.

    Only processes started before this one count, and this process's own
    ancestors (the sudo that launched it) never do. A tray of this release
    holds the instance lock and is found through it instead.

    Informational only, like running_instance_pid(): never signal the pid.

    Returns:
        int or None: the old tray's pid, or None when there is none or the
            process list cannot be read.
    """
    try:
        res = subprocess.run(
            ['/bin/ps', '-ax', '-o', 'pid=', '-o', 'ppid=', '-o', 'etimes=',
             '-o', 'user=', '-o', 'command='],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, check=False, timeout=_PS_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    procs = {}
    for line in res.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) == 5 and parts[0].isdigit() and parts[1].isdigit():
            procs[int(parts[0])] = (
                int(parts[1]),
                int(parts[2]) if parts[2].isdigit() else 0,
                parts[3],
                parts[4],
            )
    own = os.getpid()
    ancestors = set()
    pid = own
    while pid in procs and pid not in ancestors and pid > 1:
        ancestors.add(pid)
        pid = procs[pid][0]
    own_age = procs.get(own, (0, 0, '', ''))[1]
    user = _session_user_name()
    display = (os.environ.get('DISPLAY') or '').strip()
    found = []
    for pid, (_ppid, age, proc_user, cmd) in sorted(procs.items()):
        if pid in ancestors or age <= own_age or not _is_networkmgr_tray_cmd(cmd):
            continue
        env = _process_env(pid)
        if env:
            proc_display = (env.get('DISPLAY') or '').strip()
            if display and proc_display and proc_display != display:
                continue
            proc_name = (env.get('SUDO_USER') or env.get('USER')
                         or env.get('LOGNAME') or '').strip()
            if user and proc_name and proc_name != user:
                continue
        elif user and proc_user not in (user, 'root'):
            continue
        found.append((os.path.basename(cmd.split()[0]) == 'sudo', pid))
    # The tray itself rather than the sudo that started it, when both show.
    return min(found)[1] if found else None


def _session_user_name():
    return (os.environ.get('SUDO_USER') or os.environ.get('USER')
            or os.environ.get('LOGNAME') or '').strip()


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
                # Success only once the tray says it scheduled the window:
                # a tray exiting after accept() closes without answering.
                reply = sock.recv(16)
            if reply == _SHOW_NETWORKS_ACK:
                return True
        except (FileNotFoundError, ConnectionRefusedError,
                ConnectionResetError, BrokenPipeError, socket.timeout):
            pass
        except OSError:
            return False
        # No answer: the tray is starting up or going away. Try again while
        # one holds the lock (showing the window twice only raises it).
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def serve_requests(on_show_networks):
    """Handle requests from later launches on a background thread.

    Args:
        on_show_networks (callable): called on the serving thread for each
            show-networks request; it must hand off to the GTK thread
            itself (GLib.idle_add). The launcher is answered after it
            returns, so the request counts as taken only once scheduled.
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
                if data != _SHOW_NETWORKS_REQUEST:
                    continue
                on_show_networks()
                try:
                    conn.sendall(_SHOW_NETWORKS_ACK)
                except OSError:
                    pass

    threading.Thread(target=_serve, daemon=True).start()
