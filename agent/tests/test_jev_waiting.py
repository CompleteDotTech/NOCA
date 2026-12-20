# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic_ai import ModelRetry

from noca_agent.clients import ServiceError
from noca_agent.jev_waiting import tools


def run_async(fn):
    def run():
        asyncio.run(fn())
    return run


def capture(suffix):
    return {"data": {"state": {"screenshot": base64.b64encode(
        b"\x89PNG\r\n\x1a\n" + suffix).decode()}}}


def context():
    source = SimpleNamespace(id="obs-screen", tool="computer", result={})
    download = SimpleNamespace(id="obs-download", tool="browser",
                               result={"session_id": "session", "result": [{"id": "d1"}]},
                               arguments={"command": "downloads"})
    return SimpleNamespace(
        observations=[source, download], threshold=0.9, image=Mock(return_value=b"source"),
        check_cancel=Mock(), pause=AsyncMock(), ask=AsyncMock(),
        clients=SimpleNamespace(interaction=SimpleNamespace(computer=AsyncMock()),
                                browser=AsyncMock(), browser_session_id="session"),
    )


@run_async
async def test_wait_uses_new_screenshots_and_skips_unchanged_inference():
    ctx = context()
    one, two = capture(b"one"), capture(b"two")
    ctx.clients.interaction.computer.side_effect = [one, one, two]
    ctx.ask.side_effect = [{"present": {"noul": 0.01}}, {"present": {"noul": 0.99}}]
    wait, _ = tools(ctx)
    result = await wait("obs-screen", "The spinner is gone", attempts=3)
    assert result == {"status": "condition_observed", "source_observation_id": "obs-screen",
                      "polls": 3, "capture": two}
    assert ctx.ask.await_count == 2
    assert ctx.pause.await_count == 2
    assert ctx.clients.interaction.computer.await_args_list[0].args == ("screenshot",)


@run_async
async def test_wait_uncertainty_and_capture_failure():
    ctx = context()
    ctx.clients.interaction.computer.return_value = capture(b"one")
    ctx.ask.return_value = {"present": {"noul": 0.5}}
    wait, _ = tools(ctx)
    assert (await wait("obs-screen", "Ready"))["status"] == "unknown"
    ctx.clients.interaction.computer.side_effect = ServiceError("lost")
    assert (await wait("obs-screen", "Ready"))["status"] == "unavailable"
    ctx.clients.interaction.computer.side_effect = None
    ctx.clients.interaction.computer.return_value = {"data": {"observation_error": "bad"}}
    assert (await wait("obs-screen", "Ready"))["status"] == "unavailable"


@run_async
async def test_wait_is_bounded_and_cancellable():
    ctx = context()
    ctx.clients.interaction.computer.return_value = capture(b"one")
    ctx.ask.return_value = {"present": {"noul": 0.01}}
    wait, _ = tools(ctx)
    result = await wait("obs-screen", "Ready", attempts=3)
    assert result["status"] == "not_observed"
    assert ctx.ask.await_count == 1
    ctx.pause.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await wait("obs-screen", "Ready", attempts=2)
    with pytest.raises(ModelRetry):
        await wait("obs-screen", "Ready", attempts=6)
    with pytest.raises(ModelRetry):
        await wait("missing", "Ready")


@run_async
async def test_download_status_uses_existing_session_and_no_jev():
    ctx = context()
    ctx.clients.browser.side_effect = [
        {"session_id": "session", "result": {"id": "d1", "status": "in_progress"}},
        {"session_id": "session", "result": {"id": "d1", "status": "completed", "path": "/downloads/report"}},
    ]
    _, wait = tools(ctx)
    result = await wait("obs-download", "d1")
    assert result == {"status": "completed", "source_observation_id": "obs-download",
                      "polls": 2, "path": "/downloads/report"}
    ctx.clients.browser.assert_awaited_with("download_status", download_id="d1")
    ctx.ask.assert_not_awaited()


@run_async
async def test_download_unknown_failed_and_input_validation():
    ctx = context()
    _, wait = tools(ctx)
    ctx.clients.browser.return_value = {"session_id": "session", "result": {"status": "mystery"}}
    assert (await wait("obs-download", "d1"))["status"] == "unknown"
    ctx.clients.browser.return_value = {"session_id": "session", "result": {"status": "failed"}}
    assert (await wait("obs-download", "d1"))["status"] == "failed"
    ctx.clients.browser.side_effect = ServiceError("missing")
    assert (await wait("obs-download", "d1"))["status"] == "unavailable"
    with pytest.raises(ModelRetry):
        await wait("obs-download", "other")
    ctx.clients.browser_session_id = None
    with pytest.raises(ModelRetry):
        await wait("obs-download", "d1")


@run_async
async def test_download_sources_are_specific_and_session_bound():
    ctx = context()
    _, wait = tools(ctx)
    source = ctx.observations[1]
    ctx.clients.browser.return_value = {"session_id": "session", "result": '{"status":"completed","id":"d1","path":"/x"}'}
    source.arguments = {"command": "click"}
    source.result = {"session_id": "session", "result": "Clicked element with index 42 - Download initiated (ID: d1)"}
    assert (await wait("obs-download", "d1"))["path"] == "/x"
    source.arguments = {"command": "downloads"}
    source.result = {"session_id": "session", "result": '[{"download_id":"d1","status":"started"}]'}
    assert (await wait("obs-download", "d1"))["status"] == "completed"
    for result, command in [
        ({"session_id": "old", "result": [{"id": "d1"}]}, "downloads"),
        ({"session_id": "session", "result": [{"url": "d1"}]}, "downloads"),
        ({"session_id": "session", "result": {"id": "d1"}}, "state"),
        ({"session_id": "session", "result": "Other text (ID: d1)"}, "click"),
    ]:
        source.result, source.arguments = result, {"command": command}
        with pytest.raises(ModelRetry):
            await wait("obs-download", "d1")


@run_async
async def test_download_rejects_conflicting_returned_identity_and_only_reports_completed_path():
    ctx = context()
    _, wait = tools(ctx)
    for response in [
        {"session_id": "other", "result": {"status": "completed"}},
        {"session_id": "session", "result": {"status": "completed", "id": "other"}},
        {"session_id": "session", "result": {"status": "completed", "download_id": "other"}},
    ]:
        ctx.clients.browser.return_value = response
        assert (await wait("obs-download", "d1"))["status"] == "unknown"
    ctx.clients.browser.return_value = {"session_id": "session", "result": {"status": "failed", "path": "/old"}}
    assert "path" not in await wait("obs-download", "d1")


def test_profile_and_approval_registration():
    from types import SimpleNamespace
    from noca_agent.config import load_settings
    from noca_agent.executor import NON_EVIDENCE_TOOLS, needs_approval, read_only_call
    from noca_agent.jev import JevContext

    expected = {'computer_use': 'jev_wait_until', 'browser_use': 'jev_wait_download'}
    for enabled in (False, True):
        settings = load_settings(environ={"NOCA_AGENT_JEV__WAITING": str(enabled)})
        clients = SimpleNamespace(settings=settings)
        hooks = SimpleNamespace(clients=clients, observations=[], check_cancel=None, pause=None)
        for profile in ("computer_use", "browser_use", "terminal_use"):
            registered = [tool.__name__ for tool in JevContext(hooks, profile, None).tools()]
            assert registered == ([expected[profile]] if enabled and profile in expected else [])
    for tool in expected.values():
        assert read_only_call(tool, {})
        assert needs_approval(tool, {}) is (tool == "jev_wait_download")
        assert tool not in NON_EVIDENCE_TOOLS
