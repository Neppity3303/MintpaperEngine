"""Preset sidebar: discovered presets with thumbnails and search.
Discovery runs on a worker thread; thumbnails come from ThumbnailService."""

import sys
import threading

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import GLib, GObject, Gtk, Pango

from engine import presets as P
from engine.editor_logic import badge_for, filter_presets
from ui.snapshotter import Snapshotter

ROW_W, ROW_H = 96, 54


class PresetSidebar(Gtk.Box):
    __gsignals__ = {
        "preset-browsed": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "preset-activated": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "open-file-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "catalog-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, app, thumbs, log=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.app = app
        self.thumbs = thumbs
        self._log = log
        self.catalog = {}             # id -> Preset
        self._rows = {}               # id -> (row, image, name_label, badge_label)
        self._order = []
        self._active = set()
        self._gen = 0
        self._busy = False
        self._query = ""
        self._debounce = 0
        self._block_select = False
        self._extra = {}              # transient presets (file: picks)

        top = Gtk.Box(spacing=4)
        self.search = Gtk.SearchEntry(placeholder_text="Search presets")
        self.search.connect("search-changed", self._on_search)
        top.pack_start(self.search, True, True, 0)
        self.refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON)
        self.refresh_btn.set_tooltip_text("Look for new presets")
        self.refresh_btn.connect("clicked", lambda *_: self.refresh())
        top.pack_start(self.refresh_btn, False, False, 0)
        self.thumb_btn = Gtk.Button.new_from_icon_name("camera-photo-symbolic", Gtk.IconSize.BUTTON)
        self.thumb_btn.set_tooltip_text("Look for new presets and make thumbnails "
                                        "for any that don't have one")
        self.thumb_btn.connect("clicked", lambda *_: self.make_thumbnails())
        top.pack_start(self.thumb_btn, False, False, 0)
        self.pack_start(top, False, False, 0)

        self.status = Gtk.Label(xalign=0)
        self.status.set_line_wrap(True)
        self.status.get_style_context().add_class("dim-label")
        self.status.set_no_show_all(True)
        self.pack_start(self.status, False, False, 0)
        self._snap = Snapshotter()
        self._scanning = False
        self._after_discover = None

        self.spinner = Gtk.Spinner()
        self.spinner.set_no_show_all(True)
        self.pack_start(self.spinner, False, False, 0)

        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.listbox.set_activate_on_single_click(False)
        self.listbox.set_filter_func(self._filter)
        self.listbox.connect("row-selected", self._on_selected)
        self.listbox.connect("row-activated", self._on_activated)
        sw.add(self.listbox)
        self.pack_start(sw, True, True, 0)

        self.blocked = Gtk.Label(label="Connect this monitor to change its wallpaper.", xalign=0)
        self.blocked.set_line_wrap(True)
        self.blocked.get_style_context().add_class("dim-label")
        self.blocked.set_no_show_all(True)
        self.pack_start(self.blocked, False, False, 0)

        open_btn = Gtk.Button(label="Open file…")
        open_btn.set_tooltip_text("Use any .mp4 or .html file as a wallpaper")
        open_btn.connect("clicked", lambda *_: self.emit("open-file-requested"))
        self.open_btn = open_btn
        self.pack_start(open_btn, False, False, 0)

    # --- discovery ----------------------------------------------------------

    def refresh(self, then=None):
        if self._busy:
            return
        self._busy = True
        self._after_discover = then
        self.refresh_btn.set_sensitive(False)
        self.thumb_btn.set_sensitive(False)
        self.spinner.show()
        self.spinner.start()
        roots = self.app.preset_roots
        if hasattr(self.thumbs, "forget_failures"):
            self.thumbs.forget_failures()

        def work():
            try:
                d = P.discover(roots)
            except Exception as e:     # discover never raises; belt and braces
                d = P.Discovery([], [f"discover failed: {e!r}"])
            GLib.idle_add(self._discovered, d, priority=GLib.PRIORITY_DEFAULT)

        threading.Thread(target=work, name="mp-preset-discover", daemon=True).start()

    def _discovered(self, d):
        self._busy = False
        self.refresh_btn.set_sensitive(True)
        self.thumb_btn.set_sensitive(not self._scanning)
        self.spinner.stop()
        self.spinner.hide()
        if self._log:
            for n in d.notes:
                self._log(n)
        # Keep transient file: picks that are still on a monitor.
        found = {p.id for p in d.presets}
        self._extra = {k: v for k, v in self._extra.items()
                       if k in self._active and k not in found}
        self._rebuild(d.presets)
        self.emit("catalog-changed")
        then, self._after_discover = self._after_discover, None
        if then is not None:
            then()
        return GLib.SOURCE_REMOVE

    # --- thumbnail scan ------------------------------------------------------

    def _say(self, text):
        self.status.set_text(text)
        self.status.set_visible(bool(text))

    def make_thumbnails(self):
        """Rediscover, then snapshot every web preset that has no image."""
        if self._busy or self._scanning:
            return
        self._scanning = True
        self.thumb_btn.set_sensitive(False)
        self._say("Looking for presets without thumbnails…")
        self.refresh(then=lambda: self.thumbs.missing(self._order_presets(), self._snap_missing))

    def _snap_missing(self, need):
        if not need:
            self._say("Every preset has a thumbnail.")
            self._scanning = False
            self.thumb_btn.set_sensitive(True)
            return
        self.refresh_btn.set_sensitive(False)
        saved = []

        def shot(p, pb):
            if pb is not None:
                self.thumbs.save_snapshot(p, pb, lambda ok, p=p: ok and saved.append(p.id))

        def progress(i, n, p):
            self._say(f"Making thumbnails {i}/{n}: {p.name}…")

        def done(count):
            # Saves are queued on the thumbnail worker after the last shot;
            # rebuild once they have landed.
            self.thumbs.missing([], lambda _x: finish(count))

        def finish(count):
            failed = len(need) - len(saved)
            msg = f"Made {len(saved)} thumbnail{'s' if len(saved) != 1 else ''}."
            if failed:
                msg += f" {failed} page{'s' if failed != 1 else ''} could not be captured."
            self._say(msg)
            self._scanning = False
            self.thumb_btn.set_sensitive(True)
            self.refresh_btn.set_sensitive(True)
            self.refresh()
        self._snap.run(need, shot, progress, done)

    def ensure(self, preset):
        """Show a preset that discovery doesn't list (a file: pick)."""
        if preset is None or preset.id in self.catalog:
            return
        self._extra[preset.id] = preset
        self._rebuild([p for p in self._order_presets() if p.id not in self._extra])

    def _order_presets(self):
        return [self.catalog[i] for i in self._order if i in self.catalog]

    def _rebuild(self, presets):
        self._gen += 1
        gen = self._gen
        for child in self.listbox.get_children():
            child.destroy()
        self._rows.clear()
        allp = list(self._extra.values()) + list(presets)
        self.catalog = {p.id: p for p in allp}
        self._order = [p.id for p in allp]
        for p in allp:
            row = Gtk.ListBoxRow()
            row.preset = p
            box = Gtk.Box(spacing=8, margin=4)
            img = Gtk.Image.new_from_icon_name(
                "video-x-generic" if p.type == "video" else "text-html", Gtk.IconSize.DIALOG)
            img.set_size_request(ROW_W, ROW_H)
            box.pack_start(img, False, False, 0)
            texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
            name = Gtk.Label(label=p.name, xalign=0)
            name.set_ellipsize(Pango.EllipsizeMode.END)
            badge = Gtk.Label(xalign=0)
            badge.get_style_context().add_class("dim-label")
            texts.pack_start(name, False, False, 0)
            texts.pack_start(badge, False, False, 0)
            box.pack_start(texts, True, True, 0)
            row.add(box)
            self.listbox.add(row)
            self._rows[p.id] = (row, img, name, badge)
            self.thumbs.request(p, lambda pid, pb, gen=gen: self._on_thumb(gen, pid, pb))
        self.listbox.show_all()
        self._update_labels()
        self.listbox.invalidate_filter()

    def _on_thumb(self, gen, pid, pb):
        if gen != self._gen or pb is None or pid not in self._rows:
            return
        _, img, _, _ = self._rows[pid]
        s = min(ROW_W / pb.get_width(), ROW_H / pb.get_height())
        img.set_from_pixbuf(pb.scale_simple(max(1, int(pb.get_width() * s)),
                                            max(1, int(pb.get_height() * s)), 2))

    # --- state from the editor --------------------------------------------

    def set_active_ids(self, ids):
        self._active = set(ids)
        self._update_labels()

    def _update_labels(self):
        for pid, (_, _, name, badge) in self._rows.items():
            p = self.catalog[pid]
            active = pid in self._active
            name.set_markup(f"<b>{GLib.markup_escape_text(p.name)}</b>" if active
                            else GLib.markup_escape_text(p.name))
            badge.set_text(badge_for(p) + (" · active" if active else ""))

    def set_applyable(self, ok):
        self.blocked.set_visible(not ok)
        self.open_btn.set_sensitive(ok)
        self._applyable = ok

    def select_id(self, pid):
        """Highlight a row without emitting preset-browsed."""
        self._block_select = True
        try:
            entry = self._rows.get(pid)
            if entry is None:
                self.listbox.unselect_all()
            else:
                self.listbox.select_row(entry[0])
        finally:
            self._block_select = False

    # --- signals -------------------------------------------------------------

    def _on_search(self, entry):
        if self._debounce:
            GLib.source_remove(self._debounce)

        def apply():
            self._debounce = 0
            self._query = entry.get_text()
            self._visible = {p.id for p in filter_presets(self._order_presets(), self._query)}
            self.listbox.invalidate_filter()
            return GLib.SOURCE_REMOVE
        self._debounce = GLib.timeout_add(120, apply)

    def _filter(self, row):
        if not self._query.strip():
            return True
        return row.preset.id in getattr(self, "_visible", ())

    def _on_selected(self, _lb, row):
        if row is not None and not self._block_select:
            self.emit("preset-browsed", row.preset)

    def _on_activated(self, _lb, row):
        if row is not None and getattr(self, "_applyable", True):
            self.emit("preset-activated", row.preset)

    def shutdown(self):
        self._snap.cancel()
        self._scanning = False
        if self._debounce:
            GLib.source_remove(self._debounce)
            self._debounce = 0
