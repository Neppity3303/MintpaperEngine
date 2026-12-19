import os
import gi
gi.require_version('Gtk', '3.0')
gi.require_version('AyatanaAppIndicator3', '0.1')
from gi.repository import Gdk, Gtk, GLib
from gi.repository import AyatanaAppIndicator3 as AppIndicator
import signal
import sys
from pathlib import Path
from datetime import datetime, timezone
import fcntl

from engine.window import MintpaperEngine
from engine.display import probe_monitors
from engine.config import (backup_file, config_paths, existing_backup, load_config,
                           needs_backup, prepare_config, to_engine_monitors)
from engine.state import StateStore
from engine.config_writer import ConfigWriter
from engine.modules import build_modules
from engine.modules.registry import ModuleContext, ModuleRegistry
from engine.session import detect_session
from engine.tracker import MintpaperTracker
from plugins.webview import WebviewPlugin
from plugins.mp4 import Mp4Plugin
from ui.editor import MintpaperEditor


class MintpaperApp:

    # Global so the descriptor is not garbage collected.
    _single_instance_fd = None


    @staticmethod
    def enforce_single_instance():
        """Acquires an exclusive, non blocking lock on a lockfile to ensure only one instance of Mintpaper Engine runs at a time. Releases automatically if the process crashes or exits."""
        global _single_instance_fd

        runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
        if runtime_dir:
            lock_file = Path(runtime_dir) / "mintpaper.lock"
        else:
            lock_file = Path.home() / ".cache" / "mintpaper.lock"

        try:
            if not runtime_dir:
                lock_file.parent.mkdir(parents=True, exist_ok=True)
            _single_instance_fd = open(lock_file, "a")
            fcntl.flock(_single_instance_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("MintpaperEngine is already running. Exiting.")
            sys.exit(1)
        except OSError as e:
            if _single_instance_fd is not None:
                _single_instance_fd.close()
                _single_instance_fd = None
            print(f"Warning: failed to acquire single-instance lock: {e}", file=sys.stderr)

    def __init__(self):
        self._load_config()
        debug_log = ((lambda msg: print(msg, file=sys.stderr))
                     if os.environ.get("MINTPAPER_DEBUG") else None)
        # Single source of truth: persisted (cfg) / runtime / effective state.
        self.store = StateStore(self.cfg, persist=self.writer.schedule, log=debug_log)
        self.engines = []

        for mon_data in self.config.get('monitors', []):
            engine = MintpaperEngine(mon_data, self.store)
            self._load_path(engine, self.store.get_user(engine.connector, 'active_preset_path'))
            self.engines.append(engine)

        # Event-driven occlusion tracking (libwnck); no polling timer.
        self.tracker = MintpaperTracker(self.engines, self.store)
        self.tracker.start()

        self._quitting = False

        # Optional modules: mouse input, system/GPU stats for presets.
        display = Gdk.Display.get_default()
        backend = {"GdkX11Display": "x11", "GdkWaylandDisplay": "wayland"}.get(
            type(display).__name__) if display is not None else None
        self.session, source = detect_session(os.environ, backend)
        if debug_log:
            debug_log(f"SESSION {self.session} (source={source})")
        self.modules = ModuleRegistry(build_modules(), self.cfg, self.writer.schedule,
                                      self._module_context(debug_log), self.session)
        self.modules.start_enabled()

        # Launch the temporary UI
        self.ui = MintpaperEditor(self)
        self.tracker.add_own_window(self.ui)
        self.setup_tray()


    def _load_config(self):
        """Startup config load. The only blocking config I/O outside
        quit: it runs before Gtk.main(). Later writes go through ConfigWriter."""
        infos = probe_monitors()
        new_path, legacy_path = config_paths(os.environ)
        res = load_config(new_path, legacy_path)
        now = datetime.now(timezone.utc)

        readonly = res.kind == "future"
        if needs_backup(res):
            try:
                bak = existing_backup(res.source, new_path.parent)
                if bak is None:
                    bak = backup_file(res.source, new_path.parent, now)
                    print(f"CONFIG backed up {res.source} to {bak}", file=sys.stderr)
                else:
                    print(f"CONFIG {res.source} already backed up as {bak}", file=sys.stderr)
            except OSError as e:
                print(f"CONFIG backup of {res.source} failed: {e}", file=sys.stderr)
                if res.source == new_path:
                    # Never overwrite a file we could not back up.
                    readonly = True

        self.cfg, notes = prepare_config(res, infos, now)
        for note in notes:
            print(f"CONFIG {note}", file=sys.stderr)
        if readonly:
            print(f"CONFIG {new_path} is read-only for this session; changes will not be saved",
                  file=sys.stderr)

        self.writer = ConfigWriter(new_path, readonly=readonly)
        self.writer.schedule(self.cfg)
        # Runtime view: one v1-shaped dict per engine, paired by index.
        self.config = {"monitors": to_engine_monitors(self.cfg, infos)}

    @staticmethod
    def plugin_for_path(path):
        """(plugin class, settings) for a preset path, or None. Settings carry
        the path only; audio/fps/pause state arrives via APPLY_STATE."""
        ext = path.lower().rsplit('.', 1)[-1] if isinstance(path, str) and '.' in path else ""
        if ext == 'mp4':
            return Mp4Plugin, {"video_path": path}
        if ext == 'html':
            return WebviewPlugin, {"html_path": path}
        return None

    def _load_path(self, engine, path):
        choice = self.plugin_for_path(path)
        if choice is None:
            print(f"Mintpaper: no plugin for preset {path!r} on {engine.connector}", file=sys.stderr)
            return False
        cls, settings = choice
        return engine.load_plugin(cls, settings)

    def load_preset_to_monitor(self, mon_idx, file_path):
        print(f"Engine: Routing {file_path} to Monitor {mon_idx}")
        engine = self.engines[mon_idx]
        conn = engine.connector
        # Known gap until P5: the path is committed before the plugin loads.
        if not self.store.set_user(conn, 'active_preset_path', file_path) \
                and self.store.get_user(conn, 'active_preset_path') != file_path:
            print(f"CONFIG preset path rejected, not loading: {file_path!r}", file=sys.stderr)
            return
        self._load_path(engine, file_path)

    def setup_tray(self):

        icon_path = os.path.abspath("assets/mpe.png")
        self.indicator= AppIndicator.Indicator.new(
            "mintpaper-engine",
            icon_path,
            AppIndicator.IndicatorCategory.APPLICATION_STATUS
        )
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.indicator.set_menu(self.build_tray_menu())

    def build_tray_menu(self):
        menu = Gtk.Menu()

        item_editor = Gtk.MenuItem(label="Open Editor")
        item_editor.connect("activate", self.show_editor)
        menu.append(item_editor)

        item_quit = Gtk.MenuItem(label="Quit Mintpaper")
        item_quit.connect("activate", self.quit)
        menu.append(item_quit)

        menu.show_all()
        return menu

    def show_editor(self, source):
        self.ui.show_all()
        self.ui.present()

    # --- Modules ---

    def _module_context(self, log):
        def idle(fn, *a):
            def call():
                fn(*a)
                return GLib.SOURCE_REMOVE
            GLib.idle_add(call, priority=GLib.PRIORITY_DEFAULT)

        def dispatch(idx, event_type, payload):
            if not self._quitting and 0 <= idx < len(self.engines):
                self.engines[idx].handle_event(event_type, payload)

        def broadcast(event_type, payload):
            if not self._quitting:
                for engine in self.engines:
                    engine.handle_event(event_type, payload)

        return ModuleContext(
            session=self.session, log=log,
            monitors=lambda: [engine.mon for engine in self.engines],
            idle=idle,
            timeout_ms=lambda ms, fn: GLib.timeout_add(ms, fn),
            timeout_s=lambda s, fn: GLib.timeout_add_seconds(s, fn),
            remove_source=GLib.source_remove,
            dispatch=dispatch, broadcast=broadcast,
            quitting=lambda: self._quitting)

    # --- Pointer input: see engine/modules/mouse.py ---

    def quit(self, *args):
        """Shut down cleanly. Safe to call more than once and from any GLib
        callback (tray menu item or Unix signal source)."""
        if self._quitting:
            return GLib.SOURCE_REMOVE
        self._quitting = True

        # Stop state delivery, then persist unsaved settings before anything
        # is torn down.
        self.store.close()
        self.writer.flush_now()

        self.modules.stop_all()
        self.ui.shutdown()

        self.tracker.stop()

        for engine in self.engines:
            try:
                if engine.plugin:
                    engine.plugin.teardown()
                engine.close()
                engine.window.destroy()
            except Exception as e:
                print(f"Mintpaper: error tearing down engine: {e}", file=sys.stderr)

        # Leave the main loop; run() returns and the process exits normally.
        Gtk.main_quit()
        return GLib.SOURCE_REMOVE

    def run(self):
        # Handle signals inside the GLib main loop instead of Python signal
        # handlers, so shutdown never raises SystemExit mid-callback.
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self.quit)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self.quit)
        Gtk.main()

if __name__ == "__main__":
    MintpaperApp.enforce_single_instance()
    app = MintpaperApp()
    app.run()