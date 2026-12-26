#!/usr/local/bin/python3
"""
auto-switch - is used to automatically switch the default interface go down.
"""

from fnmatch import fnmatchcase
import fcntl
import ipaddress
import os
import sys
import re
import time
from subprocess import run, PIPE, DEVNULL


def _unmanaged_patterns():
    """Load interface exclusion patterns from rc.conf and /usr/local/etc/networkmgr/unmanaged."""
    patterns = []
    res = run(
        ['sysrc', '-n', 'networkmgr_ignore_interfaces'],
        stdout=PIPE, stderr=PIPE, universal_newlines=True, check=False,
    )
    if res.returncode == 0 and res.stdout.strip():
        patterns.extend(t for t in re.split(r'[\s,]+', res.stdout.strip()) if t)
    unmanaged_file = '/usr/local/etc/networkmgr/unmanaged'
    if os.path.isfile(unmanaged_file):
        try:
            with open(unmanaged_file, 'r', encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    entry = line.split('#', 1)[0].strip()
                    if entry:
                        patterns.append(entry)
        except OSError:
            pass
    return patterns


def _is_unmanaged(iface, patterns):
    return any(fnmatchcase(iface, pat) for pat in patterns)


def _lease_router(iface, current_ip):
    """Return the router from iface's current dhclient lease, or None.

    Only the newest lease for the address the interface holds right now
    is used: dhclient appends leases, so the last matching block is the
    current one. If that lease names no valid router the answer is None,
    never a router from an older lease, so a stale gateway is never
    installed.
    """
    try:
        with open(f'/var/db/dhclient.leases.{iface}', 'r',
                  encoding='utf-8', errors='replace') as fh:
            text = fh.read()
    except OSError:
        return None
    newest = None
    for block in re.findall(r'lease\s*\{(.*?)\}', text, re.S):
        address = re.search(r'fixed-address\s+([0-9.]+)\s*;', block)
        if address and address.group(1) == current_ip:
            newest = block
    if newest is None:
        return None
    routers = re.search(r'option\s+routers\s+([0-9., ]+)\s*;', newest)
    if not routers:
        return None
    candidate = routers.group(1).split(',')[0].strip()
    try:
        ipaddress.IPv4Address(candidate)
    except ValueError:
        return None
    return candidate


# Serializes failover: devd can run one handler per interface at the same
# time (both links dropping, a flapping cable), and they must not change
# the default route concurrently.
_FAILOVER_LOCK = '/var/run/networkmgr-auto-switch.lock'
# A handler waits at most this long for another one; past that it goes on
# without the lock rather than leave the machine without a default route.
_FAILOVER_LOCK_WAIT = 30


def _failover_lock():
    """Take the failover lock; return its fd (keep it open) or None."""
    try:
        fd = os.open(
            _FAILOVER_LOCK,
            os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
            | getattr(os, 'O_CLOEXEC', 0),
            0o600,
        )
    except OSError:
        return None
    deadline = time.monotonic() + _FAILOVER_LOCK_WAIT
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.1)
        except OSError:
            os.close(fd)
            return None


def _ifconfig(iface):
    return run(['/sbin/ifconfig', iface], stdout=PIPE, stderr=DEVNULL,
               universal_newlines=True, check=False).stdout


def _is_usable(ifconfig_text, ipv4=False):
    """True when the link is up (active/associated) with an address."""
    if not re.search(r'status: (active|associated)', ifconfig_text):
        return False
    return bool(re.search(r'inet\s' if ipv4 else r'inet(\s|6)', ifconfig_text))


def _default_route_iface():
    """Return the interface of the current IPv4 default route, or None."""
    res = run(['/sbin/route', '-n', 'get', 'default'], stdout=PIPE,
              stderr=DEVNULL, universal_newlines=True, check=False)
    if res.returncode != 0:
        return None
    found = re.search(r'^\s*interface:\s*(\S+)', res.stdout, re.M)
    return found.group(1) if found else None


