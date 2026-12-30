# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Role-specific step ledger: compact context without losing access to observations."""
import json
import re
import unittest

import httpx2
from pydantic_ai import ModelRetry, RunUsage
from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart

from noca_agent.clients import ServiceClients
from noca_agent.executor import ExecutionResult, Observation, StepOutput
from noca_agent.ledger import BRIEF, EVIDENCE, dependencies, ledger, record, step_details
from noca_agent.planner import Plan
from noca_agent.store import decode_result, encode_result
import test_orchestrator
from test_planner import step


def result(step_id, *, status="completed", observations=5, evidence=(0,), size=5000, **output):
    observed = [Observation(f"{step_id}-o{i}", "terminal", f"c{i}", {"output": f"{step_id}{i}" + "x" * size},
                            arguments={"command": "run"}) for i in range(observations)]
    out = StepOutput(status="completed" if status == "completed" else "failed", conclusion="done",
                     evidence=[observed[i].id for i in evidence], **output)
    return ExecutionResult(step_id, "terminal_use", status, out, None, [], RunUsage(), 1, observed)


class LedgerUnitTests(unittest.TestCase):
    def test_detail_levels_bound_payloads_and_keep_evidence(self):
        r = result("a")
        full, dependency, summary = (record(r, None, d) for d in ("full", "dependency", "summary"))
        self.assertEqual(len(full["observations"]), 5)
        self.assertGreater(len(full["observations"][0]["result"]["output"]), 5000)
        # A dependency keeps its evidence in detail and its final observations briefly.
        self.assertEqual([o["id"] for o in dependency["observations"]], ["a-o0", "a-o2", "a-o3", "a-o4"])
        self.assertEqual(dependency["omitted_observations"], 1)
        self.assertLess(len(dependency["observations"][0]["result"]), EVIDENCE + 60)
        self.assertGreater(len(dependency["observations"][0]["result"]), BRIEF + 60)
        self.assertLess(len(dependency["observations"][1]["result"]), BRIEF + 60)
        # A summary keeps only cited evidence, briefly, and counts what it left out.
        self.assertEqual([o["id"] for o in summary["observations"]], ["a-o0"])
        self.assertLess(len(summary["observations"][0]["result"]), BRIEF + 60)
        self.assertEqual(summary["omitted_observations"], 4)
        self.assertLess(len(json.dumps(summary)), len(json.dumps(full)) / 10)

    def test_terminal_truncation_survives_shortening_of_direct_and_polled_results(self):
        r = result("a", observations=4, evidence=(0, 1, 2, 3))
        direct, poll, complete, other = r.observations
        direct.result.update(output_truncated=True, output_tail="y" * 3000 + "final error")
        poll.result = {"status": "completed", "result": direct.result}
        complete.result["output_truncated"] = False
        other.tool, other.result = "browser", direct.result
        for detail, budget in (("summary", BRIEF), ("dependency", EVIDENCE)):
            with self.subTest(detail=detail):
                entries = record(r, None, detail)["observations"]
                for entry in entries[:2]:
                    self.assertNotIn("output_truncated", entry["result"])
                    self.assertIs(entry["output_truncated"], True)
                    self.assertTrue(entry["output_tail"].endswith("final error"))
                    self.assertLessEqual(len(entry["result"]) + len(entry["output_tail"]), budget + 60)
                for entry in entries[2:]:
                    self.assertNotIn("output_truncated", entry)
                    self.assertNotIn("output_tail", entry)
        full = record(r, None, "full")["observations"]
        self.assertEqual(len(full[1]["result"]["result"]["output"]), 4096)
        self.assertTrue(full[1]["result"]["result"]["output_tail"].endswith("final error"))
        self.assertIn("gap", full[1]["notice"])
        self.assertEqual(full[3]["result"], other.result)
        self.assertGreater(len(poll.result["result"]["output"]), 4096)

    def test_failed_step_keeps_its_latest_observations(self):
        summary = record(result("f", status="failed", observations=6, evidence=()), None, "summary")
        self.assertEqual([o["id"] for o in summary["observations"]], ["f-o3", "f-o4", "f-o5"])

    def test_loaded_skills_are_listed_by_name_without_their_text(self):
        r = result("s", observations=2)
        r.observations.append(Observation("s-skill", "load_capability", "c9",
                                          {"instructions": "# Skill: media-conversion\n" + "y" * 3000},
                                          arguments={"id": "media-conversion"}))
        for detail in ("full", "dependency", "summary"):
            with self.subTest(detail=detail):
                entry = record(r, None, detail)
                self.assertEqual(entry["skills_loaded"], ["media-conversion"])
                self.assertNotIn("s-skill", json.dumps(entry["observations"]))
        # The tail of a dependency still shows the step's last real observations.
        self.assertEqual([o["id"] for o in record(r, None, "dependency")["observations"]], ["s-o0", "s-o1"])
        self.assertNotIn("skills_loaded", record(result("t"), None, "summary"))

    def test_handoff_fields_reach_the_ledger_and_old_results_still_decode(self):
        r = result("a", state="report.xlsx open in Calc, saved", facts=["Total is in D14 (a-o0)"])
        entry = ledger([r], {"a": step("a")})[0]
        self.assertEqual(entry["output"]["state"], "report.xlsx open in Calc, saved")
        self.assertEqual(entry["output"]["facts"], ["Total is in D14 (a-o0)"])
        self.assertEqual(entry["description"], step("a")["description"])
        old = json.loads(encode_result(result("b")))
        for key in ("state", "facts"):
            del old["output"][key]
        decoded = decode_result(json.dumps(old))
        self.assertEqual((decoded.output.state, decoded.output.facts), ("", []))

    def test_dependencies_are_transitive(self):
        plan = Plan.model_validate({"steps": [step("a"), step("b", ["a"]), step("c", ["b"]), step("d")]})
        self.assertEqual(dependencies(plan, "c"), {"a", "b"})
        self.assertEqual(dependencies(plan, "d"), set())
        self.assertEqual(dependencies(None, "c"), set())

    def test_step_details_pages_full_observations(self):
        r = result("a", observations=3, size=7000)
        prior = {"a": r.observations}

        def read(*args):
            pages, offset = [], 0
            while offset is not None:
                page = step_details(prior, *args, offset=offset)
                pages.append(page["content"])
                offset = page["next_offset"]
            return len(pages), json.loads("".join(pages))
        count, everything = read("a")
        self.assertGreater(count, 2)
        self.assertEqual(everything[2]["result"]["output"], r.observations[2].result["output"])
        count, one = read("a", "a-o1")
        self.assertEqual([o["id"] for o in one], ["a-o1"])
        self.assertEqual(one[0]["result"]["output"], r.observations[1].result["output"])
        for args in (("missing",), ("a", "a-o9"), ("a", None, 10**9)):
            with self.assertRaises(ModelRetry):
                step_details(prior, *args)


class LedgerOrchestrationTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_orchestrator.OrchestratorTests.asyncSetUp
    planning = test_orchestrator.OrchestratorTests.planning
    run_task = test_orchestrator.OrchestratorTests.run_task

    async def executing(self, messages, info):
        prompt = next(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart))
        name = re.search(r"\nStep ([^:]+):", prompt).group(1)
        returns = [p for m in messages for p in m.parts if type(p).__name__ == "ToolReturnPart"]
        observed = [p.content["observation_id"] for p in returns if p.tool_name == "terminal"
                    and isinstance(p.content, dict) and "observation_id" in p.content]
        if len(returns) >= 3:
            return ModelResponse(parts=[ToolCallPart("terminate", {
                "status": "completed", "conclusion": "checked", "evidence": observed[-1:],
                "state": f"{name} left the shell in /work", "facts": [f"{name} wrote /work/{name}.txt"]})])
        if not returns:
            self.executed.append(name)
            self.contexts.append(prompt)
        if name == "c" and len(returns) == 2:
            first_a = self.store.latest_result("t", "a").observations[0].id
            return ModelResponse(parts=[ToolCallPart("step_details", {"step_id": "a", "observation_id": first_a})])
        return ModelResponse(parts=[ToolCallPart("terminal", {"command": "run", "shell_command": "echo " + name})])

    async def test_each_role_sees_its_own_view_across_replans(self):
        long_output = "y" * 20000

        async def service(request):
            return httpx2.Response(200, json={"success": True, "return_code": 0, "output": long_output})
        await self.clients.aclose()
        self.clients = ServiceClients(self.settings, transport=httpx2.MockTransport(service))
        self.addAsyncCleanup(self.clients.aclose)
        assessed, planned, details = [], [], []
        planning = self.planning

        async def spying(messages, info):
            data = json.loads(next(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart)))
            (planned if any(t.name == "propose_plan" for t in info.output_tools) else assessed).append(data["context"])
            return await planning(messages, info)
        self.planning = spying
        original = self.executing

        async def executing(messages, info):
            details.extend(p.content for m in messages for p in getattr(m, "parts", [])
                           if type(p).__name__ == "ToolReturnPart" and p.tool_name == "step_details")
            return await original(messages, info)
        self.executing = executing
        self.gap = True
        self.plans = [{"steps": [step("a"), step("b")]},
                      {"steps": [{**step("a"), "reuse": True}, {**step("b"), "reuse": True}, step("c", ["a"])]}]
        final = await self.run_task()
        self.assertEqual(final["status"], "succeeded", final["final"])
        self.assertEqual(self.executed, ["a", "b", "c"])

        context_c = json.loads(self.contexts[2].split("Task context:\n", 1)[1].rsplit("\n\nStep ", 1)[0])
        entries = {e["step_id"]: e for e in context_c["results"]}
        # The executor of c gets its dependency's evidence in detail and only a brief of b.
        self.assertEqual(entries["a"]["output"]["facts"], ["a wrote /work/a.txt"])
        self.assertEqual(entries["a"]["output"]["state"], "a left the shell in /work")
        self.assertTrue(any(len(o["result"]) > EVIDENCE for o in entries["a"]["observations"]))
        self.assertTrue(all(len(o["result"]) < BRIEF + 60 for o in entries["b"]["observations"]))
        self.assertEqual(entries["b"]["omitted_observations"], 2)
        self.assertNotIn(long_output, self.contexts[2])
        # It can still read the full observation on demand.
        self.assertIn(long_output[:5000], str(details[0]["result"]))
        # That read is history, so it is never eligible as c's own evidence.
        from noca_agent.orchestrator import eligible_evidence
        c = self.store.latest_result("t", "c")
        read = [o.id for o in c.observations if o.tool == "step_details"]
        self.assertTrue(read)
        self.assertFalse(set(read) & set(eligible_evidence({"c": c})["c"]))
        # The assessor keeps full observations for every step it may cite.
        last = {e["step_id"]: e for e in assessed[-1]["results"]}
        self.assertEqual(set(last), {"a", "b", "c"})
        self.assertTrue(all(o.get("call_id") and o["result"]["output"] == long_output
                            for e in last.values() for o in e["observations"] if o["tool"] == "terminal"))
        # The planner sees compact records only.
        self.assertNotIn(long_output, json.dumps(planned[-1]))
        self.assertEqual({e["step_id"] for e in planned[-1]["results"]}, {"a", "b"})


if __name__ == "__main__":
    unittest.main()
