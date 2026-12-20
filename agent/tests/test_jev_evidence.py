# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError
from pydantic_ai import ModelRetry, Tool

from noca_agent.jev_evidence import tools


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
    from types import SimpleNamespace
    from noca_agent.config import load_settings
    from noca_agent.executor import NON_EVIDENCE_TOOLS, needs_approval, read_only_call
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
