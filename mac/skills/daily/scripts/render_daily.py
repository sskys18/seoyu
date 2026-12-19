#!/usr/bin/env python3
"""Render an immutable collector snapshot without completing or inventing TODOs."""
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ace_paths import ACE_PATHS
sys.path.insert(0, str(Path(__file__).resolve().parent))
import day_records

KST = timezone(timedelta(hours=9))
PR_NUMBERS = 4
SLACK_PER_CHANNEL = 3
SLACK_TEXT = 80
SESSION_TITLES = 3
SESSION_TITLE = 50
def _github_identities():
    with open(os.environ["SEOYU_PROFILE"], encoding="utf-8") as stream:
        return tuple(json.load(stream)["github_users"])
# Notes rendered before 2026-09 wrote these section headings with an em-dash; they are replaced like the hyphen form.
KEPT_SOURCES = frozenset({"slack", "sessions"})
DECISIONS_LABEL = "**결정**"
INSIGHTS_LABEL = "**인사이트**"
LEGACY_SECTION = re.compile("^## (GitHub|Errors|Slack|Sessions) \u2014 ")
SOURCE_REF_FIELDS = frozenset({
    "document_id", "path", "locator", "file_sha256", "section_sha256",
    "parser", "urls", "published_at", "observed_at",
})


def day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{6}", value):
        raise ValueError("Dates must be YYMMDD")
    return datetime.strptime("20" + value, "%Y%m%d").replace(tzinfo=KST)


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Coverage requires timezone offsets")
    return parsed


def number(value, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Missing numeric collector field")
    if not math.isfinite(value) or value < 0 or (integer and type(value) is not int):
        raise ValueError("Invalid numeric collector field")
    return value


def text(value):
    return str(value).replace("\u2014", " - ").replace("\r", " ").replace("\n", " ")


def cell(value):
    return text(value).replace("|", "\\|")


def session_stats(rows):
    project_costs = defaultdict(Decimal)
    unknown_projects = set()
    for row in rows:
        if row["cost_estimate"] is None:
            unknown_projects.add(row["project"])
        else:
            project_costs[row["project"]] += Decimal(str(row["cost_estimate"]))
    errors_known = all(r["error_count"] is not None for r in rows)
    tokens_known = all(r["total_tokens"] is not None for r in rows)
    return {"count": len({(r.get("source"), r["session_id"]) for r in rows}), "session_days": len(rows),
            "errors": sum(r["error_count"] for r in rows) if errors_known else None,
            "error_sessions": len({(r.get("source"), r["session_id"]) for r in rows if r["error_count"]}),
            "error_session_days": sum((r["error_count"] or 0) > 0 for r in rows),
            "tokens": sum(r["total_tokens"] for r in rows) if tokens_known else None,
            "cost": None if unknown_projects else float(sum(project_costs.values(), Decimal(0))),
            "projects": dict(sorted(Counter(r["project"] for r in rows).items())),
            "project_costs": {project: None if project in unknown_projects else str(project_costs[project])
                              for project in sorted({r["project"] for r in rows})},
            "project_count_scope": "session_days", "usage_scope": "kst_day"}


def _validate_knowledge_links(links):
    if not isinstance(links, list):
        raise ValueError("knowledge_links must be a list")
    for link in links:
        if not isinstance(link, dict) or set(link) != {"topic_path", "source_refs", "reason"}:
            raise ValueError("Invalid knowledge link structure")
        if not isinstance(link["topic_path"], str) or not link["topic_path"]:
            raise ValueError("Knowledge link topic_path must be a nonempty string")
        if not isinstance(link["reason"], str) or not link["reason"]:
            raise ValueError("Knowledge link reason must be a nonempty string")
        refs = link["source_refs"]
        if not isinstance(refs, list) or not refs:
            raise ValueError("Knowledge links require source_refs")
        if any(not isinstance(ref, dict) or set(ref) != SOURCE_REF_FIELDS for ref in refs):
            raise ValueError("Knowledge source_refs must contain canonical nine-field SourceRefs")


def validate(snapshot):
    if not isinstance(snapshot, dict):
        raise ValueError("Snapshot must be an object")
    if "vault_path" in snapshot:
        raise ValueError("Snapshot must not configure vault_path")
    today = snapshot["today"]
    dates = snapshot["dates"]
    if not isinstance(dates, list) or not dates or any(not isinstance(date, str) for date in dates):
        raise ValueError("dates must be nonempty and unique")
    if len(set(dates)) != len(dates):
        raise ValueError("dates must be nonempty and unique")
    corrections = snapshot.get("correction_dates", [])
    expected = snapshot.get("expected_revisions", {})
    if (not isinstance(corrections, list) or any(not isinstance(value, str) for value in corrections) or
            len(set(corrections)) != len(corrections) or
            any(value not in dates for value in corrections) or not isinstance(expected, dict) or
            any(key not in dates or not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                for key, value in expected.items()) or any(date not in expected for date in corrections)):
        raise ValueError("Corrections require selected dates and expected revision hashes")
    if today is None:
        # A backfill re-renders past dates only. Workflow Insights belong to the morning a run happened, so a
        # backfill carries none.
        if snapshot["knowledge_links"]:
            raise ValueError("A backfill (today null) carries no insights or knowledge links")
        midnight = datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0)
        if any(day(date) >= midnight for date in dates):
            raise ValueError("Backfill dates must be before today")
    else:
        today_value = day(today)
        for date in dates:
            value = day(date)
            if not today_value - timedelta(days=6) <= value <= today_value:
                raise ValueError("Batch dates must be a subset of the seven KST dates ending at today")
    github = snapshot["github"]
    if not isinstance(github, dict):
        raise ValueError("github must be an object")
    if github.get("status") != "error":
        coverage = github["coverage"]
        start, end = timestamp(coverage["start"]), timestamp(coverage["end_exclusive"])
        if end <= start:
            raise ValueError("Invalid GitHub interval")
        days = github["days"]
        if not isinstance(days, dict):
            raise ValueError("GitHub days must be an object")
        for date in dates:
            beginning = day(date)
            if not start <= beginning or beginning + timedelta(days=1) > end:
                raise ValueError("Date outside GitHub coverage")
            record = days[beginning.strftime("%Y-%m-%d")]
            if not isinstance(record, dict):
                raise ValueError("GitHub daily payload must be an object")
            if record.get("status") != "error":
                if (timestamp(record["coverage"]["start"]) != beginning or
                        timestamp(record["coverage"]["end_exclusive"]) != beginning + timedelta(days=1)):
                    raise ValueError("GitHub day coverage mismatch")
                users = record.get("users")
                identities = _github_identities()
                if (not isinstance(users, list) or len(users) != len(identities) or
                        any(not isinstance(user, str) for user in users) or
                        set(users) != set(identities)):
                    raise ValueError("GitHub snapshot must cover both configured identities")
    for date in dates:
        slack = snapshot["slack"][date]
        if not isinstance(slack, dict):
            raise ValueError("Slack daily payload must be an object")
    rows = snapshot["sessions"]
    partial_sessions = isinstance(rows, dict) and rows.get("status") == "partial"
    if isinstance(rows, dict) and rows.get("status") == "error":
        rows = None
    elif isinstance(rows, dict) and rows.get("status") in ("complete", "partial"):
        rows = rows.get("rows")
    elif not isinstance(rows, list):
        raise ValueError("sessions must be daily rows or a source error")
    if rows is not None and not isinstance(rows, list):
        raise ValueError("Session collector rows must be a list")
    if rows is not None:
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Session rows must be objects")
            identity = (row.get("source"), row["session_id"], row["date"])
            if identity[0] not in ("gjc", "codex", "claude") or identity in seen:
                raise ValueError("Missing or duplicate (session_id, date)")
            if not isinstance(identity[1], str) or not identity[1] or not isinstance(identity[2], str):
                raise ValueError("Session date must be a YYMMDD string")
            seen.add(identity)
            if row["date"] not in dates:
                raise ValueError("Session date outside requested batch")
            if row.get("usage_scope") != "kst_day":
                raise ValueError("Sessions require usage_scope kst_day")
            for field in ("error_count", "total_tokens", "total_tools"):
                if row[field] is not None or not partial_sessions:
                    number(row[field], integer=True)
            if row["cost_estimate"] is not None or not partial_sessions:
                number(row["cost_estimate"])
            if row["duration_min"] is not None or not partial_sessions:
                number(row["duration_min"])
            if not isinstance(row["project"], str) or not row["project"]:
                raise ValueError("Missing session project")
    matches = snapshot.get("matches")
    if not isinstance(matches, dict) or set(matches) != set(dates):
        raise ValueError("Snapshot must include frozen effort matches for each date")
    for date in dates:
        matched = matches[date]
        if not isinstance(matched, dict) or not isinstance(matched.get("project_of"), dict) or not isinstance(matched.get("unclassified"), list):
            raise ValueError("Invalid frozen effort matches")
        project_of, unclassified = matched["project_of"], matched["unclassified"]
        if (any(not isinstance(key, str) or not key or not isinstance(value, str) or not value for key, value in project_of.items()) or
                any(not isinstance(item, str) or not item for item in unclassified) or
                len(set(unclassified)) != len(unclassified) or set(project_of) & set(unclassified)):
            raise ValueError("Conflicting frozen effort matches")
        required = {f"session {row['source']}/{row['session_id']}" for row in rows or [] if row["date"] == date}
        github_day = {} if github.get("status") == "error" else github["days"][day(date).strftime("%Y-%m-%d")]
        for key in ("commits", "local_commits", "pull_requests", "reviews_given", "issues"):
            required.update(item["repo"] for item in github_day.get(key, []) if item.get("repo"))
        slack_day = snapshot["slack"][date]
        channels = set((slack_day.get("channels") or {}).keys())
        channels.update(item.get("channel") for key in ("my_messages", "threads", "decisions")
                        for item in slack_day.get(key, []) if item.get("channel"))
        required.update("slack " + channel for channel in channels)
        if not required <= set(project_of) | set(unclassified):
            raise ValueError("Frozen effort matches omit observed units")
    _validate_knowledge_links(snapshot["knowledge_links"])
    _validate_summaries(snapshot["summaries"], dates)
    kept = snapshot.get("kept", {})
    # A backfill keeps a note's existing section for a source that can no longer be collected (Slack history and
    # session transcripts age out); re-collecting it would replace a real record with empty activity.
    if (not isinstance(kept, dict) or (kept and today is not None)
            or any(date not in dates or not isinstance(sources, list) or not sources
                   or not set(sources) <= KEPT_SOURCES for date, sources in kept.items())):
        raise ValueError("kept maps backfill dates to slack and/or sessions")
    if rows is not None and any("sessions" in kept.get(row["date"], []) for row in rows):
        raise ValueError("A kept sessions date carries no session rows")
    return rows


