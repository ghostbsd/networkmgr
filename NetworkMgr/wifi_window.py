#!/usr/bin/env python

"""The Wi-Fi Networks window.

A plain window that lists the access points in range and lets the user
connect, disconnect, and switch Wi-Fi on or off, using only the keyboard
and text. It is the same set of actions the tray menu offers, for people
who cannot see or reach the tray icon: it opens from the "NetworkMgr"
entry under Applications -> Internet, from ``networkmgr --show-networks``,
and from the tray menu.

The window belongs to the running tray and hands every action to it, so
passphrase and enterprise dialogs, retries, notifications, and the icon
animation behave exactly as they do from the menu.
"""

import gettext
import threading
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gdk, GLib, Gtk
from NetworkMgr.net_api import (
    network_dictionary,
    request_scan,
    scan_networks,
    wifi_connection_active,
    wifi_connection_ssid,
)

gettext.bindtextdomain('NetworkMgr', '/usr/local/share/locale')
gettext.textdomain('NetworkMgr')
_ = gettext.gettext

# How often the list is rescanned while the window is open.
REFRESH_SECONDS = 10
# A refresh worker still running after this long is abandoned, so a hung
# command can never leave the window stuck. The commands it runs are bounded
# themselves (net_api._QUERY_TIMEOUT, wpa_cli's timeout); this is the
# backstop.
WORKER_TIMEOUT_SECONDS = 30
# A requested scan takes a few seconds to complete, and reading the scan
# table right after asking returns the previous results. The table is read
# right away (instant feedback) and again at these delays, without asking
# for another scan, so the new access points show up as the scan finishes.
SCAN_FOLLOWUP_MS = (2500, 6000)

# ListStore columns.
COL_SSID, COL_SIGNAL_TEXT, COL_SECURITY, COL_STATUS, COL_SIGNAL, COL_NETWORK = range(6)


def raise_window(window):
    """Bring ``window`` to the front and give it focus.

    A plain present() is often refused by the window manager's focus
    stealing prevention (MATE's Marco, xfwm4) when the request does not
    come straight from a click in this window, and the window then opens
    behind the one the user clicked in. Presenting with the X server's
    current time marks the request as newer than that click.
    """
    timestamp = Gdk.CURRENT_TIME
    gdk_window = window.get_window()
    if gdk_window is not None:
        try:
            gi.require_version('GdkX11', '3.0')
            from gi.repository import GdkX11  # pylint: disable=import-outside-toplevel
            if isinstance(gdk_window, GdkX11.X11Window):
                timestamp = GdkX11.x11_get_server_time(gdk_window)
        except (ImportError, ValueError):
            pass
    window.present_with_time(timestamp)


def _security_text(network):
    """Describe a network's security in words a screen reader can speak."""
    security = network.get('security', '')
    if security == 'OPEN':
        return _("Open (no password)")
    if security == 'WPA3-SAE':
        return _("WPA3 (not supported)")
    if network.get('enterprise'):
        return _("%s Enterprise") % security.replace('-EAP', '')
    return security.replace('-PSK', '') or _("Secured")


def _signal_text(signal):
    """Describe signal strength as a percentage and a word.

    bar_percent() is deliberately unclamped for the icon buckets; text
    shown to people stays within 0-100%.
    """
    pct = max(0, min(100, int(signal or 0)))
    if pct > 75:
        quality = _("excellent")
    elif pct > 50:
        quality = _("good")
    elif pct > 25:
        quality = _("fair")
    else:
        quality = _("weak")
    return f"{pct}% ({quality})"


