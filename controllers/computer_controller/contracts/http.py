"""Strict request contracts for Phase 1 canonical convenience routes."""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import ConfigDict, Field, model_validator

from .actions import (
    Action,
    ClickAction,
    DragAction,
    HoldKeyAction,
    HotkeyAction,
    KeyName,
    KeyPressAction,
    MovePointerAction,
    ScrollAction,
    ScrollDirection,
    TypeTextAction,
    action_lanes,
)
from .base import UNSET, Omittable, StrictModel
from .scalars import IdempotencyKey, Lane, MouseButton, RunId, StateId
from .targets import FocusedTarget, SemanticRefTarget, VisualPointerTarget
from .verification import Expectation


class CanonicalAdapterRequest(StrictModel):
    state_id: StateId
    run_id: Omittable[RunId] = Field(default_factory=lambda: UNSET)
    idempotency_key: Omittable[IdempotencyKey] = Field(default_factory=lambda: UNSET)
    deadline_ms: Annotated[int, Field(ge=100, le=120_000)] = 30_000
    expect: Omittable[Expectation] = Field(default_factory=lambda: UNSET)


class ActionConvenienceRequest(CanonicalAdapterRequest):
    confidence: Omittable[Annotated[float, Field(ge=0, le=1)]] = Field(
        default_factory=lambda: UNSET
    )


class ButtonHold(StrictModel):
    action: Literal["mouse_down"]
    target: VisualPointerTarget
    button: MouseButton = MouseButton.LEFT


class KeyHold(StrictModel):
    action: Literal["hold_key"]
    target: FocusedTarget
    key: KeyName


HoldId = Annotated[str, Field(pattern=r"^hold_[A-Za-z0-9_-]{32}$")]


class HoldStartRequest(StrictModel):
    state_id: StateId
    hold: Annotated[Union[ButtonHold, KeyHold], Field(discriminator="action")]
    timeout_ms: Annotated[int, Field(ge=100, le=5_000)] = 2_000


class HoldStarted(StrictModel):
    status: Literal["holding"]
    hold_id: HoldId
    remaining_ms: Annotated[int, Field(ge=1, le=5_000)]


class HoldReleaseRequest(StrictModel):
    hold_id: HoldId


class AccessibilityActionRequest(CanonicalAdapterRequest):
    action: Action

    @model_validator(mode="after")
    def require_semantic_action(self):
        if action_lanes(self.action) != frozenset({Lane.SEMANTIC}):
            raise ValueError("accessibility action requires a semantic target")
        return self


class MouseClickRequest(ActionConvenienceRequest):
    target: Union[SemanticRefTarget, VisualPointerTarget]
    button: MouseButton = MouseButton.LEFT
    count: Annotated[int, Field(ge=1, le=3)] = 1
    interval_ms: Annotated[int, Field(ge=0, le=10_000)] = 100


class MouseMoveToRequest(ActionConvenienceRequest):
    target: VisualPointerTarget
    duration_ms: Annotated[int, Field(ge=0, le=120_000)] = 0


class MouseDragRequest(ActionConvenienceRequest):
    model_config = ConfigDict(populate_by_name=True)

    from_: VisualPointerTarget = Field(alias="from", serialization_alias="from")
    to: VisualPointerTarget
    button: MouseButton = MouseButton.LEFT
    duration_ms: Annotated[int, Field(ge=0, le=120_000)] = 800
    steps: Annotated[int, Field(ge=1, le=10_000)] = 20


class MouseScrollRequest(ActionConvenienceRequest):
    target: Union[SemanticRefTarget, VisualPointerTarget]
    direction: ScrollDirection
    amount: Annotated[int, Field(ge=1, le=10_000)]


class KeyboardTypeRequest(ActionConvenienceRequest):
    target: Union[SemanticRefTarget, FocusedTarget]
    text: Annotated[str, Field(max_length=65_536)]
    interval_ms: Annotated[int, Field(ge=0, le=10_000)] = 0
    replace: bool = False


class KeyboardKeyPressRequest(ActionConvenienceRequest):
    target: FocusedTarget
    key: KeyName
    presses: Annotated[int, Field(ge=1, le=1_000)] = 1
    interval_ms: Annotated[int, Field(ge=0, le=10_000)] = 0


class KeyboardHotkeyRequest(ActionConvenienceRequest):
    target: FocusedTarget
    keys: Annotated[list[KeyName], Field(min_length=1, max_length=32)]


class KeyboardKeyDownUpRequest(ActionConvenienceRequest):
    target: FocusedTarget
    key: KeyName
    duration_ms: Annotated[int, Field(ge=1, le=120_000)]


CanonicalMutationRequest = Union[
    AccessibilityActionRequest,
    MouseClickRequest,
    MouseMoveToRequest,
    MouseDragRequest,
    MouseScrollRequest,
    KeyboardTypeRequest,
    KeyboardKeyPressRequest,
    KeyboardHotkeyRequest,
    KeyboardKeyDownUpRequest,
]


__all__ = [
    "AccessibilityActionRequest",
    "CanonicalAdapterRequest",
    "CanonicalMutationRequest",
    "HoldReleaseRequest",
    "HoldStarted",
    "HoldStartRequest",
    "KeyboardHotkeyRequest",
    "KeyboardKeyDownUpRequest",
    "KeyboardKeyPressRequest",
    "KeyboardTypeRequest",
    "MouseClickRequest",
    "MouseDragRequest",
    "MouseMoveToRequest",
    "MouseScrollRequest",
]
