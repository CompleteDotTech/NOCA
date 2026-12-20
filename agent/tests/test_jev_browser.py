# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from functools import wraps
import json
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
        result={"session_id": "private-session", "screenshot": "private-screenshot",
                "result": {"url": "https://private.invalid/token", "interactive_elements": (
            '[2]<input id=name value="secret-value" />\n'
            '[7]<button title=private />\n\tSave\n'
            'text [9]<a href=spoof>spoof</a>'
        )}},
    )
    answer = {"element": {"type": "choice", "choice": "element_7", "confidence": 0.97,
                          "probabilities": {"element_2": 0.01, "element_7": 0.97,
                                            "none": 0.01, "ambiguous": 0.01}}}
    return SimpleNamespace(observations=[observation], threshold=0.9, ask=AsyncMock(return_value=answer),
                           clients=SimpleNamespace(browser_session_id="private-session"))


def candidates():
    return [ElementCandidate(index=2, description="Name field"),
            ElementCandidate(index=7, description="Save button")]


@sync_async
async def test_selects_valid_index_without_disclosing_page(context):
    choose, = tools(context)
    result = await choose("obs-1", "Save changes", candidates())
    assert result == {"status": "selected", "index": 7, "source_observation": "obs-1"}
    state, questions = context.ask.await_args.args
    assert state == {"target": "Save changes"}
    assert questions["element"]["type"] == "choice"
    assert {key: value for key, value in questions["element"]["criteria"].items()
            if key.startswith("element_")} == {"element_2": "Name field", "element_7": "Save button"}
    sent = str(context.ask.await_args)
    for private in ("secret-value", "private.invalid", "private-session", "private-screenshot", "title=", "obs-1"):
        assert private not in sent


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
    # Both pinned versions use these node prefixes. Their interactive scroll
    # markers differ between the Linux and non-Linux dependencies.
    nodes = ('[2]<input />\n\t*[3]<button />\n'
             '\t|SCROLL[4]<div />\n\t*|scroll element[5]<div />\n'
             '\t|SHADOW(open)|*[6]<svg /> <!-- SVG content collapsed -->\n'
             '\t[7]<button title=Save\nchanges />\n'
             '\t|SHADOW(closed)|*|scroll element[8]<div /> (2 pages below)\n'
             '[9]<input placeholder=Type <name> here />')
    context.observations[0].result["result"] = json.dumps({"interactive_elements": nodes})
    choose, = tools(context)
    for index in (2, 3, 4, 5, 6, 7, 8, 9):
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
        '|SHADOW(unknown)|[10]<button />\n[11] <button />\n[12]<button\n'
        '[13]<input />\n[13]<button />\n'
        '[14]<button title=test>Save</button>\n[15]<button /> is page text\n'
        '[16]<input title=unfinished\n[17]<input />\n  [18]<button />'
    )
    choose, = tools(context)
    for index in (8, 9, 10, 11, 12, 13, 14, 15, 16, 18):
        with pytest.raises(ModelRetry):
            await choose("obs-1", "Target", [ElementCandidate(index=index, description="control")])
    context.ask.assert_not_awaited()


@pytest.mark.parametrize("session", [None, "replacement-session"])
@sync_async
async def test_rejects_state_from_a_closed_or_different_session(context, session):
    context.clients.browser_session_id = session
    choose, = tools(context)
    with pytest.raises(ModelRetry, match="current browser session"):
        await choose("obs-1", "Target", candidates())
    context.ask.assert_not_awaited()


@pytest.mark.parametrize("command", ["switch_tab", "click", "content", "state"])
@sync_async
async def test_rejects_state_superseded_by_another_browser_observation(context, command):
    observation = context.observations[0]
    context.observations.append(SimpleNamespace(id="obs-2", tool="browser", arguments={"command": command},
                                                result=observation.result))
    choose, = tools(context)
    with pytest.raises(ModelRetry, match="latest browser state"):
        await choose("obs-1", "Target", candidates())
    context.ask.assert_not_awaited()
    if command == "state":
        assert (await choose("obs-2", "Target", candidates()))["index"] == 7


@sync_async
async def test_download_status_preserves_browser_state(context):
    context.observations.append(SimpleNamespace(id="obs-2", tool="browser", arguments={"command": "download_status"}))
    choose, = tools(context)
    assert (await choose("obs-1", "Target", candidates()))["index"] == 7


@sync_async
async def test_multiple_indistinguishable_candidates_stay_ambiguous(context):
    choose, = tools(context)
    result = await choose("obs-1", "Save", [ElementCandidate(index=2, description="save  button"),
                                          ElementCandidate(index=7, description="Save Button")])
    assert result == {"source_observation": "obs-1", "status": "ambiguous"}


@sync_async
async def test_unoffered_provider_index_is_unknown(context):
    context.ask.return_value["element"].update(choice="element_99", probabilities={"element_99": 0.99})
    choose, = tools(context)
    assert await choose("obs-1", "Target", candidates()) == {"source_observation": "obs-1", "status": "unknown"}


@sync_async
async def test_session_change_during_selection_returns_unknown(context):
    async def answer(*args, **kwargs):
        context.clients.browser_session_id = "replacement-session"
        return context.ask.return_value

    context.ask.side_effect = answer
    choose, = tools(context)
    assert await choose("obs-1", "Target", candidates()) == {"source_observation": "obs-1", "status": "unknown"}


@pytest.mark.parametrize("serialized", [False, True])
@sync_async
async def test_rejects_oversized_browser_state_before_inference(context, serialized):
    state = {"interactive_elements": "[7]<button />" + " " * 1_000_000}
    context.observations[0].result["result"] = json.dumps(state) if serialized else state
    choose, = tools(context)
    with pytest.raises(ModelRetry, match="too large"):
        await choose("obs-1", "Target", candidates())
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
