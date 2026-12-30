import base64
import hashlib
import json
import time
import unittest
from unittest import mock

import anyio
from jsonschema import Draft202012Validator
from pydantic import Field, ValidationError

import computer_controller.contracts.errors as error_contracts
from computer_controller.contracts.base import StrictModel
from computer_controller.contracts.adapters import (
    AdapterCapabilities,
    AdapterFocusPreflightTarget,
    AdapterMethod,
    AdapterPointerPreflightTarget,
    VisualPreflightCheck,
)
from computer_controller.contracts.browser import (
    BrowserAdapterOperation,
    BrowserAdapterRequest,
    BrowserDescribePayload,
    BrowserTargetBinding,
    BrowserTargetDescription,
)
from computer_controller.contracts.config import (
    RuntimeConfig,
    load_runtime_config,
    minimum_clipboard_request_bytes,
)
from computer_controller.contracts.errors import (
    CONDITIONAL_RETRYABILITY,
    ERROR_DETAIL_MODELS,
    ERROR_HTTP_STATUS,
    RETRYABLE_ERROR_CODES,
    ErrorCode,
    ErrorObject,
    build_error,
)
from computer_controller.contracts.envelopes import ErrorEnvelope
from computer_controller.contracts.outcomes import CleanupStatus
from computer_controller.contracts.scalars import AuthContext, Lane
from computer_controller.contracts.roots import (
    ApplicationDescriptor,
    ApplicationLifecycleCapability,
)
from computer_controller.contracts.scalars import RoundingRule
from computer_controller.contracts.scheduler import PhysicalInputAcquire
from computer_controller.contracts.states import (
    ArtifactKind,
    MAX_INLINE_BASE64_CHARS,
    MAX_INLINE_DECODED_BYTES,
    ImageMediaType,
    InlinePayload,
    ActiveWindowScope,
    InspectField,
    SemanticInspectRequest,
    SemanticExportSummary,
    SemanticObserveRequest,
    SemanticSearchRequest,
    SemanticStateSummary,
)
from computer_controller.contracts.testing.builders import (
    build_root,
    build_root_record,
    build_semantic_state,
)
from computer_controller.contracts.testing.controls import (
    ManualCancellation,
)
from computer_controller.contracts.testing.fakes import (
    ControlSnapshot,
    RecordingResourceScheduler,
    RecordingVisualAdapter,
    ScriptedInvocation,
)
from computer_controller.contracts.testing.faults import (
    FaultPoint,
    FaultScript,
    InjectedFault,
)
from computer_controller.core.physical_input import (
    CancellationState,
    PhysicalInputAuthority,
    PhysicalInputCancelled,
)
from computer_controller.core.runtime import server_settings
from computer_controller.schema.openapi_app import app as schema_app
from computer_controller.services import input_runner


class SetLikeFixture(StrictModel):
    values: list[str] = Field(
        json_schema_extra={"set_like": True},
    )