def _validate_summaries(summaries, dates):
    if not isinstance(summaries, dict) or set(summaries) != set(dates):
        raise ValueError("summaries must hold exactly one entry per selected date")
    for summary in summaries.values():
        if (not isinstance(summary, dict)
                or not {"overview", "projects"} <= set(summary) <= {"overview", "projects", "decisions", "insights", "proposals"}):
            raise ValueError("A day summary has overview, projects and optional decisions, insights and proposals")
        for field in ("decisions", "insights"):
            items = summary.get(field, [])
            if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
                raise ValueError(f"Summary {field} must be a list of nonempty strings")
        for proposal in summary.get("proposals", []):
            if (not isinstance(proposal, dict) or set(proposal) != {"unit", "project", "new_project", "reason"}
                    or not all(isinstance(proposal[k], str) and proposal[k].strip() for k in ("unit", "project", "reason"))
                    or not isinstance(proposal["new_project"], bool)):
                raise ValueError("A project proposal has unit, project, new_project and reason")
        if not isinstance(summary["overview"], str) or not summary["overview"].strip():
            raise ValueError("A day summary needs a nonempty overview")
        if not isinstance(summary["projects"], list):
            raise ValueError("Summary projects must be a list")
        for project in summary["projects"]:
            if (not isinstance(project, dict) or not {"name", "did"} <= set(project) <= {"name", "did", "next"}
                    or not isinstance(project["name"], str) or not project["name"].strip()
                    or not isinstance(project["did"], list) or not project["did"]
                    or any(not isinstance(item, str) or not item.strip() for item in project["did"])
                    or not isinstance(project.get("next", ""), str)):
                raise ValueError("Summary project needs a name, nonempty did items and an optional next string")


def unavailable(name, source):
    return f"## {name} - WARNING: Unavailable\n\nSource error: {text(source.get('error', 'Source error'))}\n"


def short(value, limit):
    value = text(value).strip()
    return value if len(value) <= limit else value[:limit - 3].rstrip() + "..."


def pr_ref(repo, number):
    """A GitHub link for an `owner/repo` PR; a local clone path has no URL."""
    if re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return f"[#{number}](https://github.com/{repo}/pull/{number})"
    return f"#{number}"


def repo_line(repo, commits, prs):
    """One line per repository: commit count, line delta and its PRs by number and event, linked to GitHub."""
    parts = []
    if commits:
        parts.append(f"{len(commits)} commits +{sum(c['insertions'] for c in commits)} "
                     f"-{sum(c['deletions'] for c in commits)}")
    by_event = defaultdict(list)
    for pr in sorted(prs, key=lambda p: p["number"]):
        by_event[next(e for e in ("merged", "opened", "closed") if e in pr["events"])].append(pr["number"])
    for event in ("merged", "opened", "closed"):
        numbers = by_event.get(event)
        if numbers:
            listed = (", ".join(pr_ref(repo, n) for n in numbers) if len(numbers) <= PR_NUMBERS
                      else f"{pr_ref(repo, numbers[0])}-{pr_ref(repo, numbers[-1])}")
            parts.append(f"{len(numbers)} PR {event} ({listed})")
    return f"- **{text(repo.split('/')[-1])}** " + " · ".join(parts)


