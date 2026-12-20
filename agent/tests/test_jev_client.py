# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import base64
import gzip
from io import BytesIO
import json
from struct import pack

import httpx2
from PIL import Image, PngImagePlugin
import pytest

from noca_agent import jev_client
from noca_agent.jev_client import decide, validate_image


@pytest.mark.parametrize(("probability", "threshold", "expected"), [
    (0.1, 0.9, True),
    (0.33, 0.67, True),
    (0.33000000000000007, 0.67, False),
    (0, 1.0, True),
    (1e-18, 1.0, False),
])
def test_confidently_negative(probability, threshold, expected):
    assert jev_client.confidently_negative(probability, threshold) is expected


def image(size=(400, 300), fmt="PNG"):
    output = BytesIO()
    Image.new("RGB", size, "red").save(output, fmt)
    return output.getvalue()


def run(handler, state, questions, *, images=None, reserve=lambda: None, timeout=5):
    async def call():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler), timeout=timeout) as client:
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


def test_truncated_exif_is_rejected_before_reservation():
    raw = BytesIO()
    Image.new("RGB", (400, 300)).save(raw, "PNG", exif=b"II*\x00")
    with pytest.raises(ValueError):
        validate_image(raw.getvalue())

    def unexpected(*args):
        pytest.fail("unexpected reservation or request")

    assert run(unexpected, {}, {"q": {"type": "noul"}}, images={"screen": raw.getvalue()},
               reserve=unexpected) == (None, 0, 0)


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


def test_invalid_questions_and_oversized_requests_do_not_reserve(monkeypatch):
    monkeypatch.setattr(jev_client, "_MAX_REQUEST_BYTES", 4096)

    def unexpected(*args):
        pytest.fail("unexpected reservation or request")

    valid = {"q": {"type": "noul"}}
    nested = []
    state = {"nested": nested}
    for _ in range(1500):
        child = []
        nested.append(child)
        nested = child
    for request_state, questions in [
        ({}, {"q": []}),
        ({}, {"q": {"type": "score"}}),
        ({}, {"q": {"type": "choice", "criteria": {1: "one", "2": "two"}}}),
        ({"text": "é" * 2100}, valid),
        ({"text": "\ud800"}, valid),
        (state, valid),
    ]:
        assert run(unexpected, request_state, questions, reserve=unexpected) == (None, 0, 0)


def test_normalization_rejects_apng_and_rotates_exif():
    animated = BytesIO()
    # Include a single animation frame, which Pillow reports as one frame.
    metadata = PngImagePlugin.PngInfo()
    metadata.add(b"acTL", pack(">II", 1, 0))
    metadata.add(b"fcTL", pack(">IIIIIHHBB", 0, 400, 300, 0, 0, 1, 10, 0, 0))
    Image.new("RGB", (400, 300), "red").save(animated, "PNG", pnginfo=metadata)
    with pytest.raises(ValueError, match="still PNG or JPEG"):
        validate_image(animated.getvalue())

    raw = BytesIO()
    orientation = Image.Exif()
    orientation[0x0112] = 6
    Image.new("RGB", (400, 300), "red").save(raw, "JPEG", exif=orientation)

    def handler(request):
        body = json.loads(request.content)
        asset = body["assets"][body["state"]["screen"]]
        with Image.open(BytesIO(base64.b64decode(asset["data_base64"]))) as prepared:
            assert prepared.size == (300, 400)
            assert not prepared.getexif()
        return response({"q": {"type": "noul", "noul": 0.95}})

    assert run(handler, {}, {"q": {"type": "noul"}}, images={"screen": raw.getvalue()})[1:] == (9, 3)


@pytest.mark.parametrize("transparent", [None, 32768])
def test_preparation_preserves_grayscale_range_and_exact_transparency(transparent):
    raw = BytesIO()
    with Image.new("I;16", (400, 300)) as image16:
        image16.putpixel((1, 0), 32768)
        image16.putpixel((2, 0), 32769)
        image16.putpixel((3, 0), 65535)
        image16.save(raw, "PNG", transparency=transparent)

    with Image.open(BytesIO(jev_client._prepare_image(raw.getvalue()))) as prepared:
        assert prepared.mode == ("RGB" if transparent is None else "RGBA")
        with prepared.convert("RGBA") as pixels:
            assert pixels.getpixel((0, 0)) == (0, 0, 0, 255)
            assert pixels.getpixel((1, 0)) == (128, 128, 128, 255 if transparent is None else 0)
            assert pixels.getpixel((2, 0)) == (128, 128, 128, 255)
            assert pixels.getpixel((3, 0)) == (255, 255, 255, 255)


def test_rejects_compressed_or_ambiguous_responses():
    questions = {"q": {"type": "noul"}}
    answer = (b'{"model":"jev-1.16.0","answers":{"q":{"type":"noul","noul":0.2,"noul":0.95}},'
              b'"usage":{"input_tokens":9,"output_tokens":3}}')
    assert run(lambda request: httpx2.Response(200, content=answer), {}, questions) == (None, 0, 0)

    def handler(request):
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx2.Response(200, content=gzip.compress(answer), headers={"Content-Encoding": "gzip"})

    assert run(handler, {}, questions) == (None, 0, 0)


def test_deadline_covers_response_stream_and_charges_once():
    events = []

    class SlowStream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"model":'
            await asyncio.Event().wait()

        async def aclose(self):
            events.append("closed")

    def handler(request):
        events.append("post")
        return httpx2.Response(200, stream=SlowStream())

    assert run(handler, {}, {"q": {"type": "noul"}}, timeout=0.05,
               reserve=lambda: events.append("reserve")) == (None, 0, 0)
    assert events == ["reserve", "post", "closed"]
