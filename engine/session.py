"""Desktop session detection. Pure; no ``gi``."""


def detect_session(env, gdk_backend=None):
    """Return (session, source): session is "x11", "wayland" or "unknown".

    XDG_SESSION_TYPE wins, so XWayland under a Wayland session is "wayland".
    """
    xdg = str(env.get("XDG_SESSION_TYPE", "") or "").strip().lower()
    if xdg in ("x11", "wayland"):
        return xdg, "xdg"
    if str(env.get("WAYLAND_DISPLAY", "") or "").strip():
        return "wayland", "wayland_display"
    if gdk_backend in ("x11", "wayland"):
        return gdk_backend, "gdk"
    return "unknown", "none"


def gating_session(session):
    """Modules gate on this: the app only runs on a GDK X11 display today."""
    return "x11" if session == "unknown" else session
