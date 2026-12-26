"""System tray backend abstraction for NetworkMgr.

Provides a unified interface over two tray icon implementations:

- ``AppIndicatorBackend``: Uses ``AyatanaAppIndicator3`` (preferred) or
  ``AppIndicator3`` so the tray icon works on desktops and compositors that
  only support the StatusNotifierItem / AppIndicator protocol (such as
  Enlightenment, KDE Plasma, GNOME with AppIndicator extension, and Wayland
  bars).
- ``GtkStatusIconBackend``: Falls back to the classic ``Gtk.StatusIcon``
  (XEmbed) when AppIndicator libraries are not installed or no
  ``org.kde.StatusNotifierWatcher`` is active on the session D-Bus.

The backend can be overridden via the ``NETWORKMGR_TRAY_BACKEND`` environment
variable or the ``backend`` argument (``auto``, ``appindicator``, or ``gtk``).
"""

import ctypes
import ctypes.util
import os
import stat
import gi
gi.require_version('Gdk', '3.0')
gi.require_version('Gtk', '3.0')
from gi.repository import Gdk, Gio, GLib, GObject, Gtk
from NetworkMgr.logger import log_debug, log_info, log_warning

VALID_BACKENDS = ('auto', 'appindicator', 'gtk')
_SNI_WATCHER_BUS_NAME = 'org.kde.StatusNotifierWatcher'


def _is_kde_desktop():
    """Return True when running inside a KDE Plasma session.

    KDE Plasma on X11 runs ``xembedsniproxy`` which owns ``_NET_SYSTEM_TRAY_S0``
    solely to proxy legacy XEmbed icons into SNI, so AppIndicator is preferred
    there over ``Gtk.StatusIcon``.
    """
    desktops = os.environ.get('XDG_CURRENT_DESKTOP', '').upper().split(':')
    return 'KDE' in desktops


def has_xembed_tray():
    """Return True if an X11 XEmbed system tray manager is currently active.

    Checks whether the default GDK display is an X11 display and whether a
    window currently owns the ``_NET_SYSTEM_TRAY_S<screen>`` selection.
    Desktops such as MATE, XFCE (with systray), Openbox, and i3 own this
    selection natively and support ``Gtk.StatusIcon`` with full GTK menus
    and left/right click handling; Wayland compositors, GNOME, and
    Enlightenment E20+ do not.
    """
    try:
        display = Gdk.Display.get_default()
        if display is None or 'X11' not in type(display).__name__:
            return False
        lib_name = ctypes.util.find_library('X11') or 'libX11.so.6'
        x11 = ctypes.CDLL(lib_name)
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XDefaultScreen.restype = ctypes.c_int
        x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XInternAtom.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
        ]
        x11.XGetSelectionOwner.restype = ctypes.c_ulong
        x11.XGetSelectionOwner.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XCloseDisplay.restype = ctypes.c_int
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]

        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return False
        try:
            screen = x11.XDefaultScreen(dpy)
            atom_name = f'_NET_SYSTEM_TRAY_S{screen}'.encode('ascii')
            atom = x11.XInternAtom(dpy, atom_name, 0)
            if not atom:
                return False
            return bool(x11.XGetSelectionOwner(dpy, atom))
        finally:
            x11.XCloseDisplay(dpy)
    except Exception as exc:
        log_debug(f'[Tray] Could not query X11 XEmbed system tray: {exc}')
        return False


def load_appindicator_module():
    """Try to load AyatanaAppIndicator3 first, then legacy AppIndicator3.

    Returns:
        tuple: ``(module, namespace_name)`` if available, or ``(None, None)``.
    """
    for namespace in ('AyatanaAppIndicator3', 'AppIndicator3'):
        try:
            gi.require_version(namespace, '0.1')
            module = __import__(
                f'gi.repository.{namespace}', fromlist=[namespace]
            )
            return module, namespace
        except (ValueError, ImportError):
            continue
    return None, None


def _ensure_session_bus_env():
    """Recover the invoking user's D-Bus session bus address under sudo.

    When NetworkMgr is elevated via ``sudo`` without ``DBUS_SESSION_BUS_ADDRESS``
    preserved, probing the invoking user's runtime directory lets both
    ``has_status_notifier_watcher()`` and ``AppIndicator3`` reach the desktop
    session's StatusNotifierWatcher.
    """
    if os.environ.get('DBUS_SESSION_BUS_ADDRESS'):
        return
    sudo_uid = os.environ.get('SUDO_UID', '').strip()
    if not sudo_uid.isdigit():
        return
    for base in ('/var/run/user', '/run/user'):
        bus_path = os.path.join(base, sudo_uid, 'bus')
        try:
            if stat.S_ISSOCK(os.stat(bus_path).st_mode):
                os.environ['DBUS_SESSION_BUS_ADDRESS'] = f'unix:path={bus_path}'
                log_debug(
                    f'[Tray] Recovered session D-Bus address from {bus_path}'
                )
                return
        except OSError:
            continue


