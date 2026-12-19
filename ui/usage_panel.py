"""'Mintpaper status' panel: what Mintpaper uses and what it is doing.

Self-contained so the editor can place it anywhere. It depends only on
app_ref.engines, app_ref.store and app_ref.modules. Sampling runs on a worker
thread and only while this widget is mapped (and the window not minimized).
"""

import os
import sys

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
from gi.repository import Gdk, GLib, Gtk

from engine.usage import describe_monitor, format_snapshot
from engine.usage_sampler import UsageSampler

DEBUG = bool(os.environ.get("MINTPAPER_DEBUG"))


def _log(msg):
    if DEBUG:
        print(msg, file=sys.stderr)


class UsagePanel(Gtk.Box):
    COLS = ("Process", "CPU", "Memory", "GPU · VRAM")

    def __init__(self, app_ref, sampler=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.app_ref = app_ref
        self._sampler = sampler or UsageSampler(self._deliver_from_worker, log=_log)
        self._status_source = None
        self._iconified = False
        self._toplevel_handler = None

        grid = Gtk.Grid(column_spacing=12, row_spacing=4)
        self.cpu_label = self._row(grid, 0, "CPU")
        self.mem_label = self._row(grid, 1, "Memory")
        self.gpu_label = self._row(grid, 2, "GPU")
        self.pack_start(grid, False, False, 0)

        self.details = Gtk.Expander(label="Details")
        self.details.set_tooltip_text(
            "Video decoding (mpv) and the GTK windows run in the same process, "
            "so they are shown together.")
        self.details_grid = Gtk.Grid(column_spacing=14, row_spacing=2)
        self.details.add(self.details_grid)
        self.pack_start(self.details, False, False, 0)
        self._detail_rows = []

        head = Gtk.Label(xalign=0)
        head.set_markup("<b>Monitors</b>")
        self.pack_start(head, False, False, 4)
        self.monitors_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.pack_start(self.monitors_box, False, False, 0)
        self.modules_label = Gtk.Label(xalign=0)
        self.modules_label.set_line_wrap(True)
        self.pack_start(self.modules_label, False, False, 0)

        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)
        self.connect("hierarchy-changed", self._on_hierarchy)

    @staticmethod
    def _row(grid, r, title):
        t = Gtk.Label(label=title, xalign=0)
        t.get_style_context().add_class("dim-label")
        v = Gtk.Label(label="measuring…", xalign=0, selectable=True)
        v.set_line_wrap(True)
        grid.attach(t, 0, r, 1, 1)
        grid.attach(v, 1, r, 1, 1)
        return v

    # --- visibility gating ------------------------------------------------

    def _on_hierarchy(self, widget, prev):
        top = self.get_toplevel()
        self._iconified = False
        if self._toplevel_handler and prev is not None:
            try:
                prev.disconnect(self._toplevel_handler)
            except TypeError:
                pass
            self._toplevel_handler = None
        if isinstance(top, Gtk.Window):
            self._toplevel_handler = top.connect("window-state-event", self._on_wstate)

    def _on_wstate(self, win, event):
        iconified = bool(event.new_window_state & Gdk.WindowState.ICONIFIED)
        if iconified != self._iconified:
            self._iconified = iconified
            self._update_running()
        return False

    def _on_map(self, *_):
        self._update_running()

    def _on_unmap(self, *_):
        self._update_running(force_off=True)

    def _update_running(self, force_off=False):
        want = (not force_off) and self.get_mapped() and not self._iconified
        if want:
            if not self._sampler.running():
                self._reset_labels()
                self._sampler.start()
            if self._status_source is None:
                self._refresh_status()
                self._status_source = GLib.timeout_add_seconds(1, self._refresh_status)
        else:
            self._sampler.stop()
            if self._status_source is not None:
                GLib.source_remove(self._status_source)
                self._status_source = None

    def stop(self):
        self._update_running(force_off=True)

    # --- usage numbers ----------------------------------------------------

    def _deliver_from_worker(self, gen, snap):
        GLib.idle_add(self._apply, gen, snap, priority=GLib.PRIORITY_DEFAULT)

    def _reset_labels(self):
        for lab in (self.cpu_label, self.mem_label, self.gpu_label):
            lab.set_text("measuring…")

    def _apply(self, gen, snap):
        if gen != self._sampler.generation:
            return False   # stale: the panel was hidden and shown again
        f = format_snapshot(snap)
        self.cpu_label.set_text(f["cpu"])
        self.mem_label.set_text(f["mem"])
        self.mem_label.set_tooltip_text(f["mem_tip"] or None)
        self.gpu_label.set_text(f["gpu"])
        self._set_details(f["rows"])
        return False

    def _set_details(self, rows):
        rows = [self.COLS] + list(rows)
        while len(self._detail_rows) < len(rows):
            r = len(self._detail_rows)
            labs = []
            for c in range(4):
                lab = Gtk.Label(xalign=0 if c == 0 else 1)
                self.details_grid.attach(lab, c, r, 1, 1)
                labs.append(lab)
            self._detail_rows.append(labs)
            for lab in labs:
                lab.show()
        for r, labs in enumerate(self._detail_rows):
            vals = rows[r] if r < len(rows) else ("", "", "", "")
            for c, lab in enumerate(labs):
                text = vals[c]
                if r == 0 or (r == len(rows) - 1 and vals[0] == "Total"):
                    lab.set_markup(f"<b>{GLib.markup_escape_text(text)}</b>")
                else:
                    lab.set_text(text)
                lab.set_visible(r < len(rows))

    # --- what it is doing -------------------------------------------------

    def _refresh_status(self):
        store = self.app_ref.store
        lines = []
        for engine in self.app_ref.engines:
            conn = engine.connector
            try:
                preset = engine.preset
                line = describe_monitor(
                    conn, preset.entry if preset else "",
                    store.get_user(conn, "user_mute"), store.get_user(conn, "volume"),
                    store.get_runtime(conn), engine.plugin is not None,
                    name=preset.name if preset else None,
                    staging=engine.staged_preset.name if engine.staged_preset else None)
                lines.append(line.text())
            except Exception as e:   # never let a status read break the panel
                lines.append(f"{conn} · status unavailable ({e.__class__.__name__})")
        kids = self.monitors_box.get_children()
        for i, text in enumerate(lines):
            if i < len(kids):
                lab = kids[i]
            else:
                lab = Gtk.Label(xalign=0)
                lab.set_line_wrap(True)
                self.monitors_box.pack_start(lab, False, False, 0)
                lab.show()
            if lab.get_text() != text:
                lab.set_text(text)
        for lab in kids[len(lines):]:
            self.monitors_box.remove(lab)

        mods = getattr(self.app_ref, "modules", None)
        if mods is not None:
            parts, tips = [], []
            for mod, st in mods.states():
                word = {"running": "on", "stopped": "off"}.get(st.kind, st.kind)
                parts.append(f"{mod.id} {word}")
                if st.reason:
                    tips.append(f"{mod.id}: {st.reason}")
            text = "Modules: " + " · ".join(parts)
            if self.modules_label.get_text() != text:
                self.modules_label.set_text(text)
            self.modules_label.set_tooltip_text("\n".join(tips) or None)
        return True
