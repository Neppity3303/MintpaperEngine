import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk, GLib

from engine.base import MintpaperEvents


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

        self.container = Gtk.Box()
        self.window.add(self.container)

        self.plugin = None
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

    def load_plugin(self, plugin_class, settings):
        token = self.store.begin_load(self.connector)

        if self.plugin:
            old, self.plugin = self.plugin, None
            old.teardown()
            for child in self.container.get_children():
                self.container.remove(child)

        plugin = plugin_class(self, settings)
        plugin.token = token
        plugin.initial_state = self.store.effective(self.connector).as_payload()
        # Assigned before setup(): mark_ready may fire synchronously inside it.
        self.plugin = plugin
        try:
            ok = plugin.setup()
            reason = "setup failed"
        except Exception as e:
            ok, reason = False, f"setup raised {e!r}"
        if not ok:
            print(f"Mintpaper: Failed to load plugin {plugin_class.__name__}: {reason}")
            self.store.load_result(self.connector, token, False, reason)
            if self.plugin is plugin:
                self.plugin = None
            self.window.show_all()

        # --- THE HOT-SWAP LAYER FIX ---
        # Force the window back down immediately after drawing the new wallpaper
        if self.window.get_window():
            self.window.get_window().lower()
        return bool(ok)

    # --- plugin -> engine (main thread) ---

    def notify_ready(self, plugin):
        if plugin is self.plugin:
            self.store.plugin_ready(self.connector, plugin.token)

    def notify_load(self, plugin, ok, reason=""):
        if plugin is self.plugin:
            self.store.load_result(self.connector, plugin.token, ok, reason)

    # --- store -> plugin ---

    def _on_state(self, conn, eff, reason):
        plugin = self.plugin
        if plugin is not None and plugin.is_ready:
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
