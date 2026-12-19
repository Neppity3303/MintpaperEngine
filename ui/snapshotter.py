"""Page snapshots for web presets without a thumbnail.

Loads each preset in an offscreen WebKit view, silenced by the same audio
shim as the wallpaper plugin (gain 0, element volume virtualized; WebKit's
default autoplay policy also blocks sound), waits for it to draw, then
snapshots it. One page at a time; user-triggered only."""

from pathlib import Path

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('WebKit2', '4.1')
from gi.repository import Gdk, GLib, Gtk, WebKit2

from plugins.webview import _SHIM_SRC

W, H = 1280, 720
SETTLE_MS = 2500        # let the page animate in before the snapshot
TIMEOUT_MS = 12000      # per page


class Snapshotter:
    def __init__(self):
        self._win = self._view = None
        self._timers = []
        self._cancelled = False
        self._busy = False

    @property
    def busy(self):
        return self._busy

    def run(self, presets, on_shot, on_progress, on_done):
        """on_shot(preset, pixbuf|None), on_progress(i, n, preset), on_done(count)."""
        if self._busy:
            raise RuntimeError("snapshot run already in progress")
        self._cancelled = False
        self._busy = True
        self._gen = getattr(self, "_gen", 0) + 1
        gen = self._gen
        todo = list(presets)
        total = len(todo)
        made = [0]

        def next_one():
            if gen != self._gen:
                return          # a stale page result after cancel()
            self._cleanup()
            if self._cancelled or not todo:
                self._busy = False
                if not self._cancelled:
                    on_done(made[0])
                return
            p = todo.pop(0)
            on_progress(total - len(todo), total, p)
            def finished(pb, p=p):
                if gen != self._gen or self._cancelled:
                    return
                made[0] += pb is not None
                on_shot(p, pb)
                next_one()
            self._load(p, finished)
        next_one()

    def cancel(self):
        self._cancelled = True
        self._gen = getattr(self, "_gen", 0) + 1
        self._cleanup()
        self._busy = False

    def _after(self, ms, fn):
        box = []

        def fire():
            if box and box[0] in self._timers:
                self._timers.remove(box[0])
            fn()
            return False
        box.append(GLib.timeout_add(ms, fire))
        self._timers.append(box[0])

    def _load(self, preset, finish):
        done = [False]

        def end(pb):
            if done[0]:
                return
            done[0] = True
            GLib.idle_add(lambda: (finish(pb), False)[1], priority=GLib.PRIORITY_DEFAULT)

        ucm = WebKit2.UserContentManager()
        ucm.add_script(WebKit2.UserScript(_SHIM_SRC, WebKit2.UserContentInjectedFrames.ALL_FRAMES,
                                          WebKit2.UserScriptInjectionTime.START, None, None))
        view = WebKit2.WebView(user_content_manager=ucm)
        view.get_settings().set_allow_file_access_from_file_urls(True)
        view.set_size_request(W, H)
        win = Gtk.OffscreenWindow()
        win.set_default_size(W, H)
        win.add(view)
        # Warm up on about:blank and show the window once that commits:
        # showing a view before its web process is up blocks the main loop
        # ~500 ms (measured), while loading the preset before the view has a
        # size gives the page innerWidth 0 and a blank frame.
        self._win, self._view = win, view
        real = [False]

        def snap():
            if done[0] or self._view is not view:
                return False

            def got(w, res):
                try:
                    surf = w.get_snapshot_finish(res)
                    pb = Gdk.pixbuf_get_from_surface(surf, 0, 0, surf.get_width(), surf.get_height())
                except GLib.Error:
                    pb = None
                end(pb)
            view.get_snapshot(WebKit2.SnapshotRegion.VISIBLE, WebKit2.SnapshotOptions.NONE,
                              None, got)
            return False

        def changed(v, ev):
            if self._win is not win:
                return
            if not real[0]:
                if ev == WebKit2.LoadEvent.COMMITTED:
                    win.show_all()
                elif ev == WebKit2.LoadEvent.FINISHED:
                    real[0] = True
                    v.load_uri(Path(preset.entry).as_uri())
            elif ev == WebKit2.LoadEvent.FINISHED:
                self._after(SETTLE_MS, snap)

        view.connect("load-changed", changed)
        view.connect("load-failed", lambda *_: (end(None), False)[1])
        self._after(TIMEOUT_MS, lambda: end(None))
        view.load_uri("about:blank")

    def _cleanup(self):
        for t in self._timers:
            GLib.source_remove(t)
        self._timers.clear()
        if self._win is not None:
            self._win.destroy()
        self._win = self._view = None
