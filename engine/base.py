"""Plugin base and engine event names. Imports no ``gi``."""


class MintpaperEvents:
    # State: the full effective state, from the StateStore via the engine.
    # Payload: {"mute": bool, "volume": int, "paused": bool, "fps": int}.
    APPLY_STATE = "APPLY_STATE"
    # Input (bypasses the store): MOUSE_MOVE, MOUSE_CLICK, MOUSE_LEAVE, SYS_STATS.


# Hooks are applied in this order; mute is last so an unmute never exposes a
# stale volume.
_HOOK_ORDER = (("volume", "apply_volume"), ("fps", "apply_fps"),
               ("paused", "apply_paused"), ("mute", "apply_mute"))


class MintpaperPlugin:
    def __init__(self, engine, settings):
        self.engine = engine        # The MintpaperEngine (the GTK window)
        self.settings = settings    # Path keys only (video_path / html_path)
        self.is_ready = False
        self.token = 0              # Set by the engine before setup()
        self.staged = False         # True while loading beside the committed plugin
        self.initial_state = {"mute": True, "volume": 50, "paused": False, "fps": 60}
        self._applied = {}

    def setup(self):
        """Called when the plugin is first loaded. Must return True if successful."""
        raise NotImplementedError("Plugins must implement setup()")

    def teardown(self):
        """Called when the plugin is being destroyed (quit). Synchronous."""
        pass

    def shown(self):
        """Called on the main thread right after the engine made this
        plugin's widget the visible one (commit). Must not block."""
        pass

    def quiesce(self):
        """Go silent and still right away (async, non-blocking): called on the
        old plugin just before the new one's state is replayed."""
        pass

    def retire(self, done):
        """Tear down after a swap; call ``done()`` when finished. Must not
        block the main loop. Default: teardown()."""
        self.teardown()
        done()

    # --- lifecycle (main thread) ---------------------------------------

    def mark_ready(self):
        """The control plane accepts APPLY_STATE. May fire many times (e.g. a
        page reload); every key re-applies on the replay that follows."""
        self.is_ready = True
        self._applied = {}
        notify = getattr(self.engine, "notify_ready", None)
        if notify is not None:
            notify(self)

    def mark_load_result(self, ok, reason=""):
        notify = getattr(self.engine, "notify_load", None)
        if notify is not None:
            notify(self, ok, reason)

    # --- events --------------------------------------------------------

    def handle_event(self, event_type, data):
        if event_type == MintpaperEvents.APPLY_STATE:
            self._on_apply_state(data)
        else:
            self.handle_input(event_type, data)

    def _on_apply_state(self, payload):
        for key, hook in _HOOK_ORDER:
            if key not in payload:
                continue
            value = payload[key]
            if key in self._applied and self._applied[key] == value:
                continue
            getattr(self, hook)(value)
            self._applied[key] = value

    def handle_input(self, event_type, data):
        """MOUSE_*, SYS_STATS. Default: ignore."""
        pass

    # Hooks: idempotent, must not block the main loop.
    def apply_volume(self, v):
        pass

    def apply_fps(self, n):
        pass

    def apply_paused(self, p):
        pass

    def apply_mute(self, m):
        pass
