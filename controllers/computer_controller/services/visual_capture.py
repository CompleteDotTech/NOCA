"""Platform-neutral visual capture normalization and state publication."""

from __future__ import annotations

import base64
import hashlib
import io
import math
import warnings
from datetime import datetime, timedelta, timezone

from PIL import Image, UnidentifiedImageError

from computer_controller.contracts.adapters import (
    AdapterCaptureRequest,
    AdapterCaptureResult,
    AdapterContext,
    AdapterMethod,
)
from computer_controller.contracts.base import UnsetType
from computer_controller.contracts.config import RuntimeConfig
from computer_controller.contracts.protocols import (
    Cancellation,
    Clock,
    VisualAdapter,
    VisualStateStore,
)
from computer_controller.contracts.roots import RootCapability
from computer_controller.contracts.scalars import (
    AffineTransform,
    Lane,
    Point,
    Rect,
    RootKind,
)
from computer_controller.contracts.states import (
    ArtifactPayload,
    ImageMediaType,
    InlinePayload,
    StateHeader,
    VisualCaptureData,
    VisualCaptureQuery,
    VisualGeometry,
    VisualStateSummary,
)
from computer_controller.contracts.stores import (
    RootLifecycle,
    RootRecord,
    StateEvictionEvent,
    StateEvictionReason,
    StateStorePut,
    VisualStateRecord,
)
from computer_controller.core.artifacts import BaseArtifactStore
from computer_controller.core.identities import OpaqueIdAuthority
from computer_controller.core.resource_lifecycle import root_resource_key
from computer_controller.core.states import estimate_state_bytes
from computer_controller.core.visual_transforms import (
    VisualTransformError,
    apply_transform,
    invert_transform,
)


class VisualCaptureError(RuntimeError):
    pass


class VisualCaptureUnsupported(VisualCaptureError):
    pass


class VisualCaptureRequestError(VisualCaptureError):
    """The query itself is invalid (a client error, not a capture failure)."""

    def __init__(self, message: str, field: str) -> None:
        super().__init__(message)
        self.field = field


class VisualCapturePayloadError(VisualCaptureError):
    pass


