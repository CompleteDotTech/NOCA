# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Step-scoped access to advisory decisions, without controller credentials."""
from __future__ import annotations

from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic_ai import ModelRetry, RunUsage

from . import jev_waiting
from .jev_client import MAX_IMAGE_BYTES, MODEL, decide, validate_image
from .visual_tools import select_artifact

if TYPE_CHECKING:
    from .executor import _RunHooks


class JevContext:
    """Use the executor's own budget, cancellation, observation list and audit sink."""

    def __init__(self, hooks: _RunHooks, profile: str, usage: RunUsage):
        self.hooks = hooks
        self.profile = profile
        self.usage = usage
        self.clients = hooks.clients
        self.settings = self.clients.settings.jev
        self.threshold = self.settings.threshold
        self.observations = hooks.observations
        self.check_cancel = hooks.check_cancel
        self.pause = hooks.pause

    def image(self, observation_id: str, artifact_index: int | None = None) -> bytes:
        """Accept only an executor-created image from the current step."""
        self.check_cancel()
        observation = next((o for o in self.observations if o.id == observation_id), None)
        if observation is None or observation.tool not in {
                "computer", "computer_action", "browser", "jev_wait_until"}:
            raise ModelRetry("Use an original screenshot observation from this step.")
        if not observation.artifacts:
            raise ModelRetry("The cited observation has no screenshot.")
        index, path = select_artifact(observation, artifact_index)
        image = Path(path)
        if (image.parent != self.hooks.artifacts or image.stem != f"{observation_id}-{index}"
                or observation.artifact_media_type(path) not in {"image/png", "image/jpeg"}):
            raise ModelRetry("Select a retained screenshot from this step.")
        try:
            if image.is_symlink() or not image.is_file():
                raise ValueError
            with image.open("rb") as handle:
                raw = handle.read(MAX_IMAGE_BYTES + 1)
            validate_image(raw)
            return raw
        except (OSError, ValueError):
            raise ModelRetry("The screenshot is missing, too large or invalid. Observe again.") from None

    async def ask(self, state: dict, questions: dict, *, images: dict[str, bytes] | None = None) -> dict | None:
        """One reserved request per batch. Leave room for the next executor turn."""
        self.check_cancel()
        hooks = self.hooks
        if hooks.limit is not None and hooks.requests + 1 >= hooks.limit:
            hooks.emit("jev_skipped", reason="request_budget")
            return None

        request_id = uuid4().hex
        sent = False

        def reserve():
            nonlocal sent
            hooks.reserve_vision()
            sent = True
            hooks.emit("jev_request", decision_id=request_id, model=MODEL,
                       questions=len(questions), images=len(images or {}))

        start = monotonic()
        answers, inputs, outputs = await decide(
            self.clients.jev_http, f"http://{self.settings.router_host}:8090/v1/systemone",
            state, questions, images=images, reserve=reserve,
        )
        if sent:
            self.usage.incr(RunUsage(requests=1, input_tokens=inputs, output_tokens=outputs,
                                     details={"jev_input_tokens": inputs, "jev_output_tokens": outputs}))
            hooks.emit("jev_response", decision_id=request_id, model=MODEL, valid=answers is not None,
                       input_tokens=inputs, output_tokens=outputs, elapsed_ms=round((monotonic() - start) * 1000))
        else:
            hooks.emit("jev_skipped", reason="invalid_payload")
        self.check_cancel()
        return answers

    def tools(self) -> list:
        """Offer only explicitly enabled tools appropriate to this profile."""
        tools = []
        if self.settings.waiting:
            visual, download = jev_waiting.tools(self)
            if self.profile == "computer_use":
                tools.append(visual)
            elif self.profile == "browser_use":
                tools.append(download)
        return tools
