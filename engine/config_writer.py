"""Debounced, off-main-thread config writer.

``schedule`` (main thread) snapshots the config and re-arms a 500 ms GLib
timeout, so a burst of changes (a slider drag) costs one write on the
trailing edge. The write itself (JSON encode, fsync, rename) runs on a single
worker thread and reports back with ``GLib.idle_add`` at default priority.
At most one write is in flight; the newest snapshot wins. ``flush_now`` is
the only blocking write after startup and runs once, at quit.
"""

import sys
import threading
from pathlib import Path

from gi.repository import GLib

from engine.config import atomic_write, encode, remove_stale_temps, serializable


def _log(msg):
    print(f"CONFIG {msg}", file=sys.stderr, flush=True)


class ConfigWriter:
    DEBOUNCE_MS = 500

    def __init__(self, path, write_fn=atomic_write, *, readonly=False):
        self.path = Path(path)
        self.readonly = readonly
        self._write_fn = write_fn
        self._closed = False
        self._timer = 0
        self._pending = None        # newest snapshot not yet handed to a worker
        self._thread = None         # in-flight worker, if any
        self._thread_result = None  # (snapshot, error) set by the worker
        self._logged = set()
        self._flush_result = None
        self._swept = False

    # --- main thread ---------------------------------------------------

    def schedule(self, cfg) -> None:
        if self.readonly or self._closed:
            return
        self._pending = serializable(cfg)  # deep copy, GDK-* keys dropped
        if self._timer:
            GLib.source_remove(self._timer)
        self._timer = GLib.timeout_add(self.DEBOUNCE_MS, self._on_timer)

    def _on_timer(self):
        self._timer = 0
        self._kick()
        return GLib.SOURCE_REMOVE

    def _kick(self):
        if self._closed or self._thread is not None or self._pending is None:
            return
        snap, self._pending = self._pending, None
        self._thread_result = None
        self._thread = threading.Thread(target=self._worker, args=(snap,),
                                        name="mintpaper-config-writer", daemon=True)
        self._thread.start()

    def _done(self, snap, err):
        if self._closed:
            return GLib.SOURCE_REMOVE  # flush_now already took over
        self._thread = None
        if err is not None:
            self._log_error(err)
            if self._pending is None:
                # Stay dirty; retried on the next schedule() or flush_now().
                self._pending = snap
                return GLib.SOURCE_REMOVE
        else:
            self._logged.clear()
        if self._pending is not None and not self._timer:
            self._kick()
        return GLib.SOURCE_REMOVE

    def _log_error(self, err):
        msg = f"write failed for {self.path}: {err.__class__.__name__}: {err}"
        if msg not in self._logged:
            self._logged.add(msg)
            _log(msg + " (keeping settings in memory, will retry)")

    def flush_now(self, timeout=2.0) -> bool:
        """Write any unsaved snapshot synchronously. Quit only; idempotent.

        Returns True when nothing is left unsaved.
        """
        if self._closed:
            return self._flush_result
        self._closed = True
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0

        t = self._thread
        if t is not None:
            t.join(timeout)
            if t.is_alive():
                # Writing now could race the older in-flight replace and lose.
                _log(f"flush: previous write still running after {timeout}s, giving up")
                self._flush_result = False
                return False
            res = self._thread_result
            if res is not None and res[1] is not None and self._pending is None:
                self._pending = res[0]

        if self.readonly or self._pending is None:
            self._flush_result = True
            return True
        snap, self._pending = self._pending, None
        err = self._write(snap)
        if err is not None:
            self._log_error(err)
        self._flush_result = err is None
        return self._flush_result

    # --- worker thread -------------------------------------------------

    def _write(self, snap):
        try:
            data = encode(snap)  # snap is already a serializable() copy
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self._swept:
                self._swept = True
                for p in remove_stale_temps(self.path.parent):
                    _log(f"removed stale temp file {p}")
            self._write_fn(self.path, data)
        except Exception as e:  # ENOSPC, EACCES, encoding errors...
            return e
        return None

    def _worker(self, snap):
        err = self._write(snap)
        self._thread_result = (snap, err)
        GLib.idle_add(self._done, snap, err, priority=GLib.PRIORITY_DEFAULT)
