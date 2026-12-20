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

GATE_TIMEOUT_MS = 4000      # a start that never configures video (swap timeout is 10 s)
TERMINATE_WARN_MS = 10000


class _MpvGate:
    """Runs mpv starts and terminates one at a time (main thread only).

    mpv 0.41 (Mint 27) renders through gpu-next/Vulkan; two players creating
    or destroying their Vulkan instances at the same moment segfault inside
    vkEnumerateInstanceExtensionProperties / vkCreateInstance (issue #15).

    * A start holds the gate until its player's video output is up
      (VIDEO_RECONFIG / PLAYBACK_RESTART), its load fails, or
      GATE_TIMEOUT_MS passes (a file with no video never configures one).
    * A terminate holds it until terminate() has returned; no timeout.
    * A player retired mid-start hands its slot straight to its own
      terminate, so nothing else starts while its Vulkan init may still run.
    * close() (at quit) stops new starts, waits for terminates in flight and
      runs queued ones synchronously, so no two destroys overlap either."""

    def __init__(self):
        self._owner = None
        self._queue = []          # [owner, fn, timed, player]
        self._timer = 0
        self._closed = False
        self._threads = set()     # retire threads in flight

    def run(self, owner, fn, timed=True, player=None):
        """fn() runs when the gate is free; owner calls release(owner) when
        done. ``player`` marks a terminate op (run directly by close())."""
        if self._closed:
            if player is not None:
                self._terminate_now(player)
            return
        self._queue.append([owner, fn, timed, player])
        self._pump()

    def drop(self, owner):
        """Remove owner's queued (not yet started) ops."""
        self._queue = [op for op in self._queue if op[0] is not owner]

    def owns(self, owner):
        return self._owner is not None and self._owner is owner

    def handoff(self, owner, new_owner, fn, timed=False):
        """owner holds the gate: give it to new_owner and run fn() without
        letting anything queued run in between."""
        assert self.owns(owner)
        self._stop_timer()
        self._owner = new_owner
        if timed:
            self._timer = GLib.timeout_add(GATE_TIMEOUT_MS, self._expired, new_owner)
        else:
            self._timer = GLib.timeout_add(TERMINATE_WARN_MS, self._slow_terminate, new_owner)
        self._call(new_owner, fn)

    def release(self, owner):
        if not self.owns(owner):
            return
        self._owner = None
        self._stop_timer()
        self._pump()

    def track(self, thread):
        self._threads.add(thread)

    def untrack(self, thread):
        self._threads.discard(thread)

    def close(self):
        """Quit: no more starts; finish every terminate before teardown.

        Accepted risk: a player still in its own start (Vulkan init) at quit
        is not waited for before these terminates run. Quit-mid-switch
        passed 5/5 at 50-1200 ms; waiting would make quit hang on a stuck
        start."""
        if self._closed:
            return
        self._closed = True
        self._stop_timer()
        for t in list(self._threads):
            t.join(3.0)
        queued, self._queue = self._queue, []
        for _owner, _fn, _timed, player in queued:
            if player is not None:
                self._terminate_now(player)

    def _terminate_now(self, player):
        try:
            player.terminate()
        except Exception as e:
            print(f"Mintpaper: mpv terminate failed: {e!r}", file=sys.stderr)

    def _stop_timer(self):
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0

    def _call(self, owner, fn):
        try:
            fn()
        except Exception as e:
            print(f"Mintpaper: mpv start/stop failed: {e!r}", file=sys.stderr)
            self.release(owner)

    def _pump(self):
        while self._owner is None and self._queue and not self._closed:
            owner, fn, timed, _player = self._queue.pop(0)
            self._owner = owner
            if timed:
                self._timer = GLib.timeout_add(GATE_TIMEOUT_MS, self._expired, owner)
            else:
                self._timer = GLib.timeout_add(TERMINATE_WARN_MS, self._slow_terminate, owner)
            self._call(owner, fn)

    def _slow_terminate(self, owner):
        # Terminates are never cut short (two Vulkan teardowns must not
        # overlap); just say why videos aren't starting.
        self._timer = 0
        if self.owns(owner):
            print("Mintpaper: an mpv player is taking over "
                  f"{TERMINATE_WARN_MS // 1000} s to shut down; "
                  "new videos wait for it", file=sys.stderr)
        return GLib.SOURCE_REMOVE

    def _expired(self, owner):
        self._timer = 0
        if self.owns(owner):
            print("Mintpaper: mpv start did not configure video in time; "
                  "letting the next one go", file=sys.stderr)
            self._owner = None
            self._pump()
        return GLib.SOURCE_REMOVE


_gate = _MpvGate()


# --- mapping mpv's own window ------------------------------------------------
# mpv (0.41) creates a child window inside the X window we give it and maps it
# only if that window is visible when its video output starts. A staged player
# starts behind the committed preset, so its window stays unmapped after the
# swap and the old picture stays frozen on screen (issue #15). At commit we map
# the children ourselves: XMapSubwindows is a one-way request (no round trip),
# idempotent, and doesn't restack. Private python-xlib connection, main thread.

MAP_RETRY_MS = (100, 400)
_xd = None
_x_failed = False      # opening the display failed: no python-xlib / no X
_x_closed = False      # quit: never reopen


def _xdisplay():
    """Opened at plugin setup (a few ms of local round trips), not at commit."""
    global _xd, _x_failed
    if _xd is None and not _x_failed and not _x_closed:
        try:
            from Xlib import display as xdisplay
            _xd = xdisplay.Display()
            _xd.set_error_handler(lambda *a: None)   # BadWindow: already gone
        except Exception as e:
            _x_failed = True
            print(f"Mintpaper: can't open X connection to show videos: {e!r}", file=sys.stderr)
    return _xd


