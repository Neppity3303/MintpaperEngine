"""Developer tool: capture poster.jpg for webview presets.

usage: venv/bin/python3 tools/make_posters.py presets/<name> [...] [--wait 3] [--js SCRIPT]

circle: --js "updateMouse(760,330)"

Opens each preset in an onscreen 1280x720 WebKit window, snapshots it after
--wait seconds and saves a 640x360 JPEG as <preset>/poster.jpg. Not used by
the app at runtime. Check the images by eye before committing them.
"""
import argparse
import sys
from pathlib import Path

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, WebKit2

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine import presets as P  # noqa: E402
from engine.thumbnail_gen import opaque  # noqa: E402


def capture(preset_dir: Path, wait: float, done, js=None):
    notes = []
    p = P.load_dir("tool:" + preset_dir.name, str(preset_dir.resolve()), "bundled",
                   preset_dir.name, notes)
    if p is None or p.type != "webview":
        print(f"skip {preset_dir}: not a webview preset {notes}")
        return done()
    win = Gtk.Window(title=f"poster: {p.name}")
    win.resize(1280, 720)
    wv = WebKit2.WebView()
    wv.get_settings().set_allow_file_access_from_file_urls(True)
    win.add(wv)
    win.show_all()
    wv.load_uri(Path(p.entry).as_uri())

    def got(w, res):
        surf = w.get_snapshot_finish(res)
        pb = Gdk.pixbuf_get_from_surface(surf, 0, 0, surf.get_width(), surf.get_height())
        px = pb.get_pixels()
        colours = len({px[i:i + 3] for i in range(0, len(px) - 3, 3 * 101)})
        out = preset_dir / "poster.jpg"
        opaque(pb.scale_simple(640, 360, GdkPixbuf.InterpType.BILINEAR)).savev(
            str(out), "jpeg", ["quality"], ["85"])
        warn = "  WARNING: looks blank" if colours < 4 else ""
        print(f"{out}: {out.stat().st_size} bytes, {colours} sampled colours{warn}")
        win.destroy()
        done()

    if js:
        # e.g. a fake pointer for presets that only draw around the mouse
        GLib.timeout_add(int(wait * 500), lambda: wv.evaluate_javascript(js, -1, None, None, None, None, None) and False)
    GLib.timeout_add(int(wait * 1000), lambda: wv.get_snapshot(
        WebKit2.SnapshotRegion.VISIBLE, WebKit2.SnapshotOptions.NONE, None, got) and False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--wait", type=float, default=3.0)
    ap.add_argument("--js", help="script to run halfway through the wait")
    a = ap.parse_args()
    todo = [Path(d) for d in a.dirs]

    def next_one():
        if not todo:
            Gtk.main_quit()
            return
        capture(todo.pop(0), a.wait, next_one, a.js)
    GLib.idle_add(lambda: next_one() and False)
    Gtk.main()


if __name__ == "__main__":
    main()
