"""Thumbnail cache naming and planning. Pure: no gi, never spawns."""

from __future__ import annotations

import colorsys
import hashlib
import os
from pathlib import Path

THUMB_W, THUMB_H = 320, 180
KEY_VERSION = 1
POSTER_MAX = 8 * 1024 * 1024
MAX_FILES = 200
MAX_BYTES = 32 * 1024 * 1024


def cache_dir(env=None) -> Path:
    env = os.environ if env is None else env
    base = env.get("XDG_CACHE_HOME") or ""
    if not os.path.isabs(base):
        base = os.path.join(env.get("HOME") or os.path.expanduser("~"), ".cache")
    return Path(base) / "mintpaper" / "thumbs"


def thumb_key(entry_real, size, mtime_ns, width=THUMB_W) -> str:
    raw = f"{KEY_VERSION}|{entry_real}|{size}|{mtime_ns}|{width}"
    return hashlib.sha1(raw.encode("utf-8", "surrogateescape")).hexdigest()[:24]


def cache_path(directory, key) -> Path:
    return Path(directory) / f"{key}.jpg"


def source_kind(preset) -> str:
    if getattr(preset, "thumbnail", None):
        return "poster"
    if getattr(preset, "type", None) == "video":
        return "video"
    if getattr(preset, "type", None) == "webview":
        return "webview"          # a snapshot in the cache, made on request
    return "none"


def ffmpeg_argv(ffmpeg, src, dst, seek, width=THUMB_W) -> list:
    return [ffmpeg, "-nostdin", "-v", "error", "-ss", str(seek), "-i", str(src),
            "-frames:v", "1", "-vf", f"scale={int(width)}:-2", "-q:v", "4", "-y", str(dst)]


def plan_prune(files, max_files=MAX_FILES, max_bytes=MAX_BYTES) -> list:
    """files: [(path, mtime, size)]. Paths to delete, oldest first, so that
    the rest fit both caps."""
    ordered = sorted(files, key=lambda f: f[1])
    total = sum(f[2] for f in ordered)
    count = len(ordered)
    out = []
    for path, _, size in ordered:
        if count <= max_files and total <= max_bytes:
            break
        out.append(path)
        count -= 1
        total -= size
    return out


def placeholder_color(preset_id) -> tuple:
    h = int(hashlib.sha1(str(preset_id).encode("utf-8", "surrogateescape")).hexdigest()[:6], 16)
    return colorsys.hls_to_rgb((h % 360) / 360.0, 0.30, 0.35)
