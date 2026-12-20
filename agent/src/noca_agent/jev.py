# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Step-scoped access to advisory decisions, without controller credentials."""
from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Coroutine
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from pydantic_ai import ModelRetry, RunUsage

from . import jev_waiting
from .jev_client import MAX_IMAGE_BYTES, MODEL, decide, validate_image
from .visual_tools import select_artifact

if TYPE_CHECKING:
    from .executor import Observation, _RunHooks


_T = TypeVar("_T")


class _PredictionBudgetReserved(Exception):
    """A pending Jev batch can no longer leave room for a prediction."""


def _controller_digest(value: Any, path: str) -> str | None:
    """Find the Computer Interaction image paired with this exact saved path."""
    if isinstance(value, dict):
        if value.get("screenshot") == path and isinstance(value.get("image"), dict):
            return value["image"].get("sha256")
        value = value.values()
    elif not isinstance(value, list):
        return None
    for child in value:
        digest = _controller_digest(child, path)
        if digest is not None:
            return digest
    return None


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

    async def cancellable(self, operation: Coroutine[Any, Any, _T]) -> _T:
        """Run an operation until it completes or the step is interrupted."""
        cancel = self.hooks.cancel
        if cancel is None:
            return await operation

        caller = asyncio.current_task()

        async def run() -> _T:
            # A queued stop can arrive between creating this task and dispatch.
            try:
                if caller is not None and caller.cancelling():
                    raise asyncio.CancelledError
                self.check_cancel()
            except BaseException:
                operation.close()
                raise
            return await operation

        work = asyncio.create_task(run())
        interrupted = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait((work, interrupted), return_when=asyncio.FIRST_COMPLETED)
            self.check_cancel()
            return work.result()
        finally:
            work.cancel()
            interrupted.cancel()
            await asyncio.gather(work, interrupted, return_exceptions=True)

    def _artifact(self, observation_id: str, artifact_index: int | None) -> tuple[int, Path, Observation]:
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
        return index, image, observation

    def artifact_index(self, observation_id: str, artifact_index: int | None = None) -> int:
        """Resolve the index of the chosen screenshot without opening it."""
        index, _, _ = self._artifact(observation_id, artifact_index)
        return index

    def image(self, observation_id: str, artifact_index: int | None = None) -> bytes:
        """Accept only an executor-created image from the current step."""
        _, image, observation = self._artifact(observation_id, artifact_index)
        try:
            if image.is_symlink() or not image.is_file():
                raise ValueError
            with image.open("rb") as handle:
                raw = handle.read(MAX_IMAGE_BYTES + 1)
            digest = getattr(observation, "artifact_sha256", {}).get(str(image))
            if digest is None and observation.tool != "browser":
                digest = _controller_digest(observation.result, str(image))
            if digest is not None and hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError
            validate_image(raw)
            return raw
        except (OSError, ValueError):
            raise ModelRetry("The screenshot is missing, too large or invalid. Observe again.") from None

    async def ask(self, state: dict, questions: dict, *, images: dict[str, bytes] | None = None) -> dict | None:
        """One reserved request per batch. Leave room for the next executor turn."""
        self.check_cancel()
        hooks = self.hooks

        if hooks.substeps >= hooks.substep_limit:
            hooks.emit("jev_skipped", reason="substep_budget")
            return None

        def budget_available() -> bool:
            local = hooks.limit is None or hooks.requests + 1 < hooks.limit
            return local and (hooks.may_request_jev is None or hooks.may_request_jev())

        if not budget_available():
            hooks.emit("jev_skipped", reason="request_budget")
            return None

        request_id = uuid4().hex
        sent = False

        def reserve():
            nonlocal sent
            if not budget_available():
                raise _PredictionBudgetReserved()
            hooks.reserve_vision()
            sent = True
            hooks.emit("jev_request", decision_id=request_id, model=MODEL,
                       questions=len(questions), images=len(images or {}))

        answers: dict | None = None
        inputs = outputs = 0

        async def request() -> None:
            nonlocal answers, inputs, outputs
            answers, inputs, outputs = await decide(
                self.clients.jev_http, f"http://{self.settings.router_host}:8090/v1/systemone",
                state, questions, images=images, reserve=reserve,
            )

        start = monotonic()
        try:
            await self.cancellable(request())
        except _PredictionBudgetReserved:
            hooks.emit("jev_skipped", reason="request_budget")
            return None
        finally:
            if sent:
                self.usage.incr(RunUsage(requests=1, input_tokens=inputs, output_tokens=outputs,
                                         details={"jev_input_tokens": inputs, "jev_output_tokens": outputs}))
                hooks.emit("jev_response", decision_id=request_id, model=MODEL, valid=answers is not None,
                           input_tokens=inputs, output_tokens=outputs, elapsed_ms=round((monotonic() - start) * 1000))
        if not sent:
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
