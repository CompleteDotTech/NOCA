# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from pydantic import ValidationError
from pydantic_ai import ModelRetry, Tool
from pydantic_ai.messages import ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from interaction_fixtures import screenshot
from noca_agent.clients import ServiceClients
from noca_agent.config import load_settings
from noca_agent.executor import execute_step, needs_approval
from noca_agent.jev_evidence import tools
from noca_agent.orchestrator import eligible_evidence
from noca_agent.store import decode_result, encode_result


def run(coro):
    return asyncio.run(coro)


def context(answers=None):
    return SimpleNamespace(
        image=Mock(return_value=b"image"), ask=AsyncMock(return_value=answers), threshold=0.9,
        artifact_index=Mock(return_value=2),
    )


def test_batches_and_preserves_indices_and_source():
    ctx = context({"item_0": {"noul": 0.9}, "item_1": {"noul": 0.1}, "item_2": {"noul": 0.1001}})
    result = run(tools(ctx)[0]("obs", ["one", "two", "three"], 2))
    assert result == {"observation_id": "obs", "artifact_index": 2, "items": [
        {"requirement_index": 0, "status": "supported"},
        {"requirement_index": 1, "status": "missing"},
        {"requirement_index": 2, "status": "uncertain"},
    ]}
    ctx.image.assert_called_once_with("obs", 2)
    args, kwargs = ctx.ask.call_args
    assert args[0] == {"requirement_0": "one", "requirement_1": "two", "requirement_2": "three"}
    assert set(args[1]) == {"item_0", "item_1", "item_2"}
    assert kwargs == {"images": {"screen": b"image"}}


@pytest.mark.parametrize("threshold,score,expected", [
    (0.93, 0.07, "missing"),
    (0.9, 0.10000000000000002, "uncertain"),
    (1.0, 1e-17, "uncertain"),
])
def test_negative_threshold_preserves_decimal_boundary(threshold, score, expected):
    ctx = context({"item_0": {"noul": score}})
    ctx.threshold = threshold
    result = run(tools(ctx)[0]("obs", ["one"]))
    assert result["items"][0]["status"] == expected


def test_unknown_fallback():
    ctx = context()
    result = run(tools(ctx)[0]("obs", ["one", "two"]))
    assert result["observation_id"] == "obs"
    assert result["artifact_index"] == 2
    assert [item["status"] for item in result["items"]] == ["uncertain", "uncertain"]
    ctx.image.assert_called_once_with("obs", None)
    ctx.artifact_index.assert_called_once_with("obs")


@pytest.mark.parametrize("observation_id,requirements,index", [
    ("", ["a"], None), ("obs", [], None), ("obs", [" "] , None),
    ("obs", ["a"] * 9, None), ("obs", ["a" * 301], None),
    ("obs", [42], None), ("obs", ["a"], -1), ("obs", ["a"], True),
])
def test_invalid_input_is_retried_before_access(observation_id, requirements, index):
    ctx = context()
    with pytest.raises(ModelRetry):
        run(tools(ctx)[0](observation_id, requirements, index))
    ctx.image.assert_not_called()
    ctx.ask.assert_not_awaited()


@pytest.mark.parametrize("index", [True, 1.0, "1"])
def test_registered_tool_rejects_coerced_indices(index):
    tool = Tool(tools(context())[0])
    with pytest.raises(ValidationError, match="artifact_index"):
        tool.function_schema.validator.validate_python({
            "observation_id": "obs", "requirements": ["a"], "artifact_index": index,
        })


def test_missing_observation_propagates_retry():
    ctx = context()
    ctx.image.side_effect = ModelRetry("missing")
    with pytest.raises(ModelRetry):
        run(tools(ctx)[0]("obs", ["a"]))
    ctx.ask.assert_not_awaited()


def test_budget_errors_are_not_swallowed():
    ctx = context()
    ctx.ask.side_effect = RuntimeError("budget")
    with pytest.raises(RuntimeError, match="budget"):
        run(tools(ctx)[0]("obs", ["a"]))


