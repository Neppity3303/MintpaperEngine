"""README pane: async bounded read, minimal Markdown as plain text."""

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gio, GLib, Gtk, Pango

from engine.markdown_lite import B, CODE, I, parse

CAP = 256 * 1024


class ReadmePane(Gtk.ScrolledWindow):
    def __init__(self, log=None):
        super().__init__()
        self._log = log
        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.view = Gtk.TextView(editable=False, cursor_visible=False,
                                 wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.view.set_left_margin(10)
        self.view.set_right_margin(10)
        self.view.set_top_margin(8)
        self.view.set_bottom_margin(8)
        self.add(self.view)
        buf = self.buf = self.view.get_buffer()
        buf.create_tag("h1", weight=Pango.Weight.BOLD, scale=1.5, pixels_below_lines=6)
        buf.create_tag("h2", weight=Pango.Weight.BOLD, scale=1.25, pixels_below_lines=4)
        buf.create_tag("h3", weight=Pango.Weight.BOLD, scale=1.1, pixels_below_lines=2)
        buf.create_tag("bold", weight=Pango.Weight.BOLD)
        buf.create_tag("italic", style=Pango.Style.ITALIC)
        buf.create_tag("code", family="monospace")
        buf.create_tag("codeblock", family="monospace", left_margin=24, paragraph_background="#80808022")
        buf.create_tag("li", left_margin=24)
        buf.create_tag("dim", style=Pango.Style.ITALIC, foreground="#888888")
        self._gen = 0
        self._cancel = None

    def _message(self, text):
        self.buf.set_text("")
        self.buf.insert_with_tags_by_name(self.buf.get_end_iter(), text, "dim")

    def show(self, preset):
        self._gen += 1
        gen = self._gen
        if self._cancel is not None:
            self._cancel.cancel()
            self._cancel = None
        if preset is None:
            self._message("")
            return
        if not preset.readme:
            self._message("No README for this preset.")
            return
        self._message("Loading…")
        self._cancel = cancel = Gio.Cancellable()
        f = Gio.File.new_for_path(preset.readme)

        chunks = []

        def read_done(stream, res):
            try:
                chunk = stream.read_bytes_finish(res).get_data()
            except GLib.Error as e:
                stream.close_async(GLib.PRIORITY_DEFAULT, None, None, None)
                return fail(e.message)
            got = sum(len(c) for c in chunks) + len(chunk)
            if chunk and got <= CAP and gen == self._gen:
                chunks.append(chunk)          # short read: keep going
                stream.read_bytes_async(CAP + 1 - got, GLib.PRIORITY_DEFAULT, cancel, read_done)
                return
            chunks.append(chunk)
            stream.close_async(GLib.PRIORITY_DEFAULT, None, None, None)
            if gen != self._gen:
                return
            data = b"".join(bytes(c) for c in chunks)
            truncated = len(data) > CAP
            text = bytes(data[:CAP]).decode("utf-8", errors="replace")
            self._render(text, truncated)
            if self._log:
                self._log(f"README ok id={preset.id} bytes={len(data[:CAP])} "
                          f"truncated={int(truncated)}")

        def opened(src, res):
            try:
                stream = src.read_finish(res)
            except GLib.Error as e:
                return fail(e.message)
            if gen != self._gen:
                stream.close_async(GLib.PRIORITY_DEFAULT, None, None, None)
                return
            stream.read_bytes_async(CAP + 1, GLib.PRIORITY_DEFAULT, cancel, read_done)

        def fail(msg):
            if gen == self._gen and not cancel.is_cancelled():
                self._message(f"Couldn't read README: {msg}")

        f.read_async(GLib.PRIORITY_DEFAULT, cancel, opened)

    def _render(self, text, truncated):
        buf = self.buf
        buf.set_text("")
        blocks = parse(text)
        for blk in blocks:
            end = buf.get_end_iter()
            base = []
            if blk.kind == "heading":
                base = [f"h{blk.level}"]
            elif blk.kind == "code":
                base = ["codeblock"]
            elif blk.kind == "li":
                base = ["li"]
                buf.insert_with_tags_by_name(end, "  " * blk.level + blk.marker + " ", "li")
            for text_, style in blk.spans:
                tags = list(base)
                if B in style:
                    tags.append("bold")
                if I in style:
                    tags.append("italic")
                if CODE in style and blk.kind != "code":
                    tags.append("code")
                end = buf.get_end_iter()
                if tags:
                    buf.insert_with_tags_by_name(end, text_, *tags)
                else:
                    buf.insert(end, text_)
            buf.insert(buf.get_end_iter(), "\n" if blk.kind == "li" else "\n\n")
        if truncated:
            buf.insert_with_tags_by_name(buf.get_end_iter(), "(README truncated at 256 KiB)", "dim")
        self.get_vadjustment().set_value(0)
