#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Write the report of one full OSWorld 1.0 or 2.1 run: osworld<benchmark>_<model><version>_<effort>_<date>.md.

The report documents the model versions, task set, environment, settings, scoring rules and commands
behind the run's result, compares it task by task with the latest earlier full run of the same
benchmark and evaluation models (any agent), and explains every task below 1.0 with an LLM failure analysis.

Usage (on the runner host, after the run):
  osworld_report.py --benchmark 2.1 --run-dir ~/osworld/weekly-2.1/results_noca/<run> \
      --out-dir <dir> [--publish] [--no-analysis] [--github-run-url URL]

Runs are found through s3://<bucket>/reports/index.jsonl, one line per reported full run. Each
report is published as <name>.md and <name>.json under s3://<bucket>/reports/ (outside the run
folders' expiry rules) and as REPORT.md in the run's own S3 folder. Counting decisions for a run
(scores that should not count as is) live in the run's S3 folder as decisions.json:
  {"025": {"score": 0, "note": "grading failed 4 times; counted as 0"}}
Re-running this script applies them and replaces the run's report and index line.
Needs only the Python standard library and the aws CLI (for --publish).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from failure_analysis import CATEGORIES, TaskContext, analyse_all, gateway_from_env, redact  # noqa: E402
from run_data import Run, TaskResult, load_run  # noqa: E402

BUCKET = os.environ.get("OSWORLD_REPORT_BUCKET", "").rstrip("/")
RUN_PREFIX = {"1.0": "results/osworld-1.0", "2.1": "results"}


def cell(text: str) -> str:
    return redact(str(text)).replace("|", "\\|").replace("\n", " ").strip()


def fmt(score: float | None) -> str:
    if score is None:
        return "n/a"
    return f"{score:.4f}".rstrip("0").rstrip(".") if score not in (0, 1) else f"{score:g}"


# ---- S3 index and decisions -------------------------------------------------------------------

