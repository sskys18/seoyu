#!/bin/bash
# summarize_day.sh <input.json> <summary.json>: write one day summary per agents/day-summary.md with a headless gjc on
# openai-codex/gpt-6.2-sol:high, the model the 2026-11 backfill used (subagent roles would pick another model).
# input.json holds date, match (match_projects.py output), github_day, sessions (that date's rows) and slack.
set -uo pipefail
IN=$(cd "$(dirname "$1")" && pwd)/$(basename "$1"); OUT=$(cd "$(dirname "$2")" && pwd)/$(basename "$2")
SPEC=$(cd "$(dirname "$0")/.." && pwd)/agents/day-summary.md
PROMPT="Daily day summary. Read $SPEC fully and follow it exactly. Your only input is $IN: date, match (projects, \
workflow_areas, days[date] = project_of, unclassified, earlier_days), github_day, sessions and slack. It can be large: \
read it with python filters, never dump it whole. Write the JSON result with a python heredoc (json.dump \
ensure_ascii=False, indent=1) to $OUT and re-read it to confirm it parses. Do not read or edit any other file, run no \
tests, send nothing."
cd "$(dirname "$OUT")" || exit 2
/usr/bin/perl -e 'alarm shift; exec @ARGV' 2700 gjc --model openai-codex/gpt-6.2-sol --thinking high -p --no-pty "$PROMPT" \
  > "$OUT.log" 2>&1
python3 -c "import json,sys;s=json.load(open(sys.argv[1]));assert s['overview'].strip() and isinstance(s['projects'],list)" \
  "$OUT" || { echo "summarize_day: no valid summary for $IN (log $OUT.log)" >&2; exit 1; }
