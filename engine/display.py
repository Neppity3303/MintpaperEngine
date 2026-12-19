"""Monitor probing: GDK geometry joined to RandR connector names and EDID.

The join key is the RandR output XID that ``GdkX11.X11Monitor.get_output``
returns, matched against python-xlib's output list. Geometry is never used
to join (mirrored outputs share a rectangle). Must run on the main thread
(GDK is not thread-safe); the Xlib connection is private and short-lived.
"""

import sys

import gi

gi.require_version('Gdk', '3.0')
from gi.repository import Gdk

try:
    gi.require_version('GdkX11', '3.0')
    from gi.repository import GdkX11
except (ValueError, ImportError):
    GdkX11 = None

from engine.config import (MonitorInfo, edid_id_from, fallback_connector,
                           natural_key, parse_edid)

_EDID_MAX_LONGS = 64  # 256 bytes; only the 128-byte base block is parsed


def _log(msg):
    print(f"DISPLAY {msg}", file=sys.stderr, flush=True)


class _Randr:
    """Private python-xlib connection used only for this probe."""

    def __init__(self, display_name):
        from Xlib import X, display as xdisplay  # noqa: F401  (optional dep)
        self._X = X
        self.d = xdisplay.Display(display_name)
        try:
            if not self.d.has_extension('RANDR'):
                raise RuntimeError("RANDR extension missing")
            root = self.d.screen().root
            self.res = root.xrandr_get_screen_resources()
            self.ts = self.res.config_timestamp
            self.edid_atom = self.d.get_atom('EDID', only_if_exists=True)
        except BaseException:
            self.d.close()
            raise

    def output(self, xid):
        oi = self.d.xrandr_get_output_info(xid, self.ts)
        name = oi.name.decode('utf-8', 'replace') if isinstance(oi.name, bytes) else str(oi.name)
        phys = None
        if oi.crtc:
            try:  # informational only; never lose the connector name over it
                c = self.d.xrandr_get_crtc_info(oi.crtc, self.ts)
                phys = (c.width, c.height)
            except Exception as e:
                _log(f"crtc read failed connector={name} ({e.__class__.__name__}: {e})")
        return name, oi.connection, phys

    def edid(self, xid):
        if not self.edid_atom:
            return None
        reply = self.d.xrandr_get_output_property(
            xid, self.edid_atom, self._X.AnyPropertyType, 0, _EDID_MAX_LONGS)
        value = getattr(reply, 'value', None)
        if not value:
            return None
        try:
            return bytes(value)
        except (TypeError, ValueError):
            return None

    def close(self):
        self.d.close()


def probe_monitors():
    """Return a ``MonitorInfo`` per GDK monitor, in natural connector order.

    Never raises. Without a display it returns ``[]``. If python-xlib or the
    XID join is unavailable, connectors fall back to ``get_model()`` when it
    looks like a connector, else ``GDK-<index>`` (runtime-only).
    """
    gdisplay = Gdk.Display.get_default()
    if gdisplay is None:
        return []

    randr = None
    is_x11 = GdkX11 is not None and isinstance(gdisplay, GdkX11.X11Display)
    if is_x11:
        try:
            randr = _Randr(gdisplay.get_name())
        except Exception as e:
            _log(f"randr unavailable ({e.__class__.__name__}: {e}), using fallback connector names")

    infos = []
    used = set()
    try:
        for i in range(gdisplay.get_n_monitors()):
            mon = gdisplay.get_monitor(i)
            if mon is None:
                continue
            geo = mon.get_geometry()
            scale = mon.get_scale_factor()
            brand = mon.get_manufacturer() or "Generic"
            model = mon.get_model() or f"Display-{i}"
            v1_name = f"{brand} {model}"

            connector = None
            source = "fallback"
            phys = None
            edid = None
            if randr is not None and isinstance(mon, GdkX11.X11Monitor):
                try:
                    xid = GdkX11.X11Monitor.get_output(mon)
                    if xid:
                        name, _conn, phys = randr.output(xid)
                        if name and name not in used:
                            connector, source = name, "randr"
                            try:
                                edid = parse_edid(randr.edid(xid))
                            except Exception:
                                edid = None
                except Exception as e:
                    _log(f"randr join failed for monitor {i} ({e.__class__.__name__}: {e})")

            if connector is None:
                connector = fallback_connector(mon.get_model(), i)
                if connector in used:
                    connector = f"GDK-{i}"

            if phys is not None and scale:
                if abs(phys[0] / scale - geo.width) > 1 or abs(phys[1] / scale - geo.height) > 1:
                    _log(f"scale mismatch connector={connector} physical={phys[0]}x{phys[1]} "
                         f"scale={scale} logical={geo.width}x{geo.height} (using logical)")

            edid_id = edid_id_from(edid) if edid else None
            if edid is None:
                _log(f"edid unavailable connector={connector}")
                make_model = v1_name
            else:
                make_model = f"{edid.mfg} {edid.model_name or format(edid.product, '04X')}"

            used.add(connector)
            infos.append(MonitorInfo(
                connector=connector, gdk_index=i,
                x=geo.x, y=geo.y, w=geo.width, h=geo.height,
                scale=scale, primary=bool(mon.is_primary()),
                phys_w=phys[0] if phys else None, phys_h=phys[1] if phys else None,
                make_model=make_model, v1_name=v1_name, edid_id=edid_id,
                connector_source=source))
    finally:
        if randr is not None:
            try:
                randr.close()
            except Exception:
                pass

    infos.sort(key=lambda m: natural_key(m.connector))
    return infos
