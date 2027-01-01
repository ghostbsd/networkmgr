#!/usr/bin/env python

"""Network operations backing the tray icon and the configuration window.

Everything that reads or changes the system's network state lives here:
interface enumeration and status, the wpa_supplicant control-socket layer
(scanning, saved networks, connection state), the wpa_supplicant.conf
readers and writers, and the wired and wireless bring-up commands. Nothing
in this module touches GTK.
"""

from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatchcase
from ipaddress import IPv6Address, ip_address
from subprocess import (
    DEVNULL,
    PIPE,
    CalledProcessError,
    Popen,
    TimeoutExpired,
    run,
    check_output
)
from types import SimpleNamespace
import os
import re
import tempfile
from string import hexdigits
from threading import Event, Lock, RLock
from time import monotonic, sleep

from NetworkMgr import validate
from NetworkMgr.logger import log_debug, log_error, log_info


# EAP methods supported for enterprise WPA
EAP_METHODS = ['PEAP', 'TTLS', 'TLS', 'LEAP', 'FAST', 'PWD']

# Phase 2 (inner) authentication methods
PHASE2_METHODS = ['MSCHAPV2', 'GTC', 'PAP', 'CHAP', 'MD5']

# Matches a dotted-quad IPv4 address in ifconfig output.
IP_REGEX = r'[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+'

# Threads for one refresh pass. They wait on subprocesses, not the CPU.
_REFRESH_WORKERS = 6

# Interfaces excluded from NetworkMgr management (rc.conf variable and optional file).
UNMANAGED_RC_VAR = 'networkmgr_ignore_interfaces'
UNMANAGED_CONF_PATH = '/usr/local/etc/networkmgr/unmanaged'

# Per-interface reentrant locks and active-connection cancellation events
# serialize Wi-Fi state transitions (connect, disconnect, disable, enable,
# restore) across the GTK and worker threads.
_CARD_LOCKS_GUARD = Lock()
_CARD_LOCKS = {}
_CARD_CANCEL_EVENTS = {}


def _card_lock(card):
    """Return the reentrant lock serializing state changes for one interface."""
    with _CARD_LOCKS_GUARD:
        lock = _CARD_LOCKS.get(card)
        if lock is None:
            lock = RLock()
            _CARD_LOCKS[card] = lock
        return lock


def card_lock(card):
    """Return the per-interface reentrant lock after validating the card name."""
    return _card_lock(validate.interface(card))


def begin_wifi_connection(wifi_card, ssid=None):
    """Register a new Wi-Fi connection attempt and cancel any previous one.

    Called synchronously before spawning a connection worker so a disconnect
    or disable triggered before the worker starts can cancel it immediately.

    Args:
        wifi_card (str): wireless interface name, for instance wlan0.
        ssid (str or None): the network being joined, reported by
            wifi_connection_ssid() while this attempt is the active one.

    Returns:
        threading.Event: cancellation event for this connection attempt.
    """
    wifi_card = validate.interface(wifi_card)
    cancel_event = Event()
    # Kept on the attempt itself, so it can never outlive it or be
    # mistaken for a later attempt's network.
    cancel_event.ssid = ssid
    with _CARD_LOCKS_GUARD:
        previous = _CARD_CANCEL_EVENTS.get(wifi_card)
        if previous is not None:
            previous.set()
        _CARD_CANCEL_EVENTS[wifi_card] = cancel_event
    return cancel_event


def end_wifi_connection(wifi_card, cancel_event):
    """Clear the active connection cancellation event if it still matches."""
    wifi_card = validate.interface(wifi_card)
    with _CARD_LOCKS_GUARD:
        if _CARD_CANCEL_EVENTS.get(wifi_card) is cancel_event:
            _CARD_CANCEL_EVENTS.pop(wifi_card, None)


def wifi_connection_ssid(wifi_card):
    """Return the network the active attempt on ``wifi_card`` is joining.

    Returns:
        str or None: the SSID given to begin_wifi_connection(), or None when
            no attempt is running (or it was started without one).
    """
    with _CARD_LOCKS_GUARD:
        cancel_event = _CARD_CANCEL_EVENTS.get(wifi_card)
    if cancel_event is None or cancel_event.is_set():
        return None
    return getattr(cancel_event, 'ssid', None)


def wifi_connection_active(wifi_card):
    """Return True while a connection attempt is running on ``wifi_card``.

    Covers the span from begin_wifi_connection() to end_wifi_connection(),
    unless the attempt was cancelled.
    """
    with _CARD_LOCKS_GUARD:
        cancel_event = _CARD_CANCEL_EVENTS.get(wifi_card)
    return cancel_event is not None and not cancel_event.is_set()


def _cancel_wifi_connection(wifi_card):
    """Signal any pending or in-flight connection worker on wifi_card to abort."""
    with _CARD_LOCKS_GUARD:
        cancel_event = _CARD_CANCEL_EVENTS.pop(wifi_card, None)
    if cancel_event is not None:
        cancel_event.set()


def cancel_wifi_connection(wifi_card):
    """Validate ``wifi_card`` and cancel any active Wi-Fi connection attempt."""
    _cancel_wifi_connection(validate.interface(wifi_card))


# Bound for the read-only queries the tray and the Wi-Fi Networks window
# make on every refresh (ifconfig, netstat, sysrc -n). Actions such as
# `service netif restart` are not bounded: they may legitimately take long.
_QUERY_TIMEOUT = 5
# Exit status reported for a query that timed out, as timeout(1) does.
_TIMED_OUT = 124


def _run(*args, check=False, timeout=None):
    """
    Run a command without a shell and return the finished process.

    Args:
        *args (str): the program and its arguments, one word per argument.
        check (bool): raise CalledProcessError on a non-zero exit. Left False
            where a non-zero exit is a normal answer, such as asking about an
            interface that is not there.
        timeout (float or None): seconds before the command is killed. A
            timed-out command is reported as a failure (exit status 124,
            empty output), which callers already handle like any other.

    Returns:
        subprocess.CompletedProcess or SimpleNamespace: args, returncode,
            stdout and stderr (captured as text).
    """
    try:
        return run(args, capture_output=True, text=True, check=check,
                   timeout=timeout)
    except TimeoutExpired:
        if check:
            raise CalledProcessError(_TIMED_OUT, args, '', 'timed out') from None
        # Same shape as _run_cancellable's results (see commit 59eb2ec).
        return SimpleNamespace(
            args=args, returncode=_TIMED_OUT, stdout='', stderr='timed out'
        )


def _spawn_cancellable(cmd, cmd_args):
    """Spawn an allowlisted system command without a shell."""
    if cmd == 'ifconfig':
        return Popen(['ifconfig', *cmd_args], stdout=PIPE, stderr=PIPE, text=True)
    if cmd == '/usr/sbin/service':
        return Popen(
            ['/usr/sbin/service', *cmd_args], stdout=PIPE, stderr=PIPE, text=True
        )
    if cmd == 'service':
        return Popen(['service', *cmd_args], stdout=PIPE, stderr=PIPE, text=True)
    if cmd == '/usr/sbin/wpa_supplicant':
        return Popen(
            ['/usr/sbin/wpa_supplicant', *cmd_args],
            stdout=PIPE, stderr=PIPE, text=True,
        )
    if cmd == 'wpa_supplicant':
        return Popen(
            ['wpa_supplicant', *cmd_args], stdout=PIPE, stderr=PIPE, text=True
        )
    raise ValueError(f'Command not allowed in _run_cancellable: {cmd!r}')


def _run_cancellable(cmd, *cmd_args, deadline=None, cancel_event=None):
    """Run an allowlisted command without a shell, bounded by deadline/cancel.

    Returns:
        subprocess.CompletedProcess or None: the completed process, or None if
        cancelled or timed out before exiting.
    """
    args = (cmd, *cmd_args)
    if cancel_event is not None and cancel_event.is_set():
        return None
    if deadline is not None and monotonic() >= deadline:
        return None
    try:
        proc = _spawn_cancellable(cmd, cmd_args)
    except OSError as exc:
        return SimpleNamespace(
            args=args, returncode=127, stdout='', stderr=str(exc)
        )
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except TimeoutExpired:
                    proc.kill()
                    proc.wait()
                return None
            remaining = None if deadline is None else deadline - monotonic()
            if remaining is not None and remaining <= 0:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except TimeoutExpired:
                    proc.kill()
                    proc.wait()
                return None
            step = 0.1 if cancel_event is not None else 0.25
            wait_time = step if remaining is None else min(step, remaining)
            try:
                stdout, stderr = proc.communicate(timeout=wait_time)
                return SimpleNamespace(
                    args=args,
                    returncode=proc.returncode,
                    stdout=stdout,
                    stderr=stderr,
                )
            except TimeoutExpired:
                continue
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise


def _ifconfig(card):
    """
    Return the ifconfig output for one interface.

    Args:
        card (str): interface name, for instance em0 or wlan0.

    Returns:
        str: everything ifconfig printed, or an empty string when the
            interface does not exist.
    """
    return _run('ifconfig', card, timeout=_QUERY_TIMEOUT).stdout


def ifconfig_snapshot():
    """Read every interface's ifconfig output in a single call.

    One call, so every interface's state comes from the same instant.

    Returns:
        dict[str, str]: interface name mapped to its block of output.
    """
    return {
        match.group(1): match.group(0)
        for match in re.finditer(r'^(\w+):.*?(?=^\w+:|\Z)',
                                 _run('ifconfig', timeout=_QUERY_TIMEOUT).stdout,
                                 re.M | re.S)
    }


def card_has_address(ifconfig_text):
    """
    Report whether an interface has an IPv4 or non-link-local IPv6 address.

    Args:
        ifconfig_text (str): that interface's block from ifconfig_snapshot().

    Returns:
        bool: True when ifconfig lists an IPv4 address or a non-link-local
            IPv6 address on the interface.
    """
    ipv4_addrs, ipv6_addrs = _extract_interface_addresses(ifconfig_text)
    return bool(ipv4_addrs or ipv6_addrs)


def default_card():
    """
    Return the interface that carries the default route.

    The routing table is filtered here rather than piped through grep, which
    is what used to require a shell.

    Returns:
        str or None: the interface name, or None when there is no default
            route at all.
    """
    for line in _run('netstat', '-rn', timeout=_QUERY_TIMEOUT).stdout.splitlines():
        if line.startswith('default'):
            fields = line.split()
            if len(fields) > 3:
                return fields[3]
    return None


# VPN tunnel interfaces that can hold the default route. They say nothing
# about the physical link (cable or Wi-Fi) the tray icon shows. Only VPN
# kinds are listed: a bridge (bridge0, a vm-bhyve switch) or an epair can
# carry the machine's real address and route, so it counts as the link.
# Prefix plus unit number only, so a physical driver such as nge(4) is not
# mistaken for a tunnel.
_TUNNEL_IF_RE = re.compile(
    r'^(?:lo|tun|tap|wg|ovpn|ipsec|ng|gif|gre|ppp|enc)\d+[a-z]?$'
)


def _is_tunnel_interface(name):
    return bool(_TUNNEL_IF_RE.match(name or ''))


def _default_route_netif(netstat_text):
    """Return the interface of the default route in a netstat listing."""
    for line in netstat_text.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[0] == 'default':
            return fields[3]
    return None


def _physical_route_card(netstat_text):
    """
    Pick the physical interface from an IPv4 `netstat -rn` listing.

    Args:
        netstat_text (str): output of `netstat -rn -f inet` or
            `netstat -rn -f inet6` (same columns).

    Returns:
        str or None: the default route's interface when it is physical.
            When a VPN tunnel holds the default route, the physical
            interface behind it, guessed from the listing alone: the first
            physical gateway host route (usually the route to the VPN
            server), else any physical gateway route. None when the
            listing names no physical interface. physical_default_card()
            asks the kernel about the known VPN servers first and only
            falls back to this guess.
    """
    default = None
    host_gateway = None
    gateway = None
    for line in netstat_text.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[0] == 'Destination':
            continue
        netif = fields[3]
        # A default route need not have a gateway (`-iface`, wg-quick).
        if fields[0] == 'default' and default is None:
            default = netif
        if 'G' not in fields[2] or _is_tunnel_interface(netif):
            continue
        if 'H' in fields[2] and host_gateway is None:
            host_gateway = netif
        if gateway is None:
            gateway = netif
    if default is not None and not _is_tunnel_interface(default):
        return default
    return host_gateway or gateway


def _route_interface(destination):
    """
    Ask the kernel which interface traffic to ``destination`` leaves by.

    Args:
        destination (str): an IPv4 or IPv6 address (validated here; never
            a name, so no DNS lookup happens).

    Returns:
        str or None: the interface from `route -n get`, or None.
    """
    try:
        address = ip_address(destination)
    except ValueError:
        return None
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.version == 6:
        res = _run('/sbin/route', '-n', 'get', '-inet6', str(address))
    else:
        res = _run('/sbin/route', '-n', 'get', str(address))
    found = re.search(r'^\s*interface:\s*(\S+)', res.stdout, re.M)
    return found.group(1) if found else None


