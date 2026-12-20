# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bounded TypeSafe System One client used by the optional Jev tools."""

import base64
from collections.abc import Callable
from io import BytesIO
import json
import math
import uuid
import warnings

import httpx2
from PIL import Image, ImageOps, UnidentifiedImageError

MODEL = "jev-1.16.0"
MAX_IMAGE_BYTES = 16 * 1024 * 1024
_MAX_PIXELS = 40_000_000
_MAX_REQUEST_BYTES = 25 * 1024 * 1024  # NOCA router limit
_MAX_RESPONSE_BYTES = 1024 * 1024


def _open_image(raw: bytes) -> Image.Image:
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("Invalid image size")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(raw)) as image:
                if image.format not in ("PNG", "JPEG") or getattr(image, "n_frames", 1) != 1:
                    raise ValueError("Expected a still PNG or JPEG")
                if image.width * image.height > _MAX_PIXELS:
                    raise ValueError("Image has too many pixels")
                image.load()
                return ImageOps.exif_transpose(image)
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise ValueError("Invalid image") from exc


def validate_image(raw: bytes) -> None:
    """Reject malformed, animated, or excessively large PNG and JPEG images."""
    _open_image(raw).close()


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
        resized = image.resize(size, Image.Resampling.LANCZOS) if size != image.size else image
        # Strip embedded metadata and normalize unusual JPEG modes (e.g. CMYK).
        with resized.convert("RGBA") as pixels, BytesIO() as output:
            pixels.info.clear()
            pixels.save(output, format="PNG")
            data = output.getvalue()
        if resized is not image:
            resized.close()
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


async def decide(http: httpx2.AsyncClient, url: str, state: dict, questions: dict, *,
                 images: dict[str, bytes] | None = None,
                 reserve: Callable[[], None]) -> tuple[dict | None, int, int]:
    """Ask Jev once; preserve valid token usage even when answers are invalid."""
    try:
        if not isinstance(state, dict) or not isinstance(questions, dict) or not questions:
            return None, 0, 0
        if not images and any(q.get("type") == "box" for q in questions.values()):
            return None, 0, 0
        body = {"model": MODEL, "state": dict(state), "questions": questions}
        if images:
            assets = {}
            for key, raw in images.items():
                if not isinstance(key, str) or not key or key in state:
                    return None, 0, 0
                reference = str(uuid.uuid4())
                body["state"][key] = reference
                assets[reference] = {"type": "image", "format": "png", "data_base64":
                                     base64.b64encode(_prepare_image(raw)).decode("ascii")}
            body["assets"] = assets
        payload = json.dumps(body, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > _MAX_REQUEST_BYTES:
            return None, 0, 0
    except (ValueError, TypeError, OverflowError):
        return None, 0, 0

    headers = {"Content-Type": "application/json"}
    if images:
        headers["TypeSafe-Danger-Zone-Images"] = "true"
    reserve()
    try:
        async with http.stream("POST", url, content=payload, headers=headers) as response:
            if response.status_code != 200:
                return None, 0, 0
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > _MAX_RESPONSE_BYTES:
                    return None, 0, 0
                data.extend(chunk)
        result = json.loads(data)
    except (httpx2.HTTPError, ValueError, RecursionError):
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
