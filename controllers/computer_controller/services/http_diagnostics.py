"""Bounded read-only capability and diagnostics assembly for P1-11."""

from __future__ import annotations

import os
import platform

from computer_controller.contracts.adapters import AdapterContext, AdapterGeometryRequest
from computer_controller.contracts.base import CONTRACT_VERSION, UnsetType
from computer_controller.contracts.health import (
    AccessibilityCapabilitiesData,
    AccessibilityDiagnosticsData,
    InputConfigData,
    KeyDescriptor,
    PhysicalInputLockData,
    ProtectedFieldPolicy,
    SessionType,
    ValidKeysData,
    VisualCapabilitiesData,
    WorkerSlotStatus,
    WorkerState,
)
from computer_controller.contracts.scalars import CoordinateSpace, RootKind
from computer_controller.contracts.states import SemanticActionName
from computer_controller.contracts.workers import (
    AxCommand,
    AxProbePayload,
    AxProbeResult,
    AxRequestEnvelope,
)
from computer_controller.core.physical_input import physical_input_authority
from computer_controller.services.input_controller import get_input_backend_status


_MODIFIERS = frozenset(
    {"alt", "command", "control", "meta", "shift", "super"}
)
_MACOS_UNSUPPORTED_SEMANTIC_ACTIONS = frozenset(
    {
        SemanticActionName.SCROLL_UP,
        SemanticActionName.SCROLL_DOWN,
        SemanticActionName.SCROLL_LEFT,
        SemanticActionName.SCROLL_RIGHT,
    }
)
_WINDOWS_UNSUPPORTED_SEMANTIC_ACTIONS = frozenset(
    {SemanticActionName.SHOW_MENU}
)


