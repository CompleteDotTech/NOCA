# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image
from pydantic_ai import ModelRetry
import pytest

from noca_agent.jev_change import tools


def png(color, *, compression=0, size=(2, 2)):
    out = BytesIO()
    Image.new("RGBA", size, color).save(out, format="PNG", compress_level=compression)
    return out.getvalue()


def run(before, after, answers=None, **kwargs):
    images = {"first": before, "second": after}
    def image(identifier, index):
        if identifier not in images:
            raise ModelRetry("Missing observation")
        return images[identifier]
    ctx = SimpleNamespace(image=image, ask=AsyncMock(return_value=answers), threshold=0.9)
    result = asyncio.run(tools(ctx)[0]("first", "second", **kwargs))
    return result, ctx


def test_identical_decoded_pixels_skip_jev():
    result, ctx = run(png("red", compression=0), png("red", compression=9), condition="Button enabled")
    assert result["change"] == "unchanged"
    assert result["condition_observed"] == "no"
    assert result["basis"] == "identical_pixels"
    ctx.ask.assert_not_awaited()


def test_differing_pixels_batch_questions_and_cite_sources():
    before, after = png("red"), png("blue")
    result, ctx = run(before, after, {"meaningful": {"noul": 0.95}, "condition": {"noul": 0.03}},
                      condition="Button enabled", before_artifact_index=0, after_artifact_index=1)
    assert result == {"before_observation_id": "first", "after_observation_id": "second",
                      "before_artifact_index": 0, "after_artifact_index": 1,
                      "basis": "jev", "change": "meaningful", "condition_observed": "no"}
    args, kwargs = ctx.ask.await_args
    assert args[0] == {"condition": "Button enabled"}
    assert set(args[1]) == {"meaningful", "condition"}
    assert kwargs["images"] == {"before_screen": before, "after_screen": after}


def test_cosmetic_and_uncertain_answers():
    before, after = png("red"), png("blue")
    result, _ = run(before, after, {"meaningful": {"noul": 0.05}, "condition": {"noul": 0.5}}, condition="Text changed")
    assert result["change"] == "cosmetic"
    assert result["condition_observed"] == "uncertain"
    result, _ = run(before, after, {"meaningful": {"noul": 0.5}})
    assert result["change"] == "uncertain"
    result, _ = run(before, after, None, condition="Text changed")
    assert result["change"] == result["condition_observed"] == "uncertain"


def test_different_dimensions_and_alpha_trigger_assessment():
    for after in (png("red", size=(3, 2)), png((255, 0, 0, 0))):
        result, ctx = run(png("red"), after)
        assert result["change"] == "uncertain"
        ctx.ask.assert_awaited_once()


def test_input_validation_and_missing_observation():
    ctx = SimpleNamespace(image=lambda *_: (_ for _ in ()).throw(ModelRetry("Missing observation")),
                          ask=AsyncMock(), threshold=0.9)
    tool = tools(ctx)[0]
    for kwargs in ({"condition": " "}, {"condition": "x" * 501}, {"before_artifact_index": -1},
                   {"after_artifact_index": True}):
        with pytest.raises(ModelRetry):
            asyncio.run(tool("first", "second", **kwargs))
    with pytest.raises(ModelRetry):
        asyncio.run(tool("first", "missing"))
    ctx.ask.assert_not_awaited()


def test_profile_and_approval_registration():
    from types import SimpleNamespace
    from noca_agent.config import load_settings
    from noca_agent.executor import NON_EVIDENCE_TOOLS, needs_approval, read_only_call
    from noca_agent.jev import JevContext

    expected = {'computer_use': 'jev_screen_change', 'browser_use': 'jev_screen_change'}
    for enabled in (False, True):
        settings = load_settings(environ={"NOCA_AGENT_JEV__CHANGE": str(enabled)})
        clients = SimpleNamespace(settings=settings)
        hooks = SimpleNamespace(clients=clients, observations=[], check_cancel=None, pause=None)
        for profile in ("computer_use", "browser_use", "terminal_use"):
            registered = [tool.__name__ for tool in JevContext(hooks, profile, None).tools()]
            assert registered == ([expected[profile]] if enabled and profile in expected else [])
    for tool in expected.values():
        assert read_only_call(tool, {})
        assert needs_approval(tool, {}) is False
        assert tool in NON_EVIDENCE_TOOLS
