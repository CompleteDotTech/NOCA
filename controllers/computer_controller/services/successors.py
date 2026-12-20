"""Basic same-lane successor capture for the Phase 1 action coordinator."""

from __future__ import annotations

import logging
import traceback
from collections.abc import Callable
from dataclasses import dataclass

from computer_controller.contracts.adapters import AdapterContext, AdapterPlatform
from computer_controller.contracts.base import UnsetType
from computer_controller.contracts.envelopes import WarningObject
from computer_controller.contracts.execution import TransactionExecutionPlan
from computer_controller.contracts.outcomes import (
    DiffStatus,
    SemanticDiff,
    SemanticSuccessorPayload,
    SuccessorSummary,
    VisualDiff,
    VisualSuccessorPayload,
)
from computer_controller.contracts.protocols import (
    Cancellation,
    Clock,
    SemanticStateStore,
    VisualStateStore,
)
from computer_controller.contracts.scalars import Lane
from computer_controller.contracts.states import VisualCaptureQuery
from computer_controller.contracts.stores import (
    SemanticStateRecord,
    StateEvictionEvent,
    StateEvictionReason,
    StateRelationPut,
    StateRelationRecord,
    VisualStateRecord,
)
from computer_controller.services.semantic import (
    SemanticDispatchLease,
    SemanticObservationService,
)
from computer_controller.services.visual_capture import VisualCaptureService


logger = logging.getLogger(__name__)

_TRACEBACK_FRAMES_MAX = 32
_TRACEBACK_CHARS_MAX = 4_096


@dataclass(frozen=True)
class SuccessorCaptureOutcome:
    summary: SuccessorSummary | None
    warnings: tuple[WarningObject, ...]


class _SuccessorUnavailable(RuntimeError):
    pass


