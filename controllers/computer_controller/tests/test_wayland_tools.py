# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0
"""Exercise process handling with a synthetic command, never a real display."""

import sys
import time
import unittest
from unittest.mock import patch

from computer_controller.platforms.linux.wayland_tools import ToolError, run_tool


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux Wayland subprocess pipes")
class WaylandToolTests(unittest.TestCase):
    def invoke(self, script, **kwargs):
        return run_tool((sys.executable, "-c", script), time.monotonic_ns() + 2_000_000_000, **kwargs)

    def test_binary_output_and_session_environment(self):
        result = self.invoke(
            "import os; print(os.environ['WAYLAND_DISPLAY'], os.getenv('NOCA_SERVICE_AUTH_TOKEN_FILE'))",
            env={"WAYLAND_DISPLAY": "wayland-test", "NOCA_SERVICE_AUTH_TOKEN_FILE": "private"},
        )
        self.assertEqual(result, b"wayland-test None\n")
        self.assertEqual(self.invoke("print('abc')", limit=4), b"abc\n")
        with self.assertRaises(ToolError):
            self.invoke("print('abc')", limit=3)

    def test_pipe_input_and_discard_diagnostics(self):
        self.assertEqual(self.invoke(
            "import sys; assert sys.stdin.buffer.read()==b'-k foo'; print('private')",
            stdin=b"-k foo",
        ), b"")
        with self.assertRaises(ToolError) as failure:
            self.invoke("import sys; sys.exit('private')")
        self.assertNotIn("private", str(failure.exception))

    def test_deadline_before_and_after_launch(self):
        with patch("subprocess.Popen") as popen, self.assertRaises(ToolError):
            run_tool(("unused",), 1)
        popen.assert_not_called()
        for data in (None, b"x" * 500_000):
            with self.subTest(stdin=data is not None), self.assertRaises(ToolError):
                run_tool((sys.executable, "-c", "import time; time.sleep(10)"),
                         time.monotonic_ns() + 100_000_000, stdin=data)
