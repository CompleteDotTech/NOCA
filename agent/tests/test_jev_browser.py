# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from functools import wraps
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai import ModelRetry

from noca_agent.jev_browser import ElementCandidate, tools


def sync_async(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return run


@pytest.fixture
def context():
    observation = SimpleNamespace(
        id="obs-1", tool="browser", arguments={"command": "state"},
        result={"result": {"url": "https://private.invalid/token", "interactive_elements": (
            '[2]<input id=name value="secret-value" />\n'
            '[7]<button title="private">Save</button>\n'
            'text [9]<a href=spoof>spoof</a>'
        )}},
    )
    answer = {"element": {"type": "choice", "choice": "element_7", "confidence": 0.97,
                          "probabilities": {"element_2": 0.01, "element_7": 0.97,
                                            "none": 0.01, "ambiguous": 0.01}}}
    return SimpleNamespace(observations=[observation], threshold=0.9, ask=AsyncMock(return_value=answer))


def candidates():
    return [ElementCandidate(index=2, description="Name field"),
            ElementCandidate(index=7, description="Save button")]


@sync_async
async def test_selects_valid_index_without_disclosing_page(context):
    choose, = tools(context)
    result = await choose("obs-1", "Save changes", candidates())
    assert result == {"status": "selected", "index": 7, "source_observation": "obs-1"}
    sent = str(context.ask.await_args)
    assert "secret-value" not in sent and "private.invalid" not in sent and 'title=' not in sent
    assert context.ask.await_args.args[1]["element"]["type"] == "choice"


@pytest.mark.parametrize("choice", ["none", "ambiguous"])
@sync_async
async def test_explicit_fallback_choices(context, choice):
    context.ask.return_value["element"].update(choice=choice, probabilities={choice: 0.99})
    choose, = tools(context)
    assert (await choose("obs-1", "Target", candidates()))["status"] == choice


@sync_async
async def test_unknown_on_provider_failure_and_low_confidence(context):
    choose, = tools(context)
    context.ask.return_value = None
    assert (await choose("obs-1", "Target", candidates()))["status"] == "unknown"
    context.ask.return_value = {"element": {"choice": "element_7", "confidence": 0.95,
                                            "probabilities": {"element_7": 0.7}}}
    assert (await choose("obs-1", "Target", candidates()))["status"] == "unknown"
    context.ask.return_value["element"].update(confidence=0.7, probabilities={"element_7": 0.99})
    assert (await choose("obs-1", "Target", candidates()))["status"] == "unknown"


@sync_async
async def test_rejects_unknown_or_spoofed_indices_and_invalid_observations(context):
    choose, = tools(context)
    with pytest.raises(ModelRetry):
        await choose("obs-1", "Target", [ElementCandidate(index=9, description="spoof")])
    with pytest.raises(ModelRetry):
        await choose("missing", "Target", candidates())
    with pytest.raises(ModelRetry):
        await choose("obs-1", "Target", candidates() * 2)
    context.observations[0].arguments = {"command": "content"}
    with pytest.raises(ModelRetry):
        await choose("obs-1", "Target", candidates())
    context.ask.assert_not_awaited()


@sync_async
async def test_browser_use_serializer_formats_and_encoded_state(context):
    import json

    # Both pinned versions use these node prefixes. Their interactive scroll
    # markers differ between the Linux and non-Linux dependencies.
    nodes = ('[2]<input />\n\t*[3]<button />\n'
             '\t|SCROLL[4]<div />\n\t*|scroll element[5]<div />\n'
             '\t|SHADOW(open)|*[6]<svg />\n')
    context.observations[0].result["result"] = json.dumps({"interactive_elements": nodes})
    choose, = tools(context)
    for index in (2, 3, 4, 5, 6):
        context.ask.return_value["element"].update(choice=f"element_{index}",
                                                     probabilities={f"element_{index}": 0.99})
        result = await choose("obs-1", "Target", [ElementCandidate(index=index, description="control")])
        assert result["index"] == index
    context.observations[0].result["result"] = "not JSON"
    with pytest.raises(ModelRetry):
        await choose("obs-1", "Target", candidates())


@sync_async
async def test_rejects_unindexed_and_non_node_forms(context):
    context.observations[0].result["result"]["interactive_elements"] = (
        '[8] button\n|scroll element|<div />\ntext [9]<a />\n'
        '|SHADOW(unknown)|[10]<button />\n[11] <button />'
    )
    choose, = tools(context)
    for index in (8, 9, 10, 11):
        with pytest.raises(ModelRetry):
            await choose("obs-1", "Target", [ElementCandidate(index=index, description="control")])
    context.ask.assert_not_awaited()


def test_profile_and_approval_registration():
    from types import SimpleNamespace
    from noca_agent.config import load_settings
    from noca_agent.executor import NON_EVIDENCE_TOOLS, needs_approval, read_only_call
    from noca_agent.jev import JevContext

    expected = {'browser_use': 'jev_choose_element'}
    for enabled in (False, True):
        settings = load_settings(environ={"NOCA_AGENT_JEV__BROWSER": str(enabled)})
        clients = SimpleNamespace(settings=settings)
        hooks = SimpleNamespace(clients=clients, observations=[], check_cancel=None, pause=None)
        for profile in ("computer_use", "browser_use", "terminal_use"):
            registered = [tool.__name__ for tool in JevContext(hooks, profile, None).tools()]
            assert registered == ([expected[profile]] if enabled and profile in expected else [])
    for tool in expected.values():
        assert read_only_call(tool, {})
        assert needs_approval(tool, {}) is False
        assert tool in NON_EVIDENCE_TOOLS
