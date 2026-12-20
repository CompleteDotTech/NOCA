# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest
from pydantic_ai.messages import ModelResponse, RetryPromptPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from noca_agent.clients import ServiceClients
from noca_agent.config import load_settings
from noca_agent.executor import Observation, execute_step, needs_approval, read_only_call
from noca_agent.jev_registry import available
from noca_agent.orchestrator import eligible_evidence


@pytest.mark.parametrize("flag,tool", [
    ("change", "jev_screen_change"),
    ("browser", "jev_choose_element"),
    ("alerts", "jev_detect_alerts"),
    ("evidence", "jev_check_evidence"),
    ("box", "jev_locate_element"),
    ("waiting", "jev_wait_until"),
    ("waiting", "jev_wait_download"),
])
def test_only_installed_tools_are_read_only_but_saved_advice_is_always_excluded(flag, tool):
    installed = available(flag)
    assert read_only_call(tool, {}) is installed
    assert needs_approval(tool, {}) is (not installed or tool == "jev_wait_download")
    if flag != "waiting":
        assert not Observation("advice", tool, "call", {}).can_cite()


@pytest.mark.parametrize("rejected", [
    Observation("advice", "jev_check_evidence", "a", {}),
    Observation("empty", "jev_wait_until", "b", {"status": "unavailable"}),
    Observation("unbound", "jev_wait_download", "c", {"status": "completed", "download_id": " "}),
    Observation("unknown", "jev_wait_download", "d", {"status": "unknown", "download_id": "d1"}),
])
def test_saved_observations_follow_the_same_rules_at_termination_and_assessment(tmp_path, rejected):
    settings = load_settings(environ={})
    status = Observation("status", "jev_wait_download", "e", {"status": "completed", "download_id": "d1"})
    capture = Observation("capture", "jev_wait_until", "f", {}, [__file__])

    def model(messages, info):
        retry = any(isinstance(p, RetryPromptPart) for m in messages for p in m.parts)
        return ModelResponse(parts=[ToolCallPart("terminate", {
            "status": "completed", "conclusion": "Checked download",
            "evidence": [status.id, capture.id] if retry else [rejected.id],
        })])

    async def run():
        async with ServiceClients(settings) as clients:
            return await execute_step(
                step_id="s", instructions="Check download", profile="browser_use",
                settings=settings, clients=clients, workspace=tmp_path, approval_required=needs_approval,
                model=FunctionModel(model), observations=[rejected, status, capture], request_budget=2,
            )

    result = asyncio.run(run())
    assert result.status == "completed", result.error
    assert result.output.evidence == [status.id, capture.id]
    assert eligible_evidence({"s": result}) == {"s": [status.id, capture.id]}
