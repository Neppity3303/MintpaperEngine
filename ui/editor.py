import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk
from pathlib import Path
import sys

from engine.state import BLUEPRINT_TO_USER
from ui.modules_panel import ModulesPanel
from ui.usage_panel import UsagePanel

class MintpaperEditor(Gtk.Window):
    def __init__(self, app_ref):
        super().__init__(title="Mintpaper Editor")
        self.app_ref = app_ref
        self.set_default_size(520, 700)
        self.set_border_width(15)
        
        # Hide instead of destroy when 'X' is clicked
        self.connect("delete-event", self.on_delete_event)
        
        self.main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=15)
        self.add(self.main_box)
        
        # --- 1. Monitor Selector ---
        mon_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        mon_label = Gtk.Label(label="Target Monitor:")
        
        self.mon_combo = Gtk.ComboBoxText()
        for i, engine in enumerate(self.app_ref.engines):
            geo = engine.mon.get('geometry', {})
            self.mon_combo.append_text(f"{engine.connector} ({geo.get('w', 0)}x{geo.get('h', 0)})")
            
        self.mon_combo.set_active(0)
        self.mon_combo.connect("changed", self.on_monitor_changed)
        
        mon_box.pack_start(mon_label, False, False, 0)
        mon_box.pack_start(self.mon_combo, True, True, 0)
        self.main_box.pack_start(mon_box, False, False, 0)
        
        # --- 2. Preset File Picker ---
        preset_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        preset_label = Gtk.Label(label="Active Preset:")
        
        self.preset_chooser = Gtk.FileChooserButton(title="Choose a preset", action=Gtk.FileChooserAction.OPEN)
        self.preset_chooser.connect("file-set", self.on_preset_selected)
        
        preset_box.pack_start(preset_label, False, False, 0)
        preset_box.pack_start(self.preset_chooser, True, True, 0)
        self.main_box.pack_start(preset_box, False, False, 0)

        # Loading / failure of the last preset switch.
        self.load_label = Gtk.Label(xalign=0)
        self.load_label.set_line_wrap(True)
        self.main_box.pack_start(self.load_label, False, False, 0)
        self._last_result = {}

        # Visual divider
        separator = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        self.main_box.pack_start(separator, False, False, 10)
        
        # --- 3. Dynamic Controls Container ---
        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.main_box.pack_start(self.scrolled, True, True, 0)
        
        self.controls_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=15)
        self.scrolled.add(self.controls_box)

        # --- 4. Optional engine modules ---
        self.modules_panel = None
        if getattr(self.app_ref, "modules", None) is not None:
            self.modules_panel = ModulesPanel(self.app_ref.modules)
            modules_exp = Gtk.Expander(label="Modules")
            modules_exp.add(self.modules_panel)
            self.main_box.pack_start(modules_exp, False, False, 0)

        # --- 5. What Mintpaper uses and is doing. Samples only while
        # visible: hiding the editor or collapsing this stops it. ---
        self.usage_panel = UsagePanel(self.app_ref)
        status_exp = Gtk.Expander(label="Mintpaper status")
        status_exp.set_expanded(True)
        status_exp.add(self.usage_panel)
        self.main_box.pack_start(status_exp, False, False, 0)

        self.refresh_ui()

    def shutdown(self):
        """Quit: stop sampling (terminates any in-flight nvidia-smi)."""
        self.usage_panel.stop()

    def on_delete_event(self, widget, event):
        self.hide()
        return True

    def get_selected_monitor_index(self):
        return self.mon_combo.get_active()

    def on_monitor_changed(self, combo):
        self.refresh_ui()

    def on_preset_selected(self, widget):
        file_path = widget.get_filename()
        if not file_path:
            return
            
        mon_idx = self.get_selected_monitor_index()
        if 0 <= mon_idx < len(self.app_ref.engines):
            self._last_result[self.app_ref.engines[mon_idx].connector] = ("loading", "")
        # Loads beside the current wallpaper; config changes only once it loads.
        self.app_ref.load_preset_to_monitor(mon_idx, file_path)
        self.refresh_ui()

    def on_swap_result(self, engine, preset, status, reason):
        self._last_result[engine.connector] = (status, reason)
        self.refresh_ui()

    def refresh_ui(self):
        mon_idx = self.get_selected_monitor_index()
        if mon_idx < 0 or mon_idx >= len(self.app_ref.engines):
            return
            
        engine = self.app_ref.engines[mon_idx]
        plugin = engine.plugin
        
        # Sync the file picker to this monitor's committed wallpaper.
        if engine.preset is not None:
            self.preset_chooser.set_filename(engine.preset.entry)
        status, reason = self._last_result.get(engine.connector, ("", ""))
        if engine.staged_preset is not None or status == "loading":
            name = engine.staged_preset.name if engine.staged_preset else "preset"
            self.load_label.set_text(f"Loading {name}…")
        elif status == "failed":
            kept = engine.preset.name if engine.preset else "nothing"
            self.load_label.set_text(f"Failed: {reason}; kept {kept}")
        else:
            self.load_label.set_text("")
            
        # Clear old dynamically generated widgets
        for child in self.controls_box.get_children():
            self.controls_box.remove(child)
            
        if not plugin:
            return

        # Fetch the settings blueprint from the active plugin
        settings_blueprint = plugin.__class__.get_plugin_settings_info()
        
        # Generate the UI based on the blueprint
        for item in settings_blueprint:
            control_type = item.get('control_type')
            
            if control_type == 'CHECKBOX_AND_SLIDER':
                box = self.build_checkbox_and_slider(item, plugin)
                self.controls_box.pack_start(box, False, False, 0)
                
            elif control_type == 'SLIDER':
                box = self.build_slider(item, plugin)
                self.controls_box.pack_start(box, False, False, 0)
                
            elif control_type == 'FILE_PATH':
                box = self.build_file_picker(item, plugin)
                self.controls_box.pack_start(box, False, False, 0)

        self.controls_box.show_all()

    # --- Dynamic Widget Builders ---

    def build_slider(self, item, plugin):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        label = Gtk.Label(label=item.get('label', 'Setting'))
        label.set_halign(Gtk.Align.START)
        box.pack_start(label, False, False, 0)
        
        settings_info = item.get('settings', {})
        lower = settings_info.get('lower', 0)
        upper = settings_info.get('upper', 100)
        prop_name = item.get('property')
        
        current_val = self._user_value(plugin, prop_name, item.get('default', lower))
        
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lower, upper, 1)
        scale.set_value(current_val)
        scale.set_draw_value(True)
        
        scale.connect("value-changed", lambda s: self.on_slider_changed(plugin, prop_name, s.get_value()))
        box.pack_start(scale, False, False, 0)
        return box

    def build_checkbox_and_slider(self, item, plugin):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        
        props = item.get('property') 
        defaults = item.get('default') 
        
        muted_prop = props[0]
        vol_prop = props[1]
        
        is_muted = self._user_value(plugin, muted_prop, defaults[0])
        volume = self._user_value(plugin, vol_prop, defaults[1])
        
        # Checkbox for mute
        cb_settings = item.get('checkbox_settings', {})
        check = Gtk.CheckButton(label=cb_settings.get('label', 'Mute Audio'))
        check.set_active(is_muted)
        check.connect("toggled", lambda c: self.on_mute_toggled(plugin, muted_prop, c.get_active()))
        box.pack_start(check, False, False, 0)
        
        # Slider for volume
        slider_info = item.get('slider_settings', {})
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, slider_info.get('lower', 0), slider_info.get('upper', 100), 1)
        scale.set_value(volume)
        scale.set_draw_value(True)
        scale.connect("value-changed", lambda s: self.on_volume_changed(plugin, vol_prop, s.get_value()))
        box.pack_start(scale, False, False, 0)
        
        return box

    def build_file_picker(self, item, plugin):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        label = Gtk.Label(label=item.get('label', 'File'))
        label.set_halign(Gtk.Align.START)
        box.pack_start(label, False, False, 0)
        
        prop_name = item.get('property')
        current_path = plugin.settings.get(prop_name, '')
        
        chooser = Gtk.FileChooserButton(title="Select File", action=Gtk.FileChooserAction.OPEN)
        if current_path:
            chooser.set_filename(str(Path(current_path).absolute()))
            
        chooser.connect("file-set", lambda c: self.on_file_changed(plugin, prop_name, c.get_filename()))
        box.pack_start(chooser, False, False, 0)
        return box

    # --- Store reads/writes (the editor's only write path) ---

    def _user_value(self, plugin, prop_name, default):
        key = BLUEPRINT_TO_USER.get(prop_name)
        if key is None:
            return default
        try:
            return self.app_ref.store.get_user(plugin.engine.connector, key)
        except KeyError:
            return default

    def _set_user(self, plugin, prop_name, value):
        key = BLUEPRINT_TO_USER.get(prop_name)
        if key is None:
            print(f"Mintpaper: editor property {prop_name!r} has no store key; ignored",
                  file=sys.stderr)
            return
        # Connector resolved at event time from the plugin's engine.
        self.app_ref.store.set_user(plugin.engine.connector, key, value)

    def on_slider_changed(self, plugin, prop_name, value):
        # Gtk.Scale reports fractional floats mid-drag; store keys are ints.
        self._set_user(plugin, prop_name, int(round(value)))

    def on_mute_toggled(self, plugin, prop_name, is_active):
        self._set_user(plugin, prop_name, bool(is_active))

    def on_volume_changed(self, plugin, prop_name, value):
        self._set_user(plugin, prop_name, int(round(value)))

    def on_file_changed(self, plugin, prop_name, file_path):
        # FILE_PATH controls are unpersisted until P5/P7.
        if file_path:
            plugin.settings[prop_name] = file_path
