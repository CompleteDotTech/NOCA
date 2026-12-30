# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Offline tests for the OSWorld run report: python3 -m unittest discover -s .github/scripts/osworld_report"""
from __future__ import annotations

import csv
import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import failure_analysis as fa  # noqa: E402
import osworld_report as rep  # noqa: E402
from run_data import load_run, model_family_version  # noqa: E402

SETTINGS = """# Launch settings 2026-11-21T00:14:57Z (secrets removed)
run=weekly-2.1-full-astra-20261121T001456Z-7f1d40e
agent_folder=/home/ubuntu/osworld/weekly-2.1/results_noca/agent-noca-7f1d40e
agent_version: agent: NVIDIA/NOCA osworld-2.1-astra-run 7f1d40e3092d961e2f4ea56e973a675d43833c90
agent_version: skills packaged: 17
extra_env=scripts/launch/astra.env
driver_args=--max-predictions 500 --task-minutes 900 --episode-minutes 930 --harness-retries 3 --concurrency 12 --max-attempts 1
NOCA_ACCESSIBILITY=1
NOCA_TERMINAL=1
NOCA_AGENT_MODELS__PLANNER__MODEL=openai/openai/gpt-6.2-astra
NOCA_AGENT_MODELS__PLANNER__REASONING_EFFORT=xhigh
NOCA_AGENT_MODELS__PLANNER__MAX_OUTPUT_TOKENS=128000
NOCA_AGENT_MODELS__PLANNER__STREAM=true
NOCA_AGENT_MODELS__COMPUTER_USE__MODEL=openai/openai/gpt-6.2-astra
NOCA_AGENT_MODELS__COMPUTER_USE__REASONING_EFFORT=high
NOCA_REF=osworld-2.1-astra-run
NOCA_SHA=7f1d40e3092d961e2f4ea56e973a675d43833c90
OSWORLD_AGENT_MODEL=astra
OSWORLD_EVAL_MODEL_NAME=aws/anthropic/claude-opus-4-5
OSWORLD_USER_SIM_MODEL=azure/openai/gpt-4.1
OSWORLD_MAX_PREDICTIONS=500
"""
UPDATES = """00:14:58 STARTED 108 tasks, concurrency 12
02:45:10 HARNESS ERROR tasks 015: GatewayRateLimit; rerunning (not counted)
06:33:54 RATE LIMITED: 260 gateway 429 retries in the last 10 min across 12 running tasks (alert at 100); concurrency 12
08:20:19 HARNESS ERROR tasks 025: Task025EvaluationError; gave up after 4 tries; needs manual rerun
23:45:49 TASK DONE [3/3] tasks 108 score=0.9375 predictions=478
00:10:00 ALL DONE: pass@1 1/3, pass@2 1/3
"""


def make_run(base: Path, name: str = "weekly-2.1-full-astra-20261121T001456Z-7f1d40e",
             scores: dict | None = None) -> Path:
    root = base / "results_noca" / name
    (root / "launch").mkdir(parents=True)
    (root / "launch" / "settings-20261121T001457Z.txt").write_text(SETTINGS)
    (root / "updates.log").write_text(UPDATES)
    scores = scores if scores is not None else {"012": "1.0", "014": "0.26", "025": ""}
    (root / "tasks.json").write_text(json.dumps({"tasks": list(scores)}))
    with open(root / "results.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["task_id", "domain", "attempt1_score", "attempt1_predictions",
                                           "attempt1_outcome", "attempt1_minutes", "harness_reruns",
                                           "attempt1_log", "instruction"])
        w.writeheader()
        for task, score in scores.items():
            task_dir = root / "runs-a1" / f"{task}-a1" / "t" / "tasks" / task
            task_dir.mkdir(parents=True)
            (task_dir / "worker.log").write_text(
                "INFO Prediction 129: 0 desktop actions; status=succeeded\n"
                f"INFO grader check A: FAIL expected x got y\ntasks/{task}: score={score or 0}\n")
            w.writerow({"task_id": task, "domain": "tasks", "attempt1_score": score, "attempt1_predictions": "129",
                        "attempt1_outcome": "scored", "attempt1_minutes": "30.9", "harness_reruns": "0",
                        "attempt1_log": str(task_dir / "worker.log"), "instruction": f"Do task {task}."})
    return root


