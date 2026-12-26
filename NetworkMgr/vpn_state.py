#!/usr/bin/env python

"""One cheap answer to "is any VPN up?" for the tray icon.

The per-protocol dictionaries (wg_dictionary, openvpn_dictionary,
ipsec_dictionary) parse every profile and are built when the menu opens.
The icon only needs a yes or no on every refresh tick, so this asks each
protocol the cheapest question it can and stops at the first yes.

Every probe is bounded: a hung command or daemon can delay one refresh by
a few seconds, never stall it. When a probe times out or fails and no VPN
was found the answer is "unknown" (None), and the tray keeps what it
showed before: a failed probe is no proof that the VPN went down.
"""

import os
import re
import time
from ipaddress import ip_address
from subprocess import DEVNULL, PIPE, TimeoutExpired, run

from NetworkMgr.ipsec_api import (
    IPsecStatusUnknown, ipsec_configs, ipsec_is_connected, parse_ipsec_config,
)
from NetworkMgr.logger import log_debug
from NetworkMgr.openvpn_api import (
    OPENVPN_CONFIG_PATH, OPENVPN_PID_DIR, OpenVPNStatusUnknown, openvpn_status,
    run_pgrep,
)

# Per command run here. The status helpers in openvpn_api / ipsec_api have
# their own bound of the same order.
PROBE_TIMEOUT = 3
# For the whole check, so many profiles cannot add up to a long stall.
TOTAL_BUDGET = 6


class _Undetermined(Exception):
    """A probe timed out or ran out of budget: no answer this refresh."""


# Every command below is a literal argument list with an absolute path:
# this runs as root on every refresh, so nothing is resolved through PATH
# or built from variables.
def _probe_kwargs(deadline):
    """run() options for one probe: PROBE_TIMEOUT, cut to the time left."""
    return {
        'stdout': PIPE, 'stderr': DEVNULL, 'text': True, 'check': False,
        'timeout': max(0.01, min(PROBE_TIMEOUT, deadline - time.monotonic())),
    }


def _is_executable(path):
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _wg_show_interfaces(deadline):
    """Run `wg show interfaces` from ports, else base; None if not installed."""
    try:
        if _is_executable('/usr/local/bin/wg'):
            return run(['/usr/local/bin/wg', 'show', 'interfaces'], **_probe_kwargs(deadline))
        if _is_executable('/usr/bin/wg'):
            return run(['/usr/bin/wg', 'show', 'interfaces'], **_probe_kwargs(deadline))
    except TimeoutExpired as err:
        raise _Undetermined('wg timed out') from err
    return None


def _pgrep_openvpn(deadline):
    """Run `pgrep -x openvpn`; None if pgrep is not installed."""
    try:
        return run_pgrep(['-x', 'openvpn'], **_probe_kwargs(deadline))
    except TimeoutExpired as err:
        raise _Undetermined('pgrep timed out') from err


def _check_budget(deadline):
    if time.monotonic() >= deadline:
        raise _Undetermined('VPN check ran out of time')


def _wireguard_up(deadline):
    """True when at least one WireGuard interface exists."""
    try:
        res = _wg_show_interfaces(deadline)
    except OSError as err:
        # Installed but could not be run: no answer, not "down".
        raise _Undetermined(f'wg could not run: {err}') from err
    if res is None:
        return False
    return res.returncode == 0 and bool(res.stdout.strip())


def _openvpn_up(deadline):
    """True when an OpenVPN profile reports Connected."""
    try:
        res = _pgrep_openvpn(deadline)
    except OSError as err:
        raise _Undetermined(f'pgrep could not run: {err}') from err
    if res is None:
        # No pgrep: no shortcut, check every profile below.
        pass
    elif res.returncode == 1:
        # No openvpn process at all: skip the per-profile checks.
        return False
    elif res.returncode != 0:
        # pgrep itself failed (exit 2 or 3): no answer, not "down".
        raise _Undetermined(f'pgrep exited with {res.returncode}')
    try:
        entries = os.listdir(OPENVPN_CONFIG_PATH)
    except OSError:
        return False
    for entry in entries:
        if entry.endswith(('.conf', '.ovpn')):
            _check_budget(deadline)
            try:
                status = openvpn_status(
                    os.path.splitext(entry)[0], strict=True, deadline=deadline
                )
            except OpenVPNStatusUnknown as err:
                raise _Undetermined(str(err)) from err
            if status == 'Connected':
                return True
    return False


def _ipsec_up(deadline):
    """True when an IPsec / L2TP profile is established."""
    for conf_path in ipsec_configs():
        _check_budget(deadline)
        profile_id = os.path.splitext(os.path.basename(conf_path))[0]
        try:
            if ipsec_is_connected(profile_id, strict=True, deadline=deadline):
                return True
        except IPsecStatusUnknown as err:
            raise _Undetermined(str(err)) from err
    return False


