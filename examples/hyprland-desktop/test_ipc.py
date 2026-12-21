# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

import concurrent.futures
import os
from pathlib import Path
import select
import socket
import tempfile
import time
import unittest
from unittest.mock import patch

import noca_ipc as ipc


REQUEST = dict(task="desktop-1", question="Approve?", details="Click", approval=True,
               expires=None, refresh=False)


class TrayIPC(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=tmp.name))
        self.opened = {}
        self.closed = []
        self.mode = "once"

    def start(self):
        def take():
            current = self.mode
            if current == "once":
                self.mode = "ask"
            return current

        self.server = ipc.Server(take, self.opened.__setitem__, self.closed.append)
        self.addCleanup(self.server.close)

    def wait(self, condition):
        context = self.server.glib.MainContext.default()
        deadline = time.monotonic() + 2
        while not condition():
            if time.monotonic() > deadline:
                self.fail("Tray event timed out")
            if not context.iteration(False):
                time.sleep(0.001)

    def test_no_tray_or_untrusted_runtime(self):
        with patch.object(ipc.socket, "socket", side_effect=OSError):
            self.assertEqual(ipc.take_mode(), "ask")
        self.assertEqual(ipc.take_mode(), "ask")
        self.assertIsNone(ipc.open_review(REQUEST))
        self.runtime.chmod(0o755)
        with self.assertRaises(OSError):
            self.start()
        self.assertFalse((self.runtime / "noca-desktop").exists())
        self.runtime.chmod(0o700)
        (self.runtime / "noca-desktop").symlink_to(self.runtime)
        with self.assertRaises(OSError):
            self.start()

    def test_take_once_is_atomic_and_cannot_be_armed_by_a_client(self):
        self.start()
        with ipc._connect({"op": "take", "mode": "session"}) as bad:
            self.wait(lambda: select.select([bad], [], [], 0)[0])
            self.assertIsNone(ipc.receive(bad))
        with concurrent.futures.ThreadPoolExecutor(2) as workers:
            pending = [workers.submit(ipc.take_mode) for _ in range(2)]
            self.wait(lambda: all(f.done() for f in pending))
            self.assertCountEqual([f.result() for f in pending], ["once", "ask"])
            self.mode = "session"
            future = workers.submit(ipc.take_mode)
            self.wait(future.done)
            self.assertEqual(future.result(), "session")

    def test_reply_is_bound_to_one_live_socket(self):
        self.start()
        with ipc.open_review(REQUEST) as first:
            self.wait(lambda: len(self.opened) == 1)
            old = next(iter(self.opened))
            self.assertEqual(self.opened[old], REQUEST)
        self.wait(lambda: self.closed == [old])
        with ipc.open_review(REQUEST) as second:
            self.wait(lambda: len(self.opened) == 2)
            key = max(self.opened)
            self.assertNotEqual(old, key)
            self.server.reply(old, {"decision": "approve"})
            self.assertFalse(select.select([second], [], [], 0)[0])
            self.server.reply(key, {"decision": "deny"})
            self.assertEqual(ipc.receive(second), {"decision": "deny"})
            self.assertIsNone(ipc.receive(second))
        self.assertEqual(self.closed, [old, key])
        self.assertFalse(self.server.clients)

    def test_unavailable_review_falls_back_to_terminal(self):
        self.start()
        self.assertIsNone(ipc.open_review(dict(REQUEST, details="X" * 65536)))
        with ipc.open_review(dict(REQUEST, approval="yes")) as bad:
            self.wait(lambda: select.select([bad], [], [], 0)[0])
            self.assertIsNone(ipc.receive(bad))
        self.assertFalse(self.opened)
        with ipc.open_review(REQUEST) as pending:
            self.wait(lambda: len(self.opened) == 1)
            self.server.close()
            self.assertIsNone(ipc.receive(pending))
        self.assertEqual(len(self.closed), 1)
        self.assertEqual(ipc.take_mode(), "ask")

    def test_singleton_and_stale_cleanup(self):
        path = Path(ipc._path(create=True))
        path.write_text("keep")
        with self.assertRaises(OSError):
            self.start()
        self.assertEqual(path.read_text(), "keep")
        path.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as stale:
            stale.bind(str(path))
        self.start()
        with self.assertRaises(BlockingIOError):
            ipc.Server(None, None, None)
        self.assertTrue(path.is_socket())
        self.server.close()
        self.assertFalse(path.exists())
