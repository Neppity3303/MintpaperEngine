"""Module registry. Main-thread only; no ``gi``.

The registry is the single writer of ``cfg["modules"]``. A module runs iff it
is enabled, available in this session, needed by some active preset, and the
modules it requires are running.
"""

from __future__ import annotations

import threading
from typing import Callable, NamedTuple

from engine.config import set_module_enabled
from engine.session import gating_session


class ModuleState(NamedTuple):
    kind: str        # running | stopped | idle | unavailable | failed
    reason: str = ""


class EngineModule:
    id = ""
    title = ""
    description = ""
    cost = "low"                      # low | medium | high
    sessions = frozenset({"x11"})
    provides = frozenset()
    requires = frozenset()
    default_enabled = False

    def available(self, session) -> tuple:
        if session not in self.sessions:
            return False, f"needs an {' or '.join(sorted(self.sessions))} session"
        return True, ""

    def start(self, ctx) -> None:     # main thread, returns fast
        raise NotImplementedError

    def stop(self) -> None:           # idempotent, never blocks
        raise NotImplementedError


class ModuleContext:
    """What a module may use. main.py builds it with GLib-backed callables."""

    def __init__(self, *, session, log, monitors, idle, timeout_ms, timeout_s,
                 remove_source, dispatch, broadcast, quitting):
        self.session = session
        self.log = log
        self.monitors = monitors
        self.idle = idle
        self.timeout_ms = timeout_ms
        self.timeout_s = timeout_s
        self.remove_source = remove_source
        self.dispatch = dispatch
        self.broadcast = broadcast
        self.quitting = quitting
        self.stats_extra = {}
        self.module_failed = lambda mid, reason: None   # set by the registry


class ModuleRegistry:
    def __init__(self, modules: dict, cfg: dict, persist: Callable, ctx: ModuleContext,
                 session: str):
        self._modules = dict(modules)
        self._cfg = cfg
        self._persist = persist
        self._ctx = ctx
        self._session = gating_session(session)
        self._running = set()
        self._failed = {}             # id -> reason
        self._states = {}
        self._needs = lambda: None
        self._closed = False
        self._listeners = []
        self._thread = threading.get_ident()
        ctx.module_failed = self._module_failed_any_thread

    # --- helpers --------------------------------------------------------

    def _check_thread(self):
        if threading.get_ident() != self._thread:
            raise RuntimeError("ModuleRegistry used off the main thread")

    def _log(self, msg):
        if self._ctx.log:
            self._ctx.log(msg)

    def enabled(self, mid) -> bool:
        mods = self._cfg.get("modules") or {}
        val = mods.get(mid)
        return val if isinstance(val, bool) else self._modules[mid].default_enabled

    # --- lifecycle ------------------------------------------------------

    def start_enabled(self) -> None:
        self._check_thread()
        self.reconcile()

    def set_needs_provider(self, fn) -> None:
        """Hook: fn() -> frozenset of capability names, or None (= all)."""
        self._check_thread()
        self._needs = fn

    def reconcile(self) -> None:
        self._check_thread()
        if self._closed:
            return
        needs = self._needs()
        for mid, mod in self._modules.items():
            ok, why = mod.available(self._session)
            if not ok:
                self._stop(mid)
                self._states[mid] = ModuleState("unavailable", why)
                continue
            if not self.enabled(mid):
                self._stop(mid)
                self._failed.pop(mid, None)
                self._states[mid] = ModuleState("stopped")
                continue
            if mid in self._failed:
                self._stop(mid)
                self._states[mid] = ModuleState("failed", self._failed[mid])
                continue
            if needs is not None and not (mod.provides & needs):
                self._stop(mid)
                self._states[mid] = ModuleState("idle", "no active preset uses it")
                continue
            missing = sorted(r for r in mod.requires if r not in self._running)
            if missing:
                self._stop(mid)
                self._states[mid] = ModuleState("idle", f"waiting for {', '.join(missing)}")
                continue
            if mid not in self._running:
                try:
                    mod.start(self._ctx)
                except Exception as e:
                    reason = f"{e.__class__.__name__}: {e}"[:160]
                    self._failed[mid] = reason
                    self._states[mid] = ModuleState("failed", reason)
                    self._log(f"MODULE failed id={mid}: {reason}")
                    continue
                self._running.add(mid)
                self._log(f"MODULE start id={mid}")
            self._states[mid] = ModuleState("running")
        # A stop above may have broken a later module's requirement chain,
        # and an earlier module may depend on a later one: settle once more.
        for mid, mod in self._modules.items():
            if mid in self._running and any(r not in self._running for r in mod.requires):
                self._stop(mid)
                missing = sorted(r for r in mod.requires if r not in self._running)
                self._states[mid] = ModuleState("idle", f"waiting for {', '.join(missing)}")
        self._notify()

    def add_listener(self, fn) -> None:
        """fn() is called on the main thread after every reconcile."""
        self._listeners.append(fn)

    def _notify(self):
        for fn in list(self._listeners):
            try:
                fn()
            except Exception as e:
                self._log(f"MODULE listener error: {e!r}")

    def _stop(self, mid):
        if mid in self._running:
            self._running.discard(mid)
            try:
                self._modules[mid].stop()
            except Exception as e:
                self._log(f"MODULE stop error id={mid}: {e!r}")
            self._log(f"MODULE stop id={mid}")

    def set_enabled(self, mid, enabled) -> tuple:
        self._check_thread()
        if self._closed:
            return False, "shutting down"
        if mid not in self._modules:
            return False, "unknown module"
        if not isinstance(enabled, bool):
            return False, "not a boolean"
        if enabled:
            ok, why = self._modules[mid].available(self._session)
            if not ok:
                return False, why
        before = self.enabled(mid)
        if not set_module_enabled(self._cfg, mid, enabled, self._modules):
            return False, "invalid module setting"
        self._failed.pop(mid, None)       # an explicit toggle retries
        self.reconcile()
        if enabled and self._states.get(mid, ModuleState("")).kind == "failed":
            reason = self._states[mid].reason
            set_module_enabled(self._cfg, mid, before, self._modules)
            self.reconcile()
            self._failed[mid] = reason
            self._states[mid] = ModuleState("failed", reason)
            return False, reason
        if before != enabled:
            try:
                self._persist(self._cfg)
            except Exception as e:
                self._log(f"MODULE persist failed: {e!r}")
        return True, ""

    def states(self) -> list:
        return [(m, self._states.get(mid, ModuleState("stopped")))
                for mid, m in self._modules.items()]

    def is_running(self, mid) -> bool:
        return mid in self._running

    def stop_all(self) -> None:
        self._check_thread()
        for mid in reversed(list(self._modules)):
            self._stop(mid)
        self._closed = True

    # --- failures reported by module worker threads ---------------------

    def _module_failed_any_thread(self, mid, reason):
        if threading.get_ident() == self._thread:
            self._module_failed(mid, reason)
        else:
            self._ctx.idle(self._module_failed, mid, reason)

    def _module_failed(self, mid, reason):
        if self._closed or mid not in self._running:
            return False
        self._failed[mid] = str(reason)[:160]
        self._log(f"MODULE failed id={mid}: {reason}")
        self.reconcile()
        return False
