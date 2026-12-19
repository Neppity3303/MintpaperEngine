import os
import sys
import threading

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, GLib
from pathlib import Path
import mpv

from engine.base import MintpaperPlugin

DEBUG = bool(os.environ.get("MINTPAPER_DEBUG"))

class Mp4Plugin(MintpaperPlugin):
    
    @staticmethod
    def get_plugin_info():
        return {
            'display_name': 'MP4 Player',
            'description': 'Hardware-accelerated MP4 wallpaper using MPV'
        }

    @staticmethod
    def get_plugin_settings_info():
        return [
            {
                'property': ['muted', 'volume'],
                'default': [True, 50],
                'control_type': 'CHECKBOX_AND_SLIDER',
                'checkbox_settings': {'label': 'Mute'},
                'slider_settings': {'lower': 0, 'upper': 100},
                'category': 'Audio'
            },
        ]

    def __init__(self, engine, settings):
        super().__init__(engine, settings)
        self.player = None
        self.video_widget = None
        self._resolved = False       # first load result wins

    def setup(self):
        video_path = self.settings.get('video_path', '')
        if not video_path:
            print("Mintpaper: Mp4Plugin failed - No video_path provided.")
            return False

        file_path = Path(video_path).absolute()
        if not file_path.is_file():
            print(f"Mintpaper: Mp4Plugin failed - File not found: {file_path}")
            return False

        # Create a blank GTK canvas to draw the video on
        self.video_widget = Gtk.DrawingArea()
        
        # We MUST wait for the widget to be "realized" (drawn by X11) 
        # before we can get its window ID to pass to MPV.
        self.video_widget.connect("realize", self._on_realize)
        
        self.engine.attach(self, self.video_widget)
        return True

    def _on_realize(self, widget):
        # Grab the X11 Window ID
        xid = widget.get_window().get_xid()

        # Start safe (muted, paused, silent) as init options -- no synchronous
        # property writes on the main thread. The first APPLY_STATE (replayed
        # by the store on mark_ready) converges to the effective state.
        self.player = mpv.MPV(wid=str(xid), loop="inf", hwdec="auto",
                              mute="yes", pause="yes", volume=0)
        self.player.register_event_callback(self._mpv_event)

        # Start playback
        file_path = Path(self.settings.get('video_path', '')).absolute()
        self.player.play(str(file_path))
        # Ready (and committed) only once mpv reports file-loaded.

    def _mpv_event(self, event):
        # mpv's event thread: hop to the main loop before touching anything.
        try:
            eid = event.event_id.value
            if eid == mpv.MpvEventID.FILE_LOADED:
                result = (True, "")
            elif eid == mpv.MpvEventID.END_FILE:
                data = event.data
                if data is None or data.reason != mpv.MpvEventEndFile.ERROR:
                    return
                result = (False, f"mpv end-file error {data.error}")
            else:
                return
        except Exception:
            return
        GLib.idle_add(self._report_load, self.token, *result,
                      priority=GLib.PRIORITY_DEFAULT)

    def _report_load(self, token, ok, reason):
        if self.player is None or token != self.token:
            return GLib.SOURCE_REMOVE
        if self._resolved:
            # Later playback errors still reach the store; repeat loads
            # (the loop restarting) are ignored.
            if not ok:
                self.mark_load_result(False, reason)
            return GLib.SOURCE_REMOVE
        self._resolved = True
        # Result first: a staged plugin is committed before its state replay.
        self.mark_load_result(ok, reason)
        if ok and self.player is not None:
            self.mark_ready()
        return GLib.SOURCE_REMOVE

    def quiesce(self):
        self._set_async('mute', 'yes')
        self._set_async('pause', 'yes')

    def retire(self, done):
        """terminate() blocks (waits for mpv's core): run it off the main
        loop, then destroy the widget back on it."""
        player, self.player = self.player, None
        widget, self.video_widget = self.video_widget, None
        if widget is not None:
            widget.hide()
        if player is None:
            if widget is not None:
                widget.destroy()
            done()
            return

        def work():
            try:
                player.unregister_event_callback(self._mpv_event)
            except Exception:
                pass
            try:
                player.terminate()
            except Exception as e:
                print(f"Mintpaper: mpv terminate failed: {e!r}", file=sys.stderr)
            GLib.idle_add(finish, priority=GLib.PRIORITY_DEFAULT)

        def finish():
            if widget is not None:
                widget.destroy()
            done()
            return GLib.SOURCE_REMOVE

        self._retire_thread = threading.Thread(target=work, name="mp-mpv-retire", daemon=True)
        self._retire_thread.start()

    def teardown(self):
        t = getattr(self, "_retire_thread", None)
        if t is not None:
            t.join(2.0)
        if self.player:
            player, self.player = self.player, None
            try:
                player.unregister_event_callback(self._mpv_event)
            except Exception:
                pass
            player.terminate()
        if self.video_widget:
            self.video_widget.destroy()
            self.video_widget = None

    # --- APPLY_STATE hooks (the engine only delivers after mark_ready) ---

    def apply_volume(self, v):
        self._set_async('volume', v)

    def apply_fps(self, n):
        pass  # mpv frame limiting is deferred; fps_limit is webview-only for now

    def apply_paused(self, p):
        self._set_async('pause', bool(p))

    def apply_mute(self, m):
        self._set_async('mute', bool(m))

    def _set_async(self, name, value):
        """Set an mpv property without blocking the GTK main loop.
        Assigning player.<prop> waits for mpv's core (measured 206 ms while
        decoding 4K); the async 'set' command returns immediately."""
        player = self.player
        if player is None:
            return
        try:
            if isinstance(value, bool):
                value = 'yes' if value else 'no'
            elif name == 'volume':
                value = max(0, min(100, int(value)))
            player.command_async('set', name, str(value))
            if DEBUG:
                print(f"MP4 set {name}={value}", file=sys.stderr)
        except Exception as e:
            print(f"Mintpaper: Mp4Plugin failed to set {name}: {e}")