def has_status_notifier_watcher():
    """Return True if a StatusNotifierWatcher is active on the session D-Bus.

    Desktops that support AppIndicator / StatusNotifierItem (Enlightenment,
    KDE Plasma, GNOME with AppIndicator, XFCE StatusNotifier plugin, Waybar)
    own ``org.kde.StatusNotifierWatcher`` on the session bus. Classic X11
    panels without SNI support do not, so checking this avoids selecting
    AppIndicator where it would render invisibly or lose rich GTK menus.
    """
    _ensure_session_bus_env()
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        result = bus.call_sync(
            'org.freedesktop.DBus',
            '/org/freedesktop/DBus',
            'org.freedesktop.DBus',
            'NameHasOwner',
            GLib.Variant('(s)', (_SNI_WATCHER_BUS_NAME,)),
            GLib.VariantType('(b)'),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        )
        return bool(result.unpack()[0])
    except Exception as exc:
        log_debug(f'[Tray] Could not query D-Bus for {_SNI_WATCHER_BUS_NAME}: {exc}')
        return False


class GtkStatusIconBackend:
    """Classic GTK3 ``Gtk.StatusIcon`` (XEmbed) tray backend."""

    name = 'gtk'
    supports_custom_menu_widgets = True
    uses_attached_menu = False

    def __init__(self, on_menu_requested):
        """Create and show a ``Gtk.StatusIcon``.

        Args:
            on_menu_requested (callable): zero-argument callable returning a
                ``Gtk.Menu`` built on demand for the current click.
        """
        self._on_menu_requested = on_menu_requested
        self.status_icon = Gtk.StatusIcon()
        self.status_icon.set_visible(True)
        self.status_icon.connect('activate', self._on_left_click)
        self.status_icon.connect('popup-menu', self._on_popup_menu)

    def _on_left_click(self, status_icon):
        button = 1
        event_time = Gtk.get_current_event_time()
        menu = self._on_menu_requested()
        menu.popup(
            None, None, Gtk.StatusIcon.position_menu,
            status_icon, button, event_time
        )

    def _on_popup_menu(self, status_icon, button, event_time):
        menu = self._on_menu_requested()
        menu.popup(
            None, None, Gtk.StatusIcon.position_menu,
            status_icon, button, event_time
        )

    def set_icon(self, icon_name, description=''):
        """Update the tray icon by theme icon name or absolute PNG path."""
        del description
        if os.path.isabs(icon_name):
            self.status_icon.set_from_file(icon_name)
        else:
            self.status_icon.set_from_icon_name(icon_name)

    def set_tooltip(self, text):
        """Update the tray icon tooltip text."""
        self.status_icon.set_tooltip_text(text)

    def set_menu(self, menu):
        """No-op for Gtk.StatusIcon; menus are built on demand on click."""
        del menu


class AppIndicatorBackend:
    """StatusNotifierItem / AppIndicator tray backend.

    Uses ``AyatanaAppIndicator3`` or ``AppIndicator3`` and exports the menu
    over DBusMenu.
    """

    name = 'appindicator'
    supports_custom_menu_widgets = False
    uses_attached_menu = True

    def __init__(self, appindicator_module, on_menu_requested=None,
                 app_id='networkmgr', initial_icon='nm-no-connection'):
        """Create and activate an AppIndicator instance.

        Args:
            appindicator_module: Imported ``AyatanaAppIndicator3`` or
                ``AppIndicator3`` GI repository module.
            on_menu_requested (callable or None): zero-argument callable
                returning a ``Gtk.Menu``, invoked on left-click when the
                SNI host calls ``StatusNotifierItem.Activate(x, y)``.
            app_id (str): Unique indicator identifier.
            initial_icon (str): Theme icon name shown until the first refresh.
        """
        self._module = appindicator_module
        self._on_menu_requested = on_menu_requested
        self._tooltip = ''
        self._icon_name = initial_icon
        self._attached_menu = None
        self._popup_menu = None
        self.indicator = appindicator_module.Indicator.new(
            app_id,
            initial_icon,
            appindicator_module.IndicatorCategory.SYSTEM_SERVICES,
        )
        self.indicator.set_status(appindicator_module.IndicatorStatus.ACTIVE)
        # libayatana-appindicator does not export ItemIsMenu=True, so SNI
        # hosts (e.g. MATE notification-area-applet, KDE, XFCE) send
        # Activate(x, y) on left-click. Connecting to 'activate' lets
        # left-click open the menu directly in addition to right-click.
        if (
            self._on_menu_requested is not None
            and GObject.signal_lookup('activate', type(self.indicator)) != 0
        ):
            self.indicator.connect('activate', self._on_activate)

    def _on_activate(self, _indicator, x, y):
        """Pop up the tray menu on left-click (StatusNotifierItem.Activate)."""
        if self._on_menu_requested is None:
            return
        menu = self._on_menu_requested()
        if menu is None:
            return
        self._popup_menu = menu
        event_time = Gtk.get_current_event_time()
        if x or y:
            def _position(_menu, *_args):
                return (int(x), int(y), True)
            menu.popup(None, None, _position, None, 0, event_time)
        else:
            menu.popup(None, None, None, None, 0, event_time)

    def set_icon(self, icon_name, description=''):
        """Update the indicator icon by theme icon name or absolute path.

        libappindicator accepts an absolute file path in place of a name.
        """
        self._icon_name = icon_name
        desc = description or self._tooltip or icon_name
        if hasattr(self.indicator, 'set_icon_full'):
            self.indicator.set_icon_full(icon_name, desc)
        else:
            self.indicator.set_icon(icon_name)

    def set_tooltip(self, text):
        """Update the indicator title / accessible description."""
        self._tooltip = text or ''
        if hasattr(self.indicator, 'set_title'):
            self.indicator.set_title(self._tooltip or 'NetworkMgr')
        if hasattr(self.indicator, 'set_icon_full') and self._icon_name:
            self.indicator.set_icon_full(
                self._icon_name, self._tooltip or self._icon_name
            )

    def set_menu(self, menu):
        """Attach a DBusMenu-compatible ``Gtk.Menu`` to the indicator."""
        self._attached_menu = menu
        self.indicator.set_menu(menu)