DETAIL_EXAMPLES = {
    error_contracts.EmptyErrorDetails: {},
    error_contracts.ReasonErrorDetails: {"reason": "synthetic"},
    error_contracts.InvalidTargetErrorDetails: {
        "target_kind": "semantic",
        "reason": "synthetic",
    },
    error_contracts.ContinuationMismatchErrorDetails: {
        "changed_fields": ["state_id"],
    },
    error_contracts.ScopeRequiredErrorDetails: {
        "required_scope": "computer:write",
    },
    error_contracts.PolicyRefusedErrorDetails: {
        "policy_category": "synthetic",
    },
    error_contracts.ProtectedTargetErrorDetails: {
        "target_class": "protected",
    },
    error_contracts.RootErrorDetails: {"root_id": "root_synthetic"},
    error_contracts.StateErrorDetails: {"state_id": "state_synthetic"},
    error_contracts.BrowserTargetErrorDetails: {
        "browser_session_id": "session_synthetic",
        "browser_target_id": "target_synthetic",
    },
    error_contracts.RecordingErrorDetails: {
        "recording_id": "rec_synthetic",
    },
    error_contracts.ArtifactErrorDetails: {
        "artifact_id": "artifact_synthetic",
    },
    error_contracts.StateStaleErrorDetails: {
        "resource_key": "window:synthetic",
        "state_epoch": 1,
        "current_epoch": 2,
    },
    error_contracts.TargetAmbiguousErrorDetails: {
        "candidate_count": 2,
        "reason": "synthetic",
    },
    error_contracts.IdempotencyConflictErrorDetails: {
        "route": "/actions",
        "stored_request_hash": "abcdef12",
        "new_request_hash": "1234abcd",
    },
    error_contracts.ResourceClassesErrorDetails: {
        "resource_keys": ["window:synthetic"],
    },
    error_contracts.VisualOcclusionErrorDetails: {
        "root_id": "root_synthetic",
        "occluder_class": "window",
    },
    error_contracts.VisualGeometryChangedErrorDetails: {
        "captured_bounds": {"x": 0, "y": 0, "width": 10, "height": 10},
        "current_bounds": {"x": 1, "y": 1, "width": 10, "height": 10},
    },
    error_contracts.VisualFocusErrorDetails: {
        "intended_root_id": "root_intended",
        "current_root_id": "root_current",
    },
    error_contracts.TargetGoneErrorDetails: {
        "root_id": "root_synthetic",
        "ref": "@e1",
    },
    error_contracts.StateExpiredErrorDetails: {
        "state_id": "state_synthetic",
        "expired_at": "2026-01-01T00:00:00.000Z",
    },
    error_contracts.NativeLookStaleErrorDetails: {
        "owner_slot_id": 0,
        "expected_generation": 1,
        "current_generation": 2,
    },
    error_contracts.WrongServiceInstanceErrorDetails: {
        "expected_service_id": "svc_expected",
        "current_service_id": "svc_current",
    },
    error_contracts.RootGoneErrorDetails: {
        "root_id": "root_synthetic",
        "root_generation": 1,
    },
    error_contracts.BrowserTargetReplacedErrorDetails: {
        "expected_generation": 1,
        "current_generation": 2,
    },
    error_contracts.ValidationErrorDetails: {"fields": ["actions[0]"]},
    error_contracts.StateTooLargeErrorDetails: {
        "estimated_bytes": 100,
        "configured_ceiling_bytes": 50,
    },
    error_contracts.CapabilityErrorDetails: {
        "capability": "synthetic",
        "provider": "synthetic",
    },
    error_contracts.RateLimitedErrorDetails: {"retry_after_ms": 100},
    error_contracts.QueueFullErrorDetails: {
        "resource_classes": ["physical_input"],
        "retry_after_ms": 100,
    },
    error_contracts.WorkerBusyErrorDetails: {
        "provider": "synthetic",
        "queue_category": "semantic",
    },
    error_contracts.ResourceBusyErrorDetails: {
        "resource_classes": ["physical_input"],
    },
    error_contracts.BackendErrorDetails: {
        "backend_category": "unavailable",
    },
    error_contracts.WorkerUnavailableErrorDetails: {
        "provider": "synthetic",
        "ready_count": 0,
        "configured_count": 1,
    },
    error_contracts.CategoryErrorDetails: {"category": "synthetic"},
    error_contracts.DeadlineErrorDetails: {
        "elapsed_ms": 100,
        "deadline_ms": 50,
    },
    error_contracts.WorkerTimeoutErrorDetails: {
        "slot_id": 0,
        "worker_generation": 1,
        "native_call_started": True,
    },
    error_contracts.VerificationTimeoutErrorDetails: {
        "effective_timeout_ms": 100,
    },
    error_contracts.InternalErrorDetails: {
        "category": "synthetic",
        "correlation_id": "corr_synthetic",
    },
    error_contracts.RequestTooLargeErrorDetails: {
        "configured_maximum_bytes": 1_048_576,
    },
    error_contracts.UnsupportedMediaTypeErrorDetails: {
        "received_media_type": "text/plain",
        "accepted_media_types": ["application/json"],
    },
    error_contracts.WorkerRestartedErrorDetails: {
        "slot_id": 0,
        "old_generation": 1,
        "new_generation": 2,
    },
}