class BasicSuccessorService:
    """Capture, publish, and relate one final successor without computing a diff."""

    def __init__(
        self,
        *,
        clock: Clock,
        semantic_state_store: SemanticStateStore,
        visual_state_store: VisualStateStore,
        semantic_service: SemanticObservationService | None = None,
        visual_capture: VisualCaptureService | None = None,
        has_held_input: Callable[[str, str], bool] | None = None,
    ) -> None:
        self._clock = clock
        self._semantic_store = semantic_state_store
        self._visual_store = visual_state_store
        self._semantic_service = semantic_service
        self._visual_capture = visual_capture
        self._has_held_input = has_held_input

    def capture(
        self,
        plan: TransactionExecutionPlan,
        *,
        lease_id: str,
        root_resource_epoch: int,
        desktop_epoch: int | None = None,
        action_index: int,
        cancellation: Cancellation,
        visual_platform: AdapterPlatform | None = None,
        physical_input_token_id: str | None = None,
        base_retention_hold_id: str,
    ) -> SuccessorCaptureOutcome:
        policy = plan.actions[-1].successor_policy
        if not policy.create:
            return SuccessorCaptureOutcome(summary=None, warnings=())
        if policy.lane != plan.base_state.header.lane:
            return self._unavailable("lane_mismatch")
        if self._clock.monotonic_ns() >= plan.context.absolute_deadline_monotonic_ns:
            return self._unavailable("deadline_exceeded")
        try:
            cancellation.checkpoint(plan.context.absolute_deadline_monotonic_ns)
            if policy.lane == Lane.SEMANTIC:
                summary = self._capture_semantic(
                    plan,
                    lease_id=lease_id,
                    resource_epoch=root_resource_epoch,
                    cancellation=cancellation,
                )
                store = self._semantic_store
            else:
                summary = self._capture_visual(
                    plan,
                    lease_id=lease_id,
                    resource_epoch=root_resource_epoch,
                    desktop_epoch=desktop_epoch,
                    action_index=action_index,
                    cancellation=cancellation,
                    visual_platform=visual_platform,
                    physical_input_token_id=physical_input_token_id,
                )
                store = self._visual_store
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            if (
                not isinstance(exc, _SuccessorUnavailable)
                and not self._is_stopped(plan, cancellation)
            ):
                _log_unexpected(plan, exc, stage="capture")
            return self._unavailable(type(exc).__name__)

        stopped = self._checkpoint_after_capture(
            plan,
            cancellation=cancellation,
            store=store,
            summary=summary,
        )
        if stopped is not None:
            return stopped

        relation_values: dict[str, object] = {
            "contract_version": 1,
            "predecessor_state_id": plan.base_state.header.state_id,
            "successor_state_id": summary.state_id,
            "lane": summary.lane,
            "created_at": summary.created_at,
        }
        if summary.lane == Lane.SEMANTIC:
            relation_values["semantic_diff"] = summary.semantic.diff
        else:
            relation_values["visual_diff"] = summary.visual.diff
        try:
            cancellation.checkpoint(
                plan.context.absolute_deadline_monotonic_ns
            )
            store.put_relation(
                StateRelationPut(
                    relation=StateRelationRecord(**relation_values),
                    predecessor_retention_hold_id=base_retention_hold_id,
                )
            )
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            _log_unexpected(plan, exc, stage="relation")
            if self._is_stopped(plan, cancellation):
                return self._discard_successor(
                    plan,
                    store,
                    summary,
                    category=type(exc).__name__,
                )
            return SuccessorCaptureOutcome(
                summary=summary,
                warnings=(
                    WarningObject(
                        code="successor_relation_unavailable",
                        message=(
                            "The successor was retained, but its relation index "
                            "could not be published."
                        ),
                        details={"category": type(exc).__name__[:64]},
                    ),
                ),
            )
        try:
            cancellation.checkpoint(
                plan.context.absolute_deadline_monotonic_ns
            )
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return self._discard_successor(
                plan,
                store,
                summary,
                category=type(exc).__name__,
            )
        return SuccessorCaptureOutcome(summary=summary, warnings=())

    def _capture_semantic(
        self,
        plan: TransactionExecutionPlan,
        *,
        lease_id: str,
        resource_epoch: int,
        cancellation: Cancellation,
    ) -> SuccessorSummary:
        if self._semantic_service is None or not isinstance(
            plan.base_state.semantic,
            SemanticStateRecord,
        ):
            raise _SuccessorUnavailable(
                "semantic successor capture is unavailable"
            )
        policy = plan.actions[-1].successor_policy
        max_nodes = (
            None if isinstance(policy.max_nodes, UnsetType) else policy.max_nodes
        )
        record = self._semantic_service.capture_successor(
            base_state=plan.base_state.semantic,
            root=plan.base_state.root,
            lease=SemanticDispatchLease(
                lease_id=lease_id,
                request_id=plan.context.request_id,
                resource_key=plan.base_state.header.resource_key,
                base_resource_epoch=(
                    plan.base_state.header.resource_epoch
                ),
                resource_epoch=resource_epoch,
            ),
            predecessor_state_id=plan.base_state.header.state_id,
            principal_hash=plan.context.auth.principal_hash,
            absolute_deadline_monotonic_ns=(
                plan.context.absolute_deadline_monotonic_ns
            ),
            cancellation=cancellation,
            max_nodes=max_nodes,
        )
        return SuccessorSummary(
            state_id=record.header.state_id,
            lane=Lane.SEMANTIC,
            created_at=record.header.created_at,
            predecessor_state_id=plan.base_state.header.state_id,
            semantic=SemanticSuccessorPayload(
                counts=record.counts,
                diff=SemanticDiff(
                    status=DiffStatus.NOT_REQUESTED,
                    changes=[],
                ),
            ),
        )

    def _capture_visual(
        self,
        plan: TransactionExecutionPlan,
        *,
        lease_id: str,
        resource_epoch: int,
        desktop_epoch: int | None,
        action_index: int,
        cancellation: Cancellation,
        visual_platform: AdapterPlatform | None,
        physical_input_token_id: str | None,
    ) -> SuccessorSummary:
        if self._visual_capture is None or not isinstance(
            plan.base_state.visual,
            VisualStateRecord,
        ):
            raise _SuccessorUnavailable("visual successor capture is unavailable")
        if visual_platform is None or physical_input_token_id is None:
            raise _SuccessorUnavailable(
                "visual successor capture lacks live input ownership"
            )
        # An interrupted gesture may still have a button or key depressed.
        # Return immediately so the coordinator can release it before any
        # potentially slow compositor queries or capture.
        if self._has_held_input and self._has_held_input(physical_input_token_id, lease_id):
            raise _SuccessorUnavailable("held input requires cleanup")
        remaining_ms = (
            plan.context.absolute_deadline_monotonic_ns
            - self._clock.monotonic_ns()
        ) // 1_000_000
        if remaining_ms < 100:
            raise _SuccessorUnavailable(
                "insufficient successor capture deadline"
            )
        base = plan.base_state.visual
        data = self._visual_capture.capture_successor(
            VisualCaptureQuery(
                root_id=base.header.root_id,
                deadline_ms=min(30_000, int(remaining_ms)),
            ),
            context=AdapterContext(
                contract_version=1,
                request_id=plan.context.request_id,
                transaction_id=plan.transaction_id,
                action_index=action_index,
                absolute_deadline_monotonic_ns=(
                    plan.context.absolute_deadline_monotonic_ns
                ),
                platform=visual_platform,
                provider=plan.actions[-1].provider,
                lease_id=lease_id,
                physical_input_token_id=physical_input_token_id,
            ),
            principal_hash=plan.context.auth.principal_hash,
            root=plan.base_state.root,
            resource_epoch=resource_epoch,
            desktop_epoch=desktop_epoch,
            predecessor_state_id=base.header.state_id,
            cancellation=cancellation,
        )
        state = data.state
        geometry_changed = any(
            (
                getattr(base.geometry, field)
                != getattr(state.geometry, field)
            )
            for field in (
                "image_width_px",
                "image_height_px",
                "capture_bounds_desktop_px",
                "capture_to_desktop_transform",
            )
        )
        return SuccessorSummary(
            state_id=state.header.state_id,
            lane=Lane.VISUAL,
            created_at=state.header.created_at,
            predecessor_state_id=base.header.state_id,
            visual=VisualSuccessorPayload(
                image=state.image,
                geometry=state.geometry,
                cursor=state.cursor,
                diff=VisualDiff(
                    status=DiffStatus.NOT_REQUESTED,
                    geometry_changed=geometry_changed,
                    changed_regions=[],
                ),
            ),
        )

    @staticmethod
    def _unavailable(category: str) -> SuccessorCaptureOutcome:
        return SuccessorCaptureOutcome(
            summary=None,
            warnings=(
                WarningObject(
                    code="successor_unavailable",
                    message="The action outcome is valid, but no successor was retained.",
                    details={"category": category[:64]},
                ),
            ),
        )

    def _checkpoint_after_capture(
        self,
        plan: TransactionExecutionPlan,
        *,
        cancellation: Cancellation,
        store: SemanticStateStore | VisualStateStore,
        summary: SuccessorSummary,
    ) -> SuccessorCaptureOutcome | None:
        try:
            cancellation.checkpoint(
                plan.context.absolute_deadline_monotonic_ns
            )
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return self._discard_successor(
                plan,
                store,
                summary,
                category=type(exc).__name__,
            )
        return None

    def _discard_successor(
        self,
        plan: TransactionExecutionPlan,
        store: SemanticStateStore | VisualStateStore,
        summary: SuccessorSummary,
        *,
        category: str,
    ) -> SuccessorCaptureOutcome:
        warnings = list(self._unavailable(category).warnings)
        try:
            store.evict(
                StateEvictionEvent(
                    state_id=summary.state_id,
                    lane=summary.lane,
                    reason=StateEvictionReason.EXPLICIT_CLEANUP,
                    media_artifact_ids=[],
                )
            )
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            _log_unexpected(plan, exc, stage="rollback")
            warnings.append(
                WarningObject(
                    code="successor_cleanup_incomplete",
                    message=(
                        "The successor was omitted, but its retained state "
                        "could not be removed."
                    ),
                    details={"category": type(exc).__name__[:64]},
                )
            )
        return SuccessorCaptureOutcome(summary=None, warnings=tuple(warnings))

    def _is_stopped(
        self,
        plan: TransactionExecutionPlan,
        cancellation: Cancellation,
    ) -> bool:
        if cancellation.is_cancelled():
            return True
        return (
            self._clock.monotonic_ns()
            >= plan.context.absolute_deadline_monotonic_ns
        )


def _redacted_traceback(exc: BaseException) -> str:
    rendered_frames = []
    for frame in traceback.extract_tb(
        exc.__traceback__,
        limit=_TRACEBACK_FRAMES_MAX,
    ):
        filename = frame.filename.replace("\\", "/").rsplit("/", 1)[-1]
        rendered_frames.append(f"{filename}:{frame.lineno}:{frame.name}")
    rendered = " <- ".join(rendered_frames)
    return rendered[-_TRACEBACK_CHARS_MAX:] or "unavailable"


def _log_unexpected(
    plan: TransactionExecutionPlan,
    exc: BaseException,
    *,
    stage: str,
) -> None:
    logger.error(
        "Unexpected successor failure request_id=%s transaction_id=%s "
        "stage=%s category=%s redacted_traceback=%s",
        plan.context.request_id,
        plan.transaction_id,
        stage[:64],
        type(exc).__name__[:64],
        _redacted_traceback(exc),
    )


__all__ = [
    "BasicSuccessorService",
    "SuccessorCaptureOutcome",
]
