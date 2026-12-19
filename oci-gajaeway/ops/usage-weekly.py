#!/usr/bin/env python3
import collections
import importlib
import json
import math
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

page = importlib.import_module("ai-work-page")


def weekly(db: Path, oci_root: Path, now: float) -> str:
    end = page.kst(now).replace(hour=0, minute=0, second=0, microsecond=0)
    end -= timedelta(days=end.weekday())
    start = end - timedelta(weeks=1)
    since = (start - timedelta(weeks=1)).timestamp()
    sessions, collected = page.load(db, since)
    if not oci_root.is_dir():
        raise FileNotFoundError(oci_root)
    costs = page.Costs()
    broker = page.oci_usage(oci_root, since, costs, math.nextafter(end.timestamp(), -math.inf))
    days = [start.date() + timedelta(days=i) for i in range(7)]
    costs.collect_mac(sessions, days, {id(s): id(s) for s in sessions})
    totals = collections.Counter()
    models = collections.Counter()
    tools = collections.Counter()

    def count(day, model, tool, tokens):
        if start.date() - timedelta(weeks=1) <= day < end.date():
            totals[day] += tokens
            if day in days:
                models["Retired" if model.lower().startswith("grok") else model] += tokens
                tools[tool] += tokens

    for (day, model), (tokens, _) in broker.items():
        count(day, model, "OCI", tokens)
    for (day, model, tool), (tokens, _) in page.mac_usage(sessions).items():
        count(day, model, tool, tokens)
    projects = collections.Counter()
    for s in sessions:
        for key, row in json.loads(s["day_usage"] or "{}").items():
            if datetime.fromisoformat(key).date() in days and row["tokens"] is not None:
                projects["Company" if s["company"] else s["project"]] += row["tokens"]

    def ranking(values):
        return ", ".join(f"{name} {n:,.0f}" for name, n in values.most_common(5)) or "N/A"

    total = sum(models.values())
    prior = sum(totals[d - timedelta(weeks=1)] for d in days)
    change = f"{total / prior - 1:+.1%}" if prior and len(totals) == 14 else "N/A"
    known = [costs.daily[d] for d in days if d in costs.daily]
    price = f"${sum(known):,.2f}" if known else "N/A"
    if len(known) < 7 or costs.incomplete.intersection(days):
        price += " (partial)"
    lines = [f"[AI usage] {days[0]} to {days[-1]} KST",
             f"Recorded tokens: {total:,.0f} ({sum(d in totals for d in days)}/7 days), vs prior week: {change}",
             f"Estimated cost: {price}",
             f"Top models (estimated tokens): {ranking(models)}",
             f"Tools (tokens): {ranking(tools)}",
             f"Top Mac projects (tokens): {ranking(projects)}"]
    if collected < end.timestamp():
        lines.append("Mac sync predates week end. Coverage incomplete.")
    if total:
        tool, amount = tools.most_common(1)[0]
        tip = ("Check recurring monitors for repeated context before reducing frequency."
               if tool == "OCI" else "Start a fresh session for unrelated tasks to avoid reprocessing context.")
        lines.append(f"Saving tip for {tool} ({amount / total:.0%} of tokens): {tip}")
    lines.append(json.load(open(os.environ["SEOYU_PROFILE"]))["usage_dashboard_url"])
    return "\n".join(lines)


if __name__ == "__main__":
    root = Path.home() / ".gajaeway"
    print(weekly(root / "workspace/data/ai-work.db", root / "broker/agent/sessions", time.time()))
