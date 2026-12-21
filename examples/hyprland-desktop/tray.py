#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0
"""Optional status notifier and request reviewer for the NOCA desktop prompt."""

import argparse
import math
from pathlib import Path
import signal
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
gi.require_version("Notify", "0.7")
from gi.repository import AyatanaAppIndicator3 as Indicator, Gio, GLib, Gtk, Notify

import noca_ipc


ICON = "noca-desktop"
MODES = {
    "ask": "Ask before changes",
    "once": "Auto-approve next task",
    "session": "YOLO for this tray session",
}


def menu_item(label, callback):
    item = Gtk.MenuItem(label=label)
    item.connect("activate", lambda _: callback())
    return item


class Tray:
    def __init__(self, desktop):
        self.mode = "ask"
        self.confirmation = None
        self.pending = {}
        self.dialogs = {}
        self.menu = Gtk.Menu()
        self.menu.append(menu_item("Open NOCA", lambda: desktop.launch([], None)))
        self.menu.append(Gtk.SeparatorMenuItem())
        self.modes = {}
        for mode in MODES:
            item = menu_item("", lambda m=mode: self.select(m))
            self.modes[mode] = item
            self.menu.append(item)
        self.menu.append(Gtk.SeparatorMenuItem())
        self.menu.append(menu_item("Quit NOCA tray", Gtk.main_quit))
        self.menu.show_all()
        self.icon = Indicator.Indicator.new(ICON, ICON, Indicator.IndicatorCategory.APPLICATION_STATUS)
        self.icon.set_menu(self.menu)
        self.icon.set_status(Indicator.IndicatorStatus.ACTIVE)
        self.update()
        self.server = noca_ipc.Server(self.take_mode, self.on_open, self.on_close)

    def update(self):
        for mode, item in self.modes.items():
            item.set_label(("✓  " if mode == self.mode else "") + MODES[mode])
        suffix = "" if self.mode == "ask" else "-auto"
        title = "NOCA · " + MODES[self.mode]
        if self.pending:
            suffix = "-pending"
            title += f" · {len(self.pending)} waiting"
        self.icon.set_title(title)
        self.icon.set_icon_full(ICON + suffix, title)

    def take_mode(self):
        mode = self.mode
        if mode == "once":
            self.mode = "ask"
            self.update()
        return mode

    def select(self, mode):
        if self.confirmation:
            self.confirmation.destroy()
        if mode == "ask":
            self.mode = mode
            self.update()
            return
        dialog = Gtk.MessageDialog(title="NOCA permissions", text=MODES[mode] + "?",
                                   message_type=Gtk.MessageType.WARNING)
        scope = ("the next new task" if mode == "once" else
                 "every new task until you change this setting or quit the tray")
        dialog.format_secondary_text(
            f"Pre-approve all available tools for {scope}. NOCA can click, type and make changes "
            "without asking.\n\nEach task keeps its permission on normal resume. Changing this "
            "setting affects new tasks only. NOCA’s recovery and overwrite safeguards still apply.")
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        arm = dialog.add_button("Pre-approve all tools", Gtk.ResponseType.ACCEPT)
        arm.get_style_context().add_class("destructive-action")
        dialog.set_default_response(Gtk.ResponseType.CANCEL)

        def respond(window, response):
            if window is self.confirmation and response == Gtk.ResponseType.ACCEPT:
                self.mode = mode
                self.update()
            window.destroy()

        self.confirmation = dialog
        dialog.connect("destroy", lambda _: setattr(self, "confirmation", None))
        dialog.connect("response", respond)
        dialog.show_all()
        dialog.present()

    def on_open(self, key, request):
        kind = "Approval" if request["approval"] else "Answer"
        item = menu_item(f"Review · {request['task']}", lambda: self.review(key))
        self.menu.insert(item, 1)
        item.show()
        # Keep task contents out of notification banners and history.
        note = Notify.Notification.new(f"NOCA · {kind} needed",
                                       "Review the pending request in the NOCA menu.", ICON + "-pending")
        self.pending[key] = (request, item, note)
        self.update()
        # Mako invokes the default action on a click. Notification history can
        # also expose the label as a button. Only the dialog can send a reply.
        note.add_action("default", "Review", lambda *_: self.review(key), None)
        try:
            note.show()
        except GLib.Error:
            pass  # Reviewing in the menu still works without a notification daemon.

    def on_close(self, key):
        _, item, note = self.pending.pop(key)
        item.destroy()
        if key in self.dialogs:
            self.dialogs[key].destroy()
        note.clear_actions()
        try:
            note.close()
        except GLib.Error:
            pass
        self.update()

    def review(self, key):
        if key not in self.pending:
            return
        if key in self.dialogs:
            self.dialogs[key].present()
            return
        request = self.pending[key][0]
        dialog = Gtk.Dialog(title="NOCA · Review request")
        self.dialogs[key] = dialog
        dialog.connect("destroy", lambda _: self.dialogs.pop(key, None))
        box = dialog.get_content_area()
        box.set_border_width(16)
        box.set_spacing(12)
        box.add(Gtk.Label(label="Task  " + request["task"], xalign=0, wrap=True))
        view = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                           left_margin=12, right_margin=12, top_margin=12, bottom_margin=12)
        view.get_buffer().set_text(request["question"] + "\n\n" + request["details"])
        scroll = Gtk.ScrolledWindow(min_content_width=480, min_content_height=180)
        scroll.add(view)
        box.pack_start(scroll, True, True, 0)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        if request["approval"]:
            self.approval_buttons(key, dialog, request)
        else:
            entry = Gtk.Entry(placeholder_text="Your answer")
            box.add(entry)
            send = dialog.add_button("Send answer", Gtk.ResponseType.ACCEPT)
            send.set_sensitive(False)
            entry.connect("changed", lambda e: send.set_sensitive(bool(e.get_text().strip())))
            dialog.connect("response", lambda d, code: self.answer(key, d, code, entry))
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        dialog.show_all()
        dialog.present()

    def answer(self, key, dialog, response, entry):
        answer = entry.get_text().strip()
        if response == Gtk.ResponseType.ACCEPT and answer and self.dialogs.get(key) is dialog:
            self.server.reply(key, {"answer": answer})
        else:
            dialog.destroy()

    def approval_buttons(self, key, dialog, request):
        status = Gtk.Label(xalign=0)
        dialog.get_content_area().add(status)
        dialog.add_button("Deny", Gtk.ResponseType.REJECT)
        approve = dialog.add_button("Approve", Gtk.ResponseType.ACCEPT)
        refresh = dialog.add_button("Refresh", Gtk.ResponseType.APPLY)
        refresh.set_no_show_all(True)
        expires = request["expires"]

        def update():
            if self.dialogs.get(key) is not dialog:
                return GLib.SOURCE_REMOVE
            remaining = expires - time.time()
            approve.set_sensitive(remaining > 0)
            refresh.set_visible(remaining <= 0 and request["refresh"])
            if remaining <= 0:
                status.set_text("Screenshot expired. Refresh to request a new action."
                                if request["refresh"] else "Screenshot expired.")
            else:
                status.set_text(f"Screenshot expires in {math.ceil(remaining)} seconds.")
            return GLib.SOURCE_CONTINUE

        if expires is not None:
            update()
            GLib.timeout_add(1000, update)

        def respond(window, code):
            if self.dialogs.get(key) is not window:
                return
            expired = expires is not None and time.time() >= expires
            if code == Gtk.ResponseType.ACCEPT and not expired:
                self.server.reply(key, {"decision": "approve"})
            elif code == Gtk.ResponseType.REJECT:
                self.server.reply(key, {"decision": "deny"})
            elif code == Gtk.ResponseType.APPLY and expired and request["refresh"]:
                self.server.reply(key, {"decision": "refresh"})
            elif code == Gtk.ResponseType.ACCEPT and expired:
                update()
            else:
                window.destroy()

        dialog.connect("response", respond)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desktop", required=True, type=Path)
    args = parser.parse_args()
    desktop = Gio.DesktopAppInfo.new_from_filename(str(args.desktop.resolve()))
    if not desktop:
        parser.error("Expected a valid NOCA desktop entry")
    if not Gtk.init_check()[0]:
        parser.error("NOCA tray needs access to your desktop session")
    Gtk.Window.set_default_icon_name(ICON)
    Notify.init("NOCA")
    tray = Tray(desktop)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, Gtk.main_quit)
    try:
        Gtk.main()
    finally:
        tray.server.close()
        Notify.uninit()


if __name__ == "__main__":
    main()
