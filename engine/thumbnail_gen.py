"""Thumbnail service: one worker thread decodes posters and runs
ffmpeg for video frames. The main thread never decodes or spawns.

This is the second allowed spawn site (with engine/nvidia.py).
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict

import gi
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib

from engine import thumbnails as T

FFMPEG_TIMEOUT_S = 8
LRU_MAX = 48


def opaque(pb):
    """A copy of pb without an alpha channel, flattened onto black.

    Page snapshots are RGBA. The older GdkPixbuf JPEG saver dropped alpha
    silently; the glycin-based saver (Mint 27 and later) refuses RGBA."""
    if not pb.get_has_alpha():
        return pb
    w, h = pb.get_width(), pb.get_height()
    out = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, w, h)
    out.fill(0x000000ff)
    pb.composite(out, 0, 0, w, h, 0, 0, 1, 1, GdkPixbuf.InterpType.NEAREST, 255)
    return out


class ThumbnailService:
    def __init__(self, cache_dir=None, log=None):
        self._dir = cache_dir or T.cache_dir()
        self._log = log
        self._q = queue.Queue()
        self._lock = threading.Lock()
        self._lru = OrderedDict()          # key -> pixbuf (main thread)
        self._negative = set()             # keys that failed (main thread)
        self._pending = {}                 # key -> [callbacks] (main thread)
        self._child = None
        self._closed = False
        self._thread = None
        self._ffmpeg = None
        self._ffmpeg_checked = False
        self._pruned_once = False
        self._seq = 0

    # --- main thread ------------------------------------------------------

    def _key(self, preset):
        # A cheap identity: realpath + preset id; the worker computes the
        # disk-cache key from size/mtime.
        return f"{preset.id}|{preset.thumbnail or preset.entry}"

    def peek(self, preset):
        pb = self._lru.get(self._key(preset))
        if pb is not None:
            self._lru.move_to_end(self._key(preset))
        return pb

    def request(self, preset, cb):
        if self._closed:
            return
        key = self._key(preset)
        pb = self._lru.get(key)
        if pb is not None or key in self._negative:
            GLib.idle_add(self._deliver_one, cb, preset.id, pb, priority=GLib.PRIORITY_DEFAULT)
            return
        if T.source_kind(preset) == "none":
            GLib.idle_add(self._deliver_one, cb, preset.id, None, priority=GLib.PRIORITY_DEFAULT)
            return
        waiters = self._pending.get(key)
        if waiters is not None:
            waiters.append(cb)
            return
        self._pending[key] = [cb]
        self._ensure_thread()
        self._q.put((key, preset))

    def forget_failures(self):
        self._negative.clear()

    def missing(self, presets, cb):
        """cb(list) on the main loop: web presets with no image or cached
        snapshot (stat calls run on the worker)."""
        self._ensure_thread()
        self._q.put(("missing", list(presets), cb))

    def save_snapshot(self, preset, pixbuf, cb):
        """Save a page snapshot as the preset's cached thumbnail (encode and
        write on the worker); cb(ok) on the main loop."""
        self._ensure_thread()
        self._q.put(("save", preset, pixbuf, cb))

    def _saved(self, preset, ok, cb):
        key = self._key(preset)
        self._lru.pop(key, None)
        self._negative.discard(key)
        self._deliver_one(lambda _pid, _pb: cb(ok), preset.id, None)
        return GLib.SOURCE_REMOVE

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        self._q.put(None)
        with self._lock:
            child = self._child
        if child is not None:
            try:
                child.kill()
            except OSError:
                pass

    @staticmethod
    def _deliver_one(cb, pid, pb):
        try:
            cb(pid, pb)
        except Exception as e:
            print(f"THUMB callback failed: {e!r}", file=sys.stderr)
        return GLib.SOURCE_REMOVE

    def _done(self, key, preset, pb, src, ms, err):
        if self._closed:
            return GLib.SOURCE_REMOVE
        if pb is not None:
            self._lru[key] = pb
            self._lru.move_to_end(key)
            while len(self._lru) > LRU_MAX:
                self._lru.popitem(last=False)
            if self._log:
                self._log(f"THUMB ready id={preset.id} src={src} ms={ms:.0f}")
        else:
            self._negative.add(key)
            if src is None and err and err.startswith("no snapshot yet"):
                if self._log:
                    self._log(f"THUMB none id={preset.id} ({err})")
            else:
                print(f"THUMB fail id={preset.id} {err}", file=sys.stderr)
        for cb in self._pending.pop(key, []):
            self._deliver_one(cb, preset.id, pb)
        return GLib.SOURCE_REMOVE

    def _ensure_thread(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._worker, name="mp-thumbs", daemon=True)
            self._thread.start()

    # --- worker -----------------------------------------------------------

    def _worker(self):
        while True:
            job = self._q.get()
            if job is None or self._closed:
                return
            if job[0] == "missing":
                _, presets, cb = job
                try:
                    need = [p for p in presets if self._needs_snapshot(p)]
                except Exception as e:      # never kill the worker
                    print(f"THUMB scan failed: {e!r}", file=sys.stderr)
                    need = []
                GLib.idle_add(self._deliver_one, lambda _i, _p: cb(need), "", None,
                              priority=GLib.PRIORITY_DEFAULT)
                continue
            if job[0] == "save":
                _, preset, pixbuf, cb = job
                try:
                    ok = self._write_snapshot(preset, pixbuf)
                except Exception as e:
                    print(f"THUMB snapshot save failed id={preset.id}: {e!r}", file=sys.stderr)
                    ok = False
                GLib.idle_add(self._saved, preset, ok, cb, priority=GLib.PRIORITY_DEFAULT)
                continue
            key, preset = job
            t0 = time.perf_counter()
            pb = src = err = None
            try:
                pb, src, err = self._make(preset)
            except Exception as e:
                err = f"{e.__class__.__name__}: {e}"
            if self._closed:
                return
            GLib.idle_add(self._done, key, preset, pb, src,
                          (time.perf_counter() - t0) * 1000, err,
                          priority=GLib.PRIORITY_DEFAULT)

    def _load(self, path):
        return GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), T.THUMB_W, T.THUMB_H, True)

    def _make(self, preset):
        kind = T.source_kind(preset)
        if kind == "poster":
            if os.path.getsize(preset.thumbnail) > T.POSTER_MAX:
                return None, None, "poster larger than 8 MiB"
            return self._load(preset.thumbnail), "poster", None
        if kind == "webview":
            dst = T.cache_path(self._dir, self._webview_key(preset))
            if dst.is_file() and dst.stat().st_size > 0:
                try:
                    pb = self._load(dst)
                    try:
                        os.utime(dst)       # recently used: pruned last
                    except OSError:
                        pass
                    return pb, "snapshot", None
                except GLib.Error:
                    dst.unlink(missing_ok=True)
            return None, None, "no snapshot yet (use Make thumbnails)"
        if kind != "video":
            return None, None, "no image"
        st = os.stat(preset.entry)
        key = T.thumb_key(os.path.realpath(preset.entry), st.st_size, st.st_mtime_ns)
        os.makedirs(self._dir, mode=0o700, exist_ok=True)
        if not self._pruned_once:
            self._pruned_once = True
            self._prune()
        dst = T.cache_path(self._dir, key)
        if dst.is_file() and dst.stat().st_size > 0:
            try:
                os.utime(dst)
            except OSError:
                pass
            try:
                return self._load(dst), "cache", None
            except GLib.Error:
                dst.unlink(missing_ok=True)     # corrupt: regenerate below
        if not self._ffmpeg_checked:
            self._ffmpeg_checked = True
            self._ffmpeg = shutil.which("ffmpeg")
        if not self._ffmpeg:
            return None, None, "ffmpeg missing"
        for seek in (1, 0):
            self._seq += 1
            tmp = dst.with_name(f"{key}.{os.getpid()}.{self._seq}.tmp.jpg")
            ok = self._run(T.ffmpeg_argv(self._ffmpeg, preset.entry, tmp, seek))
            try:
                if ok and tmp.is_file() and tmp.stat().st_size > 0:
                    os.replace(tmp, dst)
                    self._prune()
                    return self._load(dst), "gen", None
            finally:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
            if self._closed:
                break
        return None, None, "ffmpeg produced no frame"

    def _webview_key(self, preset):
        # Newest file at the preset's top level, so editing its HTML, CSS or
        # JS makes a new key.
        st = os.stat(preset.entry)
        stamp, size = st.st_mtime_ns, st.st_size
        if preset.root:
            try:
                for e in os.scandir(preset.root):
                    if e.is_file():
                        stamp = max(stamp, e.stat().st_mtime_ns)
            except OSError:
                pass
        return T.thumb_key(os.path.realpath(preset.entry), size, stamp)

    def _needs_snapshot(self, preset):
        if T.source_kind(preset) != "webview":
            return False
        try:
            return not T.cache_path(self._dir, self._webview_key(preset)).is_file()
        except OSError:
            return False

    def _write_snapshot(self, preset, pixbuf):
        try:
            os.makedirs(self._dir, mode=0o700, exist_ok=True)
            dst = T.cache_path(self._dir, self._webview_key(preset))
            w, h = pixbuf.get_width(), pixbuf.get_height()
            s = min(T.THUMB_W * 2 / w, T.THUMB_H * 2 / h, 1.0)
            small = pixbuf.scale_simple(max(1, int(w * s)), max(1, int(h * s)),
                                        GdkPixbuf.InterpType.BILINEAR)
            self._seq += 1
            tmp = dst.with_name(f"{dst.stem}.{os.getpid()}.{self._seq}.tmp.jpg")
            opaque(small).savev(str(tmp), "jpeg", ["quality"], ["85"])
            os.replace(tmp, dst)
            self._prune()
            return True
        except (OSError, GLib.Error) as e:
            print(f"THUMB snapshot save failed id={preset.id}: {e}", file=sys.stderr)
            return False

    def _run(self, argv) -> bool:
        if self._closed:
            return False
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, env=dict(os.environ, LC_ALL="C"))
        with self._lock:
            self._child = proc
            closed = self._closed
        if closed:              # shutdown() ran before it could see this child
            proc.kill()
        try:
            proc.communicate(timeout=FFMPEG_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return False
        finally:
            with self._lock:
                self._child = None
        return proc.returncode == 0

    def _prune(self):
        files = []
        now = time.time()
        try:
            for e in os.scandir(self._dir):
                if not e.is_file():
                    continue
                st = e.stat()
                if e.name.endswith(".tmp.jpg"):
                    if now - st.st_mtime > 3600:
                        os.unlink(e.path)
                    continue
                if e.name.endswith(".jpg"):
                    files.append((e.path, st.st_mtime, st.st_size))
            for path in T.plan_prune(files):
                os.unlink(path)
        except OSError:
            pass
