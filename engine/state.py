"""StateStore: the single source of truth for per-monitor state.

Three strict layers per connector:

* persisted -- user settings in the cfg dict (``cfg["monitors"][conn]``),
  written only through ``config.set_monitor_field`` and saved via ``persist``;
* runtime   -- occlusion, pause and plugin load state; never serialized;
* effective -- derived: ``mute = user_mute or occluded_mute``.

Plugins never read the store: engines subscribe and push ``APPLY_STATE``
payloads. Main-thread only; other threads must hop with ``GLib.idle_add``.
This module imports no ``gi``.
"""

from __future__ import annotations

import copy
import threading
from collections import deque
from dataclasses import dataclass
from typing import Callable

from engine.config import default_monitor_entry, set_monitor_field

USER_KEYS = frozenset({"user_mute", "volume", "fps_limit", "performance_mode",
                       "preset"})
RUNTIME_SETTABLE = {"occluded_mute": bool, "paused": bool}
BLUEPRINT_TO_USER = {"muted": "user_mute", "volume": "volume", "fps_limit": "fps_limit"}

# One source for defaults: the config schema (config.py's validation table).
_USER_DEFAULTS = {k: v for k, v in default_monitor_entry().items() if k in USER_KEYS}


@dataclass(frozen=True)
class Effective:
    mute: bool
    volume: int
    paused: bool
    fps: int

    def as_payload(self) -> dict:
        return {"mute": self.mute, "volume": self.volume,
                "paused": self.paused, "fps": self.fps}


def _new_runtime() -> dict:
    return {"occluded_mute": False, "paused": False, "load_status": "idle",
            "load_error": "", "plugin_ready": False, "load_token": 0,
            "staging": False, "stage_token": 0}