def github_section(source):
    if source.get("status") == "error":
        return unavailable("GitHub", source), None, {"status": "error"}
    # The collector reconciles SHA and comparable stable patch IDs. Subjects are
    # not identities: independent changes can have exactly the same subject.
    local = source.get("local_commits", [])
    commits, prs = source["commits"] + local, source["pull_requests"]
    reviews, issues = source["reviews_given"], source["issues"]
    stats = {"commits": len(commits), "local_commits": len(local),
             "prs_opened": sum("opened" in p["events"] for p in prs),
             "prs_merged": sum("merged" in p["events"] for p in prs),
             "reviews": len(reviews), "issues_closed": sum("closed" in i["events"] for i in issues),
             "lines_added": sum(number(c["insertions"], True) for c in commits),
             "lines_removed": sum(number(c["deletions"], True) for c in commits),
             "repos": sorted({i["repo"].split("/")[-1] for group in (commits, prs, reviews, issues) for i in group})}
    active = any((commits, prs, reviews, issues, source["stars"]))
    local_note = f" ({len(local)} local)" if local else ""
    lines = [f"## GitHub - {len(commits)} commits{local_note}, {stats['prs_merged']} PRs merged, +{stats['lines_added']} -{stats['lines_removed']}" if active else "## GitHub - No activity", ""]
    by_repo = defaultdict(lambda: ([], []))
    for commit in commits:
        by_repo[commit["repo"]][0].append(commit)
    for pr in prs:
        by_repo[pr["repo"]][1].append(pr)
    # Busiest repository first; what the work was is told by the Summary above.
    for repo, (repo_commits, repo_prs) in sorted(
            by_repo.items(), key=lambda item: (-len(item[1][0]) - len(item[1][1]), item[0])):
        lines.append(repo_line(repo, repo_commits, repo_prs))
    if reviews:
        lines.append("- Reviews: " + ", ".join(
            f"{text(r['repo'].split('/')[-1])}{pr_ref(r['repo'], r['pr_number'])} {text(r['state']).lower()}"
            for r in sorted(reviews, key=lambda r: (r["repo"], r["pr_number"], r["review_id"]))))
    if issues:
        lines.append("- Issues: " + ", ".join(
            f"{text(i['repo'].split('/')[-1])}#{i['number']} {'/'.join(i['events'])}"
            for i in sorted(issues, key=lambda i: (i["repo"], i["number"]))))
    if source["stars"]:
        lines.append("- Starred (retained events only): " + ", ".join(map(text, sorted(source["stars"]))))
    coverage = dict(source["coverage"])
    coverage["partial_file_count"] = sum(c.get("files_changed") is None for c in commits)
    if coverage["partial_file_count"]:
        lines.append(f"- File counts unavailable for {coverage['partial_file_count']} commits (GitHub caps commit files).")
    return "\n".join(lines) + "\n", stats, coverage


def slack_section(source):
    bridge = source.get("telegram_bridge", {})
    if source.get("status") == "error":
        return unavailable("Slack", source), None, {"status": "error"}
    bridge_error = bridge.get("status") == "error"
    tags = {} if bridge_error else bridge.get("tags", {})
    messages = number(source["messages_sent"], True)
    stats = {"messages": messages, "approximate": source["approximate"],
             "threads": len(source["threads"]), "decisions": len(source["decisions"]),
             "channels": sorted(source["channels"]), "telegram_bridge_tags": sorted(tags),
             "telegram_bridge_msgs": sum(t["count"] for t in tags.values())}
    title = (f"{ '~' if source['approximate'] else ''}{messages} messages, {len(source['threads'])} threads, {len(source['channels'])} channels, {len(tags)} TG tags" if messages or tags else "No activity")
    if bridge_error:
        title = "WARNING: bridge unavailable; Slack coverage incomplete"
    lines = ["## Slack - " + title, ""]
    written = defaultdict(list)
    for message in source["my_messages"]:
        written[message["channel"]].append(message)
    for channel, count in sorted(source["channels"].items()):
        shown = written[channel][:SLACK_PER_CHANNEL]
        line = f"- **{text(channel)}** ({count})"
        if shown:
            line += ": " + " / ".join(short(m["text"], SLACK_TEXT) for m in shown)
        if count > len(shown):
            line += f" (+{count - len(shown)} more)"
        lines.append(line)
    for thread in source["threads"]:
        lines.append(f"- Thread {text(thread['channel'])}: {short(thread['topic'], SLACK_TEXT)} ({thread['total_msgs']} msgs)")
    for decision in source["decisions"]:
        lines.append(f"- Decision {text(decision['channel'])}: {short(decision['text'], SLACK_TEXT)}")
    if bridge_error:
        lines.append("- WARNING: #company-telegram read failed: " + text(bridge.get("error", "Source error")))
    if tags:
        lines.append("- Telegram bridge: " + ", ".join(
            f"[{text(tag)}] {entry['count']}"
            for tag, entry in sorted(tags.items(), key=lambda pair: (-pair[1]["count"], pair[0]))))
    return "\n".join(lines) + "\n", None if bridge_error else stats, {"status": "error" if bridge_error else source["status"], "approximate": source["approximate"], "bridge_status": bridge.get("status", "absent")}


def sessions_sections(rows, source):
    if rows is None:
        return [unavailable("Errors", source), "## Sessions\n\nWARNING: Unavailable: " + text(source.get("error", "Source error")) + "\n"], None
    stats = session_stats(rows)
    grouped_errors = defaultdict(int)
    unknown = recovered = unknown_sessions = 0
    for row in rows:
        if row["error_count"] is None:
            unknown_sessions += 1
            continue
        accounted = 0
        for group in row.get("error_groups", []):
            count = number(group["count"], True)
            resolution = group.get("resolution")
            if resolution not in ("unresolved", "recovered", "unknown"):
                raise ValueError("Session error resolution must be explicit")
            accounted += count
            if resolution == "unresolved":
                grouped_errors[(group.get("cause") or "unknown cause", row["session_id"])] += count
            elif resolution == "recovered":
                recovered += count
            else:
                unknown += count
        if accounted > row["error_count"]:
            raise ValueError("Session error groups exceed the raw error count")
        unknown += row["error_count"] - accounted
    unresolved = sum(grouped_errors.values())
    title = (f"{unresolved} unresolved, {unknown} resolution unknown, {unknown_sessions} sessions without error coverage"
             if stats["errors"] or unknown_sessions else ("clean" if rows else "no sessions"))
    lines = ["## Errors - " + title, ""]
    for (cause, session_id), count in sorted(grouped_errors.items()):
        lines.append(f"- {text(cause)} ({text(session_id)[:8]}): {count} unresolved")
    if recovered:
        lines.append(f"- Recovered: {recovered}; raw events remain in private input.")
    error_section = "\n".join(lines) + "\n"
    lines = ["## Sessions", ""]
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["project"]].append(row)
    if not rows:
        lines.append("No sessions for this date.")
    else:
        lines += ["Costs are native estimates, not billing.", ""]
    for project, group in sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0])):
        group = sorted(group, key=lambda r: (r["start_time"], r["session_id"]))
        totals = session_stats(group)
        titles = [short(r["title"], SESSION_TITLE) for r in group if r["title"].strip()][:SESSION_TITLES]
        named = sum(1 for r in group if r["title"].strip())
        cost = "unknown" if totals["cost"] is None else f"~${totals['cost']:.2f}"
        errors = "unknown" if totals["errors"] is None else str(totals["errors"])
        line = (f"- **{text(project)}** {len(group)} session{'s' if len(group) > 1 else ''}, "
                f"{cost}, {errors} raw error events")
        if titles:
            line += ": " + "; ".join(titles) + (f" (+{named - len(titles)} more)" if named > len(titles) else "")
        lines.append(line)
    return [error_section, "\n".join(lines) + "\n"], stats