class RunDataTests(unittest.TestCase):
    def test_model_family_version(self):
        self.assertEqual(model_family_version("aws/anthropic/bedrock-claude-opus-5-5"), ("opus", "5.5"))
        self.assertEqual(model_family_version("openai/openai/gpt-6.2-astra"), ("astra", "6.2"))
        self.assertEqual(model_family_version("", "opus"), ("opus", ""))

    def test_load_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = load_run(make_run(Path(tmp)), "2.1")
        self.assertEqual(run.report_name, "osworld2.1_astra6.2_xhigh_2026-11-21")
        self.assertEqual(run.model_label, "GPT 6.2 Astra")
        self.assertEqual(run.passes, 1)
        self.assertAlmostEqual(run.mean, (1 + 0.26) / 3)
        self.assertTrue(run.finished)
        self.assertEqual(run.gave_up, ["025"])
        self.assertEqual([e.task for e in run.harness_events], ["015", "025"])
        self.assertEqual(run.rate_limit_alerts, 1)
        self.assertEqual(run.rate_limit_peak, (260, "06:33"))
        # 23:45 then 00:10 crosses midnight: the run ends on the next day.
        self.assertEqual(run.end.isoformat(), "2026-11-22T00:10:00+00:00")

    def test_older_run_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = load_run(make_run(Path(tmp), name="full-thinking-v1-bb61da0-20261110T205143Z"), "1.0")
        self.assertEqual((run.mode, run.start.isoformat()), ("full", "2026-11-10T20:51:43+00:00"))
        self.assertEqual(run.agent_sha, "7f1d40e3092d961e2f4ea56e973a675d43833c90")  # from the settings snapshot

    def test_pass_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = load_run(make_run(Path(tmp), scores={"075": "0.9999999999999999", "084": "0.99999"}), "2.1")
        self.assertEqual([t.task_id for t in run.tasks if t.passed], ["075"])

    def test_nonfinite_csv_cells_are_missing_and_later_rows_still_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_run(Path(tmp), scores={"012": "", "014": "1"})
            (root / "results.csv").write_text(
                "task_id,attempt1_score,attempt1_predictions,attempt1_minutes,harness_reruns\n"
                "012,+Inf,NaN,1e999,-Infinity\n"
                "014,1,12.0,3.5,2\n"
            )
            run = load_run(root, "2.1")
        missing, valid = run.tasks
        self.assertEqual((missing.score, missing.predictions, missing.minutes, missing.harness_reruns),
                         (None, None, None, 0))
        self.assertEqual((valid.score, valid.predictions, valid.minutes, valid.harness_reruns), (1, 12, 3.5, 2))
        self.assertEqual(run.scored, [valid])
        self.assertEqual((run.passes, run.mean), (1, 0.5))