def create_tray_backend(on_menu_requested, preferred=None):
    """Select and instantiate the most suitable tray backend.

    Args:
        on_menu_requested (callable): zero-argument callable returning a
            ``Gtk.Menu``, used on tray icon click.
        preferred (str or None): ``'auto'``, ``'appindicator'``, ``'gtk'``,
            or ``None`` (reads ``NETWORKMGR_TRAY_BACKEND``, defaulting to
            ``'auto'``).

    Returns:
        GtkStatusIconBackend or AppIndicatorBackend: active tray backend.
    """
    choice = (
        preferred
        or os.environ.get('NETWORKMGR_TRAY_BACKEND', 'auto')
    ).strip().lower()

    if choice not in VALID_BACKENDS:
        log_warning(
            f'[Tray] Unknown tray backend "{choice}"; falling back to "auto".'
        )
        choice = 'auto'

    if choice == 'gtk':
        log_info('[Tray] Using Gtk.StatusIcon backend (explicitly selected).')
        return GtkStatusIconBackend(on_menu_requested)

    if choice == 'auto' and has_xembed_tray() and not _is_kde_desktop():
        log_info(
            '[Tray] Native XEmbed system tray detected; '
            'using Gtk.StatusIcon backend.'
        )
        return GtkStatusIconBackend(on_menu_requested)

    module, namespace = load_appindicator_module()
    if module is None:
        if choice == 'appindicator':
            log_warning(
                '[Tray] AppIndicator backend requested, but neither '
                'AyatanaAppIndicator3 nor AppIndicator3 is installed. '
                'Falling back to Gtk.StatusIcon.'
            )
        else:
            log_debug(
                '[Tray] AppIndicator libraries not installed; '
                'using Gtk.StatusIcon.'
            )
        return GtkStatusIconBackend(on_menu_requested)

    if choice == 'appindicator' or has_status_notifier_watcher():
        _ensure_session_bus_env()
        log_info(f'[Tray] Using {namespace} (AppIndicator) backend.')
        return AppIndicatorBackend(module, on_menu_requested=on_menu_requested)

    log_info(
        f'[Tray] {namespace} is installed, but {_SNI_WATCHER_BUS_NAME} is '
        'not active on D-Bus; using Gtk.StatusIcon.'
    )
    return GtkStatusIconBackend(on_menu_requested)


def build_dbusmenu_connection_row(
    name, is_connected, on_toggle, on_configure=None, is_enabled=None,
    connect_label='Connect', disconnect_label='Disconnect',
    configure_label='Configure'
):
    """Build a DBusMenu-compatible connection menu item for AppIndicator.

    DBusMenu serializes standard ``Gtk.MenuItem`` labels and submenus rather
    than arbitrary child widgets such as inline ``Gtk.Button`` instances.
    """
    if is_enabled is None:
        is_enabled = is_connected
    bullet = '\u25cf' if is_connected else '\u25cb'
    label = f'{bullet} {name}'
    action_label = disconnect_label if is_enabled else connect_label

    def _schedule(callback):
        if callback is not None:
            GLib.idle_add(lambda: (callback(), False)[1])

    if on_configure is not None:
        menu_item = Gtk.MenuItem(label=label)
        submenu = Gtk.Menu()
        toggle_item = Gtk.MenuItem(label=action_label)
        toggle_item.connect('activate', lambda _w: _schedule(on_toggle))
        submenu.append(toggle_item)
        config_item = Gtk.MenuItem(label=configure_label)
        config_item.connect('activate', lambda _w: _schedule(on_configure))
        submenu.append(config_item)
        menu_item.set_submenu(submenu)
        return menu_item

    menu_item = Gtk.MenuItem(label=f'{label} ({action_label})')
    menu_item.connect('activate', lambda _w: _schedule(on_toggle))
    return menu_item
