"""Per-monitor controls: mute, volume, FPS. Writes only through
store.set_user; follows store changes without feeding them back."""

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk

from engine.editor_logic import FPS_MAX, FPS_MIN, controls_state


class ControlsPanel(Gtk.Box):
    def __init__(self, store):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.store = store
        self.conn = None
        self._unsub = None

        audio = Gtk.Label(xalign=0)
        audio.set_markup("<b>Audio</b>")
        self.pack_start(audio, False, False, 0)
        row = Gtk.Box(spacing=10)
        row.pack_start(Gtk.Label(label="Mute"), False, False, 0)
        self.mute = Gtk.Switch(valign=Gtk.Align.CENTER)
        row.pack_start(self.mute, False, False, 0)
        row.pack_start(Gtk.Label(label="Volume"), False, False, 6)
        self.volume = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self.volume.set_digits(0)
        row.pack_start(self.volume, True, True, 0)
        self.pack_start(row, False, False, 0)

        perf = Gtk.Label(xalign=0)
        perf.set_markup("<b>Performance</b>")
        self.pack_start(perf, False, False, 4)
        row2 = Gtk.Box(spacing=10)
        self.fps_label = Gtk.Label(label="FPS limit (webview only)")
        row2.pack_start(self.fps_label, False, False, 0)
        self.fps = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, FPS_MIN, FPS_MAX, 1)
        self.fps.set_digits(0)
        row2.pack_start(self.fps, True, True, 0)
        self.pack_start(row2, False, False, 0)

        self.note = Gtk.Label(xalign=0)
        self.note.get_style_context().add_class("dim-label")
        self.note.set_line_wrap(True)
        self.note.set_no_show_all(True)
        self.pack_start(self.note, False, False, 0)

        self._h_mute = self.mute.connect("notify::active", self._on_mute)
        self._h_vol = self.volume.connect("value-changed", self._on_volume)
        self._h_fps = self.fps.connect("value-changed", self._on_fps)
        self._connected = False

    # --- binding ------------------------------------------------------------

    def bind(self, conn, preset_type, connected):
        if conn != self.conn:
            self.unbind()
            self.conn = conn
            if conn is not None:
                self._unsub = self.store.subscribe(conn, lambda *_: self.refresh())
        self._connected = connected
        st = controls_state(preset_type, connected)
        self.mute.set_sensitive(st["mute_sensitive"] and conn is not None)
        self.volume.set_sensitive(st["volume_sensitive"] and conn is not None)
        self.fps.set_sensitive(st["fps_sensitive"] and conn is not None)
        self.fps_label.set_text(st["fps_label"])
        self.fps.set_tooltip_text(st["fps_tooltip"])
        self._base_note = st["note"]
        self.refresh()

    def unbind(self):
        unsub, self._unsub = self._unsub, None
        if unsub is not None:
            unsub()
        self.conn = None

    def refresh(self):
        conn = self.conn
        if conn is None:
            return
        try:
            mute = bool(self.store.get_user(conn, "user_mute"))
            vol = int(self.store.get_user(conn, "volume"))
            fps = int(self.store.get_user(conn, "fps_limit"))
            covered = bool(self.store.get_runtime(conn).get("occluded_mute"))
        except KeyError:
            return
        self._set(self.mute, self._h_mute, lambda: self.mute.get_active() != mute,
                  lambda: self.mute.set_active(mute))
        self._set(self.volume, self._h_vol, lambda: int(round(self.volume.get_value())) != vol,
                  lambda: self.volume.set_value(vol))
        fps_c = max(FPS_MIN, min(FPS_MAX, fps))
        self._set(self.fps, self._h_fps, lambda: int(round(self.fps.get_value())) != fps_c,
                  lambda: self.fps.set_value(fps_c))
        note = self._base_note
        if covered and self._connected and not mute:
            note = (note + " " if note else "") + "Muted while a window covers the wallpaper."
        self.note.set_text(note)
        self.note.set_visible(bool(note))

    @staticmethod
    def _set(widget, handler, differs, apply):
        if differs():
            widget.handler_block(handler)
            try:
                apply()
            finally:
                widget.handler_unblock(handler)

    # --- writes -------------------------------------------------------------

    def _on_mute(self, sw, _pspec):
        if self.conn is not None:
            self.store.set_user(self.conn, "user_mute", bool(sw.get_active()))

    def _on_volume(self, scale):
        if self.conn is not None:
            self.store.set_user(self.conn, "volume", int(round(scale.get_value())))

    def _on_fps(self, scale):
        if self.conn is not None:
            self.store.set_user(self.conn, "fps_limit", int(round(scale.get_value())))
