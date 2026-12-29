"""X authority helper for running NetworkMgr under sudo."""

import os
import pwd
import stat


def use_sudo_user_xauthority():
    """Point XAUTHORITY at the sudo user's ~/.Xauthority when it is unset.

    sudo keeps XAUTHORITY when it is set but resets HOME to the target
    user's home. Sessions that keep the X cookie in ~/.Xauthority without
    exporting XAUTHORITY, such as xrdp by default, then leave root looking
    in /root/.Xauthority, and Gtk fails with "Authorization required".
    """
    if os.geteuid() != 0 or os.environ.get('XAUTHORITY'):
        return
    user = os.environ.get('SUDO_USER')
    if not user:
        return
    try:
        pw_entry = pwd.getpwnam(user)
        xauthority = os.path.join(pw_entry.pw_dir, '.Xauthority')
        st = os.lstat(xauthority)
    except (KeyError, OSError):
        return
    if stat.S_ISREG(st.st_mode) and st.st_uid == pw_entry.pw_uid:
        os.environ['XAUTHORITY'] = xauthority
