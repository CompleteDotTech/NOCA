# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import base64
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ToolCallPart

from noca_agent.clients import ServiceError
from noca_agent.config import load_settings
from noca_agent.executor import _Interrupted, _RunHooks
from noca_agent.jev import JevContext
from noca_agent.jev_waiting import tools


def run_async(fn):
    def run():
        asyncio.run(fn())
    return run


def capture(suffix, *, root=None, display=None, generation=1, instance="svc_test", resource_key=None):
    state = {"screenshot": base64.b64encode(b"\x89PNG\r\n\x1a\n" + suffix).decode()}
    if root is not None:
        state["header"] = {"lane": "visual", "root_id": root, "root_generation": generation,
                           "service_instance_id": instance, "resource_key": resource_key or "desktop:test"}
        state["geometry"] = {} if display is None else {"display_id": display}
    return {"data": {"state": state}}


def context():
    async def cancellable(request):
        return await request

    source = SimpleNamespace(id="obs-screen", tool="computer", result=capture(b"source"),
                             arguments={"action": "screenshot"})
    download = SimpleNamespace(id="obs-download", tool="browser",
                               result={"session_id": "session", "result": [{"id": "d1"}]},
                               arguments={"command": "downloads"})
    return SimpleNamespace(
        observations=[source, download], threshold=0.9, image=Mock(return_value=b"source"),
        check_cancel=Mock(), pause=AsyncMock(), ask=AsyncMock(), cancellable=AsyncMock(side_effect=cancellable),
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
    assert ctx.cancellable.await_count == 3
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
async def test_wait_respects_inclusive_confidence_boundaries():
    ctx = context()
    ctx.threshold = 0.93
    ctx.clients.interaction.computer.return_value = capture(b"one")
    wait, _ = tools(ctx)
    for probability, status in [(0.07, "not_observed"), (0.070001, "unknown"), (0.93, "condition_observed")]:
        ctx.ask.return_value = {"present": {"noul": probability}}
        assert (await wait("obs-screen", "Ready", attempts=1))["status"] == status


@run_async
async def test_wait_is_bounded_and_cancellable():
    ctx = context()
    ctx.clients.interaction.computer.return_value = capture(b"one")
    ctx.ask.return_value = {"present": {"noul": 0.10}}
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
async def test_wait_uses_controller_scope_instead_of_redacted_arguments():
    wait_cases = [
        ({"root_id": "[redacted]"}, {"root": "root_window", "resource_key": "window:test:1:1"},
         {"root_id": "root_window"}),
        ({"display_id": "[redacted]"}, {"root": "root_desktop", "display": "HDMI-1"},
         {"display_id": "HDMI-1"}),
        ({"root_id": "[redacted]", "display_id": "[redacted]"}, {"root": "root_desktop", "display": "HDMI-1"},
         {"display_id": "HDMI-1"}),
        ({"root_id": "[redacted]"}, {"root": "root_display", "display": "HDMI-1", "resource_key": "display:test"},
         {"root_id": "root_display"}),
        ({}, {"root": "root_desktop"}, {"root_id": "root_desktop"}),
    ]
    for arguments, metadata, selector in wait_cases:
        ctx = context()
        source = ctx.observations[0]
        source.arguments.update(arguments)
        source.result = capture(b"source", **metadata)
        ctx.clients.interaction.computer.return_value = capture(b"new", **metadata)
        ctx.ask.return_value = {"present": {"noul": 0.99}}
        wait, _ = tools(ctx)
        result = await wait("obs-screen", "Ready")
        assert result["status"] == "condition_observed"
        ctx.clients.interaction.computer.assert_awaited_once_with("screenshot", **selector)
        assert ctx.ask.await_args.kwargs["images"] == {"screen": b"\x89PNG\r\n\x1a\nnew"}

        source.tool, source.arguments, source.result = "jev_wait_until", {}, result
        assert (await wait("obs-screen", "Ready"))["status"] == "condition_observed"
        ctx.clients.interaction.computer.assert_awaited_with("screenshot", **selector)


@run_async
async def test_wait_reuses_retained_parser_and_wait_observations():
    settings = load_settings(environ={"NOCA_AGENT_PARSER__ENABLED": "true", "NOCA_AGENT_JEV__WAITING": "true"})
    with Image.new("RGB", (280, 280), "green") as image, BytesIO() as stream:
        image.save(stream, "PNG")
        raw = stream.getvalue()
    screen = capture(b"", root="root_desktop", display="HDMI-1")
    screen["data"]["state"]["screenshot"] = base64.b64encode(raw).decode()
    for parser_error in (False, True):
        clients = context().clients
        clients.settings = settings
        clients.parse_screenshot = AsyncMock(return_value=capture(b"ignored", root="wrong"))
        clients.interaction.computer.return_value = screen
        with TemporaryDirectory() as directory:
            hooks = _RunHooks(None, Path(directory), clients, None, lambda *_: False)
            ctx = JevContext(hooks, "computer_use", None)
            ctx.ask = AsyncMock(return_value={"present": {"noul": 0.99}})
            wait, = ctx.tools()
            args = {"action": "screenshot", "display_id": "HDMI-1", "root_id": None}
            call = ToolCallPart("computer", args, "source")
            retain = hooks.after_tool_execute(None, call=call, tool_def=None, args=args, result=screen)
            if parser_error:
                clients.parse_screenshot.side_effect = ServiceError("parser_failed")
                with pytest.raises(ModelRetry, match="parser_failed"):
                    await retain
            else:
                await retain
            source, = hooks.observations
            result = await wait(source.id, "Ready")
            assert result["status"] == "condition_observed"
            args = {"observation_id": source.id, "condition": "Ready"}
            await hooks.after_tool_execute(None, call=ToolCallPart("jev_wait_until", args, "wait"),
                                           tool_def=None, args=args, result=result)
            assert (await wait(hooks.observations[-1].id, "Ready"))["status"] == "condition_observed"
            clients.parse_screenshot.assert_awaited_once()
            assert clients.interaction.computer.await_count == 2
            for poll in clients.interaction.computer.await_args_list:
                assert poll.kwargs == {"display_id": "HDMI-1"}
            assert ctx.ask.await_args.kwargs["images"] == {"screen": raw}


@run_async
async def test_step_cancellation_interrupts_in_flight_wait_reads():
    for visual in (True, False):
        ctx = context()
        cancel = asyncio.Event()
        stopped = asyncio.Event()

        async def read(*args, **kwargs):
            cancel.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        ctx.clients.settings = load_settings(environ={})
        hooks = _RunHooks(None, Path("."), ctx.clients, cancel, lambda *_: False)
        ctx.check_cancel = hooks.check_cancel
        ctx.cancellable = JevContext(hooks, "computer_use" if visual else "browser_use", None).cancellable
        ctx.clients.interaction.computer.side_effect = ctx.clients.browser.side_effect = read
        wait, download = tools(ctx)
        pending = wait("obs-screen", "Ready") if visual else download("obs-download", "d1")
        with pytest.raises(_Interrupted):
            await asyncio.wait_for(pending, timeout=1)
        assert stopped.is_set()
        ctx.ask.assert_not_awaited()
        ctx.pause.assert_not_awaited()


@run_async
async def test_wait_stops_with_no_inference_when_capture_scope_changes():
    ctx = context()
    source = ctx.observations[0]
    source.result = capture(b"source", root="root_desktop", display="HDMI-1")
    wait, _ = tools(ctx)
    for refreshed in [
        capture(b"desktop", root="root_desktop"),
        capture(b"unattributed"),
        capture(b"wrong display", root="root_desktop", display="HDMI-2"),
        capture(b"wrong root", root="root_other", display="HDMI-1"),
        capture(b"replaced root", root="root_desktop", display="HDMI-1", generation=2),
        capture(b"new service", root="root_desktop", display="HDMI-1", instance="svc_other"),
    ]:
        ctx.clients.interaction.computer.return_value = refreshed
        assert await wait("obs-screen", "Ready") == {
            "status": "unavailable", "source_observation_id": "obs-screen", "polls": 1}
    ctx.ask.assert_not_awaited()
    assert all(call.kwargs == {"display_id": "HDMI-1"}
               for call in ctx.clients.interaction.computer.await_args_list)


@run_async
async def test_wait_does_not_capture_without_recoverable_source_scope():
    ctx = context()
    source = ctx.observations[0]
    wait, _ = tools(ctx)
    source.arguments["root_id"] = "[redacted]"
    assert (await wait("obs-screen", "Ready"))["polls"] == 0
    for tool in ("browser", "computer_action"):
        source.tool, source.arguments = tool, {}
        assert (await wait("obs-screen", "Ready"))["polls"] == 0
    ctx.clients.interaction.computer.assert_not_awaited()
    ctx.ask.assert_not_awaited()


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
                      "polls": 2, "download_id": "d1", "path": "/downloads/report"}
    ctx.clients.browser.assert_awaited_with("download_status", download_id="d1")
    assert ctx.cancellable.await_count == 2
    ctx.ask.assert_not_awaited()