class ReportTests(unittest.TestCase):
    def test_nonfinite_scores_cannot_add_passes_or_corrupt_the_report(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rep, "BUCKET", ""):
            root = make_run(Path(tmp), scores={"012": "NaN", "014": "inf", "025": "0.75"})
            out = Path(tmp) / "out"
            rep.main(["--benchmark", "2.1", "--run-dir", str(root), "--out-dir", str(out), "--no-analysis"])
            data = json.loads(next(out.glob("*.json")).read_text())
        self.assertEqual(data["scores"], {"012": None, "014": None, "025": 0.75})
        self.assertEqual((data["pass"], data["tasks"], data["mean"]), (0, 3, 0.25))

    def test_previous_entry_is_latest_full_run_of_same_benchmark(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = load_run(make_run(Path(tmp)), "2.1")
        index = [
            {"run": "a", "benchmark": "2.1", "mode": "full", "start": "2026-10-20T03:18:52+00:00", "report": "a"},
            {"run": "b", "benchmark": "2.1", "mode": "full", "start": "2026-11-19T23:46:36+00:00", "report": "b"},
            {"run": "c", "benchmark": "1.0", "mode": "full", "start": "2026-11-20T00:00:00+00:00", "report": "c"},
            {"run": "d", "benchmark": "2.1", "mode": "full", "start": "2026-11-30T00:00:00+00:00", "report": "d"},
        ]
        for entry in index:
            entry["evaluation_models"] = rep.evaluation_models(run)
        self.assertEqual(rep.previous_entry(index, run)["run"], "b")

    def test_evaluation_models_define_the_21_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_run(Path(tmp))
            run = load_run(root, "2.1")
            fixed = load_run(root, "1.0")
        earlier = {"run": "baseline", "mode": "full", "benchmark": "2.1", "start": "2026-10-01"}
        legacy = dict(earlier, evaluation_models=rep.evaluation_models(run))
        run.settings.update(OSWORLD_AGENT_MODEL="astra-openrouter", OSWORLD_EVAL_MODEL_NAME="openai/gpt-6.2-sol",
                            OSWORLD_USER_SIM_MODEL="openai/gpt-6.1-terra")
        models = {"judge": "openai/gpt-6.2-sol", "simulator": "openai/gpt-6.1-terra"}
        index = [earlier, legacy, dict(earlier, evaluation_models=dict(models, judge="other")),
                 dict(earlier, evaluation_models=dict(models, simulator="other"))]
        self.assertIsNone(rep.previous_entry(index, run))
        compatible = dict(earlier, evaluation_models=models)
        self.assertEqual(rep.previous_entry(index + [compatible], run), compatible)
        del run.settings["OSWORLD_USER_SIM_MODEL"]
        self.assertIsNone(rep.previous_entry([earlier], run))
        old_10 = dict(earlier, benchmark="1.0")
        self.assertEqual(rep.previous_entry([old_10], fixed), old_10)

    def test_render_has_every_section_and_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = load_run(make_run(Path(tmp)), "2.1")
            scores = {t.task_id: t.score for t in run.tasks}
            prev = {"run": "weekly-2.1-full-20261119T234636Z-c15bb5c", "model_label": "Opus 5.5",
                    "start": "2026-11-19T23:46:36+00:00"}
            findings = {"014": {"status": "analysed", "category": "agent_error", "confidence": "high",
                                "summary": "Rewrote the template sentence.", "fix": "Fill placeholders in place.",
                                "vs_previous": "Opus kept the template."}}
            md = rep.render(run, scores, prev, {"012": 1.0, "014": 0.84, "025": 0.0}, findings,
                            {"025": {"score": 0, "note": "grading failed"}}, "https://example/run/1")
        for heading in ["## Result", "## Models", "## Agent", "## Task set", "## Environment", "## Settings",
                        "## Scoring rules", "## Commands", "## Known failures"]:
            self.assertIn(heading, md)
        self.assertIn("# OSWorld 2.1: NOCA full run on GPT 6.2 Astra, Nov 21, 2026", md)
        self.assertIn("| This run (GPT 6.2 Astra) | 1 / 3 | 42.0% |", md)
        self.assertIn("| Previous run (Opus 5.5) | 1 / 3 | 61.3% |", md)
        self.assertIn("**Worse on 1 tasks** (-0.58 points): 014 0.84 → 0.26.", md)
        self.assertIn("Rewrote the template sentence. Against the previous run: Opus kept the template.", md)
        self.assertIn("**025: counted as 0.** grading failed", md)
        self.assertIn("| `openai/openai/gpt-6.2-astra` | xhigh | 128000 | yes |", md)

    def test_skills_disabled_in_frozen_build_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = load_run(make_run(Path(tmp)), "2.1")
            self.assertTrue(rep.skills_enabled(run))
            build = Path(tmp) / "agent" / "noca_agent"
            build.mkdir(parents=True)
            (build / "config.py").write_text("class SkillSettings(SettingsModel):\n    enabled: bool = False\n")
            run.settings["agent_folder"] = str(build.parent)
            self.assertFalse(rep.skills_enabled(run))
            scores = {t.task_id: t.score for t in run.tasks}
            self.assertIn("disabled for this run", rep.render(run, scores, None, {}, {}, {}, ""))

    def test_redact(self):
        self.assertEqual(rep.redact("key nvapi-abcdefghijklmnopqrstuvwxyz0123 and 0123456789abcdef0123456789abcdef01234567"),
                         "key [redacted] and [redacted]")
        self.assertEqual(rep.cell("a | b\nc"), "a \\| b c")

    def test_grader_output_is_after_status_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = load_run(make_run(Path(tmp)), "2.1")
            out = rep.grader_output(run.tasks[1])
        self.assertTrue(out.startswith("INFO grader check A: FAIL"))
        self.assertNotIn("status=succeeded", out)

    def test_smoke_runs_get_no_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_run(Path(tmp), name="weekly-2.1-smoke-20261117T010108Z-2a00244")
            out = Path(tmp) / "out"
            with mock.patch.object(rep, "read_index") as read_index:
                self.assertEqual(rep.main(["--benchmark", "2.1", "--run-dir", str(root), "--out-dir", str(out)]), 0)
            read_index.assert_not_called()
            self.assertFalse(out.exists())

    def test_publish_requires_bucket(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rep, "BUCKET", ""), \
                mock.patch.object(rep.argparse.ArgumentParser, "error", side_effect=ValueError) as error:
            root = make_run(Path(tmp))
            with self.assertRaises(ValueError):
                rep.main(["--benchmark", "2.1", "--run-dir", str(root), "--out-dir", tmp, "--publish"])
            self.assertIn("OSWORLD_REPORT_BUCKET", error.call_args.args[0])

    def test_publish_uses_configured_bucket_for_reports_and_index(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rep, "BUCKET", "s3://test"), \
                mock.patch.object(rep, "s3_read", return_value=None), mock.patch.object(rep, "s3_write") as write:
            root = make_run(Path(tmp))
            rep.main(["--benchmark", "2.1", "--run-dir", str(root), "--out-dir", tmp, "--publish", "--no-analysis"])
            uris = [call.args[0] for call in write.call_args_list]
            self.assertEqual(len(uris), 4)
            self.assertTrue(all(uri.startswith("s3://test/") for uri in uris))
            self.assertIn(f"s3://test/results/{root.name}/REPORT.md", uris)
            self.assertEqual(uris[-1], "s3://test/reports/index.jsonl")

    def test_main_writes_report_without_analysis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_run(Path(tmp))
            out = Path(tmp) / "out"
            with mock.patch.object(rep, "BUCKET", ""), mock.patch.object(rep.subprocess, "run") as command:
                rep.main(["--benchmark", "2.1", "--run-dir", str(root), "--out-dir", str(out), "--no-analysis"])
                command.assert_not_called()
            data = json.loads((out / "osworld2.1_astra6.2_xhigh_2026-11-21.json").read_text())
            md = (out / "osworld2.1_astra6.2_xhigh_2026-11-21.md").read_text()
        self.assertEqual((data["pass"], data["tasks"]), (1, 3))
        self.assertIn("### Harness gave up (needs a decision) (1)", md)
        self.assertIn("**025: needs a decision.**", md)


class ToolTests(unittest.TestCase):
    def test_paths_outside_roots_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tools = fa.Tools([Path(tmp)])
            self.assertIn("outside the folders", tools.run("read_file", {"path": "/etc/passwd"}))
            self.assertIn("outside the folders", tools.run("list_dir", {"path": f"{tmp}/../"}))

    def test_read_document_docx_and_xlsx(self):
        with tempfile.TemporaryDirectory() as tmp:
            docx, xlsx = Path(tmp) / "a.docx", Path(tmp) / "b.xlsx"
            w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            with zipfile.ZipFile(docx, "w") as z:
                z.writestr("word/document.xml", f'<w:document xmlns:w="{w}"><w:body><w:p><w:r><w:t>Hello</w:t></w:r>'
                                                f'</w:p><w:p><w:r><w:t>World</w:t></w:r></w:p></w:body></w:document>')
            s = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
            with zipfile.ZipFile(xlsx, "w") as z:
                z.writestr("xl/sharedStrings.xml", f'<sst xmlns="{s}"><si><t>Close</t></si></sst>')
                z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{s}"><sheetData><row r="1">'
                                                       f'<c r="A1" t="s"><v>0</v></c><c r="B1" s="3"><v>-0.1109</v></c>'
                                                       f'</row></sheetData></worksheet>')
            tools = fa.Tools([Path(tmp)])
            self.assertEqual(tools.run("read_document", {"path": str(docx)}), "Hello\nWorld")
            self.assertIn("B1=-0.1109  [style 3]", tools.run("read_document", {"path": str(xlsx)}))
            self.assertIn("A1=Close", tools.run("read_document", {"path": str(xlsx)}))

    def test_sqlite_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "tasks.sqlite3"
            con = sqlite3.connect(db)
            con.execute("create table steps(id text, result text)")
            con.execute("insert into steps values ('s1', '{}')")
            con.commit()
            con.close()
            tools = fa.Tools([Path(tmp)])
            self.assertIn("s1", tools.run("sqlite_query", {"db": str(db), "sql": "select id from steps"}))
            self.assertIn("only one SELECT", tools.run("sqlite_query", {"db": str(db), "sql": "delete from steps"}))
            self.assertIn("only one SELECT", tools.run("sqlite_query", {"db": str(db),
                                                                        "sql": "select 1; drop table steps"}))
            self.assertIn("error", tools.run("sqlite_query", {"db": str(db),
                                                              "sql": "with x as (select 1) insert into steps values (1,2)"}))


