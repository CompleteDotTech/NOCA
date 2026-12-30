"""Strict runtime configuration contract."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from functools import lru_cache
from typing import Annotated, cast

from pydantic import Field, model_validator

from .base import StrictModel


PositiveInt = Annotated[int, Field(ge=1)]

_MINIMUM_CLIPBOARD_REQUEST = {
    "actions": [
        {
            "action": "clipboard_write_and_paste",
            "content": {
                "data": "",
                "decoded_bytes": 0,
                "encoding": "base64",
                "media_type": "application/octet-stream",
            },
            "target": {"focused": True},
        }
    ],
    "state_id": "state_0000",
}
CLIPBOARD_REQUEST_FIXED_JSON_BYTES = len(
    json.dumps(
        _MINIMUM_CLIPBOARD_REQUEST,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
)


def minimum_clipboard_request_bytes(decoded_bytes: int) -> int:
    """Return the smallest canonical JSON request containing this Base64 payload."""

    encoded_bytes = 4 * ((decoded_bytes + 2) // 3)
    return CLIPBOARD_REQUEST_FIXED_JSON_BYTES + encoded_bytes


class RuntimeConfig(StrictModel):
    computer_interaction_port: Annotated[int, Field(ge=1, le=65_535)] = 8_000
    public_json_request_max_bytes: Annotated[
        int, Field(ge=1_048_576, le=134_217_728)
    ] = 16_777_216
    ax_worker_count: Annotated[int, Field(ge=1, le=32)] = 8
    semantic_state_ttl_ms: PositiveInt = 30_000
    semantic_states_per_root: Annotated[int, Field(ge=1, le=8)] = 8
    semantic_states_global: Annotated[int, Field(ge=1, le=128)] = 128
    semantic_bytes_max: Annotated[int, Field(ge=1, le=67_108_864)] = 67_108_864
    semantic_nodes_max: Annotated[int, Field(ge=1, le=5_000)] = 5_000
    semantic_depth_max: Annotated[int, Field(ge=1, le=100)] = 100
    progressive_page_nodes_max: Annotated[int, Field(ge=1, le=200)] = 200
    visual_state_ttl_ms: PositiveInt = 30_000
    linux_visual_successor_delay_ms: Annotated[int, Field(ge=0, le=1_000)] = 350
    visual_states_global: PositiveInt = 64
    visual_bytes_max: PositiveInt = 268_435_456
    inline_image_bytes_max: Annotated[
        int, Field(ge=1, le=100_663_296)
    ] = 4_194_304
    visual_capture_pixels_max: Annotated[
        int, Field(ge=1, le=1_000_000_000_000)
    ] = 67_108_864
    derived_visual_dimension_max: Annotated[
        int, Field(ge=1, le=1_000_000)
    ] = 8_192
    verification_confidence_threshold: Annotated[
        float, Field(ge=0, le=1)
    ] = 0.7
    clipboard_bytes_max: Annotated[
        int, Field(ge=1_024, le=67_108_864)
    ] = 8_388_608
    idempotency_result_bytes_max: Annotated[
        int, Field(ge=1, le=67_108_864)
    ] = 67_108_864
    root_registry_entries_max: PositiveInt = 10_000
    retired_root_ttl_ms: PositiveInt = 300_000
    native_looks_global_max: Annotated[int, Field(ge=1, le=128)] = 128
    native_look_ttl_ms: PositiveInt = 30_000
    idempotency_ttl_ms: PositiveInt = 600_000
    idempotency_records_max: PositiveInt = 10_000
    scheduler_pending_global_max: PositiveInt = 1_024
    scheduler_pending_owner_max: PositiveInt = 64
    scheduler_pending_resource_max: PositiveInt = 128
    scheduler_resource_entries_max: PositiveInt = 20_000
    ax_pending_per_worker_max: PositiveInt = 32
    ax_pending_global_max: PositiveInt = 256
    verifier_jobs_max: PositiveInt = 128
    capture_queue_max: PositiveInt = 32
    media_queue_max: PositiveInt = 32
    ax_heartbeat_interval_ms: Annotated[
        int, Field(ge=100, le=10_000)
    ] = 1_000
    ax_heartbeat_misses: Annotated[int, Field(ge=1, le=10)] = 3
    ax_deadline_transport_grace_ms: Annotated[
        int, Field(ge=0, le=5_000)
    ] = 250
    durable_root_reconciliation_grace_ms: Annotated[
        int, Field(ge=0, le=60_000)
    ] = 2_000
    authorized_semantic_epoch_gap_max: Annotated[
        int, Field(ge=0, le=10)
    ] = 1
    semantic_stabilization_threshold: Annotated[
        float, Field(ge=0.5, le=1)
    ] = 0.85
    semantic_stabilization_uniqueness_margin: Annotated[
        float, Field(ge=0, le=0.5)
    ] = 0.10
    visual_geometry_tolerance_px: Annotated[int, Field(ge=0, le=32)] = 2

    @model_validator(mode="after")
    def validate_cross_field_capacities(self):
        required_bytes = minimum_clipboard_request_bytes(self.clipboard_bytes_max)
        if self.public_json_request_max_bytes < required_bytes:
            raise ValueError(
                "PUBLIC_JSON_REQUEST_MAX_BYTES must accommodate the configured "
                "CLIPBOARD_BYTES_MAX after canonical Base64 and JSON overhead"
            )
        if (
            self.scheduler_resource_entries_max
            < self.root_registry_entries_max + 2
        ):
            raise ValueError(
                "SCHEDULER_RESOURCE_ENTRIES_MAX must reserve two entries beyond "
                "ROOT_REGISTRY_ENTRIES_MAX for desktop and clipboard bindings"
            )
        return self


def _parse_environment_value(name: str, value: str, default: object) -> int | float:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{name} must not be empty")
    if isinstance(default, bool):
        raise TypeError(f"{name} has an unsupported boolean runtime type")
    if isinstance(default, int):
        try:
            return int(normalized, 10)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer") from exc
    if isinstance(default, float):
        try:
            return float(normalized)
        except ValueError as exc:
            raise ValueError(f"{name} must be a number") from exc
    raise TypeError(f"{name} has an unsupported runtime type")


def load_runtime_config(
    env: Mapping[str, str] | None = None,
) -> RuntimeConfig:
    """Load the strict contract from matching uppercase environment names."""

    effective_env = os.environ if env is None else env
    values: dict[str, int | float] = {}
    for field_name, field in RuntimeConfig.model_fields.items():
        environment_name = field_name.upper()
        raw_value = effective_env.get(environment_name)
        if raw_value is None:
            continue
        values[field_name] = _parse_environment_value(
            environment_name,
            raw_value,
            cast(object, field.default),
        )
    return RuntimeConfig(**values)


@lru_cache(maxsize=1)
def get_runtime_config() -> RuntimeConfig:
    """Return the single validated process runtime configuration."""

    return load_runtime_config()
