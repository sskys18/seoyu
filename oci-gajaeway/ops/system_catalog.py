"""Render a privacy-safe catalog of gajae-way automations."""

from __future__ import annotations

import datetime as dt
import html
import json
import math
import sqlite3
import subprocess
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


# Only documented monitor names are public to this page. Trigger payloads, procedures,
# destinations, identifiers, paths, and arbitrary database names are never rendered.
_MONITORS = {
    "sources-x-trending": (
        "X trend alert",
        "A legacy timeline alert that is currently disabled.",
        "No input while paused.",
        "No output while paused.",
        "Paused pending an owner-selected replacement source.",
        "No automatic recovery while disabled.",
    ),
    "sources-x-check": (
        "X story check",
        "A legacy story-verification alert that is currently disabled.",
        "No input while paused.",
        "No output while paused.",
        "Paused pending an owner-selected replacement source.",
        "No automatic recovery while disabled.",
    ),
    "ops-health": (
        "Operations health check",
        "Reports newly detected and resolved host health conditions.",
        "Read-only service, process, log, and alert health signals.",
        "Only actionable health changes are sent to the owner.",
        "The host health checks and the owner notification channel.",
        "Review the reported condition; a later scheduled run checks for recovery.",
    ),
    "efforts-usage-weekly": (
        "Weekly AI usage report",
        "Compares the last full Monday through Sunday with the previous week.",
        "Hourly Mac usage records and gateway model usage, grouped by day in KST.",
        "One private report with tokens, estimated cost, model and tool breakdowns, top projects and a savings tip.",
        "Mac sync and gateway session records. Missing prices make cost estimates partial.",
        "Check the last sync and run history before retrying. The hourly dashboard refreshes independently.",
    ),
    "calendar-morning": (
        "Morning operations brief",
        "Summarizes the day's calendar, current health, and recent operations activity.",
        "Read-only calendar data, a health snapshot, and recent event summaries.",
        "A concise daily brief for the owner.",
        "Calendar access, the health checks, and the gateway event store.",
        "A later daily run produces a fresh brief; investigate a terminal event failure.",
    ),
    "ops-inbox": (
        "Operations inbox triage",
        "Summarizes incoming operational notices and highlights items needing investigation.",
        "One validated operations notice at a time.",
        "A short owner-facing summary or a silent completion for routine notices.",
        "The local notice receiver and gateway event handling.",
        "Unprocessed notices remain available for a later event; inspect a terminal failure before retrying.",
    ),
    "ops-slack": (
        "Company chat brief",
        "Prepares a read-only summary of actionable company chat activity.",
        "Messages collected from the approved company chat source.",
        "An actionable weekday brief for the owner.",
        "The company chat collector and read-only API access.",
        "The next scheduled run starts a fresh brief; failed collection is not treated as an empty result.",
    ),
    "efforts-sessions": (
        "Coding session poll",
        "Legacy periodic check for coding session changes; currently disabled.",
        "No input while paused.",
        "No output while paused.",
        "The Mac session event listener is the active event source.",
        "No automatic recovery while disabled.",
    ),
    "efforts-sessions-event": (
        "Coding session events",
        "Reports meaningful changes in coding session status.",
        "Filtered session status events from the Mac listener.",
        "Owner-facing session status notifications.",
        "The Mac listener, event receiver, and gateway event handling.",
        "The listener reconnects after a disconnect; review any terminal delivery failure.",
    ),
    "sources-research": (
        "Research requests",
        "Investigates an owner-selected question or source and returns an evidence-backed answer.",
        "A research question or selected source link.",
        "A concise answer with supporting sources.",
        "The approved research sources and the request channel.",
        "Retry a failed request after checking the source availability and event status.",
    ),
    "ops-security": (
        "Security exposure watcher",
        "Reviews newly received security exposure findings for owner attention.",
        "A validated security finding from the inventory process.",
        "A concise exposure status and any approved follow-up request.",
        "The inventory sender, receiver validation, and owner notification channel.",
        "Correct the source or validation issue, then process the finding again.",
    ),
    "duksua-capture": (
        "Research capture",
        "Processes an explicitly selected research item for a vault capture.",
        "An owner-selected research item and its source evidence.",
        "A validated capture result and a vault receipt when a write is approved.",
        "The source collector and the vault writer's validation and sync process.",
        "A blocked or pending receipt stays out of the completed state until its recorded issue is resolved.",
    ),
    "vault-compile": (
        "Vault compilation",
        "Compiles eligible research updates into the approved vault targets.",
        "Prepared target changes and synced source receipts.",
        "Updated approved notes and a sync receipt, or a no-change result.",
        "The vault writer, target index, and receipt synchronization.",
        "A failed sync is reported and retried from its receipt; compilation stops on conflicts.",
    ),
    "study-brief": (
        "Study progress brief",
        "Summarizes study progress and review items from the vault.",
        "Study notes and due-review data.",
        "A concise progress brief for the owner.",
        "The vault and the study progress reader.",
        "The next scheduled run refreshes the brief; investigate unreadable source data.",
    ),
    "ops-memory-canonicalize": (
        "Memory link maintenance",
        "Maintains canonical links in the private memory index; currently disabled.",
        "No input while paused.",
        "No output while paused.",
        "Paused maintenance task; private memory contents are not shown here.",
        "No automatic recovery while disabled.",
    ),
    "ops-memory-audit": (
        "Memory audit",
        "Checks the private memory index for structural issues; currently disabled.",
        "No input while paused.",
        "No output while paused.",
        "Paused maintenance task; private memory contents are not shown here.",
        "No automatic recovery while disabled.",
    ),
    "ops-memory-debloat": (
        "Memory size maintenance",
        "Reduces excess private memory index material; currently disabled.",
        "No input while paused.",
        "No output while paused.",
        "Paused maintenance task; private memory contents are not shown here.",
        "No automatic recovery while disabled.",
    ),
    "calendar-digest": (
        "Daily market and AI digest",
        "Builds the daily market and AI digest from the available source set.",
        "Recent source items, collected evidence, and the current digest run state.",
        "One owner-facing digest when there is useful, verified material.",
        "The source collectors, digest runner, and delivery receipt flow.",
        "Resume from the saved run state; an unconfirmed delivery is not sent again.",
    ),
    "calendar-weekly": (
        "Weekly operations review",
        "Reviews the week's monitor and calendar activity for the owner.",
        "Recent monitor events and calendar summaries.",
        "A concise weekly review.",
        "The gateway event store and read-only calendar access.",
        "A later weekly run covers its own window; inspect terminal event failures.",
    ),
    "calendar-schedule": (
        "Calendar agenda notification",
        "Legacy standalone calendar notification; currently disabled in favor of the morning brief.",
        "No input while paused.",
        "No output while paused.",
        "The morning brief now includes today's calendar.",
        "No automatic recovery while disabled.",
    ),
    "sources-stars": (
        "Repository star review",
        "Reviews newly starred public repositories and records completed reviews.",
        "The public repository star list and its review queue.",
        "A short review with relevant uses for the configured system.",
        "The public repository API and local review state.",
        "Unreviewed items remain in the queue for a later run.",
    ),
    "ops-alert": (
        "Infrastructure alerts",
        "Converts infrastructure firing and resolved alerts into owner-facing health notes.",
        "Alert status and its safe summary fields.",
        "A health note for each actionable alert transition.",
        "The alert manager webhook and owner notification channel.",
        "A later resolved event closes the alert; inspect failed delivery before replaying.",
    ),
    "ops-mail-gmail": (
        "Personal mail triage",
        "Turns selected personal mail notifications into owner review cards.",
        "A new-mail signal; the read-only mail fetch determines which messages are new.",
        "Review cards only for messages that meet the notification rules.",
        "The read-only mail fetcher and inbox triage.",
        "Failed cards remain eligible for retry; message state is acknowledged only after processing.",
    ),
    "ops-tg-unread": (
        "Unread message brief",
        "Legacy unread-message summary; currently disabled.",
        "No input while paused.",
        "No output while paused.",
        "Automatic unread summaries are disabled.",
        "No automatic recovery while disabled.",
    ),
    "sources-listing": (
        "Listing research",
        "Legacy event-driven listing research; currently disabled.",
        "No input while paused.",
        "No output while paused.",
        "Paused until this research source is re-enabled.",
        "No automatic recovery while disabled.",
    ),
    "sources-triage": (
        "Owner-selected inbox investigation",
        "Investigates an item after the owner selects its investigate action.",
        "One owner-selected inbox item.",
        "An evidence-backed answer to the owner.",
        "The inbox action receiver and approved research sources.",
        "Retry only after checking the failed event and confirming the selected item is still pending.",
    ),
}

