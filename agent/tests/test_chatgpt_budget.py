# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx2
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from noca_agent.chatgpt_errors import ChatGPTPlanError
from noca_agent.clients import ServiceClients
from noca_agent.config import load_settings
from noca_agent.orchestrator import Orchestrator
from noca_agent.store import Store
from test_config import VALID
from test_planner import step


class ChatGPTBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_exhausted_executor_retry_cannot_spend_assessment_on_replanning(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        config = root / "config.toml"
        config.write_text(VALID, encoding="utf-8")
        settings = load_settings(config, state_dir=root / "state", environ={})
        settings.limits.max_model_requests = 3  # Plan, execute, assess.
        settings.limits.model_retries = 1
        store = Store(settings.state_dir, create=True)
        calls = []
        temporary = "subscription_sharing_usage_unavailable"

        def planner(messages, info):
            calls.append("plan")
            return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": [step("a")]})])

        def executor(messages, info):
            calls.append("execute")
            raise ChatGPTPlanError(temporary, retryable=True)

        def target(request):
            return httpx2.Response(200, json={"success": True, "working_directory": "/tmp"})

        async with ServiceClients(settings, transport=httpx2.MockTransport(target)) as clients:
            runner = Orchestrator(settings, store, clients, approval_required=lambda tool, args: False,
                                  planner_model=FunctionModel(planner), executor_model=FunctionModel(executor))
            with patch("noca_agent.executor._RunHooks.pause", new=AsyncMock()):
                state = await runner.run("t", "Verify", "sequential")
        self.assertEqual(calls, ["plan", "execute"])
        self.assertEqual(state["used_requests"], 2)
        self.assertEqual(state["status"], "paused")
        self.assertEqual(state["checkpoint"]["chatgpt_error"], temporary)
        self.assertFalse(any(e["data"].get("event") == "model_retry" for e in store.events("t")))
