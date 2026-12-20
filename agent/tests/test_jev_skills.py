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
    ctx = SimpleNamespace(threshold=0.9, ask=AsyncMock(return_value=answers([0.9, 0.1, 0.95, 0, 1])))
    result = asyncio.run(select_skills(ctx, "Perform the task", skills))
    assert result == [skills[0], skills[2], skills[4]]
    state, questions = ctx.ask.await_args.args
    assert state == {"task": "Perform the task", "catalog": [
        {"index": i, "name": s.name, "description": s.description} for i, s in enumerate(skills)]}
    assert list(questions) == [f"skill_{i}" for i in range(len(skills))]
    for i, question in enumerate(questions.values()):
        assert f"`index` {i} in `catalog`" in question["instructions"]
    assert "secret body" not in repr(state)


@pytest.mark.parametrize("score,filtered", [(0.07, True), (0.0700000000000001, False)])
def test_negative_confidence_at_decimal_boundary(score, filtered):
    skills = catalog()
    ctx = SimpleNamespace(threshold=0.93, ask=AsyncMock(return_value=answers([1, score, 0, 0, 0])))
    result = asyncio.run(select_skills(ctx, "task", skills))
    assert result == (skills[:1] if filtered else skills)


@pytest.mark.parametrize("reply", [None, {}, answers([0.99, 0.01, 0.5, 0, 1]),
                                   answers([0, 0, 0, 0, 0]),
                                   answers([0.99, 0.01, float('nan'), 0, 1]),
                                   answers([0.99, 0.01, 10**400, 0, 1])])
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


@pytest.mark.parametrize("enabled,history,request_budget,substeps,http_status,used,filtered", [
    (False, None, None, None, 200, 1, False),
    (True, None, 2, None, 200, 2, True),
    (True, None, 2, None, 503, 2, False),
    (True, None, 1, None, 200, 1, False),
    (True, [], None, None, 200, 1, False),
    (True, None, None, 1, 200, 0, False),
])
def test_executor_selection(tmp_path, monkeypatch, enabled, history, request_budget, substeps,
                            http_status, used, filtered):
    import json
    import httpx2
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from noca_agent import executor
    from noca_agent.clients import ServiceClients
    from noca_agent.config import load_settings
    from test_config import VALID

    calls, model_instructions = [], []

    def service(request):
        body = json.loads(request.content)
        calls.append(body)
        assert len(body["state"]["catalog"]) == 5
        assert body["state"]["task"] == "Prepare a document"
        assert "skill-0" not in str(body) and "secret body" not in str(body)
        assert "Task context kept with executor" not in str(body)
        return httpx2.Response(http_status, json={
            "model": "jev-1.16.0", "answers": answers([.99, 0, 0, 0, 0]),
            "usage": {"input_tokens": 100, "output_tokens": 5},
        })

    def profile_skills(profile):
        assert profile == "terminal_use"
        return catalog(6)

    def assigned(names):
        assert names == ["skill-0"]
        return "\nAssigned instructions"

    monkeypatch.setattr(executor, "skills_for", profile_skills)
    monkeypatch.setattr(executor, "assigned_instructions", assigned)

    def model(messages, info):
        model_instructions.append(info.instructions)
        return ModelResponse(parts=[ToolCallPart("terminate", {
            "status": "completed", "conclusion": "Done", "evidence": []}, "finish")])

    async def run():
        path = tmp_path / "config.toml"
        path.write_text(VALID)
        settings = load_settings(path, environ={"NOCA_AGENT_JEV__SKILLS": str(enabled)})
        async with ServiceClients(settings, transport=httpx2.MockTransport(service)) as clients:
            return await executor.execute_step(
                step_id="choose", instructions="Prepare a document", profile="terminal_use",
                settings=settings, clients=clients, workspace=tmp_path, skills=["skill-0"],
                approval_required=lambda *_: False, model=FunctionModel(model),
                task_context="Task context kept with executor", history=history,
                request_budget=request_budget, substeps=substeps, substep_limit=1,
            )

    result = asyncio.run(run())
    assert result.model_requests == result.usage.requests == used
    assert len(calls) == (1 if used == 2 else 0)
    if used:
        assert result.status == "completed"
        [instructions] = model_instructions
        assert "Assigned instructions" in instructions
        assert "Description 0" not in instructions
        assert "Description 1" in instructions
        for skill in catalog(6)[2:]:
            assert (skill.description in instructions) == (not filtered)
    else:
        assert result.error == "substep_budget_exhausted"
        assert model_instructions == []
