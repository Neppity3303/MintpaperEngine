import os
import sys

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk, GLib

from engine.base import MintpaperEvents
from engine.presets import union_needs

# Debug seam for the timeout path; read once.
try:
    SWAP_TIMEOUT_MS = max(100, int(os.environ.get("MINTPAPER_SWAP_TIMEOUT_MS", "10000")))
except ValueError:
    SWAP_TIMEOUT_MS = 10000
# Longest the new plugin waits silent for the old one's teardown.
REPLAY_HOLD_MAX_MS = 1500
DEBUG = bool(os.environ.get("MINTPAPER_DEBUG"))


class MintpaperEngine:
    def __init__(self, mon_data, store):
        # Identity and geometry only after startup; state lives in the store.
        self.mon = mon_data
        self.connector = mon_data['connector']
        self.store = store
        self.window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)

        screen = self.window.get_screen()
        visual = screen.get_rgba_visual()
        if visual:
            self.window.set_visual(visual)

        self.window.set_type_hint(Gdk.WindowTypeHint.DESKTOP)
        self.window.set_keep_below(True)
        self.window.set_decorated(False)
        self.window.set_accept_focus(False)
        self.window.set_skip_taskbar_hint(True)

        geo = mon_data.get('geometry', mon_data)
        self.window.move(geo['x'], geo['y'])
        self.window.resize(geo['w'], geo['h'])

        # Committed and staged plugins live side by side in a Stack; the
        # committed one stays visible until the staged one has loaded.
        self.container = Gtk.Stack()
        self.container.set_transition_type(Gtk.StackTransitionType.NONE)
        self.window.add(self.container)
        self.container.show()

        self.plugin = None              # committed plugin
        self.preset = None              # its Preset
        self._staged = None
        self._staged_preset = None
        self._staged_ready = False
        self._stage_cb = None
        self._stage_timer = 0
        self._retiring = set()
        self._closed = False
        # After a commit the new plugin stays silent (no state replay) until
        # the old one is gone: never two audible sources.
        self._hold_replay = False
        self._held_ready = False
        self._hold_timer = 0
        self._unsubscribe = store.subscribe(self.connector, self._on_state)

        # --- THE JANK TIMER (For the Dev Diary) ---
        # Wait 2000ms, then force the X11 window to the bottom of the stack
        GLib.timeout_add(2000, self._jank_push_back)

    def _jank_push_back(self):
        """The infamous wait-and-pray method."""
        if self.window.get_window():
            print("Mintpaper: 2000ms elapsed. Forcing window to background.")
            self.window.get_window().lower()
        return False # Returning False stops the timer from repeating

    # --- transactional preset load ---------------------------------

    @property
    def staged_preset(self):
        return self._staged_preset

    def needs(self):
        """Union of the committed and staged presets' needs (None = all)."""
        return union_needs(p.needs for p in (self.preset, self._staged_preset)
                           if p is not None)

    def swap(self, preset, plugin_class, settings, on_result):
        """Build ``plugin_class`` beside the committed plugin and switch to it
        once it reports a successful load. ``on_result(status, reason)`` gets
        "committed", "failed" or "superseded". Returns the stage token."""
        self._supersede()
        token = self.store.begin_stage(self.connector)
        try:
            plugin = plugin_class(self, settings)
        except Exception as e:
            self.store.fail_stage(self.connector, token, f"plugin raised {e!r}")
            print(f"PRESET rollback conn={self.connector} id={_pid(preset)} "
                  f"to={_pid(self.preset)} reason=plugin raised {e!r}", file=sys.stderr)
            _call(on_result, "failed", f"plugin raised {e!r}")
            return token
        plugin.token = token
        plugin.staged = True
        plugin.initial_state = self.store.effective(self.connector).as_payload()
        self._staged, self._staged_preset = plugin, preset
        self._staged_ready = False
        self._stage_cb = on_result
        self._stage_timer = GLib.timeout_add(SWAP_TIMEOUT_MS, self._on_stage_timeout, plugin)
        try:
            ok = plugin.setup()
            reason = "setup failed"
        except Exception as e:
            ok, reason = False, f"setup raised {e!r}"
        if not ok and self._staged is plugin:
            self._fail(plugin, reason)
        return token

    def attach(self, plugin, widget):
        """Plugins add their widget here (never to the container directly)."""
        plugin._mp_widget = widget
        self.container.add_named(widget, f"p{id(plugin):x}")
        widget.show()
        if self.plugin is None:
            # Nothing to keep on screen: show the new one straight away.
            self.container.set_visible_child(widget)
            self.window.show()
        # mpv needs an X window even while the child is hidden.
        widget.realize()

    def _cancel_timer(self):
        if self._stage_timer:
            GLib.source_remove(self._stage_timer)
            self._stage_timer = 0

    def _take_staged(self):
        self._cancel_timer()
        plugin, preset, cb = self._staged, self._staged_preset, self._stage_cb
        self._staged = self._staged_preset = self._stage_cb = None
        ready, self._staged_ready = self._staged_ready, False
        return plugin, preset, cb, ready

    def _supersede(self):
        if self._staged is None:
            return
        plugin, preset, cb, _ = self._take_staged()
        print(f"PRESET superseded conn={self.connector} id={_pid(preset)}", file=sys.stderr)
        self._retire(plugin)
        _call(cb, "superseded", "")

    def _on_stage_timeout(self, plugin):
        self._stage_timer = 0
        if plugin is self._staged:
            self._fail(plugin, "timeout")
        return GLib.SOURCE_REMOVE

    def _commit(self, plugin):
        plugin, preset, cb, ready = self._take_staged()
        old = self.plugin
        self.plugin, self.preset = plugin, preset
        plugin.staged = False
        widget = getattr(plugin, "_mp_widget", None)
        if widget is not None:
            self.container.set_visible_child(widget)
        try:
            plugin.shown()
        except Exception as e:
            print(f"Mintpaper: shown() failed: {e!r}", file=sys.stderr)
        # Silence the old plugin before the new one gets its state replayed:
        # never two audible sources.
        if old is not None:
            try:
                old.quiesce()
            except Exception as e:
                print(f"Mintpaper: quiesce failed: {e!r}", file=sys.stderr)
        self.store.commit_stage(self.connector, plugin.token)
        print(f"PRESET commit conn={self.connector} id={_pid(preset)}", file=sys.stderr)
        if old is None:
            if ready:
                self.store.plugin_ready(self.connector, plugin.token)
        else:
            self._end_hold()
            self._hold_replay, self._held_ready = True, ready
            t0 = GLib.get_monotonic_time()
            self._hold_timer = GLib.timeout_add(
                REPLAY_HOLD_MAX_MS, lambda: self._release_hold(plugin, t0, "timeout"))
            self._retire(old, on_done=lambda: self._release_hold(plugin, t0, "old retired"))
        _call(cb, "committed", "")
        if self.window.get_window():
            self.window.get_window().lower()

    def _end_hold(self):
        if self._hold_timer:
            GLib.source_remove(self._hold_timer)
            self._hold_timer = 0
        self._hold_replay = self._held_ready = False

    def _release_hold(self, plugin, t0, why):
        if why == "timeout":
            self._hold_timer = 0
        if not self._hold_replay or plugin is not self.plugin or self._closed:
            return GLib.SOURCE_REMOVE
        ready = self._held_ready
        self._end_hold()
        if DEBUG:
            ms = (GLib.get_monotonic_time() - t0) / 1000
            print(f"PRESET replay conn={self.connector} after {why} (+{ms:.0f} ms)",
                  file=sys.stderr)
        if ready:
            self.store.plugin_ready(self.connector, plugin.token)
        return GLib.SOURCE_REMOVE

    def _fail(self, plugin, reason):
        plugin, preset, cb, _ = self._take_staged()
        self._retire(plugin)
        self.store.fail_stage(self.connector, plugin.token, reason)
        print(f"PRESET rollback conn={self.connector} id={_pid(preset)} "
              f"to={_pid(self.preset)} reason={reason}", file=sys.stderr)
        _call(cb, "failed", str(reason))

    def _retire(self, plugin, on_done=None):
        if plugin is None:
            return
        self._retiring.add(plugin)

        def done():
            self._retiring.discard(plugin)
            if on_done is not None:
                on_done()
            w = getattr(plugin, "_mp_widget", None)
            if w is not None and w.get_parent() is self.container:
                self.container.remove(w)
        def run():
            # Deferred: a failure may be reported from inside the plugin's own
            # signal handler; never destroy its widget from there.
            if self._closed or plugin not in self._retiring:
                return GLib.SOURCE_REMOVE
            try:
                plugin.retire(done)
            except Exception as e:
                print(f"Mintpaper: retire failed: {e!r}", file=sys.stderr)
                done()
            return GLib.SOURCE_REMOVE
        if getattr(plugin, "_mp_widget", None) is not None:
            plugin._mp_widget.hide()
        GLib.idle_add(run, priority=GLib.PRIORITY_DEFAULT)

    # --- plugin -> engine (main thread) ---

    def notify_ready(self, plugin):
        if plugin is self.plugin and self._hold_replay:
            self._held_ready = True
        elif plugin is self.plugin:
            self.store.plugin_ready(self.connector, plugin.token)
        elif plugin is self._staged:
            self._staged_ready = True

    def notify_load(self, plugin, ok, reason=""):
        if plugin is self._staged:
            if ok:
                self._commit(plugin)
            else:
                self._fail(plugin, reason or "load failed")
        elif plugin is self.plugin:
            self.store.load_result(self.connector, plugin.token, ok, reason)

    # --- store -> plugin ---

    def _on_state(self, conn, eff, reason):
        plugin = self.plugin
        if plugin is not None and plugin.is_ready and not self._hold_replay:
            plugin.handle_event(MintpaperEvents.APPLY_STATE, eff.as_payload())

    # --- input (bypasses the store) ---

    def handle_event(self, event_type, data):
        plugin = self.plugin
        if plugin is not None and plugin.is_ready:
            plugin.handle_event(event_type, data)

    def close(self):
        unsub, self._unsubscribe = self._unsubscribe, None
        if unsub is not None:
            unsub()

    def shutdown(self):
        """Quit: tear down committed, staged and retiring plugins."""
        self._closed = True
        self._end_hold()
        staged, _, _, _ = self._take_staged()
        for p in [staged, self.plugin] + list(self._retiring):
            if p is None:
                continue
            try:
                p.teardown()
            except Exception as e:
                print(f"Mintpaper: error tearing down plugin: {e!r}", file=sys.stderr)
        self.plugin = None
        self._retiring.clear()


def _pid(preset):
    return preset.id if preset is not None else "none"


def _call(cb, status, reason):
    if cb is not None:
        try:
            cb(status, reason)
        except Exception as e:
            print(f"Mintpaper: swap callback failed: {e!r}", file=sys.stderr)