class StateStore:
    def __init__(self, cfg: dict, persist: Callable[[dict], None],
                 log: Callable[[str], None] | None = None):
        self._cfg = cfg
        self._persist = persist
        self._log = log
        self._thread = threading.get_ident()
        self._runtime: dict[str, dict] = {}
        self._subs: dict[str, list] = {}
        self._queue: deque = deque()
        self._delivering = False
        self._closed = False
        self._next_token = 0
        self._warned: set[str] = set()

    # --- guards -------------------------------------------------------

    def _check_thread(self):
        if threading.get_ident() != self._thread:
            raise RuntimeError("StateStore used off its owner thread; hop with GLib.idle_add")

    def _entry(self, conn):
        mons = self._cfg.get("monitors", {})
        e = mons.get(conn) if isinstance(mons, dict) else None
        return e if isinstance(e, dict) else None

    def _known(self, conn) -> bool:
        if self._entry(conn) is not None:
            return True
        if conn not in self._warned:
            self._warned.add(conn)
            self._emit_log(f"STATE unknown connector {conn!r}")
        return False

    def _rt(self, conn) -> dict:
        rt = self._runtime.get(conn)
        if rt is None:
            rt = self._runtime[conn] = _new_runtime()
        return rt

    def _emit_log(self, msg):
        if self._log is not None:
            try:
                self._log(msg)
            except Exception:
                pass

    # --- persisted layer ---------------------------------------------

    def get_user(self, conn, key):
        self._check_thread()
        e = self._entry(conn)
        if e is None:
            raise KeyError(conn)
        if key not in USER_KEYS:
            raise KeyError(key)
        if key in e:
            return copy.deepcopy(e[key])
        if key in _USER_DEFAULTS:
            return _USER_DEFAULTS[key]
        raise KeyError(key)

    def set_user(self, conn, key, value) -> bool:
        self._check_thread()
        if self._closed or key not in USER_KEYS or not self._known(conn):
            return False
        entry = self._entry(conn)
        before_val = copy.deepcopy(entry.get(key))
        before_eff = self.effective(conn)
        if not set_monitor_field(self._cfg, conn, key, value):
            return False
        if entry.get(key) == before_val and type(entry.get(key)) is type(before_val):
            return False  # unchanged after clamping: no persist, no notify
        try:
            self._persist(self._cfg)
        except Exception as e:
            self._emit_log(f"STATE persist failed: {e.__class__.__name__}: {e}")
        if self.effective(conn) != before_eff:
            self._notify(conn, "change")
        return True

    # --- runtime layer -----------------------------------------------

    def set_runtime(self, conn, **kv) -> bool:
        self._check_thread()
        if self._closed or not self._known(conn):
            return False
        for k, v in kv.items():
            if k not in RUNTIME_SETTABLE or not isinstance(v, RUNTIME_SETTABLE[k]):
                return False
        rt = self._rt(conn)
        if all(rt[k] == v for k, v in kv.items()):
            return False
        before_eff = self.effective(conn)
        rt.update(kv)
        if self.effective(conn) != before_eff:
            self._notify(conn, "change")
        return True

    def get_runtime(self, conn) -> dict:
        self._check_thread()
        return dict(self._runtime.get(conn) or _new_runtime())

    # --- effective layer ---------------------------------------------

    def effective(self, conn) -> Effective:
        e = self._entry(conn) or {}
        rt = self._runtime.get(conn) or _new_runtime()
        user_mute = e.get("user_mute", _USER_DEFAULTS["user_mute"])
        return Effective(
            mute=bool(user_mute is not False or rt["occluded_mute"]),
            volume=int(e.get("volume", _USER_DEFAULTS["volume"])),
            paused=bool(rt["paused"]),
            fps=int(e.get("fps_limit", _USER_DEFAULTS["fps_limit"])),
        )

    def subscribe(self, conn, cb) -> Callable[[], None]:
        self._check_thread()
        subs = self._subs.setdefault(conn, [])
        subs.append(cb)

        def unsubscribe():
            try:
                subs.remove(cb)
            except ValueError:
                pass
        return unsubscribe

    # --- plugin lifecycle --------------------------------------------

    def begin_load(self, conn) -> int:
        """New load token. An unknown connector gets a token that no later
        plugin_ready/load_result will accept."""
        self._check_thread()
        self._next_token += 1
        if not self._known(conn):
            return self._next_token
        rt = self._rt(conn)
        rt.update(load_token=self._next_token, load_status="loading",
                  load_error="", plugin_ready=False)
        return self._next_token

    # --- staged loads: build the new plugin beside the committed one --

    def begin_stage(self, conn) -> int:
        """Token for a staged load. The committed plugin's token, ready flag
        and load status are untouched until commit_stage."""
        self._check_thread()
        self._next_token += 1
        if self._closed or not self._known(conn):
            return self._next_token
        rt = self._rt(conn)
        rt.update(staging=True, stage_token=self._next_token, load_error="")
        if rt["load_status"] != "ready":
            rt["load_status"] = "loading"     # nothing committed to keep showing
        return self._next_token

    def commit_stage(self, conn, token) -> bool:
        """The staged plugin becomes the committed one."""
        self._check_thread()
        if self._closed or not self._known(conn):
            return False
        rt = self._rt(conn)
        if not rt["staging"] or token != rt["stage_token"]:
            return False
        rt.update(load_token=token, load_status="ready", plugin_ready=False,
                  staging=False, load_error="")
        return True

    def fail_stage(self, conn, token, reason="") -> bool:
        """The staged load failed; the committed plugin's state is kept."""
        self._check_thread()
        if self._closed or not self._known(conn):
            return False
        rt = self._rt(conn)
        if not rt["staging"] or token != rt["stage_token"]:
            return False
        rt.update(staging=False, load_error=str(reason))
        if rt["load_status"] != "ready":
            rt["load_status"] = "failed"      # nothing committed is showing
        self._emit_log(f"STATE conn={conn} staged load failed: {reason}")
        return True

    def plugin_ready(self, conn, token) -> bool:
        self._check_thread()
        if self._closed or not self._known(conn):
            return False
        rt = self._rt(conn)
        if token != rt["load_token"]:
            return False
        rt["plugin_ready"] = True
        self._notify(conn, "ready")
        return True

    def load_result(self, conn, token, ok, reason="") -> bool:
        self._check_thread()
        if self._closed or not self._known(conn):
            return False
        rt = self._rt(conn)
        if token != rt["load_token"]:
            return False
        rt["load_status"] = "ready" if ok else "failed"
        rt["load_error"] = "" if ok else str(reason)
        if not ok:
            self._emit_log(f"STATE conn={conn} load failed: {reason}")
        return True

    def replay(self, conn, reason="replay") -> None:
        self._check_thread()
        if not self._closed:
            self._notify(conn, reason)

    def close(self) -> None:
        self._closed = True
        self._queue.clear()

    # --- delivery ----------------------------------------------------

    def _notify(self, conn, reason):
        self._queue.append((conn, reason))
        if self._delivering:
            return  # re-entrant: delivered after the current one, in order
        self._delivering = True
        try:
            while self._queue and not self._closed:
                c, r = self._queue.popleft()
                eff = self.effective(c)  # state at delivery time
                if self._log is not None:
                    p = eff.as_payload()
                    self._emit_log(f"STATE conn={c} reason={r} mute={int(p['mute'])} "
                                   f"volume={p['volume']} paused={int(p['paused'])} fps={p['fps']}")
                for cb in list(self._subs.get(c, ())):
                    try:
                        cb(c, eff, r)
                    except Exception as e:
                        self._emit_log(f"STATE subscriber failed conn={c}: "
                                       f"{e.__class__.__name__}: {e}")
        finally:
            self._delivering = False
            if self._closed:
                self._queue.clear()