class Phase1DiagnosticsService:
    def __init__(
        self,
        *,
        identities,
        clock,
        config,
        semantic_worker,
        semantic_provider,
        semantic_state_store,
        root_registry,
        visual_adapter,
        visual_platform,
        visual_provider,
        valid_keys,
        key_aliases,
    ) -> None:
        self._identities = identities
        self._clock = clock
        self._config = config
        self._semantic_worker = semantic_worker
        self._semantic_provider = semantic_provider
        self._semantic_states = semantic_state_store
        self._roots = root_registry
        self._visual_adapter = visual_adapter
        self._visual_platform = visual_platform
        self._visual_provider = visual_provider
        self._valid_keys = frozenset(valid_keys)
        self._key_aliases = dict(key_aliases)

    def accessibility_capabilities(self) -> AccessibilityCapabilitiesData:
        if self._semantic_worker is None or self._semantic_provider is None:
            raise RuntimeError("semantic capability is unavailable")
        worker = self._semantic_worker.diagnostics()
        probe = None
        if not worker.closed:
            try:
                probe = self._semantic_worker.send(
                    AxRequestEnvelope(
                        contract_version=CONTRACT_VERSION,
                        request_id=self._identities.new_request_id(),
                        command=AxCommand.PROBE,
                        absolute_deadline_monotonic_ns=(
                            self._clock.monotonic_ns() + 5_000_000_000
                        ),
                        worker_generation=self._semantic_worker.generation,
                        payload=AxProbePayload(provider=self._semantic_provider),
                    )
                )
            except RuntimeError:
                probe = None
        worker = self._semantic_worker.diagnostics()
        probe_data = probe.data if probe is not None and probe.ok else None
        ready = bool(
            isinstance(probe_data, AxProbeResult)
            and probe_data.provider == self._semantic_provider
            and probe_data.ready
            and "observe_semantic" in probe_data.capabilities
        )
        actions_ready = bool(
            ready and "dispatch_semantic" in probe_data.capabilities
        )
        slot_state = (
            WorkerState.STOPPED
            if worker.closed
            else WorkerState.UNHEALTHY
            if not ready
            else WorkerState.BUSY
            if worker.in_flight
            else WorkerState.READY
        )
        return AccessibilityCapabilitiesData(
            platform=platform.system().lower(),
            providers=[self._semantic_provider],
            semantic_observe=ready,
            semantic_actions=(
                _semantic_actions_for_platform(platform.system())
                if actions_ready
                else []
            ),
            max_retained_nodes=self._config.semantic_nodes_max,
            max_depth=self._config.semantic_depth_max,
            max_progressive_page_nodes=self._config.progressive_page_nodes_max,
            semantic_state_ttl_ms=self._config.semantic_state_ttl_ms,
            semantic_state_byte_limit=self._config.semantic_bytes_max,
            configured_worker_count=1,
            live_worker_count=int(ready),
            ready_worker_count=int(ready and not worker.in_flight),
            worker_slots=[
                WorkerSlotStatus(
                    slot_id=worker.slot_id,
                    worker_generation=worker.generation,
                    provider=self._semantic_provider,
                    ready=ready and not worker.in_flight,
                    state=slot_state,
                    queue_depth=worker.pending,
                    restart_count=worker.restart_count,
                )
            ],
            osworld_xml_supported=False,
            protected_field_policy=ProtectedFieldPolicy.REDACT,
        )

    def visual_capabilities(self) -> VisualCapabilitiesData:
        if self._visual_adapter is None:
            raise RuntimeError("visual capability is unavailable")
        capabilities = self._visual_adapter.capabilities()
        capture = (
            []
            if isinstance(capabilities.capture_backend, UnsetType)
            else [capabilities.capture_backend]
        )
        pointer = (
            []
            if isinstance(capabilities.pointer_backend, UnsetType)
            else [capabilities.pointer_backend]
        )
        keyboard = (
            []
            if isinstance(capabilities.keyboard_backend, UnsetType)
            else [capabilities.keyboard_backend]
        )
        roots = [RootKind.DESKTOP, RootKind.DISPLAY, RootKind.WINDOW]
        if self._visual_provider == "linux-hyprland":
            roots = [RootKind.DISPLAY]
            if len(capabilities.platform_details.get("scoped_display_ids", ())) >= 2:
                roots.insert(0, RootKind.DESKTOP)
        return VisualCapabilitiesData(
            capture_backends=capture,
            input_pointer_backends=pointer,
            input_keyboard_backends=keyboard,
            supported_capture_roots=roots,
            system_cursor_included_by_default=True,
            visual_state_ttl_ms=self._config.visual_state_ttl_ms,
            max_visual_states=self._config.visual_states_global,
            max_visual_bytes=self._config.visual_bytes_max,
            max_inline_image_bytes=self._config.inline_image_bytes_max,
            max_derived_width=self._config.derived_visual_dimension_max,
            max_derived_height=self._config.derived_visual_dimension_max,
            supported_image_media_types=["image/png", "image/jpeg"],
            coordinate_spaces=list(CoordinateSpace),
            rounding_rule=capabilities.rounding_rule,
        )

    def accessibility(self) -> AccessibilityDiagnosticsData:
        if self._semantic_worker is None or self._semantic_provider is None:
            raise RuntimeError("semantic diagnostics are unavailable")
        worker = self._semantic_worker.diagnostics()
        states = self._semantic_states.diagnostics()
        roots = self._roots.diagnostics()
        ready = not worker.closed
        slot_state = (
            WorkerState.STOPPED
            if worker.closed
            else WorkerState.BUSY
            if worker.in_flight
            else WorkerState.READY
        )
        slot = WorkerSlotStatus(
            slot_id=worker.slot_id,
            worker_generation=worker.generation,
            provider=self._semantic_provider,
            ready=ready and not worker.in_flight,
            state=slot_state,
            queue_depth=worker.pending,
            restart_count=worker.restart_count,
        )
        return AccessibilityDiagnosticsData(
            configured_worker_count=1,
            selection_mode="resource_affinity_then_least_load",
            slots=[slot],
            global_pending_queue_depth=worker.pending,
            oldest_queued_age_ms=0,
            timeout_count=0,
            restart_count=worker.restart_count,
            crash_count=worker.protocol_failure_count,
            semantic_state_count=states.entries,
            semantic_state_bytes=states.bytes_used,
            native_look_count_by_slot={str(worker.slot_id): states.native_looks},
            cache_hits={},
            cache_misses={},
            root_generation_changes=sum(roots.invalidation_counts.values()),
            invalidation_counts={
                reason.value: count
                for reason, count in roots.invalidation_counts.items()
            },
        )

    def input_config(self, absolute_deadline_monotonic_ns: int) -> InputConfigData:
        if (
            self._visual_adapter is None
            or self._visual_platform is None
            or self._visual_provider is None
        ):
            raise RuntimeError("visual input diagnostics are unavailable")
        capabilities = self._visual_adapter.capabilities()
        geometry = self._visual_adapter.get_screen_geometry(
            AdapterGeometryRequest(
                context=AdapterContext(
                    contract_version=CONTRACT_VERSION,
                    request_id=self._identities.new_request_id(),
                    absolute_deadline_monotonic_ns=absolute_deadline_monotonic_ns,
                    platform=self._visual_platform,
                    provider=self._visual_provider,
                    lease_id="lease_input_config_read",
                )
            )
        ).screen
        authority = physical_input_authority.status()
        if self._visual_provider == "linux-hyprland":
            # Never probe XTest or PyAutoGUI on a scoped Wayland desktop.
            selection_order = [
                name for name in (capabilities.pointer_backend, capabilities.keyboard_backend)
                if not isinstance(name, UnsetType)
            ]
        else:
            backend = get_input_backend_status()
            selection_order = []
            for names in backend["backend_selection_order"].values():
                for name in names:
                    if name not in selection_order:
                        selection_order.append(name)
        values: dict[str, object] = {
            "backend_selection_order": selection_order,
            "virtual_screen": geometry.virtual_screen_bounds_desktop_px,
            "physical_input_lock": PhysicalInputLockData(
                locked=bool(authority["locked"]),
                queue_depth=int(authority["queue_depth"]),
                owner_present=bool(authority["owner_present"]),
            ),
            "confidence_verification_threshold": (
                self._config.verification_confidence_threshold
            ),
            "held_input_owner_count": int(authority["tracked_owner_count"]),
            "held_key_count": int(authority["held_key_count"]),
            "held_button_count": int(authority["held_button_count"]),
            "session_type": _session_type(),
        }
        if not isinstance(capabilities.pointer_backend, UnsetType):
            values["pointer_backend"] = capabilities.pointer_backend
        if not isinstance(capabilities.keyboard_backend, UnsetType):
            values["keyboard_backend"] = capabilities.keyboard_backend
        if platform.system() == "Windows":
            values["dpi_awareness"] = "per_monitor_v2"
        return InputConfigData(**values)

    def valid_keys(self) -> ValidKeysData:
        if not self._valid_keys:
            raise RuntimeError("visual key diagnostics are unavailable")
        aliases: dict[str, list[str]] = {key: [] for key in self._valid_keys}
        for alias, canonical in self._key_aliases.items():
            if canonical in aliases:
                aliases[canonical].append(alias)
        platform_name = platform.system().lower()
        return ValidKeysData(
            keys=[
                KeyDescriptor(
                    canonical=key,
                    aliases=sorted(aliases[key]),
                    modifier=key in _MODIFIERS,
                    platforms=[platform_name],
                )
                for key in sorted(self._valid_keys)
            ]
        )


def _session_type() -> SessionType:
    current = platform.system()
    if current == "Windows":
        return SessionType.WINDOWS_INTERACTIVE
    if current == "Darwin":
        return SessionType.MACOS_AQUA
    if os.getenv("XDG_SESSION_TYPE", "").lower() == "x11":
        return SessionType.X11
    if os.getenv("XDG_SESSION_TYPE", "").lower() == "wayland":
        return SessionType.WAYLAND
    return SessionType.UNKNOWN


def _semantic_actions_for_platform(
    platform_name: str,
) -> list[SemanticActionName]:
    unsupported = {
        "Darwin": _MACOS_UNSUPPORTED_SEMANTIC_ACTIONS,
        "Windows": _WINDOWS_UNSUPPORTED_SEMANTIC_ACTIONS,
        "Linux": frozenset(),
    }.get(platform_name, frozenset(SemanticActionName))
    return [action for action in SemanticActionName if action not in unsupported]


__all__ = ["Phase1DiagnosticsService"]