def operations_sections(source, date):
    headline = ["## Operations"]
    if source is None:
        headline.append("- Coverage unavailable: operations bindings not supplied.")
        return "\n".join(headline), "## Operations detail\n\nCoverage unavailable.\n"
    if not isinstance(source, dict) or source.get("date") != date:
        raise ValueError("Operations input must match the Daily date")
    window = source.get("window")
    if (not isinstance(window, dict) or timestamp(window["start"]) != day(date) or
            timestamp(window["end_exclusive"]) != day(date) + timedelta(days=1)):
        raise ValueError("Operations input must cover the exact KST day")
    gateway, forum = source.get("gateway"), source.get("forum")
    if not isinstance(gateway, dict) or not isinstance(forum, dict):
        raise ValueError("Operations input requires gateway and forum coverage")
    if gateway.get("status") == "complete":
        stages = gateway["runs_by_current_stage"]
        deliveries = gateway["deliveries_created_by_current_state"]
        for mapping in (stages, deliveries):
            if not isinstance(mapping, dict):
                raise ValueError("Operations counts must be mappings")
            for count in mapping.values():
                number(count, True)
        failures = gateway["failures_by_code_and_current_stage"]
        unresolved = sum(number(item["count"], True) for item in failures
                         if item["stage"] in ("failed", "failed_no_retry", "contract_unmet"))
        unknown = sum(number(item["count"], True) for item in failures
                      if item["stage"] not in ("failed", "failed_no_retry", "contract_unmet", "delivered", "authored_no_delivery"))
        headline.append(f"- Monitor runs: {sum(stages.values())}; unresolved failures: {unresolved}; resolution unknown: {unknown}.")
        headline.append(f"- Deliveries created: {sum(deliveries.values())}; currently confirmed: {deliveries.get('confirmed', 0)}.")
    else:
        headline.append("- Gateway coverage unavailable.")
    if forum.get("status") == "complete":
        topics = forum["posts_by_topic"]
        if not isinstance(topics, dict):
            raise ValueError("Forum topic counts must be a mapping")
        for count in topics.values():
            number(count, True)
        headline.append("- Forum posts by topic: " + (", ".join(f"{text(key)} {value}" for key, value in sorted(topics.items())) or "none observed") + ".")
    else:
        headline.append("- Forum coverage unavailable.")
    broker = source.get("broker") or {"status": "unavailable"}
    if broker.get("status") == "complete":
        models = broker.get("usage_by_model")
        if not isinstance(models, dict):
            raise ValueError("Broker usage must be a model mapping")
        for model, usage in sorted(models.items()):
            if not isinstance(model, str) or not model or not isinstance(usage, dict) or set(usage) != {"tokens", "calls"}:
                raise ValueError("Invalid broker model usage")
            for value in usage.values():
                if value is not None:
                    number(value, True)
            headline.append(f"- Broker {text(model)}: {usage['calls'] if usage['calls'] is not None else 'unknown'} calls, "
                            f"{usage['tokens'] if usage['tokens'] is not None else 'unknown'} tokens.")
    else:
        headline.append("- Broker usage coverage unavailable.")
    detail = "## Operations detail\n\n```json\n" + json.dumps(source, ensure_ascii=False, sort_keys=True, indent=2) + "\n```\n"
    return "\n".join(headline), detail


def run_label(snapshot):
    return snapshot["today"] or "backfill-" + max(snapshot["dates"])


def note_path(vault, date):
    return vault / ACE_PATHS["daily"] / (date[:2] + "-" + date[2:4]) / (date + ".md")


def log_path(vault, date):
    return vault / ACE_PATHS["logs"] / (date + ".md")


def managed_regions(body, regions):
    """Replace only explicitly marked regions, retaining every other byte."""
    marker = re.compile(r"(?m)^<!-- daily:(focus|efforts|atlas|operations|next):(start|end) -->\n")
    matches = list(marker.finditer(body))
    if len(matches) != len(list(re.finditer(r"(?m)^\s*<!--\s*daily:[^\n]*", body))):
        raise ValueError("Malformed or foreign Daily marker")
    ranges, seen, pending = [], set(), None
    for match in matches:
        name, kind = match.groups()
        if kind == "start":
            if pending or name in seen:
                raise ValueError("Duplicate or nested Daily marker")
            pending = match
            seen.add(name)
        else:
            if pending is None or pending.group(1) != name:
                raise ValueError("Unpaired Daily marker")
            ranges.append((pending.start(), match.end(), name))
            pending = None
    if pending:
        raise ValueError("Unpaired Daily marker")
    def block(name):
        return f"<!-- daily:{name}:start -->\n{regions[name].rstrip()}\n<!-- daily:{name}:end -->\n"
    pieces, end = [], 0
    for start, stop, name in ranges:
        pieces.extend((body[end:start], block(name)))
        end = stop
    pieces.append(body[end:])
    missing = [name for name in regions if name not in seen]
    if missing and body and not body.endswith("\n"):
        raise ValueError("Cannot append managed regions after an unterminated authored line")
    pieces.extend(block(name) for name in missing)
    return "".join(pieces)


def _reject_symlink_components(path):
    cursor = Path(path.anchor)
    for part in path.parts[1:]:
        cursor /= part
        try:
            info = cursor.lstat()
        except FileNotFoundError:
            continue
        except NotADirectoryError as error:
            raise ValueError(f"Path component is not a directory: {cursor}") from error
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Symlink path refused: {cursor}")


def _root_directory(value, label):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError(f"{label} path must be absolute")
    path = Path(os.path.abspath(path))
    _reject_symlink_components(path)
    try:
        info = path.lstat()
    except OSError as error:
        raise ValueError(f"{label} directory is unavailable: {path}") from error
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"{label} path is not a directory: {path}")
    return path


def _read_canonical_note(vault, date):
    legacy = vault / (date + ".md")
    if os.path.lexists(legacy):
        raise ValueError(f"migration-required: legacy root daily note exists: {legacy}")

    path = note_path(vault, date)
    relative = path.relative_to(vault)
    cursor = vault
    for index, part in enumerate(relative.parts):
        cursor /= part
        try:
            info = cursor.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Canonical daily path is a symlink: {cursor}")
        final = index == len(relative.parts) - 1
        if not final and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Canonical daily path collision: {cursor}")
        if final:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Canonical daily note is not a regular file: {path}")
            if info.st_size == 0:
                raise ValueError(f"Canonical daily note is empty: {path}")
            content = path.read_bytes()
            try:
                content.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError(f"Canonical daily note is not UTF-8: {path}") from None
            return content
    return None


def _read_detail_log(vault, date):
    path = log_path(vault, date)
    cursor = vault
    for part in path.relative_to(vault).parts:
        cursor /= part
        try:
            info = cursor.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Detail log path is a symlink: {cursor}")
        if cursor != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Detail log path collision: {cursor}")
        if cursor == path and not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Detail log is not a regular file: {path}")
    content = path.read_bytes()
    if not content.startswith(f"<!-- daily:log:{date} -->\n".encode()):
        raise ValueError(f"Unowned detail log collision: {path}")
    return content


def _parse_note(core, content, path):
    try:
        metadata, body = core.parse_note(content)
    except Exception:
        raise ValueError(f"Canonical daily note parsing failed; reviewed migration required: {path}") from None
    if metadata is None or not isinstance(metadata, dict):
        raise ValueError(f"Canonical daily note requires reviewed migration for usable frontmatter: {path}")
    return metadata, body