def physical_default_card(vpn_endpoints=()):
    """
    Return the physical interface traffic leaves through, VPN or not.

    default_card() names whatever holds the default route, which is a
    tunnel (tun0, wg0, ng0...) when a full-tunnel VPN replaces the default
    route. The tray icon must show the link underneath, so this looks past
    the tunnel:

    1. a physical interface holding the IPv4, else the IPv6, default
       route is the answer;
    2. else the interface the kernel routes a VPN server through
       (``vpn_endpoints``): the encrypted traffic really leaves there;
    3. else the gateway-route guess of _physical_route_card(), IPv4 then
       IPv6, for a VPN whose server address is not known;
    4. else the first interface that is up with an IPv4 or global IPv6
       address and is not a tunnel, managed NICs first (a bridge comes
       after them).

    The IPv6 table is only read when IPv4 gave no physical default route,
    so an IPv4 or dual-stack machine pays for one netstat as before, and
    an IPv6-only link is still found.

    Args:
        vpn_endpoints (iterable of str): IPv4 or IPv6 addresses of the
            servers the connected VPNs talk to (vpn_state.vpn_endpoints()).

    Returns:
        str or None: the interface name, or None when nothing is connected.
    """
    tables = []
    has_default = False
    for family in ('inet', 'inet6'):
        text = _run('netstat', '-rn', '-f', family).stdout
        tables.append(text)
        default = _default_route_netif(text)
        if default is None:
            continue
        has_default = True
        if not _is_tunnel_interface(default):
            return default
    if not has_default:
        return None
    for endpoint in vpn_endpoints:
        card = _route_interface(endpoint)
        if card is not None and not _is_tunnel_interface(card):
            return card
    for text in tables:
        card = _physical_route_card(text)
        if card is not None:
            return card
    snapshot = ifconfig_snapshot()
    # Managed NICs first, then anything else that is not a tunnel, such as
    # a bridge whose members hold no address of their own.
    candidates = list(nics_list(snapshot)) + sorted(snapshot)
    for nic in dict.fromkeys(candidates):
        text = snapshot.get(nic, '')
        if (not _is_tunnel_interface(nic) and not _is_disabled(text)
                and card_has_address(text)):
            return nic
    return None


def _is_disabled(ifconfig_text):
    """
    Report whether an interface has been administratively downed.

    The UP flag is the only reliable evidence. An empty scan list does not
    mean the card is off (net80211 flushes the cache on INIT), and a wired
    `status:` line describes the link, not the interface.

    Args:
        ifconfig_text (str): that interface's block from ifconfig_snapshot().

    Returns:
        bool: True when the UP flag is absent. False when the interface has
            no flags line at all, which means it is not there to be disabled.
    """
    flags = re.search(r'flags=\w+<([^>]*)>', ifconfig_text)
    if flags is None:
        return False
    return 'UP' not in flags.group(1).split(',')


