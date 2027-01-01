# NetworkMgr

A network manager based on Python and GTK3 for FreeBSD, GhostBSD, and DragonFlyBSD. 

NetworkMgr supports FreeBSD rc(8) and openrc(8). 

## Installation

### On FreeBSD

See https://www.freshports.org/net-mgmt/networkmgr/#add for instructions on installing NetworkMgr.

#### Install using Python

Packages that have to be installed before installing NetworkMgr (including AppIndicator tray support and VPN backends):

```shell
pkg install sudo py312-setuptools py312-gobject3 py312-python-distutils-extra-3.5 libayatana-appindicator gtk-update-icon-cache hicolor-icon-theme openvpn wireguard-tools strongswan mpd5
```

If NetworkMgr was previously installed using a package, remove it:  

`pkg delete networkmgr`

Download NetworkMgr, or clone this repository:

`git clone https://github.com/GhostBSD/networkmgr.git`

Then: 

`cd networkmgr` and `python3.12 setup.py install`

Users of NetworkMgr must be members of the _wheel_ group. To add a user: 

`pw groupmod wheel -m username`

## VPN Support & Required Packages

NetworkMgr supports importing, creating, editing, and managing **OpenVPN**, **WireGuard**, **IPsec (IKEv2 / IKEv1)**, and **L2TP/IPsec (Windows Server / Corporate VPN)** connections directly from the system tray and configuration window.

All VPN backend packages (`openvpn`, `wireguard-tools`, `strongswan`, `mpd5`) are included in the `pkg install` command above. Breakdown by VPN protocol:

| VPN Protocol | Required Packages |
| :--- | :--- |
| **OpenVPN** (`.ovpn`, `.conf`) | `security/openvpn` (`openvpn`) |
| **WireGuard** (`.conf`) | `net/wireguard-tools` (`wireguard-tools`) |
| **IPsec — IKEv2 / IKEv1** (EAP-MSCHAPv2 / Windows Server IKEv2, PSK, X.509, XAuth) | `security/strongswan` (`strongswan`) |
| **L2TP / IPsec** (Windows Server L2TP, MikroTik, Ubiquiti, FortiGate) | `security/strongswan`, `net/mpd5` (`strongswan`, `mpd5`) |

## Starting NetworkMgr

If the desktop environment supports XDG then you can simply log out, or restart the computer. NetworkMgr should start automatically at login time.

### Choosing a Wi-Fi network without the tray icon

Open **Network Settings** from the application menu and press **Wi-Fi Networks...**. The window lists the networks in range with their signal and security. From it you can connect, disconnect, and turn Wi-Fi on or off, using only the keyboard, and screen readers can read it as text. The same window opens from the tray menu (**Wi-Fi Networks...**) and from a terminal:

```shell
networkmgr --show-networks &
```

If NetworkMgr is already running, that command asks the running instance to open the window instead of starting a second tray icon. Only one NetworkMgr runs per user and display.

## Managing Translations
To create a translation file.
```shell
./setup.py create_translation --locale=fr
```
To update all translation files
```shell
./setup.py update_translations
```
