#!/usr/bin/env python3
"""Stage an effort dashboard from committed, receipt-bound Daily inputs."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from _stage import Stage, add_stage_argument
from _day_inputs import complete, load
from ace_paths import ACE_PATHS

VAULT = Path(__file__).resolve().parents[2]
ALIASES_FILE = VAULT / ACE_PATHS["aliases"]
DASHBOARD = VAULT / ACE_PATHS["dashboard"]


def hub(vault, canonical, stage):
    if not canonical or canonical in (".", "..") or "/" in canonical or "\\" in canonical:
        raise ValueError("Invalid effort name")
    paths = [vault / ACE_PATHS[key] / canonical / "_index.md"
             for key in ("on", "ongoing", "simmering", "sleeping")]
    matches = [path for path in paths if stage.exists(path)]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous effort hub: {canonical}")
    return matches[0] if matches else None


def collect(*, as_of=None, provisional=None):
    today = as_of or datetime.now(ZoneInfo("Asia/Seoul")).date()
    days, missing = load(VAULT, as_of=today, provisional=provisional)
    result = defaultdict(lambda: {"dates_30": set(), "dates_90": set(), "sessions_30": 0,
                                  "cost_30": Decimal(0), "cost_known": True, "threads_30": 0, "last": None})
    unknown = defaultdict(int)
    for short, contribution in days.items():
        day = datetime.strptime(short, "%y%m%d").date()
        age = (today - day).days
        for unit in set(contribution["unclassified"]):
            unknown[unit] += 1
        for canonical, values in contribution["projects"].items():
            entry = result[canonical]
            if values["active"]:
                entry["dates_90"].add(day)
                entry["last"] = max(entry["last"] or day, day)
                if age <= 30:
                    entry["dates_30"].add(day)
            if age <= 30:
                entry["sessions_30"] += values["sessions"]
                entry["cost_30"] += Decimal(values["cost"])
                entry["cost_known"] &= values["cost_known"]
                entry["threads_30"] += values["threads"]
    return result, days, missing, dict(unknown)


def write_dashboard(agg, meta, missing, unknown, stage, *, coverage_complete):
    generated = datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()
    lines = ["---", "type: project", "title: Effort Dashboard", f"date: {generated}", "aliases: []", "tags: []", "---", "",
             "# Effort Dashboard", "", "Observed activity, not effort status. Costs are estimates, not bills.",
             f"Coverage: {'complete' if coverage_complete else 'partial'}. Missing day inputs: {len(missing)}. Counts may be partial.", "",
             "| Effort | 30d active dates | 90d active dates | Session-days (30d) | Estimate (30d) | Last |",
             "| --- | ---: | ---: | ---: | ---: | --- |"]
    # outcome headings that are not registered efforts (renamed or free-form) are observations, not dashboard rows
    unknown = dict(unknown)
    for name, entry in agg.items():
        if name not in meta:
            unknown[name] = unknown.get(name, 0) + len(entry["dates_90"])
    for name in sorted(meta):
        entry = agg.get(name)
        path = hub(VAULT, name, stage)
        label = f"[[{path.relative_to(VAULT).with_suffix('').as_posix()}\\|{name}]]" if path else name
        if entry:
            cost = f"${entry['cost_30']:.2f}" if entry["cost_known"] else "unknown"
            lines.append(f"| {label} | {len(entry['dates_30'])} | {len(entry['dates_90'])} | {entry['sessions_30']} | {cost} | {entry['last'] or '-'} |")
        else:
            lines.append(f"| {label} | {'unknown' if missing else 0} | {'unknown' if missing else 0} | {'unknown' if missing else 0} | {'unknown' if missing else '$0.00'} | - |")
    lines.extend(("", "## Unmapped observations", ""))
    lines.extend(f"- {name}: {count} day(s)" for name, count in sorted(unknown.items()))
    if not unknown:
        lines.append("- None observed.")
    stage.write_text(DASHBOARD, "\n".join(lines) + "\n")


def update_index_frontmatter(agg, meta, stage, *, complete):
    if not complete:
        return
    for name in meta:
        path = hub(VAULT, name, stage)
        if path is None:
            continue
        entry = agg.get(name)
        updates = {"mention_30d": len(entry["dates_30"]) if entry else 0,
                   "mention_90d": len(entry["dates_90"]) if entry else 0}
        text = stage.read_text(path)
        metadata = {}
        if text.startswith("---\n") and "\n---" in text[4:]:
            metadata = yaml.safe_load(text[4:text.index("\n---", 4)]) or {}
        if entry and entry["last"]:
            current = metadata.get("last_active")
            observed = entry["last"].isoformat()
            if current is None or str(current) < observed:
                updates["last_active"] = observed
        stage.write_text(path, stage.patch_frontmatter(text, updates))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_stage_argument(parser)
    args = parser.parse_args()
    stage = Stage.from_args(args)
    meta = yaml.safe_load(ALIASES_FILE.read_text()) or {}
    meta = {key: value or {} for key, value in meta.items() if not key.startswith("_")}
    agg, days, missing, unknown = collect(provisional=args.provisional)
    coverage_complete = complete(days, missing)
    write_dashboard(agg, meta, missing, unknown, stage, coverage_complete=coverage_complete)
    update_index_frontmatter(agg, meta, stage, complete=coverage_complete)
    print(f"Staged dashboard and {len(meta)} effort summaries; missing days: {len(missing)}")


if __name__ == "__main__":
    main()