@run_async
async def test_download_expired_id_stops_and_requests_fresh_observation():
    ctx = context()
    ctx.clients.browser.side_effect = [
        {"session_id": "session", "result": {"id": "d1", "status": "in_progress"}},
        ServiceError("service_http_404"),
    ]
    _, wait = tools(ctx)
    result = await wait("obs-download", "d1")
    assert result == {
        "status": "unavailable", "source_observation_id": "obs-download", "polls": 1,
        "guidance": "Check the browser session and get a fresh downloads observation. "
                    "Verify the intended download before relying on completion.",
    }
    assert ctx.clients.browser.await_count == 2
    ctx.clients.browser.assert_awaited_with("download_status", download_id="d1")
    ctx.pause.assert_awaited_once()


@run_async
async def test_download_missing_id_before_first_sample_never_guesses_a_replacement():
    ctx = context()
    ctx.clients.browser.side_effect = ServiceError("service_http_404")
    _, wait = tools(ctx)
    result = await wait("obs-download", "d1")
    assert result["status"] == "unavailable" and result["polls"] == 0
    assert "fresh downloads" in result["guidance"] and "download_id" not in result
    ctx.clients.browser.assert_awaited_once_with("download_status", download_id="d1")
    ctx.pause.assert_not_awaited()


@run_async
async def test_download_unknown_failed_and_input_validation():
    ctx = context()
    _, wait = tools(ctx)
    ctx.clients.browser.return_value = {"session_id": "session", "result": {"status": "mystery"}}
    assert (await wait("obs-download", "d1"))["status"] == "unknown"
    ctx.clients.browser.return_value = {"session_id": "session", "result": {"id": "d1", "status": "failed"}}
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
        {"session_id": "session", "result": {"status": "completed", "path": "/unbound"}},
        {"session_id": "session", "result": {"status": "completed", "id": "other"}},
        {"session_id": "session", "result": {"status": "completed", "download_id": "other"}},
        {"session_id": "session", "result": {"status": "completed", "id": "d1", "download_id": "other"}},
    ]:
        ctx.clients.browser.return_value = response
        assert await wait("obs-download", "d1") == {
            "status": "unknown", "source_observation_id": "obs-download", "polls": 1}
    ctx.clients.browser.return_value = {
        "session_id": "session", "result": {"download_id": "d1", "status": "failed", "path": "/old"}}
    assert await wait("obs-download", "d1") == {
        "status": "failed", "source_observation_id": "obs-download", "polls": 1, "download_id": "d1"}


@run_async
async def test_download_stops_if_session_changes_during_wait_or_read():
    ctx = context()
    _, wait = tools(ctx)

    async def close_session(_):
        ctx.clients.browser_session_id = None

    ctx.clients.browser.return_value = {"session_id": "session", "result": {"status": "in_progress", "id": "d1"}}
    ctx.pause.side_effect = close_session
    assert (await wait("obs-download", "d1"))["status"] == "unavailable"
    ctx.clients.browser.assert_awaited_once()

    async def finish_in_closed_session(*args, **kwargs):
        await close_session(None)
        return {"session_id": "session", "result": {"status": "completed", "id": "d1", "path": "/old"}}

    ctx.clients.browser_session_id = "session"
    ctx.clients.browser.side_effect = finish_in_closed_session
    assert await wait("obs-download", "d1") == {
        "status": "unavailable", "source_observation_id": "obs-download", "polls": 1}


def test_profile_and_approval_registration():
    from noca_agent.executor import NON_EVIDENCE_TOOLS, needs_approval, read_only_call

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
