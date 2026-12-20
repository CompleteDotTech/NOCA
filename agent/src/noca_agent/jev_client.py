# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bounded TypeSafe System One client used by the optional Jev tools."""

import asyncio
import base64
from collections.abc import Callable
from decimal import Decimal
from io import BytesIO
import json
import math
import struct
import uuid
import warnings

import httpx2
from PIL import Image, ImageOps, UnidentifiedImageError

MODEL = "jev-1.16.0"
MAX_IMAGE_BYTES = 16 * 1024 * 1024
_MAX_PIXELS = 40_000_000
_MAX_REQUEST_BYTES = 25 * 1024 * 1024  # NOCA router limit
_MAX_RESPONSE_BYTES = 1024 * 1024


def confidently_negative(probability: float, threshold: float) -> bool:
    """Compare the negative probability inclusively at the configured decimal threshold."""
    return Decimal(str(probability)) <= 1 - Decimal(str(threshold))


def _open_image(raw: bytes) -> Image.Image:
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("Invalid image size")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(raw), formats=("PNG", "JPEG")) as image:
                if image.get_format_mimetype() == "image/apng" or getattr(image, "n_frames", 1) != 1:
                    raise ValueError("Expected a still PNG or JPEG")
                if image.width * image.height > _MAX_PIXELS:
                    raise ValueError("Image has too many pixels")
                image.load()
                return ImageOps.exif_transpose(image)
    except (UnidentifiedImageError, OSError, SyntaxError, struct.error, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise ValueError("Invalid image") from exc


def validate_image(raw: bytes) -> None:
    """Reject malformed, animated, or excessively large PNG and JPEG images."""
    _open_image(raw).close()


def image_pixels(image: Image.Image) -> Image.Image:
    """Normalize decoded PNG or JPEG pixels to RGB or RGBA for Jev."""
    if image.mode != "I;16":
        return image.convert("RGBA" if image.has_transparency_data else "RGB")

    # Pillow clips 16-bit grayscale at 255 when converting directly to RGB.
    with image.point(lambda value: value / 257 + 0.5) as scaled:
        scaled.info.pop("transparency", None)
        pixels = scaled.convert("RGB")
    if image.has_transparency_data:
        # Match the original sample before rounding it down to eight bits.
        opacity = [255] * 65536
        opacity[image.info["transparency"]] = 0
        with image.convert("I") as samples, samples.point(opacity, mode="L") as alpha:
            pixels.putalpha(alpha)
    return pixels


def _prepare_image(raw: bytes) -> bytes:
    with _open_image(raw) as image:
        width, height = image.size
        lower = 280 / min(width, height)
        upper = 1568 / max(width, height)
        if lower > upper:
            raise ValueError("Image aspect ratio cannot fit provider dimensions")
        scale = min(max(1.0, lower), upper)
        size = (min(1568, max(280, round(width * scale))),
                min(1568, max(280, round(height * scale))))
        # Normalize before resizing so packed, palette and high-bit-depth inputs
        # also use the requested resampling filter.
        with image_pixels(image) as pixels, BytesIO() as output:
            pixels.info.clear()
            if size == pixels.size:
                pixels.save(output, format="PNG")
            else:
                with pixels.resize(size, Image.Resampling.LANCZOS) as resized:
                    resized.save(output, format="PNG")
            data = output.getvalue()
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError("Prepared image is too large")
        return data


def _probability(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= 1 and math.isfinite(value))


def _answers(answers: object, questions: dict) -> dict | None:
    if not isinstance(answers, dict) or answers.keys() != questions.keys():
        return None
    for name, question in questions.items():
        answer = answers[name]
        if not isinstance(question, dict) or not isinstance(answer, dict):
            return None
        kind = question.get("type")
        if answer.get("type") != kind:
            return None
        if kind == "noul":
            if not _probability(answer.get("noul")):
                return None
        elif kind == "choice":
            criteria, probabilities = question.get("criteria"), answer.get("probabilities")
            if (not isinstance(criteria, dict) or not criteria or
                not isinstance(probabilities, dict) or probabilities.keys() != criteria.keys() or
                not isinstance(answer.get("choice"), str) or answer["choice"] not in criteria or
                not all(_probability(p) for p in probabilities.values()) or
                not math.isclose(sum(probabilities.values()), 1.0, abs_tol=0.01) or
                probabilities[answer["choice"]] < max(probabilities.values()) or
                not _probability(answer.get("confidence"))):
                return None
        elif kind == "box":
            box = answer.get("box")
            if (not isinstance(box, dict) or not all(_probability(box.get(k)) for k in
                    ("left", "right", "top", "bottom")) or
                box["left"] >= box["right"] or box["top"] >= box["bottom"] or
                not _probability(answer.get("confidence"))):
                return None
        else:
            return None
    return answers


def _valid_questions(questions: dict, has_images: bool) -> bool:
    for name, question in questions.items():
        if not isinstance(name, str) or not name or not isinstance(question, dict):
            return False
        kind = question.get("type")
        if kind == "noul":
            continue
        if kind == "box" and has_images and "criteria" not in question:
            continue
        if kind == "choice":
            criteria = question.get("criteria")
            if (isinstance(criteria, dict) and 2 <= len(criteria) <= 255
                    and all(isinstance(option, str) and option for option in criteria)):
                continue
        return False
    return True


def _encode_request(body: dict) -> bytes:
    payload = bytearray()
    encoder = json.JSONEncoder(allow_nan=False, ensure_ascii=False, separators=(",", ":"))
    for part in encoder.iterencode(body):
        chunk = part.encode("utf-8")
        if len(payload) + len(chunk) > _MAX_REQUEST_BYTES:
            raise ValueError("Request is too large")
        payload.extend(chunk)
    return bytes(payload)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Repeated response field")
    return result


async def decide(http: httpx2.AsyncClient, url: str, state: dict, questions: dict, *,
                 images: dict[str, bytes] | None = None,
                 reserve: Callable[[], None]) -> tuple[dict | None, int, int]:
    """Ask Jev once; preserve valid token usage even when answers are invalid."""
    try:
        if not isinstance(state, dict) or not isinstance(questions, dict) or not questions:
            return None, 0, 0
        if images is not None and not isinstance(images, dict):
            return None, 0, 0
        if not _valid_questions(questions, bool(images)):
            return None, 0, 0
        body = {"model": MODEL, "state": dict(state), "questions": questions}
        payload = _encode_request(body)
        if images:
            assets = {}
            bytes_used = len(payload)
            for key, raw in images.items():
                if not isinstance(key, str) or not key or key in state:
                    return None, 0, 0
                reference = str(uuid.uuid4())
                encoded = base64.b64encode(_prepare_image(raw)).decode("ascii")
                bytes_used += len(encoded)
                if bytes_used > _MAX_REQUEST_BYTES:
                    return None, 0, 0
                body["state"][key] = reference
                assets[reference] = {"type": "image", "format": "png", "data_base64": encoded}
            body["assets"] = assets
            payload = _encode_request(body)
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None, 0, 0

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
    }
    if images:
        headers["TypeSafe-Danger-Zone-Images"] = "true"
    reserve()
    try:
        # The service client applies the same timeout to each HTTP phase. Also
        # bound the full exchange, including a slowly streamed response.
        async with asyncio.timeout(http.timeout.read):
            async with http.stream("POST", url, content=payload, headers=headers) as response:
                if response.status_code != 200:
                    return None, 0, 0
                if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
                    return None, 0, 0
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > _MAX_RESPONSE_BYTES:
                        return None, 0, 0
                    data.extend(chunk)
        result = json.loads(data, object_pairs_hook=_unique_object)
    except (httpx2.HTTPError, TimeoutError, ValueError, RecursionError):
        return None, 0, 0
    if not isinstance(result, dict) or result.get("model") != MODEL:
        return None, 0, 0
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return None, 0, 0
    input_tokens, output_tokens = usage.get("input_tokens"), usage.get("output_tokens")
    if any(type(n) is not int or n < 0 for n in (input_tokens, output_tokens)):
        return None, 0, 0
    return _answers(result.get("answers"), questions), input_tokens, output_tokens