class RuntimeConfigurationTests(unittest.TestCase):
    def test_linux_visual_successor_delay_bounds(self):
        key = "LINUX_VISUAL_SUCCESSOR_DELAY_MS"
        for value in (0, 1000):
            config = load_runtime_config({key: str(value)})
            self.assertEqual(config.linux_visual_successor_delay_ms, value)
        for value in (-1, 1001):
            with self.assertRaises(ValidationError):
                load_runtime_config({key: str(value)})

    def test_scheduler_resource_capacity_reserves_service_binding_headroom(self):
        with self.assertRaises(ValidationError):
            RuntimeConfig(
                root_registry_entries_max=10,
                scheduler_resource_entries_max=11,
            )
        runtime = RuntimeConfig(
            root_registry_entries_max=10,
            scheduler_resource_entries_max=12,
        )
        self.assertEqual(runtime.scheduler_resource_entries_max, 12)

    def test_clipboard_capacity_accepts_exact_threshold_and_rejects_one_below(self):
        clipboard_bytes = 1_048_576
        required = minimum_clipboard_request_bytes(clipboard_bytes)
        runtime = RuntimeConfig(
            clipboard_bytes_max=clipboard_bytes,
            public_json_request_max_bytes=required,
        )
        self.assertEqual(runtime.public_json_request_max_bytes, required)
        with self.assertRaises(ValidationError):
            RuntimeConfig(
                clipboard_bytes_max=clipboard_bytes,
                public_json_request_max_bytes=required - 1,
            )

    def test_clipboard_capacity_defaults_and_maximums_validate_without_payloads(self):
        defaults = RuntimeConfig()
        self.assertGreaterEqual(
            defaults.public_json_request_max_bytes,
            minimum_clipboard_request_bytes(defaults.clipboard_bytes_max),
        )
        maximum = RuntimeConfig(
            clipboard_bytes_max=67_108_864,
            public_json_request_max_bytes=134_217_728,
        )
        self.assertGreaterEqual(
            maximum.public_json_request_max_bytes,
            minimum_clipboard_request_bytes(maximum.clipboard_bytes_max),
        )

    def test_every_field_loads_from_its_uppercase_environment_name(self):
        defaults = RuntimeConfig()
        for name, field in RuntimeConfig.model_fields.items():
            raw = str(getattr(defaults, name))
            with self.subTest(field=name):
                loaded = load_runtime_config({name.upper(): raw})
                self.assertEqual(getattr(loaded, name), getattr(defaults, name))
                self.assertEqual(field.default, getattr(defaults, name))

    def test_invalid_environment_values_and_bounds_fail_closed(self):
        for name, field in RuntimeConfig.model_fields.items():
            with self.subTest(field=name), self.assertRaises(ValueError):
                load_runtime_config({name.upper(): "not-a-number"})
            self.assertIsNotNone(field.default)
        with self.assertRaises(ValidationError):
            load_runtime_config({"COMPUTER_INTERACTION_PORT": "0"})
        with self.assertRaises(ValidationError):
            load_runtime_config(
                {"INLINE_IMAGE_BYTES_MAX": str(MAX_INLINE_DECODED_BYTES + 1)}
            )

    def test_server_settings_uses_the_validated_runtime_port(self):
        runtime = RuntimeConfig(computer_interaction_port=18_003)
        self.assertEqual(server_settings(runtime).port, 18_003)


