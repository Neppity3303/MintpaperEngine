import os
# WebKitGTK's DMABUF renderer can't create a GBM/EGL display on some setups
# (Mint 27 + NVIDIA: "Could not create GBM EGL display: EGL_NOT_INITIALIZED.
# Aborting..."). Fall back to its shared-memory path unless the user chose.
os.environ.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")
import gi
# Pin GTK 3 before anything imports gi.repository: newer PyGObject (Mint 27)
# otherwise loads Gdk 4.0 for an unversioned import, and GTK 3 then fails.
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('AyatanaAppIndicator3', '0.1')
from gi.repository import Gdk, Gtk, GLib
from gi.repository import AyatanaAppIndicator3 as AppIndicator
import signal
import sys
from pathlib import Path
from datetime import datetime, timezone
import fcntl
import threading

from engine.window import MintpaperEngine
from engine.display import probe_monitors
from engine.config import (backup_file, config_paths, existing_backup, load_config,
                           needs_backup, prepare_config, to_engine_monitors)
from engine.state import StateStore
from engine.config_writer import ConfigWriter
from engine import autostart
from engine import presets as P
from engine.modules import build_modules
from engine.modules.registry import ModuleContext, ModuleRegistry
from engine.session import detect_session
from engine.thumbnail_gen import ThumbnailService
from engine.tracker import MintpaperTracker
from engine.version import INSTALL_KIND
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
        self._quitting = False
        self._load_config()
        debug_log = ((lambda msg: print(msg, file=sys.stderr))
                     if os.environ.get("MINTPAPER_DEBUG") else None)
        # Single source of truth: persisted (cfg) / runtime / effective state.
        self.store = StateStore(self.cfg, persist=self.writer.schedule, log=debug_log)
        self.engines = []
        self.modules = None
        self.ui = None
        self._select_seq = {}
        # connector -> saved preset id that is not installed (config keeps it)
        self.missing_presets = {}

        # Engines exist before any preset loads, so the module needs
        # provider sees every engine from the first reconcile.
        for mon_data in self.config.get('monitors', []):
            self.engines.append(MintpaperEngine(mon_data, self.store))
        for engine in self.engines:
            self._start_preset(engine)

        # Event-driven occlusion tracking (libwnck); no polling timer.
        self.tracker = MintpaperTracker(self.engines, self.store)
        self.tracker.start()

        # Optional modules: mouse input, system/GPU stats for presets.
        display = Gdk.Display.get_default()
        backend = {"GdkX11Display": "x11", "GdkWaylandDisplay": "wayland"}.get(
            type(display).__name__) if display is not None else None
        self.session, source = detect_session(os.environ, backend)
        if debug_log:
            debug_log(f"SESSION {self.session} (source={source})")
        self.modules = ModuleRegistry(build_modules(), self.cfg, self.writer.schedule,
                                      self._module_context(debug_log), self.session)
        # Modules run only while some active (or loading) preset needs them.
        self.modules.set_needs_provider(self._active_capabilities)
        self.modules.start_enabled()

        # Thumbnails for the editor's sidebar and monitor map (worker thread).
        self.thumbs = ThumbnailService(log=debug_log)
        self.ui = MintpaperEditor(self)
        self.tracker.add_own_window(self.ui)
        self.setup_tray()
        self._first_run()


    def _load_config(self):
        """Startup config load. The only blocking config I/O outside
        quit: it runs before Gtk.main(). Later writes go through ConfigWriter."""
        infos = probe_monitors()
        new_path, legacy_path = config_paths(os.environ)
        res = load_config(new_path, legacy_path)
        now = datetime.now(timezone.utc)

        readonly = res.kind == "future"
        self.preset_roots = P.roots()
        repo = P.repo_dir()

        def migrator(raw):
            return P.migrate_config(raw, self.preset_roots, repo)

        # A v2 file is backed up once before its preset paths become ids.
        if needs_backup(res) or (res.kind == "v2" and P.needs_migration(res.data)):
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

        self.cfg, notes = prepare_config(res, infos, now, preset_migrator=migrator)
        for note in notes:
            print(f"CONFIG {note}", file=sys.stderr)
        if readonly:
            print(f"CONFIG {new_path} is read-only for this session; changes will not be saved",
                  file=sys.stderr)

        self.writer = ConfigWriter(new_path, readonly=readonly)
        self.writer.schedule(self.cfg)
        # Runtime view: one v1-shaped dict per engine, paired by index.
        self.config = {"monitors": to_engine_monitors(self.cfg, infos)}

    # --- Presets ---

    PLUGINS = {"webview": (WebviewPlugin, "html_path"), "video": (Mp4Plugin, "video_path")}

    def _start_preset(self, engine):
        """Startup: resolve the persisted id (sync, before Gtk.main) and load
        it. If it cannot load, show the default without persisting it."""
        pid = self.store.get_user(engine.connector, 'preset')
        preset = P.resolve_id(pid, self.preset_roots)
        if preset is None:
            print(f"PRESET rollback conn={engine.connector} id={pid} to=none "
                  "reason=preset not found", file=sys.stderr)
            self.missing_presets[engine.connector] = str(pid)
            self._fallback(engine, pid)
            return
        self.select_preset(engine, preset, persist=True, startup=True)

    def _fallback(self, engine, failed_id):
        if engine.plugin is not None or failed_id == P.DEFAULT_ID:
            return
        preset = P.resolve_id(P.DEFAULT_ID, self.preset_roots)
        if preset is not None:
            self.select_preset(engine, preset, persist=False)

    def select_preset(self, engine, preset, persist=True, startup=False):
        """Load ``preset`` on ``engine``; config changes only after it loads."""
        cls, key = self.PLUGINS[preset.type]
        engine.swap(preset, cls, {key: preset.entry},
                    lambda status, reason: self._on_swap_result(
                        engine, preset, persist, startup, status, reason))
        self._reconcile_modules()

    def _on_swap_result(self, engine, preset, persist, startup, status, reason):
        if self._quitting or status == "superseded":
            return
        if status == "committed":
            if persist:
                # The only place a preset choice is persisted.
                self.store.set_user(engine.connector, 'preset', preset.id)
                self.missing_presets.pop(engine.connector, None)
        elif startup:
            self._fallback(engine, preset.id)
        self._reconcile_modules()
        if self.ui is not None:
            self.ui.on_swap_result(engine, preset, status, reason)

    def _reconcile_modules(self):
        if self.modules is not None and not self._quitting:
            self.modules.reconcile()

    def _active_capabilities(self):
        return P.capabilities(P.union_needs(e.needs() for e in self.engines))

    def select_path(self, engine, path):
        """A file picked in the editor: resolve it off the main loop, then
        load it. The latest pick per monitor wins."""
        seq = self._select_seq.get(engine.connector, 0) + 1
        self._select_seq[engine.connector] = seq
        roots = self.preset_roots

        def work():
            try:
                preset = P.resolve_id(P.id_for_path(path, roots), roots)
            except Exception:
                preset = None
            GLib.idle_add(done, preset, priority=GLib.PRIORITY_DEFAULT)

        def done(preset):
            if self._quitting:
                return GLib.SOURCE_REMOVE
            if self._select_seq.get(engine.connector) != seq:
                print(f"PRESET superseded stage=resolve conn={engine.connector}",
                      file=sys.stderr)
                return GLib.SOURCE_REMOVE
            if preset is None:
                print(f"PRESET rollback conn={engine.connector} id={P.file_id(path)} "
                      f"to={engine.preset.id if engine.preset else 'none'} "
                      "reason=not a loadable preset", file=sys.stderr)
                if self.ui is not None:
                    self.ui.on_swap_result(engine, None, "failed", "not a loadable preset")
                return GLib.SOURCE_REMOVE
            self.select_preset(engine, preset)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, name="mp-preset-resolve", daemon=True).start()

    def setup_tray(self):

        icon_path = os.path.join(P.repo_dir(), "assets", "mpe.png")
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
        self.ui.open()

    # --- Modules ---

    def _first_run(self):
        """A fresh package install shows only a wallpaper and a tray icon, so
        open the editor until its start-at-login question is answered."""
        if INSTALL_KIND != "deb":
            return

        def work():
            try:
                ask = not autostart.status().decided
            except Exception:
                ask = False
            if ask:
                GLib.idle_add(show, priority=GLib.PRIORITY_DEFAULT)

        def show():
            if not self._quitting:
                self.ui.open()
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, name="mp-first-run", daemon=True).start()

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
        self.thumbs.shutdown()
        self.ui.shutdown()

        self.tracker.stop()

        for engine in self.engines:
            try:
                engine.shutdown()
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