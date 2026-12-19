"""Pure input routing helpers (no GTK imports, unit-testable without a display).

pynput reports pointer positions in X root-window *physical* pixels, while
monitor geometry from GDK is in *logical* pixels. Routing converts each
monitor's logical rectangle to physical space using its scale factor, finds the
monitor under the pointer, and returns monitor-local *logical* coordinates.
"""

import threading


def _physical_rect(geo, scale):
    return (geo['x'] * scale, geo['y'] * scale, geo['w'] * scale, geo['h'] * scale)


def route_point(monitors, x, y):
    """Find the monitor under a physical-pixel point.

    monitors: sequence of dicts with 'geometry' {x, y, w, h} (logical px) and an
    optional 'scale_factor' (defaults to 1).

    Returns (index, local_x, local_y) with local coordinates in logical px, or
    None if the point is outside every monitor (e.g. a gap in the layout).
    Edges are half-open so a point on a shared border belongs to one monitor.
    """
    for idx, mon in enumerate(monitors):
        geo = mon.get('geometry')
        if not geo:
            continue
        scale = mon.get('scale_factor') or 1
        px, py, pw, ph = _physical_rect(geo, scale)
        if px <= x < px + pw and py <= y < py + ph:
            return idx, (x - px) / scale, (y - py) / scale
    return None


class PointerRouter:
    """Turns raw pointer events into per-monitor events.

    Pure state machine: feed it moves/clicks, get back a list of
    (monitor_index, event_type, payload) tuples to dispatch.
    """

    MOVE = "MOUSE_MOVE"
    LEAVE = "MOUSE_LEAVE"
    CLICK = "MOUSE_CLICK"

    def __init__(self, monitors):
        self.monitors = monitors
        self._current = None      # monitor index the pointer is in
        self._press_owner = None  # monitor that received the last press

    def move(self, x, y):
        hit = route_point(self.monitors, x, y)
        events = []
        new_idx = hit[0] if hit else None
        if self._current is not None and self._current != new_idx:
            events.append((self._current, self.LEAVE, {}))
        self._current = new_idx
        if hit:
            idx, lx, ly = hit
            events.append((idx, self.MOVE, {"local_x": lx, "local_y": ly}))
        return events

    def click(self, x, y, pressed):
        if pressed:
            hit = route_point(self.monitors, x, y)
            self._press_owner = hit[0] if hit else None
            target = self._press_owner
        else:
            # Deliver the release to whichever monitor got the press, so a
            # drag that ends on another monitor doesn't leave a stuck button.
            target = self._press_owner
            self._press_owner = None
        if target is None:
            return []
        return [(target, self.CLICK, {"clicked": pressed})]


class LatestValueSlot:
    """Thread-safe "keep only the newest value" mailbox.

    The producer thread calls put(); it returns True when the caller must
    schedule a consumer (i.e. the slot went from empty to full). The consumer
    calls take() on the main loop. Between takes, any number of puts collapse
    into one value, which bounds dispatch rate to the consumer's schedule.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._value = None
        self._pending = False

    def put(self, value):
        with self._lock:
            self._value = value
            if self._pending:
                return False
            self._pending = True
            return True

    def take(self):
        with self._lock:
            value, self._value = self._value, None
            self._pending = False
            return value
