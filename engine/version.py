"""Which Mintpaper this is. ``VERSION`` in the app folder is the only place
the number lives; launch.sh and build_deb.sh read the same file. No gi here."""

import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
PACKAGE_DIR = "/usr/share/mintpaper-engine"


def read_version(app_dir=APP_DIR) -> str:
    try:
        return (Path(app_dir) / "VERSION").read_text(encoding="utf-8").strip() or "unknown"
    except (OSError, UnicodeDecodeError):
        return "unknown"


def install_kind(app_dir=APP_DIR) -> str:
    """"deb" (installed package), "git" (a clone) or "other"."""
    if str(app_dir) == PACKAGE_DIR:
        return "deb"
    return "git" if os.path.lexists(Path(app_dir) / ".git") else "other"


VERSION = read_version()       # what is running, even if the files change later
INSTALL_KIND = install_kind()
