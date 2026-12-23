#!/usr/bin/env python

"""One cheap answer to "is any VPN up?" for the tray icon.

The per-protocol dictionaries (wg_dictionary, openvpn_dictionary,
ipsec_dictionary) parse every profile and are built when the menu opens.
The icon only needs a yes or no on every refresh tick, so this asks each
protocol the cheapest question it can and stops at the first yes.
"""

import os
from subprocess import DEVNULL, PIPE, run

from NetworkMgr.ipsec_api import ipsec_configs, ipsec_is_connected
from NetworkMgr.openvpn_api import OPENVPN_CONFIG_PATH, openvpn_status
from NetworkMgr.wg_api import _wg_binary


def _wireguard_up():
    """True when at least one WireGuard interface exists."""
    wg_bin = _wg_binary()
    if wg_bin is None:
        return False
    try:
        res = run([wg_bin, 'show', 'interfaces'], stdout=PIPE, stderr=DEVNULL,
                  text=True, check=False)
    except OSError:
        return False
    return res.returncode == 0 and bool(res.stdout.strip())


def _openvpn_up():
    """True when an OpenVPN profile reports Connected."""
    try:
        res = run(['pgrep', '-x', 'openvpn'], stdout=PIPE, stderr=DEVNULL,
                  text=True, check=False)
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
            if openvpn_status(os.path.splitext(entry)[0]) == 'Connected':
                return True
    return False


def _ipsec_up():
    """True when an IPsec / L2TP profile is established."""
    for conf_path in ipsec_configs():
        profile_id = os.path.splitext(os.path.basename(conf_path))[0]
        if ipsec_is_connected(profile_id):
            return True
    return False


def vpn_connected():
    """Return True when any WireGuard, OpenVPN, or IPsec/L2TP VPN is up."""
    for check in (_wireguard_up, _openvpn_up, _ipsec_up):
        try:
            if check():
                return True
        except Exception:  # pylint: disable=broad-except
            # A broken profile must never break the icon refresh.
            continue
    return False
