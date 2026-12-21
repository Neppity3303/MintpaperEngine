"""Mintpaper editor: monitor map, preset sidebar, README, controls.

Reads the StateStore and the engines; writes user settings only through
``store.set_user`` and applies presets only through ``app.select_preset`` /
``app.select_path`` (commit-after-load). Built once; hide-on-close.
"""

import os
import sys

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import GLib, Gtk, Pango

from engine.editor_logic import badge_for
from engine.version import APP_DIR
from ui.controls import ControlsPanel
from ui.general_panel import GeneralPanel
from ui.modules_panel import ModulesPanel
from ui.monitor_map import MonitorMap
from ui.preset_sidebar import PresetSidebar
from ui.readme_pane import ReadmePane
from ui.usage_panel import UsagePanel


class MintpaperEditor(Gtk.Window):
    def __init__(self, app_ref):
        super().__init__(title="Mintpaper Editor")
        self.app_ref = app_ref
        self.store = app_ref.store
        self.thumbs = app_ref.thumbs
        self._log = ((lambda m: print(m, file=sys.stderr))
                     if os.environ.get("MINTPAPER_DEBUG") else None)
        self.set_default_size(1100, 760)
        self.set_size_request(820, 560)
        self.set_border_width(8)
        try:
            self.set_icon_from_file(str(APP_DIR / "assets" / "mpe.png"))
        except GLib.Error:
            pass
        self.connect("delete-event", self.on_delete_event)

        self._opened = False
        self._browsed = None          # preset shown but not applied
        self._readme_id = object()
        self._last_result = {}        # conn -> (status, reason, name)
        self._thumb_ids = {}          # conn -> preset id the map tile shows
        engines = app_ref.engines
        primary = next((e for e in engines if e.mon.get("isPrimary")), None)
        self.selected = (primary or engines[0]).connector if engines else None

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add(root)

        self.general = GeneralPanel()
        root.pack_start(self.general.notice, False, False, 0)

        # --- top: monitor map + sidebar toggle ---
        top = Gtk.Box(spacing=8)
        self.map = MonitorMap(log=self._log)
        self.map.set_hexpand(True)
        self.map.connect("monitor-selected", lambda _m, conn: self.set_selected(conn))
        top.pack_start(self.map, True, True, 0)
        self.sidebar_toggle = Gtk.ToggleButton(label="Presets", active=True, valign=Gtk.Align.START)
        top.pack_start(self.sidebar_toggle, False, False, 0)
        root.pack_start(top, False, False, 0)

        # --- below: sidebar | notebook ---
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        root.pack_start(paned, True, True, 0)
        self.revealer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_RIGHT,
                                     reveal_child=True)
        self.sidebar = PresetSidebar(app_ref, self.thumbs, log=self._log)
        self.sidebar.set_size_request(300, -1)
        self.sidebar.connect("preset-browsed", lambda _s, p: self._browse(p))
        self.sidebar.connect("preset-activated", lambda _s, p: self._apply(p))
        self.sidebar.connect("open-file-requested", lambda _s: self._open_file())
        self.sidebar.connect("catalog-changed", lambda _s: self._on_catalog())
        self.revealer.add(self.sidebar)
        self.sidebar_toggle.connect("toggled", lambda b: self.revealer.set_reveal_child(b.get_active()))
        paned.pack1(self.revealer, False, False)

        notebook = Gtk.Notebook()
        paned.pack2(notebook, True, False)

        # Wallpaper tab
        wp = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=8)
        self.infobar = Gtk.InfoBar(message_type=Gtk.MessageType.ERROR, show_close_button=True)
        self.info_label = Gtk.Label(xalign=0)
        self.info_label.set_line_wrap(True)
        self.infobar.get_content_area().add(self.info_label)
        self.infobar.connect("response", self._on_info_closed)
        self.infobar.set_no_show_all(True)
        self.info_label.show()
        wp.pack_start(self.infobar, False, False, 0)

        header = Gtk.Box(spacing=8)
        hv = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.title_label = Gtk.Label(xalign=0)
        self.title_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.sub_label = Gtk.Label(xalign=0)
        self.sub_label.get_style_context().add_class("dim-label")
        self.sub_label.set_ellipsize(Pango.EllipsizeMode.END)
        hv.pack_start(self.title_label, False, False, 0)
        hv.pack_start(self.sub_label, False, False, 0)
        header.pack_start(hv, True, True, 0)
        self.spinner = Gtk.Spinner()
        self.spinner.set_no_show_all(True)
        header.pack_start(self.spinner, False, False, 0)
        self.apply_btn = Gtk.Button()
        self.apply_btn.get_style_context().add_class("suggested-action")
        self.apply_btn.connect("clicked", lambda *_: self._browsed and self._apply(self._browsed))
        self.apply_btn.set_no_show_all(True)
        header.pack_start(self.apply_btn, False, False, 0)
        wp.pack_start(header, False, False, 0)

        self.readme = ReadmePane(log=self._log)
        self.readme.set_vexpand(True)
        frame = Gtk.Frame()
        frame.add(self.readme)
        wp.pack_start(frame, True, True, 0)

        self.controls = ControlsPanel(self.store)
        wp.pack_start(self.controls, False, False, 0)
        notebook.append_page(wp, Gtk.Label(label="Wallpaper"))

        # Advanced tab: modules + what Mintpaper is using. The usage
        # panel samples only while this tab is showing in a visible editor.
        adv_sw = Gtk.ScrolledWindow()
        adv_sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        adv = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=8)
        adv_sw.add(adv)
        gexp = Gtk.Expander(label="General", expanded=True)
        gexp.add(self.general)
        adv.pack_start(gexp, False, False, 0)
        self.modules_panel = None
        if getattr(app_ref, "modules", None) is not None:
            self.modules_panel = ModulesPanel(app_ref.modules)
            mexp = Gtk.Expander(label="Modules", expanded=True)
            mexp.add(self.modules_panel)
            adv.pack_start(mexp, False, False, 0)
        self.usage_panel = UsagePanel(app_ref)
        uexp = Gtk.Expander(label="Mintpaper status", expanded=True)
        uexp.add(self.usage_panel)
        adv.pack_start(uexp, False, False, 0)
        notebook.append_page(adv_sw, Gtk.Label(label="Advanced"))
        self.notebook = notebook

        self._refresh_all()

    # --- lifecycle -------------------------------------------------------------

    def open(self):
        if not self._opened:
            self._opened = True
            self.show_all()
            self.sidebar.refresh()
        self.general.refresh()
        self._refresh_all()
        self.present()

    def on_delete_event(self, widget, event):
        self.hide()
        return True

    def shutdown(self):
        """Quit: stop sampling (terminates any in-flight nvidia-smi)."""
        self.general.close()
        self.usage_panel.stop()
        self.controls.unbind()
        self.sidebar.shutdown()

    # --- model helpers -------------------------------------------------------

    def _engine(self, conn):
        return next((e for e in self.app_ref.engines if e.connector == conn), None)

    def _persisted_preset(self, conn):
        try:
            pid = self.store.get_user(conn, "preset")
        except KeyError:
            return None, None
        p = self.sidebar.catalog.get(pid)
        if p is None and isinstance(pid, str):
            return None, os.path.basename(pid.partition(":")[2]) or pid
        return p, p.name if p else None

    def _tiles(self):
        tiles = []
        for e in self.app_ref.engines:
            g = e.mon.get("geometry", {})
            tiles.append({"id": e.connector, "x": g.get("x", 0), "y": g.get("y", 0),
                          "w": g.get("w", 0), "h": g.get("h", 0), "kind": "engine",
                          "primary": bool(e.mon.get("isPrimary")),
                          "name": e.preset.name if e.preset else "",
                          "preset_id": e.preset.id if e.preset else None})
        return tiles

    # --- selection / browsing -----------------------------------------------

    def set_selected(self, conn):
        known = {t["id"] for t in self._tiles()}
        if conn not in known:
            conn = self.app_ref.engines[0].connector if self.app_ref.engines else None
        self.selected = conn
        self._browsed = None
        self._refresh_all()

    def _browse(self, preset):
        engine = self._engine(self.selected)
        committed = engine.preset if engine else None
        self._browsed = None if committed is not None and preset.id == committed.id else preset
        self._refresh_header()

    def _apply(self, preset):
        engine = self._engine(self.selected)
        if engine is None:
            return
        self._last_result[engine.connector] = ("loading", "", preset.name)
        self.app_ref.select_preset(engine, preset)
        self._refresh_all()

    def _open_file(self):
        engine = self._engine(self.selected)
        if engine is None:
            return
        dlg = Gtk.FileChooserDialog(title="Choose a wallpaper file", transient_for=self,
                                    action=Gtk.FileChooserAction.OPEN)
        dlg.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Open", Gtk.ResponseType.ACCEPT)
        flt = Gtk.FileFilter()
        flt.set_name("Videos and web pages")
        for pat in ("*.mp4", "*.MP4", "*.html", "*.htm"):
            flt.add_pattern(pat)
        dlg.add_filter(flt)

        def on_response(d, resp):
            path = d.get_filename() if resp == Gtk.ResponseType.ACCEPT else None
            d.destroy()
            if path:
                self._last_result[engine.connector] = ("loading", "", os.path.basename(path))
                self.app_ref.select_path(engine, path)
                self._refresh_all()
        dlg.connect("response", on_response)
        dlg.show()

    # --- swap results (from main._on_swap_result / select_path) -------------

    def on_swap_result(self, engine, preset, status, reason):
        name = preset.name if preset is not None else "that file"
        self._last_result[engine.connector] = (status, reason, name)
        if status == "committed" and self._opened:
            self.sidebar.ensure(preset)
            if self._browsed is not None and preset is not None and self._browsed.id == preset.id:
                self._browsed = None
        self._refresh_all()

    def _on_catalog(self):
        # Rows were rebuilt: make sure every active preset is listed, swap a
        # stale browsed preset for the fresh catalog entry, re-highlight.
        self._thumb_ids.clear()      # thumbnails may be new: re-request tiles
        for e in self.app_ref.engines:
            if e.preset is not None:
                self.sidebar.ensure(e.preset)
        if self._browsed is not None:
            self._browsed = self.sidebar.catalog.get(self._browsed.id)
        self._refresh_all()

    def _on_info_closed(self, bar, _resp):
        self._last_result.pop(self.selected, None)
        self.app_ref.missing_presets.pop(self.selected, None)
        self._refresh_status()

    # --- refresh --------------------------------------------------------------

    def _refresh_all(self):
        if self.selected is None or not self._opened:
            return     # built at startup; nothing to draw or load until opened
        self.map.set_tiles(self._tiles())
        self.map.set_selected(self.selected)
        for e in self.app_ref.engines:
            self._request_tile_thumb(e)
        engine = self._engine(self.selected)
        connected = engine is not None
        self.sidebar.set_applyable(connected)
        self.sidebar.set_active_ids({engine.preset.id} if connected and engine.preset else set())
        committed = engine.preset if connected else self._persisted_preset(self.selected)[0]
        if self._browsed is None:
            self.sidebar.select_id(committed.id if committed else None)
        ptype = committed.type if committed else None
        self.controls.bind(self.selected, ptype, connected)
        self._refresh_header()
        self._refresh_status()

    def _request_tile_thumb(self, engine):
        p = engine.preset
        conn = engine.connector
        if p is None:
            self._thumb_ids.pop(conn, None)
            self.map.set_thumbnail(conn, None)
            return
        if self._thumb_ids.get(conn) == p.id:
            return
        self._thumb_ids[conn] = p.id
        pb = self.thumbs.peek(p)
        self.map.set_thumbnail(conn, pb)
        if pb is None:
            def done(pid, pixbuf, conn=conn):
                if self._thumb_ids.get(conn) == pid:
                    self.map.set_thumbnail(conn, pixbuf)
                    if self._log:
                        self._log(f"MAP tile conn={conn} thumb={pid} ok={pixbuf is not None}")
            self.thumbs.request(p, done)

    def _refresh_header(self):
        conn = self.selected
        engine = self._engine(conn)
        if engine is None:
            committed, name = self._persisted_preset(conn)
            self.title_label.set_markup(
                f"<b>{GLib.markup_escape_text(conn)}</b>: no display attached")
            self.sub_label.set_text(f"Wallpaper: {name or 'none'}")
            self.apply_btn.hide()
            self._show_readme(self._browsed or committed)
            return
        committed = engine.preset
        shown = self._browsed or committed
        if shown is None:
            self.title_label.set_markup(f"<b>{GLib.markup_escape_text(conn)}</b>: no wallpaper")
            self.sub_label.set_text("")
        else:
            meta = shown.meta or {}
            bits = [badge_for(shown)]
            if meta.get("author"):
                bits.append(f"by {meta['author']}")
            if meta.get("version"):
                bits.append(f"v{meta['version']}")
            prefix = "" if shown is committed else "Preview · "
            self.title_label.set_markup(
                f"<b>{GLib.markup_escape_text(shown.name)}</b> on {GLib.markup_escape_text(conn)}")
            self.sub_label.set_text(prefix + " · ".join(bits))
        if self._browsed is not None:
            self.apply_btn.set_label(f"Apply to {conn}")
            self.apply_btn.show()
        else:
            self.apply_btn.hide()
        self._show_readme(shown)

    def _show_readme(self, preset):
        pid = preset.id if preset is not None else None
        if pid == self._readme_id:
            return
        self._readme_id = pid
        self.readme.show(preset)

    def _refresh_status(self):
        for e in self.app_ref.engines:
            st = self._last_result.get(e.connector, ("", "", ""))[0]
            self.map.set_loading(e.connector, e.staged_preset is not None)
            self.map.set_failed(e.connector, st == "failed")
        engine = self._engine(self.selected)
        status, reason, name = self._last_result.get(self.selected, ("", "", ""))
        if engine is not None and engine.staged_preset is not None:
            self.spinner.show()
            self.spinner.start()
            self.sub_label.set_text(f"Loading {engine.staged_preset.name}…")
        else:
            self.spinner.stop()
            self.spinner.hide()
        if status == "failed" and engine is not None:
            kept = engine.preset.name if engine.preset else "nothing"
            self.infobar.set_message_type(Gtk.MessageType.ERROR)
            self.info_label.set_text(f"Couldn't load {name}: {reason}. Kept {kept}.")
            self.infobar.show()
        elif self.selected in self.app_ref.missing_presets and engine is not None:
            pid = self.app_ref.missing_presets[self.selected]
            name = os.path.basename(pid.partition(":")[2]) or pid
            folder = next((r.path for r in self.app_ref.preset_roots if r.kind == "user"), "")
            self.infobar.set_message_type(Gtk.MessageType.INFO)
            self.info_label.set_text(
                f"Your saved wallpaper \"{name}\" isn't installed or can't be read"
                + (", so this is the default one. " if engine.preset else ". ") +
                f"Your choice is kept. If you still have it, copy its folder into {folder} "
                "and pick it from the list.")
            self.infobar.show()
        else:
            self.infobar.hide()