_GROUPS = (
    ("scheduled", "Scheduled monitors"),
    ("webhook", "Webhook monitors"),
    ("watcher", "Watcher monitors"),
    ("paused", "Paused monitors"),
)
_KIND_GROUP = {"cron": "scheduled", "webhook": "webhook", "watcher": "watcher"}
_SUCCESS_STAGES = {"delivered", "authored_no_delivery"}
_FAILURE_STAGES = {"failed", "failed_no_retry", "contract_unmet"}
_KST = ZoneInfo("Asia/Seoul")
_ALLOWED_ZONES = {"Asia/Seoul": "KST", "UTC": "UTC", "Etc/UTC": "UTC"}
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _cron_field(text: str, low: int, high: int, *, weekday: bool = False) -> tuple[set[int], bool] | None:
    if not text:
        return None
    values: set[int] = set()
    wildcard = text == "*"
    for part in text.split(","):
        if not part:
            return None
        if "/" in part:
            if part.count("/") != 1:
                return None
            base, step_text = part.split("/", 1)
            if not step_text.isdigit() or int(step_text) < 1:
                return None
            step = int(step_text)
        else:
            base, step = part, 1
        if base == "*":
            start, stop = low, high
        elif "-" in base:
            if base.count("-") != 1:
                return None
            start_text, stop_text = base.split("-", 1)
            if not start_text.isdigit() or not stop_text.isdigit():
                return None
            start, stop = int(start_text), int(stop_text)
        elif base.isdigit():
            start = int(base)
            stop = high if "/" in part else start
        else:
            return None
        max_value = 7 if weekday else high
        if start < low or start > max_value or stop < low or stop > max_value or start > stop:
            return None
        selected = range(start, stop + 1, step)
        values.update((0 if weekday and value == 7 else value) for value in selected)
    return (values, wildcard) if values else None


