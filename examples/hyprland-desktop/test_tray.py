# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0
"""Opt in only under xvfb-run and dbus-run-session, never on a live desktop."""

import os
import select
import tempfile
import time
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(os.getenv("NOCA_TEST_PRIVATE_DISPLAY") == "1", "requires a private Xvfb session")
class TrayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.getenv("WAYLAND_DISPLAY") or not (os.getenv("DISPLAY") and os.getenv("DBUS_SESSION_BUS_ADDRESS")):
            raise RuntimeError("Run under Xvfb and a private session bus with WAYLAND_DISPLAY unset")
        runtime = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, XDG_RUNTIME_DIR=runtime, GDK_BACKEND="x11"))
        import tray
        cls.ui = tray
        cls.code = tray.Gtk.ResponseType
        cls.notes = cls.enterClassContext(patch.object(tray, "Notify")).Notification.new
        cls.app = tray.Tray(Mock())
        cls.addClassCleanup(cls.app.server.close)

    def wait(self, condition):
        context = self.ui.GLib.MainContext.default()
        deadline = time.monotonic() + 2
        while not condition():
            if time.monotonic() > deadline:
                self.fail("Tray event timed out")
            if not context.iteration(False):
                time.sleep(0.001)

    def test_permissions_require_confirmation(self):
        self.assertEqual(self.app.take_mode(), "ask")
        for mode in ("once", "session"):
            self.app.modes[mode].activate()
            self.app.confirmation.response(self.code.CANCEL)
            self.assertEqual(self.app.take_mode(), "ask")
            self.app.modes[mode].activate()
            self.app.confirmation.response(self.code.ACCEPT)
            self.assertEqual(self.app.take_mode(), mode)
            self.assertEqual(self.app.take_mode(), "ask" if mode == "once" else "session")
            self.app.modes["ask"].activate()
            self.assertEqual(self.app.take_mode(), "ask")

    def open_request(self, **changes):
        request = dict(task="private-task", question="private question", details="private arguments",
                       approval=True, expires=None, refresh=False)
        request.update(changes)
        self.notes.reset_mock()
        sock = self.enterContext(self.ui.noca_ipc.open_review(request))
        self.wait(lambda: self.notes.return_value.show.called)
        self.assertNotIn("private", str(self.notes.call_args))
        action, label, click, _ = self.notes.return_value.add_action.call_args.args
        self.assertEqual((action, label), ("default", "Review"))
        click()
        self.assertFalse(select.select([sock], [], [], 0)[0])
        return sock, click, next(iter(self.app.dialogs.values()))

    def test_withdrawn_notification_cannot_reopen(self):
        sock, click, _ = self.open_request()
        sock.close()
        self.wait(lambda: not self.app.pending)
        self.notes.return_value.close.assert_called_once()
        click()
        self.assertFalse(self.app.dialogs)

    def test_expiry_between_review_and_approval(self):
        with patch.object(self.ui.time, "time", return_value=99) as now:
            sock, _, dialog = self.open_request(expires=100, refresh=True)
            now.return_value = 101
            dialog.response(self.code.ACCEPT)
            self.assertFalse(select.select([sock], [], [], 0)[0])
            self.assertFalse(dialog.get_widget_for_response(self.code.ACCEPT).get_sensitive())
            dialog.response(self.code.APPLY)
            self.assertEqual(self.ui.noca_ipc.receive(sock), {"decision": "refresh"})
            self.assertFalse(self.app.pending)

    def test_cancel_only_closes_dialog(self):
        sock, click, dialog = self.open_request()
        dialog.response(self.code.CANCEL)
        self.assertFalse(select.select([sock], [], [], 0)[0])
        click()
        next(iter(self.app.dialogs.values())).response(self.code.REJECT)
        self.assertEqual(self.ui.noca_ipc.receive(sock), {"decision": "deny"})
        self.assertFalse(self.app.dialogs)