class StrictSetAndInlinePayloadTests(unittest.TestCase):
    def test_osworld_xml_media_type_is_enforced_for_both_payload_locations(self):
        semantic_state = build_semantic_state()
        artifact = {
            "disposition": "artifact",
            "artifact_id": "artifact_synthetic",
            "kind": ArtifactKind.OSWORLD_XML.value,
            "media_type": "image/png",
            "decoded_bytes": 1,
            "sha256": "0" * 64,
            "expires_at": "2026-01-01T00:00:30.000Z",
        }
        inline = {
            "disposition": "inline",
            "media_type": "image/png",
            "base64": base64.b64encode(b"x").decode("ascii"),
            "decoded_bytes": 1,
            "sha256": hashlib.sha256(b"x").hexdigest(),
        }
        retained = semantic_state.to_wire()
        export = {
            "lane": "semantic",
            "retained": False,
            "observation_id": semantic_state.header.state_id,
            "root_id": semantic_state.header.root_id,
            "root_generation": semantic_state.header.root_generation,
            "created_at": semantic_state.header.created_at,
            "view": semantic_state.view,
            "outline": [],
            "counts": semantic_state.counts.to_wire(),
            "truncation": semantic_state.truncation.to_wire(),
        }
        for invalid_payload in (inline, artifact):
            with self.subTest(disposition=invalid_payload["disposition"]):
                with self.assertRaises(ValidationError):
                    SemanticStateSummary.model_validate_json(
                        json.dumps(
                            retained | {"osworld_xml": invalid_payload}
                        )
                    )
                with self.assertRaises(ValidationError):
                    SemanticExportSummary.model_validate_json(
                        json.dumps(
                            export | {"osworld_xml": invalid_payload}
                        )
                    )

        artifact["media_type"] = "application/xml"
        SemanticStateSummary.model_validate_json(
            json.dumps(retained | {"osworld_xml": artifact})
        )
        SemanticExportSummary.model_validate_json(
            json.dumps(export | {"osworld_xml": artifact})
        )

    def test_set_like_members_are_unique_sorted_and_schema_marked(self):
        with self.assertRaises(ValidationError):
            SetLikeFixture(values=["x", "x"])
        first = SetLikeFixture(values=["b", "a"])
        second = SetLikeFixture(values=["a", "b"])
        self.assertEqual(first.to_wire(), second.to_wire())
        schema = SetLikeFixture.model_json_schema()["properties"]["values"]
        self.assertTrue(schema["uniqueItems"])
        self.assertTrue(schema["x-set-like"])

        with self.assertRaises(ValidationError):
            AuthContext(
                principal_id="synthetic",
                principal_hash="0123456789abcdef",
                scopes=["computer:read", "computer:read"],
                token_fingerprint="fedcba9876543210",
            )

    def test_all_declared_set_fields_publish_unique_items(self):
        pending = list(StrictModel.__subclasses__())
        visited = set()
        found = []
        while pending:
            model = pending.pop()
            if model in visited:
                continue
            visited.add(model)
            pending.extend(model.__subclasses__())
            if not model.__module__.startswith(
                "computer_controller.contracts"
            ):
                continue
            for name, field in model.model_fields.items():
                if (
                    isinstance(field.json_schema_extra, dict)
                    and field.json_schema_extra.get("set_like")
                ):
                    found.append((model, name))
                    property_schema = model.model_json_schema()["properties"][
                        name
                    ]
                    self.assertTrue(property_schema["uniqueItems"])
        self.assertEqual(
            {(model.__name__, name) for model, name in found},
            {
                ("AdapterCapabilities", "methods"),
                ("AdapterCapabilities", "visual_preflight_checks"),
                ("AdapterFocusPreflightTarget", "checks"),
                ("AdapterPointerPreflightTarget", "checks"),
                ("ApplicationDescriptor", "lifecycle_capabilities"),
                ("AuthContext", "scopes"),
                ("BrowserAdapterRequest", "delegated_scopes"),
                ("BrowserTargetDescription", "capabilities"),
                ("RootDescriptor", "capabilities"),
                ("SemanticInspectRequest", "fields"),
                ("SemanticObserveRequest", "roles"),
                ("SemanticObserveRequest", "states"),
                ("SemanticSearchRequest", "roles"),
                ("SemanticSearchRequest", "states"),
            },
        )

    def test_each_concrete_set_like_field_rejects_duplicates(self):
        binding = BrowserTargetBinding(
            browser_session_id="session_synthetic",
            target_id="target_synthetic",
            target_generation=1,
            principal_hash="0123456789abcdef",
        )
        instances = (
            (
                AdapterCapabilities(
                    methods=[AdapterMethod.CAPTURE_VISUAL],
                    rounding_rule=RoundingRule.FLOOR,
                    platform_details={},
                ),
                "methods",
            ),
            (
                AdapterCapabilities(
                    methods=[AdapterMethod.PREFLIGHT_VISUAL],
                    visual_preflight_checks=[VisualPreflightCheck.ROOT_EXISTS],
                    rounding_rule=RoundingRule.FLOOR,
                    platform_details={},
                ),
                "visual_preflight_checks",
            ),
            (
                AdapterPointerPreflightTarget(
                    kind="pointer",
                    root=build_root_record(lane=Lane.VISUAL),
                    captured_root_bounds={
                        "x": 0.0,
                        "y": 0.0,
                        "width": 100.0,
                        "height": 100.0,
                    },
                    desktop_points=[{"x": 1, "y": 1}],
                    geometry_tolerance_px=2,
                    checks=[VisualPreflightCheck.ROOT_EXISTS],
                ),
                "checks",
            ),
            (
                AdapterFocusPreflightTarget(
                    kind="focus",
                    root=build_root_record(lane=Lane.VISUAL),
                    checks=[VisualPreflightCheck.FOCUS_OWNER],
                ),
                "checks",
            ),
            (
                ApplicationDescriptor(
                    application_id="app_synthetic",
                    pid=1,
                    display_name="synthetic",
                    active=True,
                    lifecycle_capabilities=[
                        ApplicationLifecycleCapability.ACTIVATE
                    ],
                    root_ids=[],
                ),
                "lifecycle_capabilities",
            ),
            (
                AuthContext(
                    principal_id="synthetic",
                    principal_hash="0123456789abcdef",
                    scopes=["computer:read"],
                    token_fingerprint="fedcba9876543210",
                ),
                "scopes",
            ),
            (
            BrowserAdapterRequest(
                contract_version=1,
                request_id="req_synthetic",
                    operation=BrowserAdapterOperation.DESCRIBE_TARGET,
                    binding=binding,
                    absolute_deadline_monotonic_ns=2_000_000_000,
                    payload=BrowserDescribePayload(include_url=False),
                    delegated_scopes=["computer:read"],
                ),
                "delegated_scopes",
            ),
            (
                BrowserTargetDescription(
                    binding=binding,
                    active=True,
                    capabilities=["observe"],
                ),
                "capabilities",
            ),
            (build_root(), "capabilities"),
            (
                SemanticInspectRequest(
                    state_id="state_synthetic",
                    ref="@e1",
                    fields=[InspectField.NAME],
                ),
                "fields",
            ),
            (
                SemanticObserveRequest(
                scope=ActiveWindowScope(type="active_window"),
                    roles=["button"],
                    states=["enabled"],
                ),
                "roles",
            ),
            (
                SemanticObserveRequest(
                    scope=ActiveWindowScope(type="active_window"),
                    roles=["button"],
                    states=["enabled"],
                ),
                "states",
            ),
            (
                SemanticSearchRequest(
                    state_id="state_synthetic",
                    query="synthetic",
                    roles=["button"],
                    states=["enabled"],
                ),
                "roles",
            ),
            (
                SemanticSearchRequest(
                    state_id="state_synthetic",
                    query="synthetic",
                    roles=["button"],
                    states=["enabled"],
                ),
                "states",
            ),
        )
        self.assertEqual(len(instances), 14)
        for instance, field_name in instances:
            wire = instance.to_wire()
            wire[field_name] = [wire[field_name][0], wire[field_name][0]]
            with (
                self.subTest(
                    model=type(instance).__name__,
                    field=field_name,
                ),
                self.assertRaises(ValidationError),
            ):
                type(instance).model_validate_json(json.dumps(wire))

    def test_inline_payload_verifies_encoding_length_digest_and_limits(self):
        payload = b"synthetic"
        encoded = base64.b64encode(payload).decode("ascii")
        digest = hashlib.sha256(payload).hexdigest()
        model = InlinePayload(
            disposition="inline",
            media_type=ImageMediaType.PNG,
            base64=encoded,
            decoded_bytes=len(payload),
            sha256=digest,
        )
        self.assertEqual(model.decoded_bytes, len(payload))

        invalid_values = (
            {"base64": "not-base64", "decoded_bytes": len(payload), "sha256": digest},
            {"base64": encoded, "decoded_bytes": len(payload) + 1, "sha256": digest},
            {"base64": encoded, "decoded_bytes": len(payload), "sha256": "0" * 64},
            {
                "base64": encoded,
                "decoded_bytes": MAX_INLINE_DECODED_BYTES + 1,
                "sha256": digest,
            },
        )
        for values in invalid_values:
            with self.subTest(values=values), self.assertRaises(ValidationError):
                InlinePayload(
                    disposition="inline",
                    media_type=ImageMediaType.PNG,
                    **values,
                )
        schema = InlinePayload.model_json_schema()["properties"]
        self.assertEqual(schema["base64"]["maxLength"], MAX_INLINE_BASE64_CHARS)
        self.assertEqual(
            schema["decoded_bytes"]["maximum"],
            MAX_INLINE_DECODED_BYTES,
        )


