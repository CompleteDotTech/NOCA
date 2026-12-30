# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Browser refusals through the executor, orchestrator and task store."""

import json
import unittest

import httpx2
from pydantic_ai.messages import ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart

import test_controls as fixtures
from test_planner import step


class BrowserRecoveryTests(unittest.IsolatedAsyncioTestCase):
    planning = fixtures.ControlTests.planning
    invoke = fixtures.ControlTests.invoke

    async def asyncSetUp(self):
        await fixtures.ControlTests.asyncSetUp(self)
        self.plans = [{"steps": [step("verify", profile="browser_use")]}]
        self.headers = {}
        self.calls = []

    async def service(self, request):
        path = request.url.path
        index = json.loads(request.content).get("index")
        self.calls.append((path, index))
        if path == "/session/initiate":
            return httpx2.Response(200, json={"session_id": "session-1"})
        if path == "/interaction/input_text" and index == 3:
            return httpx2.Response(404, headers=self.headers, json={"detail": "Element with index 3 not found"})
        if path == "/state/get_current_state":
            return httpx2.Response(200, json={"result": {"interactive_elements": "[7]<input id=release>"}})
        return httpx2.Response(200, json={"result": "ok"})

    async def executing(self, messages, info):
        last = messages[-1].parts[0]
        if isinstance(last, RetryPromptPart):
            return ModelResponse(parts=[ToolCallPart("browser", {"command": "state"}, "refresh")])
        if isinstance(last, ToolReturnPart) and last.tool_call_id == "corrected":
            return ModelResponse(parts=[ToolCallPart("terminate", {
                "status": "completed", "conclusion": "Entered the release",
                "evidence": [last.content["observation_id"]]})])
        index, call_id = 3, "stale"
        if isinstance(last, ToolReturnPart) and last.tool_call_id == "refresh":
            elements = last.content["result"]["result"]["interactive_elements"]
            index, call_id = int(elements.split("]")[0][1:]), "corrected"
        return ModelResponse(parts=[ToolCallPart("browser", {
            "command": "input", "index": index, "text": "Release A"}, call_id)])

    async def test_certified_refusal_allows_correction_in_the_same_step(self):
        self.headers = {"X-NOCA-Browser-Rejection": "element_not_found"}
        state = await self.invoke(approve=True)
        self.assertEqual(state["status"], "succeeded", state["final"])
        self.assertEqual(state["checkpoint"]["attempted"], 1)
        self.assertIsNone(state["checkpoint"]["recovery"])
        self.assertEqual(state["requests"], [])
        result = self.store.latest_result("t", "verify")
        self.assertIsNone(result.uncertain_call_id)
        self.assertEqual([o.call_id for o in result.observations], ["refresh", "corrected"])
        self.assertEqual(self.calls, [("/session/initiate", None), ("/interaction/input_text", 3),
                                      ("/state/get_current_state", None), ("/interaction/input_text", 7),
                                      ("/session/cleanup", None)])

    async def test_same_404_without_refusal_marker_still_requires_recovery(self):
        state = await self.invoke(approve=True)
        self.assertEqual(state["status"], "awaiting_input")
        self.assertEqual(state["checkpoint"]["recovery"]["reason"], "unresolved_action")
        self.assertTrue(state["checkpoint"]["require_reapproval"])
        result = self.store.latest_result("t", "verify")
        self.assertEqual((result.error, result.uncertain_call_id), ("service_http_404", "stale"))
        self.assertEqual([i for path, i in self.calls if path == "/interaction/input_text"], [3])
