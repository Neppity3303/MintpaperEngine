"""Config v2: load, migrate, validate, reconcile and write (pure logic).

This module must stay importable without a display: it imports no ``gi`` and
no ``Xlib``. Monitor probing lives in ``engine/display.py`` and produces the
``MonitorInfo`` records consumed here; the debounced writer lives in
``engine/config_writer.py``.

Layout on disk (``~/.config/mintpaper/config.json``)::

    {"schema_version": 2, "engine_version": "1.1.0",
     "modules": {...}, "monitors": {"DP-0": {...}, ...}}

Monitors are keyed by RandR connector name. Entries are never pruned; the
only removal is the rename move in ``reconcile``. Keys starting with
``GDK-`` are runtime-only fallbacks and never written to disk.
"""

from __future__ import annotations

import copy
import itertools
import json
import math
import os
import re
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from engine.presets import valid_id as valid_preset_id

SCHEMA_VERSION = 2
DEFAULT_ENGINE_VERSION = "1.1.0"
DEFAULT_MODULES = {"sys_stats": True, "mouse": True, "gpu_stats": False}
DEFAULT_PRESET = "bundled:circle"   # a preset id
FALLBACK_PREFIX = "GDK-"
LEGACY_UNMATCHED_KEY = "legacy_unmatched_v1"

_EDID_HEADER = b"\x00\xff\xff\xff\xff\xff\xff\x00"
_EDID_ID_RE = re.compile(r"^[A-Z]{3}-[0-9A-F]{4}(-[0-9A-F]{8})?$")
_CONNECTOR_RE = re.compile(r"^(e?DP|HDMI|DVI|VGA|LVDS|USB-C)[-\w]*$")
_PRESET_SETTINGS_MAX = 64 * 1024
_MAX_MODULE_KEYS = 64
_MAX_ALIASES = 8
_MAX_CONNECTOR_LEN = 64
_MAX_FILE_DEPTH = 100
_MAX_PRESET_SETTINGS_DEPTH = 32


# ---------------------------------------------------------------------------
# Records


@dataclass(frozen=True)
class MonitorInfo:
    """One connected monitor, as probed by ``display.probe_monitors``.

    Geometry is logical (GDK). ``phys_w``/``phys_h`` are the RandR CRTC size
    and are informational only.
    """
    connector: str
    gdk_index: int
    x: int
    y: int
    w: int
    h: int
    scale: int
    primary: bool
    phys_w: int | None
    phys_h: int | None
    make_model: str
    v1_name: str
    edid_id: str | None
    connector_source: str  # "randr" | "fallback"


@dataclass
class LoadResult:
    kind: str  # "v2" | "v1" | "missing" | "corrupt" | "future"
    data: dict | None
    source: Path | None
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Edid:
    mfg: str
    product: int
    serial: int
    model_name: str | None
    serial_str: str | None


# ---------------------------------------------------------------------------
# Helpers


def natural_key(s: str):
    """Sort key so that DP-2 sorts before DP-10."""
    return tuple(int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", s))


def is_fallback_connector(name: str) -> bool:
    return name.startswith(FALLBACK_PREFIX)


def fallback_connector(model: str | None, gdk_index: int) -> str:
    """Connector name used when the RandR join is unavailable."""
    if isinstance(model, str) and _CONNECTOR_RE.match(model):
        return model
    return f"{FALLBACK_PREFIX}{gdk_index}"


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_number(v) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v))


def _as_int(v):
    """int, or an integral finite float, as int; otherwise None."""
    if _is_int(v):
        return v
    if isinstance(v, float) and math.isfinite(v) and v.is_integer():
        return int(v)
    return None


def _depth_exceeds(obj, limit: int) -> bool:
    """Iterative nesting check, so pathological input can't hit the
    recursion limit in deepcopy/json later on."""
    stack = [(obj, 1)]
    while stack:
        o, d = stack.pop()
        if isinstance(o, dict):
            children = o.values()
        elif isinstance(o, list):
            children = o
        else:
            continue
        if d > limit:
            return True
        stack.extend((c, d + 1) for c in children)
    return False


def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


# ---------------------------------------------------------------------------
# Paths