def s3_read(uri: str) -> str | None:
    if not BUCKET:
        return None
    proc = subprocess.run(["aws", "s3", "cp", "--only-show-errors", uri, "-"], capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else None


def s3_write(uri: str, path: Path) -> None:
    subprocess.run(["aws", "s3", "cp", "--only-show-errors", str(path), uri], check=True)


def read_index() -> list[dict]:
    text = s3_read(f"{BUCKET}/reports/index.jsonl") or ""
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def evaluation_models(run: Run) -> dict[str, str] | None:
    """OSWorld 1.0 uses fixed graders. For 2.1 both models can affect the outcome."""
    if run.benchmark == "1.0":
        return None
    return {"judge": run.settings.get("OSWORLD_EVAL_MODEL_NAME", ""),
            "simulator": run.settings.get("OSWORLD_USER_SIM_MODEL", "")}


def previous_entry(index: list[dict], run: Run) -> dict | None:
    """Compare across agents only when the benchmark and evaluation models match."""
    models = evaluation_models(run)
    if models and not all(models.values()):
        return None
    earlier = [e for e in index if e.get("benchmark") == run.benchmark and e.get("mode") == "full"
               and e.get("evaluation_models") == models
               and e.get("run") != run.name and e.get("start", "") < run.start.isoformat()]
    return max(earlier, key=lambda e: e["start"], default=None)


def run_s3(run: Run) -> str:
    if not BUCKET:
        return str(run.root)
    return f"{BUCKET}/{RUN_PREFIX[run.benchmark]}/{run.name}"


def skills_enabled(run: Run) -> bool:
    """False when the run's settings or its frozen agent build turn skills off ([skills] enabled = false)."""
    if run.settings.get("NOCA_AGENT_SKILLS__ENABLED", "").strip().lower() in ("false", "0", "no"):
        return False
    folder = run.settings.get("agent_folder")
    config = Path(folder) / "noca_agent" / "config.py" if folder else None
    if config and config.exists():
        m = re.search(r"class SkillSettings\b.*?\n\s+enabled: bool = (True|False)", config.read_text(), re.S)
        return not (m and m.group(1) == "False")
    return True


def read_decisions(run: Run, local: Path | None) -> dict[str, dict]:
    text = local.read_text() if local and local.exists() else s3_read(f"{run_s3(run)}/decisions.json")
    return json.loads(text) if text else {}


# ---- grader output and previous-run folders ------------------------------------------------------

def grader_output(task: TaskResult, max_lines: int = 120) -> str:
    """The grader's log lines: everything in worker.log after the agent's final status line."""
    if not task.log or not task.log.exists():
        return ""
    lines = task.log.read_text(errors="replace").splitlines()
    start = max((i for i, l in enumerate(lines) if re.search(r"status=(succeeded|failed|infeasible)", l)), default=-1)
    tail = [l for l in lines[start + 1:] if not re.search(r"VNC Web Access|remote desktop access|^\s*$", l)]
    return redact("\n".join(l[:400] for l in tail[-max_lines:]))


def grader_paths(run: Run, task: TaskResult, harness: Path) -> list[Path]:
    if run.benchmark == "2.1":
        paths = [harness / "evaluation_examples" / "task_class" / f"task_{task.task_id}.py"]
    else:
        paths = [harness / "evaluation_examples" / "examples" / task.domain / f"{task.task_id}.json",
                 harness / "desktop_env" / "evaluators"]
    return [p for p in paths if p.exists()]


def previous_task_dirs(run: Run, prev: dict | None, wanted: set[str], cache: Path) -> dict[str, Path]:
    """Task folders of the previous run for the wanted tasks: from this host when the run is still
    here, otherwise downloaded from its S3 folder into cache (without recordings and screenshots)."""
    if not prev:
        return {}
    root = run.root.parent / prev["run"]
    if (root / "results.csv").exists():
        try:
            return {t.task_id: t.task_dir for t in load_run(root, run.benchmark).tasks
                    if t.task_dir and t.task_id in wanted and t.task_dir.exists()}
        except (OSError, ValueError):
            return {}
    prev_s3 = f"{BUCKET}/{RUN_PREFIX[run.benchmark]}/{prev['run']}"
    local = cache / prev["run"]
    local.mkdir(parents=True, exist_ok=True)
    if subprocess.run(["aws", "s3", "cp", "--only-show-errors", f"{prev_s3}/results.csv", str(local / "results.csv")]).returncode:
        return {}
    dirs = {}
    with open(local / "results.csv", newline="") as fh:
        for row in csv.DictReader(fh):
            log = row.get("attempt1_log") or ""
            if row["task_id"] not in wanted or f"/{prev['run']}/" not in log:
                continue
            rel = log.split(f"/{prev['run']}/", 1)[1].rsplit("/", 1)[0]
            proc = subprocess.run(["aws", "s3", "sync", "--only-show-errors", f"{prev_s3}/{rel}", str(local / rel),
                                   "--exclude", "*.mp4", "--exclude", "*.webm", "--exclude", "*.png",
                                   "--exclude", "*.jpg", "--exclude", "*.sqlite3-shm"])
            if proc.returncode == 0 and (local / rel).exists():
                dirs[row["task_id"]] = local / rel
    return dirs


# ---- the report ----------------------------------------------------------------------------------

def setting(run: Run, key: str, default: str = "n/a") -> str:
    return run.settings.get(key) or default


def role_rows(run: Run) -> list[str]:
    rows = []
    for role, label in [("PLANNER", "Planner and final assessor"), ("COMPUTER_USE", "Executor (computer use)"),
                        ("DEFAULT", "Default (other agent calls)"), ("VISION", "Vision helpers and context summaries")]:
        p = f"NOCA_AGENT_MODELS__{role}__"
        model = run.settings.get(p + "MODEL")
        if not model:
            continue
        rows.append(f"| {label} | `{model}` | {setting(run, p + 'REASONING_EFFORT', 'none')} | "
                    f"{setting(run, p + 'MAX_OUTPUT_TOKENS')} | {'yes' if run.settings.get(p + 'STREAM') == 'true' else 'no'} |")
    return rows


def duration(run: Run) -> str:
    if not run.end:
        return f"started {run.start:%H:%M} UTC on {run.start:%b %d}"
    hours = (run.end - run.start).total_seconds() / 3600
    return f"{run.start:%H:%M} UTC on {run.start:%b %d} to {run.end:%H:%M} UTC on {run.end:%b %d} ({hours:.1f} h)"


def comparison(run: Run, scores: dict[str, float | None], prev: dict | None, prev_scores: dict) -> list[str]:
    if not prev:
        return ["No earlier full run with matching benchmark and evaluation settings was found in the report index."]
    same = [t for t in run.tasks if t.task_id in prev_scores]
    if not same:
        return [f"The previous run ({prev['run']}) shares no tasks with this one."]
    deltas = {t.task_id: (scores[t.task_id] or 0) - (prev_scores[t.task_id] or 0) for t in same}
    better = sorted((k for k, d in deltas.items() if d >= 0.005), key=lambda k: -deltas[k])
    worse = sorted((k for k, d in deltas.items() if d <= -0.005), key=lambda k: deltas[k])
    label = {t.task_id: t.label for t in run.tasks}
    n = len(same)
    now_mean = sum(scores[t.task_id] or 0 for t in same) / n
    prev_mean = sum(prev_scores[t.task_id] or 0 for t in same) / n
    now_pass = sum((scores[t.task_id] or 0) >= 1 - 1e-9 for t in same)
    prev_pass = sum((prev_scores[t.task_id] or 0) >= 1 - 1e-9 for t in same)

    def moves(keys: list[str]) -> str:
        return "; ".join(f"{label[k]} {fmt(prev_scores[k])} → {fmt(scores[k])}" for k in keys[:6])

    out = [f"Compared with the previous full run, `{prev['run']}` ({prev.get('model_label', '?')}, "
           f"{prev['start'][:10]}), on the {n} tasks both runs have:", "",
           "| | pass@1 | Mean |", "|---|---|---|",
           f"| This run ({run.model_label}) | {now_pass} / {n} | {now_mean:.1%} |",
           f"| Previous run ({prev.get('model_label', '?')}) | {prev_pass} / {n} | {prev_mean:.1%} |", "",
           f"- **Better on {len(better)} tasks** ({sum(deltas[k] for k in better):+.2f} points)"
           + (f": {moves(better)}." if better else "."),
           f"- **Worse on {len(worse)} tasks** ({sum(deltas[k] for k in worse):+.2f} points)"
           + (f": {moves(worse)}." if worse else "."),
           f"- **Within ±0.005 on the other {n - len(better) - len(worse)}.**"]
    return out


def failure_section(run: Run, scores: dict, prev_scores: dict, findings: dict, decisions: dict) -> list[str]:
    below = [t for t in run.tasks if (scores[t.task_id] if scores[t.task_id] is not None else 0) < 1 - 1e-9]
    if not below:
        return ["Every task scored 1.0."]
    by_cat: dict[str, list[TaskResult]] = {}
    for t in below:
        f = findings.get(t.task_id, {})
        cat = f.get("category") if f.get("status") == "analysed" else "not_analysed"
        if t.task_id in run.gave_up or (scores[t.task_id] is None and cat == "not_analysed"):
            cat = "harness_gave_up" if cat == "not_analysed" else cat
        by_cat.setdefault(cat, []).append(t)
    names = {**CATEGORIES, "not_analysed": "Not analysed"}
    order = [c for c in [*CATEGORIES, "not_analysed"] if c in by_cat]
    analysed = sum(1 for t in below if findings.get(t.task_id, {}).get("status") == "analysed")
    out = [f"{len(below)} tasks scored below 1.0. " + (
        f"{analysed} were analysed by an LLM agent that read each task's grader log and source, the files the "
        "grader collected and the agent's own trace, and compared with the previous run's trace where that run "
        "is still on the host." if analysed else "No LLM failure analysis was run for this report."), "",
           "| Cause | Tasks | Score lost |", "|---|---|---|"]
    for c in order:
        out.append(f"| {names[c]} | {len(by_cat[c])} | {sum(1 - (scores[t.task_id] or 0) for t in by_cat[c]):.2f} |")
    needs = [t for t in below if t.task_id in run.gave_up or findings.get(t.task_id, {}).get("needs_decision")]
    if needs or decisions:
        out += ["", "**Counting decisions:**"]
        for t in needs:
            if t.task_id not in decisions:
                out.append(f"- **{t.label}: needs a decision.** "
                           + cell(findings.get(t.task_id, {}).get("summary") or "The harness gave up on this task."))
        for task_id, d in decisions.items():
            out.append(f"- **{task_id}: counted as {fmt(d.get('score'))}.** {cell(d.get('note', ''))}")
    for c in order:
        out += ["", f"### {names[c]} ({len(by_cat[c])})", "",
                "| Task | Score | Previous | Why | Fix | Confidence |", "|---|---|---|---|---|---|"]
        for t in sorted(by_cat[c], key=lambda t: scores[t.task_id] or 0):
            f = findings.get(t.task_id, {})
            why = f.get("summary") or f.get("reason") or "No analysis."
            if f.get("vs_previous") and prev_scores.get(t.task_id) is not None \
                    and abs((prev_scores[t.task_id] or 0) - (scores[t.task_id] or 0)) >= 0.005:
                why += f" Against the previous run: {f['vs_previous']}"
            out.append(f"| {t.label} | {fmt(scores[t.task_id])} | {fmt(prev_scores.get(t.task_id))} | {cell(why)} | "
                       f"{cell(f.get('fix', ''))} | {f.get('confidence', '')} |")
    return out


def render(run: Run, scores: dict, prev: dict | None, prev_scores: dict, findings: dict, decisions: dict,
           github_run_url: str, harness: Path | None = None) -> str:
    s = run.settings
    harness = harness or run.root.parent.parent
    n, passes = run.total_tasks, sum((scores[t.task_id] or 0) >= 1 - 1e-9 for t in run.tasks)
    mean = sum(scores[t.task_id] or 0 for t in run.tasks) / n if n else 0
    headline = "**Success rate** (mean score, partial credit counted)" if run.benchmark == "1.0" else \
        "**Mean partial score** (average of the task scores)"
    skills = next((v.split(":", 1)[1].strip() for v in run.agent_version if v.startswith("skills packaged")), "n/a")
    unfinished = [t for t in run.tasks if scores[t.task_id] is None]
    lines = [
        f"# OSWorld {run.benchmark}: NOCA full run on {run.model_label}, {run.start:%b %d, %Y}", "",
        f"Run `{run.name}`" + (f", from GitHub Actions run {github_run_url}" if github_run_url else "") + ".",
        "", "This report was generated by `.github/scripts/osworld_report/osworld_report.py` after the run.", "",
        "## Result", "",
        "| Metric | Value |", "|---|---|",
        f"| {headline}, {n} tasks | **{mean:.1%}** |",
        f"| **pass@1** (task score = 1.0) | **{passes} / {n} = {passes / n:.1%}** |" if n else "",
    ]
    if not run.finished:
        lines.append(f"| Finished | **no**: {len(unfinished)} tasks have no score and count as 0 |")
    lines += [""] + comparison(run, scores, prev, prev_scores)
    if run.benchmark == "1.0":
        domains: dict[str, list[TaskResult]] = {}
        for t in run.tasks:
            domains.setdefault(t.domain, []).append(t)
        lines += ["", "### By domain", "", "| Domain | Tasks | Score |", "|---|---|---|"]
        lines += [f"| {d} | {len(ts)} | {sum(scores[t.task_id] or 0 for t in ts) / len(ts):.1%} |"
                  for d, ts in sorted(domains.items())]
    lines += [
        "", "## Models", "",
        "| Role | Model | Reasoning effort | Output cap | Streaming |", "|---|---|---|---|---|", *role_rows(run),
        f"| **Benchmark LLM judge** | `{setting(run, 'OSWORLD_EVAL_MODEL_NAME', 'none (fixed graders)')}` | | | |",
        f"| **Simulated user** | `{setting(run, 'OSWORLD_USER_SIM_MODEL', 'none')}` | | | |", "",
        f"- **Gateway:** `{setting(run, 'NOCA_AGENT_MODELS__PLANNER__BASE_URL')}`, chat API, context window "
        f"{setting(run, 'NOCA_AGENT_MODELS__PLANNER__CONTEXT_WINDOW')} tokens.",
        "", "## Agent", "",
        f"- **Build:** NOCA `{run.agent_ref or 'n/a'}` at **{run.agent_sha[:7]}**"
        + (f"; frozen build `{Path(s['agent_folder']).name}`" if s.get("agent_folder") else "") + ".",
        f"- **Skills packaged:** {skills}"
        + ("; **disabled for this run** (`[skills] enabled = false`), so the agent saw none of them"
           if not skills_enabled(run) else "")
        + ". Skills are general know-how for an application or kind of work "
        "(where settings live, reliable ways to do common operations, pitfalls, how to verify a result); "
        "they hold no task answers.",
        f"- **Tools:** terminal {'on' if s.get('NOCA_TERMINAL') == '1' else 'off'}; accessibility tree "
        f"{'on' if s.get('NOCA_ACCESSIBILITY') == '1' else 'off'}.",
        f"- **Agent limits:** context compaction at {setting(run, 'NOCA_AGENT_LIMITS__CONTEXT_COMPACTION_FRACTION')} "
        f"of the window; up to {setting(run, 'NOCA_AGENT_LIMITS__MAX_SUBSTEPS')} substeps; "
        f"{setting(run, 'NOCA_AGENT_LIMITS__MODEL_RETRIES')} model retries within "
        f"{setting(run, 'NOCA_AGENT_LIMITS__MODEL_RETRY_SECONDS')} s; request timeout "
        f"{setting(run, 'NOCA_AGENT_LIMITS__REQUEST_TIMEOUT_SECONDS')} s; prediction timeout "
        f"{setting(run, 'NOCA_PREDICTION_TIMEOUT_SECONDS')} s.",
        "", "## Task set", "",
        f"- **Tasks:** {n}" + (f", release `{s['OSWORLD_BENCHMARK_RELEASE']}`" if s.get("OSWORLD_BENCHMARK_RELEASE") else "")
        + " (the run folder's `tasks.json`).",
        "- **Grading:** " + ("upstream OSWorld evaluators, unchanged; no LLM judge and no simulated user."
                             if run.benchmark == "1.0" else
                             "each task's own grader (`evaluation_examples/task_class/task_NNN.py`): rule checks on "
                             "output files and app state, image and VLM checks, and LLM-judge checks."),
        "", "## Environment", "",
        f"- **Harness:** `{harness}` on the runner host"
        + (f", benchmark commit `{commit}`" if (commit := s.get("benchmark_commit", "").split(" ")[0]) not in ("", "unknown") else "") + ".",
        f"- **Task VMs:** AWS {setting(run, 'AWS_REGION')}, one VM per attempt, {setting(run, 'OSWORLD_AWS_ADDRESS_MODE', 'default')} "
        f"addressing, VM lifetime {setting(run, 'DEFAULT_TTL_MINUTES')} min.",
        f"- **Duration:** {duration(run)}.",
        f"- **Rate limiting:** {run.rate_limit_alerts} gateway rate-limit alerts"
        + (f", peak {run.rate_limit_peak[0]} retries per 10 minutes at {run.rate_limit_peak[1]} UTC" if run.rate_limit_peak else "") + ".",
        "", "## Settings", "", "| Setting | Value |", "|---|---|",
        f"| Driver arguments | `{setting(run, 'driver_args')}` |",
        f"| Step budget | {setting(run, 'OSWORLD_MAX_PREDICTIONS')} predictions per attempt |",
        f"| Task time limit | {setting(run, 'OSWORLD_TASK_MINUTES')} min (episode {setting(run, 'OSWORLD_EPISODE_MINUTES')} min) |",
        f"| Pass threshold | score {setting(run, 'OSWORLD_PASS_SCORE', '1')} |",
        f"| Settings file | `{setting(run, 'extra_env')}` (`OSWORLD_AGENT_MODEL={setting(run, 'OSWORLD_AGENT_MODEL')}`) |", "",
        "The full settings snapshot, with no secrets, is in the run folder under `launch/`.",
        "", "## Scoring rules", "",
        "- **pass@1:** a task passes only with a score of 1.0. **Mean:** the average over every task in the "
        "task set; a task with no score counts as 0.",
        "- **Attempts:** one per task. Attempts that fail for reasons outside the agent (gateway rate-limit "
        "give-ups, VM or setup errors, grader exceptions) are rerun up to 3 times and not counted.",
    ]
    if decisions:
        lines.append("- **Recorded decisions:** " + "; ".join(
            f"{k} counted as {fmt(v.get('score'))} ({cell(v.get('note', ''))})" for k, v in decisions.items()) + ".")
    reruns: dict[str, list[str]] = {}
    for e in run.harness_events:
        reruns.setdefault(e.task, []).append(f"{e.detail.split(';')[0]}{', gave up' if 'gave up' in e.detail else ''} ({e.time})")
    n_reruns = sum("gave up" not in e.detail for e in run.harness_events)
    lines += ["", f"**Harness reruns:** {n_reruns} on {len(reruns)} tasks, none counted"
              + (f"; the harness gave up on {', '.join(run.gave_up)}" if run.gave_up else "") + "."]
    if reruns:
        lines += ["", "| Task | Causes |", "|---|---|"] + [f"| {k} | {cell('; '.join(v))} |" for k, v in reruns.items()]
    lines += [
        "", "## Commands", "",
        "The run was started by NOCA's `osworld-weekly` GitHub workflow (a schedule, a manual dispatch, or a "
        "pushed commit whose message starts with `[osworld-full]` or `[osworld-2.1-full]`). On the self-hosted "
        "`osworld` runner it ran:", "", "```bash",
        *(["source .github/scripts/osworld_openrouter.sh", f"BENCHMARK={run.benchmark}",
           "configure_osworld_models", "load_openrouter_key || exit 1"]
          if s.get("OSWORLD_AGENT_MODEL") == "astra-openrouter" else []),
        f"OSWORLD_AGENT_MODEL={setting(run, 'OSWORLD_AGENT_MODEL', 'opus')} bash {harness}/scripts/launch/weekly_run.sh "
        f"\"$GITHUB_WORKSPACE\" {run.mode} <concurrency>", "```", "",
        f"- **Driver arguments:** `{setting(run, 'driver_args')}`.",
        f"- **Results:** `{run_s3(run)}/`.",
        "", "## Known failures", "",
        *failure_section(run, scores, prev_scores, findings, decisions), "",
    ]
    return redact("\n".join(l for l in lines if l is not None)) + "\n"


# ---- main -------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--benchmark", required=True, choices=["1.0", "2.1"])
    ap.add_argument("--run-dir", required=True, type=Path)
    ap.add_argument("--out-dir", required=True, type=Path)
    ap.add_argument("--harness", type=Path, help="harness folder with the graders (default: two levels above the run)")
    ap.add_argument("--publish", action="store_true", help="upload the report and update the S3 index")
    ap.add_argument("--no-analysis", action="store_true", help="skip the LLM failure analysis")
    ap.add_argument("--decisions", type=Path, help="local decisions.json (default: the run's S3 folder)")
    ap.add_argument("--previous-run", help="compare with this run name instead of the index's latest")
    ap.add_argument("--github-run-url", default="")
    ap.add_argument("--budget-tokens", type=int, default=int(os.environ.get("REPORT_BUDGET_TOKENS", "20000000")))
    ap.add_argument("--workers", type=int, default=int(os.environ.get("REPORT_WORKERS", "4")))
    ap.add_argument("--only", help="comma-separated task ids to analyse (testing)")
    args = ap.parse_args(argv)

    run = load_run(args.run_dir, args.benchmark)
    if run.mode != "full":
        print(f"{run.name} is a {run.mode} run; reports are written for full runs only.")
        return 0
    if args.publish and not BUCKET.startswith("s3://"):
        ap.error("--publish requires OSWORLD_REPORT_BUCKET set to an S3 URI")
    index = read_index()
    prev = next((e for e in index if e["run"] == args.previous_run), None) if args.previous_run \
        else previous_entry(index, run)
    prev_report = json.loads(s3_read(f"{BUCKET}/reports/{prev['report']}.json") or "{}") if prev else {}
    prev_scores = prev_report.get("scores", {})
    decisions = read_decisions(run, args.decisions)
    scores = {t.task_id: t.score for t in run.tasks}
    for task_id, d in decisions.items():
        if task_id in scores and d.get("score") is not None:
            scores[task_id] = float(d["score"])

    args.out_dir.mkdir(parents=True, exist_ok=True)
    findings: dict = {}
    below = [t for t in run.tasks if (scores[t.task_id] or 0) < 1 - 1e-9]
    if args.only:
        wanted = set(args.only.split(","))
        below = [t for t in below if t.task_id in wanted]
    gateway = None if args.no_analysis else gateway_from_env()
    if below and gateway:
        prev_dirs = previous_task_dirs(run, prev, {t.task_id for t in below}, args.out_dir / "previous-run")
        contexts = [TaskContext(
            label=t.label, task_id=t.task_id, instruction=t.instruction, score=scores[t.task_id],
            previous_score=prev_scores.get(t.task_id), previous_model=(prev or {}).get("model_label", ""),
            predictions=t.predictions, outcome=t.outcome, task_dir=t.task_dir,
            previous_task_dir=prev_dirs.get(t.task_id), grader_paths=grader_paths(run, t, args.harness or run.root.parent.parent),
            grader_output=grader_output(t)) for t in below]
        print(f"analysing {len(contexts)} tasks with {gateway.model} ({args.workers} at a time)")
        findings = analyse_all(contexts, gateway, args.budget_tokens, args.workers)
    elif below:
        print("no failure analysis: " + ("--no-analysis" if args.no_analysis else "OPENROUTER_API_KEY is not set"))

    args.out_dir.mkdir(parents=True, exist_ok=True)
    name = run.report_name
    same_day = [e for e in index if e.get("report") == name and e.get("run") != run.name]
    if same_day:  # a second run of the same benchmark, model and day
        name += f"_{run.start:%H%M}"
    md = render(run, scores, prev, prev_scores, findings, decisions, args.github_run_url,
                args.harness or run.root.parent.parent)
    passes = sum((s or 0) >= 1 - 1e-9 for s in scores.values())
    mean = sum(s or 0 for s in scores.values()) / run.total_tasks if run.total_tasks else 0
    data = {"run": run.name, "benchmark": run.benchmark, "report": name, "model_slug": run.model_slug,
            "model_label": run.model_label, "start": run.start.isoformat(), "evaluation_models": evaluation_models(run),
            "end": run.end.isoformat() if run.end else None, "finished": run.finished,
            "agent_ref": run.agent_ref, "agent_sha": run.agent_sha, "tasks": run.total_tasks,
            "pass": passes, "mean": round(mean, 6), "previous_run": (prev or {}).get("run"),
            "scores": scores, "decisions": decisions,
            "findings": {k: {kk: redact(str(vv)) for kk, vv in v.items()} for k, v in findings.items()},
            "generated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    (args.out_dir / f"{name}.md").write_text(md)
    (args.out_dir / f"{name}.json").write_text(json.dumps(data, indent=1))
    print(f"wrote {args.out_dir / name}.md: pass@1 {passes}/{run.total_tasks}, mean {mean:.1%}, "
          f"previous run {(prev or {}).get('run', 'none')}")

    if args.publish:
        s3_write(f"{BUCKET}/reports/{name}.md", args.out_dir / f"{name}.md")
        s3_write(f"{BUCKET}/reports/{name}.json", args.out_dir / f"{name}.json")
        s3_write(f"{run_s3(run)}/REPORT.md", args.out_dir / f"{name}.md")
        entry = {k: data[k] for k in ("run", "benchmark", "report", "model_slug", "model_label", "start",
                                      "evaluation_models", "finished", "agent_ref", "agent_sha", "tasks", "pass", "mean")}
        entry["mode"] = "full"
        fresh = [e for e in read_index() if e.get("run") != run.name] + [entry]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            fh.write("".join(json.dumps(e) + "\n" for e in sorted(fresh, key=lambda e: e["start"])))
        s3_write(f"{BUCKET}/reports/index.jsonl", Path(fh.name))
        os.unlink(fh.name)
        print(f"published to {BUCKET}/reports/{name}.md and {run_s3(run)}/REPORT.md; index updated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
