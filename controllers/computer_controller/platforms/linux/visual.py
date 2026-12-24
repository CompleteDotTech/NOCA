"""Linux visual adapter for X11 and explicitly scoped Hyprland sessions."""

from __future__ import annotations

import os
import shutil
from typing import TYPE_CHECKING, Protocol

from computer_controller.contracts.adapters import (
    AdapterCapabilities,
    AdapterCaptureRequest,
    AdapterCaptureResult,
    AdapterCursorRequest,
    AdapterCursorResult,
    AdapterDispatchResult,
    AdapterEnumerateRootsRequest,
    AdapterEnumerateRootsResult,
    AdapterFocusPreflightFacts,
    AdapterFocusPreflightTarget,
    AdapterGeometryRequest,
    AdapterGeometryResult,
    AdapterKeyboardRequest,
    AdapterKeyboardResult,
    AdapterMethod,
    AdapterPointPreflightFacts,
    AdapterPointerPreflightFacts,
    AdapterPointerPreflightTarget,
    AdapterPointerRequest,
    AdapterReadEvidenceRequest,
    AdapterReleaseInputRequest,
    AdapterReleaseInputResult,
    AdapterSemanticDispatchRequest,
    AdapterSemanticObserveRequest,
    AdapterSemanticResolveRequest,
    AdapterVisualPreflightRequest,
    AdapterVisualPreflightResult,
    AdapterWindowRequest,
    KeyboardOperation,
    NativeEventRecord,
    PointerOperation,
    VisualPreflightCheck,
)
from computer_controller.contracts.base import UnsetType
from computer_controller.contracts.execution import PreconditionStatus
from computer_controller.contracts.outcomes import CleanupResult, CleanupStatus
from computer_controller.contracts.roots import NativeRootDescriptor, RootCapability
from computer_controller.contracts.scalars import (
    AffineTransform,
    IntPoint,
    IntRect,
    Rect,
    RootKind,
    RoundingRule,
)
from computer_controller.contracts.states import (
    CursorMetadata,
    DisplayGeometry,
    ScreenGeometryData,
    VisualGeometry,
)
from computer_controller.contracts.stores import RootRecord
from computer_controller.core.physical_input import (
    HeldInputInventory,
    PhysicalInputSession,
)
from computer_controller.platforms.linux.native import (
    LinuxNativeError,
    NativeRect,
    NativeRoot,
    NativeScreenGeometry,
    _timestamp,
    focus_identity as _focus_identity,
)
from computer_controller.platforms.linux.x11 import (
    X11CoordinateTransform,
    X11Unavailable,
    X11VisualNative,
)
from computer_controller.services import input_controller
from computer_controller.services.visual_capture import VisualCaptureError


if TYPE_CHECKING:
    from computer_controller.platforms.linux.hyprland import HyprlandVisualNative


LINUX_PROVIDER = "linux-x11"
LINUX_INPUT_BACKEND = "xlib_xtest"
LINUX_ROUNDING = RoundingRule.NEAREST_HALF_AWAY_FROM_ZERO


class LinuxVisualAdapterError(RuntimeError):
    pass


class LinuxVisualUnsupported(LinuxVisualAdapterError):
    def __init__(self, capability: str) -> None:
        super().__init__("the Linux visual capability is unavailable")
        self.capability = capability


class PhysicalSessionResolver(Protocol):
    def physical_session(
        self,
        token_id: str,
        lease_id: str,
    ) -> PhysicalInputSession: ...


class LinuxInputExecutor(Protocol):
    def dispatch_pointer(
        self,
        session: PhysicalInputSession,
        request: AdapterPointerRequest,
        trace: input_controller.InputExecutionTrace,
    ) -> None: ...

    def dispatch_keyboard(
        self,
        session: PhysicalInputSession,
        request: AdapterKeyboardRequest,
        trace: input_controller.InputExecutionTrace,
    ) -> None: ...

    def release(
        self,
        session: PhysicalInputSession,
        absolute_deadline_monotonic_ns: int,
    ) -> CleanupResult: ...