def _switch_default_route(iface, ifconfig_text):
    """Point the default route at iface's DHCP router without restarting dhclient.

    Restarting dhclient renegotiates the lease, which leaves the machine
    without a default route for several seconds. The lease iface already
    holds names the router, so the route can be installed immediately.

    Called with the failover lock held. `route` succeeding is not taken as
    proof: the interface can drop between the check and the change, so
    the result is verified afterwards.

    Returns:
        bool: True when the default route now goes through iface and iface
            is still up.
    """
    inet = re.search(r'inet\s+([0-9.]+)', ifconfig_text)
    if not inet:
        return False
    router = _lease_router(iface, inet.group(1))
    if router is None:
        return False
    for verb in ('add', 'change'):
        if run(['/sbin/route', '-n', verb, 'default', router],
               stdout=DEVNULL, stderr=DEVNULL, check=False).returncode == 0:
            break
    else:
        return False
    return (_default_route_iface() == iface
            and _is_usable(_ifconfig(iface), ipv4=True))


args = sys.argv
if len(args) != 2:
    sys.exit()
nic = args[1]

NOT_NICS_REGEX = r"(enc|lo|fwe|fwip|tap|plip|pfsync|pflog|ipfw|tun|sl|faith|" \
                    r"ppp|bridge|wg)[0-9]|vm-[a-z]"

# The default route lines, picked out here rather than through a shell pipe.
DEFAULT_NIC = "\n".join(
    line for line in run(
        ['netstat', '-rn'],
        stdout=PIPE,
        universal_newlines=True,
        check=False
    ).stdout.splitlines()
    if 'default' in line
)

nics = run(
    ['ifconfig', '-l', 'ether'],
    stdout=PIPE,
    universal_newlines=True,
    check=False
)

unmanaged = _unmanaged_patterns()
nics_left_over = nics.stdout.replace(nic, '').strip()
nic_list = [
    n for n in sorted(re.sub(NOT_NICS_REGEX, '', nics_left_over).strip().split())
    if not _is_unmanaged(n, unmanaged)
]

# Stop the script if the nic is not valid, unmanaged, or not in the default route.
if re.search(NOT_NICS_REGEX, nic) or _is_unmanaged(nic, unmanaged):
    sys.exit(0)
elif nic not in DEFAULT_NIC:
    sys.exit(0)
elif not nic_list:
    sys.exit(0)

nic_ifconfig = run(
    ['ifconfig', nic],
    stdout=PIPE,
    universal_newlines=True,
    check=False
).stdout

dhcp = run(
    ['sysrc', '-n', f'ifconfig_{nic}'],
    stdout=PIPE,
    universal_newlines=True,
    check=False
).stdout

active_status = (
    'status: active' in nic_ifconfig,
    'status: associated' in nic_ifconfig
)

# Stop the interface if it's not active or associated.
# This removes the interface from the default route.
# Restarting routing adds a nic if there is another one that is active
# or associated.
if not any(active_status):
    run(['service', 'netif', 'stop', nic], check=False)
    # Create a marker file for link-up.py to detect runtime state change vs boot.
    # /var/run: root-only, and cleanvar empties it at every boot.
    with open(f'/var/run/link-down-{nic}', 'w', encoding='utf-8') as f:
        f.write('down')
    if dhcp.strip() == 'DHCP':
        lock_fd = _failover_lock()  # noqa: F841  held until the script exits
        current = _default_route_iface()
        if current and current != nic and _is_usable(_ifconfig(current)):
            # Another handler already moved the default route to a working
            # interface: changing it again could undo a newer choice.
            sys.exit(0)
        for current_nic in nic_list:
            # Read fresh: an earlier handler may have changed things while
            # this one waited for the lock.
            nic_ifconfig = _ifconfig(current_nic)
            if not _is_usable(nic_ifconfig):
                continue
            if not _switch_default_route(current_nic, nic_ifconfig):
                run(['service', 'dhclient', 'restart', current_nic], check=False)
            break
    else:
        run(['service', 'routing', 'restart'], check=False)