class AnalysisLoopTests(unittest.TestCase):
    def _ctx(self, tmp: Path) -> fa.TaskContext:
        (tmp / "worker.log").write_text("grader: FAIL\n")
        return fa.TaskContext(label="014", task_id="014", instruction="x", score=0.26, previous_score=0.84,
                              previous_model="Opus 5.5", predictions=129, outcome="scored", task_dir=tmp,
                              previous_task_dir=None, grader_paths=[], grader_output="FAIL")

    def test_loop_calls_tools_then_submits(self):
        def call(name, args, i):
            return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}}],
                "usage": {"total_tokens": 1000}}

        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(Path(tmp))
            gw = mock.Mock()
            gw.chat.side_effect = [
                call("read_file", {"path": str(Path(tmp) / "worker.log")}, 1),
                call("submit_finding", {"category": "agent_error", "confidence": "high", "lost_on": "quote",
                                        "cause": "rewrote", "summary": "Rewrote the template.", "fix": "x"}, 2)]
            budget = fa.Budget(10_000)
            finding = fa.analyse_task(ctx, gw, budget)
        self.assertEqual(finding["status"], "analysed")
        self.assertEqual(finding["category"], "agent_error")
        self.assertEqual(budget.left, 8_000)
        messages = gw.chat.call_args_list[1].args[0]  # the same list object, so it holds the whole exchange
        tool_reply = next(m for m in messages if m["role"] == "tool")
        self.assertEqual(tool_reply["tool_call_id"], "c1")
        self.assertIn("grader: FAIL", tool_reply["content"])

    def test_budget_stops_analysis(self):
        with tempfile.TemporaryDirectory() as tmp:
            finding = fa.analyse_task(self._ctx(Path(tmp)), mock.Mock(), fa.Budget(0))
        self.assertEqual(finding, {"status": "not_analysed", "reason": "token budget used up"})


if __name__ == "__main__":
    unittest.main()