def config_paths(env) -> tuple[Path, Path]:
    """Return ``(new_path, legacy_path)``.

    ``$XDG_CONFIG_HOME`` is honored when it is an absolute path (the XDG spec
    says relative values are ignored). The legacy path is the repo-root
    ``config.json`` written by v1 builds.
    """
    base = env.get("XDG_CONFIG_HOME") or ""
    if not os.path.isabs(base):
        home = env.get("HOME") or str(Path.home())
        base = os.path.join(home, ".config")
    new_path = Path(base) / "mintpaper" / "config.json"
    legacy_path = Path(__file__).resolve().parent.parent / "config.json"
    return new_path, legacy_path


# ---------------------------------------------------------------------------
# EDID


def parse_edid(blob) -> Edid | None:
    """Decode the 128-byte EDID base block. Extensions are ignored.

    Returns None for anything that isn't a valid base block.
    """
    if not isinstance(blob, (bytes, bytearray)) or len(blob) < 128:
        return None
    b = bytes(blob[:128])
    if b[:8] != _EDID_HEADER or sum(b) % 256 != 0:
        return None

    raw = (b[8] << 8) | b[9]
    letters = [(raw >> 10) & 0x1F, (raw >> 5) & 0x1F, raw & 0x1F]
    if any(not 1 <= c <= 26 for c in letters):
        return None
    mfg = "".join(chr(ord("A") + c - 1) for c in letters)
    product = b[10] | (b[11] << 8)
    serial = int.from_bytes(b[12:16], "little")

    model_name = serial_str = None
    for off in (54, 72, 90, 108):
        d = b[off:off + 18]
        if d[0] != 0 or d[1] != 0 or d[2] != 0:
            continue  # detailed timing descriptor, not a display descriptor
        text = d[5:18].split(b"\x0a", 1)[0].decode("ascii", "replace").strip()
        if not text:
            continue
        if d[3] == 0xFC and model_name is None:
            model_name = text
        elif d[3] == 0xFF and serial_str is None:
            serial_str = text
    return Edid(mfg, product, serial, model_name, serial_str)


def has_serial(edid_id) -> bool:
    """True for ``MFG-PPPP-SSSSSSSS`` ids (unique per unit, not per model)."""
    return isinstance(edid_id, str) and bool(_EDID_ID_RE.match(edid_id)) and edid_id.count("-") == 2


def edid_id_from(edid: Edid) -> str:
    """``MFG-PPPP-SSSSSSSS``.

    The suffix is the numeric serial when it is meaningful (not 0 or
    0xFFFFFFFF). Otherwise it is derived from the serial-string descriptor:
    the string's CRC-32 as 8 hex digits, so the id stays fixed-width. With
    neither, the id is just ``MFG-PPPP``.
    """
    base = f"{edid.mfg}-{edid.product:04X}"
    if edid.serial not in (0, 0xFFFFFFFF):
        return f"{base}-{edid.serial:08X}"
    if edid.serial_str:
        return f"{base}-{zlib.crc32(edid.serial_str.encode('ascii', 'replace')):08X}"
    return base


# ---------------------------------------------------------------------------
# Field validation
#
# Each validator returns (value, status) where status is "ok", "clamped" or
# "rejected". A rejected value is replaced by the default.

_OK, _CLAMPED, _REJECTED = "ok", "clamped", "rejected"


def _v_strict_bool(default):
    def f(v):
        return (v, _OK) if isinstance(v, bool) else (default, _REJECTED)
    return f


def _v_int_range(lo, hi, default):
    def f(v):
        iv = _as_int(v)
        if iv is None:
            return default, _REJECTED
        c = _clamp(iv, lo, hi)
        return c, (_OK if c == iv and _is_int(v) else _CLAMPED)
    return f


def _v_volume(v):
    if not _is_number(v):
        return 50, _REJECTED
    c = int(round(_clamp(v, 0, 100)))
    return c, (_OK if _is_int(v) and c == v else _CLAMPED)


def _v_preset_id(v):
    if valid_preset_id(v):
        return v, _OK
    return DEFAULT_PRESET, _REJECTED


def _v_edid_id(v):
    if v is None or (isinstance(v, str) and _EDID_ID_RE.match(v)):
        return v, _OK
    return None, _REJECTED


