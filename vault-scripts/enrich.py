#!/usr/bin/env python3
"""Stage effort usage and co-activity from committed Daily inputs."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from _day_inputs import complete, load
from _stage import Stage, add_stage_argument
from ace_paths import ACE_PATHS
from aggregate import hub

VAULT = Path(__file__).resolve().parents[2]
ALIASES_FILE = VAULT / ACE_PATHS["aliases"]


def collect_activity(*, as_of=None, provisional=None):
    today = as_of or datetime.now(ZoneInfo("Asia/Seoul")).date()
    days, missing = load(VAULT, as_of=today, provisional=provisional)
    counts = defaultdict(int)
    costs = defaultdict(Decimal)
    threads = defaultdict(int)
    peers = defaultdict(lambda: defaultdict(int))
    current = defaultdict(set)
    previous = defaultdict(set)
    for short, contribution in days.items():
        day = datetime.strptime(short, "%y%m%d").date()
        age = (today - day).days
        active = []
        for name, values in contribution["projects"].items():
            if values["active"]:
                if age <= 30:
                    current[name].add(day)
                    active.append(name)
                elif age <= 60:
                    previous[name].add(day)
            if age <= 30:
                counts[name] += values["sessions"]
                costs[name] += Decimal(values["cost"])
                threads[name] += values["threads"]
        for index, name in enumerate(active):
            for other in active[index + 1:]:
                peers[name][other] += 1
                peers[other][name] += 1
    return counts, costs, threads, peers, current, previous, days, missing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_stage_argument(parser)
    args = parser.parse_args()
    stage = Stage.from_args(args)
    counts, costs, threads, peers, current, previous, days, missing = collect_activity(provisional=args.provisional)
    if not complete(days, missing):
        raise ValueError("Daily history is incomplete; effort enrichment is unavailable")
    meta = yaml.safe_load(ALIASES_FILE.read_text()) or {}
    for name in (key for key in meta if not key.startswith("_")):
        path = hub(VAULT, name, stage)
        if path is None:
            continue
        now, before = len(current[name]), len(previous[name])
        if now == before == 0:
            trend = "idle"
        elif before == 0 or (now - before) / before >= 0.2:
            trend = "rising"
        elif (now - before) / before <= -0.2:
            trend = "falling"
        else:
            trend = "stable"
        updates = {"sessions_30d": counts[name], "session_count_scope": "active_kst_session_days",
                   "sessions_cost_scope": "native_kst_day_estimate_not_billing",
                   "sessions_cost_30d": float(round(costs[name], 2)), "slack_threads_30d": threads[name],
                   "peer_projects": [peer for peer, _ in sorted(peers[name].items(), key=lambda item: (-item[1], item[0]))[:5]],
                   "trend_30d": trend}
        stage.write_text(path, stage.patch_frontmatter(stage.read_text(path), updates))
    print("Staged effort usage enrichment")


if __name__ == "__main__":
    main()
