"""Canonical Phase 1 mutation routes and thin convenience adapters."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from computer_controller.api.context import (
    request_auth,
    request_cancellation,
    require_scope,
)
from computer_controller.api.json_body import strict_body_openapi, strict_json_body
from computer_controller.api.responses import ERROR_RESPONSES, ApiError
from computer_controller.contracts.actions import ActionTransactionRequest
from computer_controller.contracts.envelopes import ErrorEnvelope, SuccessEnvelope
from computer_controller.contracts.errors import ErrorCode
from computer_controller.contracts.execution import (
    CoordinatorCompleted,
    CoordinatorRejected,
)
from computer_controller.contracts.http import (
    AccessibilityActionRequest,
    HoldReleaseRequest,
    HoldStarted,
    HoldStartRequest,
    KeyboardHotkeyRequest,
    KeyboardKeyDownUpRequest,
    KeyboardKeyPressRequest,
    KeyboardTypeRequest,
    MouseClickRequest,
    MouseDragRequest,
    MouseMoveToRequest,
    MouseScrollRequest,
)
from computer_controller.contracts.outcomes import ActionTransactionData
from computer_controller.contracts.scalars import Lane
from computer_controller.services.canonical_adapters import (
    canonical_action_transaction,
)
from computer_controller.services.holds import HoldBusy, HoldUnavailable


router = APIRouter(tags=["actions"])


def _request_id(request: Request) -> str:
    return request.state.request_id


def _require_action_scope(
    http_request: Request,
    request: ActionTransactionRequest,
) -> None:
    lanes = request.compatible_lanes()
    if len(lanes) == 1:
        require_scope(http_request, f"computer.act.{next(iter(lanes)).value}")


def _submit(
    http_request: Request,
    request: ActionTransactionRequest,
    route: str,
):
    _require_action_scope(http_request, request)
    request_id = _request_id(http_request)
    result = http_request.app.state.mutation_service.submit(
        request,
        auth=request_auth(http_request),
        request_id=request_id,
        trace_id=request_id,
        cancellation=request_cancellation(http_request),
        route=route,
    )
    return _transaction_response(result, request_id)


def _transaction_response(result, request_id: str):
    if isinstance(result, CoordinatorCompleted):
        envelope = SuccessEnvelope[ActionTransactionData](
            ok=True,
            request_id=request_id,
            data=result.data,
            warnings=list(result.warnings),
        )
        return JSONResponse(
            content=envelope.to_wire(),
            headers={"X-Request-Id": request_id},
        )
    if not isinstance(result, CoordinatorRejected):
        raise TypeError("mutation service returned an incompatible result")
    envelope = ErrorEnvelope(
        ok=False,
        request_id=request_id,
        error=result.error,
    )
    from computer_controller.contracts.errors import error_http_status

    return JSONResponse(
        status_code=error_http_status(result.error.code),
        content=envelope.to_wire(),
        headers={"X-Request-Id": request_id},
    )


@router.post(
    "/actions",
    response_model=SuccessEnvelope[ActionTransactionData],
    response_model_exclude_unset=True,
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(ActionTransactionRequest),
)
def action_transaction(
    request: Annotated[
        ActionTransactionRequest,
        Depends(strict_json_body(ActionTransactionRequest)),
    ],
    http_request: Request,
):
    return _submit(http_request, request, "/actions")


def _adapter(http_request: Request, request, route: str):
    canonical = canonical_action_transaction(request)
    return _submit(http_request, canonical, route)


def _holds(request: Request):
    holds = request.app.state.holds
    if holds is None:
        raise ApiError(
            ErrorCode.UNSUPPORTED_CAPABILITY, "This provider does not support input holds.",
            {"capability": "input_holds", "provider": "visual"},
        )
    return holds


@router.post(
    "/holds/start",
    response_model=SuccessEnvelope[HoldStarted] | SuccessEnvelope[ActionTransactionData],
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(HoldStartRequest),
)
async def start_hold(
    request: Annotated[HoldStartRequest, Depends(strict_json_body(HoldStartRequest))],
    http_request: Request,
):
    """Hold one Hyprland input until owner release or timeout. Only holding issues a handle."""
    auth = require_scope(http_request, "computer.act.visual")
    request_id = _request_id(http_request)
    try:
        result = await _holds(http_request).start(
            request, auth=auth, request_id=request_id,
            cancellation=request_cancellation(http_request),
            disconnected=http_request.is_disconnected,
        )
    except HoldBusy:
        raise ApiError(
            ErrorCode.RESOURCE_CONFLICT, "An input hold is already in progress.",
            {"resource_keys": ["desktop"]},
            retryable=True,
        ) from None
    if isinstance(result, HoldStarted):
        envelope = SuccessEnvelope[HoldStarted](ok=True, request_id=request_id, data=result, warnings=[])
        return JSONResponse(content=envelope.to_wire(), headers={"Cache-Control": "no-store"})
    return _transaction_response(result, request_id)


@router.post(
    "/holds/release",
    response_model=SuccessEnvelope[ActionTransactionData],
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(HoldReleaseRequest),
)
async def release_hold(
    request: Annotated[HoldReleaseRequest, Depends(strict_json_body(HoldReleaseRequest))],
    http_request: Request,
):
    """Release this principal's active input and return the original transaction outcome."""
    auth = require_scope(http_request, "computer.act.visual")
    try:
        result = await _holds(http_request).release(request.hold_id, principal_hash=auth.principal_hash)
    except HoldUnavailable:
        raise ApiError(
            ErrorCode.INVALID_TARGET, "No matching input hold is active.",
            {"target_kind": "input_hold", "reason": "not_active"},
        ) from None
    return _transaction_response(result, _request_id(http_request))


