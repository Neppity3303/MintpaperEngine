"""Event-driven occlusion tracker ("Coma Tracker") on libwnck.

Wnck window/screen signals feed a short coalescing timeout; each recompute
reads cached Wnck state in-process (no subprocesses) and computes, per monitor,
the union of visible windows over the monitor's work area:

  coverage > 1%   -> occluded_mute=True
  coverage >= 99% -> paused=True

Results are written to the StateStore's runtime layer, keyed by connector.
The store dedupes and derives the effective state, so occlusion never
touches the user's own mute. GDK monitor indices are used only to query
Gdk.Monitor work areas; the index -> connector map is frozen at startup and
validated on monitor changes (hotplug isn't handled yet).
"""

import os
import sys
import time

import gi
gi.require_version('Gdk', '3.0')
from gi.repository import Gdk, GLib

from engine import coverage

try:
    gi.require_version('Wnck', '3.0')
    from gi.repository import Wnck
except (ValueError, ImportError):
    Wnck = None

try:
    gi.require_version('GdkX11', '3.0')
    from gi.repository import GdkX11
except (ValueError, ImportError):
    GdkX11 = None

DEBUG = bool(os.environ.get("MINTPAPER_DEBUG"))

# Throttle: a burst of window events (e.g. a drag) recomputes at most ~10x/s.
RECOMPUTE_DELAY_MS = 100
# Window-manager restarts briefly report no active workspace; wait them out.
WM_SETTLE_DELAY_MS = 300
# Gdk.Monitor.get_workarea() is an X round-trip (~5 ms measured in-app), so
# work areas are cached: refreshed on monitor/workspace/WM changes, and at
# most this often otherwise (a panel move re-constrains windows, which
# triggers a recompute, so staleness stays bounded without a polling timer).
WORKAREA_MAX_AGE_S = 2.0

_client_type_set = False


def _log(msg):
    print(f"Mintpaper: {msg}", file=sys.stderr)