def unmanaged_interfaces():
    """Return interface names or glob patterns excluded from NetworkMgr management.

    Reads space- or comma-separated entries from the `networkmgr_ignore_interfaces`
    rc.conf variable and, if present, one entry per line from
    `/usr/local/etc/networkmgr/unmanaged` (ignoring blank lines and `#` comments).

    Returns:
        list[str]: deduplicated interface names / fnmatch patterns.
    """
    patterns = []
    rc_val = _rc_conf_value(UNMANAGED_RC_VAR)
    if rc_val:
        for token in re.split(r'[\s,]+', rc_val.strip()):
            if token and token not in patterns:
                patterns.append(token)
    if os.path.isfile(UNMANAGED_CONF_PATH):
        try:
            with open(UNMANAGED_CONF_PATH, 'r', encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    entry = line.split('#', 1)[0].strip()
                    if entry and entry not in patterns:
                        patterns.append(entry)
        except OSError:
            pass
    return patterns


def is_interface_unmanaged(nic, patterns=None):
    """Return True when `nic` is excluded from NetworkMgr management."""
    if patterns is None:
        patterns = unmanaged_interfaces()
    return any(fnmatchcase(nic, pattern) for pattern in patterns)


def set_interface_managed(nic, managed):
    """Include or exclude a single interface from NetworkMgr management.

    Updates `networkmgr_ignore_interfaces` in rc.conf via `sysrc` (and removes
    an exact match from `/usr/local/etc/networkmgr/unmanaged` when re-enabling
    management).

    Args:
        nic (str): interface name, for instance em0 or wlan0.
        managed (bool): True to let NetworkMgr manage the interface, False
            to exclude it.

    Returns:
        bool: True when the configuration was updated successfully.
    """
    nic = validate.interface(nic)
    rc_val = _rc_conf_value(UNMANAGED_RC_VAR)
    entries = [t for t in re.split(r'[\s,]+', rc_val.strip()) if t] if rc_val else []
    if managed:
        new_entries = [e for e in entries if e != nic]
    else:
        new_entries = list(entries)
        if nic not in new_entries:
            new_entries.append(nic)

    if new_entries:
        res = _run('sysrc', f'{UNMANAGED_RC_VAR}={" ".join(new_entries)}')
    elif entries:
        res = _run('sysrc', '-x', UNMANAGED_RC_VAR)
    else:
        res = None
    if res is not None and res.returncode != 0:
        log_error(
            f'[Net] Failed to update {UNMANAGED_RC_VAR} for {nic} '
            f'(rc={res.returncode}): {res.stderr.strip()}'
        )
        return False

    if managed and os.path.isfile(UNMANAGED_CONF_PATH):
        try:
            with open(UNMANAGED_CONF_PATH, 'r', encoding='utf-8', errors='replace') as fh:
                lines = fh.readlines()
            filtered = [
                line for line in lines
                if line.split('#', 1)[0].strip() != nic
            ]
            if len(filtered) != len(lines):
                with open(UNMANAGED_CONF_PATH, 'w', encoding='utf-8') as fh:
                    fh.writelines(filtered)
        except OSError as exc:
            log_error(
                f'[Net] Failed to update {UNMANAGED_CONF_PATH} for {nic}: {exc}'
            )
            return False
    return True


def nics_list(snapshot=None, include_unmanaged=False):
    """
    List the interfaces networkmgr manages.

    Args:
        snapshot (dict or None): an ifconfig_snapshot() result to take the
            names from. Left None by callers that have no snapshot to hand,
            which then costs one `ifconfig -l`.
        include_unmanaged (bool): when True, keep interfaces listed in
            `networkmgr_ignore_interfaces` or `/usr/local/etc/networkmgr/unmanaged`.

    Returns:
        list[str]: sorted interface names, with virtual/tunnel devices and
            (by default) user-excluded unmanaged interfaces removed.
    """
    not_nics_regex = r"(enc|lo|fwe|fwip|tap|plip|pfsync|pflog|ipfw|tun|sl|" \
        r"faith|ppp|bridge|wg|ng|gre|gif|epair)[0-9]+[a-z]?(\s*)|vm-[a-z]+(\s*)"
    if snapshot is None:
        nics = _run('ifconfig', '-l', timeout=_QUERY_TIMEOUT).stdout.strip()
    else:
        nics = ' '.join(snapshot)
    candidates = sorted(re.sub(not_nics_regex, '', nics).strip().split())
    if include_unmanaged:
        return candidates
    patterns = unmanaged_interfaces()
    if not patterns:
        return candidates
    return [nic for nic in candidates if not is_interface_unmanaged(nic, patterns)]


def card_has_carrier(ifconfig_text):
    """
    Report whether a wired interface has a cable in it.

    Args:
        ifconfig_text (str): that interface's block from ifconfig_snapshot().

    Returns:
        bool: True when ifconfig reports `status: active`, which is carrier
            and not the same question as whether the card has an address.
    """
    return 'status: active' in ifconfig_text


def bar_percent(level, noise):
    """
    Turn a signal and noise pair into the percentage the tray shows.

    Args:
        level (int): received signal strength in dBm, a negative number.
        noise (int): the radio's noise floor in dBm, also negative.

    Returns:
        int: a percentage, deliberately not clamped, matching the old
            ifconfig S:N arithmetic so the icons pick the same buckets.
    """
    return int((level - noise) * 4)


def get_system_ca_certificates():
    """
    Get list of available system CA certificate bundles on FreeBSD.
    """
    ca_paths = [
        '/etc/ssl/certs/ca-root-nss.crt',
        '/usr/local/share/certs/ca-root-nss.crt',
        '/etc/ssl/cert.pem',
    ]
    available = []
    for path in ca_paths:
        if os.path.exists(path):
            available.append(path)
    return available


def connected_signal(wifi_card):
    """
    Signal percentage of the access point this card is joined to.

    Reads the one BSS the card is on, so this does not depend on the scan
    table.

    Args:
        wifi_card (str): wireless interface name.

    Returns:
        int or None: the percentage, or None when the card is not joined to
            anything or the driver reports no level.
    """
    bss = _parse_key_values(wpa_cli(wifi_card, 'bss', 'current') or '')
    if bss.get('level') and bss.get('noise'):
        return bar_percent(int(bss['level']), int(bss['noise']))
    return None


def _wireless_state(ifconfig_text, status):
    """
    Describe what a wireless interface is doing.

    Connected means wpa_state=COMPLETED, the handshake finished. ifconfig's
    `associated` appears about three seconds earlier, before the card can
    pass traffic.

    Args:
        ifconfig_text (str): that interface's block from ifconfig_snapshot().
        status (dict): the wpa_status() result for the same interface, passed
            in so the daemon is asked once per refresh.

    Returns:
        dict: with 'connection' set to Disabled, Disconnected or Connected,
            and 'ssid' set only when connected.
    """
    if _is_disabled(ifconfig_text):
        return {'connection': 'Disabled', 'ssid': None}
    if status.get('wpa_state') == 'COMPLETED':
        return {'connection': 'Connected', 'ssid': status.get('ssid')}
    return {'connection': 'Disconnected', 'ssid': None}


def _running_without_media(ifconfig_text):
    """
    Report whether an interface with no media is up and running.

    A bridge has no cable of its own, so ifconfig prints no `status:` line
    for it; the kernel's RUNNING flag is the link state then.

    Args:
        ifconfig_text (str): that interface's block from ifconfig_snapshot().

    Returns:
        bool: True when there is no `status:` line and RUNNING is set.
    """
    if re.search(r'^\s*status:', ifconfig_text, re.M):
        return False
    flags = re.search(r'flags=\w+<([^>]*)>', ifconfig_text)
    return flags is not None and 'RUNNING' in flags.group(1).split(',')


def _wired_state(ifconfig_text):
    """
    Describe what a wired interface is doing.

    Args:
        ifconfig_text (str): that interface's block from ifconfig_snapshot().

    Returns:
        dict: with 'connection' set to Disabled when we downed the interface,
            Unplug when there is no cable, Connected when it holds an
            address, and Disconnected when it has carrier but no address.
    """
    if _is_disabled(ifconfig_text):
        return {'connection': 'Disabled'}
    if not card_has_carrier(ifconfig_text) and not _running_without_media(ifconfig_text):
        return {'connection': 'Unplug'}
    if card_has_address(ifconfig_text):
        return {'connection': 'Connected'}
    return {'connection': 'Disconnected'}


def network_dictionary():
    """
    Collect everything the tray menu draws itself from.

    Every command runs here once and the results are handed down, rather
    than each reader fetching its own.

    Returns:
        dict: 'default' names the interface holding the default route.
            'cards' maps each interface to 'state' (see _wireless_state and
            _wired_state), 'signal' for signal, and the raw 'ifconfig' and
            'status' the state came from. No networks in range: that is
            scan_networks(), called when the submenu opens.
    """
    # Two waves: netstat runs alongside ifconfig, but the daemon queries
    # cannot start until ifconfig has said which cards are wireless.
    with ThreadPoolExecutor(max_workers=_REFRESH_WORKERS) as pool:
        default = pool.submit(default_card)
        snapshot = ifconfig_snapshot()

        interfaces = nics_list(snapshot)
        wireless = [c for c in interfaces if 'wlan' in c]
        statuses = {c: pool.submit(wpa_status, c) for c in wireless}
        signals = {c: pool.submit(connected_signal, c) for c in wireless}

        cards = {}
        for card in interfaces:
            ifconfig_text = snapshot.get(card, '')
            if card in statuses:
                status = statuses[card].result()
                state = _wireless_state(ifconfig_text, status)
                cards[card] = {
                    'state': state,
                    'signal': signals[card].result(),
                    'ifconfig': ifconfig_text,
                    'status': status,
                }
            else:
                cards[card] = {
                    'state': _wired_state(ifconfig_text),
                    'signal': None,
                    'ifconfig': ifconfig_text,
                    'status': {},
                }
        return {'default': default.result(), 'cards': cards}


def _inet_line(ifconfig_text):
    """
    Return an interface's IPv4 address line as ifconfig prints it.

    Args:
        ifconfig_text (str): that interface's block from ifconfig_snapshot().

    Returns:
        str: the whole `inet ...` line, or an empty string when the interface
            has no IPv4 address.
    """
    for line in ifconfig_text.splitlines():
        if line.strip().startswith('inet '):
            return line.strip()
    return ''


def tray_state(vpn_endpoints=()):
    """
    Read only what the tray icon and its tooltip show.

    Deliberately narrower than network_dictionary(): one interface, up or
    not, and its signal from `bss current` rather than the scan table.

    Returns:
        dict: 'card' naming the interface holding the default route or None,
            'kind' being 'wifi', 'wire' or None, 'connection' as
            _wireless_state or _wired_state reports it, 'ssid' and 'signal'
            filled in for a connected wireless card, and 'tooltip' ready to
            display.

    The card is the physical one (physical_default_card): with a
    full-tunnel VPN holding the default route the icon still shows the
    cable or Wi-Fi underneath, and the padlock marks the VPN.
    """
    card = physical_default_card(vpn_endpoints)
    if card is None:
        return {'card': None, 'kind': None, 'connection': 'Disconnected',
                'ssid': None, 'signal': None,
                'tooltip': "Network card is not enabled"}

    wireless = 'wlan' in card
    if wireless:
        # Three independent reads, so they are worth running together.
        with ThreadPoolExecutor(max_workers=_REFRESH_WORKERS) as pool:
            text_job = pool.submit(_ifconfig, card)
            status_job = pool.submit(wpa_status, card)
            bss_job = pool.submit(wpa_cli, card, 'bss', 'current')
            ifconfig_text = text_job.result()
            status = status_job.result()
            bss = _parse_key_values(bss_job.result() or '')
    else:
        # A wired card needs one command, and a pool for one job costs more
        # than it saves.
        ifconfig_text = _ifconfig(card)
        status, bss = {}, {}

    if wireless:
        state = _wireless_state(ifconfig_text, status)
    else:
        state = _wired_state(ifconfig_text)

    signal = None
    if bss.get('level') and bss.get('noise'):
        signal = bar_percent(int(bss['level']), int(bss['noise']))

    inet = subnet_hex_to_dec(_inet_line(ifconfig_text))
    if wireless:
        if state['connection'] != 'Connected':
            tooltip = f"WiFi {card} not connected"
        else:
            detail = f"ssid {state['ssid']} bssid {status.get('bssid', '')}"
            tooltip = (f"Signal Strength: {signal if signal is not None else 0}% \n"
                       f"{detail} \n{inet}")
    else:
        tooltip = inet

    return {
        'card': card,
        'kind': 'wifi' if wireless else 'wire',
        'connection': state['connection'],
        'ssid': state.get('ssid'),
        'signal': signal,
        'tooltip': tooltip,
    }


def restart_all_nics(_widget):
    """Restart every network interface.

    Args:
        _widget (Gtk.Widget): the menu item that fired this, unused.
    """
    _run('service', 'netif', 'restart')


def _rc_conf_value(name):
    """Return the effective value of an rc.conf(5) variable via sysrc.

    Args:
        name (str): rc.conf variable name, for instance ifconfig_em0.

    Returns:
        str: trimmed value, or an empty string when unset or unreadable.
    """
    res = _run('sysrc', '-n', name, timeout=_QUERY_TIMEOUT)
    if res.returncode != 0:
        return ''
    return res.stdout.strip()


def _hex_netmask_to_dotted(mask_text):
    """Convert a hexadecimal netmask such as 0xffffff00 to dotted-decimal form.

    Args:
        mask_text (str): netmask token from rc.conf or ifconfig.

    Returns:
        str: dotted-decimal netmask when input is 0xHHHHHHHH, otherwise
            mask_text unchanged.
    """
    if not re.fullmatch(r'0[xX][0-9a-fA-F]{8}', mask_text):
        return mask_text
    octets = [str(int(mask_text[i:i + 2], 16)) for i in range(2, 10, 2)]
    return '.'.join(octets)


_NON_ADDRESS_IPV4_KEYWORDS = frozenset({
    'broadcast',
    'netmask',
    'destination',
    'dstaddr',
})


def _default_ipv4_netmask(ipv4_str):
    """Return FreeBSD's classful default netmask for a bare IPv4 address."""
    first_octet = int(ipv4_str.split('.', 1)[0])
    if first_octet < 128:
        return '255.0.0.0'
    if first_octet < 192:
        return '255.255.0.0'
    return '255.255.255.0'


def _expand_ipv4_token(raw_ip):
    """Expand a single IPv4 or FreeBSD last-octet range token (a.b.c.s-e).

    Args:
        raw_ip (str): either a single IPv4 address such as `192.0.2.10` or a
            FreeBSD `ipv4_addrs_<nic>` range such as `192.0.2.10-12`.

    Returns:
        list[str]: validated IPv4 addresses, or an empty list when invalid.
    """
    if '-' not in raw_ip:
        try:
            return [validate.ipv4_address(raw_ip, 'IPv4 Address')]
        except ValueError:
            return []
    match = re.fullmatch(
        r'([0-9]+\.[0-9]+\.[0-9]+)\.([0-9]{1,3})-([0-9]{1,3})', raw_ip
    )
    if not match:
        return []
    prefix, start_s, end_s = match.group(1), match.group(2), match.group(3)
    start, end = int(start_s), int(end_s)
    if start > end or end > 255:
        return []
    expanded = []
    for last_octet in range(start, end + 1):
        try:
            expanded.append(
                validate.ipv4_address(f'{prefix}.{last_octet}', 'IPv4 Address')
            )
        except ValueError:
            return []
    return expanded


def _parse_rc_static_ipv4(value):
    """Extract all validated static (address, netmask) pairs from an rc.conf value.

    Recognizes CIDR (`192.168.1.10/24`), FreeBSD `ipv4_addrs_<nic>` range
    notation (`192.0.2.10-12/24`), explicit netmask (`192.168.1.10 netmask
    255.255.255.0` or `0xffffff00`), and bare IPv4 addresses (`inet
    192.168.1.10`), applying FreeBSD's classful default netmask when neither
    CIDR nor netmask is specified.

    Args:
        value (str): rc.conf value such as ifconfig_<nic>, ipv4_addrs_<nic>,
            ifconfig_<nic>_aliases, or ifconfig_<nic>_aliasN.

    Returns:
        list[tuple[str, str]]: canonical (ipv4, dotted_netmask) pairs in order,
            or an empty list when the value uses DHCP or declares no static
            IPv4 addresses.
    """
    if not value or 'DHCP' in value.upper():
        return []
    addresses = []
    tokens = value.split()
    ip_token_re = re.compile(
        r'^([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9]{1,3})?)(?:/([0-9]{1,2}))?$'
    )
    i = 0
    while i < len(tokens):
        token = tokens[i]
        lower = token.lower()
        if lower in _NON_ADDRESS_IPV4_KEYWORDS:
            i += 2
            continue
        if lower == 'tunnel':
            i += 3
            continue
        if lower == 'inet':
            i += 1
            continue
        match = ip_token_re.fullmatch(token)
        if not match:
            i += 1
            continue
        raw_ip, cidr = match.group(1), match.group(2)
        if cidr is not None:
            mask_input = cidr
            i += 1
        elif i + 2 < len(tokens) and tokens[i + 1].lower() == 'netmask':
            mask_input = _hex_netmask_to_dotted(tokens[i + 2])
            i += 3
        else:
            mask_input = None
            i += 1
        expanded_addrs = _expand_ipv4_token(raw_ip)
        if not expanded_addrs:
            continue
        try:
            explicit_mask = (
                None if mask_input is None else validate.ipv4_netmask(mask_input)
            )
        except ValueError:
            continue
        for addr in expanded_addrs:
            mask = (
                _default_ipv4_netmask(addr)
                if explicit_mask is None
                else explicit_mask
            )
            pair = (addr, mask)
            if pair not in addresses:
                addresses.append(pair)
    return addresses


def _parse_rc_static_ipv6(value):
    """Extract all validated static (address, prefixlen) pairs from an rc.conf value.

    Args:
        value (str): rc.conf value such as ifconfig_<nic>_ipv6,
            ifconfig_<nic>_aliases, or ifconfig_<nic>_aliasN.

    Returns:
        list[tuple[str, str]]: canonical (ipv6, prefixlen) pairs in order, or
            an empty list when no static IPv6 addresses are declared.
    """
    if not value:
        return []
    addresses = []
    pattern = (
        r'(?:^|\s)inet6\s+([0-9a-fA-F:]+)'
        r'(?:/([0-9]{1,3})|\s+prefixlen\s+([0-9]{1,3}))'
    )
    for match in re.finditer(pattern, value):
        raw_ip = match.group(1)
        raw_plen = match.group(2) if match.group(2) is not None else match.group(3)
        try:
            pair = (
                validate.ipv6_address(raw_ip, 'IPv6 Address'),
                validate.ipv6_prefixlen(raw_plen),
            )
        except ValueError:
            continue
        if pair not in addresses:
            addresses.append(pair)
    return addresses


def _rc_static_addresses(rc_nic, v4_cfg=None, v6_cfg=None):
    """Collect all primary and alias static IPv4/IPv6 addresses from rc.conf.

    Reads primary `ifconfig_<nic>` and `ifconfig_<nic>_ipv6`, `ipv4_addrs_<nic>`,
    `ifconfig_<nic>_aliases`, and indexed `ifconfig_<nic>_alias0`, `alias1`, ...
    entries (stopping at the first unset index, matching FreeBSD network.subr).

    Args:
        rc_nic (str): rc.conf-normalized interface name, for instance wlan0.
        v4_cfg (str or None): pre-fetched `ifconfig_<rc_nic>` value if available.
        v6_cfg (str or None): pre-fetched `ifconfig_<rc_nic>_ipv6` value if available.

    Returns:
        tuple[list[tuple[str, str, bool]], list[tuple[str, str, bool]]]:
            `(v4_entries, v6_entries)` where each item is
            `(address, mask_or_prefixlen, is_alias)`.
    """
    if v4_cfg is None:
        v4_cfg = _rc_conf_value(f'ifconfig_{rc_nic}')
    if v6_cfg is None:
        v6_cfg = _rc_conf_value(f'ifconfig_{rc_nic}_ipv6')

    v4_entries = []
    v6_entries = []
    seen_v4 = set()
    seen_v6 = set()

    def _add_v4(pairs, force_alias=False):
        for addr, mask in pairs:
            if (addr, mask) not in seen_v4:
                seen_v4.add((addr, mask))
                is_alias = force_alias or bool(v4_entries)
                v4_entries.append((addr, mask, is_alias))

    def _add_v6(pairs, force_alias=False):
        for addr6, plen in pairs:
            if (addr6, plen) not in seen_v6:
                seen_v6.add((addr6, plen))
                is_alias = force_alias or bool(v6_entries)
                v6_entries.append((addr6, plen, is_alias))

    _add_v4(_parse_rc_static_ipv4(v4_cfg))
    _add_v6(_parse_rc_static_ipv6(v4_cfg))
    _add_v6(_parse_rc_static_ipv6(v6_cfg))

    ipv4_addrs_cfg = _rc_conf_value(f'ipv4_addrs_{rc_nic}')
    _add_v4(_parse_rc_static_ipv4(ipv4_addrs_cfg), force_alias=True)

    aliases_cfg = _rc_conf_value(f'ifconfig_{rc_nic}_aliases')
    _add_v4(_parse_rc_static_ipv4(aliases_cfg), force_alias=True)
    _add_v6(_parse_rc_static_ipv6(aliases_cfg), force_alias=True)

    alias_idx = 0
    while True:
        alias_cfg = _rc_conf_value(f'ifconfig_{rc_nic}_alias{alias_idx}')
        if not alias_cfg:
            break
        _add_v4(_parse_rc_static_ipv4(alias_cfg), force_alias=True)
        _add_v6(_parse_rc_static_ipv6(alias_cfg), force_alias=True)
        alias_idx += 1

    return v4_entries, v6_entries


def _extract_interface_address_specs(ifconfig_text):
    """Parse IPv4 (addr, netmask) and non-link-local IPv6 (addr, prefixlen) specs.

    IPv6 link-local addresses (fe80::/10) are preserved so neighbor discovery
    and SLAAC continue to function cleanly when the interface is re-enabled
    or re-associated.

    Args:
        ifconfig_text (str): output of `ifconfig -f inet:dotted <card>`.

    Returns:
        tuple[list[tuple[str, str | None]], list[tuple[str, str | None]]]:
            validated `(ipv4_specs, ipv6_specs)`.
    """
    ipv4_specs = []
    ipv6_specs = []
    seen_v4 = set()
    seen_v6 = set()
    for line in ifconfig_text.splitlines():
        stripped = line.strip()
        if stripped.startswith('inet '):
            parts = stripped.split()
            if len(parts) >= 2:
                try:
                    addr = validate.ipv4_address(parts[1], 'IPv4 Address')
                except ValueError:
                    continue
                if addr in seen_v4:
                    continue
                netmask = None
                if 'netmask' in parts:
                    idx = parts.index('netmask')
                    if idx + 1 < len(parts):
                        try:
                            netmask = validate.ipv4_netmask(
                                _hex_netmask_to_dotted(parts[idx + 1])
                            )
                        except ValueError:
                            netmask = None
                seen_v4.add(addr)
                ipv4_specs.append((addr, netmask))
        elif stripped.startswith('inet6 '):
            parts = stripped.split()
            if len(parts) >= 2:
                raw_addr = parts[1]
                base_addr, _, _scope = raw_addr.partition('%')
                try:
                    if IPv6Address(base_addr).is_link_local:
                        continue
                    addr = validate.ipv6_address(
                        raw_addr, 'IPv6 Address', allow_scope=True
                    )
                except ValueError:
                    continue
                if addr in seen_v6:
                    continue
                prefixlen = None
                if 'prefixlen' in parts:
                    idx = parts.index('prefixlen')
                    if idx + 1 < len(parts):
                        try:
                            prefixlen = validate.ipv6_prefixlen(parts[idx + 1])
                        except ValueError:
                            prefixlen = None
                seen_v6.add(addr)
                ipv6_specs.append((addr, prefixlen))
    return ipv4_specs, ipv6_specs


def _extract_interface_addresses(ifconfig_text):
    """Parse IPv4 and non-link-local IPv6 addresses from ifconfig output.

    IPv6 link-local addresses (fe80::/10) are preserved so neighbor discovery
    and SLAAC continue to function cleanly when the interface is re-enabled
    or re-associated.

    Args:
        ifconfig_text (str): output of `ifconfig -f inet:dotted <card>`.

    Returns:
        tuple[list[str], list[str]]: validated `(ipv4_addrs, ipv6_addrs)`.
    """
    ipv4_specs, ipv6_specs = _extract_interface_address_specs(ifconfig_text)
    return (
        [addr for addr, _ in ipv4_specs],
        [addr6 for addr6, _ in ipv6_specs],
    )


def _rollback_flushed_state(card, removed_v4, removed_v6, stopped_dhclient):
    """Restore addresses, routes, and dhclient after a partial flush failure."""
    for addr, netmask in removed_v4:
        cmd = ['ifconfig', card, 'inet', addr]
        if netmask:
            cmd.extend(['netmask', netmask])
        cmd.append('alias')
        res = _run(*cmd)
        if res.returncode != 0:
            log_error(
                f'[Net] Failed to restore IPv4 address {addr} on {card} '
                f'(rc={res.returncode}): {res.stderr.strip()}'
            )
    for addr6, prefixlen in removed_v6:
        cmd = ['ifconfig', card, 'inet6', addr6]
        if prefixlen:
            cmd.extend(['prefixlen', prefixlen])
        cmd.append('alias')
        res = _run(*cmd)
        if res.returncode != 0:
            log_error(
                f'[Net] Failed to restore IPv6 address {addr6} on {card} '
                f'(rc={res.returncode}): {res.stderr.strip()}'
            )
    if removed_v4 or removed_v6:
        route_res = _run('service', 'routing', 'start')
        if route_res.returncode != 0:
            log_error(
                f'[Net] Failed to restore routing on {card} after flush error '
                f'(rc={route_res.returncode}): {route_res.stderr.strip()}'
            )
    if stopped_dhclient:
        dhcp_res = _run('service', 'dhclient', 'quietstart', card)
        if dhcp_res.returncode != 0:
            log_error(
                f'[Net] Failed to restart dhclient on {card} after flush error '
                f'(rc={dhcp_res.returncode}): {dhcp_res.stderr.strip()}'
            )


def _flush_interface_addresses(card):
    """Stop dhclient and delete all IPv4 and non-link-local IPv6 addresses.

    Stopping dhclient first avoids a race where the daemon re-applies a lease
    while addresses are being removed. Explicitly deleting each address ensures
    `ifconfig <card>` no longer reports stale IPs and prompts the kernel to
    drop routes bound to those addresses. If any step fails after state has
    been modified, the prior addresses and dhclient state are restored before
    returning False.

    Args:
        card (str): interface name, for instance em0 or wlan0.

    Returns:
        bool: True when dhclient was stopped (or was already not running) and
            every IPv4 and non-link-local IPv6 address was removed.
    """
    card = validate.interface(card)
    stop_res = _run('service', 'dhclient', 'onestop', card)
    stopped_dhclient = stop_res.returncode == 0
    if not stopped_dhclient:
        combined = f'{stop_res.stdout} {stop_res.stderr}'.lower()
        if 'not running' not in combined:
            log_error(
                f'[Net] Failed to stop dhclient on {card} '
                f'(rc={stop_res.returncode}): {stop_res.stderr.strip()}'
            )
            return False

    if_res = _run('ifconfig', '-f', 'inet:dotted', card)
    if if_res.returncode != 0:
        log_error(
            f'[Net] Failed to inspect addresses on {card} '
            f'(rc={if_res.returncode}): {if_res.stderr.strip()}'
        )
        _rollback_flushed_state(card, [], [], stopped_dhclient)
        return False

    ipv4_specs, ipv6_specs = _extract_interface_address_specs(if_res.stdout)
    removed_v4 = []
    removed_v6 = []
    flushed = True
    for addr, netmask in ipv4_specs:
        log_debug(f'[Net] Removing IPv4 address {addr} from {card}')
        res = _run('ifconfig', card, 'inet', addr, 'delete')
        if res.returncode != 0:
            log_error(
                f'[Net] Failed to remove IPv4 address {addr} from {card} '
                f'(rc={res.returncode}): {res.stderr.strip()}'
            )
            flushed = False
            break
        removed_v4.append((addr, netmask))
    if flushed:
        for addr6, prefixlen in ipv6_specs:
            log_debug(f'[Net] Removing IPv6 address {addr6} from {card}')
            res = _run('ifconfig', card, 'inet6', addr6, 'delete')
            if res.returncode != 0:
                log_error(
                    f'[Net] Failed to remove IPv6 address {addr6} from {card} '
                    f'(rc={res.returncode}): {res.stderr.strip()}'
                )
                flushed = False
                break
            removed_v6.append((addr6, prefixlen))
    if not flushed:
        _rollback_flushed_state(card, removed_v4, removed_v6, stopped_dhclient)
        return False
    return True


def _failover_default_route(exclude_card):
    """Hand the default route to another active physical interface if available.

    Called only after disconnecting an interface that previously held the
    default route and when no default route remains in the routing table.

    Args:
        exclude_card (str): the interface that was just disconnected.
    """
    snapshot = ifconfig_snapshot()
    tried_static_routing = False
    for card in nics_list(snapshot):
        if card == exclude_card:
            continue
        text = snapshot.get(card, '')
        if _is_disabled(text) or not card_has_address(text):
            continue
        if 'status: active' not in text and 'status: associated' not in text:
            continue
        try:
            valid_card = validate.interface(card)
        except ValueError:
            continue
        rc_nic = validate.rc_conf_interface(valid_card)
        v4_cfg = _rc_conf_value(f'ifconfig_{rc_nic}')
        log_info(f'[Net] Failing over default route to active interface {valid_card}')
        if 'DHCP' in v4_cfg.upper():
            _run('service', 'dhclient', 'restart', valid_card)
        elif not tried_static_routing:
            tried_static_routing = True
            _run('service', 'routing', 'start')
        if default_card() is not None:
            break


def stop_network_card(netcard):
    """Take one wired interface down and release its IP addresses.

    Stops dhclient on the interface, removes all IPv4 and non-link-local IPv6
    addresses so no stale IP remains in `ifconfig`, and marks the interface
    administratively down. If this interface held the default route, hands it
    over to another active physical interface.

    Args:
        netcard (str): interface name, for instance em0.

    Returns:
        bool: True when addresses were flushed and the interface was downed.
    """
    netcard = validate.interface(netcard)
    log_info(f'[Net] Disconnecting wired interface {netcard}')
    was_default = default_card() == netcard
    if not _flush_interface_addresses(netcard):
        log_error(f'[Net] Aborting disconnect of wired interface {netcard}')
        return False
    down_res = _run('ifconfig', netcard, 'down')
    if down_res.returncode != 0:
        log_error(
            f'[Net] Failed to bring down wired interface {netcard} '
            f'(rc={down_res.returncode}): {down_res.stderr.strip()}'
        )
        return False
    if was_default and default_card() is None:
        _failover_default_route(netcard)
    return True


def restart_card_network(netcard):
    """Restart one interface through rc.

    Args:
        netcard (str): interface name, for instance em0.
    """
    _run('service', 'netif', 'restart', netcard)


def restart_routing_and_dhcp(netcard):
    """Rebuild the routing table, then renew the lease on one interface.

    Args:
        netcard (str): interface name to restart dhclient on.
    """
    _run('service', 'routing', 'restart')
    _run('service', 'dhclient', 'restart', netcard)


def start_static_network(netcard, inet, netmask, defaultrouter=None):
    """Put a static IPv4 address on an interface without flushing other routes.

    Avoids `service routing restart`, which flushes the entire routing table
    and would remove an existing default route on another interface when this
    interface is configured without a gateway.

    Args:
        netcard (str): interface name, for instance em0.
        inet (str): IPv4 address in dotted-decimal form.
        netmask (str): netmask in dotted-decimal form.
        defaultrouter (str or None): optional IPv4 default gateway to install.
            When omitted or empty, any existing default route is preserved.
    """
    _run('ifconfig', netcard, 'inet', inet, 'netmask', netmask)
    if defaultrouter:
        _run('route', 'delete', '-inet', 'default')
        _run('route', 'add', '-inet', 'default', defaultrouter)


# IPv6 configuration functions

def start_static_ipv6_network(netcard, inet6, prefixlen, defaultrouter=None):
    """Configure a static IPv6 address on an interface without flushing routes.

    Args:
        netcard (str): interface name, for instance em0.
        inet6 (str): IPv6 address.
        prefixlen (str or int): prefix length, for instance 64.
        defaultrouter (str or None): optional IPv6 default gateway to install.
            When omitted or empty, existing default routes are preserved.
    """
    _run('ifconfig', netcard, 'inet6', inet6, 'prefixlen', str(prefixlen))
    if defaultrouter:
        _run('route', 'delete', '-inet6', 'default')
        _run('route', 'add', '-inet6', 'default', defaultrouter)


def enable_slaac(netcard):
    """Turn on stateless address autoconfiguration for an interface.

    accept_rtadv is cleared first so the interface starts from a known
    state, then set, then router advertisements are solicited.

    Args:
        netcard (str): interface name, for instance em0.
    """
    # First disable, then re-enable to ensure clean state
    _run('ifconfig', netcard, 'inet6', '-accept_rtadv')
    sleep(0.5)
    # Enable accept_rtadv for SLAAC
    _run('ifconfig', netcard, 'inet6', 'accept_rtadv')
    # Start rtsold to solicit router advertisements
    _run('rtsol', netcard)


def disable_slaac(netcard):
    """Turn off stateless address autoconfiguration for an interface.

    Args:
        netcard (str): interface name, for instance em0.
    """
    _run('ifconfig', netcard, 'inet6', '-accept_rtadv')


def start_network_card(netcard):
    """Bring one wired interface up and restore its configured addressing.

    Runs `service netif start` so both DHCP/SLAAC and static IPv4/IPv6
    configurations declared in rc.conf are restored cleanly after
    stop_network_card() flushed the interface's addresses. For static
    configurations, `service routing start` restores default and static
    routes without flushing unrelated active interfaces.

    Args:
        netcard (str): interface name, for instance em0.

    Returns:
        bool: True when all interface setup commands succeeded, False when
            any command exited unsuccessfully.
    """
    netcard = validate.interface(netcard)
    log_info(f'[Net] Connecting wired interface {netcard}')
    netif_res = _run('service', 'netif', 'start', netcard)
    if netif_res.returncode != 0:
        log_error(
            f'[Net] Failed to start wired interface {netcard} '
            f'(rc={netif_res.returncode}): {netif_res.stderr.strip()}'
        )
        return False
    if _is_disabled(_ifconfig(netcard)):
        up_res = _run('ifconfig', netcard, 'up')
        if up_res.returncode != 0:
            log_error(
                f'[Net] Failed to bring up wired interface {netcard} '
                f'(rc={up_res.returncode}): {up_res.stderr.strip()}'
            )
            return False

    ok = True
    rc_nic = validate.rc_conf_interface(netcard)
    v4_cfg = _rc_conf_value(f'ifconfig_{rc_nic}')
    v6_cfg = _rc_conf_value(f'ifconfig_{rc_nic}_ipv6')
    static_v4, static_v6 = _rc_static_addresses(rc_nic, v4_cfg, v6_cfg)
    if static_v4 or static_v6:
        route_res = _run('service', 'routing', 'start')
        if route_res.returncode != 0:
            log_error(
                f'[Net] Failed to restore routing for {netcard} '
                f'(rc={route_res.returncode}): {route_res.stderr.strip()}'
            )
            ok = False
    if 'DHCP' in v4_cfg.upper() \
            and not _extract_interface_addresses(_ifconfig(netcard))[0]:
        dhcp_res = _run('service', 'dhclient', 'quietstart', netcard)
        if dhcp_res.returncode != 0:
            log_error(
                f'[Net] Failed to start dhclient on {netcard} '
                f'(rc={dhcp_res.returncode}): {dhcp_res.stderr.strip()}'
            )
            ok = False
    return ok


def disconnect_wifi(wifi_card):
    """Drop the current wireless association, flush IPs, and stay disconnected.

    `disconnect` stays disconnected until a network is selected. Downing the
    interface does not: the daemon rejoins as soon as it comes back up.
    Stopping dhclient and removing assigned addresses ensures `ifconfig`
    does not retain stale IPv4 or global IPv6 addresses while disconnected.

    Args:
        wifi_card (str): wireless interface name, for instance wlan0.

    Returns:
        bool: True when the daemon disconnected and all addresses were flushed.
    """
    wifi_card = validate.interface(wifi_card)
    _cancel_wifi_connection(wifi_card)
    with _card_lock(wifi_card):
        log_info(f'[WiFi] Disconnecting wireless interface {wifi_card}')
        was_default = default_card() == wifi_card
        daemon_disconnected = wpa_cli(wifi_card, 'disconnect') is not None
        if not daemon_disconnected:
            log_error(
                f'[WiFi] wpa_supplicant did not accept disconnect on {wifi_card}; '
                f'proceeding with address cleanup'
            )
        addresses_flushed = _flush_interface_addresses(wifi_card)
        if not addresses_flushed:
            log_error(f'[WiFi] Failed to flush addresses on {wifi_card}')
        if addresses_flushed and was_default and default_card() is None:
            _failover_default_route(wifi_card)
        return daemon_disconnected and addresses_flushed


def disable_wifi(wifi_card):
    """Take a wireless interface down and flush its IP addresses.

    Never stops or restarts wpa_supplicant; stops dhclient, removes assigned
    addresses, and marks the interface down.

    Args:
        wifi_card (str): wireless interface name, for instance wlan0.

    Returns:
        bool: True when addresses were flushed and the interface was downed.
    """
    wifi_card = validate.interface(wifi_card)
    _cancel_wifi_connection(wifi_card)
    with _card_lock(wifi_card):
        log_info(f'[WiFi] Disabling wireless interface {wifi_card}')
        was_default = default_card() == wifi_card
        if not _flush_interface_addresses(wifi_card):
            log_error(f'[WiFi] Aborting disable of wireless interface {wifi_card}')
            return False
        down_res = _run('ifconfig', wifi_card, 'down')
        if down_res.returncode != 0:
            log_error(
                f'[WiFi] Failed to bring down wireless interface {wifi_card} '
                f'(rc={down_res.returncode}): {down_res.stderr.strip()}'
            )
            return False
        if was_default and default_card() is None:
            _failover_default_route(wifi_card)
        return True


def restore_wifi_network(
    wifi_card, start_dhcp=True, expected_ssid=None, cancel_event=None
):
    """Restore IPv4/IPv6 addressing on a wireless card without touching wpa_supplicant.

    Re-applies static IPv4/IPv6 addresses (and static routing) declared in
    rc.conf after disconnect_wifi() or disable_wifi() flushed them. When
    start_dhcp is True and the interface uses DHCP without an IPv4 address
    yet, ensures dhclient is running. When the interface uses SLAAC
    (accept_rtadv) without a global IPv6 address yet, solicits router
    advertisements via rtsol.

    Serialized per interface with disconnect_wifi() and disable_wifi() so a
    connection worker cannot re-apply addresses after the user disconnects or
    disables the card.

    Args:
        wifi_card (str): wireless interface name, for instance wlan0.
        start_dhcp (bool): True to ensure dhclient is running on DHCP
            interfaces after enabling or associating.
        expected_ssid (str or None): when given, verify the interface is still
            associated with this SSID before restoring addresses.
        cancel_event (threading.Event or None): when set, abort restoration
            because a disconnect, disable, or newer connection superseded it.

    Returns:
        bool: True when restoration proceeded, False if skipped because the
            interface was disabled, disconnected, or cancelled.
    """
    wifi_card = validate.interface(wifi_card)
    with _card_lock(wifi_card):
        if cancel_event is not None and cancel_event.is_set():
            log_debug(
                f'[WiFi] Skipping network restore on {wifi_card}: '
                f'connection attempt was cancelled'
            )
            return False
        iftext = _ifconfig(wifi_card)
        if _is_disabled(iftext):
            log_debug(f'[WiFi] Skipping network restore on disabled interface {wifi_card}')
            return False
        status = wpa_status(wifi_card)
        if status.get('wpa_state') != 'COMPLETED':
            log_debug(
                f'[WiFi] Skipping network restore on {wifi_card}: '
                f'interface is not associated (wpa_state={status.get("wpa_state")})'
            )
            return False
        if expected_ssid is not None and status.get('ssid') != expected_ssid:
            log_debug(
                f'[WiFi] Skipping network restore on {wifi_card}: '
                f'interface is no longer connected to "{expected_ssid}"'
            )
            return False

        rc_nic = validate.rc_conf_interface(wifi_card)
        v4_cfg = _rc_conf_value(f'ifconfig_{rc_nic}')
        v6_cfg = _rc_conf_value(f'ifconfig_{rc_nic}_ipv6')
        static_v4, static_v6 = _rc_static_addresses(rc_nic, v4_cfg, v6_cfg)

        ipv4_addrs, ipv6_addrs = _extract_interface_addresses(iftext)
        restored = True
        restored_static = False
        if start_dhcp and 'DHCP' in v4_cfg.upper() and not ipv4_addrs:
            log_debug(f'[WiFi] Ensuring dhclient is running on {wifi_card}')
            dhcp_res = _run('service', 'dhclient', 'quietstart', wifi_card)
            if dhcp_res.returncode != 0:
                log_error(
                    f'[WiFi] Failed to start dhclient on {wifi_card} '
                    f'(rc={dhcp_res.returncode}): {dhcp_res.stderr.strip()}'
                )
                restored = False

        for addr, netmask, is_alias in static_v4:
            log_debug(f'[WiFi] Restoring static IPv4 {addr}/{netmask} on {wifi_card}')
            cmd = ['ifconfig', wifi_card, 'inet', addr, 'netmask', netmask]
            if is_alias:
                cmd.append('alias')
            res = _run(*cmd)
            if res.returncode != 0:
                log_error(
                    f'[WiFi] Failed to restore static IPv4 {addr}/{netmask} on {wifi_card} '
                    f'(rc={res.returncode}): {res.stderr.strip()}'
                )
                restored = False
            else:
                restored_static = True

        for addr6, prefixlen, is_alias in static_v6:
            log_debug(f'[WiFi] Restoring static IPv6 {addr6}/{prefixlen} on {wifi_card}')
            cmd = ['ifconfig', wifi_card, 'inet6', addr6, 'prefixlen', prefixlen]
            if is_alias:
                cmd.append('alias')
            res = _run(*cmd)
            if res.returncode != 0:
                log_error(
                    f'[WiFi] Failed to restore static IPv6 {addr6}/{prefixlen} on {wifi_card} '
                    f'(rc={res.returncode}): {res.stderr.strip()}'
                )
                restored = False
            else:
                restored_static = True

        static_v6_addrs = {addr6 for addr6, _, _ in static_v6}
        has_slaac_v6 = any(a not in static_v6_addrs for a in ipv6_addrs)
        if 'accept_rtadv' in v6_cfg.lower() and not has_slaac_v6:
            log_debug(f'[WiFi] Soliciting IPv6 router advertisements on {wifi_card}')
            rtadv_res = _run('ifconfig', wifi_card, 'inet6', 'accept_rtadv')
            if rtadv_res.returncode != 0:
                log_error(
                    f'[WiFi] Failed to enable accept_rtadv on {wifi_card} '
                    f'(rc={rtadv_res.returncode}): {rtadv_res.stderr.strip()}'
                )
                restored = False
            else:
                rtsol_res = _run('rtsol', wifi_card)
                if rtsol_res.returncode != 0:
                    log_error(
                        f'[WiFi] Failed to solicit IPv6 router advertisements on {wifi_card} '
                        f'(rc={rtsol_res.returncode}): {rtsol_res.stderr.strip()}'
                    )
                    restored = False

        if restored_static:
            route_res = _run('service', 'routing', 'start')
            if route_res.returncode != 0:
                log_error(
                    f'[WiFi] Failed to restore routing for {wifi_card} '
                    f'(rc={route_res.returncode}): {route_res.stderr.strip()}'
                )
                restored = False
        return restored


def enable_wifi(wifi_card):
    """Bring a wireless interface up and restore addressing if associated.

    No scan here: the refresh loop requests one on its own clock. Addressing
    is only restored when wpa_supplicant reports an active association
    (`wpa_state == COMPLETED`), so an enabled but disconnected interface is
    never left with stale static addresses or solicited routes.

    Args:
        wifi_card (str): wireless interface name, for instance wlan0.

    Returns:
        bool: True when the interface was brought up (and addressing was
            restored if already associated), False on failure.
    """
    wifi_card = validate.interface(wifi_card)
    with _card_lock(wifi_card):
        log_info(f'[WiFi] Enabling wireless interface {wifi_card}')
        up_res = _run('ifconfig', wifi_card, 'up')
        if up_res.returncode != 0:
            log_error(
                f'[WiFi] Failed to bring up wireless interface {wifi_card} '
                f'(rc={up_res.returncode}): {up_res.stderr.strip()}'
            )
            return False
        if wpa_status(wifi_card).get('wpa_state') != 'COMPLETED':
            log_debug(
                f'[WiFi] Wireless interface {wifi_card} enabled; deferring '
                f'address restoration until associated'
            )
            return True
        return restore_wifi_network(wifi_card, start_dhcp=True)


def wpa_cli(wifi_card, *args):
    """
    Ask wpa_supplicant something through its control socket.

    Args:
        wifi_card (str): wireless interface name, which selects the socket.
        *args (str): the wpa_cli command and its arguments, for instance
            'status', or 'set_network', '0', 'ssid', '"name"'.

    Returns:
        str or None: what the daemon answered, or None when it is not
            running, has no control socket, or refused the command with FAIL.
    """
    # -p is where wpa_supplicant exposes its control sockets, one per
    # interface.
    command = ['wpa_cli', '-p', '/var/run/wpa_supplicant',
               '-i', wifi_card] + list(args)
    try:
        out = check_output(
            command,
            stderr=DEVNULL,
            universal_newlines=True,
            timeout=5
        )
    except (CalledProcessError, TimeoutExpired, OSError):
        return None
    if out.startswith('FAIL'):
        return None
    return out


def _printf_decode(text):
    """
    Undo the escaping wpa_supplicant applies to an SSID on its way out.

    The daemon prints every SSID through printf_encode(), so quotes and
    backslashes come back doubled and non-ASCII bytes as \\xHH. Comparing
    that against a plain string silently fails to match.

    Args:
        text (str): one SSID exactly as status, list_networks or
            scan_results printed it.

    Returns:
        str: the real name. Invalid UTF-8 becomes the replacement character
            rather than raising; a beacon can hold anything.
    """
    simple = {'"': 0x22, '\\': 0x5c, 'e': 0x1b, 'n': 0x0a, 'r': 0x0d,
              't': 0x09}
    out = bytearray()
    index = 0
    while index < len(text):
        char = text[index]
        if char != '\\' or index + 1 >= len(text):
            out.extend(char.encode('utf-8'))
            index += 1
            continue
        marker = text[index + 1]
        if marker in simple:
            out.append(simple[marker])
            index += 2
        elif marker == 'x' and index + 3 < len(text):
            out.append(int(text[index + 2:index + 4], 16))
            index += 4
        else:
            out.extend(char.encode('utf-8'))
            index += 1
    return out.decode('utf-8', 'replace')


def _parse_key_values(text):
    """
    Turn wpa_cli's key=value output into a dict.

    Args:
        text (str): output from a command such as status or bss.

    Returns:
        dict: every key=value line, whitespace stripped. Lines without an
            equals sign are ignored, which is what the leading 'Selected
            interface' banner is.
    """
    values = {}
    for line in text.splitlines():
        key, sep, value = line.partition('=')
        if sep:
            values[key.strip()] = value.strip()
    return values


def wpa_status(wifi_card):
    """
    Ask wpa_supplicant what it is currently doing.

    Args:
        wifi_card (str): wireless interface name.

    Returns:
        dict: the fields of `wpa_cli status`, among them wpa_state, ssid,
            bssid, id, key_mgmt and ip_address. Empty when the daemon cannot
            be reached, so callers use .get() rather than testing for None.
    """
    out = wpa_cli(wifi_card, 'status')
    if out is None:
        return {}
    values = _parse_key_values(out)
    if 'ssid' in values:
        values['ssid'] = _printf_decode(values['ssid'])
    return values


def wpa_daemon_available(wifi_card):
    """Return True when wpa_supplicant's control socket answers on wifi_card."""
    return wpa_cli(wifi_card, 'ping') is not None


def wpa_conf_networks(conf_path=None):
    """Return saved SSIDs parsed from ``wpa_supplicant.conf``, or None if unreadable.

    Used as a read-only fallback when ``wpa_supplicant`` is stopped or its
    control socket is unavailable so callers do not confuse an unreachable
    daemon with an empty saved-network list.
    """
    path = conf_path or _WPA_SUPPLICANT_CONF
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            lines = fh.readlines()
    except OSError:
        return None

    ssids = []
    in_network = False
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        if not in_network:
            if line.startswith('network') and '{' in line:
                in_network = True
            continue
        if line.startswith('}'):
            in_network = False
            continue
        key, sep, value = line.partition('=')
        if not sep or key.strip() != 'ssid':
            continue
        val = value.strip()
        if val.startswith('P"') and val.endswith('"') and len(val) >= 3:
            ssid = _printf_decode(val[2:-1])
        elif val.startswith('"') and val.endswith('"') and len(val) >= 2:
            ssid = val[1:-1]
        elif val and len(val) % 2 == 0 and all(c in hexdigits for c in val):
            ssid = bytes.fromhex(val).decode('utf-8', 'replace')
        else:
            ssid = val
        if ssid and ssid not in ssids:
            ssids.append(ssid)
    return ssids


def wpa_networks(wifi_card):
    """
    List the saved networks the running daemon knows about.

    Asking the daemon rather than parsing wpa_supplicant.conf means the two
    cannot disagree about which networks exist or how a name was spelled.

    Args:
        wifi_card (str): wireless interface name.

    Returns:
        list[dict]: one dict per saved network with 'id', 'ssid', 'bssid' and
            'flags'. Empty when the daemon cannot be reached.
    """
    out = wpa_cli(wifi_card, 'list_networks')
    if out is None:
        return []
    networks = []
    # network id / ssid / bssid / flags, one network per line after a header
    for line in out.splitlines()[1:]:
        fields = line.split('\t')
        if len(fields) > 3:
            networks.append({
                'id': fields[0].strip(),
                'ssid': _printf_decode(fields[1]),
                'bssid': fields[2],
                'flags': fields[3],
            })
    return networks


_WPA_SUPPLICANT_CONF = '/etc/wpa_supplicant.conf'
_WPA_SUPPLICANT_TEMPLATE = '/usr/local/share/networkmgr/wpa_supplicant.conf'
_DEFAULT_WPA_GLOBALS = (
    'ctrl_interface=/var/run/wpa_supplicant',
    'ctrl_interface_group=operator',
    'update_config=1',
    'pmf=1',
    'autoscan=exponential:3:300',
)


def _atomic_write_text(path, content, mode=0o600):
    """Write text to ``path`` via a temporary file and atomic replace."""
    directory = os.path.dirname(os.path.abspath(path))
    prefix = f'.{os.path.basename(path)}.'
    fd, tmp_path = tempfile.mkstemp(prefix=prefix, dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            os.fchmod(fh.fileno(), mode)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _ensure_wpa_supplicant_conf():
    """Ensure /etc/wpa_supplicant.conf exists with the required globals."""
    template_lines = list(_DEFAULT_WPA_GLOBALS)
    if os.path.isfile(_WPA_SUPPLICANT_TEMPLATE):
        try:
            with open(_WPA_SUPPLICANT_TEMPLATE, 'r', encoding='utf-8') as fh:
                parsed = [
                    line.strip()
                    for line in fh
                    if line.strip() and not line.strip().startswith('#') and '=' in line
                ]
                if parsed:
                    template_lines = parsed
        except OSError:
            pass

    if not os.path.exists(_WPA_SUPPLICANT_CONF):
        try:
            _atomic_write_text(
                _WPA_SUPPLICANT_CONF,
                '\n'.join(template_lines) + '\n',
                mode=0o600,
            )
            return True
        except OSError as exc:
            log_error(f'[WiFi] Could not create {_WPA_SUPPLICANT_CONF}: {exc}')
            return False

    try:
        with open(_WPA_SUPPLICANT_CONF, 'r', encoding='utf-8', errors='replace') as fh:
            current = fh.read()
        present = set()
        updated = False
        in_block = False
        new_lines = []
        for raw_line in current.splitlines(keepends=True):
            stripped = raw_line.strip()
            if not in_block and stripped.endswith('{'):
                in_block = True
                new_lines.append(raw_line)
                continue
            if in_block:
                if stripped.startswith('}'):
                    in_block = False
                new_lines.append(raw_line)
                continue
            if stripped and not stripped.startswith('#') and '=' in stripped:
                key, val = stripped.split('=', 1)
                key = key.strip()
                val = val.strip()
                present.add(key)
                if key == 'update_config' and val != '1':
                    ending = '\n' if raw_line.endswith('\n') else ''
                    new_lines.append(f'update_config=1{ending}')
                    updated = True
                    continue
            new_lines.append(raw_line)
        missing = [
            line for line in template_lines
            if line.split('=', 1)[0].strip() not in present
        ]
        if missing or updated:
            body = ''.join(new_lines)
            if missing:
                body = '\n'.join(missing) + '\n' + body
            _atomic_write_text(_WPA_SUPPLICANT_CONF, body, mode=0o600)
        return True
    except OSError as exc:
        log_error(f'[WiFi] Could not update {_WPA_SUPPLICANT_CONF}: {exc}')
        return False


_WPA_AUTOSTART_ATTEMPTED = set()


def ensure_wpa_supplicant(
    wifi_card, timeout=5, cancel_event=None, deadline=None, bring_up=False
):
    """Ensure wpa_supplicant is running and answering on wifi_card.

    When a wireless driver did not get initialized by devd/setup-nic.py (for
    instance because /etc/wpa_supplicant.conf was missing), this creates the
    configuration with the required control-socket globals and starts
    ``wpa_supplicant`` for ``wifi_card``.

    Args:
        wifi_card (str): wireless interface name.
        timeout (float): maximum seconds to spend starting the daemon when
            ``deadline`` is not provided.
        cancel_event (threading.Event or None): optional event that aborts
            startup promptly when set.
        deadline (float or None): optional monotonic deadline bounding all
            startup commands and polling.
        bring_up (bool): when False (default), refuse to start the daemon or
            bring up a deliberately disabled interface so operations like
            forgetting a saved network preserve its disabled state.

    Returns:
        bool: True when wpa_supplicant is running (or was started).
    """
    wifi_card = validate.interface(wifi_card)
    if deadline is None:
        deadline = monotonic() + timeout
    if cancel_event is not None and cancel_event.is_set():
        return False
    if wpa_cli(wifi_card, 'ping') is not None:
        return True
    if monotonic() >= deadline:
        return False
    if os.geteuid() != 0:
        log_error(
            f'[WiFi] Cannot start wpa_supplicant on {wifi_card}: '
            'NetworkMgr must run as root (sudo networkmgr)'
        )
        return False
    if _is_disabled(_ifconfig(wifi_card)):
        if not bring_up:
            log_debug(
                f'[WiFi] Refusing to start wpa_supplicant on disabled '
                f'interface {wifi_card}'
            )
            return False
        if _run_cancellable(
            'ifconfig', wifi_card, 'up',
            deadline=deadline, cancel_event=cancel_event
        ) is None:
            return False
    if not _ensure_wpa_supplicant_conf():
        return False
    try:
        os.makedirs('/var/run/wpa_supplicant', mode=0o755, exist_ok=True)
    except OSError as exc:
        log_error(f'[WiFi] Could not create /var/run/wpa_supplicant: {exc}')
        return False

    if cancel_event is not None and cancel_event.is_set():
        return False
    if monotonic() >= deadline:
        return False

    log_info(f'[WiFi] Starting wpa_supplicant on {wifi_card}')
    service_bin = '/usr/sbin/service' if os.path.exists('/usr/sbin/service') else 'service'
    res = _run_cancellable(
        service_bin, 'wpa_supplicant', 'onestart', wifi_card,
        deadline=deadline, cancel_event=cancel_event
    )
    if res is None:
        if cancel_event is None or not cancel_event.is_set():
            log_error(
                f'[WiFi] service wpa_supplicant onestart {wifi_card} timed out'
            )
        return False
    if res.returncode != 0:
        log_error(
            f'[WiFi] service wpa_supplicant onestart {wifi_card} '
            f'failed (rc={res.returncode}): {res.stderr.strip() or res.stdout.strip()}'
        )
        wpa_bin = (
            '/usr/sbin/wpa_supplicant'
            if os.path.exists('/usr/sbin/wpa_supplicant')
            else 'wpa_supplicant'
        )
        pidfile = f'/var/run/wpa_supplicant/{wifi_card}.pid'
        fallback = _run_cancellable(
            wpa_bin, '-B', '-i', wifi_card,
            '-c', _WPA_SUPPLICANT_CONF, '-D', 'bsd', '-P', pidfile,
            deadline=deadline, cancel_event=cancel_event
        )
        if fallback is None:
            if cancel_event is None or not cancel_event.is_set():
                log_error(
                    f'[WiFi] Direct wpa_supplicant start on {wifi_card} timed out'
                )
            return False
        if fallback.returncode != 0:
            log_error(
                f'[WiFi] Direct wpa_supplicant start on {wifi_card} '
                f'failed (rc={fallback.returncode}): '
                f'{fallback.stderr.strip() or fallback.stdout.strip()}'
            )
            return False

    poll_deadline = min(deadline, monotonic() + 2.0)
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return False
        if wpa_cli(wifi_card, 'ping') is not None:
            return True
        remaining = poll_deadline - monotonic()
        if remaining <= 0:
            return False
        step = min(0.2, remaining)
        if cancel_event is not None:
            if cancel_event.wait(step):
                return False
        else:
            sleep(step)


def wait_for_daemon(wifi_card, timeout=5, cancel_event=None):
    """
    Wait for wpa_supplicant's control socket to start answering.

    If the daemon is not answering yet and NetworkMgr has root privileges,
    attempts once to ensure ``/etc/wpa_supplicant.conf`` exists and start
    ``wpa_supplicant`` on ``wifi_card``.

    Args:
        wifi_card (str): wireless interface name.
        timeout (int): seconds to keep trying before giving up.
        cancel_event (threading.Event or None): optional event that aborts
            waiting immediately when set.

    Returns:
        bool: True as soon as the daemon answers, False if it never does or
            the wait was cancelled.
    """
    deadline = monotonic() + timeout
    if cancel_event is not None and cancel_event.is_set():
        return False
    if wpa_cli(wifi_card, 'ping') is not None:
        return True
    if _is_disabled(_ifconfig(wifi_card)):
        log_debug(
            f'[WiFi] Skipping wpa_supplicant wait on disabled interface {wifi_card}'
        )
        return False
    if ensure_wpa_supplicant(
        wifi_card, cancel_event=cancel_event, deadline=deadline
    ):
        return True
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return False
        if wpa_cli(wifi_card, 'ping') is not None:
            return True
        remaining = deadline - monotonic()
        if remaining <= 0:
            return False
        step = min(0.25, remaining)
        if cancel_event is not None:
            if cancel_event.wait(step):
                return False
        else:
            sleep(step)


def wpa_reconfigure(wifi_card):
    """
    Make wpa_supplicant re-read wpa_supplicant.conf, dropping unsaved edits.

    Run before this attempt's block is written and before a forget is
    saved, so an edit left in the daemon by an abandoned attempt is not
    persisted with them. Network ids are handed out afresh by this, so
    any id read before it is stale. The daemon deauthenticates on it.

    Args:
        wifi_card (str): wireless interface name.

    Returns:
        bool: True when the daemon accepted the command.
    """
    wifi_card = validate.interface(wifi_card)
    with _card_lock(wifi_card):
        return wpa_cli(wifi_card, 'reconfigure') is not None


def wpa_network_id(wifi_card, ssid):
    """
    Find the daemon's id for a saved network.

    Args:
        wifi_card (str): wireless interface name.
        ssid (str): the network name to look up.

    Returns:
        str or None: the network id, or None when the daemon has no block
            for that name.
    """
    for network in wpa_networks(wifi_card):
        if network['ssid'] == ssid:
            return network['id']
    return None


def enable_all_networks(wifi_card):
    """
    Re-enable every saved network so the card can roam again.

    select_network() disabled the others to pin one; leaving them disabled
    would strand the card, so this must run however the attempt ended.

    Args:
        wifi_card (str): wireless interface name.

    Returns:
        bool: True when the daemon accepted the command.
    """
    return wpa_cli(wifi_card, 'enable_network', 'all') is not None


def connect_to_ssid(ssid, wifi_card, cancel_event=None):
    """
    Join one saved network, and only that one.

    select_network disables every other saved network, so the caller must
    call enable_all_networks() once the attempt has finished either way.
    Serialized with the per-card lock so a pending selection cannot race
    with disconnect_wifi() or disable_wifi().

    Args:
        ssid (str): the network name to join. The daemon must already hold
            a block for it, saved to the file or not.
        wifi_card (str): wireless interface name.
        cancel_event (threading.Event or None): optional cancellation event
            checked before selecting the network.

    Returns:
        bool: True when the daemon accepted the selection, which is the
            start of the attempt and not its outcome. Follow it with
            wait_for_connection().
    """
    wifi_card = validate.interface(wifi_card)
    with _card_lock(wifi_card):
        if cancel_event is not None and cancel_event.is_set():
            return False
        if _is_disabled(_ifconfig(wifi_card)):
            log_debug(
                f'[WiFi] Refusing to select "{ssid}" on disabled interface {wifi_card}'
            )
            return False
        if not wait_for_daemon(wifi_card, cancel_event=cancel_event):
            return False
        if cancel_event is not None and cancel_event.is_set():
            return False
        network_id = wpa_network_id(wifi_card, ssid)
        if network_id is None:
            return False
        if cancel_event is not None and cancel_event.is_set():
            return False
        return wpa_cli(wifi_card, 'select_network', network_id) is not None


def _printf_encode(value):
    """
    Escape a value the way wpa_supplicant's own printf_encode() does.

    The exact inverse of _printf_decode, so a name read back out of the
    daemon can be handed straight back to it.

    Args:
        value (str): the raw text.

    Returns:
        str: printable ASCII, with quotes, backslashes and control
            characters escaped and every other byte written as \\xHH.
    """
    simple = {0x22: '\\"', 0x5c: '\\\\', 0x1b: '\\e', 0x0a: '\\n',
              0x0d: '\\r', 0x09: '\\t'}
    out = []
    for byte in value.encode('utf-8'):
        if byte in simple:
            out.append(simple[byte])
        elif 32 <= byte <= 126:
            out.append(chr(byte))
        else:
            out.append(f'\\x{byte:02x}')
    return ''.join(out)


def _quoted(value):
    """
    Render a value for set_network using wpa_supplicant's escaped form.

    A plain "..." is taken literally, so hand-added backslashes are stored
    as backslashes. P"..." is the form that gets decoded, and keeps the
    command printable ASCII whatever the beacon held.

    Args:
        value (str): the raw value, such as an SSID or an identity.

    Returns:
        str: the value wrapped as P"..." and ready for set_network.
    """
    return f'P"{_printf_encode(value)}"'


def _plain_quoted(value):
    """
    Render a value for the fields that only accept plain quotes.

    wpa_config_parse_psk() takes a quoted passphrase or a hex key and
    nothing else, so psk cannot use P"...". Nothing is escaped: the parser
    reads first quote to last, so an embedded quote survives.

    Args:
        value (str): the raw passphrase.

    Returns:
        str: the passphrase wrapped in double quotes.
    """
    return f'"{value}"'


def wpa_save_config(wifi_card):
    """
    Ask the daemon to write wpa_supplicant.conf, then lock the file down.

    The daemon's own chmod of the temporary file is #ifdef ANDROID, so on
    FreeBSD the rename leaves whatever its umask produced. The file holds
    passphrases, so 0600 has to be put back every time.

    Args:
        wifi_card (str): wireless interface name.

    Returns:
        bool: True when the daemon reported the file written.
    """
    wifi_card = validate.interface(wifi_card)
    with _card_lock(wifi_card):
        if wpa_cli(wifi_card, 'save_config') is None:
            return False
        os.chmod('/etc/wpa_supplicant.conf', 0o600)
        return True


def _save_network(wifi_card, fields, cancel_event=None):
    """
    Create one saved network from a list of fields, in the daemon only.

    Nothing reaches wpa_supplicant.conf here. The caller runs
    wpa_save_config() once the network has actually connected, so a
    passphrase that turns out to be wrong is never written to disk.

    add_network creates the network disabled, so it is enabled here rather
    than at save time; the config writer records the disabled flag and would
    leave a network that never joins after a restart.

    Args:
        wifi_card (str): wireless interface name.
        fields (list[tuple[str, str]]): (name, value) pairs to set, with
            values already quoted where wpa_supplicant expects a string.
        cancel_event (threading.Event or None): optional cancellation event
            checked before mutating daemon state.

    Returns:
        str or None: the new network's id, or None when anything failed. A
            half-built network is removed rather than left behind.
    """
    wifi_card = validate.interface(wifi_card)
    with _card_lock(wifi_card):
        if cancel_event is not None and cancel_event.is_set():
            return None
        if not wait_for_daemon(wifi_card, cancel_event=cancel_event):
            if cancel_event is None or not cancel_event.is_set():
                log_error(f'[WiFi] wpa_supplicant daemon did not answer on {wifi_card}')
            return None
        if cancel_event is not None and cancel_event.is_set():
            return None
        answer = wpa_cli(wifi_card, 'add_network')
        if answer is None:
            log_error(f'[WiFi] wpa_cli add_network failed on {wifi_card}')
            return None
        network_id = answer.strip().splitlines()[-1].strip()
        for name, value in fields:
            if cancel_event is not None and cancel_event.is_set():
                wpa_cli(wifi_card, 'remove_network', network_id)
                return None
            if wpa_cli(wifi_card, 'set_network', network_id, name, value) is None:
                log_error(
                    f'[WiFi] wpa_cli set_network {network_id} {name} failed on {wifi_card}'
                )
                wpa_cli(wifi_card, 'remove_network', network_id)
                return None
        if cancel_event is not None and cancel_event.is_set():
            wpa_cli(wifi_card, 'remove_network', network_id)
            return None
        if wpa_cli(wifi_card, 'enable_network', network_id) is None:
            log_error(f'[WiFi] wpa_cli enable_network {network_id} failed on {wifi_card}')
            wpa_cli(wifi_card, 'remove_network', network_id)
            return None
        return network_id


def _wep_key_value(key):
    """
    Render a WEP key as either a hex value or a quoted ASCII one.

    wpa_supplicant reads a bare wep_key0 as hex and a quoted one as ASCII,
    and requires 5, 13 or 16 bytes either way. So only 10, 26 or 32 hex
    digits can be meant as hex; everything else is ASCII and must be quoted.

    Args:
        key (str): the key exactly as the user typed it.

    Returns:
        str: the key ready for set_network, bare when it is hex and quoted
            when it is ASCII.
    """
    if len(key) in (10, 26, 32) and all(c in hexdigits for c in key):
        return key
    return _quoted(key)


def save_psk_network(ssid, security, pwd, wifi_card, cancel_event=None):
    """
    Save a PSK or WEP network through the daemon.

    Args:
        ssid (str): the network name.
        security (str): the security type from security_from_flags, one of
            WPA2-PSK, WPA-PSK, WPA3-SAE or WEP.
        pwd (str): the passphrase, or the key for a WEP network.
        wifi_card (str): wireless interface name.
        cancel_event (threading.Event or None): optional cancellation event.

    Returns:
        str or None: the new network's id, or None when the save failed.

    Raises:
        ValueError: for a security type this writer does not cover, such as
            enterprise or open, which have their own savers.
    """
    # A WPA2/WPA3 transition network reports SAE alongside PSK and joins
    # perfectly well with a passphrase, so it is saved as RSN here.
    if security in ('WPA2-PSK', 'WPA3-SAE'):
        fields = [
            ('ssid', _quoted(ssid)),
            ('key_mgmt', 'WPA-PSK'),
            ('proto', 'RSN'),
            ('psk', _plain_quoted(pwd)),
        ]
    elif security == 'WPA-PSK':
        fields = [
            ('ssid', _quoted(ssid)),
            ('key_mgmt', 'WPA-PSK'),
            ('proto', 'WPA'),
            ('psk', _plain_quoted(pwd)),
        ]
    elif security == 'WEP':
        fields = [
            ('ssid', _quoted(ssid)),
            ('key_mgmt', 'NONE'),
            ('wep_tx_keyidx', '0'),
            ('wep_key0', _wep_key_value(pwd)),
        ]
    else:
        raise ValueError(f'{security} is not a PSK or WEP network')
    return _save_network(wifi_card, fields, cancel_event=cancel_event)


def update_psk_network(ssid, pwd, wifi_card, cancel_event=None):
    """
    Change the passphrase on a network that is already saved.

    Only the psk field is wrong, so it is replaced in place; deleting and
    re-adding would discard everything else on the block.

    The change is made in the daemon only. The file keeps the old passphrase
    until the new one has connected and the caller runs wpa_save_config(),
    so retyping a password badly cannot destroy one that worked.

    Args:
        ssid (str): the network name, which must already be saved.
        pwd (str): the new passphrase.
        wifi_card (str): wireless interface name.
        cancel_event (threading.Event or None): optional cancellation event.

    Returns:
        bool: True when the daemon took the new passphrase.
    """
    wifi_card = validate.interface(wifi_card)
    with _card_lock(wifi_card):
        if cancel_event is not None and cancel_event.is_set():
            return False
        if not wait_for_daemon(wifi_card, cancel_event=cancel_event):
            return False
        if cancel_event is not None and cancel_event.is_set():
            return False
        network_id = wpa_network_id(wifi_card, ssid)
        if network_id is None:
            return False
        if cancel_event is not None and cancel_event.is_set():
            return False
        if wpa_cli(wifi_card, 'set_network', network_id, 'psk',
                   _plain_quoted(pwd)) is None:
            return False
        if cancel_event is not None and cancel_event.is_set():
            return False
        return wpa_cli(wifi_card, 'enable_network', network_id) is not None


def save_open_network(ssid, wifi_card, cancel_event=None):
    """
    Save an open network through the daemon.

    Args:
        ssid (str): the network name.
        wifi_card (str): wireless interface name.
        cancel_event (threading.Event or None): optional cancellation event.

    Returns:
        str or None: the new network's id, or None when the save failed.
    """
    return _save_network(wifi_card, [
        ('ssid', _quoted(ssid)),
        ('key_mgmt', 'NONE'),
    ], cancel_event=cancel_event)


def _phase2_value(eap_method, phase2):
    """
    Build the phase2 string for an inner authentication method.

    PEAP always takes `auth=`. TTLS accepts only MSCHAPV2, MSCHAP, PAP and
    CHAP after `auth=` (eap_ttls.c refuses to start otherwise), so EAP inner
    methods must go through `autheap=`.

    Args:
        eap_method (str): the outer method, such as PEAP or TTLS.
        phase2 (str): the inner method, one of PHASE2_METHODS.

    Returns:
        str: the phase2 field value, for instance "auth=MSCHAPV2" or
            "autheap=GTC".
    """
    if eap_method == 'TTLS' and phase2 not in ('MSCHAPV2', 'MSCHAP', 'PAP', 'CHAP'):
        return f'autheap={phase2}'
    return f'auth={phase2}'


def save_eap_network(ssid, eap_config, wifi_card, cancel_event=None):
    """
    Save an enterprise (802.1X/EAP) network through the daemon.

    Args:
        ssid (str): the network name.
        eap_config (dict): the credentials collected by the EAP dialog, with
            eap_method, identity, password, phase2, anonymous_identity,
            ca_cert, client_cert, private_key, private_key_passwd and
            domain_suffix_match. Only eap_method and identity are required.
        wifi_card (str): wireless interface name.
        cancel_event (threading.Event or None): optional cancellation event.

    Returns:
        str or None: the new network's id, or None when the save failed.
    """
    eap_method = eap_config.get('eap_method', 'PEAP')
    fields = [
        ('ssid', _quoted(ssid)),
        ('key_mgmt', 'WPA-EAP'),
        ('eap', eap_method),
        ('identity', _quoted(eap_config.get('identity', ''))),
    ]
    anonymous_identity = eap_config.get('anonymous_identity', '')
    if anonymous_identity:
        fields.append(('anonymous_identity', _quoted(anonymous_identity)))
    if eap_method == 'TLS':
        # TLS authenticates with a client certificate rather than a password.
        for name in ('client_cert', 'private_key', 'private_key_passwd'):
            value = eap_config.get(name, '')
            if value:
                fields.append((name, _quoted(value)))
    else:
        fields.append(('password', _quoted(eap_config.get('password', ''))))
        phase2 = eap_config.get('phase2', 'MSCHAPV2')
        if phase2:
            fields.append(
                ('phase2', _quoted(_phase2_value(eap_method, phase2)))
            )
    for name in ('ca_cert', 'domain_suffix_match'):
        value = eap_config.get(name, '')
        if value:
            fields.append((name, _quoted(value)))
    wifi_card = validate.interface(wifi_card)
    with _card_lock(wifi_card):
        if cancel_event is not None and cancel_event.is_set():
            return None
        if not wait_for_daemon(wifi_card, cancel_event=cancel_event):
            return None
        if cancel_event is not None and cancel_event.is_set():
            return None
        # Retyping credentials replaces the block rather than adding a second
        # one, because wpa_network_id returns the lowest id and the retry would
        # otherwise keep selecting the credentials that just failed.
        _remove_networks(wifi_card, ssid)
        if cancel_event is not None and cancel_event.is_set():
            return None
        return _save_network(wifi_card, fields, cancel_event=cancel_event)


def _remove_networks(wifi_card, ssid):
    """
    Drop every saved network with this name from the daemon.

    Nothing is written to disk, so the caller decides whether this is a
    removal or is making room for a replacement block.

    Args:
        wifi_card (str): wireless interface name.
        ssid (str): the network name to remove.

    Returns:
        bool: True when at least one network was removed.
    """
    removed = False
    # Ids shift as networks are removed, so the list is re-read each time.
    while True:
        network_id = wpa_network_id(wifi_card, ssid)
        if network_id is None:
            break
        if wpa_cli(wifi_card, 'remove_network', network_id) is None:
            break
        removed = True
    return removed


def forget_network(ssid, wifi_card):
    """
    Remove every saved network with this name and persist the removal.

    Args:
        ssid (str): the network name to forget.
        wifi_card (str): wireless interface name.

    Returns:
        bool: True when at least one network was removed and written out.
    """
    wifi_card = validate.interface(wifi_card)
    with _card_lock(wifi_card):
        if not wait_for_daemon(wifi_card):
            return False
        if not _remove_networks(wifi_card, ssid):
            return False
        return wpa_save_config(wifi_card)


def ssid_is_saved(ssid, wifi_card):
    """
    Report whether the daemon already holds a network block for a name.

    Asking the daemon rather than reading wpa_supplicant.conf means the two
    cannot disagree about which networks exist or how a name was spelled.

    Args:
        ssid (str): the network name to look for.
        wifi_card (str): wireless interface name.

    Returns:
        bool: True when a saved network carries that name.
    """
    return wpa_network_id(wifi_card, ssid) is not None


def security_from_flags(flags):
    """
    Read the security type out of a scan result's flags.

    PSK is tested before SAE on purpose: a WPA2/WPA3 transition AP
    advertises both as [WPA2-PSK+SAE-CCMP] and joins with a passphrase,
    while SAE needs a wpa_supplicant built with it.

    Args:
        flags (str): the flags column, for instance '[WPA2-PSK-CCMP][ESS]'.

    Returns:
        str: one of WPA2-EAP, WPA-EAP, WPA2-PSK, WPA-PSK, WPA3-SAE, WEP or
            OPEN.
    """
    modern = 'WPA2' in flags or 'RSN' in flags
    if 'EAP' in flags:
        return 'WPA2-EAP' if modern else 'WPA-EAP'
    if 'PSK' in flags:
        return 'WPA2-PSK' if modern else 'WPA-PSK'
    if 'SAE' in flags:
        return 'WPA3-SAE'
    if 'WEP' in flags:
        return 'WEP'
    return 'OPEN'


# Noise readings already taken, keyed by interface. See _noise_floor.
_NOISE_FLOOR = {}


def _noise_floor(wifi_card):
    """
    Return the radio's noise floor, which the scan results do not carry.

    Cached per interface: noise belongs to the radio, not the access point,
    and does not move. A failed reading is deliberately not cached, since
    the BSS table is empty until the first scan completes.

    Args:
        wifi_card (str): wireless interface name.

    Returns:
        int: noise in dBm from the daemon's BSS table, or -95 when the
            driver does not report it.
    """
    if wifi_card in _NOISE_FLOOR:
        return _NOISE_FLOOR[wifi_card]
    out = wpa_cli(wifi_card, 'bss', '0')
    if out:
        noise = _parse_key_values(out).get('noise')
        if noise:
            _NOISE_FLOOR[wifi_card] = int(noise)
            return _NOISE_FLOOR[wifi_card]
    return -95


def request_scan(wifi_card):
    """
    Ask the daemon to scan for access points now.

    Unlike `ifconfig scan` this works as an unprivileged user. It is also the
    only way to force a refresh: reading scan results never triggers one.
    If ``wpa_supplicant`` is not running yet on an enabled wireless card and
    NetworkMgr has root privileges, attempts once to start it so both scanning
    and subsequent connection requests succeed.

    Args:
        wifi_card (str): wireless interface name.

    Returns:
        bool: True when the daemon accepted the request.
    """
    if wpa_cli(wifi_card, 'scan') is not None:
        return True
    if (
        os.geteuid() == 0
        and wifi_card not in _WPA_AUTOSTART_ATTEMPTED
        and not _is_disabled(_ifconfig(wifi_card))
    ):
        _WPA_AUTOSTART_ATTEMPTED.add(wifi_card)
        started = False
        try:
            started = ensure_wpa_supplicant(wifi_card)
        finally:
            if not started:
                _WPA_AUTOSTART_ATTEMPTED.discard(wifi_card)
        if started:
            return wpa_cli(wifi_card, 'scan') is not None
    return False


def request_scan_all():
    """Ask every wireless card to scan.

    Called on the refresh tick and when the menu opens, so the BSS table is
    already warm by the time a submenu is drawn from it.
    """
    for card in nics_list():
        if 'wlan' in card:
            request_scan(card)


_IFCONFIG_SCAN_RE = re.compile(
    r'\b([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})\s+'
    r'(\d+)\s+\S+\s+(-?\d+):(-?\d+)\s+\d+\s+(\S+)\s*(.*)'
)


def _channel_to_frequency(channel):
    """Convert an 802.11 channel number to its center frequency in MHz."""
    if 1 <= channel <= 13:
        return 2407 + channel * 5
    if channel == 14:
        return 2484
    if 32 <= channel <= 196:
        return 5000 + channel * 5
    return 0


def _security_from_ifconfig_ies(caps, ies):
    """Infer the security type from `ifconfig -v <card> list scan` CAPS and IEs."""
    rsn_match = re.search(r'\bRSN<([^>]*)>', ies)
    if rsn_match:
        rsn = rsn_match.group(1).upper()
        if 'PSK' in rsn:
            return 'WPA2-PSK'
        if 'SAE' in rsn:
            return 'WPA3-SAE'
        if '8021X' in rsn or 'EAP' in rsn:
            return 'WPA2-EAP'
        return 'WPA2-PSK'

    wpa_match = re.search(r'\bWPA<([^>]*)>', ies)
    if wpa_match:
        wpa = wpa_match.group(1).upper()
        if 'PSK' in wpa:
            return 'WPA-PSK'
        if '8021X' in wpa or 'EAP' in wpa:
            return 'WPA-EAP'
        return 'WPA-PSK'

    if 'P' in caps:
        return 'WEP'
    return 'OPEN'


def _scan_networks_ifconfig(wifi_card):
    """Fallback scan reader using `ifconfig -v <wifi_card> list scan`.

    Works even when ``wpa_supplicant`` is not running on ``wifi_card`` or its
    control socket is unavailable.
    """
    wifi_card = validate.interface(wifi_card)
    res = _run('ifconfig', '-v', wifi_card, 'list', 'scan', timeout=_QUERY_TIMEOUT)
    if res.returncode != 0 or not res.stdout:
        return {}
    networks = {}
    for line in res.stdout.splitlines()[1:]:
        match = _IFCONFIG_SCAN_RE.search(line)
        if match is None:
            continue
        bssid, chan_s, level_s, noise_s, caps, ies = match.groups()
        ssid = line[:match.start()].strip()
        if not ssid or ssid.endswith('...'):
            ssid_match = re.search(r'\bSSID<([^>]*)>', ies)
            if ssid_match and len(ssid_match.group(1)) > len(ssid):
                ssid = ssid_match.group(1)
        if not ssid:
            continue
        level = int(level_s)
        noise = int(noise_s)
        signal = bar_percent(level, noise)
        if ssid in networks and networks[ssid]['signal'] >= signal:
            continue
        security = _security_from_ifconfig_ies(caps, ies)
        networks[ssid] = {
            'ssid': ssid,
            'bssid': bssid,
            'frequency': _channel_to_frequency(int(chan_s)),
            'level': level,
            'noise': noise,
            'signal': signal,
            'flags': caps,
            'security': security,
            'enterprise': security.endswith('-EAP'),
        }
    return networks


def scan_networks(wifi_card):
    """
    List the access points in range.

    Reads the wpa_supplicant BSS table first. If wpa_supplicant is not running
    or has no cached results yet, falls back to ``ifconfig -v <card> list scan``
    so available wireless networks are still shown.

    Args:
        wifi_card (str): wireless interface name.

    Returns:
        dict: maps each SSID to a record with 'ssid', 'bssid', 'frequency',
            'level', 'noise', 'signal', 'flags', 'security' and 'enterprise'.
            Strongest access point wins; hidden networks are left out.
    """
    out = wpa_cli(wifi_card, 'scan_results')
    networks = {}
    if out is not None:
        noise = _noise_floor(wifi_card)
        # bssid / frequency / signal level / flags / ssid, after a header line
        for line in out.splitlines()[1:]:
            fields = line.split('\t')
            if len(fields) < 5:
                continue
            ssid = _printf_decode(fields[4])
            if not ssid:
                continue
            level = int(fields[2])
            signal = bar_percent(level, noise)
            if ssid in networks and networks[ssid]['signal'] >= signal:
                continue
            flags = fields[3]
            security = security_from_flags(flags)
            networks[ssid] = {
                'ssid': ssid,
                'bssid': fields[0],
                'frequency': int(fields[1]),
                'level': level,
                'noise': noise,
                'signal': signal,
                'flags': flags,
                'security': security,
                'enterprise': security.endswith('-EAP'),
            }
    if not networks:
        return _scan_networks_ifconfig(wifi_card)
    return networks


def wait_for_connection(wifi_card, ssid, timeout=30, cancel_event=None):
    """
    Watch a connection attempt and report whether it joined.

    COMPLETED alone is not success: the daemon still reports the previous
    association for a moment after select_network, so the reported ssid has
    to match the one asked for.

    A refused key cannot be told from a card that never answered. That would
    need wpas_auth_failed() to fire, and on driver_bsd it does not: tested
    2026-09-10 with a knowingly wrong passphrase, every attempt ran the full
    timeout without the network ever being marked TEMP-DISABLED.

    Args:
        wifi_card (str): wireless interface name.
        ssid (str): the network the caller asked to join.
        timeout (int): seconds to wait before giving up.
        cancel_event (threading.Event or None): optional event that aborts
            waiting immediately when set.

    Returns:
        bool: True once the card is joined to ssid, False on timeout or
            cancellation.
    """
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return False
        status = wpa_status(wifi_card)
        if status.get('wpa_state') == 'COMPLETED' and status.get('ssid') == ssid:
            return True
        if cancel_event is not None:
            if cancel_event.wait(0.5):
                return False
        else:
            sleep(0.5)
    return False


def subnet_hex_to_dec(ifconfig_string):
    """
    Rewrite the hexadecimal netmask in an ifconfig line as dotted decimal.

    ifconfig prints `netmask 0xffffff00`, which no one reads at a glance.

    Args:
        ifconfig_string (str): an ifconfig line, normally the `inet ` one.

    Returns:
        str: the same line with the mask as 255.255.255.0. The line is
            returned untouched when it holds no hexadecimal mask, which is
            the case for an interface with no IPv4 address.
    """
    found = re.search('0x.{8}', ifconfig_string)
    if found is None:
        return ifconfig_string
    snethexlist = re.findall('..', found.group(0)[2:])
    snetdec = ".".join(str(int(li, 16)) for li in snethexlist)
    return ifconfig_string.replace(found.group(0), snetdec)


def wait_for_address(card, timeout=5, cancel_event=None):
    """Wait for an interface to hold an IPv4 address.

    Best effort: the caller renews the lease afterwards either way, so a
    timeout here means a slow interface, not a failure.

    Nothing waits on ifconfig's status word. An interface cannot hold a
    leased IPv4 address with the link down, so the address is the only
    thing worth watching, and waiting for "active" was the half that could
    never finish on an unplugged card.

    Args:
        card (str): interface name, for instance em0 or wlan0.
        timeout (int): seconds to wait before giving up.
        cancel_event (threading.Event or None): optional event that aborts
            waiting immediately when set.
    """
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return
        ifoutput = _run('ifconfig', '-f', 'inet:dotted', card).stdout
        if re.search(fr'inet {IP_REGEX}', ifoutput):
            return
        if cancel_event is not None:
            if cancel_event.wait(0.1):
                return
        else:
            sleep(0.1)