@router.post(
    "/accessibility/action",
    response_model=SuccessEnvelope[ActionTransactionData],
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(AccessibilityActionRequest),
)
def accessibility_action(
    request: Annotated[
        AccessibilityActionRequest,
        Depends(strict_json_body(AccessibilityActionRequest)),
    ],
    http_request: Request,
):
    require_scope(http_request, "computer.act.semantic")
    return _adapter(http_request, request, "/accessibility/action")


@router.post(
    "/mouse/click",
    response_model=SuccessEnvelope[ActionTransactionData],
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(MouseClickRequest),
)
def mouse_click(
    request: Annotated[
        MouseClickRequest,
        Depends(strict_json_body(MouseClickRequest)),
    ],
    http_request: Request,
):
    return _adapter(http_request, request, "/mouse/click")


@router.post(
    "/mouse/moveTo",
    response_model=SuccessEnvelope[ActionTransactionData],
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(MouseMoveToRequest),
)
def mouse_move_to(
    request: Annotated[
        MouseMoveToRequest,
        Depends(strict_json_body(MouseMoveToRequest)),
    ],
    http_request: Request,
):
    require_scope(http_request, "computer.act.visual")
    return _adapter(http_request, request, "/mouse/moveTo")


@router.post(
    "/mouse/drag",
    response_model=SuccessEnvelope[ActionTransactionData],
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(MouseDragRequest),
)
def mouse_drag(
    request: Annotated[
        MouseDragRequest,
        Depends(strict_json_body(MouseDragRequest)),
    ],
    http_request: Request,
):
    require_scope(http_request, "computer.act.visual")
    return _adapter(http_request, request, "/mouse/drag")


@router.post(
    "/mouse/scroll",
    response_model=SuccessEnvelope[ActionTransactionData],
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(MouseScrollRequest),
)
def mouse_scroll(
    request: Annotated[
        MouseScrollRequest,
        Depends(strict_json_body(MouseScrollRequest)),
    ],
    http_request: Request,
):
    return _adapter(http_request, request, "/mouse/scroll")


@router.post(
    "/keyboard/type",
    response_model=SuccessEnvelope[ActionTransactionData],
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(KeyboardTypeRequest),
)
def keyboard_type(
    request: Annotated[
        KeyboardTypeRequest,
        Depends(strict_json_body(KeyboardTypeRequest)),
    ],
    http_request: Request,
):
    return _adapter(http_request, request, "/keyboard/type")


@router.post(
    "/keyboard/keyPress",
    response_model=SuccessEnvelope[ActionTransactionData],
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(KeyboardKeyPressRequest),
)
def keyboard_key_press(
    request: Annotated[
        KeyboardKeyPressRequest,
        Depends(strict_json_body(KeyboardKeyPressRequest)),
    ],
    http_request: Request,
):
    require_scope(http_request, "computer.act.visual")
    return _adapter(http_request, request, "/keyboard/keyPress")


@router.post(
    "/keyboard/hotkey",
    response_model=SuccessEnvelope[ActionTransactionData],
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(KeyboardHotkeyRequest),
)
def keyboard_hotkey(
    request: Annotated[
        KeyboardHotkeyRequest,
        Depends(strict_json_body(KeyboardHotkeyRequest)),
    ],
    http_request: Request,
):
    require_scope(http_request, "computer.act.visual")
    return _adapter(http_request, request, "/keyboard/hotkey")


@router.post(
    "/keyboard/keyDownUp",
    response_model=SuccessEnvelope[ActionTransactionData],
    responses=ERROR_RESPONSES,
    openapi_extra=strict_body_openapi(KeyboardKeyDownUpRequest),
)
def keyboard_key_down_up(
    request: Annotated[
        KeyboardKeyDownUpRequest,
        Depends(strict_json_body(KeyboardKeyDownUpRequest)),
    ],
    http_request: Request,
):
    require_scope(http_request, "computer.act.visual")
    return _adapter(http_request, request, "/keyboard/keyDownUp")


__all__ = ["router"]