def _render_batch(snapshot, vault_path, core):
    if not callable(getattr(core, "parse_note", None)) or not callable(getattr(core, "patch_frontmatter", None)):
        raise TypeError("core must provide canonical parse_note and patch_frontmatter")
    rows = validate(snapshot)
    vault = _root_directory(vault_path, "Vault")
    rendered = {}
    source_states = {}
    for date in sorted(snapshot["dates"]):
        path = note_path(vault, date)
        source_bytes = _read_canonical_note(vault, date)
        source_states[path] = source_bytes
        detail_path = log_path(vault, date)
        source_states[detail_path] = _read_detail_log(vault, date)
        if source_bytes is None:
            try:
                original = core.patch_frontmatter("", {
                    "type": "daily", "title": date, "date": day(date).strftime("%Y-%m-%d"),
                    "aliases": [], "tags": [],
                })
            except Exception:
                raise ValueError(f"Cannot create canonical daily frontmatter: {path}") from None
            metadata, parsed_body = _parse_note(core, original, path)
            if parsed_body:
                raise ValueError(f"Canonical daily frontmatter unexpectedly contains a body: {path}")
            header_prefix = original[:len(original) - len(parsed_body)]
            body = f"# {date}\n\n## TODO\n\n"
        else:
            try:
                original = source_bytes.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError(f"Canonical daily note is not UTF-8: {path}") from None
            metadata, parsed_body = _parse_note(core, original, path)
            header_prefix = original[:len(original) - len(parsed_body)]
            body = parsed_body
        canonical_date = day(date).date()
        stored_date = metadata.get("date")
        if (metadata.get("type") != "daily" or not isinstance(metadata.get("title"), str) or
                not metadata["title"] or stored_date not in (canonical_date, canonical_date.isoformat()) or
                not isinstance(metadata.get("aliases"), list) or
                any(not isinstance(alias, str) for alias in metadata["aliases"]) or
                not isinstance(metadata.get("tags"), list) or
                any(not isinstance(tag, str) for tag in metadata["tags"])):
            raise ValueError(f"Canonical daily metadata requires reviewed migration: {path}")

        github = snapshot["github"]
        gh_source = github if github.get("status") == "error" else github["days"][day(date).strftime("%Y-%m-%d")]
        gh, gh_stats, gh_coverage = github_section(gh_source)
        kept = snapshot.get("kept", {}).get(date, [])
        if "sessions" in kept:
            session_sections, session_data = [None, None], metadata.get("stats", {}).get("sessions")
        else:
            daily_rows = None if rows is None else [row for row in rows if row["date"] == date]
            session_sections, session_data = sessions_sections(daily_rows, snapshot["sessions"])
        if "slack" in kept:
            slack = None
            slack_stats = metadata.get("stats", {}).get("slack")
            slack_coverage = metadata.get("stat_coverage", {}).get("slack")
        else:
            slack, slack_stats, slack_coverage = slack_section(snapshot["slack"][date])
        if not isinstance(metadata.get("stats", {}), dict) or not isinstance(metadata.get("stat_coverage", {}), dict):
            raise ValueError(f"Canonical daily renderer metadata is unusable: {path}")
        updates = {
            "daily_schema": 3,
            "stats": {**metadata.get("stats", {}), "github": gh_stats, "slack": slack_stats, "sessions": session_data},
            "stat_coverage": {
                **metadata.get("stat_coverage", {}),
                "github": gh_coverage,
                "slack": slack_coverage,
                "sessions": (metadata.get("stat_coverage", {}).get("sessions") if "sessions" in kept else
                             {"status": "error" if rows is None else snapshot["sessions"].get("status", "complete") if isinstance(snapshot["sessions"], dict) else "complete",
                              "providers": snapshot["sessions"].get("coverage", {}) if isinstance(snapshot["sessions"], dict) else {},
                              "usage_scope": "kst_day", "duration_scope": "elapsed_event_window_not_work_time", "cost_scope": "native_cost_estimate_not_billing"}),
            },
        }
        summary = snapshot["summaries"][date]
        focus = ["## Focus", "", text(summary["overview"])]
        for label, field in ((DECISIONS_LABEL, "decisions"), (INSIGHTS_LABEL, "insights")):
            if summary.get(field):
                focus.extend(("", label))
                focus.extend("- " + text(item) for item in summary[field])
        efforts = ["## Efforts"]
        next_items = ["## Next"]
        for project in summary["projects"]:
            name = project["name"]
            candidates = ([vault / ACE_PATHS[key] / name / "_index.md"
                          for key in ("on", "ongoing", "simmering", "sleeping")]
                          if name not in (".", "..") and "/" not in name and "\\" not in name else [])
            for candidate in candidates:
                _reject_symlink_components(candidate)
            hubs = [candidate for candidate in candidates if candidate.is_file()]
            if len(hubs) > 1:
                raise ValueError(f"Ambiguous effort hub: {name}")
            heading = (f"[[{hubs[0].relative_to(vault).with_suffix('').as_posix()}|{text(name)}]]"
                       if hubs else text(name))
            efforts.append(f"### {heading}")
            efforts.extend("- " + text(item) for item in project["did"])
            if project.get("next"):
                next_items.append(f"- {text(project['name'])}: {text(project['next'])}")
        atlas = ["## Atlas"]
        for link in snapshot["knowledge_links"]:
            atlas.append(f"- [[{text(link['topic_path'])}]] - {text(link['reason'])}")
        for proposal in summary.get("proposals", []):
            next_items.append(f"- Pending effort match: {text(proposal['unit'])} -> {text(proposal['project'])}: {text(proposal['reason'])}")
        operations = snapshot.get("operations", {}).get(date)
        operation_summary, operation_detail = operations_sections(operations, date)
        operation_summary += f"\n- Detail: [[{ACE_PATHS['logs']}/{date}|{date}]]"
        failed = []
        if gh_source.get("status") == "error":
            failed.append("GitHub: " + text(gh_source.get("error", "unavailable")))
        if isinstance(snapshot["sessions"], dict) and snapshot["sessions"].get("status") == "error":
            failed.append("Sessions: " + text(snapshot["sessions"].get("error", "unavailable")))
        slack_source = snapshot["slack"][date]
        if slack_source.get("status") == "error":
            failed.append("Slack: " + text(slack_source.get("error", "unavailable")))
        bridge = slack_source.get("telegram_bridge") or {}
        if bridge.get("status") == "error":
            failed.append("Slack bridge: " + text(bridge.get("error", "unavailable")))
        if slack_stats is not None and (slack_stats["messages"] or slack_stats["threads"] or
                                        slack_stats["decisions"] or slack_stats["telegram_bridge_msgs"] or
                                        slack_stats["approximate"]):
            operation_summary += (f"\n- Slack: {slack_stats['messages']} messages, {slack_stats['threads']} threads, "
                                  f"{slack_stats['decisions']} decisions; "
                                  f"{slack_stats['telegram_bridge_msgs']} bridge messages" +
                                  (" (partial coverage)." if slack_stats["approximate"] else "."))
        if failed:
            operation_summary += "\n" + "\n".join("- Source failure: " + item for item in failed)
        regions = {
            "focus": "\n".join(focus),
            "efforts": "\n".join(efforts),
            "atlas": "\n".join(atlas),
            "operations": operation_summary,
            "next": "\n".join(next_items),
        }
        rendered_body = managed_regions(body, regions)
        candidate = header_prefix + rendered_body
        try:
            patched = core.patch_frontmatter(candidate, updates)
            _patched_metadata, patched_body = _parse_note(core, patched, path)
            if patched_body != rendered_body:
                raise ValueError("Canonical patch changed the daily body")
        except Exception:
            raise ValueError(f"Canonical daily metadata patch failed: {path}") from None
        rendered[path] = patched
        detail_sections = [gh, *[section for section in (session_sections[0], slack, session_sections[1]) if section], operation_detail]
        rendered[detail_path] = f"<!-- daily:log:{date} -->\n# {date} detail\n\n" + "\n".join(detail_sections)
    return vault, rows, rendered, source_states


