"""Preset model, discovery and config migration. Pure: no gi.

A preset is identified by an opaque id:

* ``bundled:<name>`` -- a folder or file directly in the repo ``presets/``;
* ``user:<name>``    -- the same, in ``$XDG_DATA_HOME/mintpaper/presets``;
* ``file:<abspath>`` -- any .mp4/.html picked with the file chooser.

``discover`` and ``resolve_id`` do disk I/O: call them off the main thread
(startup resolution before ``Gtk.main()`` is the one exception).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

KINDS = ("bundled", "user")
ID_PREFIXES = ("bundled:", "user:", "file:")
DEFAULT_ID = "bundled:circle"

MANIFEST = "preset.json"
MANIFEST_MAX = 64 * 1024
MAX_PER_ROOT = 500
NEEDS_TOKENS = frozenset({"mouse", "stats", "gpu"})
VIDEO_EXT = (".mp4",)
HTML_EXT = (".html", ".htm")
THUMB_EXT = (".png", ".jpg", ".jpeg", ".webp")
THUMB_NAMES = ("thumbnail.png", "thumbnail.jpg", "thumbnail.jpeg", "thumbnail.webp",
               "poster.png", "poster.jpg", "poster.jpeg", "poster.webp")
META_KEYS = ("author", "version", "description")

# Old bundled folder names -> current ones (config migration only).
LEGACY_DIR_ALIASES = {"Frieren(cont)": "Frieren-continued"}

_STATS_CAPS = frozenset({"SYS_STATS.cpu", "SYS_STATS.ram", "SYS_STATS.ram_total"})
_GPU_CAPS = frozenset({"SYS_STATS.gpu", "SYS_STATS.vram", "SYS_STATS.gpu_temp",
                       "SYS_STATS.vram_used", "SYS_STATS.vram_total"})


@dataclass(frozen=True)
class Root:
    kind: str
    path: str


@dataclass(frozen=True)
class Preset:
    id: str
    name: str
    type: str                       # "webview" | "video"
    entry: str                      # absolute realpath of the file to load
    root: str | None = None         # preset dir realpath (None for file:)
    readme: str | None = None
    thumbnail: str | None = None
    needs: frozenset | None = None  # None = everything
    meta: dict = field(default_factory=dict, compare=False, hash=False)
    root_kind: str = "file"
    legacy: bool = False


@dataclass
class Discovery:
    presets: list
    notes: list


# --- roots ----------------------------------------------------------------

def repo_dir() -> str:
    return str(Path(__file__).resolve().parent.parent)


def roots(env=None, repo: str | None = None) -> list[Root]:
    env = os.environ if env is None else env
    repo = repo or repo_dir()
    data = env.get("XDG_DATA_HOME") or ""
    if not os.path.isabs(data):
        data = os.path.join(env.get("HOME") or os.path.expanduser("~"), ".local", "share")
    return [Root("bundled", os.path.join(repo, "presets")),
            Root("user", os.path.join(data, "mintpaper", "presets"))]


# --- helpers --------------------------------------------------------------

def _inside(path: str, parent: str) -> bool:
    try:
        return os.path.commonpath([path, parent]) == parent
    except ValueError:
        return False


def _type_for(path: str) -> str | None:
    low = path.lower()
    if low.endswith(VIDEO_EXT):
        return "video"
    if low.endswith(HTML_EXT):
        return "webview"
    return None


def _valid_name(name: str) -> bool:
    return (isinstance(name, str) and 0 < len(name) <= 128 and "/" not in name
            and "\x00" not in name and not name.startswith("."))


def _rel_file(base: str, rel, exts=None) -> str | None:
    """realpath of ``base/rel`` if it is a safe relative path to a regular
    file inside ``base`` (already a realpath)."""
    if (not isinstance(rel, str) or not rel or len(rel) > 255 or "\x00" in rel
            or rel.startswith("/") or "\\" in rel or ".." in rel.split("/")):
        return None
    if exts and not rel.lower().endswith(exts):
        return None
    full = os.path.realpath(os.path.join(base, rel))
    if not _inside(full, base) or not os.path.isfile(full):
        return None
    return full


def _clean_str(v, limit):
    return v[:limit] if isinstance(v, str) else None


def _parse_needs(v, notes, where):
    if v is None:
        return None
    if not isinstance(v, list):
        notes.append(f"PRESET note {where}: 'needs' is not a list, using all")
        return None
    good = frozenset(x for x in v if isinstance(x, str) and x in NEEDS_TOKENS)
    if len(good) != len(v):
        notes.append(f"PRESET note {where}: unknown 'needs' entries dropped")
    return good


def capabilities(needs):
    """Module capabilities for a preset's needs (None = everything)."""
    if needs is None:
        return None
    caps = set()
    if "mouse" in needs:
        caps.add("mouse")
    if "stats" in needs or "gpu" in needs:
        caps |= _STATS_CAPS
    if "gpu" in needs:
        caps |= _GPU_CAPS
    return frozenset(caps)