class WifiNetworksWindow(Gtk.Window):
    """List the access points in range and connect to one of them."""

    def __init__(self, tray):
        """
        Args:
            tray (TrayIcon): the running tray, which performs every action.
        """
        super().__init__(title=_("NetworkMgr — Wi-Fi Networks"))
        self.tray = tray
        self.set_default_size(560, 420)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_border_width(12)
        self.set_icon_name('preferences-system-network')
        self.connect('key-press-event', self._on_key_press)
        self.connect('destroy', self._on_destroy)

        self._cards = {}
        self._scan = {}
        # Interface the networks in self._scan were scanned on. The list is
        # only shown, and Connect only enabled, for that interface.
        self._scan_card = None
        # A refresh asked for while one was running: None, or whether it
        # wanted a fresh scan. Serviced when the running one finishes.
        self._pending_refresh = None
        # Generation of the running refresh. A worker whose generation is no
        # longer current (it was abandoned by the watchdog) is ignored.
        self._refresh_gen = 0
        self._watchdog_id = None
        # Pending re-reads of the scan table after a requested scan, and
        # whether that scan may still be running (an empty list then means
        # "not found yet", not "no networks").
        self._followup_ids = []
        self._awaiting_scan = False
        # Interfaces whose scan was asked for (Refresh, F5, adapter change)
        # while a connection attempt was running on them. A scan can
        # disturb an association, so it waits until the attempt ends.
        self._deferred_scans = set()
        self._refreshing = False
        self._timer_id = None
        self._populating = False
        self._destroyed = False

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add(vbox)

        # Interface picker, only meaningful with more than one Wi-Fi card.
        self.card_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        card_label = Gtk.Label.new_with_mnemonic(_("Wi-Fi _interface:"))
        self.card_combo = Gtk.ComboBoxText()
        card_label.set_mnemonic_widget(self.card_combo)
        self.card_combo.connect('changed', self._on_card_changed)
        self.card_row.pack_start(card_label, False, False, 0)
        self.card_row.pack_start(self.card_combo, False, False, 0)
        vbox.pack_start(self.card_row, False, False, 0)

        self.status_label = Gtk.Label(xalign=0)
        self.status_label.set_line_wrap(True)
        self.status_label.set_selectable(True)
        vbox.pack_start(self.status_label, False, False, 0)

        list_label = Gtk.Label.new_with_mnemonic(_("Available _networks:"))
        list_label.set_xalign(0)
        vbox.pack_start(list_label, False, False, 0)

        self.store = Gtk.ListStore(str, str, str, str, int, object)
        self.tree = Gtk.TreeView(model=self.store)
        self.tree.set_search_column(COL_SSID)
        self.tree.set_enable_search(True)
        list_label.set_mnemonic_widget(self.tree)
        for title, col, expand in (
            (_("Network"), COL_SSID, True),
            (_("Signal"), COL_SIGNAL_TEXT, False),
            (_("Security"), COL_SECURITY, False),
            (_("Status"), COL_STATUS, False),
        ):
            renderer = Gtk.CellRendererText()
            column = Gtk.TreeViewColumn(title, renderer, text=col)
            column.set_expand(expand)
            column.set_resizable(True)
            self.tree.append_column(column)
        self.tree.connect('row-activated', self._on_row_activated)
        self.tree.get_selection().connect('changed', self._update_buttons)

        scroll = Gtk.ScrolledWindow()
        scroll.set_shadow_type(Gtk.ShadowType.IN)
        scroll.set_vexpand(True)
        scroll.add(self.tree)
        vbox.pack_start(scroll, True, True, 0)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        vbox.pack_start(buttons, False, False, 0)

        self.connect_btn = Gtk.Button.new_with_mnemonic(_("_Connect"))
        self.connect_btn.set_tooltip_text(_("Connect to the selected network"))
        self.connect_btn.connect('clicked', lambda _w: self._connect_selected())
        buttons.pack_start(self.connect_btn, False, False, 0)

        self.disconnect_btn = Gtk.Button.new_with_mnemonic(_("_Disconnect"))
        self.disconnect_btn.set_tooltip_text(_("Disconnect from the current network"))
        self.disconnect_btn.connect('clicked', self._on_disconnect)
        buttons.pack_start(self.disconnect_btn, False, False, 0)

        self.refresh_btn = Gtk.Button.new_with_mnemonic(_("_Refresh"))
        self.refresh_btn.set_tooltip_text(_("Scan for networks again"))
        self.refresh_btn.connect('clicked', lambda _w: self.refresh(scan=True))
        buttons.pack_start(self.refresh_btn, False, False, 0)

        self.power_btn = Gtk.Button.new_with_mnemonic(_("Turn Wi-Fi _off"))
        self.power_btn.connect('clicked', self._on_power)
        buttons.pack_start(self.power_btn, False, False, 0)

        close_btn = Gtk.Button.new_with_mnemonic(_("C_lose"))
        close_btn.connect('clicked', lambda _w: self.destroy())
        buttons.pack_end(close_btn, False, False, 0)

        settings_btn = Gtk.Button.new_with_mnemonic(_("_Settings..."))
        settings_btn.set_tooltip_text(_("Open the network settings window"))
        settings_btn.connect('clicked', lambda _w: self.tray.open_settings_window(None))
        buttons.pack_end(settings_btn, False, False, 0)

        self.status_label.set_text(_("Looking for Wi-Fi networks..."))
        self._update_buttons()
        self._timer_id = GLib.timeout_add_seconds(REFRESH_SECONDS, self._on_timer)
        self.refresh(scan=True)

    # ----------------------------------------------------------- refreshing

    def _selected_card(self):
        return self.card_combo.get_active_id()

    def refresh(self, scan=False):
        """Re-read interface state and scan results on a worker thread.

        Args:
            scan (bool): True to ask wpa_supplicant for a fresh scan first.
        """
        if self._refreshing:
            # Do not drop it: the selection may have changed since the
            # running refresh started.
            self._pending_refresh = bool(self._pending_refresh) or scan
            return
        self._refreshing = True
        self._refresh_gen += 1
        gen = self._refresh_gen
        self._watchdog_id = GLib.timeout_add_seconds(
            WORKER_TIMEOUT_SECONDS, self._on_refresh_timeout, gen
        )
        card = self._selected_card()
        if scan and self._busy(card):
            # Never scan in the middle of an association; scan after it.
            self._deferred_scans.add(card)
            scan = False
        scanned = {'requested': False}

        def _worker():
            cards = {}
            results = {}
            target = None
            error = None
            try:
                info = network_dictionary()
                cards = {
                    name: data for name, data in info.get('cards', {}).items()
                    if 'wlan' in name
                }
                target = card if card in cards else next(iter(sorted(cards)), None)
                if target and cards[target]['state'].get('connection') != 'Disabled':
                    if scan:
                        scanned['requested'] = bool(request_scan(target))
                    results = scan_networks(target)
            except Exception as err:  # pylint: disable=broad-except
                error = str(err) or err.__class__.__name__
            finally:
                GLib.idle_add(self._apply_refresh, gen, cards, results, target,
                              error, scanned['requested'])

        threading.Thread(target=_worker, daemon=True).start()

    def _busy(self, card=None):
        """True while a connection attempt is running on the selected adapter.

        An attempt on another Wi-Fi adapter does not count: this adapter's
        controls stay usable.

        Args:
            card (str or None): the adapter to ask about; the selected one
                when None.
        """
        card = card or self._selected_card()
        return card is not None and wifi_connection_active(card)

    def _on_timer(self):
        # A scan in the middle of an association can disturb it; refresh()
        # holds it back while one runs. Otherwise this scan also covers a
        # deferred one.
        if not self._busy():
            self._deferred_scans.discard(self._selected_card())
        self.refresh(scan=True)
        return True

    def _end_refresh(self):
        self._refreshing = False
        if self._watchdog_id is not None:
            GLib.source_remove(self._watchdog_id)
            self._watchdog_id = None

    def _service_pending(self):
        pending = self._pending_refresh
        self._pending_refresh = None
        if pending is not None:
            self.refresh(scan=pending)

    def _on_refresh_timeout(self, gen):
        """Abandon a refresh worker that has not finished in time."""
        self._watchdog_id = None
        if self._destroyed or gen != self._refresh_gen or not self._refreshing:
            return False
        # Its result, if it ever comes, is now stale and will be ignored.
        self._refresh_gen += 1
        self._refreshing = False
        self.status_label.set_text(
            _("Reading the Wi-Fi state timed out. Trying again shortly...")
        )
        self._service_pending()
        return False

    def _cancel_followups(self):
        for source_id in self._followup_ids:
            GLib.source_remove(source_id)
        self._followup_ids = []

    def _schedule_scan_followups(self):
        """Re-read the scan table while the scan just requested completes."""
        self._cancel_followups()
        self._awaiting_scan = True
        last = len(SCAN_FOLLOWUP_MS) - 1

        def _followup(index):
            self._followup_ids = self._followup_ids[1:]
            if index == last:
                # After this read an empty list really means no networks.
                self._awaiting_scan = False
            self.refresh(scan=False)
            return False

        self._followup_ids = [
            GLib.timeout_add(delay, _followup, index)
            for index, delay in enumerate(SCAN_FOLLOWUP_MS)
        ]

    def _apply_refresh(self, gen, cards, results, scan_card, error=None,
                       scan_requested=False):
        """Show a worker's results, if they still match the selection.

        Args:
            gen (int): the refresh generation the worker belongs to.
            cards (dict): Wi-Fi interfaces and their state.
            results (dict): scan results read from ``scan_card``.
            scan_card (str or None): the interface the worker scanned.
            error (str or None): why the worker failed, if it did.
            scan_requested (bool): the worker asked for a fresh scan, whose
                results are not in ``results`` yet.
        """
        if gen != self._refresh_gen:
            # Abandoned by the watchdog; a newer refresh owns the window.
            return False
        self._end_refresh()
        if self._destroyed:
            return False
        if error is not None:
            # Keep what is shown; say the refresh failed. The timer retries.
            self.status_label.set_text(
                _("Could not read the Wi-Fi state: %s") % error
            )
            self._service_pending()
            return False
        self._cards = cards
        self._populate_cards()
        selected = self._selected_card()
        if scan_card is not None and scan_card == selected:
            self._scan = results
            self._scan_card = scan_card
        elif self._scan_card != selected:
            # Results for another adapter: never show them as this one's.
            self._scan = {}
            self._scan_card = None
        if scan_requested and scan_card is not None and scan_card == selected:
            self._schedule_scan_followups()
        self._populate_networks()
        pending = self._pending_refresh
        self._pending_refresh = None
        if pending is not None or (selected is not None and scan_card != selected):
            self.refresh(scan=bool(pending) or scan_card != selected)
        return False

    def _populate_cards(self):
        current = self._selected_card()
        names = sorted(self._cards)
        existing = [row[1] for row in self.card_combo.get_model() or []]
        self._populating = True
        try:
            if existing != names:
                self.card_combo.remove_all()
                for name in names:
                    self.card_combo.append(name, name)
            if names:
                self.card_combo.set_active_id(current if current in names else names[0])
        finally:
            self._populating = False
        self.card_row.set_visible(len(names) > 1)

    def _current_state(self):
        card = self._selected_card()
        if not card or card not in self._cards:
            return None, {}
        return card, self._cards[card]

    def _populate_networks(self):
        card, data = self._current_state()
        selected_ssid = self._selected_ssid()
        self.store.clear()

        if card is None:
            self.status_label.set_text(_("No Wi-Fi interface was found."))
            self._update_buttons()
            return

        state = data.get('state', {})
        connection = state.get('connection')
        connected_ssid = state.get('ssid') if connection == 'Connected' else None
        connecting_ssid = None
        if self._busy(card):
            # The attempt carries its own network name, whoever started it
            # (this window or the tray menu), so it is always the current one.
            connecting_ssid = wifi_connection_ssid(card) or _("the network")

        if connection == 'Disabled':
            self.status_label.set_text(
                _("Wi-Fi is turned off on %s. Use \"Turn Wi-Fi on\" to search for networks.") % card
            )
        elif connecting_ssid:
            self.status_label.set_text(
                _("Connecting to %(ssid)s on %(card)s...")
                % {'ssid': connecting_ssid, 'card': card}
            )
        elif connected_ssid:
            signal = data.get('signal')
            if signal:
                self.status_label.set_text(
                    _("Connected to %(ssid)s on %(card)s, signal %(signal)s.")
                    % {'ssid': connected_ssid, 'card': card,
                       'signal': _signal_text(signal)}
                )
            else:
                self.status_label.set_text(
                    _("Connected to %(ssid)s on %(card)s.")
                    % {'ssid': connected_ssid, 'card': card}
                )
        else:
            self.status_label.set_text(_("Not connected. Choose a network below and press Connect."))

        if self._scan_card != card:
            # Waiting for this interface's first scan.
            if connection != 'Disabled':
                self.status_label.set_text(
                    _("Looking for Wi-Fi networks on %s...") % card
                )
            self._update_buttons()
            return

        networks = sorted(
            self._scan.values(),
            key=lambda n: (n.get('ssid') != connected_ssid, -n.get('signal', 0),
                           n.get('ssid', '').lower()),
        )
        select_iter = None
        for network in networks:
            ssid = network.get('ssid', '')
            if ssid == connected_ssid:
                status = _("Connected")
            elif ssid == connecting_ssid:
                status = _("Connecting...")
            else:
                status = ''
            row = self.store.append([
                ssid,
                _signal_text(network.get('signal', 0)),
                _security_text(network),
                status,
                network.get('signal', 0),
                network,
            ])
            if ssid == selected_ssid:
                select_iter = row

        if connection != 'Disabled' and not networks:
            if self._awaiting_scan:
                self.store.append([_("Scanning..."), '', '', '', 0, None])
            else:
                self.store.append([_("No networks found"), '', '', '', 0, None])

        if select_iter is not None:
            self.tree.get_selection().select_iter(select_iter)
        self._update_buttons()

    # -------------------------------------------------------------- actions

    def _selected_network(self):
        model, it = self.tree.get_selection().get_selected()
        if it is None:
            return None
        return model[it][COL_NETWORK]

    def _selected_ssid(self):
        network = self._selected_network()
        return network.get('ssid') if network else None

    def _update_buttons(self, *_args):
        card, data = self._current_state()
        state = data.get('state', {})
        connection = state.get('connection')
        network = self._selected_network()
        busy = self._busy()
        self.connect_btn.set_sensitive(
            card is not None
            and self._scan_card == card
            and connection != 'Disabled'
            and network is not None
            and network.get('security') != 'WPA3-SAE'
            and not (connection == 'Connected' and network.get('ssid') == state.get('ssid'))
            and not busy
        )
        self.disconnect_btn.set_sensitive(connection == 'Connected' and not busy)
        # No manual scan while connecting: it can break the association.
        self.refresh_btn.set_sensitive(
            card is not None and connection != 'Disabled' and not busy
        )
        self.power_btn.set_sensitive(card is not None and not busy)
        if connection == 'Disabled':
            self.power_btn.set_label(_("Turn Wi-Fi _on"))
        else:
            self.power_btn.set_label(_("Turn Wi-Fi _off"))
        self.power_btn.set_use_underline(True)

    def _connect_selected(self):
        if not self.connect_btn.get_sensitive():
            return
        card = self._selected_card()
        network = self._selected_network()
        if card is None or network is None or self._scan_card != card:
            return
        ssid = network['ssid']
        if network['security'] == 'OPEN':
            self.tray.connect_open_network(None, ssid, card)
        elif network['enterprise']:
            self.tray.connect_enterprise_network(None, network, card)
        else:
            self.tray.connect_psk_network(None, network, card)
        self._populate_networks()

    def _on_row_activated(self, _tree, _path, _column):
        self._connect_selected()

    def _on_disconnect(self, _widget):
        card = self._selected_card()
        if card:
            self.tray.disconnect_wifi(None, card)
            self.refresh()

    def _on_power(self, _widget):
        card, data = self._current_state()
        if card is None:
            return
        if data.get('state', {}).get('connection') == 'Disabled':
            self.tray.enable_wifi(None, card)
            self.refresh(scan=True)
        else:
            self.tray.disable_wifi(None, card)
            self.refresh()

    def _on_card_changed(self, _combo):
        if self._populating:
            return
        # Clear the other adapter's networks now, so none of them can be
        # picked while this one is scanned.
        self._scan = {}
        self._scan_card = None
        self._populate_networks()
        self.refresh(scan=True)

    def _on_key_press(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape:
            self.destroy()
            return True
        if event.keyval == Gdk.KEY_F5:
            # refresh() defers the scan itself while a connection attempt
            # is running, so F5 can never start one mid-association.
            self.refresh(scan=True)
            return True
        return False

    def _on_destroy(self, _widget):
        self._destroyed = True
        self._cancel_followups()
        if self._watchdog_id is not None:
            GLib.source_remove(self._watchdog_id)
            self._watchdog_id = None
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None

    def on_tray_changed(self):
        """Called by the tray after any state change it notices."""
        card = self._selected_card()
        if card in self._deferred_scans and not self._busy(card):
            # The attempt that held the scan back is over: run it now.
            self._deferred_scans.discard(card)
            self.refresh(scan=True)
            return
        self.refresh()
