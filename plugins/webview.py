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
        self._wk_muted = False  # WebKit's default; apply_mute dedupes against it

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

        self.webview = WebKit2.WebView()
        self.webview.set_background_color(Gdk.RGBA(0, 0, 0, 0))
        
        webview_settings = self.webview.get_settings()
        webview_settings.set_allow_file_access_from_file_urls(True)
        webview_settings.set_enable_2d_canvas_acceleration(True)
        webview_settings.set_media_playback_allows_inline(True)
        webview_settings.set_media_playback_requires_user_gesture(False)
        
        self.engine.container.pack_start(self.webview, True, True, 0)
        self.engine.window.show_all()

        # Mute is correct before any page audio can start; the rest of the
        # state (paused, volume, fps) is replayed once the page has loaded.
        self.apply_mute(bool(self.initial_state.get("mute", True)))
        self.webview.connect("load-changed", self._on_load_changed)
        self.webview.connect("load-failed", self._on_load_failed)

        # Load the local file
        self.webview.load_uri(file_path.as_uri())
        return True

    def _on_load_changed(self, webview, load_event):
        # Every finished main-frame load (including a page reload) declares
        # readiness, so the store replays the full effective state into it.
        if load_event == WebKit2.LoadEvent.FINISHED and webview is self.webview:
            self.mark_load_result(True)
            self.mark_ready()

    def _on_load_failed(self, webview, load_event, uri, error):
        if webview is self.webview:
            self.mark_load_result(False, f"{uri}: {error.message if error else 'load failed'}")
        return False

    def teardown(self):
        if self.webview:
            self.webview.destroy()
            self.webview = None

    # --- APPLY_STATE hooks ---

    def apply_mute(self, m):
        # P3: replace body with gain shim (Web Audio GainNode, never
        # muting the WebKit stream -- it collides with Spotify's restore key).
        m = bool(m)
        if self.webview is None or m == self._wk_muted:
            return
        self.webview.set_is_muted(m)
        self._wk_muted = m
        if DEBUG:
            print(f"WEBVIEW set_is_muted({m})", file=sys.stderr)

    def apply_volume(self, v):
        # Independent of mute: never sent as 0 to stand in for muting.
        self._run_js_idle(f"if(window.updateVolume) {{ updateVolume({int(v)}); }}")

    def apply_fps(self, n):
        self._run_js_idle(f"if(window.setFPS) {{ setFPS({int(n)}); }}")

    def apply_paused(self, p):
        if self.webview is not None:
            self._set_paused(bool(p))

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

    def _set_paused(self, should_pause):
        # 1. Native WebKit Rendering Pause (if supported)

        self.is_paused = should_pause

        if hasattr(self.webview, 'set_is_paused'):
            self.webview.set_is_paused(should_pause)

        # 2. The Coma Script: Hijack with Callback Recovery
        val = "true" if should_pause else "false"
        script = f"""
        (function() {{
            // Wrap requestAnimationFrame on first run to capture callbacks while paused
            if (window._mp_controlled === undefined) {{
                window._mp_raf = window.requestAnimationFrame;
                window._mp_is_paused = false;
                window._mp_pending_callbacks = new Set();
                window._mp_controlled = true;

                window.requestAnimationFrame = function(callback) {{
                    if (window._mp_is_paused) {{
                        window._mp_pending_callbacks.add(callback);
                        return 0;
                    }}
                    return window._mp_raf(callback);
                }};
            }}

            window._mp_is_paused = {val};

            if ({val}) {{
                // PAUSE: Pause CSS animations and media elements
                document.body.style.animationPlayState = 'paused';
                document.querySelectorAll('video, audio').forEach(m => m.pause());
            }} else {{
                // RESUME: Resume CSS animations and media elements
                document.body.style.animationPlayState = 'running';
                document.querySelectorAll('video, audio').forEach(m => m.play());

                // Restart any animation loops captured during the pause state
                const pending = Array.from(window._mp_pending_callbacks);
                window._mp_pending_callbacks.clear();
                pending.forEach(cb => window._mp_raf(cb));
            }}
            
            // Dispatch standard event for custom wallpaper hooks
            window.dispatchEvent(new CustomEvent('wallpaperPause', {{ detail: {val} }}));
        }})();
        """
        self.webview.run_javascript(script, None, None, None)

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