def _map_subwindows(xid):
    global _xd, _x_failed
    d = _xdisplay()
    if d is None:
        return
    try:
        d.create_resource_object("window", xid).map_sub_windows()
        d.flush()
    except Exception as e:
        # Drop the connection; the next map opens a fresh one.
        print(f"Mintpaper: mapping the video window failed: {e!r}", file=sys.stderr)
        try:
            d.close()
        except Exception:
            pass
        _xd = None


def _close_xdisplay():
    global _xd, _x_closed
    _x_closed = True
    if _xd is not None:
        try:
            _xd.close()
        except Exception:
            pass
        _xd = None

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
        self._map_timers = []
        self._vo_mapped = False

    def setup(self):
        video_path = self.settings.get('video_path', '')
        if not video_path:
            print("Mintpaper: Mp4Plugin failed - No video_path provided.")
            return False

        file_path = Path(video_path).absolute()
        if not file_path.is_file():
            print(f"Mintpaper: Mp4Plugin failed - File not found: {file_path}")
            return False

        _xdisplay()     # open the X connection now, not during the swap

        # Create a blank GTK canvas to draw the video on
        self.video_widget = Gtk.DrawingArea()
        
        # We MUST wait for the widget to be "realized" (drawn by X11) 
        # before we can get its window ID to pass to MPV.
        self.video_widget.connect("realize", self._on_realize)
        
        self.engine.attach(self, self.video_widget)
        return True

    def _on_realize(self, widget):
        # One mpv start or stop at a time (see _MpvGate).
        _gate.run(self, lambda: self._start(widget))

    def _start(self, widget):
        try:
            self._start_player(widget)
        except Exception as e:
            print(f"Mintpaper: mpv failed to start: {e!r}", file=sys.stderr)
            _gate.release(self)
            self.mark_load_result(False, f"mpv failed to start: {e!r}")

    def _start_player(self, widget):
        if self.video_widget is not widget:
            _gate.release(self)              # retired before its turn came
            return
        if widget.get_window() is None:
            _gate.release(self)
            self.mark_load_result(False, "video widget unrealized before mpv start")
            return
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
            if eid in (mpv.MpvEventID.VIDEO_RECONFIG, mpv.MpvEventID.PLAYBACK_RESTART):
                # Video output (and its Vulkan instance) is up: next start may go.
                GLib.idle_add(self._vo_ready, self.token, priority=GLib.PRIORITY_DEFAULT)
                return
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

    def _vo_ready(self, token):
        if token == self.token:
            _gate.release(self)
            # PLAYBACK_RESTART repeats on every loop; map once per player.
            if not self.staged and not self._vo_mapped:
                self._vo_mapped = True
                self._map_children("vo_ready")
        return GLib.SOURCE_REMOVE

    # --- showing mpv's window (see _map_subwindows) ---

    def shown(self):
        self._map_children("commit")
        self._cancel_map_timers()
        token, widget = self.token, self.video_widget
        for ms in MAP_RETRY_MS:
            box = []

            def retry(ms=ms, box=box):
                if box and box[0] in self._map_timers:
                    self._map_timers.remove(box[0])
                if self.token == token and self.video_widget is widget:
                    self._map_children(f"retry+{ms}")
                return GLib.SOURCE_REMOVE
            box.append(GLib.timeout_add(ms, retry))
            self._map_timers.append(box[0])

    def _map_children(self, reason):
        widget = self.video_widget
        win = widget.get_window() if widget is not None else None
        if win is None:
            return
        xid = win.get_xid()
        _map_subwindows(xid)
        if DEBUG:
            print(f"MP4 map xid=0x{xid:x} reason={reason}", file=sys.stderr)

    def _cancel_map_timers(self):
        for t in self._map_timers:
            GLib.source_remove(t)
        self._map_timers = []

    def _report_load(self, token, ok, reason):
        if self.player is None or token != self.token:
            return GLib.SOURCE_REMOVE
        if not ok:
            _gate.release(self)              # failed loads never reconfigure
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
        self._cancel_map_timers()
        player, self.player = self.player, None
        widget, self.video_widget = self.video_widget, None
        if widget is not None:
            widget.hide()
        _gate.drop(self)                     # a start that never got its turn
        if player is None:
            _gate.release(self)
            if widget is not None:
                widget.destroy()
            done()
            return

        token = object()                     # the terminate's own gate slot

        def work():
            try:
                player.unregister_event_callback(self._mpv_event)
            except Exception:
                pass
            try:
                player.terminate()
            except Exception as e:
                print(f"Mintpaper: mpv terminate failed: {e!r}", file=sys.stderr)
            _gate_untrack()
            GLib.idle_add(finish, priority=GLib.PRIORITY_DEFAULT)

        def finish():
            _gate.release(token)
            if widget is not None:
                widget.destroy()
            done()
            return GLib.SOURCE_REMOVE

        def begin():
            t = threading.Thread(target=work, name="mp-mpv-retire", daemon=True)
            self._retire_thread = t
            _gate.track(t)
            t.start()

        def _gate_untrack():
            GLib.idle_add(lambda: _gate.untrack(self._retire_thread) or False)

        if _gate.owns(self):
            # Our start may still be initializing Vulkan: terminate next,
            # with nothing else let in between.
            _gate.handoff(self, token, begin)
        else:
            _gate.run(token, begin, timed=False, player=player)

    def teardown(self):
        # Quit: finish every queued or running terminate first (all monitors),
        # then this plugin's own player, one at a time.
        self._cancel_map_timers()
        _gate.close()
        _close_xdisplay()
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