class XTestInputExecutor:
    """Translate adapter commands into the sole native-input controller."""

    def __init__(self, native: X11VisualNative) -> None:
        self._native = native

    def dispatch_pointer(
        self,
        session: PhysicalInputSession,
        request: AdapterPointerRequest,
        trace: input_controller.InputExecutionTrace,
    ) -> None:
        operation = request.operation
        if operation == PointerOperation.MOUSE_UP:
            input_controller.execute_mouse_up(
                session,
                button=request.button,
                trace=trace,
            )
            return
        transform = self._native.coordinate_transform(
            request.context.absolute_deadline_monotonic_ns
        )
        try:
            self._dispatch_pointer(
                session,
                request,
                trace,
                transform,
            )
        finally:
            if trace.final_cursor_position is not None:
                trace.final_cursor_position = transform.root_to_desktop(
                    *trace.final_cursor_position
                )

    def _dispatch_pointer(
        self,
        session: PhysicalInputSession,
        request: AdapterPointerRequest,
        trace: input_controller.InputExecutionTrace,
        transform: X11CoordinateTransform,
    ) -> None:
        operation = request.operation
        if operation == PointerOperation.MOVE:
            x, y = self._root_point(transform, request.end_desktop_px)
            input_controller.execute_move(
                session,
                x=x,
                y=y,
                duration_seconds=request.duration_ms / 1000,
                trace=trace,
                required_backend=LINUX_INPUT_BACKEND,
            )
            return
        if operation == PointerOperation.CLICK:
            x, y = self._root_point(transform, request.end_desktop_px)
            input_controller.execute_click(
                session,
                x=x,
                y=y,
                button=request.button,
                count=request.click_count,
                interval_seconds=(
                    0.0
                    if isinstance(request.interval_ms, UnsetType)
                    else request.interval_ms / 1000
                ),
                trace=trace,
                required_backend=LINUX_INPUT_BACKEND,
            )
            return
        if operation == PointerOperation.MOUSE_DOWN:
            x, y = self._root_point(transform, request.end_desktop_px)
            input_controller.execute_mouse_down(
                session,
                x=x,
                y=y,
                button=request.button,
                trace=trace,
                required_backend=LINUX_INPUT_BACKEND,
            )
            return
        if operation == PointerOperation.DRAG:
            start_x, start_y = self._root_point(
                transform,
                request.start_desktop_px,
            )
            end_x, end_y = self._root_point(
                transform,
                request.end_desktop_px,
            )
            input_controller.execute_drag(
                session,
                start_x=start_x,
                start_y=start_y,
                end_x=end_x,
                end_y=end_y,
                duration_seconds=request.duration_ms / 1000,
                button=request.button,
                steps=request.steps,
                trace=trace,
                required_backend=LINUX_INPUT_BACKEND,
            )
            return
        if operation == PointerOperation.SCROLL:
            x, y = self._root_point(transform, request.end_desktop_px)
            input_controller.execute_scroll(
                session,
                x=x,
                y=y,
                delta_x=(
                    0
                    if isinstance(request.scroll_delta_x, UnsetType)
                    else request.scroll_delta_x
                ),
                delta_y=(
                    0
                    if isinstance(request.scroll_delta_y, UnsetType)
                    else request.scroll_delta_y
                ),
                trace=trace,
                required_backend=LINUX_INPUT_BACKEND,
            )
            return
        raise LinuxVisualUnsupported(f"pointer:{operation.value}")

    @staticmethod
    def _root_point(
        transform: X11CoordinateTransform,
        point: IntPoint,
    ) -> tuple[int, int]:
        x, y = transform.desktop_to_root(point.x, point.y)
        if not (0 <= x < transform.root_width and 0 <= y < transform.root_height):
            raise X11Unavailable("desktop_point_outside_x11_root")
        return x, y

    def dispatch_keyboard(
        self,
        session: PhysicalInputSession,
        request: AdapterKeyboardRequest,
        trace: input_controller.InputExecutionTrace,
    ) -> None:
        operation = request.operation
        if operation == KeyboardOperation.TYPE_TEXT:
            input_controller.execute_type_text(
                session,
                text=request.text,
                interval_seconds=request.interval_ms / 1000,
                trace=trace,
                required_backend=LINUX_INPUT_BACKEND,
            )
            return
        if operation == KeyboardOperation.KEY_PRESS:
            input_controller.execute_key_press(
                session,
                key=request.key,
                presses=request.presses,
                interval_seconds=request.interval_ms / 1000,
                trace=trace,
                required_backend=LINUX_INPUT_BACKEND,
            )
            return
        if operation == KeyboardOperation.HOTKEY:
            input_controller.execute_hotkey(
                session,
                keys=list(request.keys),
                trace=trace,
                required_backend=LINUX_INPUT_BACKEND,
            )
            return
        if operation == KeyboardOperation.HOLD_KEY:
            input_controller.execute_hold_key(
                session,
                key=request.key,
                duration_seconds=request.duration_ms / 1000,
                trace=trace,
                required_backend=LINUX_INPUT_BACKEND,
            )
            return
        raise LinuxVisualUnsupported(f"keyboard:{operation.value}")

    def release(
        self,
        session: PhysicalInputSession,
        absolute_deadline_monotonic_ns: int,
    ) -> CleanupResult:
        return session.release(absolute_deadline_monotonic_ns)


