"""Editor: version, "Start at login", and the questions a fresh package
install asks once. File work runs on a worker thread."""

import sys
import threading

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import GLib, Gtk

from engine import autostart
from engine.version import INSTALL_KIND, VERSION

KINDS = {"deb": "installed package", "git": "git copy", "other": "folder copy"}


class GeneralPanel(Gtk.Box):
    """The Advanced tab section. ``notice`` is the question bar; the editor
    puts it at the top of the window."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=6)
        self._closed = False
        self._setting = False
        self._question = None
        self._run_id = 0                 # only the newest run may update the panel
        self._lock = threading.Lock()    # one file change at a time

        self.pack_start(Gtk.Label(label=f"Mintpaper {VERSION} ({KINDS[INSTALL_KIND]})", xalign=0),
                        False, False, 0)
        self.login_check = Gtk.CheckButton(label="Start at login", sensitive=False)
        self.login_check.connect("toggled", self._on_toggled)
        self.pack_start(self.login_check, False, False, 0)
        self.error = Gtk.Label(xalign=0)
        self.error.set_line_wrap(True)
        self.error.set_no_show_all(True)
        self.pack_start(self.error, False, False, 0)

        self.notice = Gtk.InfoBar(message_type=Gtk.MessageType.QUESTION)
        self.notice_label = Gtk.Label(xalign=0)
        self.notice_label.set_line_wrap(True)
        self.notice.get_content_area().add(self.notice_label)
        self.no_btn = self.notice.add_button("No", Gtk.ResponseType.NO)
        self.yes_btn = self.notice.add_button("Yes", Gtk.ResponseType.YES)
        self.notice.connect("response", self._on_answer)
        self.notice_label.show()
        self.notice.set_no_show_all(True)

    def refresh(self):
        self._run(None)

    def close(self):
        self._closed = True

    def _run(self, change):
        """Make ``change`` (if any), then read back what is really on disk."""
        self._run_id += 1
        run_id = self._run_id

        def work():
            # Whatever goes wrong, done() has to run or the box stays grey.
            err = status = None
            with self._lock:
                try:
                    if change is not None:
                        change()
                except Exception as e:
                    err = e
                try:
                    status = autostart.status()
                except Exception as e:
                    err = err or e
            GLib.idle_add(done, status, err, priority=GLib.PRIORITY_DEFAULT)

        def done(status, err):
            if not self._closed and run_id == self._run_id:
                self._show(status, err)
            return GLib.SOURCE_REMOVE

        self.login_check.set_sensitive(False)
        threading.Thread(target=work, name="mp-autostart", daemon=True).start()

    def _show(self, status, err):
        if err is not None:
            print(f"Mintpaper: start at login: {err!r}", file=sys.stderr)
            self.error.set_text(f"Couldn't change that: {err}")
        self.error.set_visible(err is not None)
        if status is None:
            self.login_check.set_sensitive(True)
            return
        self._setting = True
        self.login_check.set_active(status.enabled)
        self._setting = False
        self.login_check.set_sensitive(True)

        self._question = None
        if INSTALL_KIND == "deb":
            if status.old:
                self._question = "old"
                self.notice_label.set_text(
                    "You also have shortcuts from an older Mintpaper you set up from a folder. "
                    "They can start the old version instead of this one. Remove them? "
                    "(The old folder itself stays.)")
            elif not status.decided:
                self._question = "login"
                self.notice_label.set_text("Start Mintpaper when you log in?")
        self.notice.set_visible(self._question is not None)

    def _on_toggled(self, btn):
        if not self._setting:
            on = btn.get_active()
            self._run(lambda: autostart.set_enabled(on))

    def _on_answer(self, _bar, resp):
        yes = resp == Gtk.ResponseType.YES
        question, self._question = self._question, None
        self.notice.hide()
        if question == "old":
            self._run(autostart.remove_old if yes else autostart.keep_old)
        elif question == "login":
            self._run(lambda: autostart.set_enabled(yes))
