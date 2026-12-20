# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from noca_agent.jev_skills import select_skills
from noca_agent.skill_library import Skill


def catalog(count=5):
    return [Skill(f"skill-{i}", f"Description {i}", "execution", ("terminal_use",),
                  f"secret body {i}") for i in range(count)]


def answers(values):
    return {f"skill_{i}": {"type": "noul", "noul": value} for i, value in enumerate(values)}


def test_selects_in_original_order_and_sends_only_catalog_metadata():
    skills = catalog()
    ctx = SimpleNamespace(threshold=0.9, ask=AsyncMock(return_value=answers([0.99, 0.01, 0.95, 0, 1])))
    result = asyncio.run(select_skills(ctx, "Perform the task", skills))
    assert result == [skills[0], skills[2], skills[4]]
    state, questions = ctx.ask.await_args.args
    assert state == {"task": "Perform the task", "catalog": [
        {"name": s.name, "description": s.description} for s in skills]}
    assert len(questions) == len(skills)
    assert "secret body" not in repr(state)


@pytest.mark.parametrize("reply", [None, {}, answers([0.99, 0.01, 0.5, 0, 1]),
                                   answers([0, 0, 0, 0, 0]),
                                   answers([0.99, 0.01, float('nan'), 0, 1])])
def test_uncertainty_fails_open(reply):
    skills = catalog()
    ctx = SimpleNamespace(threshold=0.9, ask=AsyncMock(return_value=reply))
    assert asyncio.run(select_skills(ctx, "task", skills)) is skills


@pytest.mark.parametrize("count,task,threshold", [(4, "task", 0.9), (33, "task", 0.9),
                                                   (5, "x" * 12001, 0.9), (5, "task", 0.5)])
def test_skips_out_of_bounds(count, task, threshold):
    skills = catalog(count)
    ctx = SimpleNamespace(threshold=threshold, ask=AsyncMock())
    assert asyncio.run(select_skills(ctx, task, skills)) is skills
    ctx.ask.assert_not_awaited()


def test_selection_is_opt_in_and_leaves_assigned_skills_alone(tmp_path, monkeypatch):
    import json
    import httpx2
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from noca_agent import executor
    from noca_agent.clients import ServiceClients
    from noca_agent.config import load_settings
    from test_config import VALID

    calls, selected = [], []
    def service(request):
        body = json.loads(request.content)
        calls.append(body)
        assert len(body["state"]["catalog"]) == 5
        assert "skill-0" not in str(body) and "secret body" not in str(body)
        return httpx2.Response(200, json={"model": "jev-1.16.0", "answers": answers([.99, 0, 0, 0, 0]),
                                         "usage": {"input_tokens": 100, "output_tokens": 5}})

    monkeypatch.setattr(executor, "skills_for", lambda _: catalog(6))
    monkeypatch.setattr(executor, "assigned_instructions", lambda _: "Assigned instructions")
    monkeypatch.setattr(executor, "deferred_capabilities", lambda items: selected.append(items) or [])

    def model(messages, info):
        return ModelResponse(parts=[ToolCallPart("terminate", {
            "status": "completed", "conclusion": "Done", "evidence": []}, "finish")])

    async def run(enabled):
        path = tmp_path / "config.toml"
        path.write_text(VALID)
        settings = load_settings(path, environ={"NOCA_AGENT_JEV__SKILLS": str(enabled)})
        async with ServiceClients(settings, transport=httpx2.MockTransport(service)) as clients:
            return await executor.execute_step(
                step_id="choose", instructions="Prepare a document", profile="terminal_use",
                settings=settings, clients=clients, workspace=tmp_path, skills=["skill-0"],
                approval_required=lambda *_: False, model=FunctionModel(model))

    disabled = asyncio.run(run(False))
    enabled = asyncio.run(run(True))
    assert disabled.status == enabled.status == "completed"
    assert disabled.model_requests == 1 and enabled.model_requests == 2
    assert len(calls) == 1
    assert selected == [catalog(6)[1:], catalog(6)[1:2]]
