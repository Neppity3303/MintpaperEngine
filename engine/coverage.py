"""Pure occlusion math (stdlib only, unit-testable without a display).

Rects are integer, half-open tuples (x0, y0, x1, y1) in *physical* pixels,
which is what libwnck reports. GDK monitor rects are logical, so callers
convert them with scale_rect() first.
"""


def from_xywh(x, y, w, h):
    return (x, y, x + w, y + h)


def area(r):
    return (r[2] - r[0]) * (r[3] - r[1])


def clip(r, bounds):
    """Intersection of r and bounds, or None if empty or r is degenerate."""
    x0 = max(r[0], bounds[0])
    y0 = max(r[1], bounds[1])
    x1 = min(r[2], bounds[2])
    y1 = min(r[3], bounds[3])
    if x1 <= x0 or y1 <= y0:
        return None
    return (x0, y0, x1, y1)


def scale_rect(r, s):
    """Logical (GDK) rect -> physical pixels."""
    return (r[0] * s, r[1] * s, r[2] * s, r[3] * s)


def union_area(rects):
    """Exact area of the union of rects, via x coordinate compression.

    For each vertical slab between consecutive x edges, merge the y-intervals
    of the rects spanning that slab. O(n^2 log n), trivial for n ~ 30.
    """
    rects = [r for r in rects if r and r[2] > r[0] and r[3] > r[1]]
    if not rects:
        return 0
    xs = sorted({r[0] for r in rects} | {r[2] for r in rects})
    total = 0
    for xa, xb in zip(xs, xs[1:]):
        spans = sorted((r[1], r[3]) for r in rects if r[0] <= xa and r[2] >= xb)
        if not spans:
            continue
        merged = 0
        cur_start, cur_end = spans[0]
        for y0, y1 in spans[1:]:
            if y0 > cur_end:
                merged += cur_end - cur_start
                cur_start, cur_end = y0, y1
            elif y1 > cur_end:
                cur_end = y1
        merged += cur_end - cur_start
        total += (xb - xa) * merged
    return total


def covered_area(bounds, wins, docks=()):
    """Return (covered, usable) within bounds (the monitor's work area).

    Dock rects inside the bounds are not usable area and never count as
    covered: covered = |W u D| - |D|, usable = |bounds| - |D|. On Cinnamon the
    panel is not an X window, so the work area already excludes it and docks
    is normally empty; dock subtraction covers WMs with real dock windows.
    """
    d = [c for c in (clip(r, bounds) for r in docks) if c]
    w = [c for c in (clip(r, bounds) for r in wins) if c]
    dock_area = union_area(d)
    return union_area(w + d) - dock_area, area(bounds) - dock_area


def evaluate(covered, usable):
    """(mute, pause): mute when coverage > 1%, pause when coverage >= 99%.
    Integer comparisons, so the thresholds are exact."""
    if usable <= 0:
        return False, False
    return covered * 100 > usable, covered * 100 >= usable * 99


def coverage(bounds, wins, docks=()):
    """Covered fraction of the usable area, for logging."""
    covered, usable = covered_area(bounds, wins, docks)
    return covered / usable if usable > 0 else 0.0


def index_map_valid(target_rects, live_rects):
    """True when every GDK index that has an engine still exists with the
    same logical (x, y, w, h). Monitors without an engine are ignored. This
    validates the startup index -> connector map; it is never used to
    re-derive identity from geometry."""
    return all(live_rects.get(i) == r for i, r in target_rects.items())
