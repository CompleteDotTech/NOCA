# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import ast
from copy import deepcopy
from dataclasses import asdict
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from pydantic_ai.exceptions import ModelHTTPError, UsageLimitExceeded
from pydantic_ai.messages import ModelResponse, ToolCallPart, RetryPromptPart
from pydantic_ai.models.function import FunctionModel

from noca_agent.config import load_settings
from noca_agent.planner import repair_plan_arguments, Plan, create_plan, assess_task
from noca_agent.executor import configured_model
from noca_agent.skill_library import MAX_ASSIGNED, SKILLS_DIR_ENV, load_library
from test_config import VALID


def step(identifier, dependencies=(), profile="terminal_use"):
    return {"id": identifier, "description": f"Perform and verify {identifier}",
            "profile": profile, "dependencies": list(dependencies), "reuse": False}


class PlanValidationTests(unittest.TestCase):
    def test_forward_references_and_independent_branches_are_preserved(self):
        data = {"steps": [step("verify", ["a", "b"]), step("a"), step("b")]}
        original = deepcopy(data)
        self.assertEqual(Plan.model_validate(data).model_dump(exclude={"steps": {"__all__": {"skills"}}})["steps"], original["steps"])
        self.assertEqual(data, original)

    def test_invalid_plans_are_rejected_without_repair(self):
        cases = [
            [], [step("a"), step("a")], [step("a", ["a"])],
            [step("a", ["missing"])], [step("a", ["b"]), step("b", ["a"])],
            [step("a", ["b", "b"]), step("b")], [step("../outside")],
            [step("a", profile="default")], [step("a", profile="planner")],
            [step("a", profile="verifier")], [{**step("a"), "description": "  "}],
            [{**step("a"), "status": "completed"}],
        ]
        for steps in cases:
            with self.subTest(steps=steps), self.assertRaises(ValidationError):
                Plan.model_validate({"steps": steps})

    def test_reused_steps_are_references_but_new_steps_need_a_definition(self):
        plan = Plan.model_validate({"steps": [{"id": "a", "reuse": True}, step("b", ["a"])]})
        self.assertIsNone(plan.steps[0].description)
        for incomplete in ({"id": "b"}, {"id": "b", "profile": "terminal_use"},
                           {"id": "b", "description": "Perform b"}):
            with self.subTest(step=incomplete), self.assertRaises(ValidationError):
                Plan.model_validate({"steps": [incomplete]})


def leaked_cases():
    return json.loads((Path(__file__).parent / "fixtures/leaked_plan_arguments.json").read_text())


def unrepairable_leak():
    return next(case["leaked"] for case in leaked_cases() if "description" in case["leaked"])


class PlanRepairTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        config = Path(self.temp.name) / "config.toml"
        config.write_text(VALID, encoding="utf-8")
        self.settings = load_settings(config, environ={})

    def test_recorded_leaks_repair_to_the_models_corrected_steps(self):
        recordings = leaked_cases() + [{"source": "earlier recorded fixture", "corrected_step_ids": None,
            "leaked": json.loads((Path(__file__).parent / "fixtures/malformed_plan_arguments.json").read_text())}]
        repaired = 0
        for case in recordings:
            with self.subTest(source=case["source"]):
                result = repair_plan_arguments(case["leaked"])
                if "description" in case["leaked"]:
                    self.assertIsNone(result)  # Flattened nested fields stay with correction.
                    continue
                fields, lost = result
                plan = Plan.model_validate(fields)
                if case["corrected_step_ids"] is not None:
                    self.assertEqual([s.id for s in plan.steps], case["corrected_step_ids"])
                self.assertTrue(set(lost) <= {"requirements"})
                repaired += 1
        self.assertEqual(repaired, len(recordings) - 1)

    def test_only_leaked_or_unambiguous_arguments_are_changed(self):
        self.assertIsNone(repair_plan_arguments({"steps": [step("a")], "requirements": ["x"]}))
        self.assertIsNone(repair_plan_arguments({"steps": "bad"}))
        self.assertIsNone(repair_plan_arguments("not json"))
        first = json.dumps(step("a"))
        # A gap in positions, or a nested leak, is ambiguous.
        self.assertIsNone(repair_plan_arguments({"steps": '<parameter name="$0">' + first, "$2": step("c")}))
        self.assertIsNone(repair_plan_arguments({"steps": '<parameter name="0"><parameter name="id">a'}))
        # Markup that does not open a field is left for validation, not reported as a repair.
        self.assertIsNone(repair_plan_arguments({"steps": 'Open it <parameter name="steps">[]', "requirements": []}))
        # A valid list and a leaked copy of it conflict whatever the argument order.
        leak = '<parameter name="steps">' + json.dumps([step("x")]) + '</parameter>'
        self.assertIsNone(repair_plan_arguments({"steps": [step("a")], "requirements": leak}))
        self.assertIsNone(repair_plan_arguments({"requirements": leak, "steps": [step("a")]}))
        self.assertIsNone(repair_plan_arguments({"steps": '<parameter name="$0">' + first,
                                                 "requirements": '<parameter name="steps">[]'}))
        fields, lost = repair_plan_arguments(json.dumps(
            {"steps": '<parameter name="$0">' + first, "$1": step("b"), "requirements": '<parameter name="$0">keep'}))
        self.assertEqual(([s["id"] for s in fields["steps"]], fields["requirements"], lost), (["a", "b"], ["keep"], []))

    def test_duplicate_positional_aliases_are_ambiguous(self):
        first = '<parameter name="$0">' + json.dumps(step("a"))
        for positions in ({"$1": step("b"), "1": step("c")}, {"1": step("c"), "$1": step("b")},
                          {"$1": step("b"), "$01": step("c")}):
            with self.subTest(keys=list(positions)):
                self.assertIsNone(repair_plan_arguments({"steps": first, **positions}))
        self.assertIsNone(repair_plan_arguments(json.dumps({
            "steps": [step("a")], "requirements": '<parameter name="$0">first', "1": "second", "$1": "third"})))

    def test_repeated_keys_are_not_repaired_in_raw_or_embedded_json(self):
        repeated = '{"id":"lost","id":"kept","reuse":true}'
        for args in (
            '{"steps":[{"id":"a","reuse":true}],"$1":{"id":"b","reuse":true},"$1":{"id":"c","reuse":true}}',
            {"steps": '<parameter name="$0">' + repeated},
            {"requirements": '<parameter name="steps">[' + repeated + ']'},
            {"steps": [step("a")], "$1": repeated},
        ):
            with self.subTest(args=args):
                self.assertIsNone(repair_plan_arguments(args))

    async def test_repaired_plan_needs_no_correction_request(self):
        leaked = next(case["leaked"] for case in leaked_cases() if list(case["leaked"]) == ["requirements"])
        requests, events = [], []

        def provider(request):
            requests.append(1)
            return httpx2.Response(200, json={
                "id": "response-1", "object": "chat.completion", "created": 0, "model": "test",
                "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                    "role": "assistant", "content": None, "tool_calls": [{
                        "id": "plan-1", "type": "function", "function": {
                            "name": "propose_plan", "arguments": json.dumps(leaked)}}]}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}})

        async with configured_model(self.settings.model_for("planner"), 60,
                                    transport=httpx2.MockTransport(provider)) as model:
            result = await create_plan("Verify", settings=self.settings, request_budget=3,
                                       model=model, audit=events.append)
        self.assertIsNone(result.error)
        self.assertIsInstance(result.output, Plan)
        self.assertEqual((result.model_requests, len(requests)), (1, 1))
        repaired = [e for e in events if e["event"] == "plan_arguments_repaired"]
        self.assertEqual(repaired[0]["lost_fields"], ["requirements"])
        self.assertNotIn("planning_validation_error", [e["event"] for e in events])


class PlannerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        config = Path(self.temp.name) / "config.toml"
        config.write_text(VALID, encoding="utf-8")
        self.settings = load_settings(config, environ={})

    async def proposed_schema(self, context=None, steps=None):
        schemas = {}

        def model(messages, info):
            schemas.update({t.name: t.parameters_json_schema for t in info.output_tools})
            return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": steps or [step("a")]})])

        result = await create_plan("Verify", settings=self.settings, request_budget=1,
                                   context=context, model=FunctionModel(model))
        self.assertIsInstance(result.output, Plan)
        return schemas["propose_plan"]

    async def test_constrained_initial_plan_schema_is_per_request(self):
        self.settings.limits.max_steps = 1
        baseline = await self.proposed_schema()
        self.settings.models["default"].constrained_planner_schema = True
        with patch.dict(os.environ, {SKILLS_DIR_ENV: self.temp.name}):
            schema = await self.proposed_schema(context={"plan": None})
        validate = Draft202012Validator(schema).is_valid
        valid = {"id": "a", "description": "Check", "profile": "browser_use"}
        self.assertTrue(validate({"steps": [valid]}))
        self.assertFalse(validate({"steps": [valid, {**valid, "id": "b"}]}))
        for key in ("description", "profile"):
            self.assertFalse(validate({"steps": [{**valid, key: None}]}))
            self.assertFalse(validate({"steps": [{k: v for k, v in valid.items() if k != key}]}))
        self.assertFalse(validate({"steps": [{**valid, "skills": ["invented"]}]}))
        self.assertFalse(validate({"steps": [{"id": "a", "reuse": True}]}))
        self.assertFalse({"skills", "reuse"} & set(schema["$defs"]["PlanStep"]["properties"]))
        self.settings.models["default"].constrained_planner_schema = False
        self.assertEqual(await self.proposed_schema(), baseline)
        self.assertEqual(baseline["$defs"]["PlanStep"]["required"], ["id"])

    async def test_constrained_replacement_advertises_references_and_real_skills(self):
        self.settings.models["default"].constrained_planner_schema = True
        previous = {"steps": [step("a")]}
        reference = {"id": "a", "reuse": True}
        fresh = {"id": "b", "description": "Check", "profile": "browser_use",
                 "dependencies": ["a"], "skills": ["web-browsing"]}
        directory = Path(__file__).parent / "fixtures" / "skills"
        with patch.dict(os.environ, {SKILLS_DIR_ENV: str(directory)}):
            schema = await self.proposed_schema(context={"plan": previous}, steps=[reference, fresh])
            skills = schema["$defs"]["PlanStep"]["properties"]["skills"]
            self.assertEqual(skills["items"]["enum"], sorted(load_library()))
            self.assertEqual(skills["maxItems"], MAX_ASSIGNED)
            self.assertTrue(skills["uniqueItems"])
            validate = Draft202012Validator(schema).is_valid
            self.assertTrue(validate({"steps": [reference, fresh]}))
            self.assertFalse(validate({"steps": [{"id": "a"}, fresh]}))
            self.assertFalse(validate({"steps": [{**reference, "description": "replace"}, fresh]}))
            for invalid in (["unknown"], ["web-browsing"] * 2, sorted(load_library())):
                self.assertFalse(validate({"steps": [reference, {**fresh, "skills": invalid}]}))
            self.settings.skills.enabled = False
            disabled = await self.proposed_schema()
            self.assertNotIn("skills", disabled["$defs"]["PlanStep"]["properties"])

    async def test_json_repairs_are_opt_in_and_still_require_valid_plans(self):
        payload = {"steps": json.dumps([{**step("private"), "dependencies": "[]"}])}
        events = []

        def model(messages, info):
            return ModelResponse(parts=[ToolCallPart("propose_plan", json.dumps(payload))])

        async def propose():
            return await create_plan("Check", settings=self.settings, request_budget=1,
                                     model=FunctionModel(model), audit=events.append)

        self.assertIsNone((await propose()).output)
        self.settings.models["default"].repair_json_arguments = True
        result = await propose()
        self.assertEqual(result.output.steps[0].id, "private")
        repairs = [e for e in events if e["event"] == "plan_arguments_repaired"]
        self.assertEqual([e["paths"] for e in repairs], [["$.steps", "$.steps[0].dependencies"]])
        self.assertNotIn("private", str(repairs))
        payload["steps"] = json.dumps([step("a", ["a"])])
        self.assertIsNone((await propose()).output)

    async def test_real_sdk_returns_typed_plan_without_execution_tools(self):
        data = {"steps": [step("desktop", profile="computer_use"),
                          step("browser", ["desktop"], "browser_use"),
                          step("verify", ["browser"])]}
        calls = []

        def model(messages, info):
            calls.append(messages)
            self.assertEqual(info.function_tools, [])
            return ModelResponse(parts=[ToolCallPart("propose_plan", data)])

        result = await create_plan("Install and verify the application", settings=self.settings,
                                   request_budget=3, model=FunctionModel(model))
        self.assertIsNone(result.error)
        self.assertEqual(result.output.model_dump(exclude={"steps": {"__all__": {"skills"}}})["steps"], data["steps"])
        self.assertEqual(result.model_requests, 1)
        self.assertEqual(len(calls), 1)

    async def test_plan_cut_off_at_output_limit_is_retried_once_with_a_brevity_note(self):
        data = {"steps": [step("verify")]}
        calls = []

        def model(messages, info):
            calls.append(messages)
            if len(calls) == 1:
                return ModelResponse(parts=[], finish_reason="length")
            return ModelResponse(parts=[ToolCallPart("propose_plan", data)])

        result = await create_plan("verify", settings=self.settings, request_budget=5, model=FunctionModel(model))
        self.assertIsNone(result.error)
        self.assertEqual(len(calls), 2)
        noted = lambda messages: any("cut off at the output token limit" in (getattr(m, "instructions", None) or "")
                                     for m in messages)
        self.assertFalse(noted(calls[0]))
        self.assertTrue(noted(calls[1]))

    async def test_plan_cut_off_twice_is_an_invalid_plan(self):
        calls = []

        def model(messages, info):
            calls.append(messages)
            return ModelResponse(parts=[], finish_reason="length")

        result = await create_plan("verify", settings=self.settings, request_budget=5, model=FunctionModel(model))
        self.assertEqual(result.error, "invalid_plan")
        self.assertEqual(len(calls), 2)

    def max_effort_settings(self):
        config = Path(self.temp.name) / "max.toml"
        config.write_text(VALID + '[models.planner]\nmodel = "test-model"\nbase_url = "https://model.example/v1"\n'
                          'api_key = "model-secret"\nreasoning_effort = "max"\n', encoding="utf-8")
        return load_settings(config, environ={})

    async def test_max_effort_plan_cut_off_is_retried_at_xhigh_then_high(self):
        data = {"steps": [step("verify")]}
        efforts, events = [], []

        def model(messages, info):
            efforts.append((info.model_settings or {}).get("openai_reasoning_effort"))
            if len(efforts) < 3:
                return ModelResponse(parts=[], finish_reason="length")
            return ModelResponse(parts=[ToolCallPart("propose_plan", data)])

        result = await create_plan("verify", settings=self.max_effort_settings(), request_budget=5,
                                   model=FunctionModel(model), audit=events.append)
        self.assertIsNone(result.error)
        # The first call keeps the model's own effort; only the retries override it.
        self.assertEqual(efforts, [None, "xhigh", "high"])
        self.assertEqual([e.get("effort") for e in events if e["event"] == "planning_truncated_retry"],
                         ["xhigh", "high"])

    async def test_unsupported_lower_effort_moves_to_the_next_one(self):
        from pydantic_ai.exceptions import ModelHTTPError
        data = {"steps": [step("verify")]}
        efforts, events = [], []

        def model(messages, info):
            effort = (info.model_settings or {}).get("openai_reasoning_effort")
            efforts.append(effort)
            if effort is None:
                return ModelResponse(parts=[], finish_reason="length")
            if effort == "xhigh":  # This model has max and high, but no xhigh.
                raise ModelHTTPError(400, "test-model", {"error": "unsupported reasoning_effort"})
            return ModelResponse(parts=[ToolCallPart("propose_plan", data)])

        result = await create_plan("verify", settings=self.max_effort_settings(), request_budget=5,
                                   model=FunctionModel(model), audit=events.append)
        self.assertIsNone(result.error)
        self.assertEqual(efforts, [None, "xhigh", "high"])
        self.assertEqual([e["effort"] for e in events if e["event"] == "planning_effort_unsupported"], ["xhigh"])

    async def test_no_lower_effort_supported_retries_at_the_configured_effort(self):
        from pydantic_ai.exceptions import ModelHTTPError
        data = {"steps": [step("verify")]}
        efforts = []

        def model(messages, info):
            effort = (info.model_settings or {}).get("openai_reasoning_effort")
            efforts.append(effort)
            if effort is not None:  # Only the configured max is accepted.
                raise ModelHTTPError(400, "test-model", {"error": "unsupported reasoning_effort"})
            if len(efforts) == 1:
                return ModelResponse(parts=[], finish_reason="length")
            return ModelResponse(parts=[ToolCallPart("propose_plan", data)])

        result = await create_plan("verify", settings=self.max_effort_settings(), request_budget=5,
                                   model=FunctionModel(model))
        self.assertIsNone(result.error)
        self.assertEqual(efforts, [None, "xhigh", "high", None])

    async def test_max_effort_plan_cut_off_at_every_effort_is_an_invalid_plan(self):
        calls = []

        def model(messages, info):
            calls.append(messages)
            return ModelResponse(parts=[], finish_reason="length")

        result = await create_plan("verify", settings=self.max_effort_settings(), request_budget=5,
                                   model=FunctionModel(model))
        self.assertEqual(result.error, "invalid_plan")
        self.assertEqual(len(calls), 3)

    async def test_max_effort_plan_that_succeeds_needs_no_retry(self):
        efforts = []

        def model(messages, info):
            efforts.append((info.model_settings or {}).get("openai_reasoning_effort"))
            return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": [step("verify")]})])

        result = await create_plan("verify", settings=self.max_effort_settings(), request_budget=5,
                                   model=FunctionModel(model))
        self.assertIsNone(result.error)
        self.assertEqual(efforts, [None])

    async def test_repeated_invalid_output_stops_after_two_corrections(self):
        calls = []

        def model(messages, info):
            calls.append(messages)
            return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": [step("a", ["a"])]})])

        result = await create_plan("verify", settings=self.settings, request_budget=5,
                                   model=FunctionModel(model))
        self.assertEqual(result.error, "invalid_plan")
        self.assertIsNone(result.output)
        self.assertEqual(result.model_requests, 3)
        self.assertEqual(len(calls), 3)

    async def test_recorded_malformed_plan_is_corrected_through_chat_transport(self):
        # Actual benchmark output whose nested step fields were flattened: repair
        # cannot recover it, so the model's own correction must.
        await self._assert_plan_correction(unrepairable_leak())

    async def test_duplicate_positional_aliases_require_model_correction(self):
        await self._assert_plan_correction({
            "steps": '<parameter name="$0">' + json.dumps(step("a")), "$1": step("b"), "1": step("c")})

    async def test_repeated_json_keys_require_model_correction(self):
        first, second = json.dumps(step("a")), json.dumps(step("b"))
        for raw in (
            '{"steps":[' + first + '],"$1":' + second + ',"$1":' + json.dumps(step("c")) + '}',
            '{"steps":[' + first + '],"steps":[' + second + ']}',
            '{"steps":[' + first + '],"requirements":["first"],"requirements":["second"]}',
            r'{"steps":[{"id":"first","\u0069d":"second","reuse":true}]}',
        ):
            with self.subTest(raw=raw):
                await self._assert_plan_correction(raw, ("duplicate",))

    async def test_json_string_repair_cannot_hide_repeated_step_keys(self):
        self.settings.models["default"].repair_json_arguments = True
        await self._assert_plan_correction(
            {"steps": '[{"id":"first","id":"second","reuse":true}]'}, ("list_type",))
        await self._assert_plan_correction(
            {"steps": '<parameter name="$0">{"id":"first","id":"second","reuse":true}'}, ("list_type",))

    async def test_repeated_key_corrections_obey_request_and_retry_limits(self):
        raw = '{"steps":[],"steps":[{"id":"last","reuse":true}]}'

        def model(messages, info):
            return ModelResponse(parts=[ToolCallPart("propose_plan", raw)])

        for budget, attempts, error in ((1, 1, "model_request_budget_exhausted"), (5, 3, "invalid_plan")):
            with self.subTest(budget=budget):
                result = await create_plan("Verify", settings=self.settings, request_budget=budget,
                                           model=FunctionModel(model))
                self.assertEqual((result.output, result.model_requests, result.error), (None, attempts, error))

    async def _assert_plan_correction(self, malformed, expected=("list_type", "extra_forbidden")):
        valid = {"requirements": ["Verify the requested result"], "steps": [step("verify")]}
        requests, reservations, events = [], [], []

        def provider(request):
            requests.append(json.loads(request.content))
            args = malformed if len(requests) == 1 else valid
            return httpx2.Response(200, json={
                "id": f"response-{len(requests)}", "object": "chat.completion",
                "created": 0, "model": "test",
                "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                    "role": "assistant", "content": None, "tool_calls": [{
                        "id": f"plan-{len(requests)}", "type": "function", "function": {
                            "name": "propose_plan", "arguments": args if isinstance(args, str) else json.dumps(args)
                        }}]}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            })

        async with configured_model(self.settings.model_for("planner"), 60,
                                    transport=httpx2.MockTransport(provider)) as model:
            result = await create_plan("Verify", settings=self.settings, request_budget=3,
                                       model=model, on_request=lambda: reservations.append(1), audit=events.append)
        self.assertIsNone(result.error)
        self.assertEqual(result.output.model_dump(exclude={"steps": {"__all__": {"skills"}}})["steps"], valid["steps"])
        self.assertEqual(result.model_requests, 2)
        self.assertEqual(len(reservations), 2)
        self.assertEqual(len(requests), 2)
        feedback = [m for m in requests[1]["messages"] if m["role"] == "tool"]
        self.assertEqual(feedback[0]["tool_call_id"], "plan-1")
        for detail in expected:
            self.assertIn(detail, feedback[0]["content"])
        self.assertEqual(sum(e["event"] == "model_response" for e in events), 2)
        self.assertIn("planning_validation_error", [e["event"] for e in events])
        self.assertNotIn("plan_arguments_repaired", [e["event"] for e in events])

    async def test_validation_correction_respects_remaining_and_configured_budget(self):
        for allocation, configured in [(1, 5), (5, 1)]:
            with self.subTest(allocation=allocation, configured=configured):
                self.settings.limits.max_model_requests = configured
                calls, reservations = [], []
                def model(messages, info):
                    calls.append(1)
                    return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": "invalid"})])
                result = await create_plan("Verify", settings=self.settings, request_budget=allocation,
                                           model=FunctionModel(model), on_request=lambda: reservations.append(1))
                self.assertEqual(result.error, "model_request_budget_exhausted")
                self.assertIsNone(result.output)
                self.assertEqual(result.model_requests, 1)
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(reservations), 1)

    async def test_graph_validation_feedback_can_be_corrected(self):
        calls = []
        def model(messages, info):
            calls.append(1)
            if len(calls) == 1:
                return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": [step("a", ["a"])]})])
            self.assertTrue(any(isinstance(p, RetryPromptPart) for m in messages for p in m.parts))
            return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": [step("a")]})])
        result = await create_plan("Verify", settings=self.settings, request_budget=3, model=FunctionModel(model))
        self.assertIsNone(result.error)
        self.assertEqual(result.model_requests, 2)

    async def test_review_rejection_is_returned_to_the_model_for_correction(self):
        calls, reviewed = [], []
        def model(messages, info):
            calls.append(1)
            if len(calls) == 1:
                return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": [step("a")]})])
            retry = [p for m in messages for p in m.parts if isinstance(p, RetryPromptPart)]
            self.assertIn("step_id_already_attempted", json.dumps(retry[-1].content))
            return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": [step("b")]})])
        def review(plan):
            reviewed.append([s.id for s in plan.steps])
            return "step_id_already_attempted" if plan.steps[0].id == "a" else None
        result = await create_plan("Verify", settings=self.settings, request_budget=3,
                                   model=FunctionModel(model), review=review)
        self.assertIsNone(result.error)
        self.assertEqual([s.id for s in result.output.steps], ["b"])
        self.assertEqual((reviewed, result.model_requests), ([["a"], ["b"]], 2))

    async def test_persistent_review_rejection_reports_its_reason(self):
        def model(messages, info):
            return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": [step("a")]})])
        result = await create_plan("Verify", settings=self.settings, request_budget=5,
                                   model=FunctionModel(model), review=lambda plan: "unchanged_failed_plan")
        self.assertEqual(result.error, "unchanged_failed_plan")
        self.assertEqual(result.model_requests, 3)

    async def test_later_schema_failure_does_not_report_an_old_review_rejection(self):
        calls = 0
        def model(messages, info):
            nonlocal calls
            calls += 1
            data = {"steps": [step("a")]} if calls == 1 else {"steps": []}
            return ModelResponse(parts=[ToolCallPart("propose_plan", data)])
        result = await create_plan("Verify", settings=self.settings, request_budget=5,
                                   model=FunctionModel(model), review=lambda plan: "step_id_already_attempted")
        self.assertEqual(result.error, "invalid_plan")
        self.assertEqual(result.model_requests, 3)

    async def test_failed_reservation_prevents_correction_request(self):
        calls, reservations = [], []
        def reserve():
            reservations.append(1)
            if len(reservations) == 2:
                raise UsageLimitExceeded("Shared budget exhausted")
        def model(messages, info):
            calls.append(1)
            return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": "invalid"})])
        result = await create_plan("Verify", settings=self.settings, request_budget=3,
                                   model=FunctionModel(model), on_request=reserve)
        self.assertEqual(result.error, "model_request_budget_exhausted")
        self.assertEqual(result.model_requests, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(reservations), 2)

    async def test_provider_failure_during_correction_is_counted_not_retried(self):
        calls = []
        def model(messages, info):
            calls.append(1)
            if len(calls) == 1:
                return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": "invalid"})])
            raise ModelHTTPError(400, "test", "private-secret")
        result = await create_plan("Verify", settings=self.settings, request_budget=5, model=FunctionModel(model))
        self.assertEqual(result.error, "model_http_400")
        self.assertEqual(result.model_requests, 2)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("private-secret", json.dumps(asdict(result)))

    async def test_assessment_validation_correction_preserves_typed_evidence(self):
        calls = []
        valid = {"conclusion": "Verified", "requirements": [{"requirement_id": "r1",
                 "status": "satisfied", "reason": "Observed", "evidence": [{"step_id": "a", "observation_id": "obs-1"}]}]}
        def model(messages, info):
            calls.append(1)
            return ModelResponse(parts=[ToolCallPart("assess", {"conclusion": "Verified", "requirements": "invalid"}
                                                    if len(calls) == 1 else valid)])
        result = await assess_task("Verify", settings=self.settings, request_budget=3,
                                   context={}, model=FunctionModel(model))
        self.assertIsNone(result.error)
        self.assertEqual(result.model_requests, 2)
        self.assertEqual(result.output.requirements[0].evidence[0].observation_id, "obs-1")

    async def test_zero_budget_does_not_construct_provider_or_call_model(self):
        with patch("noca_agent.planner.configured_model") as configured:
            result = await create_plan("verify", settings=self.settings, request_budget=0)
        configured.assert_not_called()
        self.assertEqual(asdict(result), {"output": None, "error": "model_request_budget_exhausted",
                                         "model_requests": 0})

    async def test_step_limit_is_enforced_after_model_output(self):
        self.settings.limits.max_steps = 1
        model = FunctionModel(lambda messages, info: ModelResponse(parts=[
            ToolCallPart("propose_plan", {"steps": [step("a"), step("b")]})]))
        result = await create_plan("verify", settings=self.settings, request_budget=2, model=model)
        self.assertEqual(result.error, "plan_step_limit_exceeded")
        self.assertIsNone(result.output)
        self.assertEqual(result.model_requests, 1)

    async def test_failed_attempts_are_counted_and_errors_redacted(self):
        self.settings.limits.model_retries = 0
        for exception, code in [(RuntimeError("private-secret"), "planning_error"),
                                (TimeoutError("private-secret"), "model_timeout"),
                                (ModelHTTPError(503, "test", "private-secret"), "model_http_503")]:
            with self.subTest(code=code):
                def model(messages, info):
                    raise exception

                result = await create_plan("verify", settings=self.settings, request_budget=2,
                                           model=FunctionModel(model))
                self.assertEqual(result.error, code)
                self.assertEqual(result.model_requests, 1)
                self.assertNotIn("private-secret", json.dumps(asdict(result)))

    async def check_relay_failure(self, respond, expected, attempts):
        config = self.settings.model_for("planner")
        config.api = "responses"
        config.base_url = "http://127.0.0.1:18427/p/profile/v1"
        requests, reservations, events = [], [], []

        def relay(request):
            requests.append(request.url.path)
            return respond(request)

        async with configured_model(config, 30, transport=httpx2.MockTransport(relay)) as model:
            with patch("noca_agent.audit.asyncio.sleep", new=AsyncMock()):
                result = await create_plan("verify", settings=self.settings, model=model,
                    request_budget=4, on_request=lambda: reservations.append(1), audit=events.append)
        self.assertEqual(result.error, expected)
        self.assertEqual(requests, ["/p/profile/v1/responses"] * attempts)
        self.assertEqual(result.model_requests, attempts)
        self.assertEqual(len(reservations), attempts)
        self.assertNotIn("private-secret", str((result, events)))

    async def test_chatgpt_relay_errors_precede_provider_retries_and_charge_each_attempt(self):
        quota = "subscription_sharing_usage_limit_exceeded"
        temporary = "subscription_sharing_usage_unavailable"
        for opted_in, status, code, retries, expected, attempts in (
            (True, 429, quota, 2, quota, 1),
            (True, 401, "chatgpt_login_required", 2, "chatgpt_login_required", 1),
            (True, 403, "chatgpt_consent_required", 0, "chatgpt_consent_required", 1),
            (True, 502, "stream_interrupted", 2, "stream_interrupted", 1),
            (True, 503, temporary, 2, temporary, 3),
            (True, 401, "private-secret", 2, "chatgpt_relay_error", 1),
            (False, 429, quota, 1, "model_http_429", 2),
        ):
            with self.subTest(status=status, code=code, opted_in=opted_in):
                self.settings.model_for("planner").chatgpt_plan = opted_in
                self.settings.limits.model_retries = retries

                def respond(request):
                    return httpx2.Response(status, json={"error": {"type": "chatgpt_plan_error",
                        "message": "private-secret", "code": code, "param": "private-secret"}})

                await self.check_relay_failure(respond, expected, attempts)

    async def test_chatgpt_retries_only_transport_failures_before_dispatch(self):
        self.settings.model_for("planner").chatgpt_plan = True
        self.settings.limits.model_retries = 1

        class InterruptedReply(httpx2.AsyncByteStream):
            def __init__(self, error):
                self.error = error

            async def __aiter__(self):
                # The relay already finished inference before sending this JSON.
                yield b'{"object":"response","status":"completed","output":['
                raise self.error

        for failure, attempts in (
            (httpx2.ConnectError, 2),
            (httpx2.ConnectTimeout, 2),
            (httpx2.PoolTimeout, 2),
            (httpx2.WriteTimeout, 1),
            (httpx2.ReadError, 1),
            (httpx2.ReadTimeout, 1),
        ):
            with self.subTest(failure=failure.__name__):
                def respond(request):
                    error = failure("private-secret", request=request)
                    if isinstance(error, (httpx2.ReadError, httpx2.ReadTimeout)):
                        return httpx2.Response(200, headers={"Content-Type": "application/json"},
                                               stream=InterruptedReply(error))
                    raise error

                await self.check_relay_failure(respond, "chatgpt_relay_error", attempts)

    async def test_chatgpt_retry_after_respects_retry_window(self):
        config = self.settings.model_for("planner")
        config.api, config.chatgpt_plan = "responses", True
        config.base_url = "http://127.0.0.1:18427/p/profile/v1"
        self.settings.limits.model_retries = 1
        self.settings.limits.model_retry_seconds = 120
        temporary = "subscription_sharing_usage_unavailable"
        for delay, expected in (("180", None), ("20", 20), ("2.5", 2), ("2147483648", 2)):
            with self.subTest(delay=delay):
                def relay(request):
                    return httpx2.Response(503, headers={"Retry-After": delay},
                        json={"error": {"type": "chatgpt_plan_error", "code": temporary}})
                async with configured_model(config, 30, transport=httpx2.MockTransport(relay)) as model:
                    with patch("noca_agent.audit.asyncio.sleep", new=AsyncMock()) as sleep, \
                            patch("noca_agent.audit.random.uniform", return_value=1):
                        result = await create_plan("verify", settings=self.settings, model=model, request_budget=2)
                self.assertEqual(result.error, temporary)
                if expected is None:
                    sleep.assert_not_awaited()
                    self.assertEqual(result.model_requests, 1)
                else:
                    sleep.assert_awaited_once_with(expected)
                    self.assertEqual(result.model_requests, 2)

    async def test_second_correction_can_recover_recorded_malformed_arguments(self):
        malformed = unrepairable_leak()
        calls, reservations = [], []
        def model(messages, info):
            calls.append(messages)
            return ModelResponse(parts=[ToolCallPart("propose_plan", malformed if len(calls) < 3
                                                    else {"steps": [step("a")]})])
        result = await create_plan("Verify", settings=self.settings, request_budget=3,
                                   model=FunctionModel(model), on_request=lambda: reservations.append(1))
        self.assertIsNone(result.error)
        self.assertEqual(result.model_requests, 3)
        self.assertEqual(len(reservations), 3)
        feedback = [p.content for m in calls[-1] for p in m.parts if isinstance(p, RetryPromptPart)]
        self.assertTrue(any("JSON arrays" in str(p) for p in feedback))

    async def test_503_then_invalid_output_recovers_with_counted_requests(self):
        calls, reservations, events = [], [], []
        def model(messages, info):
            calls.append(messages)
            if len(calls) == 1:
                raise ModelHTTPError(503, "test", "private-secret")
            return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": "bad"} if len(calls) == 2
                                                    else {"steps": [step("a")]})])
        with patch("noca_agent.audit.asyncio.sleep", new=AsyncMock()):
            result = await create_plan("Verify", settings=self.settings, request_budget=3,
                                       model=FunctionModel(model), on_request=lambda: reservations.append(1),
                                       audit=events.append)
        self.assertIsNone(result.error)
        # The provider retry is charged but does not add a correction prompt.
        self.assertEqual(result.model_requests, 3)
        self.assertEqual(len(reservations), 3)
        self.assertEqual(sum(e["event"] == "model_request" for e in events), 2)
        self.assertEqual(sum(e["event"] == "model_retry" for e in events), 1)
        self.assertFalse(any("temporarily unavailable" in str(p.content) for m in calls[-1] for p in m.parts
                             if isinstance(p, RetryPromptPart)))
        self.assertNotIn("private-secret", str(events))

    async def test_503_retry_cannot_exceed_budget_or_failed_reservation(self):
        for budget in [1, 3]:
            calls, reservations = [], []
            def reserve():
                reservations.append(1)
                if len(reservations) == 2:
                    raise UsageLimitExceeded("Reservation denied")
            def model(messages, info):
                calls.append(1)
                raise ModelHTTPError(503, "test", "private-secret")
            with patch("noca_agent.audit.asyncio.sleep", new=AsyncMock()):
                result = await create_plan("Verify", settings=self.settings, request_budget=budget,
                                           model=FunctionModel(model), on_request=reserve)
            self.assertEqual(result.error, "model_request_budget_exhausted")
            self.assertEqual(result.model_requests, 1)
            self.assertEqual(len(calls), 1)

    async def test_cancellation_during_503_backoff_propagates(self):
        started = asyncio.Event()
        async def pause(delay):
            started.set()
            await asyncio.Event().wait()
        def model(messages, info):
            raise ModelHTTPError(503, "test", "private-secret")
        with patch("noca_agent.audit.asyncio.sleep", side_effect=pause):
            task = asyncio.create_task(create_plan("Verify", settings=self.settings,
                                                  request_budget=3, model=FunctionModel(model)))
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_cancellation_propagates(self):
        started = asyncio.Event()

        async def model(messages, info):
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(create_plan("verify", settings=self.settings,
                                              request_budget=2, model=FunctionModel(model)))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_invalid_caller_inputs_fail_before_model_construction(self):
        for query, budget in [(" ", 1), ("verify", -1), ("verify", True), ("verify", 1.5)]:
            with self.subTest(query=query, budget=budget), self.assertRaises(ValueError):
                await create_plan(query, settings=self.settings, request_budget=budget)


    async def test_503_and_repeated_invalid_output_have_bounded_retries(self):
        calls = []
        def model(messages, info):
            calls.append(1)
            if len(calls) == 1:
                raise ModelHTTPError(503, "test", "private-secret")
            return ModelResponse(parts=[ToolCallPart("propose_plan", {"steps": "bad"})])
        with patch("noca_agent.audit.asyncio.sleep", new=AsyncMock()):
            result = await create_plan("Verify", settings=self.settings, request_budget=10,
                                       model=FunctionModel(model))
        self.assertEqual(result.error, "invalid_plan")
        self.assertEqual(result.model_requests, 4)
        self.assertEqual(len(calls), 4)


