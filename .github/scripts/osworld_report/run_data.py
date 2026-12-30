# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Read one OSWorld run folder (as the harness's weekly_run.sh leaves it) into plain data.

A run folder holds results.csv (one row per task), updates.log (one line per finished task and
harness event), tasks.json and launch/settings-*.txt (the settings snapshot, secrets removed).
Nothing here talks to the network or changes the folder.
"""
from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Scores at or above this count as passes. The harness compares against OSWORLD_PASS_SCORE=1 in
# floating point, where a computed 0.9999999999999999 passes and 0.99999 does not.
PASS_EPSILON = 1e-9

# Weekly runs end in <timestamp>-<sha>; older hand-launched runs end in <timestamp> (the sha comes earlier).
_RUN_NAME = re.compile(r"(?P<ts>\d{8}T\d{6}Z)(?:-(?P<sha>[0-9a-f]{7,40}))?$")
_CLOCK = re.compile(r"^(\d{2}):(\d{2}):(\d{2}) ")
# Model-family words that name a model; everything else in a model id (provider, "gpt", "claude") is skipped.
_FAMILIES = ("opus", "sonnet", "haiku", "fable", "mythos", "astra", "luna", "nova", "gemini", "qwen", "llama")
_NOT_FAMILY = {"aws", "anthropic", "openai", "azure", "bedrock", "claude", "gpt", "us", "models", "chat"}


@dataclass
class TaskResult:
    task_id: str
    domain: str
    score: float | None
    predictions: int | None
    minutes: float | None
    outcome: str
    harness_reruns: int
    log: Path | None
    instruction: str

    @property
    def passed(self) -> bool:
        return self.score is not None and self.score >= 1 - PASS_EPSILON

    @property
    def label(self) -> str:
        """Short name for tables: '063' for 2.1, 'chrome/bb5e4c0d' for 1.0."""
        if self.domain and self.domain != "tasks":
            return f"{self.domain}/{self.task_id[:8]}"
        return self.task_id

    @property
    def task_dir(self) -> Path | None:
        return self.log.parent if self.log else None


@dataclass
class HarnessEvent:
    time: str
    task: str
    detail: str


@dataclass
class Run:
    root: Path
    benchmark: str
    name: str
    mode: str
    start: datetime
    sha: str
    settings: dict[str, str]
    agent_version: list[str]
    tasks: list[TaskResult]
    total_tasks: int
    end: datetime | None
    finished: bool
    harness_events: list[HarnessEvent] = field(default_factory=list)
    gave_up: list[str] = field(default_factory=list)
    rate_limit_alerts: int = 0
    rate_limit_peak: tuple[int, str] | None = None

    # ---- derived values used by the report
    @property
    def scored(self) -> list[TaskResult]:
        return [t for t in self.tasks if t.score is not None]

    @property
    def passes(self) -> int:
        return sum(t.passed for t in self.tasks)

    @property
    def mean(self) -> float:
        """Average over every task in the task set; a task with no score counts as 0."""
        return sum(t.score or 0.0 for t in self.tasks) / self.total_tasks if self.total_tasks else 0.0

    @property
    def planner_model(self) -> str:
        return self.settings.get("NOCA_AGENT_MODELS__PLANNER__MODEL", "")

    @property
    def planner_effort(self) -> str:
        return self.settings.get("NOCA_AGENT_MODELS__PLANNER__REASONING_EFFORT", "") or "default"

    @property
    def model_family_version(self) -> tuple[str, str]:
        return model_family_version(self.planner_model, self.settings.get("OSWORLD_AGENT_MODEL", ""))

    @property
    def model_slug(self) -> str:
        family, version = self.model_family_version
        return f"{family}{version}_{self.planner_effort}"

    @property
    def model_label(self) -> str:
        family, version = self.model_family_version
        label = f"{family.capitalize()} {version}".strip()
        return f"GPT {version} Astra" if family == "astra" else label

    @property
    def report_name(self) -> str:
        return f"osworld{self.benchmark}_{self.model_slug}_{self.start:%Y-%m-%d}"

    @property
    def agent_ref(self) -> str:
        return self.settings.get("NOCA_REF", "")

    @property
    def agent_sha(self) -> str:
        return self.settings.get("NOCA_SHA", "") or self.sha


def model_family_version(model_id: str, fallback: str = "") -> tuple[str, str]:
    """('opus', '5.5') for aws/anthropic/bedrock-claude-opus-5-5; ('astra', '6.2') for openai/openai/gpt-6.2-astra."""
    name = model_id.rsplit("/", 1)[-1].lower()
    words = re.split(r"[-_]", name)
    family = next((f for f in _FAMILIES if f in words), "")
    if not family:
        family = next((w for w in reversed(words) if w.isalpha() and w not in _NOT_FAMILY), fallback or "model")
    numbers = re.findall(r"\d+(?:\.\d+)?", name)
    if numbers and all("." not in n for n in numbers):
        version = ".".join(numbers)  # claude-opus-5-5 -> 5.5
    else:
        version = next((n for n in numbers if "." in n), "")  # gpt-6.2-astra -> 6.2
    return family, version


def _float(value: str | None) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _int(value: str | None) -> int | None:
    number = _float(value)
    return int(number) if number is not None else None


def read_settings(root: Path) -> tuple[dict[str, str], list[str]]:
    """The newest settings snapshot as KEY -> value, plus its agent_version lines."""
    snapshots = sorted((root / "launch").glob("settings-*.txt"))
    settings: dict[str, str] = {}
    agent_version: list[str] = []
    if not snapshots:
        return settings, agent_version
    for line in snapshots[-1].read_text(errors="replace").splitlines():
        line = line.rstrip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("agent_version:"):
            agent_version.append(line.split(":", 1)[1].strip())
        elif "=" in line:
            key, value = line.split("=", 1)
            settings[key.strip()] = value.strip()
    return settings, agent_version


def read_results(root: Path) -> list[TaskResult]:
    rows = []
    with open(root / "results.csv", newline="") as fh:
        for row in csv.DictReader(fh):
            log = row.get("attempt1_log") or ""
            rows.append(TaskResult(
                task_id=row["task_id"],
                domain=row.get("domain", "") or "",
                score=_float(row.get("attempt1_score")),
                predictions=_int(row.get("attempt1_predictions")),
                minutes=_float(row.get("attempt1_minutes")),
                outcome=row.get("attempt1_outcome", "") or row.get("status", "") or "",
                harness_reruns=_int(row.get("harness_reruns")) or 0,
                log=Path(log) if log else None,
                instruction=(row.get("instruction") or "").strip(),
            ))
    return rows


def _timeline(lines: list[str], start: datetime) -> list[tuple[datetime, str]]:
    """Give each 'HH:MM:SS ...' line a full UTC time, counting a day each time the clock goes back."""
    out, day, last = [], start.replace(hour=0, minute=0, second=0, microsecond=0), None
    for line in lines:
        m = _CLOCK.match(line)
        if not m:
            continue
        t = timedelta(hours=int(m[1]), minutes=int(m[2]), seconds=int(m[3]))
        if last is not None and t < last:
            day += timedelta(days=1)
        last = t
        out.append((day + t, line[9:]))
    return out


def load_run(root: Path, benchmark: str) -> Run:
    root = Path(root)
    m = _RUN_NAME.search(root.name)
    if not m:
        raise ValueError(f"not a run folder name (no <timestamp> at the end): {root.name}")
    start = datetime.strptime(m["ts"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    mode = "smoke" if "-smoke-" in root.name else "full"
    settings, agent_version = read_settings(root)
    tasks = read_results(root)
    try:
        import json
        total = len(json.loads((root / "tasks.json").read_text())["tasks"])
    except (OSError, ValueError, KeyError, TypeError):
        total = len(tasks)

    updates = (root / "updates.log").read_text(errors="replace").splitlines() if (root / "updates.log").exists() else []
    timeline = _timeline(updates, start)
    run = Run(root=root, benchmark=benchmark, name=root.name, mode=mode, start=start, sha=m["sha"] or "",
              settings=settings, agent_version=agent_version, tasks=tasks, total_tasks=max(total, len(tasks)),
              end=timeline[-1][0] if timeline else None,
              finished=any(text.startswith("ALL DONE") for _, text in timeline))
    for when, text in timeline:
        if text.startswith("HARNESS ERROR"):
            hm = re.match(r"HARNESS ERROR (?:\S+ )?(\S+?): (.*)", text)
            task, detail = (hm[1], hm[2]) if hm else ("?", text)
            if "gave up" in detail:  # the last failure of a task the harness stopped rerunning
                if task not in run.gave_up:
                    run.gave_up.append(task)
                detail = detail.split(";")[0] + "; gave up"
            run.harness_events.append(HarnessEvent(f"{when:%H:%M}", task, detail))
        elif text.startswith("RATE LIMITED"):
            run.rate_limit_alerts += 1
            rm = re.search(r"(\d+) gateway 429", text)
            if rm and (run.rate_limit_peak is None or int(rm[1]) > run.rate_limit_peak[0]):
                run.rate_limit_peak = (int(rm[1]), f"{when:%H:%M}")
    return run
