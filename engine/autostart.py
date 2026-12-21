"""Start at login, and the shortcuts an older setup.sh install left behind.

Plain file work with no gi: call it from a worker thread. Files are only
changed when the user asked for it in the editor.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import NamedTuple

from engine.config import atomic_write
from engine.version import APP_DIR, INSTALL_KIND

PACKAGE_FILE = "mintpaper-engine.desktop"
CLONE_FILE = "mintpaper.desktop"           # what setup.sh writes


class Status(NamedTuple):
    enabled: bool
    decided: bool       # the user (or setup.sh) already chose on or off
    old: tuple          # shortcuts of a cloned install, when this is the package
    old_autostart: bool


def _base(env, var, default) -> Path:
    base = env.get(var) or ""
    if not os.path.isabs(base):
        base = os.path.join(env.get("HOME") or os.path.expanduser("~"), default)
    return Path(base)


def _autostart_dir(env) -> Path:
    return _base(env, "XDG_CONFIG_HOME", ".config") / "autostart"


def _keys(path) -> dict | None:
    """The [Desktop Entry] keys, or None when there is no readable file."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    out, inside = {}, False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            inside = line == "[Desktop Entry]"
        elif inside and "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            out.setdefault(k.strip(), v.strip())
    return out


def _is_on(keys) -> bool:
    return (keys is not None and keys.get("Hidden", "").lower() != "true"
            and keys.get("X-GNOME-Autostart-enabled", "true").lower() != "false")


def _from_setup_sh(keys) -> bool:
    return (keys is not None and keys.get("Name") == "Mintpaper Engine"
            and keys.get("Exec", "").strip('"').endswith("/launch.sh"))


def _kept_marker(env) -> Path:
    return _base(env, "XDG_STATE_HOME", ".local/state") / "mintpaper" / "kept-old-shortcuts"


def _old_files(env) -> list:
    menu = _base(env, "XDG_DATA_HOME", ".local/share") / "applications" / CLONE_FILE
    return [p for p in (menu, _autostart_dir(env) / CLONE_FILE) if _from_setup_sh(_keys(p))]


def _own_file(env, kind) -> Path:
    return _autostart_dir(env) / (PACKAGE_FILE if kind == "deb" else CLONE_FILE)


def status(env=None, kind=INSTALL_KIND) -> Status:
    env = os.environ if env is None else env
    own = _keys(_own_file(env, kind))
    old = _old_files(env) if kind == "deb" and not _kept_marker(env).exists() else []
    return Status(_is_on(own), own is not None, tuple(old),
                  any(p.parent == _autostart_dir(env) and _is_on(_keys(p)) for p in old))


def _exec_line(kind, app_dir) -> str:
    if kind == "deb":
        return "mintpaper-engine"
    path = str(Path(app_dir) / "launch.sh")
    if any(ord(ch) < 32 for ch in path):
        raise ValueError("the Mintpaper folder has a line break in its name")
    if re.fullmatch(r"[A-Za-z0-9_./-]+", path):
        return path
    # Desktop entry quoting: double quotes, with these escaped inside.
    for ch in '\\"`$':
        path = path.replace(ch, "\\" + ch)
    return '"' + path.replace("\\", "\\\\").replace("%", "%%") + '"'


def _switched(text: str, on: bool) -> str | None:
    """``text`` with only the on/off keys changed, so hand edits survive.
    None when there is no [Desktop Entry] to change."""
    out, inside, found = [], False, False
    for line in text.splitlines():
        bare = line.strip()
        if bare.startswith("["):
            inside = bare == "[Desktop Entry]"
            out.append(line)
            if inside and not found:
                found = True
                out.append(f"X-GNOME-Autostart-enabled={'true' if on else 'false'}")
            continue
        if inside and bare.partition("=")[0].strip() in ("X-GNOME-Autostart-enabled", "Hidden"):
            continue
        out.append(line)
    return "\n".join(out) + "\n" if found else None


def set_enabled(on: bool, env=None, kind=INSTALL_KIND, app_dir=APP_DIR) -> None:
    """Off is written down too (Cinnamon's Startup Applications shows it as
    switched off), so a "no" is remembered. An entry that is already there
    keeps everything else in it. Raises OSError or ValueError."""
    env = os.environ if env is None else env
    path = _own_file(env, kind)
    try:
        text = _switched(path.read_bytes().decode("utf-8", "surrogateescape"), on)
    except FileNotFoundError:
        text = None
    if text is not None:
        atomic_write(path.resolve(), text.encode("utf-8", "surrogateescape"))
        return
    icon = "mintpaper-engine" if kind == "deb" else str(Path(app_dir) / "assets" / "mpe.png")
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Mintpaper Engine\n"
        "Comment=Interactive and video wallpapers\n"
        f"Exec={_exec_line(kind, app_dir)}\n"
        f"Icon={icon}\n"
        "Terminal=false\n"
        f"X-GNOME-Autostart-enabled={'true' if on else 'false'}\n").encode("utf-8", "surrogateescape"))


def remove_old(env=None) -> None:
    """Delete setup.sh's shortcuts; keep starting at login if they did."""
    env = os.environ if env is None else env
    st = status(env, "deb")
    if st.old_autostart and not st.decided:
        set_enabled(True, env, "deb")
    for path in st.old:
        path.unlink(missing_ok=True)


def keep_old(env=None) -> None:
    env = os.environ if env is None else env
    marker = _kept_marker(env)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
