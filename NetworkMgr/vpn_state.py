#!/usr/bin/env python

"""One cheap answer to "is any VPN up?" for the tray icon.

The per-protocol dictionaries (wg_dictionary, openvpn_dictionary,
ipsec_dictionary) parse every profile and are built when the menu opens.
The icon only needs a yes or no on every refresh tick, so this asks each
protocol the cheapest question it can and stops at the first yes.

Every probe is bounded: a hung command or daemon can delay one refresh by
a few seconds, never stall it. When a probe times out and no VPN was found
the answer is "unknown" (None), and the tray keeps what it showed before.
"""

import os
import time
from subprocess import DEVNULL, PIPE, TimeoutExpired, run

from NetworkMgr.ipsec_api import ipsec_configs, ipsec_is_connected
from NetworkMgr.openvpn_api import OPENVPN_CONFIG_PATH, openvpn_status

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
_PROBE_KWARGS = {
    'stdout': PIPE, 'stderr': DEVNULL, 'text': True, 'check': False,
    'timeout': PROBE_TIMEOUT,
}


def _is_executable(path):
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _wg_show_interfaces():
    """Run `wg show interfaces` from ports, else base; None if not installed."""
    try:
        if _is_executable('/usr/local/bin/wg'):
            return run(['/usr/local/bin/wg', 'show', 'interfaces'], **_PROBE_KWARGS)
        if _is_executable('/usr/bin/wg'):
            return run(['/usr/bin/wg', 'show', 'interfaces'], **_PROBE_KWARGS)
    except TimeoutExpired as err:
        raise _Undetermined('wg timed out') from err
    return None


def _pgrep_openvpn():
    """Run `pgrep -x openvpn`."""
    try:
        return run(['/bin/pgrep', '-x', 'openvpn'], **_PROBE_KWARGS)
    except TimeoutExpired as err:
        raise _Undetermined('pgrep timed out') from err


def _check_budget(deadline):
    if time.monotonic() >= deadline:
        raise _Undetermined('VPN check ran out of time')


def _wireguard_up(_deadline):
    """True when at least one WireGuard interface exists."""
    try:
        res = _wg_show_interfaces()
    except OSError:
        return False
    if res is None:
        return False
    return res.returncode == 0 and bool(res.stdout.strip())


def _openvpn_up(deadline):
    """True when an OpenVPN profile reports Connected."""
    try:
        res = _pgrep_openvpn()
    except OSError:
        return False
    if res.returncode != 0:
        # No openvpn process at all: skip the per-profile checks.
        return False
    try:
        entries = os.listdir(OPENVPN_CONFIG_PATH)
    except OSError:
        return False
    for entry in entries:
        if entry.endswith(('.conf', '.ovpn')):
            _check_budget(deadline)
            if openvpn_status(os.path.splitext(entry)[0]) == 'Connected':
                return True
    return False


def _ipsec_up(deadline):
    """True when an IPsec / L2TP profile is established."""
    for conf_path in ipsec_configs():
        _check_budget(deadline)
        profile_id = os.path.splitext(os.path.basename(conf_path))[0]
        if ipsec_is_connected(profile_id):
            return True
    return False


def vpn_connected():
    """Report whether any WireGuard, OpenVPN, or IPsec/L2TP VPN is up.

    Returns:
        bool or None: True as soon as one VPN is found up; False when every
            protocol answered and none is; None when no VPN was found but
            some probe timed out, so the answer is unknown this time.
    """
    deadline = time.monotonic() + TOTAL_BUDGET
    undetermined = False
    for check in (_wireguard_up, _openvpn_up, _ipsec_up):
        try:
            _check_budget(deadline)
            if check(deadline):
                return True
        except _Undetermined:
            undetermined = True
        except Exception:  # pylint: disable=broad-except
            # A broken profile must never break the icon refresh.
            continue
    return None if undetermined else False
