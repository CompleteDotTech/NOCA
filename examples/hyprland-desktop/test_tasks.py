# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0
"""Exercise the standalone CLI contract without an agent, display or user data."""
from contextlib import redirect_stdout
import io
import json
import socket
import subprocess
import unittest
from unittest.mock import patch

import noca_tasks as tasks


def waiting(task, request="req1", *, question=False, expires="2099-01-02T00:00:00Z"):
    state = {"header": {"state_id": "s1", "expires_at": expires}, "geometry": {"display_id": "DP-2"}}
    click = {"action": "click", "target": {"point": {"space": "capture_px", "x": 51, "y": 12}}}
    call = {"tool": "computer_action", "args": {"state_id": "s1", "actions": [click]}}
    payload = {"question": "Which one?" if question else "Review", "request_id": request,
               "approvals": [] if question else [call]}
    return {"task_id": task, "status": "awaiting_input",
            "steps": [{"observations": [{"result": {"data": {"state": state}}}]}],
            "requests": [{"kind": "input", "id": request, "status": "pending", "payload": payload}]}


class TestTasks(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.replies = []
        self.output = io.StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(patch.object(tasks.subprocess, "run", side_effect=self.invoke))
        self.mode = self.enterContext(patch.object(tasks.noca_ipc, "take_mode", return_value="ask"))
        self.review = self.enterContext(patch.object(tasks.noca_ipc, "open_review", return_value=None))
        self.stdin = self.enterContext(patch.object(tasks.sys, "stdin", io.StringIO()))

    def invoke(self, argv, **kwargs):
        self.calls.append(argv)
        task = argv[argv.index("--task-id") + 1]
        data = self.replies.pop(0)(task)
        response = {"command": argv[1], "task_id": task, "ok": True, "data": data}
        return subprocess.CompletedProcess(argv, 0, json.dumps(response))

    @staticmethod
    def done(task):
        return {"task_id": task, "status": "succeeded", "final": {"conclusion": "Done."}}

    def ask(self, line="Open the browser"):
        return tasks.task_prompt(lambda action: ["standalone", action], line)

    def test_one_decision_then_clarification_same_task(self):
        self.replies = [
            waiting, lambda _: {"id": "req1", "status": "answered", "response": {"decision": "approve"}},
            lambda t: waiting(t, "req2", question=True),
            lambda _: {"id": "req2", "status": "answered", "response": {"answer": "--option"}},
            self.done,
        ]
        with patch.object(tasks.sys, "stdin", io.StringIO("yes\napprove\n--option\n")):
            self.assertEqual(self.ask(), "Done.")
        self.assertEqual([c[1] for c in self.calls], ["run", "respond", "resume", "respond", "resume"])
        self.assertEqual(self.calls[1][-2:], ["req1", "--decision=approve"])
        self.assertEqual(self.calls[3][-2:], ["req2", "--answer=--option"])
        self.assertEqual(len({c[3] for c in self.calls}), 1)
        self.assertIn("DP-2", self.output.getvalue())
        self.assertIn("Click at (51, 12)", self.output.getvalue())
        self.assertNotIn("--approve-tools", self.calls[0])

    def test_only_new_tasks_can_consume_permission(self):
        for mode in ("once", "session"):
            self.replies = [self.done]
            self.mode.return_value = mode
            self.ask()
            self.assertIn("--approve-tools", self.calls[-1])
        self.replies = [waiting]
        self.assertIn("/resume saved", self.ask("/resume saved"))
        self.assertEqual(self.mode.call_count, 2)
        self.assertEqual(self.calls[-1], ["standalone", "result", "--task-id", "saved"])

    def test_expired_requires_explicit_replan(self):
        self.replies = [lambda t: waiting(t, expires="2000-01-02T00:00:00Z"),
                        lambda _: {"kind": "replan", "status": "pending"}, self.done]
        with patch.object(tasks.sys, "stdin", io.StringIO("approve\nrefresh\n")):
            self.assertEqual(self.ask("/resume old"), "Done.")
        self.assertEqual([c[1] for c in self.calls], ["result", "replan", "resume"])
        self.assertIn("expired", self.output.getvalue())

    def test_expiration_during_review(self):
        self.replies = [waiting]
        with patch.object(tasks, "read_response", side_effect=["approve", "later"]), \
                patch.object(tasks, "expired", side_effect=[False, True, True]):
            self.assertIn("left waiting", self.ask())
        self.assertEqual(len(self.calls), 1)

    def test_invalid_receipt_stops_before_resume(self):
        self.replies = [waiting, lambda _: {"id": "another", "status": "answered", "response": {"decision": "deny"}}]
        with patch.object(tasks.sys, "stdin", io.StringIO("deny\n")), self.assertRaises(ValueError):
            self.ask()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1][-1], "--decision=deny")

    def test_tray_denial_preserves_mandatory_review(self):
        self.mode.return_value = "session"
        self.replies = [waiting, lambda _: {"id": "req1", "status": "answered", "response": {"decision": "deny"}},
                        self.done]
        reader, writer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with reader, writer, patch.object(tasks.select, "select", return_value=([reader], [], [])):
            self.review.return_value = reader
            writer.send(b'{"decision":"deny"}')
            self.assertEqual(self.ask(), "Done.")
        self.assertIn("--approve-tools", self.calls[0])
        self.assertEqual(self.calls[1][-1], "--decision=deny")
        self.assertNotIn("--approve-tools", self.calls[2])
        self.assertEqual(reader.fileno(), -1)

    def test_wrong_task_or_request_not_submitted(self):
        self.replies = [lambda _: waiting("other")]
        with self.assertRaises(ValueError):
            self.ask("/resume saved")
        broken = waiting("saved")
        broken["requests"][0]["payload"]["request_id"] = "forged"
        self.replies = [lambda _: broken]
        with self.assertRaises(ValueError):
            self.ask("/resume saved")
        self.assertEqual(self.review.call_count, 0)

    def test_bare_decisions_never_start_tasks(self):
        for line in ("approve", "deny", "/resume", "/resume --help", "/resume bogus id"):
            self.ask(line)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