def test_profile_and_approval_registration():
    from noca_agent.executor import NON_EVIDENCE_TOOLS, read_only_call
    from noca_agent.jev import JevContext

    expected = {'computer_use': 'jev_check_evidence', 'browser_use': 'jev_check_evidence'}
    for enabled in (False, True):
        settings = load_settings(environ={"NOCA_AGENT_JEV__EVIDENCE": str(enabled)})
        clients = SimpleNamespace(settings=settings)
        hooks = SimpleNamespace(clients=clients, observations=[], check_cancel=None, pause=None)
        for profile in ("computer_use", "browser_use", "terminal_use"):
            registered = [tool.__name__ for tool in JevContext(hooks, profile, None).tools()]
            assert registered == ([expected[profile]] if enabled and profile in expected else [])
    for tool in expected.values():
        assert read_only_call(tool, {})
        assert needs_approval(tool, {}) is False
        assert tool in NON_EVIDENCE_TOOLS


@pytest.mark.parametrize("status,expected", [(200, "missing"), (503, "uncertain")])
def test_resumed_step_can_check_parsed_screenshot_but_only_cite_original(tmp_path, status, expected):
    settings = load_settings(environ={
        "NOCA_AGENT_SERVICES__COMPUTER_USE_URL": "https://computer.example",
        "NOCA_AGENT_PARSER__ENABLED": "true",
        "NOCA_AGENT_PARSER__BASE_URL": "https://parser.example/parse",
        "NOCA_AGENT_JEV__EVIDENCE": "true",
        "NOCA_AGENT_JEV__THRESHOLD": "0.93",
    })
    decisions = []

    def service(request):
        if request.url.host == "computer.example":
            return httpx2.Response(200, json=screenshot())
        if request.url.host == "parser.example":
            return httpx2.Response(200, json={"text": "private parser output"})
        decisions.append(json.loads(request.content))
        return httpx2.Response(status, json={
            "model": "jev-1.16.0", "usage": {"input_tokens": 20, "output_tokens": 2},
            "answers": {"item_0": {"type": "noul", "noul": 0.07}},
        })

    def model(messages, info):
        parts = [part for message in messages for part in message.parts]
        returns = {p.tool_name: p.content for p in parts if isinstance(p, ToolReturnPart)}
        if "computer" not in returns:
            return ModelResponse(parts=[ToolCallPart("computer", {"action": "screenshot"}, "see")])
        if "ask_user" not in returns:
            return ModelResponse(parts=[ToolCallPart("ask_user", {"question": "Which item?"}, "ask")])
        original = returns["computer"]["observation_id"]
        if "jev_check_evidence" not in returns:
            return ModelResponse(parts=[ToolCallPart("jev_check_evidence", {
                "observation_id": original, "requirements": ["Save is visible"],
            }, "check")])
        corrected = any(isinstance(p, RetryPromptPart) and p.tool_name == "terminate" for p in parts)
        cite = original if corrected else returns["jev_check_evidence"]["observation_id"]
        return ModelResponse(parts=[ToolCallPart("terminate", {
            "status": "completed", "conclusion": "Checked", "evidence": [cite],
        }, "correct" if corrected else "finish")])

    async def resume():
        async with ServiceClients(settings, transport=httpx2.MockTransport(service)) as clients:
            args = dict(step_id="s", profile="computer_use", settings=settings, clients=clients,
                        workspace=tmp_path, model=FunctionModel(model), approval_required=needs_approval)
            first = await execute_step(instructions="Check the screen", **args)
            assert first.status == "awaiting_input", first.error
            saved = decode_result(encode_result(first))
            return await execute_step(instructions="Check Save", observations=saved.observations,
                                      history=saved.history, substeps=saved.substeps, request_budget=4, **args)

    result = run(resume())
    assert result.status == "completed", result.error
    original, advice = result.observations
    assert original.result["parser"]["text"] == "private parser output"
    decision, = decisions
    assert "private parser output" not in json.dumps(decision)
    assert decision["state"]["screen"] in decision["assets"]
    assert advice.result == {"observation_id": original.id, "artifact_index": 0,
                             "items": [{"requirement_index": 0, "status": expected}]}
    assert result.output.evidence == [original.id]
    assert eligible_evidence({"s": result}) == {"s": [original.id]}
