#!/usr/bin/env python3
"""Pre-match every activity unit of the selected dates to the owner's project list.

Units: GitHub and local repositories, GJC sessions (by cwd), Slack channels. A unit matches when one of its
names, or a parent directory of its cwd, is a canonical project or one of its aliases/channels in
`Efforts/_aliases.yaml`. `_`-prefixed keys are not projects. Units nothing matches are listed as
`unclassified`; the day-summary agent places them by content and proposes list changes for the owner.

Also returns each date's `earlier_days`: open Next items of up to three previous committed day inputs, so the
summary can say what continues and what got resolved.

Usage:
  match_projects.py --github G.json --sessions S.json --slack L.json --dates 261021 [261022 ...]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ace_paths import ACE_PATHS
import day_records

WORKFLOW_AREAS = ["GJC", "Codex", "Claude", "모델", "스킬", "GrokBot", "Mac", "네트워크", "서버", "Git·GitHub", "보안"]
WORKTREE = re.compile(r"(-wt-.*|-wt$|_wt$| \(wt\)$|\d+$)")
NOISE = {"", "Users", "~", ".worktrees", "Mine", "tmp", "private", "var", "folders"}


def load_index(aliases_file: Path) -> tuple[dict[str, str | None], list[str]]:
    raw = yaml.safe_load(aliases_file.read_text()) or {}
    index: dict[str, str | None] = {}
    for canonical, entry in raw.items():
        if canonical.startswith("_"):
            continue
        entry = entry or {}
        for name in [canonical, *(entry.get("aliases") or []), *(entry.get("slack_channels") or [])]:
            key = str(name).lstrip("#").casefold()
            if key not in index:
                index[key] = canonical
            elif index[key] != canonical:
                index[key] = None
    return index, sorted(k for k in raw if not k.startswith("_"))


AMBIGUOUS = object()


def _resolve(name: str, index: dict[str, str | None]):
    """Deepest path component first, so a worktree resolves to its repository's project."""
    parts = [p.lstrip("#") for p in re.split(r"[/\\]", name or "") if p.lstrip("#") not in NOISE]
    for part in reversed(parts):
        for candidate in (part, WORKTREE.sub("", part)):
            key = candidate.casefold()
            if key in index:
                return index[key] if index[key] is not None else AMBIGUOUS
    return None


def resolve(name: str, index: dict[str, str | None]) -> str | None:
    result = _resolve(name, index)
    return None if result is AMBIGUOUS else result


def earlier_days(date: str, limit: int = 3, lookback: int = 14) -> list[dict]:
    day = dt.datetime.strptime(date, "%y%m%d").date()
    vault = Path.home() / "Documents" / "Personal-Vault"
    store = day_records.DayRecords(vault, create=False)
    found = []
    for back in range(1, lookback + 1):
        short = (day - dt.timedelta(days=back)).strftime("%y%m%d")
        record = store.read(short)
        if not record:
            continue
        summary = record.get("outcomes") or {}
        entries = summary.get("projects", []) if isinstance(summary, dict) else []
        if isinstance(entries, list):
            opens = [{"project": entry["name"], "next": entry["next"]}
                     for entry in entries if entry.get("name") and entry.get("next")]
        else:
            opens = []
        if record.get("origin") == "daily-import" and isinstance(summary, dict):
            opens = [{"project": name, "next": entry["next"]}
                     for name, entry in summary.items() if isinstance(entry, dict) and entry.get("next")]
        if opens:
            found.append({"date": short, "open": opens})
        if len(found) == limit:
            break
    return found


def match(github: dict, sessions: list | dict, slack: dict, dates: list[str], index: dict[str, str]) -> dict:
    out = {}
    session_rows = sessions if isinstance(sessions, list) else sessions.get("rows", [])
    for date in dates:
        project_of, unclassified = {}, set()

        def put(label: str, *names: str) -> None:
            hits = {h for h in (_resolve(n, index) for n in names) if h}
            if len(hits) == 1 and AMBIGUOUS not in hits:
                project_of[label] = hits.pop()
            else:
                unclassified.add(label)

        iso = dt.datetime.strptime(date, "%y%m%d").date().isoformat()
        day = (github.get("days") or {}).get(iso) or {}
        for key in ("commits", "local_commits", "pull_requests", "reviews_given", "issues"):
            for item in day.get(key) or []:
                put(item["repo"], item["repo"])
        for row in session_rows:
            if row.get("date") == date:
                put("session " + row["source"] + "/" + row["session_id"], row.get("cwd") or "", row.get("project") or "")
        for message in (slack.get(date) or {}).get("my_messages") or []:
            put("slack " + message["channel"], message["channel"])
        slack_day = slack.get(date) or {}
        channels = set((slack_day.get("channels") or {}).keys())
        channels.update(item.get("channel") for key in ("threads", "decisions")
                        for item in slack_day.get(key, []) if item.get("channel"))
        for channel in channels:
            put("slack " + channel, channel)
        out[date] = {"project_of": project_of, "unclassified": sorted(unclassified),
                     "earlier_days": earlier_days(date)}
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--github", required=True)
    parser.add_argument("--sessions", required=True)
    parser.add_argument("--slack", required=True)
    parser.add_argument("--dates", nargs="+", required=True)
    args = parser.parse_args()
    index, projects = load_index(Path.home() / "Documents" / "Personal-Vault" / ACE_PATHS["aliases"])
    load = lambda path: json.loads(Path(path).read_text())
    result = match(load(args.github), load(args.sessions), load(args.slack), args.dates, index)
    json.dump({"projects": projects, "workflow_areas": WORKFLOW_AREAS, "days": result},
              sys.stdout, ensure_ascii=False, indent=1)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