class ErrorContractTests(unittest.TestCase):
    def test_runtime_and_draft_2020_12_error_schema_are_equivalent(self):
        openapi = schema_app.openapi()
        validator = Draft202012Validator(
            {
                "$ref": "#/components/schemas/ErrorObject",
                "components": openapi["components"],
            }
        )
        for code in ErrorCode:
            retryable = (
                True
                if code in CONDITIONAL_RETRYABILITY
                else code in RETRYABLE_ERROR_CODES
            )
            payload = {
                "code": code.value,
                "message": "synthetic",
                "retryable": retryable,
                "details": DETAIL_EXAMPLES[ERROR_DETAIL_MODELS[code]],
            }
            with self.subTest(code=code.value, case="valid"):
                ErrorObject.model_validate(payload)
                validator.validate(payload)

            wrong_details = dict(payload)
            wrong_details["details"] = {"unexpected": "synthetic"}
            with self.subTest(code=code.value, case="wrong_details"):
                with self.assertRaises(ValidationError):
                    ErrorObject.model_validate(wrong_details)
                self.assertFalse(validator.is_valid(wrong_details))

            if code not in CONDITIONAL_RETRYABILITY:
                wrong_retryability = dict(payload)
                wrong_retryability["retryable"] = not retryable
                with self.subTest(code=code.value, case="retryability"):
                    with self.assertRaises(ValidationError):
                        ErrorObject.model_validate(wrong_retryability)
                    self.assertFalse(validator.is_valid(wrong_retryability))

    def test_every_error_code_has_typed_details_status_and_retryability(self):
        self.assertEqual(set(ERROR_DETAIL_MODELS), set(ErrorCode))
        self.assertEqual(set(ERROR_HTTP_STATUS), set(ErrorCode))
        for code in ErrorCode:
            details_model = ERROR_DETAIL_MODELS[code]
            details = DETAIL_EXAMPLES[details_model]
            retryable = (
                True
                if code in CONDITIONAL_RETRYABILITY
                else code in RETRYABLE_ERROR_CODES
            )
            with self.subTest(code=code.value):
                error = build_error(
                    code=code,
                    message="synthetic",
                    details=details,
                    retryable=(
                        retryable
                        if code in CONDITIONAL_RETRYABILITY
                        else None
                    ),
                )
                round_tripped = ErrorObject.model_validate_json(
                    error.model_dump_json()
                )
                self.assertEqual(round_tripped, error)
                self.assertIsInstance(error.details, details_model)
                self.assertIn(ERROR_HTTP_STATUS[code], range(400, 505))
                envelope = ErrorEnvelope(
                    ok=False,
                    request_id="req_synthetic",
                    error=error,
                )
                self.assertEqual(
                    ErrorEnvelope.model_validate_json(
                        envelope.model_dump_json(exclude_unset=True)
                    ),
                    envelope,
                )

    def test_error_details_and_fixed_retryability_are_closed(self):
        with self.assertRaises(ValidationError):
            ErrorObject(
                code=ErrorCode.INVALID_REQUEST,
                message="synthetic",
                retryable=False,
                details={},
            )
        with self.assertRaises(ValidationError):
            ErrorObject(
                code=ErrorCode.AUTHENTICATION_REQUIRED,
                message="synthetic",
                retryable=False,
                details={"token": "secret"},
            )
        with self.assertRaises(ValidationError):
            ErrorObject(
                code=ErrorCode.INVALID_REQUEST,
                message="synthetic",
                retryable=True,
                details={"reason": "synthetic"},
            )
        with self.assertRaises(ValueError):
            build_error(
                code=ErrorCode.INTERNAL_ERROR,
                message="synthetic",
                details=DETAIL_EXAMPLES[
                    error_contracts.InternalErrorDetails
                ],
            )


