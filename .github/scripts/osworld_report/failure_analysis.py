# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""LLM failure analysis: one short agent loop per task that scored below 1.0.

Each loop reads the task's grader log, grader source, saved output files and the agent's own trace
(tasks.sqlite3) through read-only tools that only reach the task's folders and the harness's grader
code, then submits one finding: what the grader failed on, what the agent did that caused it, a
category and a fix. It uses an OpenAI-compatible chat endpoint (OpenRouter) and
only the Python standard library, so it runs on the bare runner host.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

CATEGORIES = {
    "agent_error": "Agent error or judgement",
    "grader_issue": "Grader issue (right or nearly right work the grader can't credit)",
    "task_ambiguity": "Task or eval ambiguity",
    "simulated_user": "Simulated user",
    "environment": "Environment or infrastructure",
    "step_budget": "Step budget (hit the prediction cap)",
    "harness_gave_up": "Harness gave up (needs a decision)",
}
MAX_TOOL_OUTPUT = 12_000
# Tokens, keys and cookies must never reach the report, even if a log or finding quotes one.
_SECRET = re.compile(r"(nvapi-[\w-]{20,}|sk-[\w-]{20,}|glpat-[\w-]{20,}|ghp_\w{20,}|AKIA[0-9A-Z]{16}|\b[0-9a-f]{40}\b)")


def redact(text: str) -> str:
    return _SECRET.sub("[redacted]", text or "")


SYSTEM_PROMPT = """You analyse why a computer-use agent lost points on one OSWorld benchmark task.

You get the task, its score, the previous run's score on the same task, and file paths. Find out
exactly why points were lost, with evidence. Distinguish two things:
1. What the grader checked and failed: the exact checks, with expected against actual values. Quote
   short grader log lines. If the grader logs no breakdown, read the grader source and the saved
   output files (read_document reads docx/pptx/xlsx/pdf) and work out which checks fail.
2. What the agent did that caused it: the step, command, file or value. The agent's trace is
   tasks.sqlite3: table steps(task_id, id, revision, result JSON) holds each planned step and its
   result; table tasks holds the plan; table events holds progress and audit events.

If the previous run scored differently, compare with its task folder (when given) and say what this
run did differently.

Categories (pick the main one):
- agent_error: the agent's own mistake or judgement call.
- grader_issue: the work is right or nearly right but the grader can't credit it (grader bug,
  reference ceiling, grader model errors or 429s, version mismatch).
- task_ambiguity: the instruction or assets allow the agent's reading; the grader wants another.
- simulated_user: the simulated user gave wrong or invented answers.
- environment: a site, VM, network or infrastructure problem outside the agent.
- step_budget: the agent ran out of predictions before finishing.
- harness_gave_up: the harness could not grade or run the task.

Rules: tools are read-only. Never copy keys, tokens, passwords or cookies into the finding; describe
them instead ("the W&B key"). Do not guess; if you cannot pin the cause down, say what you checked and
what is unknown, and lower your confidence. Be efficient: start from the grader output you are
given, and stop once the cause is clear. Finish by calling submit_finding exactly once."""

TOOLS = [
    {"type": "function", "function": {
        "name": "list_dir", "description": "List a directory (names, sizes). Hidden and image files are summarised.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "read_file", "description": "Read a text file, optionally from a 1-based line, up to max_lines lines.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "start_line": {"type": "integer"}, "max_lines": {"type": "integer"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "grep", "description": "Search files under a path for a Python regular expression; returns path:line: text.",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string"}, "path": {"type": "string"}, "max_matches": {"type": "integer"}},
            "required": ["pattern", "path"]}}},
    {"type": "function", "function": {
        "name": "read_document", "description": "Extract the text of a .docx, .pptx, .xlsx (cell=value) or .pdf file.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "sqlite_query", "description": "Run one read-only SELECT on a tasks.sqlite3 agent trace.",
        "parameters": {"type": "object", "properties": {"db": {"type": "string"}, "sql": {"type": "string"}},
                       "required": ["db", "sql"]}}},
    {"type": "function", "function": {
        "name": "submit_finding", "description": "Submit the final finding for this task. Call exactly once.",
        "parameters": {"type": "object", "properties": {
            "category": {"type": "string", "enum": list(CATEGORIES)},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            "lost_on": {"type": "string", "description": "The failing checks, expected vs actual."},
            "cause": {"type": "string", "description": "What the agent did (or what else happened) that caused it."},
            "summary": {"type": "string", "description": "One or two plain sentences for the report table."},
            "vs_previous": {"type": "string", "description": "What differed from the previous run, if its score differed."},
            "fix": {"type": "string", "description": "One line: a general skill line, an agent change, a grader fix, or 'none (variance)'."},
            "needs_decision": {"type": "boolean", "description": "True if the score should not count as is (grading failed, grader 429s)."},
        }, "required": ["category", "confidence", "lost_on", "cause", "summary", "fix"]}}},
]


