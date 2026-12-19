"""Monitor map: to-scale tiles with each monitor's preset thumbnail.
Main thread only; draws with cairo, never decodes images."""

import math

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('PangoCairo', '1.0')
from gi.repository import Gdk, GObject, Gtk, Pango, PangoCairo

from engine.map_layout import hit_test, layout_rects
from engine.thumbnails import placeholder_color


class MonitorMap(Gtk.DrawingArea):
    __gsignals__ = {"monitor-selected": (GObject.SignalFlags.RUN_FIRST, None, (str,))}

    def __init__(self, log=None):
        super().__init__()
        self.set_size_request(-1, 150)
        self.set_can_focus(True)
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.KEY_PRESS_MASK)
        self._log = log
        self._tiles = []          # dicts: id x y w h kind label primary name preset_id
        self._thumbs = {}         # conn -> pixbuf | None
        self._loading = set()
        self._failed = set()
        self._selected = None
        self._rects = []
        self._last_size = None
        self.connect("draw", self._on_draw)
        self.connect("button-press-event", self._on_press)
        self.connect("key-press-event", self._on_key)

    # --- model ------------------------------------------------------------

    def set_tiles(self, tiles):
        self._tiles = list(tiles)
        self.queue_draw()

    def set_selected(self, conn):
        self._selected = conn
        self.queue_draw()

    def set_thumbnail(self, conn, pixbuf):
        self._thumbs[conn] = pixbuf
        self.queue_draw()

    def set_loading(self, conn, on):
        (self._loading.add if on else self._loading.discard)(conn)
        self.queue_draw()

    def set_failed(self, conn, on):
        (self._failed.add if on else self._failed.discard)(conn)
        self.queue_draw()

    # --- input ------------------------------------------------------------

    def _on_press(self, _w, ev):
        self.grab_focus()
        conn = hit_test(self._rects, ev.x, ev.y)
        if conn is not None:
            self.emit("monitor-selected", conn)
        return True

    def _on_key(self, _w, ev):
        order = [t["id"] for t in sorted(self._tiles, key=lambda t: (t["x"], t["y"]))]
        if not order or ev.keyval not in (Gdk.KEY_Left, Gdk.KEY_Right):
            return False

        i = order.index(self._selected) if self._selected in order else 0
        i = (i + (1 if ev.keyval == Gdk.KEY_Right else -1)) % len(order)
        self.emit("monitor-selected", order[i])
        return True

    # --- drawing ----------------------------------------------------------

    def _on_draw(self, _w, cr):
        w, h = self.get_allocated_width(), self.get_allocated_height()
        self._rects, _ = layout_rects(self._tiles, w, h)
        desc = " ".join(f"{r.id}={r.rx:.0f},{r.ry:.0f},{r.rw:.0f}x{r.rh:.0f}" for r in self._rects)
        if self._log and self._last_size != desc:
            self._last_size = desc
            self._log("MAP rects " + desc)
        tiles = {t["id"]: t for t in self._tiles}
        style = self.get_style_context()
        fg = style.get_color(Gtk.StateFlags.NORMAL)
        for r in self._rects:
            t = tiles[r.id]
            offline = r.kind == "offline"
            cr.save()
            cr.rectangle(r.rx, r.ry, r.rw, r.rh)
            cr.clip()
            pb = self._thumbs.get(r.id)
            if pb is not None and not offline:
                sx, sy = r.rw / pb.get_width(), r.rh / pb.get_height()
                s = max(sx, sy)                       # cover fit
                cr.translate(r.rx + (r.rw - pb.get_width() * s) / 2,
                             r.ry + (r.rh - pb.get_height() * s) / 2)
                cr.scale(s, s)
                Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
                cr.paint()
            else:
                cr.set_source_rgb(*placeholder_color(t.get("preset_id") or r.id))
                cr.paint()
            cr.restore()

            # text: clipped to the tile, ellipsized
            cr.save()
            cr.rectangle(r.rx, r.ry, r.rw, r.rh)
            cr.clip()
            band = min(22, r.rh / 3)
            cr.rectangle(r.rx, r.ry + r.rh - band, r.rw, band)
            cr.set_source_rgba(0, 0, 0, 0.55)
            cr.fill()
            fs = max(7.0, min(10.0, r.rh / 9))
            star = " ★" if t.get("primary") else ""
            self._text(cr, f"{t['id']}{star} · {t['w']}×{t['h']}", r.rx + 4,
                       r.ry + r.rh - band + (band - fs * 1.4) / 2, r.rw - 8, fs,
                       0.6 if offline else 1.0)
            name = t.get("name") or ""
            label = ("not connected · " if offline else "") + name
            if label:
                cr.rectangle(r.rx, r.ry, r.rw, fs * 1.6 + 4)
                cr.set_source_rgba(0, 0, 0, 0.45)
                cr.fill()
                right = 26 if r.id in self._loading else 6
                self._text(cr, label, r.rx + 4, r.ry + 2, r.rw - 4 - right, fs, 0.95)
            if r.id in self._loading:
                self._text(cr, "•••", r.rx + r.rw - 24, r.ry + 2, 22, fs, 1.0)
            if r.id in self._failed:
                cr.set_source_rgb(0.9, 0.2, 0.2)
                cr.arc(r.rx + r.rw - 9, r.ry + r.rh - band - 9, 5, 0, 2 * math.pi)
                cr.fill()
            cr.restore()

            # outline
            if offline:
                cr.set_dash([5, 4])
                cr.set_source_rgba(0.7, 0.7, 0.7, 0.8)
                cr.set_line_width(1.5)
            elif r.id == self._selected:
                cr.set_dash([])
                cr.set_source_rgb(0.30, 0.75, 0.55)
                cr.set_line_width(3)
            else:
                cr.set_dash([])
                cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.4)
                cr.set_line_width(1)
            if offline and r.id == self._selected:
                cr.set_source_rgb(0.30, 0.75, 0.55)
                cr.set_line_width(3)
            cr.rectangle(r.rx + 1, r.ry + 1, r.rw - 2, r.rh - 2)
            cr.stroke()
            cr.set_dash([])
        return False

    def _text(self, cr, text, x, y, width, size, alpha):
        if width <= 4:
            return
        layout = PangoCairo.create_layout(cr)
        fd = Pango.FontDescription.from_string("Sans")
        fd.set_absolute_size(size * Pango.SCALE * 1.33)
        layout.set_font_description(fd)
        layout.set_width(int(width * Pango.SCALE))
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        layout.set_text(text, -1)
        cr.move_to(x, y)
        cr.set_source_rgba(1, 1, 1, alpha)
        PangoCairo.show_layout(cr, layout)