class LinuxVisualAdapter:
    """Map native Linux observations to the controller's visual protocol."""

    provider = LINUX_PROVIDER
    display_prefix = "x11:display:"
    pointer_backend = keyboard_backend = LINUX_INPUT_BACKEND

    def __init__(
        self,
        *,
        native: X11VisualNative,
        scheduler: PhysicalSessionResolver | None,
        input_executor: LinuxInputExecutor | None = None,
    ) -> None:
        self._native = native
        self._scheduler = scheduler
        self._input = input_executor or XTestInputExecutor(native)

    def close(self) -> None:
        self._native.close()

    def _input_ready(self, native) -> bool:
        return native.xtest_ready

    def capabilities(self) -> AdapterCapabilities:
        native = self._native.capabilities()
        methods: list[AdapterMethod] = []
        platform_details = dict(native.platform_details)
        values: dict[str, object] = {
            "rounding_rule": LINUX_ROUNDING,
            "platform_details": platform_details,
        }
        if native.capture_ready and native.geometry_ready:
            methods.append(AdapterMethod.CAPTURE_VISUAL)
            values["capture_backend"] = self._native.capture_backend
        if native.geometry_ready:
            methods.append(AdapterMethod.GET_SCREEN_GEOMETRY)
        if native.capture_ready and native.geometry_ready:
            methods.append(AdapterMethod.GET_SYSTEM_CURSOR_POSITION)
        if native.roots_ready and native.geometry_ready:
            methods.append(AdapterMethod.ENUMERATE_ROOTS)
        if native.preflight_ready and native.geometry_ready:
            methods.append(AdapterMethod.PREFLIGHT_VISUAL)
            values["visual_preflight_checks"] = list(VisualPreflightCheck)
        if self._input_ready(native) and self._scheduler is not None:
            methods.extend(
                (
                    AdapterMethod.DISPATCH_VISUAL_POINTER,
                    AdapterMethod.DISPATCH_VISUAL_KEYBOARD,
                    AdapterMethod.RELEASE_HELD_INPUT,
                )
            )
            values["pointer_backend"] = self.pointer_backend
            values["keyboard_backend"] = self.keyboard_backend
        values["methods"] = methods
        return AdapterCapabilities(**values)

    def capture(self, request: AdapterCaptureRequest) -> AdapterCaptureResult:
        self._require_context(request.context)
        self._require_method(AdapterMethod.CAPTURE_VISUAL)
        surface_id = None
        display_id = None
        expected_provider_generation = None
        expected_pid = None
        expected_process_generation = None
        if not isinstance(request.root, UnsetType):
            root = request.root
            self._require_root_provider_generation(root)
            expected_provider_generation = root.provider_generation
            if root.descriptor.kind == RootKind.WINDOW or root.descriptor.transient:
                surface_id = self._window_surface_id(root.native_surface_identity)
                if surface_id is None:
                    raise LinuxVisualUnsupported("capture_visual:root_identity")
                expected_pid, expected_process_generation = (
                    self._expected_process_identity(root)
                )
            else:
                display_id = self._capture_display_id(root)
        elif not isinstance(request.display_id, UnsetType):
            display_id = request.display_id
        try:
            capture = self._native.capture(
                absolute_deadline_monotonic_ns=(
                    request.context.absolute_deadline_monotonic_ns
                ),
                media_type=request.media_type,
                display_id=display_id,
                surface_id=surface_id,
                expected_provider_generation=expected_provider_generation,
                expected_pid=expected_pid,
                expected_process_generation=expected_process_generation,
            )
        except LinuxNativeError as exc:
            # A minimised or unmapped window exists but has no pixels to capture.
            if exc.reason in {"capture_bounds_outside_root", "root_not_visible"}:
                raise VisualCaptureError("The root has no visible screen area.") from exc
            raise
        bounds = capture.bounds
        return AdapterCaptureResult(
            backend=self._native.capture_backend,
            image_bytes=capture.image_bytes,
            media_type=request.media_type,
            geometry=VisualGeometry(
                image_width_px=bounds.width,
                image_height_px=bounds.height,
                capture_origin_desktop_px=IntPoint(x=bounds.x, y=bounds.y),
                capture_bounds_desktop_px=_int_rect(bounds),
                display_scale=capture.scale,
                capture_to_desktop_transform=AffineTransform(
                    a=1,
                    b=0,
                    c=0,
                    d=1,
                    tx=bounds.x,
                    ty=bounds.y,
                ),
                **(
                    {"display_id": capture.display_id}
                    if capture.display_id is not None
                    else {}
                ),
                rounding_rule=LINUX_ROUNDING,
            ),
            cursor=CursorMetadata(
                system_cursor_included=True,
                **({"cursor_position_desktop_px": IntPoint(
                    x=capture.cursor_position[0], y=capture.cursor_position[1],
                )} if capture.cursor_position is not None else {}),
                composition_confirmed=True,
            ),
            captured_at=capture.captured_at,
            **({"focused_window": _focus_identity(capture.focused_window)} if capture.focused_window is not None else {}),
        )

    def get_screen_geometry(
        self,
        request: AdapterGeometryRequest,
    ) -> AdapterGeometryResult:
        self._require_context(request.context)
        self._require_method(AdapterMethod.GET_SCREEN_GEOMETRY)
        geometry = self._native.screen_geometry(
            request.context.absolute_deadline_monotonic_ns
        )
        return AdapterGeometryResult(screen=_screen_geometry(geometry))

    def get_system_cursor_position(
        self,
        request: AdapterCursorRequest,
    ) -> AdapterCursorResult:
        self._require_context(request.context)
        self._require_method(AdapterMethod.GET_SYSTEM_CURSOR_POSITION)
        x, y = self._native.cursor_position(
            request.context.absolute_deadline_monotonic_ns
        )
        return AdapterCursorResult(
            position_desktop_px=IntPoint(x=x, y=y),
            observed_at=_timestamp(),
        )

    def enumerate_roots(
        self,
        request: AdapterEnumerateRootsRequest,
    ) -> AdapterEnumerateRootsResult:
        self._require_context(request.context)
        self._require_method(AdapterMethod.ENUMERATE_ROOTS)
        pid = None if isinstance(request.pid, UnsetType) else request.pid
        generation, roots = self._native.enumerate_roots_with_generation(
            absolute_deadline_monotonic_ns=(
                request.context.absolute_deadline_monotonic_ns
            ),
            include_transient=request.include_transient,
            pid=pid,
        )
        return AdapterEnumerateRootsResult(
            provider_generation=generation,
            roots=[self._root_descriptor(root) for root in roots],
        )

    def preflight_visual(
        self,
        request: AdapterVisualPreflightRequest,
    ) -> AdapterVisualPreflightResult:
        self._require_context(request.context)
        self._require_method(AdapterMethod.PREFLIGHT_VISUAL)
        target = request.target
        self._require_root_provider_generation(target.root)
        if isinstance(target, AdapterPointerPreflightTarget):
            return self._pointer_preflight(request, target)
        if isinstance(target, AdapterFocusPreflightTarget):
            return self._focus_preflight(request, target)
        raise LinuxVisualUnsupported("preflight_visual:target")

    def dispatch_pointer(
        self,
        request: AdapterPointerRequest,
    ) -> AdapterDispatchResult:
        self._require_context(request.context)
        self._require_method(AdapterMethod.DISPATCH_VISUAL_POINTER)
        trace = input_controller.InputExecutionTrace()
        trace.backend_name = self.pointer_backend
        if not _preconditions_pass(request.preconditions):
            return self._pointer_result(
                request,
                trace,
                error_category="precondition_failed",
            )
        try:
            session = self._physical_session(request.context)
            self._input.dispatch_pointer(session, request, trace)
            return self._pointer_result(request, trace)
        except Exception as exc:
            return self._pointer_result(
                request,
                trace,
                error_category=(
                    trace.native_error_category or _exception_category(exc)
                ),
            )

    def dispatch_keyboard(
        self,
        request: AdapterKeyboardRequest,
    ) -> AdapterKeyboardResult:
        self._require_context(request.context)
        self._require_method(AdapterMethod.DISPATCH_VISUAL_KEYBOARD)
        trace = input_controller.InputExecutionTrace()
        trace.backend_name = self.keyboard_backend
        focus_passed = _focus_precheck_passed(request)
        if not _preconditions_pass(request.preconditions) or not focus_passed:
            return self._keyboard_result(
                request,
                trace,
                focus_passed=False,
                error_category="precondition_failed",
            )
        try:
            session = self._physical_session(request.context)
            self._input.dispatch_keyboard(session, request, trace)
            return self._keyboard_result(
                request,
                trace,
                focus_passed=True,
            )
        except Exception as exc:
            return self._keyboard_result(
                request,
                trace,
                focus_passed=True,
                error_category=(
                    trace.native_error_category or _exception_category(exc)
                ),
            )

    def release_held_input(
        self,
        request: AdapterReleaseInputRequest,
    ) -> AdapterReleaseInputResult:
        self._require_context(request.context)
        self._require_method(AdapterMethod.RELEASE_HELD_INPUT)
        try:
            session = self._physical_session(request.context)
        except Exception as exc:
            return AdapterReleaseInputResult(
                cleanup=CleanupResult(
                    status=CleanupStatus.UNKNOWN,
                    released_buttons=[],
                    released_keys=[],
                    attempted=False,
                    error_category=_exception_category(exc),
                )
            )

        inventory_error: str | None = None
        try:
            inventory = session.held_input_inventory()
            if not _held_inventory_matches(request, inventory):
                inventory_error = "held_input_inventory_mismatch"
        except Exception:
            inventory_error = "held_input_inventory_unavailable"

        try:
            cleanup = self._input.release(
                session,
                request.context.absolute_deadline_monotonic_ns,
            )
        except Exception as exc:
            cleanup = CleanupResult(
                status=CleanupStatus.UNKNOWN,
                released_buttons=[],
                released_keys=[],
                attempted=True,
                error_category=_exception_category(exc),
            )
        if inventory_error is not None:
            cleanup = cleanup.model_copy(
                update={"error_category": inventory_error}
            )
        return AdapterReleaseInputResult(cleanup=cleanup)

    def observe_semantic(self, request: AdapterSemanticObserveRequest):
        del request
        raise LinuxVisualUnsupported("observe_semantic")

    def resolve_semantic_target(self, request: AdapterSemanticResolveRequest):
        del request
        raise LinuxVisualUnsupported("resolve_semantic_target")

    def dispatch_semantic(self, request: AdapterSemanticDispatchRequest):
        del request
        raise LinuxVisualUnsupported("dispatch_semantic")

    def read_dispatch_evidence(self, request: AdapterReadEvidenceRequest):
        del request
        raise LinuxVisualUnsupported("read_dispatch_evidence")

    def manage_window(self, request: AdapterWindowRequest):
        del request
        raise LinuxVisualUnsupported("manage_window")

    def _pointer_preflight(
        self,
        request: AdapterVisualPreflightRequest,
        target: AdapterPointerPreflightTarget,
    ) -> AdapterVisualPreflightResult:
        root = target.root
        if root.descriptor.kind in {RootKind.DESKTOP, RootKind.DISPLAY}:
            bounds = self._scope_bounds(
                root,
                request.context.absolute_deadline_monotonic_ns,
            )
            exists = bounds is not None
            return AdapterVisualPreflightResult(
                facts=AdapterPointerPreflightFacts(
                    kind="pointer",
                    root_exists=exists,
                    root_visible=exists,
                    root_minimized=False,
                    **({"current_bounds": _rect(bounds)} if bounds else {}),
                    points=[
                        AdapterPointPreflightFacts(
                            desktop_point=point,
                            inside_root=(
                                bounds is not None
                                and bounds.contains(point.x, point.y)
                            ),
                            **(
                                {"hit_root_id": root.descriptor.root_id}
                                if bounds is not None
                                and bounds.contains(point.x, point.y)
                                else {}
                            ),
                            occluded=False,
                        )
                        for point in target.desktop_points
                    ],
                    observed_at=_timestamp(),
                )
            )
        surface_id = self._window_surface_id(root.native_surface_identity)
        if surface_id is None:
            raise LinuxVisualUnsupported("preflight_visual:root_identity")
        expected_pid, expected_process_generation = (
            self._expected_process_identity(root)
        )
        native = self._native.preflight_window(
            absolute_deadline_monotonic_ns=(
                request.context.absolute_deadline_monotonic_ns
            ),
            surface_id=surface_id,
            points=tuple((point.x, point.y) for point in target.desktop_points),
            expected_provider_generation=root.provider_generation,
            expected_pid=expected_pid,
            expected_process_generation=expected_process_generation,
        )
        current = native.root
        return AdapterVisualPreflightResult(
            facts=AdapterPointerPreflightFacts(
                kind="pointer",
                root_exists=current is not None,
                root_visible=bool(current and current.visible),
                root_minimized=bool(current and current.minimized),
                **(
                    {"current_bounds": _rect(current.bounds)}
                    if current is not None
                    else {}
                ),
                points=[
                    AdapterPointPreflightFacts(
                        desktop_point=point,
                        inside_root=bool(
                            current
                            and current.bounds.contains(point.x, point.y)
                        ),
                        **(
                            {"hit_root_id": root.descriptor.root_id}
                            if fact.hit_surface_id == surface_id
                            else {}
                        ),
                        occluded=fact.occluded,
                        **(
                            {"occluder_class": fact.occluder_class}
                            if fact.occluded and fact.occluder_class
                            else {}
                        ),
                    )
                    for point, fact in zip(
                        target.desktop_points,
                        native.points,
                        strict=True,
                    )
                ],
                observed_at=_timestamp(),
            )
        )

    def _focus_preflight(
        self,
        request: AdapterVisualPreflightRequest,
        target: AdapterFocusPreflightTarget,
    ) -> AdapterVisualPreflightResult:
        root = target.root
        if root.descriptor.kind in {RootKind.DESKTOP, RootKind.DISPLAY}:
            captured = target.focused_window
            matches = False
            if not isinstance(captured, UnsetType):
                surface_id = self._window_surface_id(captured.split("|", 1)[0])
                if surface_id is not None:
                    current = self._native.preflight_window(
                        absolute_deadline_monotonic_ns=request.context.absolute_deadline_monotonic_ns,
                        surface_id=surface_id, points=(),
                        expected_provider_generation=root.provider_generation,
                    )
                    matches = (
                        current.root is not None
                        and current.active_surface_id == surface_id
                        and current.focus_surface_id == surface_id
                        and _focus_identity(current.root) == captured
                    )
            return AdapterVisualPreflightResult(
                facts=AdapterFocusPreflightFacts(
                    kind="focus",
                    **({"active_root_id": root.descriptor.root_id, "focus_root_id": root.descriptor.root_id} if matches else {}),
                    root_exists=(
                        self._scope_bounds(
                            root,
                            request.context.absolute_deadline_monotonic_ns,
                        )
                        is not None
                    ),
                    observed_at=_timestamp(),
                )
            )
        surface_id = self._window_surface_id(root.native_surface_identity)
        if surface_id is None:
            return AdapterVisualPreflightResult(
                facts=AdapterFocusPreflightFacts(
                    kind="focus",
                    root_exists=False,
                    observed_at=_timestamp(),
                )
            )
        expected_pid, expected_process_generation = (
            self._expected_process_identity(root)
        )
        native = self._native.preflight_window(
            absolute_deadline_monotonic_ns=(
                request.context.absolute_deadline_monotonic_ns
            ),
            surface_id=surface_id,
            points=(),
            expected_provider_generation=root.provider_generation,
            expected_pid=expected_pid,
            expected_process_generation=expected_process_generation,
        )
        root_id = root.descriptor.root_id
        return AdapterVisualPreflightResult(
            facts=AdapterFocusPreflightFacts(
                kind="focus",
                root_exists=native.root is not None,
                **(
                    {"active_root_id": root_id}
                    if native.active_surface_id == surface_id
                    else {}
                ),
                **(
                    {"focus_root_id": root_id}
                    if native.focus_surface_id == surface_id
                    else {}
                ),
                observed_at=_timestamp(),
            )
        )

    def _scope_bounds(
        self,
        root: RootRecord,
        absolute_deadline_monotonic_ns: int,
    ) -> NativeRect | None:
        geometry = self._native.screen_geometry(
            absolute_deadline_monotonic_ns,
            expected_provider_generation=root.provider_generation,
        )
        if root.descriptor.kind == RootKind.DESKTOP:
            return geometry.virtual_bounds
        display_id = self._display_id(root.native_surface_identity)
        if display_id is None:
            return None
        display = next(
            (item for item in geometry.displays if item.display_id == display_id),
            None,
        )
        return None if display is None else display.bounds

    def _physical_session(self, context) -> PhysicalInputSession:
        if self._scheduler is None or isinstance(
            context.physical_input_token_id,
            UnsetType,
        ):
            raise LinuxVisualUnsupported("physical_input_token")
        return self._scheduler.physical_session(
            context.physical_input_token_id,
            context.lease_id,
        )

    def _require_root_provider_generation(self, root: RootRecord) -> None:
        if self._native.provider_generation() != root.provider_generation:
            raise X11Unavailable("provider_generation_changed")

    @staticmethod
    def _expected_process_identity(
        root: RootRecord,
    ) -> tuple[int | None, int | None]:
        pid = root.descriptor.pid
        process_generation = root.process_generation
        return (
            None if isinstance(pid, UnsetType) else pid,
            (
                None
                if isinstance(process_generation, UnsetType)
                else process_generation
            ),
        )

    def _pointer_result(
        self,
        request: AdapterPointerRequest,
        trace: input_controller.InputExecutionTrace,
        *,
        error_category: str | None = None,
    ) -> AdapterDispatchResult:
        return AdapterDispatchResult(
            **self._dispatch_values(request.operation.value, trace, error_category),
        )

    def _keyboard_result(
        self,
        request: AdapterKeyboardRequest,
        trace: input_controller.InputExecutionTrace,
        *,
        focus_passed: bool,
        error_category: str | None = None,
    ) -> AdapterKeyboardResult:
        return AdapterKeyboardResult(
            **self._dispatch_values(request.operation.value, trace, error_category),
            normalized_keys=_normalized_keys(request),
            focus_owner_precheck_passed=focus_passed,
            released_keys=[],
        )

    def _dispatch_values(
        self,
        operation: str,
        trace: input_controller.InputExecutionTrace,
        error_category: str | None,
    ) -> dict[str, object]:
        category = error_category or trace.native_error_category
        values: dict[str, object] = {
            "path_name": f"{self.provider}:{trace.backend_name}:{operation}",
            "call_started": trace.call_started,
            "call_returned": trace.call_returned,
            "provider_accepted": trace.provider_accepted,
            "cleanup_status": (
                CleanupStatus.UNKNOWN
                if trace.call_started and not trace.call_returned
                else CleanupStatus.NOT_NEEDED
            ),
            "emitted_event_count": trace.emitted_event_count,
            "emitted_events": [
                NativeEventRecord(
                    kind=event.kind,
                    ordinal=event.ordinal,
                    submitted=event.submitted,
                    timestamp_monotonic_ns=event.timestamp_monotonic_ns,
                )
                for event in trace.emitted_events
            ],
            "emitted_events_truncated": trace.emitted_events_truncated,
            "system_pointer_moved": (
                trace.system_pointer_moved if trace.call_started else False
            ),
        }
        if trace.final_cursor_position is not None:
            values["final_cursor_position"] = IntPoint(
                x=trace.final_cursor_position[0],
                y=trace.final_cursor_position[1],
            )
        if category:
            values["native_error_category"] = category[:128]
        return values

    def _root_descriptor(self, root: NativeRoot) -> NativeRootDescriptor:
        values: dict[str, object] = {
            "provider": self.provider,
            "provider_identity": root.provider_identity,
            "native_surface_identity": root.surface_identity,
            "kind": root.kind,
            "bounds": _rect(root.bounds),
            "active": root.active,
            "focused": root.focused,
            "transient": root.transient,
            "capabilities": [
                RootCapability.VISUAL_OBSERVE,
                RootCapability.VISUAL_ACTION,
            ],
        }
        if root.pid is not None and root.process_generation is not None:
            values["pid"] = root.pid
            values["process_generation"] = root.process_generation
        if root.title is not None:
            values["title"] = root.title
        if root.app_name is not None:
            values["app_name"] = root.app_name
        return NativeRootDescriptor(**values)

    @staticmethod
    def _window_surface_id(surface_identity: str) -> int | None:
        return X11VisualNative.window_surface_id(surface_identity)

    def _capture_display_id(self, root: RootRecord) -> str | None:
        if root.descriptor.kind == RootKind.DESKTOP:
            return None
        if root.descriptor.kind != RootKind.DISPLAY:
            raise LinuxVisualUnsupported("capture_visual:root_kind")
        display_id = self._display_id(root.native_surface_identity)
        if display_id is None:
            raise LinuxVisualUnsupported("capture_visual:display_identity")
        return display_id

    def _display_id(self, surface_identity: str) -> str | None:
        prefix = self.display_prefix
        if not surface_identity.startswith(prefix):
            return None
        value = surface_identity[len(prefix) :]
        return value or None

    def _require_context(self, context) -> None:
        if (
            context.platform.value != "linux"
            or context.provider != self.provider
        ):
            raise LinuxVisualUnsupported("platform_or_provider")

    def _require_method(self, method: AdapterMethod) -> None:
        if method not in self.capabilities().methods:
            raise LinuxVisualUnsupported(method.value)


