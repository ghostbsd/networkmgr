#!/usr/local/bin/python3
"""
auto-switch - is used to automatically switch the default interface go down.
"""

from fnmatch import fnmatchcase
import ipaddress
import os
import sys
import re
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

    Only a lease whose fixed-address is the address the interface holds
    right now is trusted, so a stale lease never installs a wrong route.
    """
    try:
        with open(f'/var/db/dhclient.leases.{iface}', 'r',
                  encoding='utf-8', errors='replace') as fh:
            text = fh.read()
    except OSError:
        return None
    router = None
    for block in re.findall(r'lease\s*\{(.*?)\}', text, re.S):
        address = re.search(r'fixed-address\s+([0-9.]+)\s*;', block)
        routers = re.search(r'option\s+routers\s+([0-9., ]+)\s*;', block)
        if not address or not routers or address.group(1) != current_ip:
            continue
        candidate = routers.group(1).split(',')[0].strip()
        try:
            ipaddress.IPv4Address(candidate)
        except ValueError:
            continue
        router = candidate  # the last matching block is the newest
    return router


def _switch_default_route(iface, ifconfig_text):
    """Point the default route at iface's DHCP router without restarting dhclient.

    Restarting dhclient renegotiates the lease, which leaves the machine
    without a default route for several seconds. The lease iface already
    holds names the router, so the route can be installed immediately.

    Returns:
        bool: True when the default route now goes through iface.
    """
    inet = re.search(r'inet\s+([0-9.]+)', ifconfig_text)
    if not inet:
        return False
    router = _lease_router(iface, inet.group(1))
    if router is None:
        return False
    for verb in ('add', 'change'):
        if run(['route', '-n', verb, 'default', router],
               stdout=DEVNULL, stderr=DEVNULL, check=False).returncode == 0:
            return True
    return False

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
        for current_nic in nic_list:
            output = run(
                ['ifconfig', current_nic],
                stdout=PIPE,
                universal_newlines=True,
                check=False
            )
            nic_ifconfig = output.stdout
            status_types = [
                'active',
                'associated',
            ]
            found_status = re.search(f"status: ({'|'.join(status_types)})", nic_ifconfig)
            found_inet = re.search(r"inet(\s|6)", nic_ifconfig)
            if found_status and found_inet:
                if not _switch_default_route(current_nic, nic_ifconfig):
                    run(['service', 'dhclient', 'restart', current_nic], check=False)
                break
    else:
        run(['service', 'routing', 'restart'], check=False)
