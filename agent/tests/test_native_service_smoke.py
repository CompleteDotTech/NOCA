# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in browser/terminal smoke checks against exclusively assigned services.

Set NOCA_NATIVE_SERVICES_CONFIG to an agent config. No model API is used.
Browser checks also require NOCA_NATIVE_BROWSER_FIXTURE_URL, serving the
test page described in docs/service-update.md.
Set NOCA_NATIVE_TARGET_OS=windows for a Windows PowerShell terminal.
"""

import asyncio
import base64
import json
import os
import re
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelResponse, ToolCallPart

from noca_agent.clients import ServiceClients
from noca_agent.config import load_settings
import test_executor as fixtures


@unittest.skipUnless(os.environ.get("NOCA_NATIVE_SERVICES_CONFIG"),
                     "requires isolated live browser/terminal services")
class NativeServiceSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = load_settings(Path(os.environ["NOCA_NATIVE_SERVICES_CONFIG"]), environ={})
        self.clients = ServiceClients(self.settings)
        self.addAsyncCleanup(self.clients.aclose)
        workspace = tempfile.TemporaryDirectory(prefix="noca-service-smoke-")
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.windows = os.environ.get("NOCA_NATIVE_TARGET_OS") == "windows"

    run_step = fixtures.ExecutorTests.run_step
    finish = staticmethod(fixtures.ExecutorTests.finish)

    async def test_terminal_commands_and_unicode_files(self):
        directory = "/tmp/agent-terminal-smoke-" + uuid4().hex
        if self.windows:
            cwd = (await self.clients.terminal("get_cwd"))["working_directory"]
            directory = cwd.rstrip("\\/") + "\\agent-terminal-smoke-" + uuid4().hex
        marker = "terminal unicode smoke: café ✓\n"
        setup = (f"New-Item -ItemType Directory -Path '{directory}' | Out-Null; Write-Output terminal-live-ok"
                 if self.windows else f"mkdir -p {directory} && printf terminal-live-ok")
        result = await self.clients.terminal(
            "run", shell_command=setup, timeout=5)
        self.assertEqual(result["return_code"], 0)
        self.assertIn("terminal-live-ok", result["output"])
        try:
            await self.clients.terminal("write_file", path=directory + "/note.txt", content=marker)
            read = await self.clients.terminal("read_file", path=directory + "/note.txt")
            self.assertEqual(read["output"], marker)
            # Verify through a separate command, not just the file-read endpoint.
            encoded = (f"[Convert]::ToBase64String([IO.File]::ReadAllBytes('{directory}/note.txt'))"
                       if self.windows else f"base64 {directory}/note.txt")
            read = await self.clients.terminal("run", shell_command=encoded, timeout=5)
            self.assertEqual(base64.b64decode(read["output"]).decode(), marker)
            for command in ("exists", "is_directory"):
                result = await self.clients.terminal(command, path=directory)
                self.assertTrue(result["success"], result)
            for exit_code in (0, 7):
                result = await self.clients.terminal(
                    "run_async", shell_command=(
                        f"Write-Output async-live-marker; exit {exit_code}" if self.windows
                        else f"printf async-live-marker; exit {exit_code}"), timeout=5)
                operation = result["operation_id"]
                try:
                    async with asyncio.timeout(15):
                        while operation in self.clients.operation_ids:
                            result = await self.clients.terminal("operation", operation_id=operation)
                            if operation in self.clients.operation_ids:
                                await asyncio.sleep(0.1)
                    self.assertEqual(result["result"]["return_code"], exit_code)
                    self.assertIn("async-live-marker", result["result"]["output"])
                finally:
                    if operation in self.clients.operation_ids:
                        await self.clients.terminal("cancel", operation_id=operation)
        finally:
            cleanup = (f"Remove-Item -LiteralPath '{directory}' -Recurse -Force"
                       if self.windows else f"rm -rf {directory}")
            await self.clients.terminal("run", shell_command=cleanup, timeout=5)

    async def test_terminal_executor_preserves_command_failure(self):
        calls = 0

        def model(messages, info):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ModelResponse(parts=[ToolCallPart("terminal", {
                    "command": "run", "shell_command": (
                        "Write-Output executor-failure-marker; exit 7" if self.windows
                        else "printf executor-failure-marker; exit 7"),
                    "timeout": 5}, "command")])
            return self.finish(messages)

        result = await self.run_step(model, profile="terminal_use")
        self.assertEqual(result.status, "completed", result.error)
        evidence = result.observations[0].result
        self.assertFalse(evidence["success"])
        self.assertEqual(evidence["return_code"], 7)
        self.assertIn("executor-failure-marker", evidence["output"])

    @unittest.skipUnless(os.environ.get("NOCA_NATIVE_BROWSER_FIXTURE_URL"),
                         "requires the isolated browser fixture page")
    async def test_browser_executor_navigation_and_dom_evidence(self):
        calls = 0

        def model(messages, info):
            nonlocal calls
            calls += 1
            commands = [
                {"command": "navigate", "url": os.environ["NOCA_NATIVE_BROWSER_FIXTURE_URL"]},
                {"command": "state"}, {"command": "content"},
            ]
            if calls <= len(commands):
                return ModelResponse(parts=[ToolCallPart("browser", commands[calls - 1], str(calls))])
            return self.finish(messages)

        try:
            result = await self.run_step(model, profile="browser_use")
            self.assertEqual(result.status, "completed", result.error)
            self.assertEqual(len(result.observations), 3)
            self.assertIn("noca browser fixture", json.dumps(result.observations[-1].result).lower())
            state = result.observations[1].result["result"]
            self.assertIn("interactive_elements", state)
            self.assertEqual(state["url"], os.environ["NOCA_NATIVE_BROWSER_FIXTURE_URL"])
            # Requires services MR !47: state must expose screenshot as well as DOM.
            self.assertTrue(result.observations[1].artifacts, "Browser state omitted its screenshot")
            self.assertTrue(Path(result.observations[1].artifacts[0]).is_file())
        finally:
            if self.clients.browser_session_id:
                await self.clients.browser("cleanup")
        self.assertIsNone(self.clients.browser_session_id)

    @unittest.skipUnless(os.environ.get("NOCA_NATIVE_BROWSER_FIXTURE_URL"),
                         "requires the isolated browser fixture page")
    async def test_browser_input_dropdown_click_and_navigation(self):
        async def index(pattern):
            state = await self.clients.browser("state")
            match = re.search(pattern, state["result"]["interactive_elements"])
            self.assertIsNotNone(match, state["result"]["interactive_elements"])
            return int(match.group(1))

        try:
            url = os.environ["NOCA_NATIVE_BROWSER_FIXTURE_URL"]
            await self.clients.browser("navigate", url=url)
            session = self.clients.browser_session_id
            element = await index(r"\[(\d+)\]<input id=name\b")
            with self.assertRaisesRegex(ModelRetry, "state"):
                await self.clients.browser("input", index=999999, text="unexpected")
            await self.clients.browser("input", index=element, text="browser-live-marker")
            with self.assertRaisesRegex(ModelRetry, "clipboard"):
                await self.clients.browser("copy_text", index=element)
            element = await index(r"\[(\d+)\]<select id=choice\b")
            options = await self.clients.browser("dropdown_options", index=element)
            self.assertIn("Beta", json.dumps(options))
            for invalid in ("bad-index", "99"):
                with self.assertRaisesRegex(ModelRetry, "dropdown_options"):
                    await self.clients.browser("select_dropdown", index=element, option_index=invalid)
            self.assertEqual(self.clients.browser_session_id, session)
            await self.clients.browser("select_dropdown", index=element, option_index="1")
            button = await index(r"\[(\d+)\]<button")
            await self.clients.browser("click", index=button)
            content = await self.clients.browser("content")
            self.assertIn("confirmed: browser-live-marker / beta", json.dumps(content).lower())
            link = await index(r"\[(\d+)\]<a")
            await self.clients.browser("click", index=link)
            content = await self.clients.browser("content")
            self.assertIn("second page confirmed", json.dumps(content).lower())
            await self.clients.browser("back")
            await self.clients.browser("refresh")
            content = await self.clients.browser("content")
            self.assertIn("noca browser fixture", json.dumps(content).lower())
        finally:
            if self.clients.browser_session_id:
                await self.clients.browser("cleanup")