def vpn_connected():
    """Report whether any WireGuard, OpenVPN, or IPsec/L2TP VPN is up.

    Returns:
        bool or None: True as soon as one VPN is found up; False when every
            protocol answered and none is; None when no VPN was found but
            some probe timed out or failed, so the answer is unknown this
            time.
    """
    deadline = time.monotonic() + TOTAL_BUDGET
    undetermined = False
    for check in (_wireguard_up, _openvpn_up, _ipsec_up):
        try:
            _check_budget(deadline)
            if check(deadline):
                return True
        except _Undetermined as err:
            log_debug(f'[VPN] State unknown this refresh: {err}')
            undetermined = True
        except Exception as err:  # pylint: disable=broad-except
            # A broken profile must never break the icon refresh, and an
            # error is no proof the VPN is down: report "unknown" so the
            # tray keeps the padlock it showed.
            log_debug(f'[VPN] {check.__name__} failed: {err}')
            undetermined = True
    return None if undetermined else False


# ---------------------------------------------------------------------------
# VPN server addresses, so the tray can ask the kernel which physical
# interface the encrypted traffic leaves by (net_api.physical_default_card).

# OpenVPN logs the server it actually connected to, already resolved:
# "UDPv4 link remote: [AF_INET]203.0.113.7:1194",
# "Peer Connection Initiated with [AF_INET6]2001:db8::7:1194".
# The last colon separates the port.
_OPENVPN_REMOTE_RE = re.compile(
    r'(?:link remote|Connection Initiated with|connection established with)'
    r':?\s*\[AF_INET6?\]([0-9A-Fa-f.:]+):\d+'
)
# Only the end of a long log is read: the latest connection is there.
_OPENVPN_LOG_TAIL = 65536


def _ip(text):
    """Return text as a normalized IPv4 or IPv6 address, or None.

    Brackets around an IPv6 address are dropped. Never resolves names.
    """
    try:
        return str(ip_address((text or '').strip().strip('[]')))
    except ValueError:
        return None


def _wireguard_endpoints(deadline):
    """Peer endpoints of the WireGuard interfaces that are up."""
    try:
        if _is_executable('/usr/local/bin/wg'):
            res = run(['/usr/local/bin/wg', 'show', 'all', 'endpoints'],
                      **_probe_kwargs(deadline))
        elif _is_executable('/usr/bin/wg'):
            res = run(['/usr/bin/wg', 'show', 'all', 'endpoints'],
                      **_probe_kwargs(deadline))
        else:
            return []
    except (OSError, TimeoutExpired):
        return []
    found = []
    for line in res.stdout.splitlines():
        # "wg0<TAB>key<TAB>203.0.113.7:51820", "...<TAB>[2001:db8::7]:51820"
        # or "(none)".
        fields = line.split()
        if len(fields) >= 3:
            address = _ip(fields[2].rpartition(':')[0])
            if address:
                found.append(address)
    return found


def _openvpn_endpoints(deadline):
    """Servers of the connected OpenVPN profiles, from their logs."""
    found = []
    try:
        entries = os.listdir(OPENVPN_CONFIG_PATH)
    except OSError:
        return found
    for entry in entries:
        if not entry.endswith(('.conf', '.ovpn')):
            continue
        _check_budget(deadline)
        profile_id = os.path.splitext(entry)[0]
        if openvpn_status(profile_id, deadline=deadline) != 'Connected':
            continue
        try:
            with open(f'{OPENVPN_PID_DIR}/openvpn_{profile_id}.log', 'rb') as fh:
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - _OPENVPN_LOG_TAIL))
                tail = fh.read().decode('utf-8', errors='replace')
        except OSError:
            continue
        matches = _OPENVPN_REMOTE_RE.findall(tail)
        if matches:
            address = _ip(matches[-1])
            if address:
                found.append(address)
    return found


def _ipsec_endpoints(deadline):
    """Gateways of the connected IPsec / L2TP profiles, when given as IPs."""
    found = []
    for conf_path in ipsec_configs():
        _check_budget(deadline)
        profile_id = os.path.splitext(os.path.basename(conf_path))[0]
        if not ipsec_is_connected(profile_id, deadline=deadline):
            continue
        try:
            address = _ip(parse_ipsec_config(conf_path).get('gateway'))
        except (OSError, ValueError):
            continue
        if address:
            found.append(address)
    return found


def vpn_endpoints():
    """Return the IP addresses of the servers the connected VPNs talk to.

    Best effort and bounded like vpn_connected(): a profile whose server
    cannot be told (a host name in an IPsec profile, a log without the
    line) is simply left out, and the caller falls back to guessing from
    the routing table. No name is ever resolved here.

    Returns:
        list[str]: addresses, without duplicates, WireGuard first.
    """
    deadline = time.monotonic() + TOTAL_BUDGET
    found = []
    for collect in (
        lambda: _wireguard_endpoints(deadline),
        lambda: _openvpn_endpoints(deadline),
        lambda: _ipsec_endpoints(deadline),
    ):
        try:
            found.extend(collect())
        except Exception as err:  # pylint: disable=broad-except
            log_debug(f'[VPN] Could not list VPN servers: {err}')
    return list(dict.fromkeys(found))
