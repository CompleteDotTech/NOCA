# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0
"""Opt in only under xvfb-run and dbus-run-session, never on a live desktop."""

import concurrent.futures
from contextlib import redirect_stdout
import io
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

    def test_prompt_and_tray_complete_one_saved_task(self):
        import noca_tasks
        from test_tasks import waiting

        self.notes.reset_mock()
        results = [
            waiting("saved"),
            {"id": "req1", "status": "answered", "response": {"decision": "approve"}},
            waiting("saved", "req2", question=True),
            {"id": "req2", "status": "answered", "response": {"answer": "option B"}},
            {"task_id": "saved", "status": "succeeded"},
        ]
        reader, writer = os.pipe()
        with concurrent.futures.ThreadPoolExecutor(1) as worker, os.fdopen(reader) as terminal, \
                patch.object(noca_tasks.sys, "stdin", terminal), redirect_stdout(io.StringIO()), \
                patch.object(noca_tasks, "invoke", side_effect=results) as cli, os.fdopen(writer, "w"):
            future = worker.submit(noca_tasks.task_prompt, None, "/resume saved")
            self.wait(lambda: self.notes.return_value.show.call_count == 1)
            self.assertEqual(self.app.icon.get_icon(), "noca-desktop-pending")
            self.notes.return_value.add_action.call_args.args[2]()
            self.assertEqual(cli.call_count, 1)
            next(iter(self.app.dialogs.values())).response(self.code.ACCEPT)
            self.wait(lambda: self.notes.return_value.show.call_count == 2)
            next(iter(self.app.pending.values()))[1].activate()
            dialog = next(iter(self.app.dialogs.values()))
            entry = next(w for w in dialog.get_content_area() if isinstance(w, self.ui.Gtk.Entry))
            entry.set_text("option B")
            dialog.response(self.code.ACCEPT)
            self.assertEqual(future.result(timeout=2), "succeeded")
            self.assertEqual([c.args[2] for c in cli.call_args_list], ["result", "respond", "resume", "respond", "resume"])
            self.assertEqual(cli.call_args_list[1].args[-2:], ("req1", "--decision=approve"))
            self.assertEqual(cli.call_args_list[3].args[-2:], ("req2", "--answer=option B"))
            self.assertFalse(self.app.pending)
            self.assertEqual(self.app.icon.get_icon(), "noca-desktop")
