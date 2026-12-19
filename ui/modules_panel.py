"""Modules toggles: one checkbox per optional engine module."""

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import GLib, Gtk


class ModulesPanel(Gtk.Box):
    def __init__(self, registry):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.registry = registry
        self._rows = {}
        self._in_toggle = False
        for mod, _state in registry.states():
            check = Gtk.CheckButton(label=f"{mod.title} [{mod.cost} cost]")
            check.set_tooltip_text(mod.description)
            reason = Gtk.Label(xalign=0)
            reason.set_line_wrap(True)
            reason.get_style_context().add_class("dim-label")
            handler = check.connect("toggled", self._on_toggled, mod.id)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            box.pack_start(check, False, False, 0)
            box.pack_start(reason, False, False, 0)
            self.pack_start(box, False, False, 0)
            self._rows[mod.id] = (check, reason, handler)
        self.connect("map", lambda *_: self.refresh())
        # Runtime changes (e.g. gpu_stats failing) show without a remap.
        registry.add_listener(self._on_registry_changed)
        self.refresh()

    def _on_registry_changed(self):
        if not self._in_toggle:
            self.refresh()

    def refresh(self, message=None, mid=None):
        for mod, st in self.registry.states():
            check, reason, handler = self._rows[mod.id]
            with check.handler_block(handler):
                check.set_active(self.registry.enabled(mod.id))
            check.set_sensitive(st.kind != "unavailable")
            text = ""
            if mid == mod.id and message:
                text = message
            elif st.kind in ("unavailable", "failed", "idle"):
                text = st.reason
            if st.kind == "failed" or (mid == mod.id and message):
                reason.set_markup(f"<span foreground='#c0392b'>"
                                  f"{GLib.markup_escape_text(text)}</span>")
            else:
                reason.set_text(text)
            reason.set_visible(bool(text))

    def _on_toggled(self, check, mid):
        self._in_toggle = True
        try:
            ok, msg = self.registry.set_enabled(mid, check.get_active())
        finally:
            self._in_toggle = False
        self.refresh(None if ok else msg, mid)
