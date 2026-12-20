# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

"""Let one authenticated caller end a bounded, still-running visual transaction."""

from __future__ import annotations

import asyncio
import logging
import secrets
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar

from computer_controller.contracts.actions import (
    ActionTransactionRequest, ClickAction, HoldKeyAction,
)
from computer_controller.contracts.http import ButtonHold, HoldStarted, HoldStartRequest


logger = logging.getLogger(__name__)


class HoldBusy(Exception):
    pass


class HoldUnavailable(Exception):
    pass


def _transaction(request: HoldStartRequest) -> ActionTransactionRequest:
    hold = request.hold
    if isinstance(hold, ButtonHold):
        # Pause inside one balanced click, so no scheduler or capability
        # checks can delay the release between two separate actions.
        actions = [ClickAction(action="click", target=hold.target, button=hold.button)]
    else:
        actions = [HoldKeyAction(
            action="hold_key", target=hold.target, key=hold.key, duration_ms=request.timeout_ms,
        )]
    # Admission and cleanup share a bounded transaction budget. The hold's
    # shorter timeout includes the compositor's acknowledgement of the press.
    return ActionTransactionRequest(
        state_id=request.state_id, actions=actions, deadline_ms=request.timeout_ms + 3_000,
    )


class _Hold:
    def __init__(self, principal_hash: str, timeout_ms: int, cancellation) -> None:
        self.owner = principal_hash
        self.hold_id = "hold_" + secrets.token_urlsafe(24)
        self.timeout_ms = timeout_ms
        self.cancellation = cancellation
        self._expires_ns = 0
        self._holding = threading.Event()
        self.release = threading.Event()

    def cancel(self) -> None:
        self.cancellation.cancel()
        self.release.set()

    def remaining_ms(self) -> int:
        if not self._holding.is_set() or self.release.is_set():
            return 0
        return max(0, (self._expires_ns - time.monotonic_ns()) // 1_000_000)

    def arm(self, deadline_ns: int) -> int:
        """Bound the native down call as well as the subsequent wait."""
        self._expires_ns = min(deadline_ns, time.monotonic_ns() + self.timeout_ms * 1_000_000)
        return self._expires_ns

    def wait(self, recheck: Callable[[int], None]) -> None:
        """Run only in the dispatch worker, after ledger confirmation."""
        self._holding.set()
        try:
            while True:
                remaining = (self._expires_ns - time.monotonic_ns()) / 1e9
                if remaining <= 0 or self.release.wait(min(remaining, 0.05)):
                    return
                now = time.monotonic_ns()
                if self._expires_ns - now > 50_000_000:
                    recheck(min(self._expires_ns, now + 500_000_000))
        finally:
            self._holding.clear()


# Scoped to the synchronous submit call. Ordinary /actions requests never
# inherit a continuation and cannot consume one by supplying a request field.
current_hold: ContextVar[_Hold | None] = ContextVar("current_hold", default=None)


class HoldService:
    """One slot per controller, reserved on the ASGI event loop before admission."""

    def __init__(self, mutation_service) -> None:
        self._mutations = mutation_service
        self._active: tuple[_Hold, asyncio.Task] | None = None
        self._closed = False

    def _finished(self, task: asyncio.Task) -> None:
        if self._active is not None and self._active[1] is task:
            self._active = None
        if not task.cancelled() and task.exception() is not None:
            logger.error("Input hold worker failed")

    async def start(self, request: HoldStartRequest, *, auth, request_id, cancellation, disconnected):
        if self._closed or self._active is not None:
            raise HoldBusy
        hold = _Hold(auth.principal_hash, request.timeout_ms, cancellation)
        transaction = _transaction(request)

        def submit():
            token = current_hold.set(hold)
            try:
                return self._mutations.submit(
                    transaction, auth=auth, request_id=request_id, trace_id=request_id,
                    cancellation=cancellation, route="/holds/start",
                )
            finally:
                current_hold.reset(token)

        task = asyncio.create_task(asyncio.to_thread(submit))
        self._active = hold, task
        task.add_done_callback(self._finished)
        try:
            while not task.done():
                if await disconnected():
                    hold.cancel()
                    break
                remaining = hold.remaining_ms()
                if remaining:
                    return HoldStarted(status="holding", hold_id=hold.hold_id, remaining_ms=remaining)
                await asyncio.wait({task}, timeout=0.01)
            # Admission refusals and preflight failures carry the same evidence
            # as a regular transaction and must never issue a release handle.
            return await asyncio.shield(task)
        except BaseException:
            hold.cancel()
            raise

    async def release(self, hold_id: str, *, principal_hash: str):
        if self._active is None:
            raise HoldUnavailable
        hold, task = self._active
        if (hold.owner != principal_hash or not secrets.compare_digest(hold.hold_id, hold_id)
                or not hold.remaining_ms()):
            raise HoldUnavailable
        hold.release.set()
        # Client cancellation must not cancel the worker that owns cleanup.
        return await asyncio.shield(task)

    async def shutdown(self) -> None:
        self._closed = True
        if self._active is not None:
            hold, task = self._active
            hold.cancel()
            await asyncio.gather(asyncio.shield(task), return_exceptions=True)