@dataclass
class TaskContext:
    label: str
    task_id: str
    instruction: str
    score: float | None
    previous_score: float | None
    previous_model: str
    predictions: int | None
    outcome: str
    task_dir: Path | None
    previous_task_dir: Path | None
    grader_paths: list[Path]
    grader_output: str


class Budget:
    """Token budget shared by all task loops of one report."""

    def __init__(self, tokens: int):
        self.left = tokens
        self._lock = threading.Lock()

    def spend(self, tokens: int) -> None:
        with self._lock:
            self.left -= tokens

    @property
    def exhausted(self) -> bool:
        with self._lock:
            return self.left <= 0


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep the authorization header and task data on the configured endpoint."""

    def redirect_request(self, *args):
        return None


class Gateway:
    """Minimal OpenAI-compatible chat client with retries on 429 and 5xx."""

    def __init__(self, base_url: str, api_key: str, model: str, effort: str | None, max_tokens: int = 16000):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.api_key, self.model, self.effort, self.max_tokens = api_key, model, effort, max_tokens

    def _error_detail(self, exc: urllib.error.HTTPError) -> str:
        """Only retain a bounded, redacted JSON error message from the provider."""
        try:
            body = json.loads(exc.read(16_384))
        except (OSError, ValueError):
            return ""
        error = body.get("error") if isinstance(body, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        if not isinstance(message, str):
            return ""
        if self.api_key:
            message = message.replace(self.api_key, "[redacted]")
        return " ".join(redact(message).split())[:300]

    def chat(self, messages: list[dict], tools: list[dict]) -> dict:
        body = {"model": self.model, "messages": messages, "tools": tools, "max_tokens": self.max_tokens}
        if self.effort:
            body["reasoning_effort"] = self.effort
        data = json.dumps(body).encode()
        opener = urllib.request.build_opener(NoRedirect)
        delay = 10.0
        for attempt in range(8):
            request = urllib.request.Request(self.url, data=data, headers={
                "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"})
            try:
                with opener.open(request, timeout=900) as response:
                    return json.loads(response.read())
            except urllib.error.HTTPError as exc:
                if exc.code not in (408, 409, 429, 500, 502, 503, 504) or attempt == 7:
                    detail = self._error_detail(exc)
                    raise RuntimeError(f"gateway HTTP {exc.code}" + (f": {detail}" if detail else "")) from None
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt == 7:
                    raise RuntimeError(f"gateway unreachable: {exc}") from None
            time.sleep(delay)
            delay = min(delay * 2, 180)
        raise RuntimeError("gateway retries exhausted")


# ---- read-only tools ---------------------------------------------------------------------------

class Tools:
    def __init__(self, roots: list[Path]):
        self.roots = [r.resolve() for r in roots if r]

    def _path(self, raw: str) -> Path:
        path = Path(raw).expanduser().resolve()
        if not any(path == r or r in path.parents for r in self.roots):
            raise PermissionError(f"{raw} is outside the folders this analysis may read")
        return path

    def run(self, name: str, args: dict) -> str:
        try:
            out = getattr(self, f"t_{name}")(**args)
        except Exception as exc:  # the model sees the error and can try something else
            out = f"error: {type(exc).__name__}: {exc}"
        return out if len(out) <= MAX_TOOL_OUTPUT else out[:MAX_TOOL_OUTPUT] + f"\n... [cut at {MAX_TOOL_OUTPUT} chars]"

    def t_list_dir(self, path: str) -> str:
        p = self._path(path)
        entries, images = [], 0
        for child in sorted(p.iterdir()):
            if child.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                images += 1
                continue
            size = child.stat().st_size if child.is_file() else 0
            entries.append(f"{child.name}{'/' if child.is_dir() else ''}  {size}")
        if images:
            entries.append(f"({images} image files not listed)")
        return "\n".join(entries) or "(empty)"

    def t_read_file(self, path: str, start_line: int = 1, max_lines: int = 200) -> str:
        p = self._path(path)
        if b"\0" in p.read_bytes()[:4096]:
            return "error: binary file; use read_document or sqlite_query"
        lines = p.read_text(errors="replace").splitlines()
        start = max(start_line, 1)
        chunk = lines[start - 1:start - 1 + min(max_lines, 400)]
        return f"[{p.name}: lines {start}-{start + len(chunk) - 1} of {len(lines)}]\n" + "\n".join(chunk)

    def t_grep(self, pattern: str, path: str, max_matches: int = 60) -> str:
        regex, p, hits = re.compile(pattern), self._path(path), []
        files = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file() and f.stat().st_size < 20_000_000]
        for f in files:
            try:
                with open(f, errors="replace") as fh:
                    for n, line in enumerate(fh, 1):
                        if regex.search(line):
                            hits.append(f"{f}:{n}: {line.rstrip()[:300]}")
                            if len(hits) >= max_matches:
                                return "\n".join(hits) + "\n[more matches not shown]"
            except (OSError, UnicodeError):
                continue
        return "\n".join(hits) or "(no matches)"

    def t_read_document(self, path: str) -> str:
        p = self._path(path)
        ext = p.suffix.lower()
        if ext == ".pdf":
            if not shutil.which("pdftotext"):
                return "error: pdftotext is not installed on this host"
            return subprocess.run(["pdftotext", "-layout", str(p), "-"], capture_output=True, text=True,
                                  timeout=60).stdout
        with zipfile.ZipFile(p) as z:
            names = z.namelist()
            if ext == ".docx":
                return _xml_text(z.read("word/document.xml"), para="p")
            if ext == ".pptx":
                slides = sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                                key=lambda n: int(re.findall(r"\d+", n)[-1]))
                return "\n".join(f"--- {n.split('/')[-1]}\n{_xml_text(z.read(n), para='p')}" for n in slides)
            if ext == ".xlsx":
                return _xlsx_text(z)
        return f"error: unsupported document type {ext}"

    def t_sqlite_query(self, db: str, sql: str) -> str:
        p = self._path(db)
        if not re.match(r"\s*(select|with)\b", sql, re.I) or ";" in sql.strip().rstrip(";"):
            return "error: only one SELECT statement is allowed"
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            cur = con.execute(sql)
            cols = [c[0] for c in cur.description or []]
            rows = cur.fetchmany(200)
        finally:
            con.close()
        return "\n".join([" | ".join(cols)] + [" | ".join(str(v) for v in row) for row in rows])


def _xml_text(data: bytes, para: str) -> str:
    out, root = [], ElementTree.fromstring(data)
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "t" and el.text:
            out.append(el.text)
        elif tag == para:
            out.append("\n")
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()


def _xlsx_text(z: zipfile.ZipFile) -> str:
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ElementTree.fromstring(z.read("xl/sharedStrings.xml")).iter(f"{ns}si"):
            shared.append("".join(t.text or "" for t in si.iter(f"{ns}t")))
    lines = []
    for name in sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)):
        lines.append(f"--- {name.split('/')[-1]}")
        for c in ElementTree.fromstring(z.read(name)).iter(f"{ns}c"):
            v, f = c.find(f"{ns}v"), c.find(f"{ns}f")
            value = v.text if v is not None else ""
            if c.get("t") == "s" and value:
                value = shared[int(value)]
            elif c.get("t") == "inlineStr":
                value = "".join(t.text or "" for t in c.iter(f"{ns}t"))
            if value or f is not None:
                lines.append(f"{c.get('r')}={value}" + (f"  (formula ={f.text})" if f is not None and f.text else "")
                             + (f"  [style {c.get('s')}]" if c.get("s") else ""))
    return "\n".join(lines)


# ---- one task --------------------------------------------------------------------------------

def _first_message(ctx: TaskContext) -> str:
    traces = sorted(ctx.task_dir.glob("runs/*/**/tasks.sqlite3")) if ctx.task_dir else []
    prev_traces = sorted(ctx.previous_task_dir.glob("runs/*/**/tasks.sqlite3")) if ctx.previous_task_dir else []
    lines = [
        f"Task {ctx.label} (id {ctx.task_id}). Score {ctx.score}. Previous run ({ctx.previous_model or 'n/a'}): "
        f"{ctx.previous_score if ctx.previous_score is not None else 'n/a'}.",
        f"Predictions used: {ctx.predictions}. Outcome: {ctx.outcome or 'n/a'}.",
        f"Instruction: {ctx.instruction[:3000]}",
        f"Task folder (worker.log, result.json, cache/ with the files the grader collected): {ctx.task_dir}",
        f"Agent trace: {', '.join(map(str, traces)) or 'not found'}",
        f"Grader source: {', '.join(map(str, ctx.grader_paths)) or 'not found'}",
    ]
    if ctx.previous_task_dir:
        lines.append(f"Previous run's task folder: {ctx.previous_task_dir}; its trace: "
                     f"{', '.join(map(str, prev_traces)) or 'not found'}")
    lines.append("Grader output from worker.log (after the agent finished):\n" + (ctx.grader_output or "(none)"))
    return "\n".join(lines)


def analyse_task(ctx: TaskContext, gateway: Gateway, budget: Budget, max_turns: int = 30) -> dict:
    roots = [p for p in [ctx.task_dir, ctx.previous_task_dir] if p] + [
        (p if p.is_dir() else p.parent) for p in ctx.grader_paths]
    tools = Tools(roots)
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": _first_message(ctx)}]
    for turn in range(max_turns):
        if budget.exhausted:
            return {"status": "not_analysed", "reason": "token budget used up"}
        if turn == max_turns - 3:
            messages.append({"role": "user", "content": "Few turns are left: call submit_finding now with what you have."})
        response = gateway.chat(messages, TOOLS)
        usage = response.get("usage") or {}
        budget.spend(int(usage.get("total_tokens") or 0))
        message = response["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        messages.append({k: v for k, v in message.items() if k in ("role", "content", "tool_calls") and v is not None})
        if not calls:
            messages.append({"role": "user", "content": "Call submit_finding to finish."})
            continue
        for call in calls:
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            if name == "submit_finding":
                missing = [k for k in ("category", "confidence", "summary") if not args.get(k)]
                if args.get("category") in CATEGORIES and not missing:
                    return {"status": "analysed", **args}
                result = f"error: invalid finding ({missing or 'unknown category'}); fix it and call again"
            else:
                result = tools.run(name, args)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
    return {"status": "not_analysed", "reason": f"no finding after {max_turns} turns"}


def analyse_all(contexts: list[TaskContext], gateway: Gateway, budget_tokens: int, workers: int,
                log=print) -> dict[str, dict]:
    budget, findings = Budget(budget_tokens), {}

    def one(ctx: TaskContext) -> None:
        started = time.time()
        try:
            findings[ctx.task_id] = analyse_task(ctx, gateway, budget)
        except Exception as exc:
            findings[ctx.task_id] = {"status": "not_analysed", "reason": f"{type(exc).__name__}: {exc}"[:300]}
        log(f"analysed {ctx.label}: {findings[ctx.task_id].get('category') or findings[ctx.task_id]['status']} "
            f"({time.time() - started:.0f} s, {max(budget.left, 0):,} tokens left)")

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        list(pool.map(one, contexts))
    return findings


def gateway_from_env() -> Gateway | None:
    key = os.environ.get("OPENROUTER_API_KEY", "")
    if not key:
        return None
    return Gateway("https://openrouter.ai/api/v1", key, "openai/gpt-6.2-astra",
                   os.environ.get("REPORT_MODEL_EFFORT", "high") or None)