def render_snapshot(snapshot, vault_path, *, core):
    """Return canonical Path -> UTF-8 text without writing or creating paths."""
    return _render_batch(snapshot, vault_path, core)[2]


def effective_snapshot(snapshot, vault):
    """Replace explicitly retained sources with the committed, receipt-bound inputs."""
    validate(snapshot)
    if not snapshot.get("kept"):
        return snapshot
    result = deepcopy(snapshot)
    store = day_records.DayRecords(vault, create=False)
    for date, names in result["kept"].items():
        prior = store.read(date)
        if prior is None:
            raise ValueError(f"Retained sources require a committed day: {date}")
        for name in names:
            source = (prior.get("sources") or {}).get(name)
            if source is None or (isinstance(source, dict) and source.get("status") in ("error", "unavailable")):
                raise ValueError(f"Retained {name} source is unavailable: {date}")
            if name == "slack":
                result["slack"][date] = deepcopy(source)
                prefix = "slack "
            else:
                prior_rows = source.get("rows") if isinstance(source, dict) else source
                current = result["sessions"]
                current_rows = current.get("rows") if isinstance(current, dict) else current
                if not isinstance(prior_rows, list):
                    raise ValueError(f"Retained sessions require exact session rows: {date}")
                if len(result["dates"]) == 1:
                    result["sessions"] = deepcopy(source)
                else:
                    if isinstance(current, dict) and current.get("status") == "error" and current_rows is None:
                        current = {"status": "partial", "rows": [], "coverage": {"collector": current}}
                        result["sessions"] = current
                        current_rows = current["rows"]
                    if not isinstance(current_rows, list):
                        raise ValueError(f"Retained sessions require exact session rows: {date}")
                    current_rows.extend(deepcopy(prior_rows))
                    if isinstance(source, dict) and source.get("status") == "partial":
                        if isinstance(current, list):
                            result["sessions"] = {"status": "partial", "rows": current, "coverage": {}}
                        else:
                            current["status"] = "partial"
                prefix = "session "
            old_matches = prior.get("effort_matches") or {}
            matches = result["matches"][date]
            matches["project_of"] = {key: value for key, value in matches["project_of"].items() if not key.startswith(prefix)}
            matches["project_of"].update({key: value for key, value in (old_matches.get("project_of") or {}).items() if key.startswith(prefix)})
            matches["unclassified"] = [key for key in matches["unclassified"] if not key.startswith(prefix)]
            matches["unclassified"].extend(key for key in old_matches.get("unclassified", []) if key.startswith(prefix))
    result.pop("kept")
    validate(result)
    return result


def _is_within(path, parent):
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _stage_root(project_root, vault, stage_root):
    stage = Path(stage_root)
    if not stage.is_absolute():
        raise ValueError("stage_root path must be absolute")
    stage = Path(os.path.abspath(stage))
    owners = [project_root / ".gjc", vault / ".gjc"]
    owners = list(dict.fromkeys(owners))
    owner = next((candidate for candidate in owners if _is_within(stage, candidate)), None)
    if owner is None:
        raise ValueError("stage_root must be inside project_root/.gjc or vault/.gjc")
    _check_stage_directories(owner, stage)
    return stage, owner


def _check_stage_directories(owner, directory):
    if not _is_within(directory, owner):
        raise ValueError("Staging path escapes its .gjc root")
    cursor = owner
    try:
        info = cursor.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and (stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode)):
        raise ValueError(f"Unsafe .gjc staging root: {cursor}")
    for part in directory.relative_to(owner).parts:
        cursor /= part
        try:
            info = cursor.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Symlink staging path refused: {cursor}")
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Staging path component is not a directory: {cursor}")


def _stage_file_state(owner, target):
    _check_stage_directories(owner, target.parent)
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Symlink staged artifact refused: {target}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Staged artifact collision: {target}")
    return target.read_bytes()


def _make_stage_parents(owner, directory):
    if not _is_within(directory, owner):
        raise ValueError("Staging directory escapes its .gjc root")
    cursor = owner
    directories = [cursor]
    for part in directory.relative_to(owner).parts:
        cursor /= part
        directories.append(cursor)
    for path in directories:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        _check_stage_directories(owner, path)