class HyprlandVisualAdapter(LinuxVisualAdapter):
    """Keep each screenshot, action and lease within its selected outputs."""

    provider = "linux-hyprland"
    display_prefix = "hyprland:display:"
    pointer_backend = input_controller.HyprlandInputExecutor.pointer_backend
    keyboard_backend = input_controller.HyprlandInputExecutor.keyboard_backend

    def __init__(self, *, native: HyprlandVisualNative, scheduler: PhysicalSessionResolver | None):
        self._native = native
        self._scheduler = scheduler
        self._input = input_controller.HyprlandInputExecutor(native)

    def capture_surface_identity(self, display_id: str | UnsetType) -> str:
        if isinstance(display_id, UnsetType):
            display_id = self._native.default_display_id
        if not display_id:
            raise VisualCaptureError("No default Hyprland output configured.")
        return self.display_prefix + display_id

    def _capture_display_id(self, root: RootRecord) -> str:
        from computer_controller.platforms.linux.hyprland import COMBINED_DISPLAY

        if root.descriptor.provider != self.provider:
            raise LinuxVisualUnsupported("hyprland_display_required")
        # Root discovery binds the native desktop identity to the scheduler's
        # Wayland session. Only the explicitly selected desktop root is combined.
        if root.descriptor.kind == RootKind.DESKTOP:
            return COMBINED_DISPLAY
        display_id = super()._capture_display_id(root)
        if display_id is None or display_id == COMBINED_DISPLAY:
            raise LinuxVisualUnsupported("hyprland_display_required")
        return display_id

    def _input_ready(self, native) -> bool:
        from computer_controller.platforms.linux.wayland_devices import input_available

        return native.preflight_ready and shutil.which(
            "wtype", path=self._native.env.get("PATH", os.defpath)
        ) is not None and input_available(self._native.env)

    def _window_surface_id(self, surface_identity: str) -> int | None:
        return self._native.window_surface_id(surface_identity)

    def capture(self, request: AdapterCaptureRequest) -> AdapterCaptureResult:
        try:
            return super().capture(request)
        except (LinuxNativeError, LinuxVisualUnsupported) as exc:
            raise VisualCaptureError("Hyprland capture unavailable for this workspace.") from exc

    def preflight_visual(
        self, request: AdapterVisualPreflightRequest,
    ) -> AdapterVisualPreflightResult:
        self._require_context(request.context)
        target = request.target
        display_id = self._capture_display_id(target.root)
        try:
            result = super().preflight_visual(request)
            if (target.root.descriptor.kind == RootKind.DESKTOP
                    and isinstance(target, AdapterPointerPreflightTarget)):
                # The desktop rectangle can include holes and excluded outputs.
                first, last = target.desktop_points[0], target.desktop_points[-1]
                self._native.check_path(
                    request.context.absolute_deadline_monotonic_ns,
                    display_id=display_id, start=(first.x, first.y), end=(last.x, last.y),
                    expected_provider_generation=target.root.provider_generation,
                )
        except (LinuxNativeError, LinuxVisualUnsupported):
            # A display disappearing after admission is a stale action target.
            if isinstance(target, AdapterFocusPreflightTarget):
                return AdapterVisualPreflightResult(facts=AdapterFocusPreflightFacts(
                    kind="focus", root_exists=False, observed_at=_timestamp(),
                ))
            return AdapterVisualPreflightResult(facts=AdapterPointerPreflightFacts(
                kind="pointer", root_exists=False, root_visible=False, root_minimized=False,
                points=[AdapterPointPreflightFacts(
                    desktop_point=point, inside_root=False, occluded=False,
                ) for point in target.desktop_points],
                observed_at=_timestamp(),
            ))
        facts = result.facts
        generation = target.root.provider_generation
        if isinstance(facts, AdapterFocusPreflightFacts):
            if (facts.root_exists and facts.focus_root_id == target.root.descriptor.root_id
                    and not isinstance(target.focused_window, UnsetType)):
                self._input.bind_preflight(
                    request.context, generation, target.focused_window, display_id=display_id,
                )
        elif facts.root_exists and all(p.inside_root for p in facts.points):
            points = tuple((p.desktop_point.x, p.desktop_point.y) for p in facts.points)
            self._input.bind_preflight(request.context, generation, display_id=display_id, points=points)
        return result