class FakeAndInputRunnerTests(unittest.TestCase):
    def test_input_runner_ordinary_failure_preserves_cleanup_evidence(self):
        authority = PhysicalInputAuthority()
        cancellation = CancellationState()
        acquire = PhysicalInputAcquire(
            contract_version=1,
            lease_id="lease_synthetic",
            desktop_resource_key="desktop:synthetic",
            owner_id="owner_synthetic",
            absolute_deadline_monotonic_ns=time.monotonic_ns()
            + 2_000_000_000,
        )
        releases = []

        class Request:
            async def is_disconnected(self):
                return False

        def operation(session):
            session.checkpoint()
            raise ValueError("synthetic operation failure")

        async def run():
            return await input_runner.run_input_operation(
                Request(),
                acquire=acquire,
                cancellation=cancellation,
                operation=operation,
                cleanup_observer=releases.append,
            )

        with (
            mock.patch.object(
                input_runner,
                "resolve_desktop_resource_key",
                return_value="desktop:synthetic",
            ),
            mock.patch.object(
                input_runner,
                "physical_input_authority",
                authority,
            ),
            self.assertRaises(input_runner.InputOperationFailure) as raised,
        ):
            anyio.run(run)
        self.assertIsInstance(raised.exception.original_exception, ValueError)
        self.assertIs(raised.exception.__cause__, raised.exception.original_exception)
        self.assertEqual(raised.exception.release.cleanup, releases[0])
        self.assertEqual(len(releases), 1)

    def test_parent_cancellation_is_reraised_after_bounded_cleanup(self):
        authority = PhysicalInputAuthority()
        cancellation = CancellationState()
        acquire = PhysicalInputAcquire(
            contract_version=1,
            lease_id="lease_synthetic",
            desktop_resource_key="desktop:synthetic",
            owner_id="owner_synthetic",
            absolute_deadline_monotonic_ns=time.monotonic_ns()
            + 2_000_000_000,
        )
        releases = []

        class Request:
            async def is_disconnected(self):
                return False

        def operation(session):
            while True:
                session.checkpoint()
                time.sleep(0.001)

        async def run():
            with anyio.move_on_after(0.05) as scope:
                await input_runner.run_input_operation(
                    Request(),
                    acquire=acquire,
                    cancellation=cancellation,
                    operation=operation,
                    cleanup_observer=releases.append,
                )
            return scope.cancel_called

        with (
            mock.patch.object(
                input_runner,
                "resolve_desktop_resource_key",
                return_value="desktop:synthetic",
            ),
            mock.patch.object(
                input_runner,
                "physical_input_authority",
                authority,
            ),
        ):
            self.assertTrue(anyio.run(run))
        self.assertTrue(cancellation.cancelled)
        self.assertEqual(len(releases), 1)
        self.assertTrue(authority.status()["ready"])

    def test_parent_cancellation_while_queued_reports_not_needed_once(self):
        authority = PhysicalInputAuthority()
        blocker = authority.acquire(
            PhysicalInputAcquire(
                contract_version=1,
                lease_id="lease_blocker",
                desktop_resource_key="desktop:synthetic",
                owner_id="owner_blocker",
                absolute_deadline_monotonic_ns=time.monotonic_ns()
                + 2_000_000_000,
            )
        )
        cancellation = CancellationState()
        acquire = PhysicalInputAcquire(
            contract_version=1,
            lease_id="lease_waiter",
            desktop_resource_key="desktop:synthetic",
            owner_id="owner_waiter",
            absolute_deadline_monotonic_ns=time.monotonic_ns()
            + 2_000_000_000,
        )
        cleanups = []

        class Request:
            async def is_disconnected(self):
                return False

        async def run():
            with anyio.move_on_after(0.05) as scope:
                await input_runner.run_input_operation(
                    Request(),
                    acquire=acquire,
                    cancellation=cancellation,
                    operation=lambda session: None,
                    cleanup_observer=cleanups.append,
                )
            return scope.cancel_called

        try:
            with (
                mock.patch.object(
                    input_runner,
                    "resolve_desktop_resource_key",
                    return_value="desktop:synthetic",
                ),
                mock.patch.object(
                    input_runner,
                    "physical_input_authority",
                    authority,
                ),
            ):
                self.assertTrue(anyio.run(run))
        finally:
            blocker.release()
        self.assertEqual(len(cleanups), 1)
        self.assertEqual(cleanups[0].status, CleanupStatus.NOT_NEEDED)
        self.assertFalse(cleanups[0].attempted)

    def test_recording_fakes_reach_every_declared_fault_point(self):
        for point in FaultPoint:
            script = FaultScript(
                point=point,
                after_events=2 if point == FaultPoint.AFTER_N_EVENTS else None,
            )
            fake = RecordingVisualAdapter(
                faults={"dispatch_pointer": script}
            )
            with self.subTest(point=point), self.assertRaises(InjectedFault):
                fake.dispatch_pointer(object())
            if point == FaultPoint.BEFORE_DISPATCH:
                self.assertEqual(fake.calls, [])
            else:
                self.assertEqual(len(fake.invocations), 1)
                self.assertIsInstance(
                    fake.invocations[0].returned_error,
                    InjectedFault,
                )

    def test_scripted_invocation_records_native_and_cleanup_facts(self):
        fake = RecordingVisualAdapter(
            dispatch_pointer=ScriptedInvocation(
                value={"status": "synthetic"},
                native_started=True,
                emitted_event_count=3,
                cleanup_required=True,
            )
        )
        self.assertEqual(
            fake.dispatch_pointer(object()),
            {"status": "synthetic"},
        )
        facts = fake.invocations[0]
        self.assertTrue(facts.native_started)
        self.assertEqual(facts.emitted_event_count, 3)
        self.assertTrue(facts.cleanup_required)
        self.assertEqual(facts.returned_value, {"status": "synthetic"})
        self.assertIsNone(facts.returned_error)

    def test_manual_controls_execute_the_real_deadline_checkpoint(self):
        from computer_controller.contracts.testing.controls import ManualClock

        clock = ManualClock(monotonic_ns=2_000_000_000)
        cancellation = ManualCancellation(clock=clock)
        request = PhysicalInputAcquire(
            contract_version=1,
            lease_id="lease_synthetic",
            desktop_resource_key="desktop:synthetic",
            owner_id="owner_synthetic",
            absolute_deadline_monotonic_ns=2_000_000_000,
        )
        fake = RecordingResourceScheduler(acquire=None)
        with self.assertRaises(TimeoutError):
            fake.acquire(request, cancellation)
        self.assertEqual(
            cancellation.calls,
            [("checkpoint", request.absolute_deadline_monotonic_ns)],
        )
        self.assertEqual(fake.calls, [])

    def test_recording_fake_snapshots_live_cancellation_without_copying_it(self):
        cancellation = ManualCancellation()
        request = PhysicalInputAcquire(
            contract_version=1,
            lease_id="lease_synthetic",
            desktop_resource_key="desktop:synthetic",
            owner_id="owner_synthetic",
            absolute_deadline_monotonic_ns=2_000_000_000,
        )
        received = []
        fake = RecordingResourceScheduler(
            acquire=lambda passed_request, passed_cancellation: (
                received.append((passed_request, passed_cancellation)) or None
            )
        )
        fake.acquire(request, cancellation)
        self.assertIs(received[0][1], cancellation)
        snapshot = fake.calls[0].args[1]
        self.assertIsInstance(snapshot, ControlSnapshot)
        self.assertEqual(snapshot.cancellation_id, cancellation.cancellation_id)

    def test_recording_fake_composes_fault_scripts(self):
        fake = RecordingResourceScheduler(
            faults={
                "acquire": FaultScript(point=FaultPoint.BEFORE_DISPATCH)
            }
        )
        with self.assertRaises(InjectedFault):
            fake.acquire(object(), ManualCancellation())
        self.assertEqual(fake.calls, [])

    def test_input_runner_preserves_caller_deadline_and_cancellation(self):
        authority = PhysicalInputAuthority()
        cancellation = CancellationState()
        acquire = PhysicalInputAcquire(
            contract_version=1,
            lease_id="lease_synthetic",
            desktop_resource_key="desktop:synthetic",
            owner_id="owner_synthetic",
            absolute_deadline_monotonic_ns=time.monotonic_ns()
            + 2_000_000_000,
        )

        class Request:
            async def is_disconnected(self):
                return False

        releases = []

        async def run():
            return await input_runner.run_input_operation(
                Request(),
                acquire=acquire,
                cancellation=cancellation,
                operation=lambda session: session.deadline_ns,
                cleanup_observer=releases.append,
            )

        with (
            mock.patch.object(
                input_runner,
                "resolve_desktop_resource_key",
                return_value="desktop:synthetic",
            ),
            mock.patch.object(
                input_runner,
                "physical_input_authority",
                authority,
            ),
        ):
            result = anyio.run(run)
        self.assertEqual(
            result.value,
            acquire.absolute_deadline_monotonic_ns,
        )
        self.assertEqual(result.release.cleanup, releases[0])
        self.assertEqual(len(releases), 1)

    def test_input_runner_disconnect_cancels_the_same_operation_state(self):
        authority = PhysicalInputAuthority()
        cancellation = CancellationState()
        acquire = PhysicalInputAcquire(
            contract_version=1,
            lease_id="lease_synthetic",
            desktop_resource_key="desktop:synthetic",
            owner_id="owner_synthetic",
            absolute_deadline_monotonic_ns=time.monotonic_ns()
            + 2_000_000_000,
        )

        class Request:
            def __init__(self):
                self.checks = 0

            async def is_disconnected(self):
                self.checks += 1
                return self.checks > 1

        def operation(session):
            while True:
                try:
                    session.checkpoint()
                except PhysicalInputCancelled:
                    return "cancelled"
                time.sleep(0.001)

        releases = []

        async def run():
            return await input_runner.run_input_operation(
                Request(),
                acquire=acquire,
                cancellation=cancellation,
                operation=operation,
                cleanup_observer=releases.append,
            )

        with (
            mock.patch.object(
                input_runner,
                "resolve_desktop_resource_key",
                return_value="desktop:synthetic",
            ),
            mock.patch.object(
                input_runner,
                "physical_input_authority",
                authority,
            ),
        ):
            self.assertEqual(anyio.run(run).value, "cancelled")
        self.assertTrue(cancellation.cancelled)
        self.assertEqual(len(releases), 1)