class VisualCaptureService:
    """Create one immutable base visual state from an admitted adapter capture."""

    def __init__(
        self,
        *,
        adapter: VisualAdapter,
        state_store: VisualStateStore,
        artifact_store: BaseArtifactStore | None,
        identities: OpaqueIdAuthority,
        clock: Clock,
        config: RuntimeConfig,
    ) -> None:
        self._adapter = adapter
        self._state_store = state_store
        self._artifact_store = artifact_store
        self._identities = identities
        self._clock = clock
        self._config = config

    def capture(
        self,
        query: VisualCaptureQuery,
        *,
        context: AdapterContext,
        principal_hash: str,
        root: RootRecord,
        resource_epoch: int,
        desktop_epoch: int | None = None,
        predecessor_state_id: str | None = None,
        cancellation: Cancellation | None = None,
    ) -> VisualCaptureData:
        self._validate_admission(
            query,
            context=context,
            principal_hash=principal_hash,
            root=root,
            resource_epoch=resource_epoch,
        )
        scoped_display = context.provider == "linux-hyprland" and root.descriptor.kind == RootKind.DISPLAY
        if scoped_display and (type(desktop_epoch) is not int or desktop_epoch < 0):
            raise VisualCaptureError("display capture lacks a desktop epoch")
        capabilities = self._adapter.capabilities()
        if AdapterMethod.CAPTURE_VISUAL not in capabilities.methods:
            raise VisualCaptureUnsupported("visual capture is not advertised")
        if isinstance(capabilities.capture_backend, UnsetType):
            raise VisualCaptureUnsupported("capture backend is not advertised")
        self._checkpoint(cancellation, context)

        # Preserve the admitted root's generation for a scoped display even
        # when the caller explicitly named that same output.
        if isinstance(query.display_id, UnsetType) or "scoped_display_ids" in capabilities.platform_details:
            adapter_request = AdapterCaptureRequest(
                context=context,
                root=root,
                media_type=query.media_type,
                include_system_cursor=True,
            )
        else:
            adapter_request = AdapterCaptureRequest(
                context=context,
                display_id=query.display_id,
                media_type=query.media_type,
                include_system_cursor=True,
            )
        result = self._adapter.capture(adapter_request)
        self._checkpoint(cancellation, context)
        geometry = self._normalize_result(
            result,
            query=query,
            request=adapter_request,
            expected_backend=capabilities.capture_backend,
            expected_rounding=capabilities.rounding_rule,
        )
        self._checkpoint(cancellation, context)

        state_id = self._identities.new_state_id(principal_hash)
        created_at = self._clock.wall_timestamp()
        expires_at = _add_milliseconds(
            created_at,
            self._config.visual_state_ttl_ms,
        )
        digest = hashlib.sha256(result.image_bytes).hexdigest()
        image = self._image_payload(
            result,
            principal_hash=principal_hash,
            state_id=state_id,
            expires_at=expires_at,
            digest=digest,
        )
        try:
            self._checkpoint(cancellation, context)
        except BaseException:
            self._delete_artifact(image)
            raise
        record_values: dict[str, object] = {
            "root_bounds": result.root_bounds if not isinstance(result.root_bounds, UnsetType) else root.descriptor.bounds,
            "focused_window": result.focused_window,
            "contract_version": 1,
            "header": StateHeader(
                state_id=state_id,
                lane=Lane.VISUAL,
                root_id=root.descriptor.root_id,
                root_generation=root.descriptor.root_generation,
                resource_key=root_resource_key(root),
                resource_epoch=resource_epoch,
                created_at=created_at,
                expires_at=expires_at,
                service_instance_id=self._identities.service_instance_id,
            ),
            "principal_hash": principal_hash,
            "image": image,
            "geometry": geometry,
            "capture_backend": result.backend,
            "cursor": result.cursor,
            "estimated_bytes": 0,
        }
        if scoped_display:
            record_values["desktop_epoch"] = desktop_epoch
        if predecessor_state_id is not None:
            record_values["predecessor_state_id"] = predecessor_state_id
        record = VisualStateRecord(
            **record_values,
        )
        estimated_bytes = estimate_state_bytes(record)
        if isinstance(image, ArtifactPayload):
            estimated_bytes += image.decoded_bytes
        record = record.model_copy(update={"estimated_bytes": estimated_bytes})
        try:
            self._state_store.put(StateStorePut(record=record))
        except BaseException:
            self._delete_artifact(image)
            raise
        try:
            self._checkpoint(cancellation, context)
        except BaseException:
            self._discard_record(record)
            raise
        return VisualCaptureData(state=_summary(record))

    def capture_successor(
        self,
        query: VisualCaptureQuery,
        *,
        context: AdapterContext,
        principal_hash: str,
        root: RootRecord,
        resource_epoch: int,
        desktop_epoch: int | None = None,
        predecessor_state_id: str,
        cancellation: Cancellation,
    ) -> VisualCaptureData:
        """Capture one same-lane successor under the caller's existing lease."""

        return self.capture(
            query,
            context=context,
            principal_hash=principal_hash,
            root=root,
            resource_epoch=resource_epoch,
            desktop_epoch=desktop_epoch,
            predecessor_state_id=predecessor_state_id,
            cancellation=cancellation,
        )

    @staticmethod
    def _checkpoint(
        cancellation: Cancellation | None,
        context: AdapterContext,
    ) -> None:
        if cancellation is not None:
            cancellation.checkpoint(
                context.absolute_deadline_monotonic_ns
            )

    def _delete_artifact(self, image) -> None:
        if isinstance(image, ArtifactPayload) and self._artifact_store is not None:
            try:
                self._artifact_store.delete(image.artifact_id)
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise

    def _discard_record(self, record: VisualStateRecord) -> None:
        try:
            self._state_store.evict(
                StateEvictionEvent(
                    state_id=record.header.state_id,
                    lane=Lane.VISUAL,
                    reason=StateEvictionReason.EXPLICIT_CLEANUP,
                    media_artifact_ids=[],
                )
            )
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return
        if isinstance(record.image, ArtifactPayload):
            self._delete_artifact(record.image)

    def _validate_admission(
        self,
        query: VisualCaptureQuery,
        *,
        context: AdapterContext,
        principal_hash: str,
        root: RootRecord,
        resource_epoch: int,
    ) -> None:
        if resource_epoch < 0:
            raise VisualCaptureError("resource epoch cannot be negative")
        if (
            not isinstance(query.model_width, UnsetType)
            and query.model_width > self._config.derived_visual_dimension_max
        ):
            raise VisualCaptureRequestError(
                "model presentation width exceeds the configured dimension limit",
                "query.model_width",
            )
        if root.principal_hash != principal_hash:
            raise VisualCaptureError("capture root belongs to another principal")
        if root.service_instance_id != self._identities.service_instance_id:
            raise VisualCaptureError("capture root belongs to another service instance")
        if root.lifecycle != RootLifecycle.ACTIVE:
            raise VisualCaptureError("capture root is not active")
        if RootCapability.VISUAL_OBSERVE not in root.descriptor.capabilities:
            raise VisualCaptureUnsupported("root does not advertise visual observation")
        if context.provider != root.descriptor.provider:
            raise VisualCaptureError("adapter context provider does not own the root")
        if not isinstance(query.root_id, UnsetType) and (
            query.root_id != root.descriptor.root_id
        ):
            raise VisualCaptureError("capture query and resolved root disagree")

    def _normalize_result(
        self,
        result: AdapterCaptureResult,
        *,
        query: VisualCaptureQuery,
        request: AdapterCaptureRequest,
        expected_backend: str,
        expected_rounding,
    ) -> VisualGeometry:
        image_width, image_height = validate_capture_result(
            result,
            request=request,
            expected_backend=expected_backend,
            expected_rounding=expected_rounding,
            config=self._config,
        )
        if not isinstance(query.display_id, UnsetType) and query.display_id != result.geometry.display_id:
            raise VisualCapturePayloadError("captured display identity is ambiguous")
        if isinstance(query.model_width, UnsetType):
            return result.geometry

        model_height = max(
            1,
            round(result.geometry.image_height_px * query.model_width / image_width),
        )
        if model_height > self._config.derived_visual_dimension_max:
            raise VisualCapturePayloadError(
                "model presentation height exceeds the configured dimension limit"
            )
        return result.geometry.model_copy(
            update={
                "model_image_width_px": query.model_width,
                "model_image_height_px": model_height,
                "model_to_capture_transform": AffineTransform(
                    a=image_width / query.model_width,
                    b=0.0,
                    c=0.0,
                    d=image_height / model_height,
                    tx=0.0,
                    ty=0.0,
                ),
            }
        )

    def _image_payload(
        self,
        result: AdapterCaptureResult,
        *,
        principal_hash: str,
        state_id: str,
        expires_at: str,
        digest: str,
    ):
        if len(result.image_bytes) <= self._config.inline_image_bytes_max:
            return InlinePayload(
                disposition="inline",
                media_type=ImageMediaType(result.media_type),
                base64=base64.b64encode(result.image_bytes).decode("ascii"),
                decoded_bytes=len(result.image_bytes),
                sha256=digest,
            )
        if self._artifact_store is None:
            raise VisualCapturePayloadError(
                "capture exceeds the inline limit and artifact storage is unavailable"
            )
        return self._artifact_store.put_screenshot(
            result.image_bytes,
            principal_hash=principal_hash,
            media_type=result.media_type,
            sha256=digest,
            expires_at=expires_at,
            state_id=state_id,
        )


