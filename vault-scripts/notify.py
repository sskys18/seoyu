#!/usr/bin/env python3
"""Stage owner-reviewable effort observations from committed Daily inputs."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from _day_inputs import complete, load
from _stage import Stage, add_stage_argument
from ace_paths import ACE_PATHS
from aggregate import hub

VAULT = Path(__file__).resolve().parents[2]
ALIASES_FILE = VAULT / ACE_PATHS["aliases"]
PENDING_FILE = VAULT / ACE_PATHS["pending"]
STATE_FILE = VAULT / ACE_PATHS["scripts"] / "_state.json"
COST_SCOPE = "native_project_costs_kst_day_v3"


def collect(*, as_of=None, provisional=None):
    today = as_of or datetime.now(ZoneInfo("Asia/Seoul")).date()
    days, missing = load(VAULT, as_of=today, provisional=provisional)
    unmapped, costs = defaultdict(int), defaultdict(Decimal)
    for short, contribution in days.items():
        age = (today - datetime.strptime(short, "%y%m%d").date()).days
        if age <= 14:
            for unit in set(contribution["unclassified"]):
                unmapped[unit] += 1
        if age <= 30:
            for name, values in contribution["projects"].items():
                costs[name] += Decimal(values["cost"])
    return {name: count for name, count in unmapped.items() if count >= 2}, costs, complete(days, missing)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_stage_argument(parser)
    args = parser.parse_args()
    stage = Stage.from_args(args)
    meta = yaml.safe_load(ALIASES_FILE.read_text()) or {}
    names = sorted(name for name in meta if not name.startswith("_"))
    unmapped, costs, full_coverage = collect(provisional=args.provisional)
    previous = json.loads(stage.read_text(STATE_FILE)) if stage.exists(STATE_FILE) else {}
    statuses, missing = {}, []
    for name in names:
        path = hub(VAULT, name, stage)
        if path is None:
            missing.append(name)
            continue
        text = stage.read_text(path)
        if text.startswith("---\n") and "\n---" in text[4:]:
            frontmatter = yaml.safe_load(text[4:text.index("\n---", 4)]) or {}
            statuses[name] = frontmatter.get("status")
    transitions = []
    old_status = previous.get("status") or {}
    for name, status in statuses.items():
        if name in old_status and old_status[name] != status:
            transitions.append(f"{name}: {old_status[name]} -> {status}")
    spikes = []
    comparable = full_coverage and previous.get("cost_scope") == COST_SCOPE
    if comparable:
        for name, cost in costs.items():
            old = Decimal(str((previous.get("costs") or {}).get(name, 0)))
            if old >= 50 and cost >= old * 2:
                spikes.append(f"{name}: ${old:.2f} -> ${cost:.2f}")
    generated = datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()
    lines = ["---", "type: project", "title: Pending Effort Changes", f"date: {generated}", "aliases: []", "tags: []", "---", "",
             "# Pending Effort Changes", "", "Owner review required; no automatic status changes.", ""]
    for title, values in (("Unmapped observations", [f"{name}: {count} day(s)" for name, count in sorted(unmapped.items())]),
                          ("Missing hubs", missing), ("Owner status changes", transitions), ("Cost spikes", spikes)):
        lines.extend([f"## {title}", ""])
        lines.extend("- " + item for item in values)
        if not values:
            lines.append("- None observed.")
        lines.append("")
    if not comparable:
        lines.extend(["## Coverage", "", "Cost comparison unavailable or baseline not comparable.", ""])
    stage.write_text(PENDING_FILE, "\n".join(lines))
    state = {"cost_scope": COST_SCOPE if full_coverage else None, "status": statuses,
             "costs": {name: str(cost) for name, cost in costs.items()} if full_coverage else {},
             "last_run": datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()}
    stage.write_text(STATE_FILE, json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    print(json.dumps({"unmapped": unmapped, "missing": missing, "coverage_complete": full_coverage}, ensure_ascii=False))


if __name__ == "__main__":
    main()
