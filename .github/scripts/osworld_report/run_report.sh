#!/bin/bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Write, publish and summarise the report of one OSWorld run, on the self-hosted osworld runner.
# Called by the osworld-weekly workflow after a full run, or for a "[osworld-report]" rebuild.
# Env: BENCHMARK (1.0 or 2.1), RUN (run folder name), RUN_URL, GITHUB_STEP_SUMMARY, RUNNER_TEMP.
set -uo pipefail
: "${BENCHMARK:?}" "${RUN:?}"
[[ $RUN =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo "::error::invalid run folder name"; exit 1; }
case "$BENCHMARK" in
  1.0) harness="$HOME/osworld/september-2026-osworld-1.0" ;;
  2.1) harness="$HOME/osworld/weekly-2.1" ;;
  *) echo "::error::unknown benchmark '$BENCHMARK'"; exit 1 ;;
esac
if [ -z "${OSWORLD_REPORT_BUCKET:-}" ]; then
  account=$(aws sts get-caller-identity --query Account --output text) || exit 1
  [[ $account =~ ^[0-9]{12}$ ]] || { echo "::error::invalid AWS account"; exit 1; }
  OSWORLD_REPORT_BUCKET="s3://osworld-runner-$account-us-east-1"
fi
export OSWORLD_REPORT_BUCKET="${OSWORLD_REPORT_BUCKET%/}"
run_dir="$harness/results_noca/$RUN"
out="${RUNNER_TEMP:-/tmp}/osworld-report"
rm -rf "$out" && mkdir -p "$out"

if [ ! -f "$run_dir/results.csv" ]; then
  # A rebuild of a run whose host copy was removed: fetch what the report reads (no recordings).
  prefix=$([ "$BENCHMARK" = 1.0 ] && echo results/osworld-1.0 || echo results)
  echo "fetching $RUN from S3"
  aws s3 sync --only-show-errors "$OSWORLD_REPORT_BUCKET/$prefix/$RUN" "$out/run/$RUN" \
    --exclude '*.mp4' --exclude '*.webm' --exclude '*.png' --exclude '*.jpg' --exclude '*.sqlite3-shm' \
    || { echo "::error::cannot fetch $RUN from S3"; exit 1; }
  # results.csv holds the host paths of the task logs; point them at the downloaded copy.
  sed -i "s#$run_dir/#$out/run/$RUN/#g" "$out/run/$RUN/results.csv" || exit 1
  run_dir="$out/run/$RUN"
fi

source "$(dirname "$0")/../osworld_openrouter.sh" || exit 1
load_openrouter_key || echo "::warning::OpenRouter unavailable. Generating the report without failure analysis."

python3 "$(dirname "$0")/osworld_report.py" --benchmark "$BENCHMARK" --run-dir "$run_dir" \
  --out-dir "$out" --harness "$harness" --publish --github-run-url "${RUN_URL:-}"
status=$?
unset OPENROUTER_API_KEY

report=$(ls -1 "$out"/osworld*.md 2>/dev/null | head -1)
if [ -n "$report" ] && [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  { echo; echo "---"; echo; cat "$report"; } >> "$GITHUB_STEP_SUMMARY"
fi
exit $status
