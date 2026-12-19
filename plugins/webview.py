import gi
gi.require_version('Gtk', '3.0')
gi.require_version('WebKit2', '4.1')
from gi.repository import Gtk, GLib, Gdk, WebKit2
from pathlib import Path
import json
import os
import sys

from engine.base import MintpaperPlugin

DEBUG = bool(os.environ.get("MINTPAPER_DEBUG"))

# Page shim: routes all page audio through a master Web Audio gain so mute
# and volume never touch WebKit's PipeWire stream (media.role=music, which is
# Spotify's restore key). Read once at import: no disk I/O on preset swaps.
_SHIM_SRC = (Path(__file__).with_name("webview_audio_shim.js")
             .read_text(encoding="utf-8"))

class WebviewPlugin(MintpaperPlugin):
    
    @staticmethod
    def get_plugin_info():
        return {
            'display_name': 'Webview',
            'description': 'Display a local HTML page with JavaScript interactivity'
        }

    @staticmethod
    def get_plugin_settings_info():
        # This acts as the blueprint for the 0.40.00 Dynamic UI Control Panel
        return [
            {
                'property': ['muted', 'volume'],
                'default': [True, 50],
                'control_type': 'CHECKBOX_AND_SLIDER',
                'checkbox_settings': {'label': 'Mute'},
                'slider_settings': {'lower': 0, 'upper': 100},
                'category': 'Audio'
            },
            {
                'property': 'fps_limit',
                'default': 60,
                'control_type': 'SLIDER',
                'settings': {'lower': 15, 'upper': 144},
                'label': 'FPS Limit'
            }
        ]

    def __init__(self, engine, settings):
        super().__init__(engine, settings)
        self.webview = None
        self.is_paused = False
        # Mirror of the last replayed volume/mute; reset on every ready so a
        # replay sends exactly one setGain (after mute, the last hook).
        self._vol = None
        self._mute = None

    def setup(self):
        # Using self.settings to avoid the scoping bug from the fork
        html_path = self.settings.get('html_path', '')
        if not html_path:
            print("Mintpaper: WebviewPlugin failed - No html_path provided.")
            return False

        file_path = Path(html_path).absolute()
        if not file_path.is_file():
            print(f"Mintpaper: WebviewPlugin failed - File not found: {file_path}")
            return False

        # The shim runs before any page script in every frame and holds the
        # page at gain 0 until the first replay, which makes ALLOW (autoplay
        # with sound) safe; WebKit's default blocks all page audio.
        ucm = WebKit2.UserContentManager()
        ucm.add_script(WebKit2.UserScript(
            _SHIM_SRC,
            WebKit2.UserContentInjectedFrames.ALL_FRAMES,
            WebKit2.UserScriptInjectionTime.START,
            None, None))
        policies = WebKit2.WebsitePolicies(autoplay=WebKit2.AutoplayPolicy.ALLOW)
        self.webview = WebKit2.WebView(user_content_manager=ucm,
                                       website_policies=policies)
        self.webview.set_background_color(Gdk.RGBA(0, 0, 0, 0))
        
        webview_settings = self.webview.get_settings()
        webview_settings.set_allow_file_access_from_file_urls(True)
        webview_settings.set_enable_2d_canvas_acceleration(True)
        webview_settings.set_media_playback_allows_inline(True)
        webview_settings.set_media_playback_requires_user_gesture(False)
        if DEBUG:
            webview_settings.set_enable_write_console_messages_to_stdout(True)
        
        self.engine.attach(self, self.webview)

        # Page audio is silent (gain 0) until the full state is replayed once
        # the page has loaded.
        self.webview.connect("load-changed", self._on_load_changed)
        self.webview.connect("load-failed", self._on_load_failed)

        # Load the local file
        self.webview.load_uri(file_path.as_uri())
        return True

    def _on_load_changed(self, webview, load_event):
        # Every finished main-frame load (including a page reload) declares
        # readiness, so the store replays the full effective state into it.
        if load_event == WebKit2.LoadEvent.FINISHED and webview is self.webview:
            # Loaded and ready only once the shim is confirmed (below).
            # Autoplay is allowed only because the shim holds the page silent;
            # a page without it would play at native volume and could not be
            # muted. Check it (async) and fail closed.
            webview.evaluate_javascript("typeof window.__mp === 'object'", -1,
                                        None, None, None,
                                        self._on_shim_check, None)

    def _on_shim_check(self, webview, result, _data):
        if webview is not self.webview:
            return
        try:
            ok = webview.evaluate_javascript_finish(result).to_boolean()
        except GLib.Error:
            return  # superseded by a navigation; the next FINISHED rechecks
        if ok:
            # Result first: a staged plugin is committed before its replay.
            self.mark_load_result(True)
            if webview is self.webview:
                self.mark_ready()
            return
        print("Mintpaper: WebviewPlugin failed - audio shim not active; "
              "stopping the page", file=sys.stderr)
        self.mark_load_result(False, "audio shim not active")
        GLib.idle_add(self._drop_page, webview, priority=GLib.PRIORITY_DEFAULT)

    def _drop_page(self, webview):
        if webview is self.webview:
            self.teardown()
        return GLib.SOURCE_REMOVE

    def _on_load_failed(self, webview, load_event, uri, error):
        if webview is self.webview:
            self.mark_load_result(False, f"{uri}: {error.message if error else 'load failed'}")
        return False

    def quiesce(self):
        self._run_js_idle("if(window.__mp) { window.__mp.setGain(0); }")

    def teardown(self):
        if self.webview:
            self.webview.destroy()
            self.webview = None

    # --- APPLY_STATE hooks ---

    def mark_ready(self):
        self._vol = None
        self._mute = None
        super().mark_ready()

    def apply_volume(self, v):
        # Independent of mute; the master gain is the volume. The page's own
        # volume hook is no longer called: presets wrote element volume from
        # it, which WebKit forwards to the PipeWire stream.
        self._vol = int(v)
        self._push_gain()

    def apply_mute(self, m):
        # Mute is gain 0 in the page. WebKit's stream is never muted: it
        # shares Spotify's restore key.
        self._mute = bool(m)
        self._push_gain()

    def apply_fps(self, n):
        self._run_js_idle(f"if(window.setFPS) {{ setFPS({int(n)}); }}")

    def apply_paused(self, p):
        self.is_paused = bool(p)
        val = "true" if self.is_paused else "false"
        self._run_js_idle(f"if(window.__mp) {{ window.__mp.setPaused({val}); }}")

    def _push_gain(self):
        if self._vol is None or self._mute is None:
            return
        g = 0.0 if self._mute else max(0, min(100, self._vol)) / 100.0
        if DEBUG:
            print(f"WEBVIEW gain={g} mute={int(self._mute)} vol={self._vol}",
                  file=sys.stderr)
        self._run_js_idle(f"if(window.__mp) {{ window.__mp.setGain({g!r}); }}")

    def handle_input(self, event_type, data):
        if not self.webview:
            return

        if event_type == "MOUSE_MOVE":
            self._on_mouse_move(data)
        elif event_type == "MOUSE_CLICK":
            self._on_mouse_click(data)
        elif event_type == "MOUSE_LEAVE":
            self._on_mouse_leave()
        elif event_type == "SYS_STATS":
            self._update_system_stats(data)

    # --- Internal Event Handlers ---

    def _run_js_idle(self, script):
        """Run page JS if the webview still exists (main thread;
        run_javascript is async)."""
        if self.webview:
            self.webview.run_javascript(script, None, None, None)
        return GLib.SOURCE_REMOVE

    def _on_mouse_move(self, data):

        if getattr(self, 'is_paused', False):
            return

        local_x = data.get('local_x', 0)
        local_y = data.get('local_y', 0)
        script = f"if(window.updateMouse) {{ window.updateMouse({local_x}, {local_y}); }}"
        self._run_js_idle(script)

    def _on_mouse_click(self, data):
        # Releases are always delivered so a pause can't leave a stuck button.
        if getattr(self, 'is_paused', False) and data.get('clicked'):
            return

        val = "true" if data.get('clicked') else "false"
        script = f"if(window.updateClick) {{ window.updateClick({val}); }}"
        self._run_js_idle(script)

    def _on_mouse_leave(self):
        # Always delivered, even while paused, so hover state can't get stuck.
        script = "if(window.mouseLeave) { window.mouseLeave(); }"
        self._run_js_idle(script)

    def _update_system_stats(self, data):
        if getattr(self,'is_paused', False):
            return

        payload = json.dumps(data)
        script = f"if(window.updateStats) {{ window.updateStats({payload}); }}"
        self._run_js_idle(script)