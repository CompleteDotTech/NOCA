# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import base64
from io import BytesIO
import json

import httpx2
from PIL import Image
import pytest

from noca_agent.jev_client import decide, validate_image


def image(size=(400, 300), fmt="PNG"):
    output = BytesIO()
    Image.new("RGB", size, "red").save(output, fmt)
    return output.getvalue()


def run(handler, state, questions, *, images=None, reserve=lambda: None):
    async def call():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
            return await decide(client, "https://example.test/v1/systemone", state, questions,
                                images=images, reserve=reserve)
    return asyncio.run(call())


def response(answers, usage=None):
    return httpx2.Response(200, json={"model": "jev-1.16.0", "answers": answers, "usage": usage or
                                      {"input_tokens": 9, "output_tokens": 3}})


def test_request_and_image_preparation():
    calls = []
    questions = {"present": {"type": "noul", "instructions": "in `screen`?"}}
    raw = image((2000, 1000), "JPEG")

    def handler(request):
        calls.append("post")
        body = json.loads(request.content)
        assert body["model"] == "jev-1.16.0"
        assert body["questions"] == questions
        assert request.headers["TypeSafe-Danger-Zone-Images"] == "true"
        asset = body["assets"][body["state"]["screen"]]
        assert asset["type"] == "image" and asset["format"] == "png"
        with Image.open(BytesIO(base64.b64decode(asset["data_base64"]))) as prepared:
            assert prepared.size == (1568, 784)
        return response({"present": {"type": "noul", "noul": 0.95}})

    original = {"text": "example"}
    assert run(handler, original, questions, images={"screen": raw},
               reserve=lambda: calls.append("reserve")) == (
                   {"present": {"type": "noul", "noul": 0.95}}, 9, 3)
    assert original == {"text": "example"}
    assert calls == ["reserve", "post"]


def test_choice_and_box_and_missing_image_header():
    questions = {"kind": {"type": "choice", "criteria": {"a": "A", "b": "B"}},
                 "loc": {"type": "box"}}
    answers = {"kind": {"type": "choice", "choice": "a", "confidence": 0.9,
                        "probabilities": {"a": 0.9, "b": 0.1}},
               "loc": {"type": "box", "confidence": 0.9,
                       "box": {"left": 0.1, "right": 0.8, "top": 0.2, "bottom": 0.7}}}
    def handler(request):
        assert request.headers["TypeSafe-Danger-Zone-Images"] == "true"
        return response(answers)
    images = {"screen": image()}
    assert run(handler, {}, questions) == (None, 0, 0)
    assert run(handler, {}, questions, images=images) == (answers, 9, 3)
    answers["loc"]["box"]["right"] = 0.05
    assert run(handler, {}, questions, images=images) == (None, 9, 3)
    answers["loc"]["box"]["right"] = 0.8
    answers["kind"]["probabilities"]["b"] = True
    assert run(handler, {}, questions, images=images) == (None, 9, 3)


def test_bad_image_and_collisions_do_not_reserve():
    calls = []
    handler = lambda request: pytest.fail("unexpected request")
    question = {"q": {"type": "noul"}}
    for state, raw in [({}, b"not an image"), ({}, image((3000, 100))),
                       ({"screen": "occupied"}, image())]:
        assert run(handler, state, question, images={"screen": raw},
                   reserve=lambda: calls.append(1)) == (None, 0, 0)
    assert calls == []
    with pytest.raises(ValueError):
        validate_image(b"broken")
    validate_image(image())


def test_reserve_exception_propagates():
    def reserve():
        raise RuntimeError("budget")
    with pytest.raises(RuntimeError, match="budget"):
        run(lambda request: pytest.fail("unexpected request"), {},
            {"q": {"type": "noul"}}, reserve=reserve)


def test_untrusted_response_and_transport_failures():
    questions = {"q": {"type": "noul"}}
    for answer in [{"type": "noul", "noul": True}, {"type": "noul", "noul": 1.2},
                   {"type": "choice", "noul": 0.2}]:
        assert run(lambda req: response({"q": answer}), {}, questions) == (None, 9, 3)
    assert run(lambda req: httpx2.Response(200, content=b"x" * (1024 * 1024 + 1)),
               {}, questions) == (None, 0, 0)
    assert run(lambda req: httpx2.Response(503), {}, questions) == (None, 0, 0)
    def fail(req):
        raise httpx2.ConnectError("offline", request=req)
    assert run(fail, {}, questions) == (None, 0, 0)
