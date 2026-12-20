"""Root registry, immutable state-store, relation, and artifact contracts."""

from __future__ import annotations

from enum import Enum
from typing import Annotated, Literal, Union

from pydantic import Field, field_validator, model_validator

from .base import CONTRACT_VERSION, UNSET, Omittable, StrictModel, UnsetType
from .outcomes import SemanticDiff, VisualDiff
from .roots import RootDescriptor
from .scalars import (
    AffineTransform,
    ArtifactId,
    ElementRef,
    IntRect,
    Rect,
    Lane,
    LookId,
    PrincipalHash,
    RecordingId,
    RootId,
    ServiceId,
    Sha256Hex,
    StateId,
    Timestamp,
)
from .states import (
    ArtifactKind,
    CursorMetadata,
    ImageOrArtifactPayload,
    SemanticCounts,
    SemanticFieldBoundedText4096,
    SemanticFieldBoundedText65536,
    SemanticFieldJsonSafeScalar,
    SemanticNode,
    SemanticObserveRequest,
    SemanticTruncation,
    StateHeader,
    VisualGeometry,
)


class RootLifecycle(str, Enum):
    ACTIVE = "active"
    RETIRING = "retiring"
    RETIRED = "retired"


class RootRecord(StrictModel):
    contract_version: Literal[1]
    descriptor: RootDescriptor
    principal_hash: PrincipalHash
    service_instance_id: ServiceId
    provider_identity: Annotated[str, Field(min_length=1, max_length=512)]
    native_surface_identity: Annotated[str, Field(min_length=1, max_length=512)]
    process_generation: Omittable[Annotated[int, Field(ge=1)]] = Field(default_factory=lambda: UNSET)
    provider_generation: Annotated[int, Field(ge=1)]
    lifecycle: RootLifecycle
    retire_after_monotonic_ns: Omittable[Annotated[int, Field(ge=1)]] = Field(default_factory=lambda: UNSET)

    @model_validator(mode="after")
    def process_identity_is_complete(self):
        if isinstance(self.descriptor.pid, UnsetType) != isinstance(
            self.process_generation, UnsetType
        ):
            raise ValueError(
                "descriptor pid and process_generation must be supplied together"
            )
        if self.lifecycle == RootLifecycle.RETIRING:
            if isinstance(self.retire_after_monotonic_ns, UnsetType):
                raise ValueError("retiring roots require retire_after_monotonic_ns")
        elif not isinstance(self.retire_after_monotonic_ns, UnsetType):
            raise ValueError(
                "retire_after_monotonic_ns is valid only for retiring roots"
            )
        return self


class RootInvalidationReason(str, Enum):
    DISAPPEARED = "disappeared"
    EXPLICIT = "explicit"
    AMBIGUOUS_IDENTITY = "ambiguous_identity"
    NATIVE_REPLACED = "native_replaced"
    PROCESS_GENERATION_CHANGED = "process_generation_changed"
    PROVIDER_GENERATION_CHANGED = "provider_generation_changed"
    RETIREMENT_GRACE_EXPIRED = "retirement_grace_expired"


class RootLifecycleEvent(StrictModel):
    root_id: RootId
    root_generation: Annotated[int, Field(ge=1)]
    principal_hash: PrincipalHash
    service_instance_id: ServiceId
    provider: Annotated[str, Field(min_length=1, max_length=64)]
    previous_lifecycle: RootLifecycle
    lifecycle: RootLifecycle
    reason: RootInvalidationReason
    occurred_at: Timestamp


class RootRegistryDiagnostics(StrictModel):
    entries: Annotated[int, Field(ge=0)]
    active: Annotated[int, Field(ge=0)]
    retiring: Annotated[int, Field(ge=0)]
    retired: Annotated[int, Field(ge=0)]
    capacity: Annotated[int, Field(ge=1)]
    cleanup_count: Annotated[int, Field(ge=0)]
    dropped_event_count: Annotated[int, Field(ge=0)]
    invalidation_counts: dict[RootInvalidationReason, Annotated[int, Field(ge=0)]]


class NativeLookOwner(StrictModel):
    look_id: LookId
    owner_slot_id: Annotated[int, Field(ge=0, le=31)]
    owner_worker_generation: Annotated[int, Field(ge=1)]
    provider_generation: Annotated[int, Field(ge=1)]
    root_id: RootId
    root_generation: Annotated[int, Field(ge=1)]
    resource_epoch: Annotated[int, Field(ge=0)]


