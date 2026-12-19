"""mouse module: global pointer input for interactive wallpapers.

pynput runs its own listener thread; positions are coalesced to one dispatch
per frame and routed to the monitor under the pointer on the main thread.
"""

import importlib.util

from engine.input import LatestValueSlot, PointerRouter
from engine.modules.registry import EngineModule


class MouseModule(EngineModule):
    id = "mouse"
    title = "Mouse input"
    description = ("Lets wallpapers react to the pointer and left clicks "
                   "(window.updateMouse / updateClick).")
    cost = "low"
    sessions = frozenset({"x11"})
    provides = frozenset({"mouse"})
    default_enabled = True
    MOVE_FLUSH_MS = 16
    OFFSCREEN = -10 ** 9

    def __init__(self):
        self._ctx = None
        self._listener = None
        self._router = None
        self._slot = None
        self._active = False
        self._token = None

    def available(self, session):
        ok, why = super().available(session)
        if not ok:
            return ok, why
        if importlib.util.find_spec("pynput") is None:
            return False, "pynput not installed"
        return True, ""

    def start(self, ctx):
        from pynput import mouse      # lazy: importing opens an X connection
        self._ctx = ctx
        self._router = PointerRouter(ctx.monitors())
        self._slot = LatestValueSlot()
        self._button_left = mouse.Button.left
        self._active = True
        # Each listener only delivers while it is the current one: pynput's
        # stop() is a no-op until its thread is running, so a quick
        # stop/start could otherwise leave two live listeners.
        token = object()
        self._token = token
        self._listener = mouse.Listener(
            on_move=lambda x, y: self._on_move(x, y, token),
            on_click=lambda x, y, b, p: self._on_click(x, y, b, p, token))
        self._listener.start()

    def stop(self):
        if not self._active and self._listener is None:
            return
        self._active = False             # nothing is dispatched after this
        self._token = None
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.stop()              # non-blocking; never joined here
        if self._router is not None and self._ctx is not None and not self._ctx.quitting():
            # Leave no button held and no hover state behind.
            owner = self._router._press_owner
            if owner is not None:
                self._router._press_owner = None
                self._dispatch([(owner, self._router.CLICK, {"clicked": False})], force=True)
            self._dispatch(self._router.move(self.OFFSCREEN, self.OFFSCREEN), force=True)

    # --- pynput thread ------------------------------------------------

    def _on_move(self, x, y, token=None):
        if not self._active or (token is not None and token is not self._token):
            return False
        if self._slot.put((x, y)):
            # GLib timeouts may be added from any thread.
            self._ctx.timeout_ms(self.MOVE_FLUSH_MS, self._flush_move)

    def _on_click(self, x, y, button, pressed, token=None):
        if not self._active or (token is not None and token is not self._token):
            return False
        if button == self._button_left:
            self._ctx.idle(self._dispatch_click, x, y, pressed)

    # --- main thread --------------------------------------------------

    def _flush_move(self):
        if self._active:
            pos = self._slot.take()
            if pos is not None:
                self._dispatch(self._router.move(*pos))
        return False

    def _dispatch_click(self, x, y, pressed):
        if not self._active:
            return False
        # Deliver any pending move first so the page sees the final position.
        pos = self._slot.take()
        if pos is not None:
            self._dispatch(self._router.move(*pos))
        self._dispatch(self._router.click(x, y, pressed))
        return False

    def _dispatch(self, events, force=False):
        if not (self._active or force) or self._ctx.quitting():
            return
        for idx, event_type, payload in events:
            self._ctx.dispatch(idx, event_type, payload)
