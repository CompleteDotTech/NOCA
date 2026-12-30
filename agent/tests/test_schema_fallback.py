# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise provider rejection and correction through the SDK with no external calls."""

import json
from pathlib import Path
import tempfile
import unittest

import httpx2

from noca_agent.clients import ServiceClients
from noca_agent.config import Settings
from noca_agent.executor import configured_model, execute_step
from noca_agent.planner import Plan, create_plan

PATTERN = "Invalid tool schema: keyword 'pattern' is not supported in tools[0].function.parameters"
UNION = "Invalid schema for function 'computer_action': oneOf is not supported"
TAGGED_UNION = ("Invalid schema for function 'computer_action': "
                "In context=('properties', 'actions', 'items'), 'anyOf' is not permitted")


def reply(name, args, call_id="c1"):
    raw = args if isinstance(args, str) else json.dumps(args)
    tool = {"type": "function", "id": call_id, "function": {"name": name, "arguments": raw}}
    message = {"role": "assistant", "content": None, "tool_calls": [tool]}
    return httpx2.Response(200, json={
        "object": "chat.completion", "model": "noca/general", "created": 1, "id": "r1",
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}]})


def reject(message, status=400):
    return httpx2.Response(status, json={"error": {"message": message}})


def actions(request):
    tool = next(t["function"] for t in request["tools"] if t["function"]["name"] == "computer_action")
    return tool["parameters"]["properties"]["actions"]


class SchemaFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def run_agent(self, identity, responses, *, planner=False, budget=3, retries=2,
                        alias="noca/general", **overrides):
        sent, events, charged = [], [], []
        settings = Settings(models={"default": dict(model=alias, profile_model=identity,
                            base_url="https://mock.invalid/v1", **overrides)}, limits={"model_retries": retries})

        def provider(request):
            sent.append(json.loads(request.content))
            return responses[len(sent)-1]

        def no_controller(request):
            raise AssertionError("No controller call should be needed")

        async with configured_model(settings.model_for("default"), 10,
                                    transport=httpx2.MockTransport(provider)) as model:
            kwargs = dict(model=model, settings=settings, request_budget=budget,
                          on_request=lambda: charged.append(1), audit=events.append)
            if planner:
                result = await create_plan("Check the screen", **kwargs)
            else:
                with tempfile.TemporaryDirectory() as d:
                    async with ServiceClients(settings, transport=httpx2.MockTransport(no_controller)) as clients:
                        result = await execute_step(step_id="a", profile="computer_use", instructions="Finish",
                                                    workspace=Path(d), clients=clients,
                                                    approval_required=lambda *_: True, **kwargs)
        self.assertEqual(len(sent), result.model_requests)
        self.assertEqual(len(charged), len(sent))
        self.assertTrue(all(r["model"] == alias for r in sent))
        return result, sent, events

    async def test_plan_retries_only_the_provider_request_and_validates_the_result(self):
        steps = [{"id": "one", "description": "Read the screen", "profile": "computer_use"}]
        for family in ("qwen3-vl-8b-instruct", "deepseek-v4.1-flash-1017", "kimi-k3", "glm-5.4"):
            with self.subTest(family=family):
                result, sent, events = await self.run_agent("local:lab/" + family, [
                    reject(PATTERN + " private-error-body", 422),
                    reply("propose_plan", {"steps": json.dumps(steps)})], planner=True)
                self.assertIsInstance(result.output, Plan)
                first, second = sent
                self.assertEqual(first["messages"], second["messages"])
                self.assertIn('"pattern":', json.dumps(first["tools"]))
                self.assertNotIn('"pattern":', json.dumps(second["tools"]))
                self.assertEqual(sum(e["event"] == "model_request" for e in events), 1)
                self.assertEqual(sum(e["event"] == "schema_fallback" for e in events), 1)
                self.assertNotIn("private-error-body", str(events))

    async def test_action_fallback_preserves_bounds_and_carries_forward_in_this_step_only(self):
        bad = reply("computer_action", {"state_id": "a", "actions": [{"action": "invalid"}]})
        end = reply("terminate", {"status": "completed", "conclusion": "Done", "evidence": []})
        result, sent, events = await self.run_agent("local:qwen3.5-9b", [reject(UNION), bad, end])
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.substeps, 2)
        self.assertIn("oneOf", actions(sent[0])["items"])
        self.assertEqual(sent[0]["messages"], sent[1]["messages"])
        for request in sent[1:]:
            self.assertEqual(actions(request)["items"]["type"], "object")
            self.assertEqual(actions(request)["maxItems"], 20)
        self.assertTrue(any(e["event"] == "tool_validation_error" for e in events))
        self.assertFalse(any(e["event"] == "tool_started" for e in events))
        _, fresh, _ = await self.run_agent("local:qwen3.5-9b", [end])
        self.assertIn("oneOf", actions(fresh[0])["items"])

    async def test_gemini_corrects_invalid_arguments_before_approval(self):
        deep = "[" * 300 + "0" + "]" * 300
        corrected = {"state_id": "s1", "actions": [
            {"action": "set_value", "target": {"ref": "@e3"}, "value": None}]}
        for bad in ('{"state_id":"s1","actions":[', '{"actions":' + deep + '}',
                    {"state_id": "s1", "actions": [deep]}):
            with self.subTest(bad=str(bad)[:32]):
                result, sent, events = await self.run_agent("openai:google/gemini-3.8-flash", [
                    reply("computer_action", bad), reply("computer_action", corrected, "c2")],
                    alias="google/gemini-3.8-flash", budget=2)
                self.assertEqual(result.status, "awaiting_input", result.error)
                self.assertEqual(len(sent), 2)
                feedback = [m for m in sent[1]["messages"] if m["role"] == "tool"]
                self.assertEqual([m["tool_call_id"] for m in feedback], ["c1"])
                approval, = result.human_request.approvals
                self.assertEqual((approval["call_id"], approval["args"]), ("c2", corrected))
                self.assertFalse(any(e["event"] == "tool_started" for e in events))

    async def test_malformed_qwen_action_uses_existing_correction_turn(self):
        bad = reply("computer_action", {"state_id": "a", "actions": ["click"]})
        end = reply("terminate", {"status": "completed", "conclusion": "Done", "evidence": []})
        result, sent, events = await self.run_agent("local:qwen4-27b", [bad, end])
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.substeps, 2)
        self.assertIn("oneOf", actions(sent[0])["items"])
        self.assertEqual(actions(sent[1])["items"]["type"], "object")
        self.assertFalse(any(e["event"] == "model_retry" for e in events))

    async def test_tagged_action_items_can_retry_with_a_flat_schema(self):
        end = reply("terminate", {"status": "completed", "conclusion": "Done", "evidence": []})
        result, sent, events = await self.run_agent(
            "local:qwen3.5-9b", [reject(TAGGED_UNION), end], schema_compatibility="tagged_unions")
        self.assertEqual(result.status, "completed", result.error)
        first, second = sent
        self.assertIn("anyOf", actions(first)["items"])
        self.assertEqual(actions(second)["items"]["type"], "object")
        self.assertEqual(actions(second)["maxItems"], 20)
        self.assertEqual(first["messages"], second["messages"])
        self.assertEqual([e["mode"] for e in events if e["event"] == "schema_fallback"], ["flat_actions"])

    async def test_tagged_retry_requires_an_explicit_action_item_rejection(self):
        cases = (
            (TAGGED_UNION.replace("'items'", "'items', 'properties', 'target'"), {}),
            (TAGGED_UNION.replace("'anyOf'", "'title'") + " ('anyOf' is supported)", {}),
            (TAGGED_UNION.replace("computer_action", "other_tool"), {}),
            (TAGGED_UNION, {"flat_actions": False}),
            (TAGGED_UNION, {"budget": 1}),
        )
        for message, overrides in cases:
            with self.subTest(message=message, overrides=overrides):
                result, sent, events = await self.run_agent(
                    "local:qwen3.5-9b", [reject(message)], schema_compatibility="tagged_unions", **overrides)
                self.assertEqual(len(sent), 1)
                self.assertEqual(result.status, "failed")
                self.assertFalse(any(e["event"] == "schema_fallback" for e in events))

    async def test_protected_routes_and_unrelated_errors_never_trigger_schema_retries(self):
        controls = ("anthropic:claude-opus-5-5", "openai:gpt-6-luna", "openai:google/gemini-3.8-flash",
                    "nvidia:nvidia/qwen/qwen3.8-flash-next", "local:unknown")
        for identity in controls:
            for message in (PATTERN, UNION, TAGGED_UNION):
                with self.subTest(identity=identity, message=message):
                    result, sent, _ = await self.run_agent(identity, [reject(message)])
                    self.assertEqual(result.error, "model_http_400")
                    self.assertEqual(len(sent), 1)
        for message in ("Invalid input", "Unsupported tool schema", "The user pattern is not supported",
                        "Invalid schema for function 'computer_action': anyOf is not supported",
                        "Invalid schema for function 'other_tool': oneOf is not supported"):
            result, sent, _ = await self.run_agent("local:qwen3-vl-8b", [reject(message)])
            self.assertEqual(result.error, "model_http_400")
            self.assertEqual(len(sent), 1)

    async def test_nested_argument_error_keeps_the_original_action_schema(self):
        bad = reply("computer_action", {"state_id": "a", "actions": [
            {"action": "hotkey", "keys": "Ctrl"}]})
        end = reply("terminate", {"status": "completed", "conclusion": "Done", "evidence": []})
        result, sent, events = await self.run_agent("local:qwen3.5-9b", [bad, end])
        self.assertEqual(result.status, "completed")
        self.assertIn("oneOf", actions(sent[1])["items"])
        self.assertTrue(any(e["event"] == "tool_validation_error" for e in events))
        self.assertFalse(any(e["event"] == "schema_fallback" for e in events))

    async def test_recovery_is_bounded_and_respects_explicit_settings(self):
        for overrides, count in (({}, 2), ({"budget": 1}, 1), ({"retries": 0}, 1),
                                 ({"omit_tool_patterns": False}, 1)):
            with self.subTest(overrides=overrides):
                result, sent, events = await self.run_agent(
                    "local:deepseek-v4-pro", [reject(PATTERN) for _ in range(3)], planner=True, **overrides)
                self.assertEqual(len(sent), count)
                self.assertEqual(sum(e["event"] == "schema_fallback" for e in events), count - 1)
                self.assertEqual(sum(e["event"] == "model_retry" for e in events), count - 1)
                self.assertIsNone(result.output)