def union_needs(items):
    """Union of needs sets; any None absorbs (everything)."""
    out = set()
    for n in items:
        if n is None:
            return None
        out |= n
    return frozenset(out)


def _legacy_entry(d: str):
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return None
    files = [n for n in names if not n.startswith(".") and os.path.isfile(os.path.join(d, n))]
    if "index.html" in files:
        return "index.html"
    html = [n for n in files if n.lower().endswith(HTML_EXT)]
    if len(html) == 1:
        return html[0]
    mp4 = [n for n in files if n.lower().endswith(VIDEO_EXT)]
    if len(mp4) == 1 and not html:
        return mp4[0]
    return None


def _find_readme(d: str):
    for n in ("README.md", "readme.md", "Readme.md"):
        p = _rel_file(d, n)
        if p:
            return p
    return None


def _find_thumb(d: str):
    for n in THUMB_NAMES:
        p = _rel_file(d, n)
        if p:
            return p
    return None


def _read_manifest(d: str, notes, where):
    p = os.path.join(d, MANIFEST)
    if not os.path.lexists(p):
        return None
    full = os.path.realpath(p)
    try:
        if not _inside(full, d) or not os.path.isfile(full):
            raise ValueError("not a regular file inside the preset")
        if os.path.getsize(full) > MANIFEST_MAX:
            raise ValueError("larger than 64 KiB")
        with open(full, "rb") as f:
            data = json.loads(f.read(MANIFEST_MAX + 1).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        return data
    except (OSError, ValueError, UnicodeDecodeError, RecursionError) as e:
        notes.append(f"PRESET note {where}: {MANIFEST} ignored ({e})")
        return None


# --- loading one preset ---------------------------------------------------

def load_dir(pid: str, d_real: str, root_kind: str, dirname: str, notes) -> Preset | None:
    """Preset for a folder (``d_real`` is its realpath)."""
    where = pid
    man = _read_manifest(d_real, notes, where)
    entry = ptype = None
    legacy = man is None
    if man is not None:
        ptype = man.get("type")
        if ptype is not None and ptype not in ("webview", "video"):
            notes.append(f"PRESET note {where}: invalid 'type', using legacy detection")
            legacy = True
        else:
            rel = man.get("entry")
            if rel is None:
                rel = _legacy_entry(d_real)
            entry = _rel_file(d_real, rel, VIDEO_EXT + HTML_EXT) if rel else None
            if entry is None or (ptype is not None and _type_for(entry) != ptype):
                notes.append(f"PRESET note {where}: invalid 'entry', using legacy detection")
                entry, legacy = None, True
    if legacy:
        rel = _legacy_entry(d_real)
        entry = _rel_file(d_real, rel) if rel else None
        if entry is None:
            notes.append(f"PRESET skip {where}: no entry file")
            return None
        man = man or {}
    ptype = _type_for(entry)
    if ptype is None:
        notes.append(f"PRESET skip {where}: unsupported entry type")
        return None

    name = _clean_str(man.get("name"), 80) or dirname
    readme = None
    if "readme" in man:
        readme = _rel_file(d_real, man["readme"], (".md",))
        if readme is None:
            notes.append(f"PRESET note {where}: invalid 'readme'")
    readme = readme or _find_readme(d_real)
    thumb = None
    if "thumbnail" in man:
        thumb = _rel_file(d_real, man["thumbnail"], THUMB_EXT)
        if thumb is None:
            notes.append(f"PRESET note {where}: invalid 'thumbnail'")
    thumb = thumb or _find_thumb(d_real)

    if "needs" in man:
        needs = _parse_needs(man["needs"], notes, where)
    else:
        needs = frozenset() if ptype == "video" else None

    meta = {}
    for k in META_KEYS:
        v = man.get(k)
        if v is not None:
            if isinstance(v, str):
                meta[k] = v[:200]
            else:
                notes.append(f"PRESET note {where}: '{k}' is not a string")
    tags = man.get("tags")
    if isinstance(tags, list):
        meta["tags"] = ", ".join(t[:32] for t in tags[:16] if isinstance(t, str))[:200]
    elif tags is not None:
        notes.append(f"PRESET note {where}: 'tags' is not a list")
    return Preset(id=pid, name=name, type=ptype, entry=entry, root=d_real,
                  readme=readme, thumbnail=thumb, needs=needs, meta=meta,
                  root_kind=root_kind, legacy=legacy)


def _stem_name(path: str) -> str:
    p = Path(path)
    if p.stem.lower() == "index" and p.parent.name:
        return p.parent.name
    return p.stem


def load_file(pid: str, path: str, root_kind: str, base: str | None = None) -> Preset | None:
    """Preset for a single .mp4/.html file (a root's bare file, or file:)."""
    if not os.path.isfile(path):
        return None
    ptype = _type_for(path)
    if ptype is None:
        return None
    entry = os.path.realpath(path)
    if base is not None and not _inside(entry, base):
        return None
    return Preset(id=pid, name=_stem_name(path)[:80], type=ptype, entry=entry,
                  root=None, needs=(frozenset() if ptype == "video" else None),
                  root_kind=root_kind, legacy=True)


# --- discovery / resolution -------------------------------------------------

def _root_real(root: Root):
    try:
        r = os.path.realpath(root.path)
        return r if os.path.isdir(r) else None
    except OSError:
        return None


def _load_child(root: Root, rreal: str, name: str, notes) -> Preset | None:
    pid = f"{root.kind}:{name}"
    full = os.path.join(rreal, name)
    real = os.path.realpath(full)
    if not _inside(real, rreal) or real == rreal:
        notes.append(f"PRESET skip {pid}: outside its root")
        return None
    if os.path.isdir(real):
        return load_dir(pid, real, root.kind, name, notes)
    if os.path.isfile(real) and _type_for(name):
        return load_file(pid, real, root.kind, rreal)
    return None


def discover(root_list) -> Discovery:
    """All presets in the roots. Blocking disk I/O; never raises."""
    presets, notes = [], []
    order = {k: i for i, k in enumerate(KINDS)}
    for root in root_list:
        rreal = _root_real(root)
        if rreal is None:
            continue
        try:
            names = sorted(os.listdir(rreal))
        except OSError as e:
            notes.append(f"PRESET note {root.kind}: cannot list {root.path}: {e}")
            continue
        names = [n for n in names if _valid_name(n)]
        if len(names) > MAX_PER_ROOT:
            notes.append(f"PRESET note {root.kind}: more than {MAX_PER_ROOT} entries, "
                         "the rest are ignored")
            names = names[:MAX_PER_ROOT]
        for n in names:
            try:
                p = _load_child(root, rreal, n, notes)
            except Exception as e:     # never let one preset break discovery
                notes.append(f"PRESET skip {root.kind}:{n}: {e.__class__.__name__}")
                p = None
            if p is not None:
                presets.append(p)
    presets.sort(key=lambda p: (order.get(p.root_kind, 9), p.name.casefold()))
    return Discovery(presets, notes)


def resolve_id(pid, root_list, notes=None) -> Preset | None:
    """The preset for an id, or None. Blocking (a few stats)."""
    notes = [] if notes is None else notes
    if not isinstance(pid, str) or "\x00" in pid or len(pid) > 4096:
        return None
    kind, sep, rest = pid.partition(":")
    if not sep or not rest:
        return None
    try:
        if kind == "file":
            if not os.path.isabs(rest):
                return None
            return load_file(pid, os.path.normpath(rest), "file")
        for root in root_list:
            if root.kind == kind:
                if not _valid_name(rest):
                    return None
                rreal = _root_real(root)
                if rreal is None or not os.path.lexists(os.path.join(rreal, rest)):
                    return None
                return _load_child(root, rreal, rest, notes)
    except OSError:
        return None
    return None


def file_id(path: str) -> str:
    return "file:" + os.path.normpath(os.path.abspath(path))


def id_for_path(path, root_list, repo: str | None = None) -> str:
    """The id a stored or picked path maps to."""
    if not isinstance(path, str) or not path or "\x00" in path or len(path) > 4096:
        return DEFAULT_ID
    repo = repo or repo_dir()
    p = path if os.path.isabs(path) else os.path.join(repo, path)
    p = os.path.normpath(p)
    real = os.path.realpath(p)
    parent, base = os.path.split(p)
    for root in root_list:
        rnorm = os.path.normpath(root.path)
        rreal = _root_real(root) or os.path.realpath(rnorm)
        for rdir in {rnorm, rreal}:
            if os.path.dirname(parent) == rdir:          # <root>/<dir>/<file>
                d = os.path.basename(parent)
                alias = LEGACY_DIR_ALIASES.get(d) if root.kind == "bundled" else None
                cand = f"{root.kind}:{alias or d}"
                pr = resolve_id(cand, root_list)
                if pr is not None and (pr.entry == real or
                                       (alias and os.path.basename(pr.entry) == base)):
                    return cand
            if parent == rdir and _valid_name(base):     # <root>/<file>
                cand = f"{root.kind}:{base}"
                if resolve_id(cand, root_list) is not None:
                    return cand
    return file_id(p)


# --- config migration ---------------------------------------------------------

def valid_id(v) -> bool:
    return (isinstance(v, str) and 0 < len(v) <= 4096 and "\x00" not in v
            and v.startswith(ID_PREFIXES) and len(v.partition(":")[2]) > 0)


def _entries(raw):
    mons = raw.get("monitors") if isinstance(raw, dict) else None
    if isinstance(mons, dict):
        return [(k, e) for k, e in mons.items() if isinstance(e, dict)]
    if isinstance(mons, list):
        return [(str(i), e) for i, e in enumerate(mons) if isinstance(e, dict)]
    return []


def needs_migration(raw) -> bool:
    return any(isinstance(e.get("active_preset_path"), str) and not valid_id(e.get("preset"))
               for _, e in _entries(raw))


def migrate_config(raw, root_list, repo: str | None = None) -> list[str]:
    """Give every monitor entry with a legacy ``active_preset_path`` (and no
    valid ``preset``) a preset id. The old key is kept (downgrade safety)."""
    notes = []
    for key, e in _entries(raw):
        if valid_id(e.get("preset")):
            continue
        old = e.get("active_preset_path")
        if old is None:
            continue
        new = id_for_path(old, root_list, repo)
        e["preset"] = new
        notes.append(f"monitors.{key}.preset: migrated {old!r:.80} to {new!r:.80}")
    return notes
