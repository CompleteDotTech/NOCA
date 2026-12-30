<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->
# OSWorld run report

After every full OSWorld 1.0 or 2.1 run, the `osworld-weekly` workflow writes one report:
`osworld<benchmark>_<model><version>_<planner effort>_<start date>.md`, for example
`osworld2.1_astra6.2_xhigh_2026-11-21.md`. Smoke runs get no report.

## Runner setup

Both benchmarks use GPT 6.2 Astra through OpenRouter for all agent roles. Vision uses
`minimal` reasoning because this route rejects `none`. OSWorld 1.0 keeps its fixed graders.
OSWorld 2.1 uses GPT 6.2 Sol as judge and GPT 6.1 Terra as simulated user.

Both runner launchers must support the `astra-openrouter` preset. Store the **identifier**
of the OpenRouter secret in `~/osworld/openrouter-secret-id` and grant the runner role
`secretsmanager:GetSecretValue` on that secret in `us-east-1`. The secret value must be
the raw key. The workflow masks the key and loads it separately for each step.
Missing credentials stop the benchmark before task VMs start. Reports can still be
generated without model analysis.

## What the report holds

- **The basics behind the result:** model versions and role settings, agent build and skills, task
  set, environment, settings, scoring rules and commands. All of it is read from the run folder:
  `results.csv`, `updates.log`, `tasks.json` and the settings snapshot `launch/settings-*.txt`.
- **A task-by-task comparison** with the latest compatible full run in `reports/index.jsonl`.
  For 2.1 the judge and simulated user must both match. Older index entries without these
  fields are skipped. The first Sol/Terra run establishes a new baseline. Use `--previous-run`
  for an explicit comparison. The 1.0 comparison still uses the latest earlier 1.0 full run.
- **Known failures:** every task below 1.0, explained by an LLM failure analysis. The categories
  are agent error, grader issue, task or eval ambiguity, simulated user, environment, step budget
  and harness gave up, each with a confidence and a one-line fix.

## Failure analysis

There is one short agent loop per failed task (`failure_analysis.py`). Each loop runs on GPT 6.2 Astra
through OpenRouter with high reasoning effort. Analysis sends excerpts of the following
materials to the model, including on report rebuilds. Use `--no-analysis` to skip it.

**What each loop reads**, through read-only tools limited to the task's folders and the harness's
grader code:
- the grader's log and source;
- the files the grader collected (`read_document` handles docx, pptx, xlsx and pdf);
- the agent's trace (`tasks.sqlite3`);
- the previous run's trace for the same task. It comes from the host, or from S3 when the host
  copy has been removed.

The tools can't write, run code or reach the network.

**Settings and cost:**
- About 145k tokens and under 2 minutes per task.
- `REPORT_WORKERS` (default 4) tasks are analysed at a time.
- `REPORT_BUDGET_TOKENS` (default 20M) caps the whole report. Tasks beyond the cap are listed as
  not analysed.
- `REPORT_MODEL_EFFORT` changes the reasoning effort for analysis.

## Where it goes

- **GitHub:** an artifact on the workflow run, plus the job summary.
- **S3:** `s3://…/reports/<name>.md` and `<name>.json`, which hold the per-task scores and findings,
  plus `REPORT.md` in the run's own S3 folder.
- **Retention:** `reports/` is outside the S3 expiry rules for run folders, so reports and the
  index outlive the runs.

## Counting decisions and rebuilds

Some tasks need a decision about how they count, for example when the grader failed or the harness
gave up. The report lists these under "Counting decisions".

1. Record a decision in the run's S3 folder as `decisions.json`:
   ```json
   {"025": {"score": 0, "note": "grading failed 4 times; counted as 0"}}
   ```
2. Push an empty commit whose message starts with `[osworld-report] <1.0|2.1> <run name>`.

The workflow then rebuilds that run's report and index line without running any tasks.

## Running it by hand

For a manual run, set `OPENROUTER_API_KEY` for model analysis and `OSWORLD_REPORT_BUCKET` to
an S3 URI for comparisons and publication. Without a bucket, Python runs locally and
refuses `--publish`. The workflow wrapper defaults to the runner account's OSWorld bucket
in us-east-1 and uses the same bucket for rebuilds and uploads.

```bash
python3 .github/scripts/osworld_report/osworld_report.py --benchmark 2.1 \
  --run-dir ~/osworld/weekly-2.1/results_noca/<run> --out-dir /tmp/report [--publish] [--no-analysis]
```

Tests, which are offline:

```bash
python3 -m unittest discover -s .github/scripts/osworld_report
```