def _parse_cron(expression: str) -> tuple[tuple[set[int], bool], ...] | None:
    parts = expression.split()
    if len(parts) != 5:
        return None
    limits = ((0, 59, False), (0, 23, False), (1, 31, False), (1, 12, False), (0, 6, True))
    parsed = tuple(_cron_field(part, low, high, weekday=weekday)
                   for part, (low, high, weekday) in zip(parts, limits))
    return parsed if all(field is not None for field in parsed) else None  # type: ignore[return-value]


def _join_words(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " and " + items[-1]


def _cron_description(expression: str) -> str | None:
    parsed = _parse_cron(expression)
    if not parsed:
        return None
    minute_values, _minute_wild = parsed[0]
    hour_values, _hour_wild = parsed[1]
    day_values, day_wild = parsed[2]
    month_values, month_wild = parsed[3]
    weekday_values, weekday_wild = parsed[4]
    if hour_values == set(range(24)) and day_wild and month_wild and weekday_wild:
        minute_list = sorted(minute_values)
        if minute_values == set(range(60)):
            return "Every minute"
        if minute_list and minute_list[0] == 0 and len(minute_list) > 1:
            step = minute_list[1] - minute_list[0]
            if step > 0 and minute_list == list(range(0, 60, step)):
                return f"Every {step} minutes"
        return "At minutes " + _join_words([str(value) for value in minute_list]) + " of every hour"
    if minute_values == set(range(60)) and hour_values != set(range(24)):
        time_text = "during hours " + _join_words([f"{value:02d}" for value in sorted(hour_values)])
    elif len(minute_values) * len(hour_values) <= 12:
        times = [f"{hour:02d}:{minute:02d}" for hour in sorted(hour_values)
                 for minute in sorted(minute_values)]
        time_text = "at " + _join_words(times)
    else:
        return "Cron schedule " + " ".join(expression.split())
    if day_wild and weekday_wild:
        day_text = "daily"
    elif not weekday_wild and day_wild:
        day_text = "on " + _join_words([_WEEKDAYS[value] for value in sorted(weekday_values)])
    elif weekday_wild and not day_wild:
        day_text = "on day " + _join_words([str(value) for value in sorted(day_values)]) + " of each month"
    else:
        day_text = "on matching calendar days"
    if not month_wild:
        day_text += " in month " + _join_words([str(value) for value in sorted(month_values)])
    return time_text.capitalize() + " " + day_text


def _timezone(name: object) -> tuple[ZoneInfo, str] | None:
    if not isinstance(name, str) or name not in _ALLOWED_ZONES:
        return None
    try:
        return ZoneInfo(name), _ALLOWED_ZONES[name]
    except ZoneInfoNotFoundError:
        return None


def _next_cron(expression: str, zone: ZoneInfo, now: float) -> dt.datetime | None:
    parsed = _parse_cron(expression)
    if not parsed:
        return None
    minutes, _ = parsed[0]
    hours, _ = parsed[1]
    month_days, day_wild = parsed[2]
    months, _ = parsed[3]
    weekdays, weekday_wild = parsed[4]
    start = dt.datetime.fromtimestamp(now, dt.timezone.utc).astimezone(zone).date()
    utc = dt.timezone.utc
    for offset in range(366 * 8):
        day = start + dt.timedelta(days=offset)
        if day.month not in months:
            continue
        dom_match = day.day in month_days
        dow_match = (day.weekday() + 1) % 7 in weekdays
        if not day_wild and not weekday_wild:
            if not (dom_match or dow_match):
                continue
        elif not dom_match or not dow_match:
            continue
        for hour in sorted(hours):
            for minute in sorted(minutes):
                candidate = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
                if candidate.timestamp() <= now:
                    continue
                if candidate.astimezone(utc).astimezone(zone).replace(tzinfo=None) != candidate.replace(tzinfo=None):
                    continue
                return candidate
    return None


def _parse_timestamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _load_database(path: Path) -> tuple[list[dict], dict[str, Counter], bool, bool]:
    monitors: list[dict] = []
    counts: dict[str, Counter] = defaultdict(Counter)
    last_runs: dict[str, dt.datetime] = {}
    try:
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
            connection.row_factory = sqlite3.Row
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "monitors" not in tables:
                return [], {}, False, False
            columns = {row[1] for row in connection.execute("PRAGMA table_info(monitors)")}
            if not {"monitor_id", "name", "trigger_json", "enabled"}.issubset(columns):
                return [], {}, False, False
            monitors = [dict(row) for row in connection.execute(
                "SELECT monitor_id, name, trigger_json, enabled FROM monitors"
            )]
            events_available = False
            if "monitor_events" in tables:
                event_columns = {row[1] for row in connection.execute("PRAGMA table_info(monitor_events)")}
                if {"monitor_id", "stage", "fired_at"}.issubset(event_columns):
                    events_available = True
                    for row in connection.execute(
                        "SELECT m.name, e.stage, count(*) AS event_count, max(e.fired_at) AS last_fired "
                        "FROM monitor_events AS e JOIN monitors AS m USING (monitor_id) "
                        "GROUP BY m.name, e.stage"
                    ):
                        name = row["name"]
                        if name not in _MONITORS:
                            continue
                        stage = row["stage"]
                        if stage in _SUCCESS_STAGES or stage in _FAILURE_STAGES:
                            counts[name][stage] += row["event_count"]
                        fired_at = _parse_timestamp(row["last_fired"])
                        if fired_at and (name not in last_runs or fired_at > last_runs[name]):
                            last_runs[name] = fired_at
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return [], {}, False, False
    recognized = []
    for monitor in monitors:
        name = monitor.get("name")
        if name not in _MONITORS:
            continue
        monitor["last_run"] = last_runs.get(name)
        monitor["counts"] = counts.get(name, Counter())
        monitor["events_available"] = events_available
        recognized.append(monitor)
    return recognized, counts, True, events_available


def _enabled(value: object) -> bool:
    if isinstance(value, bool):
        return value
    try:
        return int(value) == 1
    except (TypeError, ValueError, OverflowError):
        return False


def _safe_usage_number(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return int(number)


def _usage_text(name: str, usage: object) -> str:
    if not isinstance(usage, dict):
        return "Usage: unavailable."
    entry = usage.get(name)
    if not isinstance(entry, dict) and not isinstance(entry, Counter):
        return "Usage in the supplied 24-hour report: no recorded calls."
    calls = _safe_usage_number(entry.get("calls"))
    total = _safe_usage_number(entry.get("total"))
    if calls is None and total is None:
        return "Usage in the supplied 24-hour report: unavailable."
    parts = []
    if calls is not None:
        parts.append(f"{calls:,} calls")
    if total is not None:
        parts.append(f"{total:,} tokens")
    detail = []
    for key, label in (("cached", "cached"), ("fresh", "input"), ("output", "output")):
        value = _safe_usage_number(entry.get(key))
        if value is not None:
            detail.append(f"{label} {value:,}")
    suffix = " (" + ", ".join(detail) + ")" if detail else ""
    return "Usage in the supplied 24-hour report: " + ", ".join(parts) + suffix + "."


def _last_run_text(value: object, available: bool) -> str:
    if not available:
        return "Last run: unavailable because event history is not readable."
    if not isinstance(value, dt.datetime):
        return "Last run: no recorded event."
    return "Last run: " + value.astimezone(_KST).strftime("%Y-%m-%d %H:%M KST") + "."


def _monitor_timing(trigger: dict, group: str, enabled: bool, now: float) -> tuple[str, str]:
    kind = trigger.get("kind")
    if kind == "cron":
        expression = trigger.get("schedule")
        zone_info = _timezone(trigger.get("timezone"))
        if not isinstance(expression, str) or not zone_info:
            return "Timing: configured schedule or time zone is unavailable.", "Next run: unavailable."
        description = _cron_description(expression)
        if description is None:
            return "Timing: configured schedule is unsupported.", "Next run: unavailable."
        zone, zone_label = zone_info
        timing = f"Timing: {description} ({zone_label})."
        if not enabled:
            return timing, "Next run: paused."
        next_run = _next_cron(expression, zone, now)
        if next_run is None:
            return timing, "Next run: unavailable."
        next_text = next_run.strftime("%Y-%m-%d %H:%M ") + zone_label + "."
        return timing, "Next run: " + next_text
    if kind == "webhook":
        return "Timing: when a matching event arrives.", "Next run: event-driven, no fixed time."
    if kind == "watcher":
        debounce = trigger.get("debounceMs")
        if isinstance(debounce, (int, float)) and not isinstance(debounce, bool) and 0 <= debounce <= 600_000:
            timing = f"Timing: after {debounce / 1000:g} seconds without a new input change."
        else:
            timing = "Timing: when an input change is detected."
        return timing, "Next run: event-driven, no fixed time."
    if group == "paused":
        return "Timing: paused or unavailable.", "Next run: paused."
    return "Timing: unavailable.", "Next run: unavailable."


def _render_monitor(monitor: dict, usage: object, now: float, group: str, db_available: bool) -> str:
    name = monitor["name"]
    title, purpose, inputs, outputs, dependencies, recovery = _MONITORS[name]
    enabled = _enabled(monitor.get("enabled"))
    try:
        trigger = json.loads(monitor.get("trigger_json") or "{}")
    except (TypeError, ValueError):
        trigger = {}
    if not isinstance(trigger, dict):
        trigger = {}
    timing, next_run = _monitor_timing(trigger, group, enabled, now)
    lines = [
        f'<details class="sys-job"><summary>{html.escape(title)} '
        f'<code>{html.escape(name)}</code> · {"Active" if enabled else "Paused"}</summary>',
        f"<p>Purpose: {html.escape(purpose)}</p>",
        f"<p>Inputs: {html.escape(inputs)}</p>",
        f"<p>Outputs: {html.escape(outputs)}</p>",
        f"<p>Dependencies: {html.escape(dependencies)}</p>",
        f"<p>Recovery: {html.escape(recovery)}</p>",
        f"<p>{html.escape(timing)}</p>",
        f"<p>{html.escape(_last_run_text(monitor.get('last_run'), db_available and monitor.get('events_available', False)))}</p>",
        f"<p>{html.escape(next_run)}</p>",
    ]
    counts = monitor.get("counts", Counter())
    if db_available and monitor.get("events_available", False):
        success = sum(counts.get(stage, 0) for stage in _SUCCESS_STAGES)
        failed = sum(counts.get(stage, 0) for stage in _FAILURE_STAGES)
        completed = success + failed
        rate = f"{100 * success / completed:.1f}%" if completed else "not available (no completed outcomes)"
        lines.append(f"<p>Retained history outcomes: {success:,} successful, {failed:,} failed; success rate {html.escape(rate)}.</p>")
    else:
        lines.append("<p>Recorded outcomes: unavailable because event history is not readable.</p>")
    lines.append(f"<p>{html.escape(_usage_text(name, usage))}</p>")
    lines.append("</details>")
    return "".join(lines)


_HOST_JOBS = (
    (
        "Research archive",
        "/usr/bin/python3 /home/ubuntu/.gajaeway/workspace/ops/research_archive.py drain",
        "Saves research reports to Atlas for the private blog.",
        "Verified group answers and curated DM reports, not private conversations.",
        "Source records, the vault writer, and a confirmed sync receipt.",
        "Keep the original queued until the writer and ledger both confirm it.",
    ),
    (
        "Telegram collector watchdog",
        "/workspace/tg/watchdog.sh",
        "Checks that the Telegram collector is available and restarts it when its watchdog conditions require it.",
        "Telegram collector health.",
        "The collector process and its local watchdog.",
        "The next watchdog run checks the process again; investigate repeated failures.",
    ),
    (
        "Telegram alert watchdog",
        "/workspace/tg/alert/watchdog.sh",
        "Checks that the Telegram alert process is available.",
        "Alert process health.",
        "The alert process and its local watchdog.",
        "The next watchdog run checks the process again; investigate repeated failures.",
    ),
    (
        "Automation health check",
        "/usr/bin/python3 /home/ubuntu/.gajaeway/workspace/ops/efficiency.py health",
        "Collects scheduled operations health signals.",
        "A health notice only when the check finds a reportable change.",
        "Host health checks and the owner notice queue.",
        "A later run repeats the read-only check; inspect a repeated failure.",
    ),
    (
        "Memory index maintenance",
        "/usr/bin/python3 /home/ubuntu/.gajaeway/workspace/ops/efficiency.py memory",
        "Runs the scheduled private memory link and structure maintenance.",
        "A notice only when maintenance finds an issue.",
        "The private memory index and the owner notice queue.",
        "Review a reported issue before repeating maintenance.",
    ),
    (
        "Automation usage report",
        "/usr/bin/python3 /home/ubuntu/.gajaeway/workspace/ops/efficiency.py report",
        "Aggregates recent assistant usage by known monitor name.",
        "A local 24-hour usage report and an alert for unusually high usage.",
        "Gateway session metadata and the local report store.",
        "The next report refreshes the aggregate; missing session data is not shown as a successful run.",
    ),
    (
        "Gateway status watcher",
        "/usr/bin/python3 /home/ubuntu/.gajaeway/workspace/ops/statuswatch.py",
        "Filters service status incidents for owner attention.",
        "A notice for relevant status changes.",
        "The public status feed and the owner notice queue.",
        "The next poll checks for updates; investigate persistent fetch failures.",
    ),
    (
        "Vault receipt synchronization",
        "/home/ubuntu/.gajaeway/workspace/knowledge/vault-pipeline/capture-sync.sh",
        "Retries pending approved vault receipts and synchronizes the writer state.",
        "A synchronized receipt or a reported sync problem.",
        "The vault writer and its pending receipt queue.",
        "Pending receipts remain available for the next scheduled sync.",
    ),
    (
        "Company chat collector",
        "flock -n /workspace/tg/data/slack-fetch.lock /usr/bin/python3 /home/ubuntu/.gajaeway/workspace/ops/slack-fetch.py >> /workspace/tg/data/slack-fetch.log 2>&1",
        "Collects company chat through its read-only API.",
        "A local read-only message cache for the brief monitor.",
        "The company chat API and a single-run lock.",
        "The next poll retries collection; a lock collision skips only the overlapping run.",
    ),
    (
        "Inbox triage tick",
        "flock -n /workspace/tg/data/inbox-triage.lock /usr/bin/python3 /home/ubuntu/.gajaeway/workspace/ops/inbox-triage.py tick",
        "Checks for unread requests at least five minutes old and groups them by conversation.",
        "A card state update or a notice for actionable failure.",
        "The local inbox queue and its read-only sources.",
        "The next tick resumes eligible cards; owner approval remains required for actions that need it.",
    ),
    (
        "Runaway process guard",
        "/usr/bin/python3 /home/ubuntu/.gajaeway/workspace/ops/runaway.py",
        "Checks for known runaway processes and applies the configured safety policy.",
        "A notice when an actionable process condition is found.",
        "Host process state and the local safety rules.",
        "Review a notice before taking any manual action.",
    ),
    (
        "Mac dispatch relay",
        "/usr/bin/python3 /home/ubuntu/.gajaeway/workspace/ops/mac_dispatch.py",
        "Checks the state of queued, owner-approved Mac work dispatches.",
        "A dispatch state update or a notice when work is blocked.",
        "The dispatch queue and the Mac session event channel.",
        "Waiting work remains queued until the Mac is available; do not resend an in-flight dispatch.",
    ),
    (
        "Operations page refresh",
        "/usr/bin/python3 /home/ubuntu/.gajaeway/workspace/ops/system_page.py",
        "Refreshes the operations health page from current read-only health data.",
        "A static health page update.",
        "The metrics endpoint, gateway event store, and current health sources.",
        "The next refresh rebuilds the page; investigate repeated collection errors.",
    ),
)


def _cron_line(line: str) -> tuple[str, str] | None:
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    fields = text.split()
    if fields[0].startswith("@"):
        if len(fields) < 2 or fields[0] not in {"@reboot", "@hourly", "@daily", "@weekly", "@monthly"}:
            return None
        return fields[0], " ".join(fields[1:])
    if len(fields) < 6:
        return None
    expression = " ".join(fields[:5])
    if _parse_cron(expression) is None:
        return None
    return expression, " ".join(fields[5:])


def _read_crontab() -> list[str] | None:
    try:
        result = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not isinstance(result.stdout, str):
        return None
    return result.stdout.splitlines()


def _host_timing(expression: str) -> str:
    if expression == "@reboot":
        return "At host boot"
    macros = {"@hourly": "Every hour", "@daily": "Daily", "@weekly": "Weekly", "@monthly": "Monthly"}
    if expression in macros:
        return macros[expression]
    return _cron_description(expression) or "Schedule unavailable"


def _render_host_jobs() -> str:
    crontab = _read_crontab()
    if crontab is None:
        return "<h3>Host cron jobs</h3><p>Host crontab is unavailable.</p>"
    recognized = []
    for line in crontab:
        parsed = _cron_line(line)
        if not parsed:
            continue
        expression, command = parsed
        command = " ".join(command.split())
        for title, allowed_command, purpose, inputs, dependencies, recovery in _HOST_JOBS:
            if command == allowed_command:
                recognized.append((title, expression, purpose, inputs, dependencies, recovery))
                break
    recognized.sort(key=lambda task: (task[0], task[1]))
    lines = ["<h3>Host cron jobs</h3>"]
    if not recognized:
        lines.append("<p>No allowlisted host tasks were found.</p>")
        return "".join(lines)
    for title, expression, purpose, inputs, dependencies, recovery in recognized:
        lines.extend((
            f'<details class="sys-job"><summary>{html.escape(title)}</summary>',
            f"<p>Purpose: {html.escape(purpose)}</p>",
            f"<p>Inputs: {html.escape(inputs)}</p>",
            "<p>Outputs: Described above; no command text is published.</p>",
            f"<p>Dependencies: {html.escape(dependencies)}</p>",
            f"<p>Recovery: {html.escape(recovery)}</p>",
            f"<p>Timing: {html.escape(_host_timing(expression))} (host crontab time).</p>",
            "</details>",
        ))
    return "".join(lines)


_LAUNCHD_JOBS = (
    (
        "Mac backup",
        "Maintains a recurring local backup of the repository data.",
        "Repository state and the configured backup destination.",
        "A refreshed local backup.",
        "Runs when loaded and every hour; a later run retries after a missed interval.",
        "The Mac and its configured backup destination.",
    ),
    (
        "Mac status reporter",
        "Collects a local operations status summary.",
        "Read-only local service and workspace status.",
        "A refreshed status report.",
        "Every 15 minutes while the Mac job is available.",
        "The Mac user session and local status checks.",
    ),
    (
        "Mac maintenance",
        "Reclaims eligible development and container storage without cleaning live work.",
        "Local tool and container state.",
        "A maintenance result; profiles with live containers are skipped.",
        "Sunday at 04:30 local time.",
        "The Mac, the development tools, and container runtime.",
    ),
    (
        "Mac software inventory",
        "Collects supported application version metadata and sends an inventory update.",
        "Installed application and package version metadata.",
        "A validated inventory update for the operations service.",
        "At load and after watched software changes, with a 10-minute throttle.",
        "The Mac, inventory sender, and the operations receiver.",
    ),
    (
        "Mac usage report",
        "Summarizes recent coding-session usage without publishing session contents.",
        "Recent session metadata and aggregate usage counters.",
        "An aggregate usage record for the operations page.",
        "At load and every hour.",
        "The Mac session metadata, sender, and operations receiver.",
    ),
    (
        "Mac session event listener",
        "Streams coding-session state changes to the operations service.",
        "Local session lifecycle events.",
        "Filtered session status events.",
        "Starts at load and stays alive while the Mac user session is available.",
        "The Mac session event source and operations receiver.",
    ),
    (
        "Mac session search relay",
        "Keeps the owner-approved session search relay available to the operations service.",
        "A bounded session search request.",
        "A filtered search response without exposing unrelated sessions.",
        "Starts at load and stays alive while the Mac user session is available.",
        "The Mac, secure relay, and session search service.",
    ),
    (
        "Mac YouTube source checker",
        "Checks for new items in the configured YouTube collaboration sources.",
        "Configured source subscriptions and public video metadata.",
        "A private playlist update for newly eligible items.",
        "At load and every 30 minutes.",
        "The Mac, the authorized YouTube account, and the source service.",
    ),
    (
        "Mac Daily routine",
        "Produces the owner's daily activity brief and runs the routine's scheduled maintenance checks.",
        "Local daily records and read-only software and kernel status.",
        "An owner-facing daily summary and local completion records.",
        "06:00 KST, 12:05 retry, and at login or boot.",
        "The Mac user session, daily workflow, and owner notification channel.",
    ),
    (
        "SilverBullet publisher",
        "Builds and publishes a verified static knowledge-site generation.",
        "Published vault content and validated site build inputs.",
        "A verified site generation, or a held/no-change result.",
        "At load and every 5 minutes.",
        "The Mac, site renderer, remote publisher, and release admission state.",
    ),
)


def _render_launchd() -> str:
    lines = [
        "<h3>Mac launchd jobs</h3>",
        "<p>Launchd schedules these jobs on the Mac, separately from OCI cron and gateway monitors. "
        "This page describes their checked-in schedules, not live Mac status. Listener jobs require the Mac to be available; "
        "push jobs can send updates only when their receiver is reachable.</p>",
    ]
    for title, purpose, inputs, outputs, timing, dependencies in _LAUNCHD_JOBS:
        lines.extend((
            f'<details class="sys-job"><summary>{html.escape(title)}</summary>',
            f"<p>Purpose: {html.escape(purpose)}</p>",
            f"<p>Inputs: {html.escape(inputs)}</p>",
            f"<p>Outputs: {html.escape(outputs)}</p>",
            f"<p>Dependencies: {html.escape(dependencies)}</p>",
            "<p>Recovery: The next launchd trigger runs when its local conditions are met; investigate repeated failures.</p>",
            f"<p>Timing: {html.escape(timing)}</p>",
            "</details>",
        ))
    return "".join(lines)


def render(db: Path, now: float, usage: dict) -> str:
    """Return the searchable automation catalog as an HTML section."""
    monitors, _counts, db_available, events_available = _load_database(Path(db))
    grouped: dict[str, list[dict]] = {group: [] for group, _title in _GROUPS}
    for monitor in monitors:
        enabled = _enabled(monitor.get("enabled"))
        try:
            trigger = json.loads(monitor.get("trigger_json") or "{}")
        except (TypeError, ValueError):
            trigger = {}
        if not isinstance(trigger, dict):
            trigger = {}
        kind = trigger.get("kind")
        group = _KIND_GROUP.get(kind) if enabled else "paused"
        if group is None:
            continue
        grouped[group].append(monitor)
    for entries in grouped.values():
        entries.sort(key=lambda entry: entry["name"])
    current_time = now if isinstance(now, (int, float)) and math.isfinite(now) else 0.0
    lines = [
        '<section id="automations" class="sys-section">',
        "<h2>Automations</h2>",
        "<p>Known live monitors, recognized host cron tasks, and documented Mac launchd jobs. "
        "Private trigger data, paths, identifiers, and unrecognized names are omitted.</p>",
    ]
    if not db_available:
        lines.append("<p>Live gateway monitor data is unavailable.</p>")
    elif not events_available:
        lines.append("<p>Gateway event history is unavailable; run history and outcomes may be missing.</p>")
    for group, title in _GROUPS:
        lines.append(f"<h3>{title}</h3>")
        entries = grouped[group]
        if not entries:
            lines.append("<p>No recognized monitors in this group.</p>")
            continue
        for monitor in entries:
            lines.append(_render_monitor(monitor, usage, current_time, group, db_available))
    lines.append(_render_host_jobs())
    lines.append(_render_launchd())
    lines.append("</section>")
    return "".join(lines)