def _preconditions_pass(preconditions) -> bool:
    return all(
        not item.required or item.status == PreconditionStatus.PASSED
        for item in preconditions
    )


def _held_inventory_matches(
    request: AdapterReleaseInputRequest,
    inventory: HeldInputInventory,
) -> bool:
    return (
        tuple(request.buttons) == inventory.buttons
        and tuple(key.lower() for key in request.non_modifier_keys)
        == inventory.non_modifier_keys
        and tuple(key.lower() for key in request.modifier_keys_reverse_order)
        == inventory.modifier_keys_reverse_order
    )


def _focus_precheck_passed(request: AdapterKeyboardRequest) -> bool:
    return any(
        item.required
        and item.kind.value == "focus_owner"
        and item.status == PreconditionStatus.PASSED
        and not isinstance(item.safe_details, UnsetType)
        and item.safe_details.get("focus_root_id")
        == request.expected_focus_root_id
        for item in request.preconditions
    )


def _normalized_keys(request: AdapterKeyboardRequest) -> list[str]:
    if request.operation == KeyboardOperation.TYPE_TEXT:
        return ["text"] if request.text else []
    if request.operation == KeyboardOperation.KEY_PRESS:
        return [request.key.lower()] * request.presses
    if request.operation == KeyboardOperation.HOTKEY:
        return [key.lower() for key in request.keys]
    if request.operation == KeyboardOperation.HOLD_KEY:
        return [request.key.lower()]
    return []


