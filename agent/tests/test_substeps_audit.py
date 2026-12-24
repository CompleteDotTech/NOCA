# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Prediction budgets and durable, readable SDK events across lifecycle boundaries."""
import asyncio
import json
import unittest
from unittest.mock import patch

from pydantic import SecretStr
from pydantic_ai.messages import ModelResponse, ToolCallPart, ThinkingPart, TextPart

import test_controls as controls
import test_executor as executor
from noca_agent.audit import redact
from noca_agent.store import Store, StoreError, encode_result


class ExecutorSubstepsTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = executor.ExecutorTests.asyncSetUp
    run_step = executor.ExecutorTests.run_step
    finish = staticmethod(executor.ExecutorTests.finish)

    async def test_uncapped_executor_exceeds_sdk_default_request_limit(self):
        self.settings.limits.max_model_requests = None
        self.settings.limits.max_substeps = 52
        calls = []
        def model(messages, info):
            calls.append(1)
            if len(calls) < 52:
                return ModelResponse(parts=[ToolCallPart("terminal", {"command": "state"}, f"call-{len(calls)}")])
            return self.finish(messages)
        result = await self.run_step(model)
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(result.substeps, 52)
        self.assertEqual(result.model_requests, 52)

    async def test_prediction_with_two_tools_counts_once_and_final_counts(self):
        self.settings.limits.max_substeps = 2
        def model(messages, info):
            if len(messages) == 1:
                return ModelResponse(parts=[ToolCallPart("terminal", {"command": "state"}, "a"),
                                            ToolCallPart("terminal", {"command": "state"}, "b")])
            return self.finish(messages)
        result = await self.run_step(model)
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(result.substeps, 2)
        self.assertEqual(result.model_requests, 2)
        self.assertEqual(len(self.requests), 2)

    async def test_cap_blocks_next_prediction_without_extra_action(self):
        self.settings.limits.max_substeps = 1
        calls = []
        def model(messages, info):
            calls.append(1)
            return ModelResponse(parts=[ToolCallPart("terminal", {"command": "state"}, "a")])
        result = await self.run_step(model)
        self.assertEqual(result.error, "substep_budget_exhausted")
        self.assertEqual(result.substeps, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.requests), 1)

    async def test_failed_provider_attempt_consumes_substep_and_logs_safe_error(self):
        events = []
        def model(messages, info):
            raise RuntimeError("private provider body")
        result = await self.run_step(model, audit=events.append)
        self.assertEqual(result.substeps, 1)
        self.assertEqual(result.model_requests, 1)
        errors = [e for e in events if e["event"] == "model_error"]
        self.assertEqual(errors[0]["error"], "RuntimeError")
        self.assertNotIn("private provider body", json.dumps(redact(events)))

    async def test_validation_retry_is_another_prediction(self):
        self.settings.limits.max_substeps = 1
        def model(messages, info):
            return ModelResponse(parts=[ToolCallPart("terminal", {"command": "invalid"}, "bad")])
        result = await self.run_step(model)
        self.assertEqual(result.error, "substep_budget_exhausted")
        self.assertEqual(result.substeps, 1)
        self.assertFalse(self.requests)


class ManagedAuditTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = controls.ControlTests.asyncSetUp
    service = controls.ControlTests.service
    planning = controls.ControlTests.planning
    executing = controls.ControlTests.executing
    invoke = controls.ControlTests.invoke
    answer = controls.ControlTests.answer

    def audits(self):
        return [e["data"] for e in self.store.events("t", limit=1000) if e["kind"] == "audit"]

    async def test_approval_resume_preserves_limit_and_audits_model_and_tools(self):
        self.settings.limits.max_substeps = 2
        first = await self.invoke()
        self.assertEqual(first["steps"][0]["substeps"], 1)
        self.answer(first, {"decision": "approve"})
        self.settings.limits.max_substeps = 100
        final = await self.invoke(resume=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(final["checkpoint"]["substep_limit"], 2)
        self.assertEqual(final["steps"][0]["substeps"], 2)
        predictions = [e for e in self.audits() if e["phase"] == "executor" and e["event"] == "model_request"]
        self.assertEqual([e["substep"] for e in predictions], [1, 2])
        self.assertEqual(len({e["request_id"] for e in predictions}), 2)
        self.assertEqual({e["phase"] for e in self.audits()}, {"planner", "executor", "assessment"})
        self.assertTrue(all(e["timestamp"] for e in self.audits()))
        self.assertTrue(any(e["event"] == "tool_finished" for e in self.audits()))
        responses = [e for e in self.audits() if e["event"] == "model_response"]
        self.assertTrue(all("usage" in e for e in responses))

    async def test_resume_does_not_grant_another_prediction(self):
        self.settings.limits.max_substeps = 1
        first = await self.invoke()
        self.answer(first, {"decision": "approve"})
        self.settings.limits.max_substeps = 100
        await self.invoke(resume=True)
        result = self.store.step_history("t", "a")[-1]
        self.assertEqual(result.error, "substep_budget_exhausted")
        self.assertEqual(result.substeps, 1)
        predictions = [e for e in self.audits() if e["phase"] == "executor" and e["event"] == "model_request"]
        self.assertEqual(len(predictions), 1)
        self.assertEqual(len(self.actions), 1, "Approved tools from the final allowed prediction may finish")

    async def test_transcript_redacts_configured_credentials_and_reasoning_signature(self):
        self.settings.models["default"].api_key = SecretStr("model-secret-test")
        self.settings.services.auth_token = SecretStr("service-secret-test")
        original = self.executing
        async def executing(messages, info):
            response = await original(messages, info)
            response.parts.insert(0, ThinkingPart("brief summary", signature="opaque-secret-test", provider_name="openai"))
            response.parts.insert(0, TextPart("model-secret-test service-secret-test readable conclusion"))
            return response
        self.executing = executing
        final = await self.invoke(approve=True)
        self.assertEqual(final["status"], "succeeded")
        transcript = json.dumps(self.audits())
        for secret in ("model-secret-test", "service-secret-test", "opaque-secret-test"):
            self.assertNotIn(secret, transcript)
        self.assertIn("readable conclusion", transcript)
        history = self.store.step_history("t", "a")[-1].history
        self.assertTrue(any(isinstance(part, ThinkingPart) and part.signature == "opaque-secret-test"
                            for message in history for part in message.parts))

    async def test_audit_response_survives_failed_result_persistence(self):
        original = Store.save_progress
        def fail(store, *args, **kwargs):
            if kwargs.get("results"):
                raise StoreError("storage_busy")
            return original(store, *args, **kwargs)
        with patch.object(Store, "save_progress", fail):
            with self.assertRaises(StoreError):
                await self.invoke(approve=True)
        self.assertEqual(self.store.read_task("t")["steps"], [])
        self.assertTrue(any(e["event"] == "model_response" and e["phase"] == "executor" for e in self.audits()))
        self.assertTrue(any(e["event"] == "tool_finished" for e in self.audits()))

    async def test_atomic_reservations_survive_new_owner_and_isolate_steps(self):
        with self.store.runner("t", new_task=("test", "parallel")) as token:
            self.assertEqual(self.store.reserve_model_request("t", token, 10, step_id="a", substep_limit=1), 1)
        store = Store(self.settings.state_dir)
        with store.runner("t", recover=True) as token:
            with self.assertRaisesRegex(StoreError, "substep_budget_exhausted"):
                store.reserve_model_request("t", token, 10, step_id="a", substep_limit=1)
            self.assertEqual(store.reserve_model_request("t", token, 10, step_id="b", substep_limit=1), 1)
        self.assertEqual(store.read_task("t")["used_requests"], 2)

    async def test_parallel_executors_use_independent_caps_without_equal_slices(self):
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.messages import ToolReturnPart
        import httpx2
        from noca_agent.clients import ServiceClients
        from noca_agent.orchestrator import Orchestrator
        self.settings.limits.max_substeps = 3
        self.settings.limits.max_model_requests = 6
        self.plans[0]["steps"].append({"id": "b", "description": "Independent check", "profile": "browser_use", "dependencies": []})
        async def executing(messages, info):
            if "browser" in {t.name for t in info.function_tools}:
                return ModelResponse(parts=[ToolCallPart("terminate", {"status": "completed", "conclusion": "Checked", "evidence": []})])
            observations = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
                            and isinstance(p.content, dict) and "observation_id" in p.content]
            if len(observations) < 2:
                return ModelResponse(parts=[ToolCallPart("terminal", {"command": "state"}, f"call-{len(observations)}")])
            return executor.ExecutorTests.finish(messages)
        async with ServiceClients(self.settings, transport=httpx2.MockTransport(self.service)) as clients:
            runner = Orchestrator(self.settings, self.store, clients, approval_required=lambda *args: False,
                                  approve_tools=True, planner_model=FunctionModel(self.planning), executor_model=FunctionModel(executing))
            final = await runner.run("t", "Verify release", "parallel")
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(final["used_requests"], 6)
        self.assertEqual({r["step_id"]: r["substeps"] for r in final["steps"]}, {"a": 3, "b": 1})

    async def test_failed_audit_write_prevents_model_execution(self):
        with patch.object(Store, "record_audit", side_effect=StoreError("storage_busy")):
            with self.assertRaises(StoreError):
                await self.invoke(approve=True)
        self.assertFalse(self.actions)
        self.assertEqual(self.plan_calls, 0)
        self.assertEqual(self.store.read_task("t")["used_requests"], 1)

    async def test_reservation_rollback_does_not_charge_or_advance_substep(self):
        with self.store.runner("t", new_task=("test", "sequential")) as token:
            with patch.object(Store, "_event", side_effect=StoreError("storage_busy")):
                with self.assertRaises(StoreError):
                    self.store.reserve_model_request("t", token, 10, step_id="a", substep_limit=2)
            self.assertEqual(self.store.read_task("t")["used_requests"], 0)
            self.assertEqual(self.store.reserve_model_request("t", token, 10, step_id="a", substep_limit=2), 1)

    async def test_resume_after_interrupted_skill_selection_keeps_first_prediction(self):
        from test_jev_skills import catalog

        self.settings.jev.skills = True
        self.settings.limits.max_substeps = 1
        self.settings.limits.max_model_requests = 5  # Enough to catch a repeated selection on resume.
        service = self.service

        async def pause_during_selection(request):
            if request.url.path == "/v1/systemone":
                self.store.queue_control("t", "pause-selection", "pause")
                await asyncio.Event().wait()  # Cancelled when the runner observes the pause.
            return await service(request)

        self.service = pause_during_selection
        with patch("noca_agent.executor.skills_for", return_value=catalog()):
            first = await asyncio.wait_for(self.invoke(), timeout=5)
            self.assertEqual(first["status"], "paused")
            self.assertEqual(first["used_requests"], 2)  # Plan and submitted selection.
            saved = self.store.latest_result("t", "a")
            self.assertEqual((saved.status, saved.substeps, saved.model_requests), ("interrupted", 0, 1))
            resumed = await self.invoke(resume=True)

        self.assertEqual(resumed["status"], "awaiting_input")
        self.assertEqual(resumed["used_requests"], 3)
        self.assertEqual(resumed["steps"][0]["substeps"], 1)
        self.assertEqual(len([e for e in self.audits() if e["event"] == "jev_request"]), 1)
        self.assertFalse(self.actions, "The resumed prediction must still wait for approval")

    async def test_legacy_checkpoint_counts_previous_executor_requests(self):
        first = await self.invoke()
        # Reproduce an older persisted step which predates the substeps field.
        with self.store._connection(write=True) as db:
            db.execute("UPDATE steps SET result=json_remove(result, '$.substeps') WHERE task_id='t'")
            db.execute("DELETE FROM events WHERE task_id='t' AND kind='model_request_started'")
        legacy = self.store.latest_result("t", "a")
        self.assertIsNone(legacy.substeps)
        self.assertNotIn("substeps", json.loads(encode_result(legacy)))
        self.answer(first, {"decision": "approve"})
        final = await self.invoke(resume=True)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["steps"][0]["substeps"], 2)

    async def test_concurrent_reservations_cannot_overrun_shared_ceiling(self):
        from concurrent.futures import ThreadPoolExecutor
        with self.store.runner("t", new_task=("test", "parallel")) as token:
            def reserve(step):
                try:
                    return self.store.reserve_model_request("t", token, 1, step_id=step, substep_limit=5)
                except StoreError as error:
                    return error.code
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(reserve, ("a", "b")))
        self.assertCountEqual(results, [1, "model_request_budget_exhausted"])
        self.assertEqual(self.store.read_task("t")["used_requests"], 1)

    async def test_process_exit_preserves_substep_reservation_and_audit(self):
        import os
        import subprocess
        import sys
        code = """
import os, sys
from pathlib import Path
from noca_agent.store import Store
store = Store(Path(sys.argv[1]))
with store.runner('t', new_task=('test', 'sequential')) as token:
    store.reserve_model_request('t', token, 10, step_id='a', substep_limit=1)
    store.record_audit('t', token, {'event': 'model_request', 'step_id': 'a', 'substep': 1})
    os._exit(17)
"""
        child = subprocess.run([sys.executable, "-c", code, str(self.settings.state_dir)],
                               capture_output=True, text=True, env=os.environ.copy(), timeout=30)
        self.assertEqual(child.returncode, 17, child.stderr)
        store = Store(self.settings.state_dir)
        with store.runner("t", recover=True) as token:
            with self.assertRaisesRegex(StoreError, "substep_budget_exhausted"):
                store.reserve_model_request("t", token, 10, step_id="a", substep_limit=1)
        self.assertEqual(store.read_task("t")["used_requests"], 1)
        self.assertTrue(any(e["kind"] == "audit" for e in store.events("t")))

    async def test_lower_limit_on_resume_blocks_next_prediction(self):
        self.settings.limits.max_substeps = 3
        first = await self.invoke()
        self.answer(first, {"decision": "approve"})
        self.settings.limits.max_substeps = 1
        final = await self.invoke(resume=True)
        self.assertEqual(final["checkpoint"]["substep_limit"], 1)
        self.assertEqual(self.store.step_history("t", "a")[-1].error, "substep_budget_exhausted")

    async def test_config_exposes_positive_substep_limit_to_harness(self):
        from noca_agent.config import load_settings, Limits
        from pydantic import ValidationError
        settings = load_settings(self.root / "agent.toml", environ={"NOCA_AGENT_LIMITS__MAX_SUBSTEPS": "7"})
        self.assertEqual(settings.limits.max_substeps, 7)
        for invalid in (0, -1):
            with self.assertRaises(ValidationError):
                Limits(max_substeps=invalid)

    async def test_durable_audit_is_visible_through_cli_events(self):
        import os
        import subprocess
        import sys
        await self.invoke(approve=True)
        completed = subprocess.run([sys.executable, "-m", "noca_agent", "--state-dir",
                                    str(self.settings.state_dir), "events", "--task-id", "t", "--limit", "1000"],
                                   capture_output=True, text=True, env=os.environ.copy(), timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(any(e["kind"] == "audit" for e in json.loads(completed.stdout)["data"]["events"]))


class RedactionTests(unittest.TestCase):
    def test_binary_and_secret_fields_are_omitted(self):
        output = redact({"api_key": "secret", "screenshot": "base64secret", "data": b"pixels",
                         "nested": {"signature": "encrypted", "password": "password"},
                         "text": "a configured-secret conclusion"}, ["configured-secret"])
        text = json.dumps(output)
        for hidden in ("base64secret", "pixels", "encrypted", "configured-secret"):
            self.assertNotIn(hidden, text)
        self.assertIn("conclusion", text)

    def test_json_arguments_and_urls_remove_credentials(self):
        value = redact({"args": '{"password":"unknown-password","access_token":"unknown-token"}',
                        "text": "https://user:pass@example.test/page?token=signed-secret#fragment Bearer abc-secret"})
        text = json.dumps(value)
        for secret in ("unknown-password", "unknown-token", "user:pass", "signed-secret", "abc-secret"):
            self.assertNotIn(secret, text)
        self.assertIn("example.test/page", text)

    def test_json_strings_stay_strings_after_redaction(self):
        # Audit must show what the model sent: a JSON-encoded list item is not an object.
        value = redact({"args": '{"actions": ["{\\"action\\": \\"click\\", \\"password\\": \\"hidden\\"}"]}'})
        self.assertIsInstance(value["args"], str)
        item = json.loads(value["args"])["actions"][0]
        self.assertIsInstance(item, str)
        self.assertEqual(json.loads(item)["action"], "click")
        self.assertNotIn("hidden", value["args"])