def validate_capture_result(
    result: AdapterCaptureResult,
    *,
    request: AdapterCaptureRequest,
    expected_backend: str,
    expected_rounding,
    config: RuntimeConfig,
) -> tuple[int, int]:
    """Validate one native capture using the common service policy."""

    if result.backend != expected_backend:
        raise VisualCapturePayloadError("capture backend differs from capabilities")
    if result.media_type != request.media_type:
        raise VisualCapturePayloadError("capture media type differs from the request")
    if result.geometry.rounding_rule != expected_rounding:
        raise VisualCapturePayloadError("capture rounding rule differs from capabilities")
    if (
        not result.cursor.system_cursor_included
        or not result.cursor.composition_confirmed
    ):
        raise VisualCapturePayloadError(
            "capture backend did not confirm real system cursor composition"
        )
    image_width, image_height = _encoded_image_size(
        result.image_bytes,
        result.media_type,
        decoded_pixels_max=config.visual_capture_pixels_max,
    )
    if (
        image_width != result.geometry.image_width_px
        or image_height != result.geometry.image_height_px
    ):
        raise VisualCapturePayloadError(
            "encoded image dimensions differ from visual geometry"
        )
    _validate_geometry(result.geometry)
    if not isinstance(request.display_id, UnsetType) and (
        result.geometry.display_id != request.display_id
    ):
        raise VisualCapturePayloadError("captured display identity is ambiguous")
    if not isinstance(request.root, UnsetType):
        bounds = request.root.descriptor.bounds
        if not isinstance(bounds, UnsetType):
            if (
                request.context.platform.value in {"windows", "linux"}
                and request.root.descriptor.kind
                not in {RootKind.DESKTOP, RootKind.DISPLAY}
            ):
                _require_rect_contained(
                    result.geometry.capture_bounds_desktop_px,
                    bounds,
                    tolerance=config.visual_geometry_tolerance_px,
                )
            else:
                _require_rect_close(
                    result.geometry.capture_bounds_desktop_px,
                    bounds,
                    tolerance=config.visual_geometry_tolerance_px,
                )
    if any(
        not isinstance(value, UnsetType)
        for value in (
            result.geometry.model_image_width_px,
            result.geometry.model_image_height_px,
            result.geometry.model_to_capture_transform,
        )
    ):
        raise VisualCapturePayloadError(
            "platform adapter must not own model presentation geometry"
        )
    return image_width, image_height