class InternalSemanticNode(StrictModel):
    public: SemanticNode
    retained_name: SemanticFieldBoundedText4096
    retained_description: SemanticFieldBoundedText65536
    retained_value: SemanticFieldJsonSafeScalar
    retained_text: SemanticFieldBoundedText65536
    provider_node_identity: Annotated[str, Field(min_length=1, max_length=512)]
    native_element_token: Omittable[Annotated[str, Field(min_length=1, max_length=256)]] = Field(default_factory=lambda: UNSET)
    structural_fingerprint: Sha256Hex
    retained_child_indices: Annotated[
        list[Annotated[int, Field(ge=0, le=4_999)]],
        Field(max_length=5_000),
    ]


class ReferenceRecord(StrictModel):
    ref: ElementRef
    node_index: Annotated[int, Field(ge=0, le=4_999)]
    root_id: RootId
    root_generation: Annotated[int, Field(ge=1)]
    resource_epoch: Annotated[int, Field(ge=0)]
    provider: Annotated[str, Field(min_length=1, max_length=64)]
    owner_worker_generation: Omittable[Annotated[int, Field(ge=1)]] = Field(default_factory=lambda: UNSET)


class SemanticStateRecord(StrictModel):
    contract_version: Literal[1]
    header: StateHeader
    principal_hash: Annotated[str, Field(min_length=16, max_length=128)]
    provider: Annotated[str, Field(min_length=1, max_length=64)]
    provider_generation: Annotated[int, Field(ge=1)]
    nodes: Annotated[list[InternalSemanticNode], Field(max_length=5_000)]
    root_node_indices: Annotated[list[Annotated[int, Field(ge=0, le=4_999)]], Field(max_length=5_000)]
    outline_node_indices: Annotated[list[Annotated[int, Field(ge=0, le=4_999)]], Field(max_length=5_000)]
    references: dict[ElementRef, ReferenceRecord]
    native_look: Omittable[NativeLookOwner] = Field(default_factory=lambda: UNSET)
    collection_request: SemanticObserveRequest
    counts: SemanticCounts
    truncation: SemanticTruncation
    stabilization_from_predecessor: dict[ElementRef, ElementRef]
    predecessor_state_id: Omittable[StateId] = Field(default_factory=lambda: UNSET)
    estimated_bytes: Annotated[int, Field(ge=0)]

    @field_validator("header")
    @classmethod
    def semantic_header(cls, value: StateHeader) -> StateHeader:
        if value.lane != Lane.SEMANTIC:
            raise ValueError("semantic records require semantic lane")
        return value


class VisualStateRecord(StrictModel):
    root_bounds: Omittable[Rect] = Field(default_factory=lambda: UNSET)
    # A display can also be changed through a wider desktop capture.
    desktop_epoch: Omittable[Annotated[int, Field(ge=0)]] = Field(default_factory=lambda: UNSET)
    focused_window: Omittable[Annotated[str, Field(min_length=1, max_length=1024)]] = Field(default_factory=lambda: UNSET)
    contract_version: Literal[1]
    header: StateHeader
    principal_hash: Annotated[str, Field(min_length=16, max_length=128)]
    image: ImageOrArtifactPayload
    geometry: VisualGeometry
    capture_backend: Annotated[str, Field(min_length=1, max_length=64)]
    cursor: CursorMetadata
    base_state_id: Omittable[StateId] = Field(default_factory=lambda: UNSET)
    base_region_capture_px: Omittable[IntRect] = Field(default_factory=lambda: UNSET)
    derived_to_base_transform: Omittable[AffineTransform] = Field(default_factory=lambda: UNSET)
    predecessor_state_id: Omittable[StateId] = Field(default_factory=lambda: UNSET)
    estimated_bytes: Annotated[int, Field(ge=0)]

    @field_validator("header")
    @classmethod
    def visual_header(cls, value: StateHeader) -> StateHeader:
        if value.lane != Lane.VISUAL:
            raise ValueError("visual records require visual lane")
        return value


StateRecord = Union[SemanticStateRecord, VisualStateRecord]


