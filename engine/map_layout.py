"""Monitor map geometry. Pure: no gi."""

from __future__ import annotations

from collections import namedtuple

Rect = namedtuple("Rect", "id rx ry rw rh kind")


def layout_rects(tiles, width, height, pad=10):
    """Fit all tiles (logical px) uniformly into width x height, centred.
    Returns (rects in paint order: offline first, then engines; scale)."""
    good = [t for t in tiles if t.get("w", 0) > 0 and t.get("h", 0) > 0]
    if not good or width <= 2 * pad or height <= 2 * pad:
        return [], 1.0
    x0 = min(t["x"] for t in good)
    y0 = min(t["y"] for t in good)
    x1 = max(t["x"] + t["w"] for t in good)
    y1 = max(t["y"] + t["h"] for t in good)
    bw, bh = x1 - x0, y1 - y0
    scale = min((width - 2 * pad) / bw, (height - 2 * pad) / bh)
    ox = (width - bw * scale) / 2
    oy = (height - bh * scale) / 2
    ordered = ([t for t in good if t.get("kind") == "offline"]
               + [t for t in good if t.get("kind") != "offline"])
    rects = [Rect(t["id"], ox + (t["x"] - x0) * scale, oy + (t["y"] - y0) * scale,
                  t["w"] * scale, t["h"] * scale, t.get("kind", "engine")) for t in ordered]
    return rects, scale


def hit_test(rects, px, py):
    for r in reversed(rects):
        if r.rx <= px < r.rx + r.rw and r.ry <= py < r.ry + r.rh:
            return r.id
    return None