def _encoded_image_size(
    image_bytes: bytes,
    media_type: str,
    *,
    decoded_pixels_max: int,
) -> tuple[int, int]:
    expected_format = {
        "image/png": "PNG",
        "image/jpeg": "JPEG",
    }[media_type]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(image_bytes)) as image:
                actual_format = image.format
                size = image.size
                if size[0] * size[1] > decoded_pixels_max:
                    raise VisualCapturePayloadError(
                        "capture dimensions exceed the configured decoded-pixel limit"
                    )
                image.verify()
    except VisualCapturePayloadError:
        raise
    except (
        OSError,
        ValueError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise VisualCapturePayloadError("capture bytes are not a valid image") from exc
    if actual_format != expected_format:
        raise VisualCapturePayloadError("encoded image format differs from media type")
    return int(size[0]), int(size[1])


def _validate_geometry(geometry: VisualGeometry) -> None:
    if (
        geometry.capture_origin_desktop_px.x
        != geometry.capture_bounds_desktop_px.x
        or geometry.capture_origin_desktop_px.y
        != geometry.capture_bounds_desktop_px.y
    ):
        raise VisualCapturePayloadError(
            "capture origin differs from capture bounds origin"
        )
    try:
        invert_transform(geometry.capture_to_desktop_transform)
    except VisualTransformError as exc:
        raise VisualCapturePayloadError(
            "capture-to-desktop transform is not invertible"
        ) from exc
    corners = (
        Point(x=0, y=0),
        Point(x=geometry.image_width_px, y=0),
        Point(x=0, y=geometry.image_height_px),
        Point(x=geometry.image_width_px, y=geometry.image_height_px),
    )
    mapped = [
        apply_transform(geometry.capture_to_desktop_transform, corner)
        for corner in corners
    ]
    expected = Rect(
        x=min(point.x for point in mapped),
        y=min(point.y for point in mapped),
        width=max(point.x for point in mapped) - min(point.x for point in mapped),
        height=max(point.y for point in mapped) - min(point.y for point in mapped),
    )
    _require_rect_close(
        geometry.capture_bounds_desktop_px,
        expected,
        tolerance=1e-6,
    )


def _require_rect_close(actual, expected, *, tolerance: float) -> None:
    fields = ("x", "y", "width", "height")
    if any(
        not math.isclose(
            float(getattr(actual, field)),
            float(getattr(expected, field)),
            rel_tol=0.0,
            abs_tol=tolerance,
        )
        for field in fields
    ):
        raise VisualCapturePayloadError("capture bounds differ from expected geometry")


def _require_rect_contained(actual, expected, *, tolerance: float) -> None:
    actual_right = float(actual.x) + float(actual.width)
    actual_bottom = float(actual.y) + float(actual.height)
    expected_right = float(expected.x) + float(expected.width)
    expected_bottom = float(expected.y) + float(expected.height)
    if (
        float(actual.x) < float(expected.x) - tolerance
        or float(actual.y) < float(expected.y) - tolerance
        or actual_right > expected_right + tolerance
        or actual_bottom > expected_bottom + tolerance
    ):
        raise VisualCapturePayloadError("capture bounds exceed root geometry")


def _add_milliseconds(timestamp: str, milliseconds: int) -> str:
    value = datetime.fromisoformat(timestamp[:-1] + "+00:00")
    expires = value + timedelta(milliseconds=milliseconds)
    return expires.astimezone(timezone.utc).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def _summary(record: VisualStateRecord) -> VisualStateSummary:
    return VisualStateSummary(
        header=record.header,
        image=record.image,
        geometry=record.geometry,
        capture_backend=record.capture_backend,
        cursor=record.cursor,
        base_state_id=record.base_state_id,
        base_region_capture_px=record.base_region_capture_px,
        derived_to_base_transform=record.derived_to_base_transform,
        predecessor_state_id=record.predecessor_state_id,
    )


__all__ = [
    "VisualCaptureError",
    "VisualCapturePayloadError",
    "VisualCaptureService",
    "VisualCaptureUnsupported",
    "validate_capture_result",
]