def _exception_category(exc: Exception) -> str:
    if isinstance(exc, LinuxNativeError):
        return exc.reason[:128]
    name = type(exc).__name__
    safe = "".join(character if character.isalnum() else "_" for character in name)
    return (safe or "native_error")[:128]


def _rect(value: NativeRect) -> Rect:
    return Rect(x=value.x, y=value.y, width=value.width, height=value.height)


def _int_rect(value: NativeRect) -> IntRect:
    return IntRect(x=value.x, y=value.y, width=value.width, height=value.height)


def _screen_geometry(value: NativeScreenGeometry) -> ScreenGeometryData:
    return ScreenGeometryData(
        virtual_screen_bounds_desktop_px=_int_rect(value.virtual_bounds),
        displays=[
            DisplayGeometry(
                display_id=item.display_id,
                bounds_desktop_px=_int_rect(item.bounds),
                scale=item.scale,
                primary=item.primary,
            )
            for item in value.displays
        ],
        coordinate_unit="desktop_px",
    )


__all__ = [
    "HyprlandVisualAdapter",
    "LINUX_INPUT_BACKEND",
    "LINUX_PROVIDER",
    "LinuxInputExecutor",
    "LinuxVisualAdapter",
    "LinuxVisualAdapterError",
    "LinuxVisualUnsupported",
    "PhysicalSessionResolver",
    "XTestInputExecutor",
]