class MintpaperTracker:
    def __init__(self, engines=None, store=None):
        self.engines = engines if engines is not None else []
        self.store = store
        # Frozen at startup: GDK index -> connector, and the logical rect the
        # index had then (validity check only, never identity).
        self._targets = {e.mon['id']: e.mon['connector'] for e in self.engines}
        self._target_rects = {
            e.mon['id']: (e.mon['geometry']['x'], e.mon['geometry']['y'],
                          e.mon['geometry']['w'], e.mon['geometry']['h'])
            for e in self.engines}
        self._frozen = False
        self.monitors = []          # [{"id"}] for GDK indices that have an engine
        self._screen = None
        self._display = None
        self._own_gtk_windows = []
        self._timer = None
        self._screen_handlers = []
        self._window_handlers = {}  # Wnck.Window -> [handler ids]
        self._display_handlers = []
        self._gdk_screen_handlers = []
        self._started = False
        self._workareas = {}        # monitor index -> physical rect
        self._workareas_time = 0.0
        self._workarea_cache_hit = False
        self._trailing_timer = None  # one refresh after activity settles

    # --- lifecycle ---

    def start(self):
        """Begin tracking. Returns False (occlusion disabled) when libwnck or
        an X11 display is unavailable; the app keeps running either way."""
        try:
            return self._start()
        except Exception as e:
            _log(f"occlusion disabled (tracker failed to start: {e!r})")
            self.stop()
            return False

    def _start(self):
        global _client_type_set
        reason = self._unavailable_reason()
        if reason:
            _log(f"X11 only: occlusion disabled ({reason})")
            return False

        if not _client_type_set:
            Wnck.set_client_type(Wnck.ClientType.PAGER)
            _client_type_set = True
        self._screen = Wnck.Screen.get_default()
        if self._screen is None:
            _log("X11 only: occlusion disabled (no Wnck screen)")
            return False
        self._screen.force_update()

        s = self._screen
        self._screen_handlers = [
            s.connect("window-opened", self._on_window_opened),
            s.connect("window-closed", self._on_window_closed),
            s.connect("active-workspace-changed", self._on_workarea_changed),
            s.connect("workspace-created", self._on_changed),
            s.connect("workspace-destroyed", self._on_changed),
            s.connect("viewports-changed", self._on_changed),
            s.connect("showing-desktop-changed", self._on_changed),
            s.connect("window-manager-changed", self._on_wm_changed),

        ]
        for w in s.get_windows():
            self._attach(w)

        self._display = Gdk.Display.get_default()
        self._display_handlers = [
            self._display.connect("monitor-added", self._on_monitors_changed),
            self._display.connect("monitor-removed", self._on_monitors_changed),
        ]
        gdk_screen = Gdk.Screen.get_default()
        self._gdk_screen_handlers = [
            (gdk_screen, gdk_screen.connect("monitors-changed", self._on_monitors_changed)),
            (gdk_screen, gdk_screen.connect("size-changed", self._on_monitors_changed)),
        ]

        self._refresh_monitors()
        self._started = True
        self._schedule(0)
        return True

    def stop(self):
        """Disconnect everything. Idempotent."""
        if self._timer is not None:
            GLib.source_remove(self._timer)
            self._timer = None
        if self._trailing_timer is not None:
            GLib.source_remove(self._trailing_timer)
            self._trailing_timer = None
        for w, ids in list(self._window_handlers.items()):
            for hid in ids:
                self._safe_disconnect(w, hid)
        self._window_handlers.clear()
        if self._screen is not None:
            for hid in self._screen_handlers:
                self._safe_disconnect(self._screen, hid)
        self._screen_handlers = []
        if self._display is not None:
            for hid in self._display_handlers:
                self._safe_disconnect(self._display, hid)
        self._display_handlers = []
        for obj, hid in self._gdk_screen_handlers:
            self._safe_disconnect(obj, hid)
        self._gdk_screen_handlers = []
        self.engines = []
        self._started = False

    def add_own_window(self, gtk_window):
        """Exclude another of our own windows (e.g. the editor) from coverage."""
        self._own_gtk_windows.append(gtk_window)

    # --- setup helpers ---

    @staticmethod
    def _unavailable_reason():
        if Wnck is None:
            return "libwnck 3.0 not installed"
        if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland":
            return "Wayland session"
        display = Gdk.Display.get_default()
        if display is None:
            return "no display"
        if GdkX11 is None or not isinstance(display, GdkX11.X11Display):
            return "not an X11 display"
        return None

    @staticmethod
    def _safe_disconnect(obj, hid):
        try:
            obj.disconnect(hid)
        except Exception:
            pass

    def _refresh_monitors(self):
        display = Gdk.Display.get_default()
        self.monitors = []
        if display is None:
            return
        live = {}
        for i in range(display.get_n_monitors()):
            mon = display.get_monitor(i)
            if mon is None:
                continue
            g = mon.get_geometry()
            live[i] = (g.x, g.y, g.width, g.height)
        valid = coverage.index_map_valid(self._target_rects, live)
        if not valid and not self._frozen:
            _log("occlusion frozen: monitor layout changed (hotplug isn't handled yet)")
            # Never leave a wallpaper silenced or paused by stale occlusion:
            # while frozen, every monitor plays as the user configured.
            if self.store is not None:
                for conn in self._targets.values():
                    self.store.set_runtime(conn, occluded_mute=False, paused=False)
        elif valid and self._frozen:
            _log("occlusion resumed: monitor layout matches startup again")
        self._frozen = not valid
        self.monitors = [{"id": i} for i in sorted(self._targets) if i in live]

    def _attach(self, w):
        if w in self._window_handlers:
            return
        self._window_handlers[w] = [
            w.connect("geometry-changed", self._on_changed),
            w.connect("state-changed", self._on_changed),
            w.connect("workspace-changed", self._on_changed),
            w.connect("type-changed", self._on_changed),
        ]

    def _detach(self, w):
        for hid in self._window_handlers.pop(w, []):
            self._safe_disconnect(w, hid)

    # --- signal handlers (all cheap: just schedule) ---

    def _on_window_opened(self, screen, w):
        self._attach(w)
        self._schedule()

    def _on_window_closed(self, screen, w):
        self._detach(w)
        self._schedule()

    def _on_wm_changed(self, *args):
        self._workareas_time = 0.0
        self._schedule(WM_SETTLE_DELAY_MS)

    def _on_monitors_changed(self, *args):
        self._refresh_monitors()
        self._workareas_time = 0.0
        self._schedule()

    def _on_workarea_changed(self, *args):
        self._workareas_time = 0.0
        self._schedule()

    def _on_changed(self, *args):
        self._schedule()

    def _schedule(self, delay_ms=RECOMPUTE_DELAY_MS):
        # Throttle, not debounce: an already-armed timer is left alone so a
        # continuous drag still recomputes every ~100 ms.
        if self._timer is not None:
            return
        self._timer = GLib.timeout_add(delay_ms, self._recompute, priority=GLib.PRIORITY_DEFAULT)

    # --- recompute ---

    def _own_xids(self):
        xids = set()
        for engine in self.engines:
            gdk_win = engine.window.get_window() if engine.window else None
            if gdk_win is not None:
                xids.add(gdk_win.get_xid())
        for gtk_win in self._own_gtk_windows:
            gdk_win = gtk_win.get_window()
            if gdk_win is not None:
                xids.add(gdk_win.get_xid())
        return xids

    def _recompute(self):
        self._timer = None
        try:
            self._recompute_inner()
        except Exception as e:
            _log(f"tracker recompute failed: {e!r}")
        return GLib.SOURCE_REMOVE

    def _recompute_inner(self):
        if not self._started or not self.engines or self._frozen:
            return
        screen = self._screen
        active_ws = screen.get_active_workspace()
        if active_ws is None or screen.get_window_manager_name() is None:
            # WM restarting: keep previous state rather than flapping.
            self._schedule(WM_SETTLE_DELAY_MS)
            return

        display = Gdk.Display.get_default()
        if display is None:
            return

        wins, docks = [], []
        if not screen.get_showing_desktop():
            own_pid = os.getpid()
            own_xids = self._own_xids()
            for w in screen.get_windows():
                try:
                    if w.get_pid() == own_pid or w.get_xid() in own_xids:
                        continue
                    wtype = w.get_window_type()
                    if wtype == Wnck.WindowType.DESKTOP:
                        continue
                    if w.is_minimized() or w.is_shaded():
                        continue
                    rect = coverage.from_xywh(*w.get_geometry())
                    if wtype == Wnck.WindowType.DOCK:
                        docks.append(rect)  # panels are sticky; no workspace filter
                    elif w.is_visible_on_workspace(active_ws):
                        wins.append(rect)
                except Exception:
                    continue  # window vanished mid-recompute

        workareas = self._get_workareas(display)
        if self._workarea_cache_hit and self._trailing_timer is None:
            # This recompute used cached work areas; re-check once after the
            # cache expires so a panel move can't leave a stale rect in place.
            self._trailing_timer = GLib.timeout_add(
                int(WORKAREA_MAX_AGE_S * 1000), self._trailing_refresh,
                priority=GLib.PRIORITY_DEFAULT)
        for m in self.monitors:
            bounds = workareas.get(m["id"])
            if bounds is None:
                continue
            covered, usable = coverage.covered_area(bounds, wins, docks)
            should_mute, should_pause = coverage.evaluate(covered, usable)
            self._dispatch(m, covered, usable, should_mute, should_pause)

    def _get_workareas(self, display):
        """Physical work-area rect per monitor index, cached (see
        WORKAREA_MAX_AGE_S)."""
        now = time.monotonic()
        if self._workareas and now - self._workareas_time < WORKAREA_MAX_AGE_S:
            self._workarea_cache_hit = True
            return self._workareas
        self._workarea_cache_hit = False
        workareas = {}
        for m in self.monitors:
            mon = display.get_monitor(m["id"])
            if mon is None:
                continue
            wa = mon.get_workarea()
            if wa.width <= 0 or wa.height <= 0:
                wa = mon.get_geometry()
            workareas[m["id"]] = coverage.scale_rect(
                coverage.from_xywh(wa.x, wa.y, wa.width, wa.height),
                mon.get_scale_factor())
        self._workareas = workareas
        self._workareas_time = now
        return workareas

    def _trailing_refresh(self):
        self._trailing_timer = None
        self._workareas_time = 0.0
        self._schedule(0)
        return GLib.SOURCE_REMOVE

    def _dispatch(self, m, covered, usable, should_mute, should_pause):
        if self._frozen or self.store is None:
            return
        conn = self._targets.get(m["id"])
        if conn is None:
            return
        changed = self.store.set_runtime(conn, occluded_mute=bool(should_mute),
                                         paused=bool(should_pause))
        if changed and DEBUG:
            _log(f"TRACKER mon={m['id']} conn={conn} cov={covered}/{usable} "
                 f"mute={int(should_mute)} pause={int(should_pause)} t={time.monotonic():.3f}")
