#!/usr/bin/env python3
"""Append weekly slack decisions per canonical project.

Reads bucket JSON (from bucket_week.py) and writes/updates
the matching effort's decisions.md, grouping decisions under `## YY-WNN`.

Idempotent: re-running for the same week replaces that week's section
(dedups by date+text). Past weeks preserved untouched.

Usage:
  write_decisions.py --week-data <private-weekly-bucket> --stage <stage> --provisional <revision>
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from pathlib import Path

from _stage import Stage, add_stage_argument
from _frontmatter import with_frontmatter
from aggregate import hub

VAULT = Path(__file__).resolve().parents[2]

WEEK_RE = re.compile(r"^## (\d{2}-W\d{2})\s*$", re.MULTILINE)


def load_existing_weeks(stage: Stage, path: Path) -> dict[str, list[str]]:
    """Returns {week_label: [body_lines]} from existing decisions.md."""
    if not stage.exists(path):
        return {}
    text = stage.read_text(path)
    weeks: dict[str, list[str]] = {}
    matches = list(WEEK_RE.finditer(text))
    for i, m in enumerate(matches):
        wk = m.group(1)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        weeks[wk] = [ln for ln in body.splitlines() if ln.strip()]
    return weeks


def render(project: str, weeks: dict[str, list[str]]) -> str:
    parts = [f"# {project} - Decisions Log", "",
             "_Auto-curated from Slack `Decisions` per weekly rollup. Append-only._", ""]
    for wk in sorted(weeks.keys(), reverse=True):
        if not weeks[wk]:
            continue
        parts.append(f"## {wk}")
        parts.append("")
        parts.extend(weeks[wk])
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--week-data", required=True)
    add_stage_argument(ap)
    args = ap.parse_args()
    stage = Stage.from_args(args)

    data = json.loads(Path(args.week_data).read_text())
    if data.get("provisional_revision") != args.provisional:
        raise ValueError("Weekly input does not match the staged Daily revision")
    week_label = data["week"]
    written = 0
    for canonical, bucket in data.get("projects", {}).items():
        decisions = bucket.get("slack_decisions") or []
        index = hub(VAULT, canonical, stage)
        if index is None:
            raise ValueError(f"Missing effort hub: {canonical}")
        path = index.parent / "decisions.md"
        weeks = load_existing_weeks(stage, path)

        # Build new lines for current week from bucket (replace mode)
        new_lines: list[str] = []
        seen: set[str] = set()
        for dec in decisions:
            text = (dec.get("text") or "").strip()
            if not text:
                continue
            date = dec.get("date") or ""
            ch = dec.get("channel") or ""
            key = f"{date}::{text}"
            if key in seen:
                continue
            seen.add(key)
            ch_str = f" [{ch}]" if ch else ""
            date_str = f"**{date}** " if date else ""
            new_lines.append(f"- {date_str}{ch_str} {text}".strip())

        if new_lines:
            weeks[week_label] = new_lines
        elif week_label in weeks and not new_lines:
            # If we explicitly have no decisions this week, drop the empty section
            weeks.pop(week_label, None)

        if not weeks:
            continue
        stage.write_text(path, with_frontmatter(stage, path, canonical, f"{canonical} - Decisions Log",
                                                dt.date.today().isoformat(), render(canonical, weeks)))
        written += 1

    print(f"write_decisions.py: wrote {written} decisions.md files")


if __name__ == "__main__":
    main()