def _write_stage_artifact(owner, target, content):
    temporary = target.with_name("." + target.name + "." + uuid.uuid4().hex + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            existing = _stage_file_state(owner, target)
            if existing != content:
                raise ValueError(f"Staged artifact drift: {target}")
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    parent = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _verify_source_states(vault, source_states):
    for path, expected in source_states.items():
        actual = (_read_detail_log(vault, path.stem) if path == log_path(vault, path.stem)
                  else _read_canonical_note(vault, path.stem))
        if actual != expected:
            raise RuntimeError(f"Intervening modification: {path}")


def stage_snapshot(snapshot, vault_path, stage_root, *, project_root, core):
    """Stage rendered notes under an explicit .gjc root without touching the vault."""
    vault, rows, rendered, source_states = _render_batch(snapshot, vault_path, core)
    project = _root_directory(project_root, "Project")
    stage, owner = _stage_root(project, vault, stage_root)
    contents = {path: text_value.encode("utf-8") for path, text_value in rendered.items()}
    states = {}
    for path, content in contents.items():
        target = stage / path.relative_to(vault)
        existing = _stage_file_state(owner, target)
        if existing is not None and existing != content:
            raise ValueError(f"Staged artifact drift: {target}")
        states[path] = (target, existing)

    _verify_source_states(vault, source_states)
    for target, _existing in states.values():
        _make_stage_parents(owner, target.parent)
    staged = []
    for path, content in contents.items():
        target, existing = states[path]
        if existing is None:
            _write_stage_artifact(owner, target, content)
        staged.append({
            "path": path.relative_to(vault).as_posix(),
            "staged_path": str(target),
            "before_sha256": None if source_states[path] is None else hashlib.sha256(source_states[path]).hexdigest(),
            "after_sha256": hashlib.sha256(content).hexdigest(),
        })
    dates = sorted(snapshot["dates"])
    return {
        "staged": staged,
        "canonical_notes": {date: note_path(vault, date).relative_to(vault).as_posix() for date in dates},
        "batch_sessions": None if rows is None else session_stats(rows),
        "days": {date: {"activity": None if rows is None else any(row["date"] == date for row in rows),
                        "session_count": None if rows is None else sum(row["date"] == date for row in rows)} for date in dates},
        "knowledge_refs": deepcopy(snapshot["knowledge_links"]),
    }


def apply_snapshot(snapshot, vault_path, runtime, stage_root, *, project_root, core, project_stage=None):
    """Apply each frozen date as one guarded note/log transaction."""
    if project_stage is not None and len(snapshot["dates"]) != 1:
        raise ValueError("An effort stage requires exactly one Daily date")
    project = _root_directory(project_root, "Project")
    vault = _root_directory(vault_path, "Vault")
    snapshot = effective_snapshot(snapshot, vault)
    stage, owner = _stage_root(project, vault, stage_root)
    store = day_records.DayRecords(vault)
    for date_value in sorted(snapshot["dates"]):
        revision = day_records.digest(day_records._bytes(day_records.from_snapshot(snapshot, date_value)))
        journal_path = stage.parent / f"{date_value}-{revision}.journal.json"
        journal_bytes = _stage_file_state(owner, journal_path)
        if journal_bytes is None:
            continue
        if project_stage is not None:
            raise ValueError("Journal recovery cannot accept an effort stage")
        if len(snapshot["dates"]) != 1:
            combined = {"staged": [], "applied_days": {}}
            for selected in sorted(snapshot["dates"]):
                single = deepcopy(snapshot)
                single["dates"] = [selected]
                for key in ("slack", "matches", "summaries", "operations", "expected_revisions"):
                    if key in single:
                        single[key] = {selected: single[key][selected]} if selected in single[key] else {}
                if "correction_dates" in single:
                    single["correction_dates"] = [value for value in single["correction_dates"] if value == selected]
                sessions = single["sessions"]
                rows = sessions.get("rows") if isinstance(sessions, dict) else sessions
                if isinstance(rows, list):
                    filtered = [row for row in rows if row["date"] == selected]
                    if isinstance(sessions, dict):
                        sessions["rows"] = filtered
                    else:
                        single["sessions"] = filtered
                result = apply_snapshot(single, vault, runtime, stage_root, project_root=project, core=core)
                combined["staged"].extend(result["staged"])
                combined["applied_days"].update(result["applied_days"])
            return combined
        manifest_path = stage.parent / f"{date_value}-{revision}.manifest.json"
        receipt_path = stage.parent / f"{date_value}-{revision}.receipt.json"
        journal = json.loads(journal_bytes)
        manifest_bytes = _stage_file_state(owner, manifest_path)
        if manifest_bytes is None or json.loads(manifest_bytes) != journal.get("manifest"):
            raise ValueError("Daily journal does not match its frozen manifest")
        manifest = json.loads(manifest_bytes)
        if manifest.get("run_id") != f"daily-{date_value}-{revision}":
            raise ValueError("Daily journal does not match the frozen revision")
        with store.locked(date_value):
            current = store.pointer(date_value)
            previous = None if current is None else current["revision"]
            expected = snapshot.get("expected_revisions", {}).get(date_value)
            if previous not in (expected, revision):
                raise RuntimeError(f"Daily pointer changed since snapshot freeze: {date_value}")
            if previous == revision:
                store.read(date_value)
                return {"staged": [], "applied_days": {date_value: {"revision": revision,
                        "receipt_path": current["receipt_path"], "manifest_path": str(manifest_path), "pointer": current}}}
            with core.write_lease(runtime, "daily") as lease:
                if os.path.realpath(lease.vault) != os.path.realpath(vault):
                    raise ValueError("Configured vault does not match the installed runtime binding")
                recovered = core.recover(vault, journal_path, "resume", lease=lease)
                if recovered.get("write_state") != "applied":
                    raise RuntimeError(f"Daily recovery was {recovered.get('write_state')}")
                pointer = store.commit(date_value, revision, receipt_path, expected,
                                       manifest_path=manifest_path, core=core, lease=lease,
                                       correction=date_value in snapshot.get("correction_dates", []))
        return {"staged": [], "applied_days": {date_value: {"revision": revision,
                "receipt_path": str(receipt_path), "manifest_path": str(manifest_path), "pointer": pointer}}}
    staged_result = stage_snapshot(
        snapshot, vault, stage_root, project_root=project, core=core
    )
    stage, owner = _stage_root(project, vault, stage_root)
    evidence_dir = stage.parent
    _make_stage_parents(owner, evidence_dir)

    results = {}
    for date_value in sorted(snapshot["dates"]):
        revision = store.freeze(day_records.from_snapshot(snapshot, date_value))
        receipt_path = evidence_dir / f"{date_value}-{revision}.receipt.json"
        manifest_path = evidence_dir / f"{date_value}-{revision}.manifest.json"
        journal_path = evidence_dir / f"{date_value}-{revision}.journal.json"
        project_helper = None
        project_entries, project_files, project_baseline = [], [], None
        if project_stage is not None and date_value == max(snapshot["dates"]):
            import apply_project_stage as project_helper
            project_entries, project_files, project_baseline = project_helper.prepare_stage(
                project_stage, Path(runtime), vault, core, revision)
        with store.locked(date_value):
            current = store.pointer(date_value)
            previous = None if current is None else current["revision"]
            expected = snapshot.get("expected_revisions", {}).get(date_value)
            if previous not in (expected, revision):
                raise RuntimeError(f"Daily pointer changed since snapshot freeze: {date_value}")
            correction = date_value in snapshot.get("correction_dates", [])
            if previous not in (None, revision) and not correction:
                raise ValueError(f"Daily correction requires explicit authorization: {date_value}")
            if previous == revision:
                receipt_path = Path(current["receipt_path"])
                manifest_path = Path(current["manifest_path"])
            receipt_bytes = _stage_file_state(owner, receipt_path)
            if receipt_bytes is not None and project_entries:
                recorded = json.loads(receipt_bytes)
                recorded_hashes = {entry["path"]: entry["after_sha256"] for entry in recorded.get("files", [])}
                if any(recorded_hashes.get(entry["path"]) != entry["after_sha256"] for entry in project_entries):
                    raise ValueError("Existing Daily receipt does not match the staged effort outputs")
            if receipt_bytes is None:
                entries = []
                selected = [item for item in staged_result["staged"] if Path(item["path"]).stem == date_value]
                expected_paths = {note_path(vault, date_value).relative_to(vault).as_posix(),
                                  log_path(vault, date_value).relative_to(vault).as_posix()}
                if {item["path"] for item in selected} != expected_paths or len(selected) != 2:
                    raise ValueError(f"Incomplete Daily pair: {date_value}")
                for staged in selected:
                    relative = staged["path"]
                    before_bytes = (_read_detail_log(vault, date_value) if relative.endswith(f"/Logs/{date_value}.md")
                                    else _read_canonical_note(vault, date_value))
                    before_hash = None if before_bytes is None else hashlib.sha256(before_bytes).hexdigest()
                    if before_hash != staged["before_sha256"]:
                        raise RuntimeError(f"Intervening modification: {relative}")
                    staged_path = Path(staged["staged_path"])
                    if not _is_within(staged_path, stage):
                        raise ValueError(f"Staged Daily artifact escaped its run directory: {relative}")
                    after_bytes = _stage_file_state(owner, staged_path)
                    if after_bytes is None or hashlib.sha256(after_bytes).hexdigest() != staged["after_sha256"]:
                        raise RuntimeError(f"Staged Daily artifact changed: {relative}")
                    after_text = after_bytes.decode("utf-8")
                    before_text = None if before_bytes is None else before_bytes.decode("utf-8")
                    operation = "create" if before_bytes is None else "patch"
                    with core.write_lease(runtime, "daily") as lease:
                        if os.path.realpath(lease.vault) != os.path.realpath(vault):
                            raise ValueError("Configured vault does not match the installed runtime binding")
                        regions = core._validate_patch(relative, "daily", before_text, after_text, operation, str(vault), lease)
                    entries.append({"path": relative, "operation": operation,
                                    "regions": regions,
                                    "before_sha256": before_hash, "after_sha256": staged["after_sha256"],
                                    "protected_sha256": None if before_text is None else core.protected_digest(relative, before_text, "daily"),
                                    "content": after_text})
                entries.extend(project_entries)
                with core.write_lease(runtime, "daily") as lease:
                    if os.path.realpath(lease.vault) != os.path.realpath(vault):
                        raise ValueError("Configured vault does not match the installed runtime binding")
                    if project_helper:
                        if core._git_head(vault) != project_baseline:
                            raise ValueError("Project stage baseline changed")
                        project_helper._verify_staged_files(project_files)
                    manifest = {"schema": core.SCHEMA, "release": lease.release,
                                "run_id": f"daily-{date_value}-{revision}", "root": lease.vault,
                                "baseline": core._git_head(vault), "writer": "daily", "files": entries,
                                "moves": [], "conflicts": []}
                    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
                    _write_stage_artifact(owner, manifest_path, manifest_bytes)
                    receipt = core.apply_manifest(vault, manifest, journal_path, receipt_path, lease=lease)
                    if receipt.get("write_state") != "applied":
                        raise RuntimeError(f"Guarded Daily apply was {receipt.get('write_state')}")
            with core.write_lease(runtime, "daily") as lease:
                pointer = store.commit(date_value, revision, receipt_path, expected, manifest_path=manifest_path,
                                       core=core, lease=lease, correction=correction)
            results[date_value] = {"revision": revision, "receipt_path": str(receipt_path),
                                   "manifest_path": str(manifest_path), "pointer": pointer}
    return {**staged_result, "applied_days": results}


def _configured_path(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(f"config.json must bind {label}")
    if value.startswith("$HOME/"):
        home = os.environ.get("HOME")
        if not home or not Path(home).is_absolute():
            raise ValueError(
                "HOME must be an absolute path for the configured vault binding"
            )
        path = Path(home) / value[len("$HOME/"):]
    elif value.startswith("$SEOYU_ROOT/"):
        with open(os.environ["SEOYU_PROFILE"], encoding="utf-8") as stream:
            root = json.load(stream)["seoyu_root"]
        path = Path(root) / value[len("$SEOYU_ROOT/"):]
    else:
        path = Path(value)
    if not path.is_absolute():
        raise ValueError(f"configured {label} path must be absolute")
    return Path(os.path.abspath(path))


def _load_configured_runtime(runtime):
    runtime = Path(runtime)
    install_path = runtime / "install.json"
    release_path = runtime / "state" / "release.json"
    _reject_symlink_components(install_path)
    _reject_symlink_components(release_path)
    install = json.loads(install_path.read_text(encoding="utf-8"))
    release = json.loads(release_path.read_text(encoding="utf-8"))
    if not isinstance(install, dict) or not isinstance(release, dict):
        raise ValueError("Installed knowledge runtime documents are invalid")
    try:
        manifest_sha256 = hashlib.sha256(json.dumps(
            install, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")).hexdigest()
    except (TypeError, ValueError):
        raise ValueError("Installed knowledge manifest is invalid") from None
    if release.get("manifest_sha256") != manifest_sha256:
        raise ValueError("Install document does not match the release manifest")

    project_root = install.get("project_root")
    source_root_value = install.get("source_root")
    files = install.get("files")
    if (not isinstance(project_root, str) or not Path(project_root).is_absolute() or
            not isinstance(source_root_value, str) or not Path(source_root_value).is_absolute() or
            not isinstance(files, dict)):
        raise ValueError("Installed knowledge bindings are invalid")
    source_root = Path(source_root_value)
    core_relative = "vault-pipeline/vault.py"
    expected = files.get(core_relative)
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Installed knowledge Core hash is missing or invalid")
    core_path = source_root / core_relative
    _reject_symlink_components(core_path)
    if not source_root.is_dir() or not core_path.is_file():
        raise ValueError("Installed knowledge Core is unavailable")
    if hashlib.sha256(core_path.read_bytes()).hexdigest() != expected:
        raise ValueError("Installed knowledge Core does not match the install manifest")

    spec = importlib.util.spec_from_file_location("daily_knowledge_vault", core_path)
    if spec is None or spec.loader is None:
        raise ValueError("Canonical knowledge Core is unavailable")
    core = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = core
    spec.loader.exec_module(core)
    return Path(project_root), core


def main(argv=None):
    import argparse

    if argv is None and len(sys.argv) == 1:
        print(
            "An immutable snapshot is required; use the installed knowledge daily stage command with --snapshot.",
            file=sys.stderr,
        )
        return 2
    parser = argparse.ArgumentParser(description="Guarded Daily snapshot renderer")
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--freeze-date", help="Freeze one selected date without applying it")
    parser.add_argument("--project-stage", help="Include the revision-bound effort stage in the final date's manifest")
    args = parser.parse_args(argv)
    try:
        config_path = Path(__file__).resolve().parent.parent / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        binding = config.get("knowledge")
        if not isinstance(binding, dict):
            raise ValueError("config.json must bind the knowledge runtime and vault")
        runtime = _configured_path(binding.get("runtime"), "knowledge.runtime")
        _reject_symlink_components(runtime)
        vault = _configured_path(binding.get("vault"), "knowledge.vault")
        search = _configured_path(binding.get("search"), "knowledge.search")
        if search != runtime / "bin" / "knowledge":
            raise ValueError(
                "knowledge.search must be the installed search under knowledge.runtime"
            )
        snapshot_path = Path(args.snapshot)
        if not snapshot_path.is_absolute():
            raise ValueError("--snapshot must be an absolute evidence path")
        snapshot_path = Path(os.path.abspath(snapshot_path))
        _reject_symlink_components(snapshot_path)
        evidence_root = vault / ".gjc" / "evidence"
        if not _is_within(snapshot_path, evidence_root):
            raise ValueError("--snapshot must be under the configured vault evidence root")
        info = snapshot_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("--snapshot must be a regular file")
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        validate(snapshot)
        project_root, core = _load_configured_runtime(runtime)
        if args.freeze_date:
            if args.project_stage or args.freeze_date not in snapshot["dates"]:
                raise ValueError("--freeze-date must select a snapshot date and cannot apply a stage")
            store = day_records.DayRecords(_root_directory(vault, "Vault"))
            effective = effective_snapshot(snapshot, vault)
            revision = store.freeze(day_records.from_snapshot(effective, args.freeze_date))
            print(json.dumps({"date": args.freeze_date, "revision": revision}, sort_keys=True))
            return 0
        snapshot_hash = hashlib.sha256(day_records._bytes(snapshot)).hexdigest()
        run_dir = evidence_root / f"daily-{run_label(snapshot)}" / f"render-{snapshot_hash}"
        result = apply_snapshot(
            snapshot,
            vault,
            runtime,
            run_dir / "staged",
            project_root=project_root,
            core=core,
            project_stage=args.project_stage,
        )
        print(json.dumps({
            "write_state": "applied",
            "applied_days": result["applied_days"],
        }, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as error:
        print(f"render_daily: error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