class StateRelationRecord(StrictModel):
    contract_version: Literal[1]
    predecessor_state_id: StateId
    successor_state_id: StateId
    lane: Lane
    created_at: Timestamp
    semantic_diff: Omittable[SemanticDiff] = Field(default_factory=lambda: UNSET)
    visual_diff: Omittable[VisualDiff] = Field(default_factory=lambda: UNSET)

    @model_validator(mode="after")
    def matching_optional_diff(self):
        semantic = not isinstance(self.semantic_diff, UnsetType)
        visual = not isinstance(self.visual_diff, UnsetType)
        if semantic and visual:
            raise ValueError("a relation cannot contain both lane diffs")
        if semantic and self.lane != Lane.SEMANTIC:
            raise ValueError("semantic diff requires semantic lane")
        if visual and self.lane != Lane.VISUAL:
            raise ValueError("visual diff requires visual lane")
        return self


class ArtifactRecord(StrictModel):
    contract_version: Literal[1]
    artifact_id: ArtifactId
    principal_hash: Annotated[str, Field(min_length=16, max_length=128)]
    kind: ArtifactKind
    required_scope: Annotated[str, Field(min_length=1, max_length=128)]
    media_type: Annotated[str, Field(min_length=1, max_length=128)]
    storage_path: Annotated[str, Field(min_length=1, max_length=4_096)]
    decoded_bytes: Annotated[int, Field(ge=1)]
    sha256: Sha256Hex
    created_at: Timestamp
    expires_at: Timestamp
    state_id: Omittable[StateId] = Field(default_factory=lambda: UNSET)
    recording_id: Omittable[RecordingId] = Field(default_factory=lambda: UNSET)
    active_downloads: Annotated[int, Field(ge=0)]


class StatePurpose(str, Enum):
    READ = "read"
    ACTION = "action"
    CONTINUATION = "continuation"
    WAIT = "wait"
    VERIFICATION = "verification"


class StateStoreGet(StrictModel):
    state_id: StateId
    principal_hash: Annotated[str, Field(min_length=16, max_length=128)]
    purpose: StatePurpose
    retention_hold_id: Omittable[
        Annotated[str, Field(min_length=1, max_length=128)]
    ] = Field(default_factory=lambda: UNSET)

    @model_validator(mode="after")
    def hold_is_internal_action_authority(self):
        if (
            not isinstance(self.retention_hold_id, UnsetType)
            and self.purpose != StatePurpose.ACTION
        ):
            raise ValueError("retention holds are valid only for internal action reads")
        return self


class StateStorePut(StrictModel):
    record: StateRecord
    native_release_on_eviction: Omittable[NativeLookOwner] = Field(default_factory=lambda: UNSET)


class StateRelationPut(StrictModel):
    relation: StateRelationRecord
    predecessor_retention_hold_id: Omittable[
        Annotated[str, Field(min_length=1, max_length=128)]
    ] = Field(default_factory=lambda: UNSET)


class StateFound(StrictModel):
    found: Literal[True]
    record: StateRecord
    readable: bool
    actionable: bool
    invalidation_reasons: Annotated[list[Annotated[str, Field(min_length=1, max_length=128)]], Field(max_length=32)]


class StateMissingReason(str, Enum):
    NOT_FOUND = "not_found"
    EXPIRED = "expired"
    EVICTED = "evicted"
    WRONG_PRINCIPAL = "wrong_principal"
    WRONG_SERVICE = "wrong_service"


class StateMissing(StrictModel):
    found: Literal[False]
    reason: StateMissingReason


StateStoreGetResult = Annotated[Union[StateFound, StateMissing], Field(discriminator="found")]


class StateEvictionReason(str, Enum):
    EXPIRED = "expired"
    PER_ROOT_COUNT = "per_root_count"
    GLOBAL_COUNT = "global_count"
    BYTE_PRESSURE = "byte_pressure"
    EXPLICIT_CLEANUP = "explicit_cleanup"
    SHUTDOWN = "shutdown"


class StateEvictionEvent(StrictModel):
    state_id: StateId
    lane: Lane
    reason: StateEvictionReason
    native_release: Omittable[NativeLookOwner] = Field(default_factory=lambda: UNSET)
    media_artifact_ids: Annotated[list[ArtifactId], Field(max_length=100)]


class StateRetentionHold(StrictModel):
    hold_id: Annotated[str, Field(min_length=1, max_length=128)]
    state_id: StateId
    cancellation_id: Annotated[str, Field(min_length=1, max_length=128)]


class StateRetentionRelease(StrictModel):
    hold_id: Annotated[str, Field(min_length=1, max_length=128)]
