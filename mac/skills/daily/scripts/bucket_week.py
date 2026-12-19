#!/usr/bin/env python3
"""Bucket 7 days of committed structured activity by canonical effort.

Reads:
  receipt-bound day inputs and an optional frozen provisional revision
  Efforts/_aliases.yaml     alias to canonical effort (+ optional slack_channels)

Writes:
  stdout (or --out FILE)    JSON: {week, range, projects: {<canonical>: {...}}, unmapped_channels: [...]}

Usage:
  bucket_week.py                          # default: last completed Mon-Sun
  bucket_week.py --week 26-W19            # specific ISO week
  bucket_week.py --end 260510             # explicit Sunday (YYMMDD)
  bucket_week.py --out "$HOME/Documents/Personal-Vault/.gjc/evidence/daily-YYMMDD/daily_bucket.json"
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ace_paths import ACE_PATHS
import day_records
import match_projects

VAULT = Path.home() / "Documents" / "Personal-Vault"
DAILY_DIR = VAULT / ACE_PATHS["daily"]
PROJECT_DIR = VAULT / ACE_PATHS["efforts"]
ALIASES_FILE = VAULT / ACE_PATHS["aliases"]

FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---", re.DOTALL)
H2_SPLIT_RE = re.compile(r"^(?=## )", re.MULTILINE)
WIKILINK_RE = re.compile(r"\[\[([^\]|]+?)(?:\|[^\]]+)?\]\]")


def load_aliases() -> tuple[dict[str, str], dict[str, str], dict[str, dict]]:
    """Returns (alias→canonical, channel→canonical, meta)."""
    raw = yaml.safe_load(ALIASES_FILE.read_text()) or {}
    index, _ = match_projects.load_index(ALIASES_FILE)
    alias_map = {key: value for key, value in index.items() if value is not None}
    channel_map = alias_map
    meta = {canonical: cfg for canonical, cfg in raw.items() if not canonical.startswith("_")}
    return alias_map, channel_map, meta


def parse_frontmatter(text: str) -> tuple[dict, str]:
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    try:
        fm = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        fm = {}
    return fm, text[m.end():]


def split_sections(body: str) -> dict[str, str]:
    """Returns {header_text: section_body} keyed by H2 header line."""
    out: dict[str, str] = {}
    for chunk in H2_SPLIT_RE.split(body):
        chunk = chunk.strip()
        if not chunk.startswith("## "):
            continue
        first_nl = chunk.find("\n")
        if first_nl == -1:
            header, rest = chunk, ""
        else:
            header, rest = chunk[:first_nl], chunk[first_nl + 1:]
        # normalize: strip "## " and anything after " — " (counts/dashes)
        key = re.split(r"\s+(?:-|\N{EM DASH})\s+", header[3:], maxsplit=1)[0].strip().lower()
        out[key] = rest.strip()
    return out


def date_range_for_args(args) -> tuple[dt.date, dt.date, str]:
    """Returns (monday, sunday, week_label '26-W19')."""
    if args.end:
        end = dt.datetime.strptime(args.end, "%y%m%d").date()
        # snap to Sunday: end's weekday must be 6 (Sunday in ISO is 7, in python weekday 6)
        if end.weekday() != 6:
            raise SystemExit(f"--end {args.end} is not a Sunday (weekday={end.weekday()})")
        start = end - dt.timedelta(days=6)
    elif args.week:
        m = re.match(r"(\d{2})-W(\d{1,2})$", args.week)
        if not m:
            raise SystemExit(f"--week format must be YY-WNN, got {args.week!r}")
        year = 2000 + int(m.group(1))
        week = int(m.group(2))
        start = dt.date.fromisocalendar(year, week, 1)  # Monday
        end = start + dt.timedelta(days=6)
    else:
        # default: last completed Mon-Sun (yesterday or earlier)
        today = dt.datetime.now(ZoneInfo("Asia/Seoul")).date()
        # if today is Monday, last completed is the previous week
        offset_to_last_sunday = (today.weekday() + 1) % 7  # Mon=0 → 1, Sun=6 → 0
        if offset_to_last_sunday == 0:
            offset_to_last_sunday = 7
        end = today - dt.timedelta(days=offset_to_last_sunday)
        start = end - dt.timedelta(days=6)
    iso_year, iso_week, _ = start.isocalendar()
    label = f"{iso_year % 100:02d}-W{iso_week:02d}"
    return start, end, label


def find_daily_note(d: dt.date) -> Path | None:
    """Return only the canonical calendar note."""
    fname = d.strftime("%y%m%d") + ".md"
    nested = DAILY_DIR / d.strftime("%y-%m") / fname
    if nested.exists():
        return nested
    return None


def project_reference_name(value: str) -> str:
    roots = "|".join(re.escape(ACE_PATHS[key]) for key in ("on", "ongoing", "simmering", "sleeping"))
    canonical = re.fullmatch(rf"(?:{roots})/([^/]+)/_index", value, re.IGNORECASE)
    return canonical.group(1) if canonical else value


def parse_github_section(section: str) -> tuple[list[dict], list[dict]]:
    """Returns (commits, prs). Commits = [{repo, msg, plus, minus}]. PRs = [{repo, num, title, state, plus, minus}]."""
    commits: list[dict] = []
    prs: list[dict] = []
    if not section:
        return commits, prs
    # Commit table rows: | repo | msg | +X -Y |
    for line in section.splitlines():
        line = line.strip()
        if line.startswith("|") and "|" in line[1:] and "---" not in line and not line.lower().startswith("| repo"):
            cells = [c.strip().replace(r"\|", "|") for c in re.split(r"(?<!\\)\|", line.strip("|"))]
            if len(cells) >= 3:
                # repo cell may be wikilink
                repo_cell = cells[0]
                repo_match = WIKILINK_RE.search(repo_cell)
                repo = project_reference_name(repo_match.group(1) if repo_match else repo_cell).split("/")[-1]
                msg = cells[1]
                stat = cells[2]
                plus_m = re.search(r"\+(\d+)", stat)
                minus_m = re.search(r"-(\d+)", stat)
                commits.append({
                    "repo": repo,
                    "msg": msg,
                    "plus": int(plus_m.group(1)) if plus_m else 0,
                    "minus": int(minus_m.group(1)) if minus_m else 0,
                })
        # Compact form (2026-10): - **repo** N commits (+X -Y) · K PR merged (#a, #b) · J PR opened (#c-#d)
        m_compact = re.match(r"-\s+\*\*(?:\[\[)?([^\]\*]+?)(?:\]\])?\*\*\s+(.*)$", line)
        if m_compact and (" commits " in line or " PR " in line):
            repo = project_reference_name(m_compact.group(1).split("|")[0]).split("/")[-1]
            for part in m_compact.group(2).split(" \u00b7 "):
                m_commits = re.match(r"(\d+) commits \+(\d+) -(\d+)", part.strip())
                m_prs = re.match(r"(\d+) PR (merged|opened|closed) \((.+)\)", part.strip())
                if m_commits:
                    commits.append({"repo": repo, "msg": f"{m_commits.group(1)} commits",
                                    "plus": int(m_commits.group(2)), "minus": int(m_commits.group(3)),
                                    "collapsed": True, "count": int(m_commits.group(1))})
                elif m_prs:
                    listed = m_prs.group(3)
                    plain = re.sub(r"\[(#[0-9]+)\]\([^)]*\)", r"\1", listed)
                    numbers = [int(n) for n in re.findall(r"#(\d+)", plain)]
                    span = re.fullmatch(r"#(\d+)\s*-\s*#(\d+)", plain)
                    for number in ([numbers[0]] if span else numbers):
                        prs.append({"repo": repo, "num": f"{span.group(1)}-{span.group(2)}" if span else number,
                                    "title": "", "state": m_prs.group(2), "events": [m_prs.group(2)],
                                    "count": int(m_prs.group(1)) if span else 1, "plus": 0, "minus": 0})
            continue
        # Collapsed form: **[[Repo]]** — N commits (+X -Y). Top: ...
        m_collapse = re.match(r"\*\*(?:\[\[)?([^\]\*]+?)(?:\]\])?\*\*\s*(?:-|\N{EM DASH})\s*(\d+)\s*commits?\s*\(\+(\d+)\s*-(\d+)\)", line)
        if m_collapse:
            commits.append({
                "repo": project_reference_name(m_collapse.group(1).split("|")[0]).split("/")[-1],
                "msg": f"{m_collapse.group(2)} commits (collapsed)",
                "plus": int(m_collapse.group(3)),
                "minus": int(m_collapse.group(4)),
                "collapsed": True,
                "count": int(m_collapse.group(2)),
            })
        # PR rows: **REPO#N** title — `state` (+X -Y)
        m_pr = re.match(r".*?\*\*([\w\-/.]+)#(\d+)\*\*\s+(.+?)\s+(?:-|\N{EM DASH})\s*`(\w+)`", line)
        if m_pr:
            plus_m = re.search(r"\+(\d+)", line)
            minus_m = re.search(r"-(\d+)", line)
            prs.append({
                "repo": m_pr.group(1).split("/")[-1],
                "num": int(m_pr.group(2)),
                "title": m_pr.group(3).strip(),
                "state": m_pr.group(4),
                "events": [part.strip() for part in re.search(r"; events: ([a-z, ]+)", line).group(1).split(",")] if "; events: " in line else [m_pr.group(4)],
                "plus": int(plus_m.group(1)) if plus_m else 0,
                "minus": int(minus_m.group(1)) if minus_m else 0,
            })
    return commits, prs


def parse_slack_section(section: str) -> tuple[list[dict], list[dict], dict[str, int]]:
    """Returns (threads, decisions, channel_counts)."""
    threads: list[dict] = []
    decisions: list[dict] = []
    channels: dict[str, int] = {}
    if not section:
        return threads, decisions, channels
    # Current render_daily.py format: flat bullets per channel, thread and decision.
    for line in section.splitlines():
        m = re.match(r"- \*\*(#[^*]+)\*\* \((\d+)\)", line)
        if m:
            channels[m.group(1)] = channels.get(m.group(1), 0) + int(m.group(2))
            continue
        m = re.match(r"- Thread (#\S+): (.+) \((\d+) msgs\)\s*$", line)
        if m:
            threads.append({"channel": m.group(1), "topic": m.group(2).strip(),
                            "total": int(m.group(3)), "mine": None})
            continue
        m = re.match(r"- Decision (#\S+): (.+)$", line)
        if m:
            decisions.append({"text": m.group(2).strip(), "channel": m.group(1)})
    # Legacy subsection split
    blocks = re.split(r"^\*\*(Threads|Decisions|Channels|Active Channels|Key Threads|Messages)\*\*\s*$", section, flags=re.MULTILINE)
    # blocks: [pre, label1, body1, label2, body2, ...]
    i = 1
    while i + 1 < len(blocks):
        label = blocks[i].lower()
        body = blocks[i + 1].strip()
        if label in ("threads", "key threads"):
            for line in body.splitlines():
                m = re.match(r"\s*-?\s*\*{0,2}`?(#[^`\s*]+)`?\*{0,2}\s+(?:-|\N{EM DASH})\s*\"?(.+?)\"?\s*\((\d+)\s*msgs?,\s*(?:my\s*)?(\d+)", line)
                if m:
                    threads.append({
                        "channel": m.group(1),
                        "topic": m.group(2).strip().rstrip("\""),
                        "total": int(m.group(3)),
                        "mine": int(m.group(4)),
                    })
        elif label == "decisions":
            for line in body.splitlines():
                m = re.match(r"\s*-\s*(.+?)\s*\((#[\w\-]+)", line)
                if m:
                    decisions.append({"text": m.group(1).strip(), "channel": m.group(2)})
                elif line.strip().startswith("- "):
                    decisions.append({"text": line.strip()[2:], "channel": None})
        elif label == "messages":
            for m in re.finditer(r"^\*\*(#[^*]+)\*\*\s*\((\d+)\):", body, re.MULTILINE):
                channels[m.group(1)] = int(m.group(2))
        elif label in ("channels", "active channels"):
            # `#chan` 5, DM:Name 3 — comma or dot separated
            for m in re.finditer(r"`?(#?[\w\-]+(?::[^,\s\d]+)?)`?\s+(\d+)", body):
                channels[m.group(1)] = channels.get(m.group(1), 0) + int(m.group(2))
        i += 2
    return threads, decisions, channels


def parse_summary_section(section: str, alias_map: dict[str, str]) -> dict[str, dict]:
    """The Daily `## Summary` per project: {canonical: {"did": [...], "next": str|None}}. A heading that is
    not a known project keeps its own name, so nothing written in the Summary is dropped."""
    out: dict[str, dict] = {}
    current = None
    for line in section.splitlines():
        if line.startswith("**프로젝트 목록 제안**"):
            current = None  # owner-facing list proposals, not work of the project above
        elif line.startswith("### "):
            name = line[4:].strip()
            link = WIKILINK_RE.search(name)
            raw = project_reference_name(link.group(1)) if link else name
            current = out.setdefault(alias_map.get(raw.lower(), raw), {"did": [], "next": None})
        elif current is not None and line.startswith("- "):
            item = line[2:].strip()
            if item.startswith("Next: "):
                current["next"] = item[len("Next: "):]
            else:
                current["did"].append(item)
    return out


def parse_sessions_section(section: str) -> list[dict]:
    """Returns [{time, project_raw, duration, cost, summary}]."""
    sessions: list[dict] = []
    if not section:
        return sessions
    # ### HH:MM [agent-tag] — project (duration[, ~$cost[ · model]])
    # The optional agent tag (e.g. "🟥 gjc" / "🟦 cc") sits between the time and the
    # em-dash in unified-Sessions notes; [^\n—]* skips it and still works for legacy
    # "### HH:MM — project" entries.
    pattern = re.compile(
        r"^###\s+(\d{2}:\d{2})[^\n]*?\s+(?:-|\N{EM DASH})\s+(.+?)\s*\(([^)]+)\)\s*\n(.*?)(?=^###\s|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    for m in pattern.finditer(section):
        time = m.group(1)
        proj_raw = m.group(2).strip()
        # strip wikilinks
        wl = WIKILINK_RE.search(proj_raw)
        proj = wl.group(1) if wl else proj_raw
        meta = m.group(3)
        cost_m = re.search(r"~\$([\d,.]+)", meta)
        body = m.group(4).strip()
        # first non-blockquote line = summary
        summary = ""
        for line in body.splitlines():
            line = line.strip()
            if line and not line.startswith(">"):
                summary = line
                break
        sessions.append({
            "time": time,
            "project_raw": proj,
            "duration": meta.split(",")[0].strip(),
            "cost": float(cost_m.group(1).replace(",", "")) if cost_m else 0.0,
            "summary": summary[:120],
        })
    return sessions


def normalize_project_key(name: str) -> str:
    name = name.replace("[[", "").replace("]]", "").strip()
    name = project_reference_name(name)
    return name.lower().replace(" ", "-").strip()


def route_session(proj_raw: str, alias_map: dict[str, str]) -> str | None:
    candidates = [proj_raw, normalize_project_key(proj_raw), proj_raw.lower()]
    for c in candidates:
        if c.lower() in alias_map:
            return alias_map[c.lower()]
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--week", help="ISO week YY-WNN (e.g. 26-W19)")
    ap.add_argument("--end", help="Sunday end date YYMMDD")
    ap.add_argument("--out", help="Write JSON to this file (default: stdout)")
    ap.add_argument("--provisional", help="Include the frozen day being staged in the same manifest")
    args = ap.parse_args()

    alias_map, channel_map, meta = load_aliases()
    monday, sunday, week_label = date_range_for_args(args)

    # Initialize per-project bucket
    def empty_bucket():
        return {
            "shipped": [],          # PRs merged
            "opened_prs": [],       # PRs opened (for "in progress")
            "commits": [],          # all commits
            "commit_count_by_repo": defaultdict(int),
            "sessions": [],
            "session_count": 0,
            "session_count_by_date": defaultdict(int),
            "session_cost": Decimal(0),
            "session_cost_known": True,
            "slack_threads": [],
            "slack_decisions": [],
            "slack_msgs": 0,
            "active_days": set(),
            "timeline": [],
        }

    projects: dict[str, dict] = defaultdict(empty_bucket)
    unmapped_channels: dict[str, int] = defaultdict(int)
    days_with_data = []
    missing_days = []
    coverage = {}
    unmapped_units = set()
    store = day_records.DayRecords(VAULT, create=False)
    frozen = store.read_frozen(args.provisional) if args.provisional else None
    if frozen:
        frozen_date = dt.datetime.strptime(frozen["date"], "%y%m%d").date()
        if not monday <= frozen_date <= sunday:
            raise ValueError("Provisional revision is outside the selected week")

    for offset in range(7):
        d = monday + dt.timedelta(days=offset)
        short = d.strftime("%y%m%d")
        record = frozen if frozen and frozen["date"] == short else store.read(short)
        if record is None:
            missing_days.append(d.isoformat())
            continue
        days_with_data.append(d.isoformat())
        coverage[d.isoformat()] = record.get("coverage", {})
        matching = record.get("effort_matches") or {}
        match = matching.get("project_of") or {}
        unmapped_units.update(matching.get("unclassified") or [])

        outcomes = record.get("outcomes") or {}
        if record.get("origin") == "daily-import":
            timeline = outcomes.items()
        else:
            timeline = ((item.get("name"), item) for item in outcomes.get("projects", []))
        for canonical, entry in timeline:
            if canonical not in meta:
                continue
            projects[canonical]["timeline"].append({"date": d.isoformat(), "did": entry.get("did", []),
                                                     "next": entry.get("next")})
            projects[canonical]["active_days"].add(d.isoformat())

        sources = record.get("sources") or {}
        github = sources.get("github") or {}
        for c in github.get("commits", []) + github.get("local_commits", []):
            repo = c.get("repo", "")
            canonical = match.get(repo)
            if canonical not in meta:
                continue
            item = {"repo": repo, "msg": c.get("msg", c.get("message", "")),
                    "plus": c.get("plus", c.get("insertions", 0)),
                    "minus": c.get("minus", c.get("deletions", 0)),
                    "date": d.isoformat()}
            if "count" in c:
                item["count"] = c["count"]
            projects[canonical]["commits"].append(item)
            projects[canonical]["commit_count_by_repo"][repo] += c.get("count", 1)
            projects[canonical]["active_days"].add(d.isoformat())
        for pr in github.get("pull_requests", []):
            canonical = match.get(pr.get("repo", ""))
            if canonical not in meta:
                continue
            item = {"repo": pr["repo"], "num": pr.get("num", pr.get("number")),
                    "title": pr.get("title", ""), "events": pr.get("events", []),
                    "state": pr.get("state", ""), "date": d.isoformat()}
            if "count" in pr:
                item["count"] = pr["count"]
            if "merged" in item["events"]:
                projects[canonical]["shipped"].append(item)
            if "opened" in item["events"]:
                projects[canonical]["opened_prs"].append(item)
            projects[canonical]["active_days"].add(d.isoformat())

        slack = sources.get("slack") or {}
        for key, target in (("threads", "slack_threads"), ("decisions", "slack_decisions")):
            for entry in slack.get(key, []):
                channel = entry.get("channel")
                canonical = match.get("slack " + str(channel))
                if canonical in meta:
                    projects[canonical][target].append({**entry, "date": d.isoformat()})
                    projects[canonical]["active_days"].add(d.isoformat())
        for channel, count in (slack.get("channels") or {}).items():
            canonical = match.get("slack " + channel)
            if canonical in meta:
                projects[canonical]["slack_msgs"] += count
            else:
                unmapped_channels[channel] += count

        sessions = sources.get("sessions")
        if isinstance(sessions, dict) and isinstance(sessions.get("rows"), list):
            sessions = sessions["rows"]
        if isinstance(sessions, list):
            for row in sessions:
                canonical = match.get("session " + row.get("source", "gjc") + "/" + row.get("session_id", ""))
                if canonical not in meta:
                    continue
                entry = projects[canonical]
                entry["session_count"] += 1
                entry["session_count_by_date"][d.isoformat()] += 1
                if row["cost_estimate"] is None:
                    entry["session_cost_known"] = False
                else:
                    cost = Decimal(str(row["cost_estimate"]))
                    if not cost.is_finite() or cost < 0:
                        raise ValueError(f"{d}: invalid exact session cost")
                    entry["session_cost"] += cost
                entry["sessions"].append({"summary": row.get("title", ""), "date": d.isoformat()})
                entry["active_days"].add(d.isoformat())
        elif record.get("origin") == "daily-import" and isinstance(sessions, dict):
            counts, costs = sessions.get("projects"), sessions.get("project_costs")
            if not isinstance(counts, dict):
                continue
            exact = {}
            if isinstance(costs, dict) and counts.keys() == costs.keys() and all(value is not None for value in costs.values()):
                exact = {raw: Decimal(str(value)) for raw, value in costs.items()}
                if any(not cost.is_finite() or cost < 0 for cost in exact.values()):
                    raise ValueError(f"{d}: invalid historical project costs")
                if sessions.get("cost") is not None and sum(exact.values(), Decimal(0)) != Decimal(str(sessions["cost"])):
                    raise ValueError(f"{d}: historical project costs do not match")
            for raw, count in counts.items():
                if type(count) is not int or count < 0:
                    raise ValueError(f"{d}: invalid historical session count")
                canonical = match.get("session-aggregate " + raw)
                if canonical not in meta:
                    continue
                entry = projects[canonical]
                entry["session_count"] += count
                entry["session_count_by_date"][d.isoformat()] += count
                if raw in exact:
                    entry["session_cost"] += exact[raw]
                else:
                    entry["session_cost_known"] = False
                if count:
                    entry["active_days"].add(d.isoformat())

    # Serialize: convert sets, defaultdicts
    out_projects = {}
    for canonical, b in projects.items():
        out_projects[canonical] = {
            "shipped": b["shipped"],
            "opened_prs": b["opened_prs"],
            "commits": b["commits"],
            "commit_count_by_repo": dict(b["commit_count_by_repo"]),
            "sessions": b["sessions"],
            "session_count": b["session_count"],
            "session_count_by_date": dict(b["session_count_by_date"]),
            "session_cost": float(round(b["session_cost"], 4)) if b["session_cost_known"] else None,
            "slack_threads": b["slack_threads"],
            "slack_decisions": b["slack_decisions"],
            "slack_msgs": b["slack_msgs"],
            "active_days": sorted(b["active_days"]),
            "timeline": b["timeline"],
        }

    # All canonical projects (idle ones get empty bucket)
    for canonical in meta:
        if canonical not in out_projects:
            out_projects[canonical] = {
                "shipped": [], "opened_prs": [], "commits": [], "commit_count_by_repo": {},
                "sessions": [], "session_count": 0, "session_count_by_date": {}, "session_cost": 0.0,
                "slack_threads": [], "slack_decisions": [], "slack_msgs": 0,
                "active_days": [], "timeline": [],
            }

    out = {
        "week": week_label,
        "range": {"start": monday.isoformat(), "end": sunday.isoformat()},
        "days_with_data": days_with_data,
        "missing_days": missing_days,
        "coverage": coverage,
        "unmapped_units": sorted(unmapped_units),
        "provisional_revision": args.provisional,
        "projects": out_projects,
        "unmapped_channels": dict(sorted(unmapped_channels.items(), key=lambda x: -x[1])),
    }

    payload = json.dumps(out, indent=2, default=str)
    if args.out:
        Path(args.out).write_text(payload)
        print(f"Wrote {args.out}", file=sys.stderr)
    else:
        print(payload)


if __name__ == "__main__":
    main()