@unittest.skipUnless(os.environ.get("NOCA_LEGACY_ROOT"), "set NOCA_LEGACY_ROOT for source comparisons")
class LegacyPlannerComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Run the actual pure converter, without importing legacy startup/config.
        source = Path(os.environ["NOCA_LEGACY_ROOT"]) / "app/workflow/parallel_planner.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        owner = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ParallelPlanner")
        convert = deepcopy(next(n for n in owner.body if isinstance(n, ast.FunctionDef)
                                and n.name == "convert_to_execution_plan"))
        convert.decorator_list = []
        adjust = deepcopy(next(n for n in owner.body if isinstance(n, ast.AsyncFunctionDef)
                               and n.name == "adjust_at_checkpoint"))
        future = ast.parse("from __future__ import annotations").body[0]
        namespace = {"ParallelPlanStep": SimpleNamespace, "ExecutionPlan": SimpleNamespace,
                     "logger": SimpleNamespace(warning=lambda message: None, info=lambda message: None)}
        exec(compile(ast.Module(body=[future, convert, adjust], type_ignores=[]), str(source), "exec"), namespace)
        cls.convert = staticmethod(namespace["convert_to_execution_plan"])
        cls.adjust = staticmethod(namespace["adjust_at_checkpoint"])

    def test_dependency_branches_match_legacy_for_ordered_valid_plans(self):
        data = {"steps": [step("a"), step("b"), step("verify", ["a", "b"])]}
        old = self.convert(data, plan_id="baseline")
        new = Plan.model_validate(data)
        self.assertEqual({s.id: s.dependencies for s in new.steps},
                         {s.id: s.dependencies for s in old.steps.values()})

    def test_forward_dependency_is_preserved_instead_of_legacy_silent_drop(self):
        data = {"steps": [step("verify", ["prepare"]), step("prepare")]}
        old = self.convert(data, plan_id="baseline")
        self.assertEqual(old.steps["verify"].dependencies, [])
        new = Plan.model_validate(data)
        self.assertEqual(new.steps[0].dependencies, ["prepare"])

    def test_legacy_skips_adjustment_after_final_step_even_if_work_was_missed(self):
        # Contrast with the integrated missing-work test: NOCA still assesses
        # requirements and can add work after every generated step has finished.
        owner = SimpleNamespace(build_group_summary=lambda *args: "Finished the generated steps")
        plan = SimpleNamespace(steps={"a": SimpleNamespace(status="completed", description="Partial objective")})
        adjusted = asyncio.run(self.adjust(owner, 0, ["a"], {"a": "done"}, plan,
                                           active_plan_id="baseline", notebook=None))
        self.assertFalse(adjusted)
