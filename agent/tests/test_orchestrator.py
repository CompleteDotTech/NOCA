# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import os
from pathlib import Path
import re
import tempfile
import unittest

import httpx2
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai import RunUsage
from pydantic_ai.models.function import FunctionModel

from noca_agent.chatgpt_errors import ChatGPTPlanError
from noca_agent.clients import ServiceClients
from noca_agent.config import MCPServerSettings, load_settings
from noca_agent.orchestrator import Orchestrator
from noca_agent.planner import Assessment, Plan
from noca_agent.orchestrator import completion_errors
from noca_agent.store import Store, StoreError
from noca_agent.executor import ExecutionResult, Observation, StepOutput
from test_config import VALID
from interaction_fixtures import action_result, screenshot
from test_planner import step


class OrchestratorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config = self.root / "config.toml"
        config.write_text(VALID)
        self.settings = load_settings(config, state_dir=self.root / "state", environ={})
        self.settings.limits.max_model_requests = 30
        self.store = Store(self.settings.state_dir, create=True)
        self.executed, self.contexts = [], []
        self.active, self.peak = 0, 0
        self.plans = [{"steps": [step("a")]}]
        self.failed = set()
        self.human = set()
        self.plan_calls = self.assessment_calls = 0
        self.gap = False
        self.before_assess = self.before_plan = self.during_step = None
        self.cwd = "/tmp"

        async def service(request):
            if request.url.path == "/actions":
                return httpx2.Response(200, json=action_result())
            if request.url.path == "/screenshot/":
                return httpx2.Response(200, json=screenshot())
            if request.url.path == "/session/initiate":
                return httpx2.Response(200, json={"session_id": "browser-session"})
            return httpx2.Response(200, json={"success": True, "return_code": 0, "output": "verified",
                                              "working_directory": self.cwd})

        self.clients = ServiceClients(self.settings, transport=httpx2.MockTransport(service))
        self.addAsyncCleanup(self.clients.aclose)

    async def planning(self, messages, info):
        data = json.loads(next(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart)))
        if any(t.name == "propose_plan" for t in info.output_tools):
            index = self.plan_calls
            self.plan_calls += 1
            if self.before_plan:
                self.before_plan()
            return ModelResponse(parts=[ToolCallPart("propose_plan", self.plans[min(index, len(self.plans)-1)])])
        self.assessment_calls += 1
        if self.before_assess:
            self.before_assess()
        context = data["context"]
        result = next(r for r in reversed(context["results"]) if r["output"] and r["output"]["evidence"])
        output = {"conclusion": "Verified requested outcome", "requirements": [
            {"requirement_id": requirement["requirement_id"], "status": "unmet" if self.gap and self.assessment_calls == 1 else "satisfied",
             "reason": "Observed output", "evidence": [{"step_id": result["step_id"],
                                                        "observation_id": result["output"]["evidence"][0]}]}
            for requirement in context["requirements"]]}
        return ModelResponse(parts=[ToolCallPart("assess", output)])

    async def executing(self, messages, info):
        prompt = next(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart))
        name = re.search(r"\nStep ([^:]+):", prompt).group(1)
        observations = [p.content for m in messages for p in m.parts
                        if isinstance(p, ToolReturnPart) and isinstance(p.content, dict)
                        and "observation_id" in p.content]
        if observations:
            return ModelResponse(parts=[ToolCallPart("terminate", {
                "status": "failed" if name in self.failed else "completed", "conclusion": "checked",
                "evidence": [o["observation_id"] for o in observations]}, "finish-" + name)])
        self.executed.append(name)
        self.contexts.append(prompt)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(.03)
            if self.during_step:
                self.during_step(name)
        finally:
            self.active -= 1
        if name in self.human:
            return ModelResponse(parts=[ToolCallPart("ask_user", {"question": "Which release?"}, "ask-" + name)])
        tools = {t.name for t in info.function_tools}
        if "computer_action" in tools:
            tool, args = "computer_action", {"state_id": "state_test", "actions": [
                {"action": "move_pointer", "target": {"point": {"space": "capture_px", "x": 1, "y": 1}}}]}
        elif "browser" in tools:
            tool, args = "browser", {"command": "navigate", "url": "https://example.com"}
        else:
            tool, args = "terminal", {"command": "run", "shell_command": "echo " + name}
        return ModelResponse(parts=[ToolCallPart(tool, args, "action-" + name)])

    async def run_task(self, mode="sequential", *, approval_required=lambda tool, args: False):
        runner = Orchestrator(self.settings, self.store, self.clients,
                              approval_required=approval_required,
                              planner_model=FunctionModel(self.planning),
                              executor_model=FunctionModel(self.executing))
        return await asyncio.wait_for(runner.run("t", "Build and verify", mode), timeout=10)

    async def test_unavailable_mcp_does_not_interrupt_task_and_persists_user_messages(self):
        from unittest.mock import patch
        self.settings.mcp.servers["documents"] = MCPServerSettings(
            url="https://documents.example/mcp", headers_env={"Authorization": "MISSING_MCP_TEST_HEADER"})
        self.settings.mcp.servers["offline"] = MCPServerSettings(command="nonexistent-mcp-command")
        self.plans = [{"steps": [step("a"), step("b", dependencies=["a"])]}]
        with patch.dict("os.environ", {}, clear=True):
            state = await self.run_task()
        self.assertEqual(state["status"], "succeeded")
        restored = Store(self.settings.state_dir).read_task("t")
        self.assertEqual(restored["status"], "succeeded")
        self.assertEqual([row["status"] for row in restored["steps"]], ["completed", "completed"])
        warnings = [event["data"] for event in self.store.events("t")
                    if event["data"].get("event") == "mcp_connection_failed"]
        self.assertEqual(len(warnings), 4)
        self.assertEqual({warning["server"] for warning in warnings}, {"documents", "offline"})
        for warning in (warning for warning in warnings if warning["server"] == "documents"):
            self.assertEqual(warning["server"], "documents")
            self.assertIn("MISSING_MCP_TEST_HEADER", warning["message"])
            self.assertEqual(warning["error"], "mcp_environment_missing")

    async def test_execution_environment_is_separate_and_bound_to_resume(self):
        environment = "Use terminal_use only; target supports shell commands."
        seen = []

        async def planning(messages, info):
            payload = json.loads(next(p.content for m in messages for p in m.parts
                                      if isinstance(p, UserPromptPart)))
            seen.append(payload)
            return await self.planning(messages, info)

        def runner(context):
            return Orchestrator(self.settings, self.store, self.clients,
                approval_required=lambda *args: False, execution_context=context,
                planner_model=FunctionModel(planning), executor_model=FunctionModel(self.executing))

        self.human = {"a"}
        first = runner(environment)
        state = await first.run("t", "Build and verify", "sequential")
        self.assertEqual(state["status"], "awaiting_input")
        self.assertEqual(state["query"], "Build and verify")
        self.assertEqual(seen[0]["query"], "Build and verify")
        self.assertEqual(seen[0]["context"]["requirements"],
                         [{"requirement_id": "r1", "text": "Build and verify"}])
        self.assertEqual(seen[0]["context"]["execution_environment"], environment)
        self.assertIn(environment, self.contexts[0])
        with self.assertRaises(StoreError) as error:
            await runner("Different capabilities").resume("t")
        self.assertEqual(error.exception.code, "configuration_changed")
        for request in state["requests"]:
            if request["kind"] == "input" and request["status"] == "pending":
                self.store.respond("t", request["id"], {"answer": "release A"})
        self.human.clear()
        final = await runner(environment).resume("t")
        self.assertEqual(final["status"], "succeeded", final)
        self.assertEqual(seen[-1]["context"]["execution_environment"], environment)

    async def run_with_action_budget(self, used, limit):
        """Run one step under a host action budget; return planner contexts and executor notices."""
        self.plans = [{"steps": [step("a")]}]
        counter, planned, notices = {"used": used}, [], []

        async def planning(messages, info):
            planned.append(json.loads(next(p.content for m in messages for p in m.parts
                                           if isinstance(p, UserPromptPart)))["context"])
            return await self.planning(messages, info)

        async def executing(messages, info):
            notices.append([p.content for p in messages[-1].parts
                            if isinstance(p, UserPromptPart) and "actions remain" in p.content])
            return await self.executing(messages, info)

        async def before_prediction(step_id):
            counter["used"] += 1

        runner = Orchestrator(self.settings, self.store, self.clients,
                              approval_required=lambda *args: False, before_prediction=before_prediction,
                              action_budget=lambda: (counter["used"], limit),
                              planner_model=FunctionModel(planning), executor_model=FunctionModel(executing))
        final = await runner.run("t", "Build and verify", "sequential")
        self.assertEqual(final["status"], "succeeded", final["final"])
        return planned, notices

    async def test_action_budget_is_shown_to_the_planner_and_executor_warned_when_low(self):
        planned, notices = await self.run_with_action_budget(used=17, limit=20)
        budget = planned[0]["action_budget"]
        self.assertEqual((budget["used"], budget["limit"], budget["remaining"], budget["low"]), (17, 20, 3, True))
        self.assertIn("Save deliverables", budget["note"])
        self.assertNotIn("fewest", budget["note"])
        self.assertTrue(notices and all(len(n) == 1 for n in notices))
        self.assertIn("Only 2 of 20 actions remain", notices[0][0])
        self.assertIn("Save every deliverable now", notices[0][0])

    async def test_ample_action_budget_sends_no_notice_and_no_budget_means_no_context(self):
        planned, notices = await self.run_with_action_budget(used=0, limit=100)
        self.assertFalse(planned[0]["action_budget"]["low"])
        self.assertEqual([n for n in notices if n], [])
        seen = []

        async def planning(messages, info):
            seen.append(json.loads(next(p.content for m in messages for p in m.parts
                                        if isinstance(p, UserPromptPart)))["context"])
            return await self.planning(messages, info)

        final = await Orchestrator(self.settings, self.store, self.clients, approval_required=lambda *args: False,
                                   planner_model=FunctionModel(planning),
                                   executor_model=FunctionModel(self.executing)).run("t2", "Build and verify", "sequential")
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertNotIn("action_budget", seen[0])

    async def test_uncapped_task_runs_downstream_steps_after_400_reserved_requests(self):
        self.settings.limits.max_model_requests = None
        self.settings.limits.max_substeps = 2
        self.plans = [{"steps": [step("a"), step("b", ["a"])]}]
        runner = Orchestrator(self.settings, self.store, self.clients,
                              approval_required=lambda *args: False,
                              planner_model=FunctionModel(self.planning),
                              executor_model=FunctionModel(self.executing))
        # Exercise real durable reservations without 400 redundant SDK calls.
        self.before_plan = lambda: [runner._reserve_request() for _ in range(400)]
        final = await runner.run("t", "Build and verify", "sequential")
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(final["used_requests"], 406)
        self.assertEqual(self.executed, ["a", "b"])
        self.assertEqual({r["step_id"]: r["substeps"] for r in final["steps"]}, {"a": 2, "b": 2})
        self.assertIsNone(final["checkpoint"]["request_limit"])

    async def test_uncapped_parallel_executors_have_independent_allowances(self):
        self.settings.limits.max_model_requests = None
        self.settings.limits.max_substeps = 2
        self.plans = [{"steps": [step("a", profile="browser_use"), step("b", profile="terminal_use")]}]
        final = await self.run_task("parallel")
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(final["used_requests"], 6)
        self.assertEqual({r["step_id"]: r["substeps"] for r in final["steps"]}, {"a": 2, "b": 2})

    async def test_prediction_gate_runs_before_reservation_and_cancels_cleanly(self):
        reached, release = asyncio.Event(), asyncio.Event()
        async def gate(step_id):
            self.assertEqual(step_id, "a")
            reached.set()
            await release.wait()
        runner = Orchestrator(self.settings, self.store, self.clients,
            approval_required=lambda tool, args: False, planner_model=FunctionModel(self.planning),
            executor_model=FunctionModel(self.executing), before_prediction=gate)
        task = asyncio.create_task(runner.run("t", "Verify result", "sequential"))
        try:
            await asyncio.wait_for(reached.wait(), 5)
            self.assertEqual(self.store.read_task("t")["used_requests"], 1)
            self.assertEqual(self.executed, [])
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.store.read_task("t")["used_requests"], 1)
        self.assertEqual(self.executed, [])

    async def test_forward_dependencies_execute_and_final_evidence_is_persisted(self):
        self.plans = [{"steps": [step("verify", ["prepare"], "browser_use"), step("prepare")]}]
        result = await self.run_task()
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(self.executed, ["prepare", "verify"])
        self.assertIn('"step_id": "prepare"', self.contexts[1])
        self.assertEqual(result["used_requests"], 6)
        self.assertEqual(Store(self.settings.state_dir).read_task("t")["final"], result["final"])

    async def test_independent_browser_terminal_steps_overlap_only_in_parallel_mode(self):
        self.plans = [{"steps": [step("browser", profile="browser_use"), step("terminal")]}]
        result = await self.run_task("parallel")
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(self.peak, 2)
        self.assertEqual(result["used_requests"], 6)

    async def test_sequential_mode_serializes_independent_work(self):
        self.plans = [{"steps": [step("browser", profile="browser_use"), step("terminal")]}]
        self.assertEqual((await self.run_task())["status"], "succeeded")
        self.assertEqual(self.peak, 1)

    async def test_conflicting_ready_steps_are_reconsidered(self):
        self.plans = [{"steps": [step("desktop", profile="computer_use"), step("browser", profile="browser_use"), step("terminal")]}]
        result = await self.run_task("parallel")
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(self.executed[0], "desktop")
        self.assertEqual(set(self.executed), {"desktop", "browser", "terminal"})

    async def test_corrected_initial_plan_executes_once_and_persists_both_requests(self):
        self.plans = [{"steps": "invalid"}, {"steps": [step("a")]}]
        result = await self.run_task()
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(self.executed, ["a"])
        self.assertEqual(self.plan_calls, 2)
        # Two planning requests, two executor requests, one assessment.
        self.assertEqual(result["used_requests"], 5)
        self.assertEqual(self.store.read_task("t")["used_requests"], 5)

    async def test_invalid_initial_plan_launches_no_workers_and_counts_request(self):
        self.plans = [{"steps": [step("a", ["missing"])]}]
        result = await self.run_task()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["used_requests"], 3)
        self.assertEqual(self.executed, [])
        self.assertEqual(result["plan"], [])

    async def test_failed_prerequisite_blocks_dependents_and_corrected_plan_runs(self):
        self.failed = {"a"}
        self.plans = [{"steps": [step("a"), step("blocked", ["a"])]},
                      {"steps": [step("corrected")]}]
        result = await self.run_task()
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(self.executed, ["a", "corrected"])
        self.assertEqual(result["used_requests"], 7)
        self.assertEqual({s["step_id"] for s in result["steps"]}, {"a", "corrected"})

    async def test_invalid_replacement_retains_previous_plan_and_results(self):
        self.failed = {"a"}
        self.plans.append({"steps": [step("bad", ["missing"])]})
        result = await self.run_task()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["plan"]["steps"][0]["id"], "a")
        self.assertEqual(self.executed, ["a"])
        self.assertEqual(self.plan_calls, 4)

    async def test_renaming_an_unchanged_failed_step_does_not_retry_it(self):
        self.failed = {"a"}
        self.plans.append({"steps": [{**step("renamed"), "description": step("a")["description"]}]})
        result = await self.run_task()
        self.assertEqual(result["final"]["conclusion"], "unchanged_failed_plan")
        self.assertEqual(self.executed, ["a"])

    async def test_completed_step_dropped_by_one_plan_can_be_reused_later(self):
        gaps, planning = [], self.planning

        async def gap_twice(messages, info):
            if not any(t.name == "propose_plan" for t in info.output_tools):
                gaps.append(1)
                self.gap, self.assessment_calls = len(gaps) <= 2, 0
            return await planning(messages, info)
        self.planning = gap_twice
        self.plans = [{"steps": [step("a")]},
                      {"steps": [step("b")]},
                      {"steps": [{**step("a"), "reuse": True}, step("c", ["a"])]}]
        result = await self.run_task()
        self.assertEqual(result["status"], "succeeded", result["final"])
        self.assertEqual(self.executed, ["a", "b", "c"])

    async def test_missing_work_after_final_step_triggers_replan_with_explicit_reuse(self):
        self.gap = True
        self.plans.append({"steps": [{**step("a"), "reuse": True}, step("missing", ["a"])]})
        result = await self.run_task()
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(self.executed, ["a", "missing"])
        self.assertEqual(result["used_requests"], 8)

    async def test_completion_control_race_honors_stop(self):
        self.before_assess = lambda: self.store.queue_control("t", "stop", "stop")
        result = await self.run_task()
        self.assertEqual(result["status"], "stopped")
        self.assertIsNone(result["final"])
        self.assertEqual(result["requests"][0]["status"], "applied")

    async def test_pause_during_initial_planning_prevents_plan_activation(self):
        self.before_plan = lambda: self.store.queue_control("t", "pause", "pause")
        result = await self.run_task()
        self.assertEqual(result["status"], "paused")
        self.assertEqual(result["plan"], [])
        self.assertEqual(self.executed, [])

    async def test_explicit_replan_context_is_retained_and_completed_results_reused(self):
        def update():
            if self.assessment_calls == 1:
                self.store.queue_control("t", "update", "replan", {"message": "Also verify release B"})
        self.before_assess = update
        self.plans.append({"steps": [{**step("a"), "reuse": True}, step("b", ["a"])]})
        result = await self.run_task()
        self.assertEqual(result["status"], "succeeded", result)
        self.assertIn("Also verify release B", result["plan"]["requirements"])
        self.assertEqual(self.executed, ["a", "b"])

    async def test_budget_exhaustion_never_claims_success(self):
        self.settings.limits.max_model_requests = 2
        result = await self.run_task()
        self.assertEqual(result["status"], "failed")
        self.assertLessEqual(result["used_requests"], 2)
        self.assertEqual(self.executed, [])

    async def test_human_input_pauses_whole_task_before_dependent_work(self):
        self.human = {"a"}
        self.plans = [{"steps": [step("a"), step("b", ["a"])]}]
        result = await self.run_task()
        self.assertEqual(result["status"], "awaiting_input", result)
        self.assertEqual(self.executed, ["a"])
        self.assertEqual(result["requests"][0]["payload"]["question"], "Which release?")

    async def test_unapproved_action_is_persisted_without_service_execution(self):
        result = await self.run_task(approval_required=lambda tool, args: True)
        self.assertEqual(result["status"], "awaiting_input", result)
        self.assertEqual(result["requests"][0]["payload"]["approvals"][0]["tool"], "terminal")
        self.assertEqual(result["steps"][0]["observations"], [])

    async def test_step_limit_bounds_replanning_execution(self):
        self.settings.limits.max_steps = 1
        self.failed = {"a"}
        self.plans.append({"steps": [step("corrected")]})
        result = await self.run_task()
        self.assertEqual(result["final"]["conclusion"], "step_budget_exhausted")
        self.assertEqual(self.executed, ["a"])

    async def test_parallel_allocation_cannot_exceed_remaining_task_budget(self):
        self.settings.limits.max_model_requests = 5
        self.plans = [{"steps": [step("a"), step("b", profile="browser_use")]}]
        result = await self.run_task("parallel")
        self.assertNotEqual(result["status"], "succeeded")
        self.assertLessEqual(result["used_requests"], 5)

    async def test_reused_step_keeps_its_recorded_definition(self):
        # Restated text cannot rebind a completed result to different work.
        self.gap = True
        mangled = step("a")["description"].replace(" ", "\\\\ ") + '\\"'
        for restated in ("Different work", mangled):
            with self.subTest(restated=restated):
                await self.asyncSetUp()
                self.gap = True
                self.plans.append({"steps": [{**step("a"), "description": restated, "reuse": True}, step("b", ["a"])]})
                result = await self.run_task()
                self.assertEqual(result["status"], "succeeded", result["final"])
                self.assertEqual(self.executed, ["a", "b"])
                self.assertEqual(result["plan"]["steps"][0]["description"], step("a")["description"])

    async def test_reuse_by_reference_needs_only_the_step_id(self):
        self.gap = True
        self.plans.append({"steps": [{"id": "a", "reuse": True}, step("missing", ["a"])]})
        result = await self.run_task()
        self.assertEqual(result["status"], "succeeded", result["final"])
        self.assertEqual(self.executed, ["a", "missing"])
        self.assertEqual(result["plan"]["steps"][0]["profile"], "terminal_use")

    async def test_invalid_replacement_is_corrected_by_the_planner(self):
        self.failed = {"a"}
        self.plans = [{"steps": [step("a")]}, {"steps": [{"id": "a", "reuse": True}]}, {"steps": [step("corrected")]}]
        result = await self.run_task()
        self.assertEqual(result["status"], "succeeded", result["final"])
        self.assertEqual(self.executed, ["a", "corrected"])
        self.assertEqual(self.plan_calls, 3)

    async def test_stop_during_execution_settles_usage_before_acknowledging(self):
        self.during_step = lambda name: self.store.queue_control("t", "stop", "stop")
        result = await self.run_task()
        self.assertEqual(result["status"], "stopped", result)
        self.assertEqual(result["requests"][0]["status"], "applied")
        self.assertEqual(len(result["steps"]), 1)
        self.assertEqual(result["used_requests"], 1 + sum(s["model_requests"] for s in result["steps"]))

    async def test_completion_that_commits_first_rejects_late_stop(self):
        result = await self.run_task()
        self.assertEqual(result["status"], "succeeded")
        with self.assertRaisesRegex(StoreError, "terminal_task"):
            self.store.queue_control("t", "late", "stop")
        self.assertEqual(self.store.read_task("t"), result)

    def citing(self, invalid_calls=(), *, missing_calls=()):
        """Omit or invent assessment citations on the given call numbers."""
        feedback = []

        async def planning(messages, info):
            response = await self.planning(messages, info)
            part = response.parts[0]
            if part.tool_name == "assess":
                data = json.loads(next(p.content for m in messages for p in m.parts
                                       if isinstance(p, UserPromptPart)))
                feedback.append(data["context"].get("assessment_feedback"))
                if self.assessment_calls in invalid_calls:
                    for outcome in part.args["requirements"]:
                        outcome["evidence"] = [{"step_id": "a", "observation_id": "obs-invented"}]
                if self.assessment_calls in missing_calls:
                    for outcome in part.args["requirements"]:
                        # Reproduce the live assessor response: omitted evidence defaults to [].
                        outcome.pop("evidence")
            return response
        return planning, feedback

    async def run_with(self, planning, *, unattended=False):
        runner = Orchestrator(self.settings, self.store, self.clients,
                              approval_required=lambda tool, args: False,
                              planner_model=FunctionModel(planning),
                              executor_model=FunctionModel(self.executing), unattended=unattended)
        return await asyncio.wait_for(runner.run("t", "Build and verify", "sequential"), timeout=10)

    async def test_invalid_citation_is_corrected_before_replanning(self):
        planning, feedback = self.citing({1})
        result = await self.run_with(planning)
        self.assertEqual(result["status"], "succeeded", result["final"])
        self.assertEqual((self.plan_calls, self.assessment_calls), (1, 2))
        self.assertEqual(self.executed, ["a"])
        self.assertIsNone(feedback[0])
        correction = feedback[1]
        self.assertEqual(correction["completion_gaps"], ["unsupported_evidence"])
        self.assertEqual(correction["requirement_ids"], ["r1"])
        self.assertEqual(correction["rejected_evidence"],
                         [{"requirement_id": "r1", "step_id": "a", "observation_id": "obs-invented"}])
        cited = result["final"]["requirements"][0]["evidence"][0]["observation_id"]
        self.assertIn(cited, correction["eligible_evidence"]["a"])

    async def test_missing_citations_are_corrected_without_repeating_work(self):
        planning, feedback = self.citing(missing_calls={1})
        result = await self.run_with(planning)
        self.assertEqual(result["status"], "succeeded", result["final"])
        self.assertEqual((self.plan_calls, self.assessment_calls), (1, 2))
        self.assertEqual(self.executed, ["a"])
        self.assertIsNone(feedback[0])
        correction = feedback[1]
        self.assertEqual(correction["completion_gaps"], ["missing_evidence"])
        self.assertEqual(correction["missing_evidence_requirements"], ["r1"])
        self.assertEqual(correction["rejected_evidence"], [])
        cited = result["final"]["requirements"][0]["evidence"][0]["observation_id"]
        self.assertIn(cited, correction["eligible_evidence"]["a"])

    async def test_persistent_invalid_citation_fails_without_replanning(self):
        planning, feedback = self.citing({1, 2, 3, 4})
        result = await self.run_with(planning, unattended=True)
        self.assertEqual(self.assessment_calls, 3)
        self.assertEqual(self.plan_calls, 1)
        self.assertEqual(self.executed, ["a"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["final"]["conclusion"], "assessment_evidence_invalid")
        self.assertEqual(result["final"]["assessment_corrections"], 2)
        self.assertEqual(result["final"]["assessment_feedback"]["completion_gaps"], ["unsupported_evidence"])
        self.assertEqual([f is not None for f in feedback], [False, True, True])

    async def test_citation_corrections_stay_bounded_across_pauses(self):
        await self.check_correction_pauses(invalid_calls={1, 2, 3})

    async def test_missing_citation_corrections_stay_bounded_across_pauses(self):
        await self.check_correction_pauses(missing_calls={1, 2, 3})

    async def check_correction_pauses(self, **kwargs):
        planning, feedback = self.citing(**kwargs)
        pauses = []

        def pausing(runner):
            save = runner._save
            def paused_after_correction(status, reason, **kwargs):
                saved = save(status, reason, **kwargs)
                if reason == "assessment_correction_requested":
                    pauses.append(runner.assessment_feedback)
                    self.store.queue_control("t", f"pause-{len(pauses)}", "pause")
                return saved
            runner._save = paused_after_correction
            return runner

        def runner():
            return pausing(Orchestrator(self.settings, Store(self.settings.state_dir), self.clients,
                                        approval_required=lambda tool, args: False,
                                        planner_model=FunctionModel(planning),
                                        executor_model=FunctionModel(self.executing), unattended=True))
        result = await asyncio.wait_for(runner().run("t", "Build and verify", "sequential"), timeout=10)
        resumes = 0
        while result["status"] == "paused" and resumes < 5:
            resumes += 1
            self.assertEqual(result["checkpoint"]["assessment_corrections"], resumes)
            result = await asyncio.wait_for(runner().resume("t"), timeout=10)
        # Pausing after each correction neither renews the bound nor loses the feedback.
        self.assertEqual((resumes, len(pauses)), (2, 2))
        self.assertEqual(self.assessment_calls, 3)
        self.assertEqual(feedback[1:], pauses)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["final"]["conclusion"], "assessment_evidence_invalid")
        self.assertEqual((self.plan_calls, self.executed), (1, ["a"]))

    async def test_persistent_missing_citations_fail_without_repeating_work(self):
        planning, feedback = self.citing(missing_calls={1, 2, 3})
        result = await self.run_with(planning, unattended=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual((self.plan_calls, self.assessment_calls), (1, 3))
        self.assertEqual(self.executed, ["a"])
        self.assertEqual(result["final"]["conclusion"], "assessment_evidence_invalid")
        final_feedback = result["final"]["assessment_feedback"]
        self.assertEqual(final_feedback["completion_gaps"], ["missing_evidence"])
        self.assertEqual(final_feedback["missing_evidence_requirements"], ["r1"])
        self.assertTrue(final_feedback["eligible_evidence"]["a"])
        self.assertEqual(result["final"]["requirements"][0]["status"], "unknown")
        self.assertEqual([f is not None for f in feedback], [False, True, True])

    async def test_citation_correction_obeys_task_request_budget(self):
        self.settings.limits.max_model_requests = 4
        planning, _ = self.citing(missing_calls={1, 2, 3})
        result = await self.run_with(planning)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["final"]["conclusion"], "model_request_budget_exhausted")
        self.assertEqual(result["used_requests"], 4)
        self.assertEqual((self.plan_calls, self.assessment_calls), (1, 1))
        self.assertEqual(self.executed, ["a"])

    async def test_evidence_failure_commit_race_honors_stop(self):
        await self.check_evidence_failure_control("stop")

    async def test_evidence_failure_commit_race_honors_pause_and_resume(self):
        await self.check_evidence_failure_control("pause")

    async def check_evidence_failure_control(self, control):
        planning, _ = self.citing(missing_calls={1, 2, 3, 4})
        def runner():
            return Orchestrator(self.settings, Store(self.settings.state_dir), self.clients,
                                approval_required=lambda *args: False,
                                planner_model=FunctionModel(planning),
                                executor_model=FunctionModel(self.executing), unattended=True)
        first = runner()
        save = first._save
        queued = False
        def racing_save(status, reason, **kwargs):
            nonlocal queued
            # Arrive after the loop's control check, just before the final state commit.
            if reason == "assessment_evidence_invalid" and not queued:
                queued = True
                self.store.queue_control("t", control, control)
            return save(status, reason, **kwargs)
        first._save = racing_save
        result = await asyncio.wait_for(first.run("t", "Build and verify", "sequential"), timeout=10)
        self.assertTrue(queued)
        self.assertEqual(result["status"], "stopped" if control == "stop" else "paused")
        self.assertIsNone(result["final"])
        self.assertEqual(result["checkpoint"]["assessment_corrections"], 2)
        self.assertEqual(result["requests"][0]["status"], "applied")
        if control == "pause":
            result = await asyncio.wait_for(runner().resume("t"), timeout=10)
            self.assertEqual(result["final"]["conclusion"], "assessment_evidence_invalid")
            self.assertEqual(result["status"], "failed")
        self.assertEqual((self.plan_calls, self.executed), (1, ["a"]))

    def citing_dropped_step(self, *, invent_from=None, unmet_on=None):
        """Plan a+b; b fails; the replan drops a; the assessor keeps citing a's observation.

        invent_from: from this assessment call on, also cite an invented observation.
        unmet_on: on this assessment call, report the requirement unmet instead.
        """
        self.failed = {"b"}
        self.plans = [{"steps": [step("a"), step("b")]}, {"steps": [step("c")]},
                      {"steps": [{"id": "a", "reuse": True}, step("d")]}]

        self.restore_feedback = []

        async def planning(messages, info):
            response = await self.planning(messages, info)
            part = response.parts[0]
            if part.tool_name == "assess":
                data = json.loads(next(p.content for m in messages for p in m.parts
                                       if isinstance(p, UserPromptPart)))
                self.restore_feedback.append(data["context"].get("assessment_feedback"))
                a = next(r for r in data["context"]["results"] if r["step_id"] == "a")
                for outcome in part.args["requirements"]:
                    outcome["evidence"] = [{"step_id": "a", "observation_id": a["output"]["evidence"][0]}]
                    if invent_from is not None and self.assessment_calls >= invent_from:
                        outcome["evidence"].append({"step_id": "a", "observation_id": "obs-invented"})
                    if unmet_on == self.assessment_calls:
                        outcome["status"] = "unmet"
            return response
        return planning

    async def test_dropped_completed_step_is_restored_for_its_citations(self):
        for unattended in (True, False):
            with self.subTest(unattended=unattended):
                await self.asyncSetUp()
                result = await self.run_with(self.citing_dropped_step(), unattended=unattended)
                self.assertEqual(result["status"], "succeeded", result["final"])
                # Corrections, one restore and a final assessment; no third plan, nothing re-executed.
                self.assertEqual((self.plan_calls, self.assessment_calls), (2, 4))
                self.assertEqual(self.executed, ["a", "b", "c"])
                steps = {s["id"]: s for s in result["plan"]["steps"]}
                self.assertTrue(steps["a"]["reuse"])
                self.assertEqual(steps["a"]["dependencies"], [])
                self.assertEqual(steps["a"]["description"], step("a")["description"])
                self.assertTrue(result["checkpoint"]["evidence_recovery_used"])
                self.assertEqual(result["checkpoint"]["assessment_corrections"], 2)
                self.assertEqual(result["final"]["requirements"][0]["evidence"][0]["step_id"], "a")
                reasons = [e["data"].get("reason") for e in self.store.events("t") if e["kind"] == "progress"]
                self.assertEqual(reasons.count("evidence_steps_restored"), 1)
                # Corrections carry feedback; the assessment after the restore starts fresh.
                self.assertEqual([f is not None for f in self.restore_feedback], [False, True, True, False])

    async def test_work_gap_after_restoring_steps_replans_normally(self):
        result = await self.run_with(self.citing_dropped_step(unmet_on=4), unattended=True)
        self.assertEqual(result["status"], "succeeded", result["final"])
        self.assertEqual(self.plan_calls, 3)
        self.assertEqual(self.executed, ["a", "b", "c", "d"])

    async def test_partly_invented_citations_are_not_restored(self):
        for unattended, status in ((True, "failed"), (False, "paused")):
            with self.subTest(unattended=unattended):
                await self.asyncSetUp()
                result = await self.run_with(self.citing_dropped_step(invent_from=1), unattended=unattended)
                self.assertEqual(result["status"], status)
                self.assertEqual((self.plan_calls, self.assessment_calls), (2, 3))
                self.assertEqual(self.executed, ["a", "b", "c"])
                self.assertFalse(result["checkpoint"]["evidence_recovery_used"])
                self.assertEqual(result["checkpoint"]["assessment_corrections"], 2)
                self.assertNotIn("a", {s["id"] for s in result["plan"]["steps"]})

    async def test_evidence_recovery_runs_once_then_preserves_the_work(self):
        # Citations stay invalid after the restore: no second restore, no replan, no re-execution.
        result = await self.run_with(self.citing_dropped_step(invent_from=4), unattended=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["final"]["conclusion"], "assessment_evidence_invalid")
        self.assertEqual((self.plan_calls, self.assessment_calls), (2, 4))
        self.assertEqual(self.executed, ["a", "b", "c"])
        self.assertTrue(result["checkpoint"]["evidence_recovery_used"])

    async def test_attended_invalid_evidence_pauses_and_resume_reassesses(self):
        planning, feedback = self.citing({1, 2, 3})
        result = await self.run_with(planning)
        self.assertEqual(result["status"], "paused")
        self.assertEqual(result["checkpoint"]["assessment_corrections"], 2)
        self.assertEqual(result["checkpoint"]["assessment_feedback"]["completion_gaps"], ["unsupported_evidence"])
        self.assertIsNone(result["final"])
        reasons = [e["data"].get("reason") for e in self.store.events("t") if e["kind"] == "progress"]
        self.assertEqual(reasons[-1], "assessment_evidence_invalid")
        # Resuming assesses once more with the saved feedback; valid citations then succeed.
        runner = Orchestrator(self.settings, Store(self.settings.state_dir), self.clients,
                              approval_required=lambda tool, args: False,
                              planner_model=FunctionModel(planning), executor_model=FunctionModel(self.executing))
        result = await asyncio.wait_for(runner.resume("t"), timeout=10)
        self.assertEqual(result["status"], "succeeded", result["final"])
        self.assertEqual((self.plan_calls, self.assessment_calls), (1, 4))
        self.assertEqual(self.executed, ["a"])
        self.assertIsNotNone(feedback[3])

    async def test_control_during_evidence_restore_takes_priority(self):
        planning = self.citing_dropped_step()
        runner = Orchestrator(self.settings, Store(self.settings.state_dir), self.clients,
                              approval_required=lambda *args: False, unattended=True,
                              planner_model=FunctionModel(planning), executor_model=FunctionModel(self.executing))
        save = runner._save
        def racing_save(status, reason, **kwargs):
            if reason == "evidence_steps_restored":
                self.store.queue_control("t", "stop", "stop")
            return save(status, reason, **kwargs)
        runner._save = racing_save
        result = await asyncio.wait_for(runner.run("t", "Build and verify", "sequential"), timeout=10)
        self.assertEqual(result["status"], "stopped")
        self.assertNotIn("a", {s["id"] for s in result["plan"]["steps"]})
        self.assertFalse(result["checkpoint"]["evidence_recovery_used"])

    def test_restore_checks_cited_observations_not_the_whole_step(self):
        runner = Orchestrator(self.settings, self.store, self.clients, approval_required=lambda *args: False)
        runner.plan = Plan.model_validate({"steps": [step("c")]})
        runner.step_definitions = {"a": step("a"), "c": step("c")}
        kept = self.root / "kept.png"
        kept.write_bytes(b"png")
        good = Observation("obs-good", "terminal", "call-1", {"output": "done"}, [str(kept)])
        lost = Observation("obs-lost", "computer_action", "call-2", {}, [str(self.root / "missing.png")])

        def completed(step_id, observations):
            return ExecutionResult(step_id, "terminal_use", "completed",
                                   StepOutput(status="completed", conclusion="done", evidence=[o.id for o in observations]),
                                   None, [], RunUsage(), 1, observations)
        runner.results = {"a": completed("a", [good, lost]),
                          "c": completed("c", [Observation("obs-c", "terminal", "call-3", {"output": "c"})])}

        def citing(observation_id):
            return Assessment.model_validate({"conclusion": "done", "requirements": [{
                "requirement_id": "r1", "status": "satisfied", "reason": "seen",
                "evidence": [{"step_id": "a", "observation_id": observation_id}]}]})
        # An unrelated missing artifact on the dropped step does not block restoring a valid citation.
        self.assertEqual(runner._restorable_steps(citing("obs-good")), ["a"])
        # A citation whose own artifact is missing still cannot be repaired by restoring.
        self.assertIsNone(runner._restorable_steps(citing("obs-lost")))
        # Planner-driven reuse keeps the stricter whole-step check.
        self.assertFalse(runner._reusable("a"))

    async def test_attended_evidence_pause_rechecks_the_target_on_resume(self):
        planning, _ = self.citing({1, 2, 3, 4})
        result = await self.run_with(planning)
        self.assertEqual(result["status"], "paused")
        self.assertTrue(result["checkpoint"]["target"])
        # The target changes while the task is paused; its saved evidence may no longer hold.
        self.cwd = "/changed"
        runner = Orchestrator(self.settings, Store(self.settings.state_dir), self.clients,
                              approval_required=lambda tool, args: False,
                              planner_model=FunctionModel(planning), executor_model=FunctionModel(self.executing))
        result = await asyncio.wait_for(runner.resume("t"), timeout=10)
        self.assertEqual(result["status"], "awaiting_input")
        self.assertEqual(self.assessment_calls, 3)
        reasons = [e["data"].get("reason") for e in self.store.events("t") if e["kind"] == "progress"]
        self.assertNotIn("completion_checks_passed", reasons)

    async def test_mixed_missing_citations_and_unknown_work_replan(self):
        self.plans[0]["requirements"] = ["First outcome", "Second outcome"]
        self.plans.append({"steps": [{**step("a"), "reuse": True}, step("missing", ["a"])]})
        corrections = []
        async def planning(messages, info):
            response = await self.planning(messages, info)
            part = response.parts[0]
            if part.tool_name == "assess":
                data = json.loads(next(p.content for m in messages for p in m.parts
                                       if isinstance(p, UserPromptPart)))
                corrections.append(data["context"].get("assessment_feedback"))
                if self.assessment_calls == 1:
                    part.args["requirements"][0].pop("evidence")
                    part.args["requirements"][1]["status"] = "unknown"
            return response
        result = await self.run_with(planning)
        self.assertEqual(result["status"], "succeeded", result["final"])
        self.assertEqual((self.plan_calls, self.assessment_calls), (2, 2))
        self.assertEqual(self.executed, ["a", "missing"])
        self.assertEqual(corrections, [None, None])

    async def test_unmet_requirement_is_not_a_citation_correction(self):
        self.gap = True
        self.plans.append({"steps": [{**step("a"), "reuse": True}, step("missing", ["a"])]})
        planning, feedback = self.citing(set())
        result = await self.run_with(planning)
        self.assertEqual(result["status"], "succeeded", result["final"])
        self.assertEqual((self.plan_calls, self.assessment_calls), (2, 2))
        self.assertEqual(feedback, [None, None])

    async def test_completion_requires_coverage_and_real_cited_observations(self):
        await self.run_task()
        result = self.store.step_history("t", "a")[-1]
        good = {"conclusion": "Done", "requirements": [{"requirement_id": "r1",
            "status": "satisfied", "reason": "Observed", "evidence": [
                {"step_id": "a", "observation_id": result.output.evidence[0]}]}]}
        self.assertEqual(completion_errors(Assessment.model_validate(good), ["Build and verify"], {"a": result}), [])
        for field, value, expected in [("status", "unknown", "unmet_requirement"),
                                       ("requirement_id", "r99", "requirement_coverage"),
                                       ("evidence", [], "missing_evidence"),
                                       ("evidence", [{"step_id": "a", "observation_id": "invented"}], "unsupported_evidence")]:
            with self.subTest(field=field):
                changed = json.loads(json.dumps(good))
                changed["requirements"][0][field] = value
                self.assertIn(expected, completion_errors(Assessment.model_validate(changed),
                                                          ["Build and verify"], {"a": result}))
        result.uncertain_call_id = "uncertain"
        self.assertIn("unsupported_evidence", completion_errors(Assessment.model_validate(good),
                                                                 ["Build and verify"], {"a": result}))
        # Neither absent steps nor instruction-only observations can prove completion.
        self.assertEqual(completion_errors(Assessment.model_validate(good), ["Build and verify"], {}),
                         ["unsupported_evidence"])
        result.uncertain_call_id = None
        result.observations[0].tool = "load_capability"
        self.assertEqual(completion_errors(Assessment.model_validate(good), ["Build and verify"], {"a": result}),
                         ["unsupported_evidence"])

    async def test_competing_runner_cannot_leave_a_new_task_behind(self):
        self.store.create_task("owner", "occupied", "sequential")
        with self.store.runner("owner"):
            with self.assertRaisesRegex(StoreError, "runner_active"):
                await self.run_task()
            with self.assertRaisesRegex(StoreError, "task_not_found"):
                self.store.read_task("t")

    async def test_planning_usage_rolls_back_on_stale_revision(self):
        self.store.create_task("t", "verify", "sequential")
        with self.store.runner("t") as token:
            self.store.queue_control("t", "pause", "pause")
            before = self.store.read_task("t")
            with self.assertRaisesRegex(StoreError, "stale_revision"):
                self.store.save_progress("t", token, expected_revision=0, status="planning",
                                         reason="planner returned", model_requests=2)
            self.assertEqual(self.store.read_task("t"), before)

    async def test_unavailable_service_requires_restoration_without_replan_loop(self):
        def unavailable(request):
            raise httpx2.ConnectError("unavailable", request=request)
        await self.clients.aclose()
        self.clients = ServiceClients(self.settings, transport=httpx2.MockTransport(unavailable))
        self.addAsyncCleanup(self.clients.aclose)
        result = await self.run_task()
        self.assertEqual(result["status"], "awaiting_input")
        self.assertEqual(self.plan_calls, 1)
        self.assertEqual(self.executed, ["a"])
        self.assertTrue(result["steps"][0]["uncertain_call_id"])

    async def test_planner_clarification_is_persisted_without_execution(self):
        async def question(messages, info):
            return ModelResponse(parts=[ToolCallPart("clarify", {"question": "Which release should be installed?"})])
        self.planning = question
        result = await self.run_task()
        self.assertEqual(result["status"], "awaiting_input")
        self.assertEqual(self.executed, [])
        self.assertEqual(result["used_requests"], 1)

    async def test_parallel_human_boundary_accounts_for_every_launched_step(self):
        self.human = {"a"}
        self.plans = [{"steps": [step("a"), step("b", profile="browser_use"), step("later", ["a", "b"])]}]
        result = await self.run_task("parallel")
        self.assertEqual(result["status"], "awaiting_input", result)
        self.assertEqual({r["step_id"] for r in result["steps"]}, {"a", "b"})
        self.assertNotIn("later", self.executed)
        self.assertEqual(result["used_requests"], 1 + sum(s["model_requests"] for s in result["steps"]))
        for request in result["requests"]:
            if request["kind"] == "input" and request["status"] == "pending":
                self.store.respond("t", request["id"], {"answer": "release A"})
        self.human.clear()
        runner = Orchestrator(self.settings, Store(self.settings.state_dir), self.clients,
                              approval_required=lambda tool, args: False,
                              planner_model=FunctionModel(self.planning), executor_model=FunctionModel(self.executing))
        final = await runner.resume("t")
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(final["checkpoint"]["attempted"], 3)
        self.assertEqual({r["step_id"] for r in final["steps"]}, {"a", "b", "later"})
        self.assertTrue(all(r["status"] == "completed" for r in final["steps"]))

    async def test_cancellation_persists_active_step_before_releasing_runner(self):
        entered = asyncio.Event()
        async def waiting(messages, info):
            entered.set()
            await asyncio.Event().wait()
        self.executing = waiting
        task = asyncio.create_task(self.run_task())
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        result = self.store.read_task("t")
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(result["used_requests"], 2)
        self.assertEqual(result["steps"][0]["status"], "interrupted")

    async def test_parallel_question_resumes_sibling_cancelled_before_its_tool(self):
        self.human = {"a"}
        self.plans = [{"steps": [step("a"), step("b", profile="browser_use")]}]
        original = self.executing

        async def delayed(messages, info):
            if "browser" in {t.name for t in info.function_tools}:
                await asyncio.sleep(.3)
            return await original(messages, info)

        self.executing = delayed
        result = await self.run_task("parallel")
        self.assertEqual(result["status"], "awaiting_input")
        sibling = next(r for r in result["steps"] if r["step_id"] == "b")
        self.assertEqual(sibling["status"], "interrupted")
        self.assertFalse(sibling["observations"])
        request = next(r for r in result["requests"] if r["status"] == "pending")
        self.store.respond("t", request["id"], {"answer": "release A"})
        self.human.clear()
        runner = Orchestrator(self.settings, self.store, self.clients,
                              approval_required=lambda tool, args: False,
                              planner_model=FunctionModel(self.planning), executor_model=FunctionModel(self.executing))
        final = await runner.resume("t")
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(final["checkpoint"]["attempted"], 2)

    async def test_parallel_chatgpt_pause_preserves_and_revalidates_sibling_approval(self):
        self.plans = [{"steps": [step("a"), step("b", profile="browser_use")]}]
        proposed = asyncio.Event()
        original = self.executing
        def approve_terminal(tool, args):
            if tool == "terminal":
                proposed.set()
                return True
            return False

        async def interrupted(messages, info):
            if "browser" in {t.name for t in info.function_tools}:
                await proposed.wait()
                raise ChatGPTPlanError("subscription_sharing_usage_limit_exceeded")
            return await original(messages, info)

        self.executing = interrupted
        paused = await self.run_task("parallel", approval_required=approve_terminal)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["checkpoint"]["chatgpt_error"], "subscription_sharing_usage_limit_exceeded")
        self.assertEqual([r["status"] for r in paused["steps"]], ["awaiting_input", "interrupted"])
        self.assertFalse(any(r["observations"] for r in paused["steps"]))
        request = paused["requests"][0]
        self.assertEqual(request["status"], "pending")
        self.store.respond("t", request["id"], {"decision": "approve"})

        async def resume():
            runner = Orchestrator(self.settings, self.store, self.clients, approval_required=approve_terminal,
                                  planner_model=FunctionModel(self.planning), executor_model=FunctionModel(original))
            return await runner.resume("t")

        self.cwd = "/changed"
        renewed = await resume()
        self.assertEqual(renewed["status"], "awaiting_input")
        self.assertEqual([r["status"] for r in renewed["requests"]], ["superseded", "pending"])
        self.assertFalse(any(r["observations"] for r in renewed["steps"]))
        self.store.respond("t", renewed["requests"][-1]["id"], {"decision": "approve"})
        final = await resume()
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(final["checkpoint"]["attempted"], 2)
        self.assertEqual(self.plan_calls, 1)
        self.assertEqual([len(s["observations"]) for s in final["steps"]], [1, 1])

    async def test_parallel_chatgpt_pause_cannot_skip_reconciliation_of_uncertain_action(self):
        self.plans = [{"steps": [step("a"), step("b", profile="browser_use"), step("later", ["a", "b"])]}]
        dispatched = asyncio.Event()
        def service(request):
            if request.url.path == "/command/execute":
                dispatched.set()
                raise httpx2.ReadTimeout("command outcome unknown", request=request)
            return httpx2.Response(200, json={"working_directory": self.cwd})

        original = self.executing
        async def interrupted(messages, info):
            if "browser" in {t.name for t in info.function_tools}:
                await dispatched.wait()
                raise ChatGPTPlanError("stream_interrupted")
            return await original(messages, info)

        self.executing = interrupted
        async with ServiceClients(self.settings, transport=httpx2.MockTransport(service)) as self.clients:
            paused = await self.run_task("parallel")
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(paused["steps"][0]["uncertain_call_id"], "action-a")
            runner = Orchestrator(self.settings, self.store, self.clients, approval_required=lambda *args: False,
                                  planner_model=FunctionModel(self.planning), executor_model=FunctionModel(original))
            state = await runner.resume("t")
        self.assertEqual(state["status"], "awaiting_input")
        self.assertEqual(state["checkpoint"]["recovery"]["steps"], ["a"])
        self.assertEqual(state["used_requests"], paused["used_requests"])
        self.assertEqual(self.executed, ["a"])

    async def test_completed_parallel_step_is_durable_while_sibling_still_runs(self):
        self.plans = [{"steps": [step("a"), step("b", profile="browser_use")]}]
        release = asyncio.Event()
        original = self.executing

        async def waiting(messages, info):
            prompt = next(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart))
            if "\nStep b:" in prompt:
                await release.wait()
            return await original(messages, info)

        self.executing = waiting
        task = asyncio.create_task(self.run_task("parallel"))
        try:
            async with asyncio.timeout(5):
                while True:
                    try:
                        saved = Store(self.settings.state_dir).read_task("t")
                    except StoreError:
                        saved = {"steps": []}
                    if saved["steps"]:
                        break
                    await asyncio.sleep(.01)
            self.assertEqual(saved["steps"][0]["step_id"], "a")
            # Includes the sibling request already sent, even before its result returns.
            self.assertEqual(saved["used_requests"], 4)
            self.assertFalse(task.done())
        finally:
            release.set()
        self.assertEqual((await task)["status"], "succeeded")

    async def test_same_orchestrator_reentry_cannot_overwrite_live_task_identity(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.planning

        async def waiting(messages, info):
            entered.set()
            await release.wait()
            return await original(messages, info)

        runner = Orchestrator(self.settings, self.store, self.clients,
                              approval_required=lambda tool, args: False,
                              planner_model=FunctionModel(waiting), executor_model=FunctionModel(self.executing))
        task = asyncio.create_task(runner.run("t", "Build and verify", "sequential"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            with self.assertRaisesRegex(StoreError, "runner_active"):
                await runner.run("other", "Different task", "parallel")
            self.assertEqual(runner.task_id, "t")
        finally:
            release.set()
        self.assertEqual((await task)["status"], "succeeded")

    async def test_programmatic_task_id_cannot_escape_workspace(self):
        runner = Orchestrator(self.settings, self.store, self.clients,
                              approval_required=lambda tool, args: False)
        for task_id in ("../outside", "/tmp/outside", "bad/name", ".hidden"):
            with self.subTest(task_id=task_id), self.assertRaisesRegex(ValueError, "Invalid task ID"):
                await runner.run(task_id, "verify", "sequential")
            with self.assertRaisesRegex(StoreError, "task_not_found"):
                self.store.read_task(task_id)

    async def test_final_requirements_are_bound_by_id_and_text_is_canonical(self):
        result = await self.run_task()
        self.assertEqual(result["final"]["requirements"][0]["requirement_id"], "r1")
        self.assertEqual(result["final"]["requirements"][0]["requirement"], "Build and verify")

    async def test_assessment_can_cite_a_persisted_observation_omitted_from_step_summary(self):
        await self.run_task()
        result = self.store.step_history("t", "a")[-1]
        result.observations.append(Observation("additional-observation", "terminal", "readback",
                                               {"output": "independent evidence"}, []))
        assessment = Assessment.model_validate({"conclusion": "Verified", "requirements": [{
            "requirement_id": "r1", "status": "satisfied", "reason": "Observed",
            "evidence": [{"step_id": "a", "observation_id": "additional-observation"}]}]})
        self.assertEqual(completion_errors(assessment, ["Build and verify"], {"a": result}), [])

    async def test_assessor_gets_cited_and_final_screenshots_of_current_plan_steps(self):
        from types import SimpleNamespace
        from noca_agent.planner import Plan, _prompt
        root = Path(self.temp.name)
        def shot(name):
            (root / name).write_bytes(b"png")
            return str(root / name)
        runner = Orchestrator(self.settings, self.store, self.clients, approval_required=lambda *args: False)
        runner.plan = Plan.model_validate({"steps": [step("a"), step("b", ["a"])]})
        runner.results = {
            "a": SimpleNamespace(output=SimpleNamespace(evidence=["o1", "o2"]), observations=[
                Observation("o1", "computer", "c1", {}, [shot("a1.png")]),
                Observation("o2", "terminal", "c2", {"output": "text"}, []),
                Observation("o3", "computer", "c3", {}, [shot("a3.png")])]),
            "b": SimpleNamespace(output=SimpleNamespace(evidence=["o1"]), observations=[
                Observation("o1", "computer", "c1", {}, [shot("b1.png")]),
                Observation("o4", "computer", "c4", {}, [str(root / "missing.png")])]),
            "stale": SimpleNamespace(output=None, observations=[Observation("o9", "computer", "c9", {}, [shot("x.png")])])}
        images = runner._evidence_images()
        self.assertEqual([label for label, _, _ in images], ["a/o1", "a/o3", "b/o1"])
        self.assertEqual([label for label, _, _ in runner._evidence_images(limit=2)], ["a/o3", "b/o1"])
        prompt = _prompt("q", {"k": 1}, images)
        self.assertEqual(json.loads(prompt[0]), {"query": "q", "context": {"k": 1}})
        self.assertEqual(prompt[1], "Evidence screenshot a/o1:")
        self.assertEqual(prompt[2].data, b"png")
        self.assertEqual(_prompt("q", {"k": 1}), prompt[0])

    async def test_chatgpt_assessor_prioritizes_newest_capture_before_count_and_byte_limits(self):
        from types import SimpleNamespace
        from noca_agent.planner import Plan, _prompt

        runner = Orchestrator(self.settings, self.store, self.clients, approval_required=lambda *args: False)
        # A valid forward dependency puts the latest step first in the plan.
        runner.plan = Plan.model_validate({"steps": [step("verify", ["setup"]), step("setup")]})
        runner.results = {}
        for name, when in (("verify", 200), ("setup", 100)):
            path = self.root / (name + ".png")
            path.write_bytes(name.encode())
            os.utime(path, (when, when))
            runner.results[name] = SimpleNamespace(output=None, observations=[
                Observation("view", "computer", name, {}, [str(path)])])

        self.assertEqual(runner._evidence_images(limit=1)[0][0], "setup/view")
        self.settings.models["default"].chatgpt_plan = True
        self.assertEqual(runner._evidence_images(limit=1)[0][0], "verify/view")
        prompt = _prompt("Check", {}, runner._evidence_images(), image_limit=6)
        self.assertIn("setup/view omitted", prompt[1])
        self.assertEqual(prompt[-1].data, b"verify")

    async def test_assessor_receives_jpeg_and_gif_with_their_original_media_types(self):
        from types import SimpleNamespace
        from PIL import Image
        from noca_agent.planner import Plan, _prompt

        observations = []
        for image_format, suffix in (("JPEG", ".jpg"), ("GIF", ".gif")):
            path = self.root / f"evidence{suffix}"
            Image.new("RGB", (8, 8), "red").save(path, format=image_format)
            observations.append(Observation(image_format, "mcp_images_read", image_format, {}, [str(path)]))
        runner = Orchestrator(self.settings, self.store, self.clients, approval_required=lambda *args: False)
        runner.plan = Plan.model_validate({"steps": [step("a")]})
        runner.results = {"a": SimpleNamespace(output=SimpleNamespace(evidence=["JPEG"]), observations=observations)}
        images = runner._evidence_images()
        self.assertEqual([image[0] for image in images], ["a/JPEG", "a/GIF"])
        prompt = _prompt("q", {}, images)
        self.assertEqual([(prompt[index].data, prompt[index].media_type) for index in (2, 4)],
                         [(Path(observations[0].artifacts[0]).read_bytes(), "image/jpeg"),
                          (Path(observations[1].artifacts[0]).read_bytes(), "image/gif")])

    async def test_assessor_uses_saved_media_type_and_excludes_non_image_artifacts(self):
        from types import SimpleNamespace
        from PIL import Image
        from noca_agent.planner import Plan, _prompt

        path = self.root / "image.bin"
        Image.new("RGB", (8, 8), "red").save(path, format="JPEG")
        non_image = self.root / "document.png"
        non_image.write_bytes(b"document")
        runner = Orchestrator(self.settings, self.store, self.clients, approval_required=lambda *args: False)
        runner.plan = Plan.model_validate({"steps": [step("a")]})
        runner.results = {"a": SimpleNamespace(output=SimpleNamespace(evidence=["image", "document"]), observations=[
            Observation("image", "mcp_images_read", "read", {}, [str(path)],
                        artifact_media_types={str(path): "image/jpeg"}),
            Observation("document", "mcp_docs_read", "read-doc", {}, [str(non_image)],
                        artifact_media_types={str(non_image): "application/pdf"})])}
        images = runner._evidence_images()
        self.assertEqual(images, [("a/image", str(path), "image/jpeg")])
        prompt = _prompt("q", {}, images)
        self.assertEqual((prompt[2].data, prompt[2].media_type), (path.read_bytes(), "image/jpeg"))

    async def test_answer_during_parallel_settlement_is_consumed_on_resume(self):
        from unittest.mock import patch
        self.human = {"a"}
        self.plans = [{"steps": [step("a"), step("b", profile="browser_use")]}]
        answered = asyncio.Event()
        original_execute, original_save = self.executing, Store.save_progress
        request_id = None

        async def delayed(messages, info):
            if "browser" in {t.name for t in info.function_tools}:
                await asyncio.wait_for(answered.wait(), 5)
            return await original_execute(messages, info)

        def answer_when_persisted(store, *args, **kwargs):
            nonlocal request_id
            revision = original_save(store, *args, **kwargs)
            for result in kwargs.get("results", ()):
                if result.human_request and request_id is None:
                    request_id = result.human_request.request_id
                    state = store.read_task("t")
                    self.assertIn("b", state["checkpoint"]["in_flight"])
                    Store(store.root).respond("t", request_id, {"answer": "release A"})
                    answered.set()
            return revision

        self.executing = delayed
        with patch.object(Store, "save_progress", answer_when_persisted):
            state = await self.run_task("parallel")
        self.assertEqual(state["status"], "awaiting_input")
        inputs = [r for r in state["requests"] if r["kind"] == "input"]
        self.assertEqual([(r["id"], r["status"]) for r in inputs], [(request_id, "answered")])
        self.human.clear()
        runner = Orchestrator(self.settings, self.store, self.clients,
                              approval_required=lambda *args: False,
                              planner_model=FunctionModel(self.planning), executor_model=FunctionModel(self.executing))
        final = await runner.resume("t")
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(next(r["status"] for r in final["requests"] if r["id"] == request_id), "consumed")
        self.assertEqual(sum(r.get("request_id") == request_id for r in final["checkpoint"]["responses"]), 1)

    async def test_target_fingerprint_ignores_capture_ids_but_detects_identity_and_focus_changes(self):
        from copy import deepcopy
        from unittest.mock import AsyncMock
        from noca_agent.planner import Plan
        from noca_agent.clients import ServiceError
        from interaction_fixtures import PNG
        runner = Orchestrator(self.settings, self.store, self.clients, approval_required=lambda *args: True)
        runner.plan = Plan.model_validate({"steps": [step("a", profile="computer_use")]})
        original = {"screenshot": PNG, "header": {
            "state_id": "state-1", "service_instance_id": "service-1", "root_id": "root-1",
            "root_generation": 1, "resource_key": "desktop", "resource_epoch": 1, "lane": "visual"},
            "geometry": {"image_width_px": 1, "image_height_px": 1},
            "focused_window": {"root_id": "root-1"}, "root_bounds": {"x": 0, "y": 0}}
        self.clients.observe_computer = AsyncMock(return_value=original)
        baseline = await runner._target_state()
        fresh = deepcopy(original)
        fresh["header"].update(state_id="state-2", created_at="later", expires_at="later-still")
        self.clients.observe_computer.return_value = fresh
        self.assertEqual(await runner._target_state(), baseline)
        for field, value in (("service_instance_id", "service-2"), ("root_id", "root-2"),
                             ("root_generation", 2), ("resource_epoch", 2)):
            changed = deepcopy(fresh)
            changed["header"][field] = value
            self.clients.observe_computer.return_value = changed
            self.assertNotEqual(await runner._target_state(), baseline, field)
        for field in ("geometry", "focused_window", "root_bounds"):
            changed = deepcopy(fresh)
            changed[field] = {"changed": True}
            self.clients.observe_computer.return_value = changed
            self.assertNotEqual(await runner._target_state(), baseline, field)
        for header in (None, {}, {"state_id": ""}):
            self.clients.observe_computer.return_value = {**original, "header": header}
            with self.assertRaisesRegex(ServiceError, "invalid_computer_state"):
                await runner._target_state()

    async def test_target_fingerprint_ignores_pixel_changes_on_the_same_target(self):
        # Live desktops repaint clocks and cursors between reads; pixels are not identity.
        from copy import deepcopy
        from unittest.mock import AsyncMock
        from noca_agent.planner import Plan
        from interaction_fixtures import PNG
        runner = Orchestrator(self.settings, self.store, self.clients, approval_required=lambda *args: True)
        runner.plan = Plan.model_validate({"steps": [step("a", profile="computer_use")]})
        original = {"screenshot": PNG, "header": {
            "state_id": "state-1", "service_instance_id": "service-1", "root_id": "root-1",
            "root_generation": 1, "resource_key": "desktop", "resource_epoch": 1, "lane": "visual"},
            "geometry": {"image_width_px": 1, "image_height_px": 1},
            "focused_window": {"root_id": "root-1"}, "root_bounds": {"x": 0, "y": 0}}
        self.clients.observe_computer = AsyncMock(return_value=original)
        baseline = await runner._target_state()
        repainted = deepcopy(original)
        repainted["screenshot"] = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4DwABAQEAsTj2FAAAAABJRU5ErkJggg=="
        self.clients.observe_computer.return_value = repainted
        self.assertEqual(await runner._target_state(), baseline)
