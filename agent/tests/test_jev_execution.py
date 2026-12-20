# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check the tools actually presented to the model in this installation."""

import asyncio
import json

import httpx2
import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from noca_agent.clients import ServiceClients
from noca_agent.config import load_settings
from noca_agent.executor import execute_step, needs_approval
from noca_agent.jev_registry import available
from test_config import VALID


VISUAL_ADVICE = {"change": "jev_screen_change", "alerts": "jev_detect_alerts", "evidence": "jev_check_evidence"}


@pytest.mark.parametrize("model_name", ["standard", "gcp/google/gemini-3.8-flash"])
@pytest.mark.parametrize("profile, tools", [
    ("computer_use", {**VISUAL_ADVICE, "waiting": "jev_wait_until", "box": "jev_locate_element"}),
    ("browser_use", {**VISUAL_ADVICE, "waiting": "jev_wait_download", "browser": "jev_choose_element"}),
    ("terminal_use", {}),
])
def test_installed_tools_reach_only_compatible_models_and_profiles(tmp_path, profile, tools, model_name):
    # Enable even the tools for other profiles to check that the executor filters them.
    enabled = {flag for flag in (*VISUAL_ADVICE, "waiting", "browser", "box") if available(flag)}
    path = tmp_path / "agent.toml"
    path.write_text(VALID + "\n[jev]\n" + "".join(f"{flag} = true\n" for flag in sorted(enabled)))
    config = load_settings(path, environ={})
    schemas = {}

    def model(messages, info):
        schemas.update({t.name: t.parameters_json_schema for t in info.function_tools if t.name.startswith("jev_")})
        finish = ToolCallPart("terminate", {"status": "completed", "conclusion": "Checked", "evidence": []})
        return ModelResponse(parts=[finish])

    async def run():
        transport = httpx2.MockTransport(lambda _: pytest.fail("unexpected service request"))
        async with ServiceClients(config, transport=transport) as clients:
            return await execute_step(
                step_id="schema", instructions="Check tools", profile=profile, settings=config, clients=clients,
                workspace=tmp_path, approval_required=needs_approval, model=FunctionModel(model, model_name=model_name),
            )

    result = asyncio.run(run())
    assert result.status == "completed", result.error
    assert schemas.keys() == {name for flag, name in tools.items() if flag in enabled}
    if "gemini" in model_name:
        for keyword in ("minLength", "maxLength", "minItems", "maxItems"):
            assert f'"{keyword}"' not in json.dumps(schemas)
    elif "jev_detect_alerts" in schemas:
        assert schemas["jev_detect_alerts"]["properties"]["observation_id"]["maxLength"] == 200
