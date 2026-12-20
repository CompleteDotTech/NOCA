# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image
import pytest
from pydantic_ai import ModelRetry

from noca_agent.jev_box import tools


def run_async(fn):
    def run():
        asyncio.run(fn())
    return run


def setup():
    buf = BytesIO()
    Image.new("RGB", (200, 100)).save(buf, format="PNG")
    state = {"header": {"state_id": "state-1"},
             "geometry": {"image_width_px": 200, "image_height_px": 100},
             "screenshot": "retained"}
    obs = SimpleNamespace(id="obs-1", tool="computer", arguments={"action": "screenshot"},
                          result={"ok": True, "data": {"state": state}}, artifacts=["retained"])
    answers = {"present": {"noul": .99}, "unique": {"noul": .98},
               "box": {"confidence": .97, "box": {"left": .1, "top": .2, "right": .5, "bottom": .6}}}
    ctx = SimpleNamespace(observations=[obs], threshold=.9, image=lambda *_: buf.getvalue(),
                          ask=AsyncMock(return_value=answers))
    return ctx, obs, state, answers


@run_async
async def test_locates_original_capture_and_batches_questions():
    ctx, obs, state, answers = setup()
    locate, = tools(ctx)
    result = await locate("obs-1", "Save button")
    assert result["box"] == {"left": 20, "top": 20, "right": 100, "bottom": 60}
    assert result["space"] == "capture_px"
    assert result["state_id"] == "state-1" and result["source_observation"] == "obs-1"
    args, kwargs = ctx.ask.call_args
    assert set(args[1]) == {"present", "unique", "box"}
    assert args[0] == {"target": "Save button"} and set(kwargs["images"]) == {"screen"}
    obs.result = {"observation": obs.result, "parser": {}}
    assert (await locate("obs-1", "Save"))["status"] == "located"


@run_async
async def test_uncertain_absent_ambiguous_or_empty_box_abstains():
    ctx, _, _, answers = setup()
    locate, = tools(ctx)
    for question, value in [("present", .89), ("unique", .89), ("box", .89)]:
        key = "confidence" if question == "box" else "noul"
        old = answers[question][key]
        answers[question][key] = value
        assert (await locate("obs-1", "Save"))["status"] == "unknown"
        answers[question][key] = old
    answers["box"]["box"]["right"] = .1
    assert (await locate("obs-1", "Save"))["status"] == "unknown"
    ctx.ask.return_value = None
    assert (await locate("obs-1", "Save"))["status"] == "unknown"


@run_async
async def test_invalid_sources_geometry_and_target():
    ctx, obs, state, _ = setup()
    locate, = tools(ctx)
    for target in (" ", "x" * 301):
        with pytest.raises(ModelRetry):
            await locate("obs-1", target)
    with pytest.raises(ModelRetry):
        await locate("missing", "Save")
    obs.tool = "zoom_screenshot"
    with pytest.raises(ModelRetry):
        await locate("obs-1", "Save")
    obs.tool = "computer"
    obs.arguments = {"action": "screen"}
    with pytest.raises(ModelRetry):
        await locate("obs-1", "Save")
    obs.arguments = {}
    state["geometry"]["image_width_px"] = 201
    with pytest.raises(ModelRetry):
        await locate("obs-1", "Save")
    state["geometry"]["image_width_px"] = 200
    obs.artifacts.append("other")
    with pytest.raises(ModelRetry):
        await locate("obs-1", "Save")
    ctx.ask.assert_not_awaited()


def test_profile_and_approval_registration():
    from types import SimpleNamespace
    from noca_agent.config import load_settings
    from noca_agent.executor import NON_EVIDENCE_TOOLS, needs_approval, read_only_call
    from noca_agent.jev import JevContext

    expected = {'computer_use': 'jev_locate_element'}
    for enabled in (False, True):
        settings = load_settings(environ={"NOCA_AGENT_JEV__BOX": str(enabled)})
        clients = SimpleNamespace(settings=settings)
        hooks = SimpleNamespace(clients=clients, observations=[], check_cancel=None, pause=None)
        for profile in ("computer_use", "browser_use", "terminal_use"):
            registered = [tool.__name__ for tool in JevContext(hooks, profile, None).tools()]
            assert registered == ([expected[profile]] if enabled and profile in expected else [])
    for tool in expected.values():
        assert read_only_call(tool, {})
        assert needs_approval(tool, {}) is False
        assert tool in NON_EVIDENCE_TOOLS
