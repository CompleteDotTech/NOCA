# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Managed human interaction through the real SDK and transactional store."""
import asyncio
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

import httpx2
from pydantic import SecretStr
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from noca_agent.chatgpt_errors import ChatGPTPlanError
from noca_agent.clients import ServiceClients
from noca_agent.config import load_settings
from noca_agent.orchestrator import Orchestrator, _settle_operations, control_task
from noca_agent.store import Store, StoreError
from test_config import VALID
from interaction_fixtures import screenshot, action_result
from test_executor import PNG


def prompt_payload(messages):
    """The JSON payload of the last prompt; evidence screenshots may follow it."""
    content = messages[-1].parts[0].content
    return json.loads(content[0] if isinstance(content, list) else content)


class ControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config = self.root / "agent.toml"
        config.write_text(VALID, encoding="utf-8")
        self.settings = load_settings(config, state_dir=self.root / "state", environ={})
        self.store = Store(self.settings.state_dir, create=True)
        self.actions = []
        self.question = None
        self.planner_question = False
        self.pause_on_action = False
        self.cwd = "/tmp"
        self.plan_calls = 0
        self.snapshot_control = None
        self.unavailable = False
        self.plans = [{"steps": [{"id": "a", "description": "Perform and verify a", "profile": "terminal_use", "dependencies": []}]}]

    async def service(self, request):
        if self.unavailable:
            return httpx2.Response(503)
        if request.url.path == "/operation/state" and self.snapshot_control:
            kind, self.snapshot_control = self.snapshot_control, None
            self.store.queue_control("t", "during-snapshot", kind)
        if request.url.path == "/command/execute":
            self.actions.append(json.loads(request.content)["command"])
            if self.pause_on_action:
                self.pause_on_action = False
                self.store.queue_control("t", "pause", "pause")
        return httpx2.Response(200, json={"success": True, "return_code": 0,
                                         "output": "verified", "working_directory": self.cwd})

    async def planning(self, messages, info):
        context = prompt_payload(messages)["context"]
        if any(t.name == "propose_plan" for t in info.output_tools):
            if self.planner_question and not context.get("responses"):
                return ModelResponse(parts=[ToolCallPart("clarify", {"question": "Which release?"})])
            plan = self.plans[min(self.plan_calls, len(self.plans)-1)]
            self.plan_calls += 1
            return ModelResponse(parts=[ToolCallPart("propose_plan", plan)])
        last = next(r for r in reversed(context["results"]) if r["output"] and r["output"]["evidence"])
        return ModelResponse(parts=[ToolCallPart("assess", {"conclusion": "Verified", "requirements": [
            {"requirement_id": r["requirement_id"], "status": "satisfied", "reason": "Observed",
             "evidence": [{"step_id": last["step_id"], "observation_id": last["output"]["evidence"][0]}]}
            for r in context["requirements"]]})])

    async def executing(self, messages, info):
        observed = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
                    and isinstance(p.content, dict) and "observation_id" in p.content]
        if observed:
            return ModelResponse(parts=[ToolCallPart("terminate", {"status": "completed", "conclusion": "Verified",
                                                                   "evidence": [observed[-1]["observation_id"]]})])
        if any(isinstance(p, ToolReturnPart) and "denied" in str(p.content).lower() for m in messages for p in m.parts):
            return ModelResponse(parts=[ToolCallPart("ask_user", {"question": "The action was denied. What alternative should I use?"})])
        if self.question and "release A" not in str(messages):
            return ModelResponse(parts=[ToolCallPart("ask_user", {"question": self.question})])
        return ModelResponse(parts=[ToolCallPart("terminal", {"command": "run", "shell_command": "echo verified"}, "action")])

    async def invoke(self, *, resume=False, approve=False):
        self.store = Store(self.settings.state_dir)
        async with ServiceClients(self.settings, transport=httpx2.MockTransport(self.service)) as clients:
            runner = Orchestrator(self.settings, self.store, clients, approve_tools=approve,
                                  approval_required=lambda tool, args: not approve,
                                  planner_model=FunctionModel(self.planning), executor_model=FunctionModel(self.executing))
            return await (runner.resume("t") if resume else runner.run("t", "Verify release", "sequential"))

    def answer(self, state, response):
        request = next(r for r in state["requests"] if r["kind"] == "input" and r["status"] == "pending")
        self.store.respond("t", request["id"], response)
        return request["id"]

    async def test_planning_question_respond_resume_completes(self):
        self.planner_question = True
        first = await self.invoke(approve=True)
        self.assertEqual(first["status"], "awaiting_input")
        self.assertEqual(self.actions, [])
        request = self.answer(first, {"answer": "release A"})
        final = await self.invoke(resume=True, approve=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(len(self.actions), 1)
        self.assertGreater(final["used_requests"], first["used_requests"])
        self.assertEqual(next(r["status"] for r in final["requests"] if r["id"] == request), "consumed")
        self.assertIn("release A", str(final["final"]))

    async def test_resume_refuses_history_that_depends_on_a_missing_archive(self):
        # Rows saved before archive tracking list no archives; resume must still
        # check what their history depends on before any continuation acts.
        from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, UserPromptPart
        from noca_agent.compaction import SUMMARY_PREFIX
        first = await self.invoke()
        self.assertEqual(first["status"], "awaiting_input")
        row = json.loads(sqlite3.connect(self.settings.state_dir / "tasks.sqlite3").execute(
            "SELECT result FROM steps WHERE task_id='t' AND id='a' ORDER BY revision DESC").fetchone()[0])
        self.assertEqual(row.get("archives"), [])
        path = Path(row["history"]["path"])
        history = ModelMessagesTypeAdapter.validate_json(path.read_bytes())
        missing = "context-" + "d" * 32 + ".json"
        history.insert(1, ModelRequest(parts=[UserPromptPart(
            f"{SUMMARY_PREFIX} (secondhand). Original trace: {missing} (4 messages).\nSummary.")]))
        path.write_bytes(ModelMessagesTypeAdapter.dump_json(history))
        self.answer(first, {"decision": "approve"})
        with self.assertRaises(StoreError) as error:
            await self.invoke(resume=True)
        self.assertEqual(error.exception.code, "missing_artifact")
        self.assertEqual(self.actions, [])

    async def test_removing_configured_global_cap_does_not_remove_checkpoint_cap(self):
        self.settings.limits.max_model_requests = 30
        self.question = "Which release?"
        first = await self.invoke(approve=True)
        self.answer(first, {"answer": "release A"})
        self.settings.limits.max_model_requests = None
        final = await self.invoke(resume=True, approve=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(final["checkpoint"]["request_limit"], 30)
        self.assertGreater(final["used_requests"], first["used_requests"])

    async def test_uncapped_resume_can_apply_explicit_cap(self):
        self.settings.limits.max_model_requests = None
        self.question = "Which release?"
        first = await self.invoke(approve=True)
        self.assertIsNone(first["checkpoint"]["request_limit"])
        self.answer(first, {"answer": "release A"})
        self.settings.limits.max_model_requests = 30
        final = await self.invoke(resume=True, approve=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(final["checkpoint"]["request_limit"], 30)
        self.assertGreater(final["used_requests"], first["used_requests"])

    async def test_step_question_and_budget_survive_fresh_owner(self):
        self.settings.limits.max_model_requests = 30
        self.question = "Which release?"
        first = await self.invoke(approve=True)
        self.answer(first, {"answer": "release A"})
        self.settings.limits.max_model_requests += 100
        self.settings.limits.max_steps += 100
        final = await self.invoke(resume=True, approve=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(final["checkpoint"]["request_limit"], first["checkpoint"]["request_limit"])
        self.assertEqual(final["checkpoint"]["step_limit"], first["checkpoint"]["step_limit"])
        self.assertEqual(final["checkpoint"]["attempted"], 1)
        self.assertEqual(len(self.actions), 1)

    async def test_approval_executes_once_and_retry_cannot_resume_terminal_task(self):
        first = await self.invoke()
        self.assertEqual(first["status"], "awaiting_input")
        self.assertFalse(self.actions)
        request = self.answer(first, {"decision": "approve"})
        self.store.respond("t", request, {"decision": "approve"})
        final = await self.invoke(resume=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(len(self.actions), 1)
        with self.assertRaisesRegex(StoreError, "terminal_task"):
            await self.invoke(resume=True)
        self.assertEqual(len(self.actions), 1)

    async def test_denial_never_executes_the_deferred_action(self):
        first = await self.invoke()
        request = self.answer(first, {"decision": "deny"})
        final = await self.invoke(resume=True)
        self.assertFalse(self.actions)
        self.assertEqual(final["status"], "awaiting_input")
        self.assertEqual(next(r["status"] for r in final["requests"] if r["id"] == request), "consumed")

    async def test_changed_target_requires_new_approval(self):
        first = await self.invoke()
        old = self.answer(first, {"decision": "approve"})
        self.cwd = "/changed"
        renewed = await self.invoke(resume=True)
        self.assertFalse(self.actions)
        self.assertEqual(renewed["status"], "awaiting_input")
        self.assertEqual(next(r["status"] for r in renewed["requests"] if r["id"] == old), "superseded")
        self.assertEqual(renewed["used_requests"], first["used_requests"])
        self.answer(renewed, {"decision": "approve"})
        final = await self.invoke(resume=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(len(self.actions), 1)

    async def test_pause_settles_action_and_resume_does_not_repeat_it(self):
        self.pause_on_action = True
        first = await self.invoke(approve=True)
        self.assertEqual(first["status"], "paused")
        self.assertEqual(len(self.actions), 1)
        self.assertFalse(first["checkpoint"]["in_flight"])
        final = await self.invoke(resume=True, approve=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(len(self.actions), 1)

    async def test_stop_inactive_waiting_task_supersedes_input(self):
        first = await self.invoke()
        stopped = await control_task(self.store, "t", "stop")
        self.assertEqual(stopped["task_status"], "stopped")
        self.assertFalse(self.actions)
        state = self.store.read_task("t")
        self.assertEqual(state["requests"][0]["status"], "superseded")
        self.assertEqual((await control_task(self.store, "t", "stop"))["status"], "applied")
        with self.assertRaisesRegex(StoreError, "terminal_task"):
            self.answer(first, {"decision": "approve"})

    async def test_unanswered_and_active_tasks_cannot_resume(self):
        first = await self.invoke()
        with self.assertRaisesRegex(StoreError, "unanswered_input"):
            await self.invoke(resume=True)
        self.assertEqual(self.store.read_task("t"), first)
        self.answer(first, {"decision": "approve"})
        with self.store.runner("t"):
            with self.assertRaisesRegex(StoreError, "runner_active"):
                await self.invoke(resume=True)

    async def test_replan_invalidates_previous_action_approval(self):
        first = await self.invoke()
        old = self.answer(first, {"decision": "approve"})
        self.plans.append({"steps": [{"id": "b", "description": "Verify the corrected request", "profile": "terminal_use", "dependencies": []}]})
        self.store.queue_control("t", "replan", "replan", {"message": "Use the corrected action"})
        next_state = await self.invoke(resume=True)
        self.assertEqual(next_state["status"], "awaiting_input", next_state["final"])
        self.assertFalse(self.actions)
        self.assertEqual(next(r["status"] for r in next_state["requests"] if r["id"] == old), "superseded")
        self.assertTrue(any(r["status"] == "pending" and r["id"] != old for r in next_state["requests"]))

    async def test_stop_arriving_during_pause_wins(self):
        self.pause_on_action = True
        self.snapshot_control = "stop"
        state = await self.invoke(approve=True)
        self.assertEqual(state["status"], "stopped")
        requests = {r["kind"]: r["status"] for r in state["requests"]}
        self.assertEqual(requests, {"pause": "superseded", "stop": "applied"})
        self.assertEqual(len(self.actions), 1)

    async def test_stop_arriving_during_human_request_is_applied(self):
        self.snapshot_control = "stop"
        state = await self.invoke()
        self.assertEqual(state["status"], "stopped")
        self.assertFalse(self.actions)
        self.assertFalse(any(r["status"] == "pending" for r in state["requests"]))

    async def test_pending_control_retry_uses_same_request_and_can_finish(self):
        await self.invoke()
        with self.store.runner("t", control=True):
            first = await control_task(self.store, "t", "stop")
            second = await control_task(self.store, "t", "stop")
            self.assertEqual(first, second)
            self.assertEqual(first["status"], "pending")
        final = await control_task(self.store, "t", "stop")
        self.assertEqual(final["request_id"], first["request_id"])
        self.assertEqual(final["task_status"], "stopped")

    async def test_unavailable_target_preserves_unconsumed_approval(self):
        first = await self.invoke()
        self.answer(first, {"decision": "approve"})
        self.unavailable = True
        with self.assertRaisesRegex(StoreError, "target_revalidation_failed"):
            await self.invoke(resume=True)
        self.assertFalse(self.actions)
        self.assertEqual(self.store.read_task("t")["requests"][0]["status"], "answered")
        self.unavailable = False
        self.assertEqual((await self.invoke(resume=True))["status"], "succeeded")

    async def test_configuration_change_cannot_reuse_approval(self):
        first = await self.invoke()
        self.answer(first, {"decision": "approve"})
        self.settings.models["default"].model = "different-model"
        with self.assertRaisesRegex(StoreError, "configuration_changed"):
            await self.invoke(resume=True)
        self.assertFalse(self.actions)

    async def test_changed_pending_arguments_are_rejected_before_consumption(self):
        first = await self.invoke()
        self.answer(first, {"decision": "approve"})
        result = self.store.step_history("t", "a")[-1]
        call = next(p for m in result.history for p in m.parts if isinstance(p, ToolCallPart) and p.tool_name == "terminal")
        call.args = {"command": "run", "shell_command": "different command"}
        with self.store.runner("t") as token:
            state = self.store.read_task("t")
            self.store.save_progress("t", token, expected_revision=state["revision"],
                                     status="awaiting_input", reason="changed_history",
                                     results=[replace(result, model_requests=0)])
        with self.assertRaisesRegex(StoreError, "invalid_continuation"):
            await self.invoke(resume=True)
        self.assertFalse(self.actions)
        self.assertEqual(self.store.read_task("t")["requests"][0]["status"], "answered")

    async def test_lowered_step_limit_does_not_block_existing_continuation(self):
        first = await self.invoke()
        self.answer(first, {"decision": "approve"})
        self.settings.limits.max_steps = 1
        final = await self.invoke(resume=True)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["checkpoint"]["attempted"], 1)

    async def test_process_loss_does_not_replay_consumed_approval(self):
        first = await self.invoke()
        request = self.answer(first, {"decision": "approve"})
        with self.store.runner("t") as token:
            state = self.store.read_task("t")
            self.store.save_progress("t", token, expected_revision=state["revision"],
                                     status="running", reason="responses_accepted",
                                     consumed_responses=[request])
        recovery = await self.invoke(resume=True)
        self.assertEqual(recovery["status"], "awaiting_input")
        self.assertIsNotNone(recovery["checkpoint"]["recovery"])
        self.assertFalse(self.actions)

    async def test_pause_cannot_hide_interrupted_work_and_stop_remains_available(self):
        with self.store.runner("t", new_task=("Verify", "sequential")) as token:
            self.store.save_progress("t", token, expected_revision=0, status="running",
                                     reason="started", checkpoint={"in_flight": ["a"]})
        # Simulate the durable owner record left by a killed process, with no OS lock.
        with self.store._connection(write=True) as db:
            db.execute("UPDATE tasks SET status='running', owner='dead-owner' WHERE id='t'")
        with self.assertRaisesRegex(StoreError, "recovery_required"):
            await control_task(self.store, "t", "pause")
        state = self.store.read_task("t")
        self.assertEqual(state["status"], "interrupted")
        self.assertEqual(state["checkpoint"]["in_flight"], ["a"])
        self.assertFalse(any(r["status"] == "applied" for r in state["requests"]))
        self.assertEqual((await control_task(self.store, "t", "stop"))["task_status"], "stopped")

    async def test_operation_cancel_requires_observed_settlement(self):
        await self.invoke()
        result = replace(self.store.step_history("t", "a")[-1], operation_ids=["op"])
        calls = []

        class Operations:
            settled = False

            async def terminal(self, command, **kwargs):
                calls.append(command)
                return {"status": "completed" if self.settled else "running", "result": {"return_code": 0}}

        clients = Operations()
        with self.assertRaisesRegex(StoreError, "operation_not_settled"):
            await _settle_operations(clients, [result])
        self.assertEqual(calls, ["operation", "cancel", "operation"])
        self.assertEqual(result.operation_ids, ["op"])
        clients.settled = True
        settled = await _settle_operations(clients, [result])
        self.assertEqual(settled[0].operation_ids, [])
        self.assertEqual(settled[0].model_requests, 0)
        self.assertEqual(settled[0].observations[-1].result["state"]["status"], "completed")

    async def test_first_browser_action_can_be_approved_without_existing_session(self):
        self.plans[0]["steps"][0]["profile"] = "browser_use"

        async def browser_model(messages, info):
            if any(isinstance(p, ToolReturnPart) and isinstance(p.content, dict)
                   and "observation_id" in p.content for m in messages for p in m.parts):
                return await self.executing(messages, info)
            return ModelResponse(parts=[ToolCallPart("browser", {"command": "navigate", "url": "https://example.com"}, "browser-action")])

        # Use the same concrete SDK continuation path, with browser session creation.
        async def run(resume=False):
            async with ServiceClients(self.settings, transport=httpx2.MockTransport(
                lambda request: httpx2.Response(200, json={"session_id": "browser", "success": True, "result": {}})
            )) as clients:
                runner = Orchestrator(self.settings, self.store, clients, approval_required=lambda *args: True,
                                      planner_model=FunctionModel(self.planning), executor_model=FunctionModel(browser_model))
                return await (runner.resume("t") if resume else runner.run("t", "Verify release", "sequential"))

        first = await run()
        self.assertEqual(first["status"], "awaiting_input")
        self.answer(first, {"decision": "approve"})
        final = await run(resume=True)
        self.assertEqual(final["status"], "succeeded", final["final"])

    async def test_state_bound_action_approval_preserves_observed_state(self):
        await self._state_bound_action_approval()

    async def test_same_pixels_with_changed_root_renew_action_approval(self):
        await self._state_bound_action_approval(change_root=True)

    async def test_grid_action_approval_restores_the_observed_capture(self):
        self.settings.models["computer_use"] = self.settings.models["default"].model_copy(
            update={"coordinate_scale": 1000})
        await self._state_bound_action_approval(grid=True)

    async def test_recommended_configs_require_approval_before_clicking(self):
        examples = Path(__file__).resolve().parents[1] / "examples" / "models"
        for path in sorted(examples.glob("*.toml")):
            with self.subTest(example=path.name):
                self.settings = load_settings(path, environ={}, state_dir=self.root / path.stem)
                self.store = Store(self.settings.state_dir, create=True)
                self.plan_calls = 0
                grid = self.settings.model_for("computer_use").coordinate_scale == 1000
                await self._state_bound_action_approval(grid=grid)

    async def _state_bound_action_approval(self, change_root=False, grid=False):
        self.plans[0]["steps"][0]["profile"] = "computer_use"
        self.settings.parser.enabled = True
        self.settings.parser.base_url = "https://parser.example"
        clicks = []
        captures = 0
        root = "root-original"
        observed_state = None

        def service(request):
            nonlocal captures
            if request.url.host == "parser.example":
                return httpx2.Response(200, json={"parsed_content_list": [{"bbox": [0, 0, 1, 1], "content": "button"}]})
            if request.url.path == "/actions":
                clicks.append(json.loads(request.content))
                return httpx2.Response(200, json=action_result())
            captures += 1
            response = screenshot()
            response["data"]["state"]["header"].update(state_id=f"capture-{captures}", root_id=root)
            if grid:
                response["data"]["state"]["geometry"] = {"image_width_px": 1280, "image_height_px": 800}
            return httpx2.Response(200, json=response)

        async def model(messages, info):
            nonlocal observed_state
            observed = [p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
                        and isinstance(p.content, dict) and "observation_id" in p.content]
            if not observed:
                return ModelResponse(parts=[ToolCallPart("computer", {"action": "screenshot"}, "screen")])
            if len(observed) == 1:
                # Background target checks also acquire captures. Act on the one shown to the model.
                observed_state = observed[0]["result"]["observation"]["data"]["state"]["header"]["state_id"]
                x, y = (467, 386) if grid else (0, 0)
                return ModelResponse(parts=[ToolCallPart("computer_action", {"state_id": observed_state, "actions": [
                    {"action": "click", "target": {"point": {"space": "capture_px", "x": x, "y": y}}}]}, "click")])
            return await self.executing(messages, info)

        async def run(resume=False):
            async with ServiceClients(self.settings, transport=httpx2.MockTransport(service)) as clients:
                runner = Orchestrator(self.settings, self.store, clients, approval_required=lambda *args: True,
                                      planner_model=FunctionModel(self.planning), executor_model=FunctionModel(model))
                return await (runner.resume("t") if resume else runner.run("t", "Verify release", "sequential"))

        first = await run()
        self.answer(first, {"decision": "approve"})
        second = await run(resume=True)
        self.assertFalse(clicks)
        self.assertEqual(second["status"], "awaiting_input")
        old_request = self.answer(second, {"decision": "approve"})
        if change_root:
            root = "root-replaced"
            renewed = await run(resume=True)
            self.assertEqual(renewed["status"], "awaiting_input")
            self.assertFalse(clicks)
            self.assertEqual(next(r["status"] for r in renewed["requests"] if r["id"] == old_request), "superseded")
            self.answer(renewed, {"decision": "approve"})
        final = await run(resume=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(len(clicks), 1)
        self.assertEqual(clicks[0]["state_id"], observed_state)
        x, y = (598, 309) if grid else (0, 0)
        self.assertEqual(clicks[0]["actions"][0]["target"]["point"], {"space": "capture_px", "x": x, "y": y})

    async def test_model_api_change_rejects_resume_and_chat_keeps_old_fingerprint(self):
        self.planner_question = True
        current = await self.invoke()
        # Frozen from VALID on ccf20b8, before model compatibility options were added.
        self.assertEqual(current["checkpoint"]["configuration"],
                         "b53429b851e3720af06a989ab44a0d33b437d5fa7630f4afe1fb9947ad271852")
        self.settings.models["default"].api = "responses"
        with self.assertRaisesRegex(StoreError, "configuration_changed"):
            await self.invoke(resume=True)
        self.assertEqual(self.actions, [])

    async def test_automatic_grid_cannot_reinterpret_a_pixel_checkpoint(self):
        self.planner_question = True
        model = self.settings.models["default"]
        model.model = "nvidia/Gemma-4-31B-IT-NVFP4"
        current = await self.invoke()
        # The same config previously used pixels. Pending actions must keep their units.
        self.assertNotEqual(current["checkpoint"]["configuration"],
                            "80c1cc0aaaaadbb7dc7d3c863a7b6e0390c9f8382f4c50bb369fd10d7b0f37e0")
        model.coordinate_scale = 1
        with self.assertRaisesRegex(StoreError, "configuration_changed"):
            await self.invoke(resume=True)
        self.assertEqual(self.actions, [])

    async def test_responses_resume_ignores_unused_stream_setting(self):
        model = self.settings.models["default"]
        model.api = "responses"
        self.planner_question = True
        first = await self.invoke(approve=True)
        self.answer(first, {"answer": "release A"})
        model.stream = True
        final = await self.invoke(resume=True, approve=True)
        self.assertEqual(final["status"], "succeeded", final["final"])

    def use_chatgpt_plan(self):
        model = self.settings.models["default"]
        model.api, model.chatgpt_plan = "responses", True
        model.base_url = "http://127.0.0.1:18427/p/profile/v1"
        return model

    async def test_chatgpt_planning_and_assessment_pause_without_repeating_work(self):
        self.use_chatgpt_plan()
        original = self.planning
        failures = iter(["chatgpt_login_required", None, "chatgpt_consent_required", None])
        async def planner(messages, info):
            if error := next(failures):
                raise ChatGPTPlanError(error)
            return await original(messages, info)

        self.planning = planner
        first = await self.invoke(approve=True)
        self.assertEqual(first["status"], "paused")
        self.assertEqual(first["checkpoint"]["chatgpt_error"], "chatgpt_login_required")
        self.assertEqual(first["used_requests"], 1)
        self.assertFalse(self.actions)
        second = await self.invoke(resume=True, approve=True)
        self.assertEqual(second["status"], "paused")
        self.assertEqual(second["checkpoint"]["chatgpt_error"], "chatgpt_consent_required")
        self.assertEqual(second["steps"][0]["status"], "completed")
        final = await self.invoke(resume=True, approve=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertNotIn("chatgpt_error", final["checkpoint"])
        self.assertEqual(final["used_requests"], 6)
        self.assertEqual(self.plan_calls, 1)
        self.assertEqual(self.actions, ["echo verified"])

    async def test_chatgpt_limit_after_approval_preserves_history_across_restarts(self):
        config = self.use_chatgpt_plan()
        first = await self.invoke()
        self.answer(first, {"decision": "approve"})
        original_url = config.base_url
        config.base_url = original_url.replace("profile", "other")
        with self.assertRaisesRegex(StoreError, "configuration_changed"):
            await self.invoke(resume=True)
        config.base_url = original_url
        config.chatgpt_plan = False
        with self.assertRaisesRegex(StoreError, "configuration_changed"):
            await self.invoke(resume=True)
        self.assertFalse(self.actions)
        self.assertEqual(self.store.read_task("t")["requests"][0]["status"], "answered")

        config.chatgpt_plan = True
        config.api_key = SecretStr("rotated-local-bearer")
        original = self.executing
        quota = "subscription_sharing_usage_limit_exceeded"
        async def blocked(messages, info):
            raise ChatGPTPlanError(quota)

        self.executing = blocked
        paused = await self.invoke(resume=True)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["checkpoint"]["chatgpt_error"], quota)
        self.assertTrue(paused["checkpoint"]["target"])
        self.assertFalse(paused["checkpoint"]["in_flight"])
        self.assertEqual(paused["requests"][0]["status"], "consumed")
        self.assertEqual(paused["used_requests"], 3)
        self.assertEqual(len(paused["steps"][0]["observations"]), 1)
        self.assertEqual(self.actions, ["echo verified"])
        self.executing = original
        final = await self.invoke(resume=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(final["checkpoint"]["attempted"], 1)
        self.assertEqual(final["used_requests"], 5)
        self.assertEqual(self.actions, ["echo verified"])

    async def test_chatgpt_pause_without_target_snapshot_requires_review_before_assessment(self):
        await self._check_missing_assessment_snapshot()

    async def test_concurrent_pause_preserves_chatgpt_recovery(self):
        await self._check_missing_assessment_snapshot(pause=True)

    async def test_cancelled_snapshot_preserves_chatgpt_recovery(self):
        await self._check_missing_assessment_snapshot(cancel=True)

    async def _check_missing_assessment_snapshot(self, *, pause=False, cancel=False):
        self.use_chatgpt_plan()
        original = self.planning
        async def blocked_assessment(messages, info):
            if self.actions:
                if pause:
                    self.store.queue_control("t", "pause", "pause")
                self.unavailable = True
                raise ChatGPTPlanError("chatgpt_login_required")
            return await original(messages, info)

        self.planning = blocked_assessment
        if cancel:
            from unittest.mock import patch
            with patch.object(Orchestrator, "_target_state", side_effect=asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await self.invoke(approve=True)
            paused = self.store.read_task("t")
            self.assertEqual(paused["status"], "interrupted")
        else:
            paused = await self.invoke(approve=True)
            self.assertEqual(paused["status"], "paused")
        if pause:
            self.assertEqual(paused["requests"][0]["status"], "applied")
        self.assertEqual(paused["checkpoint"]["chatgpt_error"], "chatgpt_login_required")
        self.assertEqual(paused["steps"][0]["status"], "completed")
        self.assertEqual(paused["checkpoint"]["target"], {})
        self.planning, self.unavailable, self.cwd = original, False, "/changed"
        resumed = await self.invoke(resume=True, approve=True)
        self.assertEqual(resumed["status"], "awaiting_input")
        self.assertEqual(resumed["checkpoint"]["recovery"]["reason"], "target_snapshot_unavailable")
        self.assertNotIn("chatgpt_error", resumed["checkpoint"])
        self.assertTrue(resumed["checkpoint"]["require_reapproval"])
        self.assertEqual(resumed["used_requests"], paused["used_requests"])
        self.assertEqual(self.actions, ["echo verified"])

    async def test_replan_after_chatgpt_pause_keeps_revalidation_across_retries(self):
        self.use_chatgpt_plan()
        original = self.planning
        async def blocked_assessment(messages, info):
            if self.actions:
                raise ChatGPTPlanError("chatgpt_login_required")
            return await original(messages, info)

        self.planning = blocked_assessment
        paused = await self.invoke(approve=True)
        self.assertEqual(paused["status"], "paused")
        self.planning, self.unavailable = original, True
        self.store.queue_control("t", "replan", "replan", {"message": "Verify release A"})
        with self.assertRaisesRegex(StoreError, "target_revalidation_failed"):
            await self.invoke(resume=True, approve=True)
        saved = self.store.read_task("t")
        self.assertTrue(saved["checkpoint"]["needs_plan"])
        self.assertEqual(saved["checkpoint"]["chatgpt_error"], "chatgpt_login_required")
        self.unavailable, self.cwd = False, "/changed"
        resumed = await self.invoke(resume=True, approve=True)
        self.assertEqual(resumed["status"], "awaiting_input")
        self.assertEqual(resumed["checkpoint"]["recovery"]["reason"], "target_changed")
        self.assertFalse(resumed["checkpoint"]["approve_tools"])
        self.assertIn("Verify release A", resumed["checkpoint"]["requirements"])
        self.assertEqual(resumed["used_requests"], paused["used_requests"])
        self.assertEqual(self.actions, ["echo verified"])

    async def _pause_with_sibling_approval(self):
        self.use_chatgpt_plan()
        self.plans[0]["steps"].append({"id": "b", "description": "Check website",
                                       "profile": "browser_use", "dependencies": []})
        observed, proposed = asyncio.Event(), asyncio.Event()

        def approve_browser(tool, args):
            if tool == "browser":
                proposed.set()
                return True
            return False

        async def interrupted(messages, info):
            if "browser" in {t.name for t in info.function_tools}:
                await observed.wait()
                return ModelResponse(parts=[ToolCallPart("browser", {
                    "command": "navigate", "url": "https://example.com"}, "navigate")])
            if any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
                observed.set()
                await proposed.wait()
                raise ChatGPTPlanError("chatgpt_login_required")
            return await self.executing(messages, info)

        async with ServiceClients(self.settings, transport=httpx2.MockTransport(self.service)) as clients:
            runner = Orchestrator(self.settings, self.store, clients, approval_required=approve_browser,
                                  planner_model=FunctionModel(self.planning), executor_model=FunctionModel(interrupted))
            paused = await asyncio.wait_for(runner.run("t", "Verify release", "parallel"), timeout=5)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(self.actions, ["echo verified"])
        return paused

    async def test_sibling_approval_cannot_confirm_stale_chatgpt_step_observations(self):
        paused = await self._pause_with_sibling_approval()
        old = self.answer(paused, {"decision": "approve"})
        self.cwd = "/changed"
        resumed = await self.invoke(resume=True)
        self.assertEqual(resumed["status"], "awaiting_input")
        self.assertEqual(resumed["checkpoint"]["recovery"]["reason"], "target_changed")
        self.assertEqual(next(r["status"] for r in resumed["requests"] if r["id"] == old), "superseded")
        self.assertEqual(resumed["used_requests"], paused["used_requests"])
        self.assertEqual(self.actions, ["echo verified"])

    async def _renew_browser_approval(self):
        from unittest.mock import patch

        paused = await self._pause_with_sibling_approval()
        old = self.answer(paused, {"decision": "approve"})
        fresh = {**paused["checkpoint"]["target"], "browser_use": "changed-browser"}
        with patch.object(Orchestrator, "_target_state", return_value=fresh):
            renewed = await self.invoke(resume=True)
        self.assertEqual(renewed["status"], "awaiting_input")
        self.assertIsNone(renewed["checkpoint"]["recovery"])
        self.assertNotIn("chatgpt_error", renewed["checkpoint"])
        self.assertEqual(renewed["checkpoint"]["target"], fresh)
        self.assertEqual(next(r["status"] for r in renewed["requests"] if r["id"] == old), "superseded")
        self.assertTrue(any(r["status"] == "pending" and r["payload"].get("approvals") for r in renewed["requests"]))
        self.assertEqual(renewed["used_requests"], paused["used_requests"])
        self.assertEqual(self.actions, ["echo verified"])
        return renewed

    async def test_chatgpt_pause_renews_approval_when_only_its_target_changed(self):
        await self._renew_browser_approval()

    async def test_renewed_approval_rechecks_chatgpt_sibling_after_target_read_failure(self):
        from unittest.mock import patch

        renewed = await self._renew_browser_approval()
        old = self.answer(renewed, {"decision": "approve"})
        self.unavailable = True
        with self.assertRaisesRegex(StoreError, "target_revalidation_failed"):
            await self.invoke(resume=True)
        self.unavailable = False
        fresh = {**renewed["checkpoint"]["target"], "terminal_use": "changed-terminal"}
        with patch.object(Orchestrator, "_target_state", return_value=fresh):
            resumed = await self.invoke(resume=True)
        self.assertEqual(resumed["status"], "awaiting_input")
        self.assertEqual(resumed["checkpoint"]["recovery"]["reason"], "target_changed")
        self.assertEqual(next(r["status"] for r in resumed["requests"] if r["id"] == old), "superseded")
        self.assertEqual(resumed["used_requests"], renewed["used_requests"])
        self.assertEqual(self.actions, ["echo verified"])

    async def test_replan_after_renewal_rechecks_chatgpt_sibling_target(self):
        from unittest.mock import patch

        renewed = await self._renew_browser_approval()
        self.store.queue_control("t", "replan", "replan", {"message": "Verify release B"})
        fresh = {**renewed["checkpoint"]["target"], "terminal_use": "changed-terminal"}
        with patch.object(Orchestrator, "_target_state", return_value=fresh):
            resumed = await self.invoke(resume=True)
        self.assertEqual(resumed["status"], "awaiting_input")
        self.assertEqual(resumed["checkpoint"]["recovery"]["reason"], "target_changed")
        self.assertIn("Verify release B", resumed["checkpoint"]["requirements"])
        self.assertEqual(resumed["used_requests"], renewed["used_requests"])
        self.assertEqual(self.plan_calls, 1)
        self.assertEqual(self.actions, ["echo verified"])

    async def test_stop_during_chatgpt_pause_takes_precedence(self):
        self.use_chatgpt_plan()
        self.snapshot_control = "stop"
        async def blocked(messages, info):
            raise ChatGPTPlanError("stream_interrupted")

        self.executing = blocked
        final = await self.invoke(approve=True)
        self.assertEqual(final["status"], "stopped")
        self.assertNotIn("chatgpt_error", final["checkpoint"])
        self.assertEqual(final["requests"][0]["status"], "applied")
        self.assertEqual(final["used_requests"], 2)
        self.assertFalse(self.actions)

    async def test_stop_after_chatgpt_pause_clears_only_active_error(self):
        self.use_chatgpt_plan()

        async def blocked(messages, info):
            raise ChatGPTPlanError("stream_interrupted")

        self.executing = blocked
        paused = await self.invoke(approve=True)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["checkpoint"]["chatgpt_error"], "stream_interrupted")
        await control_task(self.store, "t", "stop", settings=self.settings)
        final = self.store.read_task("t")
        self.assertEqual(final["status"], "stopped")
        expected = dict(paused["checkpoint"])
        del expected["chatgpt_error"]
        self.assertEqual(final["checkpoint"], expected)
        self.assertEqual(final["used_requests"], paused["used_requests"])
        self.assertTrue(any(event["data"].get("checkpoint", {}).get("chatgpt_error") == "stream_interrupted"
                            for event in self.store.events("t")))

    async def test_chatgpt_pause_settles_background_command_before_checkpoint(self):
        self.use_chatgpt_plan()
        original = self.service
        operations = []
        async def service(request):
            if request.url.path == "/command/execute-async":
                return httpx2.Response(200, json={"operation_id": "op"})
            if request.url.path == "/operation/op":
                operations.append(request.method)
                return httpx2.Response(200, json={"status": "completed" if len(operations) == 3 else "running",
                                                 "result": {"return_code": 0}})
            return await original(request)

        async def execute(messages, info):
            if any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
                raise ChatGPTPlanError("response_incomplete")
            return ModelResponse(parts=[ToolCallPart("terminal", {
                "command": "run_async", "shell_command": "echo background"}, "start")])

        self.service, self.executing = service, execute
        paused = await self.invoke(approve=True)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(operations, ["GET", "DELETE", "GET"])
        self.assertEqual(paused["used_requests"], 3)
        step = paused["steps"][0]
        self.assertFalse(step["operation_ids"])
        self.assertEqual(step["observations"][-1]["result"]["state"]["status"], "completed")

    async def test_streaming_chat_requires_same_mode_to_resume(self):
        model = self.settings.models["default"]
        model.stream = True
        self.planner_question = True
        await self.invoke()
        model.stream = False
        with self.assertRaisesRegex(StoreError, "configuration_changed"):
            await self.invoke(resume=True)
        self.assertEqual(self.actions, [])

    async def test_model_profile_change_rejects_resume(self):
        self.planner_question = True
        await self.invoke()
        self.settings.models["default"].profile_model = "gpt-5.6-sol"
        with self.assertRaisesRegex(StoreError, "configuration_changed"):
            await self.invoke(resume=True)
        self.assertEqual(self.actions, [])

    async def test_model_schema_compatibility_change_rejects_resume(self):
        self.planner_question = True
        await self.invoke()
        self.settings.models["default"].schema_compatibility = "tagged_unions"
        with self.assertRaisesRegex(StoreError, "configuration_changed"):
            await self.invoke(resume=True)
        self.assertEqual(self.actions, [])

    async def test_stop_during_approval_revalidation_supersedes_old_input(self):
        first = await self.invoke()
        self.answer(first, {"decision": "approve"})
        self.cwd = "/changed"
        self.snapshot_control = "stop"
        state = await self.invoke(resume=True)
        self.assertEqual(state["status"], "stopped")
        self.assertFalse(self.actions)
        self.assertEqual(len([r for r in state["requests"] if r["kind"] == "input"]), 2)
        self.assertFalse(any(r["status"] in {"pending", "answered"} for r in state["requests"]))

    async def _failure_race(self, kind):
        from unittest.mock import patch
        original = Store.save_progress
        injected = False

        def racing_save(store, task_id, token, **kwargs):
            nonlocal injected
            if kwargs["status"] == "failed" and not injected:
                injected = True
                Store(store.root).queue_control(task_id, "race-control", kind, {"message": "Use an alternative"} if kind == "replan" else None)
            return original(store, task_id, token, **kwargs)

        self.settings.limits.max_model_requests = 1
        with patch.object(Store, "save_progress", racing_save):
            state = await self.invoke(approve=True)
        self.assertTrue(injected)
        self.assertEqual(state["requests"][0]["status"], "applied")
        return state

    async def test_failure_save_reconsiders_stop_winning_revision_race(self):
        state = await self._failure_race("stop")
        self.assertEqual(state["status"], "stopped")
        self.assertIsNone(state["final"])

    async def test_failure_save_reconsiders_pause_winning_revision_race(self):
        state = await self._failure_race("pause")
        self.assertEqual(state["status"], "paused")
        self.assertIsNone(state["final"])

    async def test_failure_save_applies_replan_before_budget_failure(self):
        state = await self._failure_race("replan")
        self.assertEqual(state["status"], "failed")
        self.assertIn("Use an alternative", state["checkpoint"]["requirements"])
        self.assertEqual(state["final"]["conclusion"], "model_request_budget_exhausted")

    async def test_replan_supersedes_unanswered_approval(self):
        first = await self.invoke()
        old = next(r["id"] for r in first["requests"] if r["kind"] == "input")
        self.plans.append({"steps": [{"id": "b", "description": "Use a safe alternative", "profile": "terminal_use", "dependencies": []}]})
        self.store.queue_control("t", "replan", "replan", {"message": "Preserve the original file"})
        state = await self.invoke(resume=True)
        self.assertEqual(state["status"], "awaiting_input")
        self.assertFalse(self.actions)
        rows = {r["id"]: r for r in state["requests"]}
        self.assertEqual(rows[old]["status"], "superseded")
        self.assertEqual(rows["replan"]["status"], "applied")
        self.assertIn("Preserve the original file", state["checkpoint"]["requirements"])

    async def test_cancelled_or_timed_out_operation_retains_reconciliation_id(self):
        from unittest.mock import patch
        await self.invoke()
        result = replace(self.store.step_history("t", "a")[-1], operation_ids=["op"], model_requests=0)
        with self.store.runner("t", control=True) as token:
            self.store.save_progress("t", token, expected_revision=self.store.read_task("t")["revision"],
                                     status="awaiting_input", reason="operation_known", results=[result])

        async def cancelled(*args, **kwargs):
            return {"status": "cancelled", "result": {"return_code": 1}}

        with patch.object(ServiceClients, "terminal", cancelled):
            with self.assertRaisesRegex(StoreError, "operation_settlement_failed"):
                await control_task(self.store, "t", "stop", settings=self.settings)
        state = self.store.read_task("t")
        self.assertEqual(state["status"], "interrupted")
        self.assertEqual(state["steps"][0]["operation_ids"], ["op"])
        self.assertTrue(any(r["kind"] == "stop" and r["status"] == "pending" for r in state["requests"]))
        for label in ("cancelled", "timeout"):
            class Operations:
                async def terminal(self, *args, **kwargs):
                    return {"status": label}
            with self.assertRaisesRegex(StoreError, "operation_not_settled"):
                await _settle_operations(Operations(), [result])
            self.assertEqual(result.operation_ids, ["op"])

    async def test_replan_supersedes_unanswered_planning_question(self):
        self.planner_question = True
        first = await self.invoke(approve=True)
        old = first["requests"][0]["id"]
        self.planner_question = False
        self.store.queue_control("t", "replan", "replan", {"message": "Verify release A"})
        state = await self.invoke(resume=True, approve=True)
        self.assertEqual(state["status"], "succeeded", state["final"])
        self.assertEqual(next(r["status"] for r in state["requests"] if r["id"] == old), "superseded")

    async def test_pause_racing_renewal_cannot_reuse_old_approval(self):
        from unittest.mock import patch
        first = await self.invoke()
        old = self.answer(first, {"decision": "approve"})
        self.cwd = "/changed"
        original = Store.save_progress
        injected = False

        def pause_before_renewal(store, task_id, token, **kwargs):
            nonlocal injected
            if kwargs["reason"] == "approval_target_changed" and not injected:
                injected = True
                Store(store.root).queue_control(task_id, "renewal-pause", "pause")
            return original(store, task_id, token, **kwargs)

        with patch.object(Store, "save_progress", pause_before_renewal):
            paused = await self.invoke(resume=True)
        self.assertTrue(injected)
        self.assertEqual(paused["status"], "paused")
        self.assertFalse(self.actions)
        self.assertEqual(next(r["status"] for r in paused["requests"] if r["id"] == old), "superseded")
        renewed = next(r for r in paused["requests"] if r["kind"] == "input" and r["status"] == "pending")
        self.assertNotEqual(renewed["id"], old)
        self.assertNotEqual(paused["checkpoint"]["target"], first["checkpoint"]["target"])
        self.assertEqual(paused["used_requests"], first["used_requests"])
        with self.assertRaisesRegex(StoreError, "unanswered_input"):
            await self.invoke(resume=True)
        self.assertFalse(self.actions)
        self.store.respond("t", renewed["id"], {"decision": "approve"})
        final = await self.invoke(resume=True)
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(len(self.actions), 1)

    async def test_renewal_survives_interruption_before_control_application(self):
        from unittest.mock import patch

        class ProcessLost(BaseException):
            pass

        first = await self.invoke()
        old = self.answer(first, {"decision": "approve"})
        self.cwd = "/changed"
        original = Store.save_progress
        injected = False

        def interrupt_after_renewal(store, task_id, token, **kwargs):
            nonlocal injected
            if kwargs["reason"] == "approval_target_changed":
                if not injected:
                    injected = True
                    Store(store.root).queue_control(task_id, "renewal-pause", "pause")
                original(store, task_id, token, **kwargs)
                raise ProcessLost()
            return original(store, task_id, token, **kwargs)

        with patch.object(Store, "save_progress", interrupt_after_renewal):
            with self.assertRaises(ProcessLost):
                await self.invoke(resume=True)
        saved = Store(self.settings.state_dir).read_task("t")
        self.assertEqual(next(r["status"] for r in saved["requests"] if r["id"] == old), "superseded")
        self.assertTrue(any(r["kind"] == "input" and r["status"] == "pending" for r in saved["requests"]))
        self.assertEqual(next(r["status"] for r in saved["requests"] if r["id"] == "renewal-pause"), "pending")
        self.assertNotEqual(saved["checkpoint"]["target"], first["checkpoint"]["target"])
        self.assertEqual(saved["used_requests"], first["used_requests"])
        self.assertFalse(self.actions)