def _v_preset_settings(v):
    if not isinstance(v, dict) or _depth_exceeds(v, _MAX_PRESET_SETTINGS_DEPTH):
        return {}, _REJECTED
    try:
        size = len(json.dumps(v, allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError, RecursionError):
        return {}, _REJECTED
    return (v, _OK) if size <= _PRESET_SETTINGS_MAX else ({}, _REJECTED)


def _v_aliases(v):
    if not isinstance(v, list):
        return [], _REJECTED
    good = [a for a in v if isinstance(a, str) and a]
    trimmed = good[-_MAX_ALIASES:]
    return trimmed, (_OK if trimmed == v else _CLAMPED)


_LAST_SEEN_FIELDS = {
    "x": _v_int_range(-100000, 100000, 0),
    "y": _v_int_range(-100000, 100000, 0),
    "w": _v_int_range(1, 65536, 1920),
    "h": _v_int_range(1, 65536, 1080),
    "scale": _v_int_range(1, 4, 1),
    "primary": _v_strict_bool(False),
}


def _default_last_seen() -> dict:
    return {"x": 0, "y": 0, "w": 1920, "h": 1080, "scale": 1, "primary": False}


def _v_last_seen(v):
    if not isinstance(v, dict):
        return _default_last_seen(), _REJECTED
    out = dict(v)  # unknown keys preserved
    status = _OK
    for k, fn in _LAST_SEEN_FIELDS.items():
        if k not in v:
            out[k] = _default_last_seen()[k]
            status = _CLAMPED
            continue
        out[k], s = fn(v[k])
        if s != _OK:
            status = _CLAMPED
    return out, status


_ENTRY_FIELDS = {
    "edid_id": (_v_edid_id, lambda: None),
    "last_seen": (_v_last_seen, _default_last_seen),
    # Preset id. A legacy "active_preset_path" is kept as an unknown key.
    "preset": (_v_preset_id, lambda: DEFAULT_PRESET),
    "user_mute": (_v_strict_bool(True), lambda: True),
    "volume": (_v_volume, lambda: 50),
    "fps_limit": (_v_int_range(1, 240, 60), lambda: 60),
    "performance_mode": (_v_strict_bool(True), lambda: True),
    "preset_settings": (_v_preset_settings, dict),
    "aliases": (_v_aliases, list),
}


def default_monitor_entry() -> dict:
    return {k: default() for k, (_, default) in _ENTRY_FIELDS.items()}


def _validate_entry(where: str, raw: dict) -> tuple[dict, list[str]]:
    notes = []
    out = dict(raw)  # unknown keys preserved verbatim
    for k, (fn, default) in _ENTRY_FIELDS.items():
        if k not in raw:
            out[k] = default()
            continue
        out[k], status = fn(raw[k])
        if status == _REJECTED:
            notes.append(f"{where}.{k}: invalid {raw[k]!r:.60}, using default")
        elif status == _CLAMPED:
            notes.append(f"{where}.{k}: {raw[k]!r:.60} adjusted to {out[k]!r:.60}")
    return out, notes


def _legacy_list(cfg: dict) -> list:
    cur = cfg.get(LEGACY_UNMATCHED_KEY)
    if cur is None:
        cur = []
    elif not isinstance(cur, list):
        cur = [cur]
    cfg[LEGACY_UNMATCHED_KEY] = cur
    return cur


def validate_config(raw) -> tuple[dict, list[str]]:
    """Type-check and clamp a v2-shaped dict. Never raises.

    Invalid values become defaults; unknown keys are kept verbatim; monitor
    values that aren't dicts move to ``legacy_unmatched_v1``.
    """
    notes: list[str] = []
    if not isinstance(raw, dict):
        notes.append("config root is not an object, using defaults")
        raw = {}
    cfg = copy.deepcopy(raw)
    cfg["schema_version"] = SCHEMA_VERSION

    ev = raw.get("engine_version", DEFAULT_ENGINE_VERSION)
    if not (isinstance(ev, str) and len(ev) <= 32):
        notes.append(f"engine_version: invalid {ev!r:.60}, using default")
        ev = DEFAULT_ENGINE_VERSION
    cfg["engine_version"] = ev

    mods = raw.get("modules", None)
    out_mods = dict(DEFAULT_MODULES)
    if mods is not None and not isinstance(mods, dict):
        notes.append("modules: not an object, using defaults")
    elif isinstance(mods, dict):
        extra = 0
        for k, v in mods.items():
            if not isinstance(v, bool):
                notes.append(f"modules.{k}: invalid {v!r:.60}, using default")
                continue
            if k not in out_mods:
                if len(out_mods) >= _MAX_MODULE_KEYS:
                    extra += 1
                    continue
            out_mods[k] = v
        if extra:
            notes.append(f"modules: {extra} keys beyond {_MAX_MODULE_KEYS} dropped")
    cfg["modules"] = out_mods

    mons = raw.get("monitors", {})
    out_mons: dict = {}
    if not isinstance(mons, dict):
        notes.append("monitors: not an object, kept under legacy_unmatched_v1")
        _legacy_list(cfg).append({"monitors": mons})
    else:
        for key, entry in mons.items():
            if not (isinstance(key, str) and 0 < len(key) <= _MAX_CONNECTOR_LEN) \
                    or is_fallback_connector(key) or not isinstance(entry, dict):
                notes.append(f"monitors[{key!r:.70}]: invalid, kept under legacy_unmatched_v1")
                _legacy_list(cfg).append({"connector": key, "entry": entry})
                continue
            out_mons[key], n = _validate_entry(f"monitors[{key}]", entry)
            notes.extend(n)
    cfg["monitors"] = out_mons
    return cfg, notes


def set_module_enabled(cfg: dict, module_id: str, value, known=DEFAULT_MODULES) -> bool:
    """Strict-bool write of ``cfg["modules"][module_id]`` for a known module
    id (default: DEFAULT_MODULES). Returns False (and writes nothing) otherwise."""
    if module_id not in known or not isinstance(value, bool):
        return False
    mods = cfg.get("modules")
    if not isinstance(mods, dict):
        mods = cfg["modules"] = dict(DEFAULT_MODULES)
    mods[module_id] = value
    return True


def set_monitor_field(cfg: dict, connector: str, key: str, value) -> bool:
    """Validated single-field write. Rejected values are not written."""
    entry = cfg.get("monitors", {}).get(connector)
    if not isinstance(entry, dict) or key not in _ENTRY_FIELDS:
        return False
    fn, _ = _ENTRY_FIELDS[key]
    v, status = fn(value)
    if status == _REJECTED:
        return False
    entry[key] = copy.deepcopy(v)
    return True


# ---------------------------------------------------------------------------
# Load and backup


def _parse_file(path: Path) -> tuple[str, dict | None, str | None]:
    try:
        raw = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as e:
        return "corrupt", None, f"{path}: unreadable ({e.__class__.__name__}: {e})"
    if not isinstance(raw, dict):
        return "corrupt", None, f"{path}: root is not an object"
    if _depth_exceeds(raw, _MAX_FILE_DEPTH):
        return "corrupt", None, f"{path}: nested deeper than {_MAX_FILE_DEPTH} levels"
    if "schema_version" not in raw:
        return "v1", raw, None
    sv = raw["schema_version"]
    if not _is_int(sv) or sv < 1:
        return "corrupt", None, f"{path}: bad schema_version {sv!r:.40}"
    if sv == 1:
        return "v1", raw, None
    if sv == SCHEMA_VERSION:
        return "v2", raw, None
    return "future", raw, f"{path}: schema_version {sv} is newer than {SCHEMA_VERSION}, opening read-only"


def load_config(new_path, legacy_path) -> LoadResult:
    """Pick the source and classify it. Never raises.

    The new path wins when it exists; otherwise the legacy repo file is
    imported (read only, never modified); otherwise the config is missing.
    """
    for path in (Path(new_path), Path(legacy_path)):
        try:
            present = os.path.lexists(path)
        except (OSError, ValueError):
            present = False
        if not present:
            continue
        kind, data, note = _parse_file(path)
        notes = [note] if note else []
        if path == Path(legacy_path) and path != Path(new_path):
            notes.append(f"importing legacy config {path}")
        return LoadResult(kind, data, path, notes)
    return LoadResult("missing", None, None, ["no config found, using defaults"])


def needs_backup(result: LoadResult) -> bool:
    """v1, corrupt and future sources are always backed up. A v2 source is
    backed up only when validation would change or drop a stored value, since
    the startup write then rewrites it."""
    if result.source is None:
        return False
    if result.kind in ("v1", "corrupt", "future"):
        return True
    return result.kind == "v2" and bool(validate_config(result.data)[1])


def existing_backup(src, dest_dir) -> Path | None:
    """A ``config.json.*.bak`` in ``dest_dir`` byte-identical to ``src``.

    Lets a read-only (future) file that is loaded on every launch be backed
    up once instead of once per launch. Never raises.
    """
    try:
        data = Path(src).read_bytes()
        for bak in sorted(Path(dest_dir).glob("config.json.*.bak")):
            try:
                if bak.stat().st_size == len(data) and bak.read_bytes() == data:
                    return bak
            except OSError:
                continue
    except OSError:
        return None
    return None


def backup_file(src, dest_dir, now_utc: datetime) -> Path:
    """Byte-copy ``src`` to ``dest_dir/config.json.<YYYYMMDDTHHMMSSZ>.bak``.

    Mode 0600; a name collision gets ``-1``, ``-2``, ... Raises OSError.
    """
    data = Path(src).read_bytes()
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = now_utc.strftime("%Y%m%dT%H%M%SZ")
    for n in itertools.count():
        suffix = "" if n == 0 else f"-{n}"
        dest = dest_dir / f"config.json.{stamp}{suffix}.bak"
        try:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            try:
                os.unlink(dest)
            except OSError:
                pass
            raise
        return dest
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# Migration and reconcile


_V1_DROPPED = ("id", "orientation", "is_muted", "geometry", "scale_factor",
               "isPrimary", "name")


def _v1_to_entry(e: dict) -> dict:
    out = {k: copy.deepcopy(v) for k, v in e.items() if k not in _V1_DROPPED}
    out["user_mute"] = e["is_muted"] if isinstance(e.get("is_muted"), bool) else True
    geo = e.get("geometry") if isinstance(e.get("geometry"), dict) else {}
    out["last_seen"] = {
        "x": geo.get("x", 0), "y": geo.get("y", 0),
        "w": geo.get("w", 1920), "h": geo.get("h", 1080),
        "scale": e.get("scale_factor", 1),
        "primary": e.get("isPrimary", False),
    }
    if "name" in e:
        out["legacy_name"] = e["name"]
    out.setdefault("edid_id", None)
    out.setdefault("preset_settings", {})
    return out


def _v1_geometry(e: dict):
    geo = e.get("geometry")
    if not isinstance(geo, dict):
        return None
    vals = tuple(geo.get(k) for k in ("x", "y", "w", "h"))
    return vals if all(_is_int(v) for v in vals) else None


def migrate_v1(raw, infos) -> tuple[dict, list[str]]:
    """Convert a v1 dict (``monitors`` is a list) to a v2-shaped dict.

    Matching runs one-to-one in two passes on still-unmatched entries:
    A) the last word of the v1 name equals a connector (case-insensitive);
    B) equal names, and for duplicated names, exact saved geometry.
    Leftover entries go to ``legacy_unmatched_v1``; nothing is guessed.
    """
    notes: list[str] = []
    if not isinstance(raw, dict):
        raw = {}
    cfg = {k: copy.deepcopy(v) for k, v in raw.items() if k != "monitors"}
    cfg["schema_version"] = SCHEMA_VERSION
    cfg.setdefault("engine_version", DEFAULT_ENGINE_VERSION)

    v1_mons = raw.get("monitors", [])
    if not isinstance(v1_mons, list):
        notes.append("v1 monitors is not a list, kept under legacy_unmatched_v1")
        _legacy_list(cfg).append(copy.deepcopy(v1_mons))
        v1_mons = []

    entries = []
    for e in v1_mons:
        if isinstance(e, dict):
            entries.append(e)
        else:
            _legacy_list(cfg).append(copy.deepcopy(e))
            notes.append("v1 monitor entry is not an object, kept under legacy_unmatched_v1")

    unmatched_e = list(range(len(entries)))
    unmatched_m = list(range(len(infos)))
    matches: dict[int, int] = {}  # entry index -> info index

    def take(ei, mi, why):
        matches[ei] = mi
        unmatched_e.remove(ei)
        unmatched_m.remove(mi)
        notes.append(f"v1 {entries[ei].get('name')!r} -> {infos[mi].connector} ({why})")

    # Pass A: connector token.
    def token(e):
        n = e.get("name")
        parts = n.split() if isinstance(n, str) else []
        return parts[-1].lower() if parts else None

    by_tok: dict[str, list[int]] = {}
    for ei in unmatched_e:
        t = token(entries[ei])
        if t:
            by_tok.setdefault(t, []).append(ei)
    for t, eis in by_tok.items():
        mis = [mi for mi in unmatched_m if infos[mi].connector.lower() == t]
        if len(eis) == 1 and len(mis) == 1:
            take(eis[0], mis[0], "connector token")

    # Pass B: name equality, then geometry for duplicated names.
    names = {entries[ei].get("name") for ei in unmatched_e
             if isinstance(entries[ei].get("name"), str)}
    for name in sorted(names):
        eis = [ei for ei in unmatched_e if entries[ei].get("name") == name]
        mis = [mi for mi in unmatched_m if infos[mi].v1_name == name]
        if not eis or not mis:
            continue
        if len(eis) == 1 and len(mis) == 1:
            take(eis[0], mis[0], "name")
            continue
        for ei in list(eis):
            g = _v1_geometry(entries[ei])
            if g is None:
                continue
            same_m = [mi for mi in mis if mi in unmatched_m
                      and (infos[mi].x, infos[mi].y, infos[mi].w, infos[mi].h) == g]
            same_e = [ej for ej in eis if ej in unmatched_e and _v1_geometry(entries[ej]) == g]
            if len(same_m) == 1 and len(same_e) == 1:
                take(ei, same_m[0], "name + geometry")

    mons: dict = {}
    for ei, mi in matches.items():
        mons[infos[mi].connector] = _v1_to_entry(entries[ei])
    for ei in unmatched_e:
        _legacy_list(cfg).append(copy.deepcopy(entries[ei]))
        notes.append(f"v1 {entries[ei].get('name')!r}: no unambiguous match, kept under legacy_unmatched_v1")
    cfg["monitors"] = mons
    return cfg, notes


def _last_seen_from(info: MonitorInfo) -> dict:
    return {"x": info.x, "y": info.y, "w": info.w, "h": info.h,
            "scale": info.scale, "primary": info.primary}


def reconcile(cfg: dict, infos) -> tuple[dict, list[str]]:
    """Fold the live probe into a validated config. Never removes entries,
    except the rename move (a unique EDID match from a disconnected entry
    to a new connector, which then records the old key in ``aliases``)."""
    notes: list[str] = []
    cfg = copy.deepcopy(cfg)
    mons = cfg.setdefault("monitors", {})
    connected = {i.connector for i in infos}

    # Rename inheritance.
    new_infos = [i for i in infos if i.connector not in mons]
    for info in new_infos:
        # Only a serial-qualified id identifies one physical unit; a bare
        # MFG-PPPP is shared by every unit of that model.
        if not has_serial(info.edid_id) or is_fallback_connector(info.connector):
            continue
        if info.connector in mons:
            continue
        olds = [k for k, e in mons.items()
                if k not in connected and e.get("edid_id") == info.edid_id]
        peers = [i for i in new_infos if i.edid_id == info.edid_id]
        if len(olds) == 1 and len(peers) == 1:
            old = olds[0]
            entry = mons.pop(old)
            aliases = [a for a in entry.get("aliases", []) if a != old] + [old]
            entry["aliases"] = aliases[-_MAX_ALIASES:]
            mons[info.connector] = entry
            notes.append(f"{info.connector}: inherited settings from {old} (edid {info.edid_id})")

    for info in infos:
        entry = mons.get(info.connector)
        if entry is None:
            entry = mons[info.connector] = default_monitor_entry()
            notes.append(f"{info.connector}: new monitor, using defaults")
        entry["last_seen"] = _last_seen_from(info)
        if info.edid_id is not None:
            entry["edid_id"] = info.edid_id
    return cfg, notes


def prepare_config(result: LoadResult, infos, now_utc: datetime,
                   preset_migrator=None) -> tuple[dict, list[str]]:
    """Turn a LoadResult into the in-memory v2 config. Never raises.
    ``preset_migrator(raw) -> notes`` maps legacy preset paths to ids."""
    notes = list(result.notes)

    def migrate_presets(raw):
        if preset_migrator is None or not isinstance(raw, dict):
            return raw
        raw = copy.deepcopy(raw)
        try:
            notes.extend(preset_migrator(raw))
        except Exception as e:
            notes.append(f"preset migration failed: {e.__class__.__name__}: {e}")
        return raw

    if result.kind == "v2":
        cfg, n = validate_config(migrate_presets(result.data))
        notes += n
    elif result.kind == "v1":
        mig, n = migrate_v1(result.data, infos)
        notes += n
        cfg, n = validate_config(migrate_presets(mig))
        notes += n
        notes.append(f"migrated v1 config at {now_utc.strftime('%Y-%m-%dT%H:%M:%SZ')}")
    else:  # missing, corrupt, future: defaults in memory
        cfg, n = validate_config({})
        notes += n
    cfg, n = reconcile(cfg, infos)
    notes += n
    return cfg, notes


# ---------------------------------------------------------------------------
# Runtime view and serialization


def to_engine_monitors(cfg: dict, infos) -> list[dict]:
    """Compatibility adapter: one v1-shaped dict per connected monitor.

    ``id`` is the GDK index (the tracker matches on it). Mirrored outputs
    (identical rectangles) get one dict, for the first in natural order.
    """
    out = []
    seen_rects = set()
    mons = cfg.get("monitors", {})
    for info in sorted(infos, key=lambda i: natural_key(i.connector)):
        rect = (info.x, info.y, info.w, info.h)
        if rect in seen_rects:
            continue
        seen_rects.add(rect)
        e = mons.get(info.connector) or default_monitor_entry()
        out.append({
            "id": info.gdk_index,
            "connector": info.connector,
            "name": info.make_model,
            "isPrimary": info.primary,
            "geometry": {"x": info.x, "y": info.y, "w": info.w, "h": info.h},
            "orientation": "portrait" if info.h > info.w else "landscape",
            "scale_factor": info.scale,
            "is_muted": e.get("user_mute", True),
            "volume": e.get("volume", 50),
            "fps_limit": e.get("fps_limit", 60),
            "performance_mode": e.get("performance_mode", True),
            "preset": e.get("preset", DEFAULT_PRESET),
        })
    return out


def serializable(cfg: dict) -> dict:
    """Deep copy for disk: drops runtime-only ``GDK-*`` fallback keys."""
    out = copy.deepcopy(cfg)
    mons = out.get("monitors")
    if isinstance(mons, dict):
        out["monitors"] = {k: v for k, v in mons.items() if not is_fallback_connector(k)}
    return out


def encode(snapshot: dict) -> bytes:
    """Encode an already-serializable snapshot. Raises ValueError/TypeError."""
    return (json.dumps(snapshot, indent=2, ensure_ascii=False,
                       allow_nan=False) + "\n").encode("utf-8")


def dumps(cfg: dict) -> bytes:
    """Serialize a config for disk. Raises ValueError/TypeError."""
    return encode(serializable(cfg))


_STALE_TMP_RE = re.compile(r"^\.config\.json\.(\d+)\.\d+\.tmp$")


def remove_stale_temps(dir_path, *, _alive=None) -> list[Path]:
    """Delete ``.config.json.<pid>.<n>.tmp`` left by a process that is gone.
    Never raises; returns what was removed."""
    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    alive = _alive or alive
    removed = []
    try:
        names = os.listdir(dir_path)
    except OSError:
        return removed
    for name in names:
        m = _STALE_TMP_RE.match(name)
        if m and int(m.group(1)) != os.getpid() and not alive(int(m.group(1))):
            try:
                os.unlink(Path(dir_path) / name)
                removed.append(Path(dir_path) / name)
            except OSError:
                pass
    return removed


# ---------------------------------------------------------------------------
# Atomic write

_tmp_counter = itertools.count()


def atomic_write(path, data: bytes, *, _fsync=os.fsync, _replace=os.replace) -> None:
    """Write ``data`` to ``path`` atomically. Raises OSError.

    Temp file in the same directory (O_EXCL, 0600) -> write -> flush ->
    fsync -> close -> replace -> best-effort directory fsync. The original
    file is never opened for writing; on any failure the temp is removed.
    """
    path = Path(path)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{next(_tmp_counter)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            _fsync(f.fileno())
        _replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return
    try:
        _fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)
