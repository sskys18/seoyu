#!/usr/bin/env python3
"""Render a privacy-preserving snapshot of local AI, knowledge, and Mac system metadata."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import html
import json
import math
import os
from pathlib import Path
import sqlite3
import stat


WORKSPACE = Path(__file__).resolve().parents[1]
DATA = WORKSPACE / "data"
HOME = Path.home() / ".gajaeway"
USAGE_REPORT = DATA / "monitor-usage.json"
MAC_QUEUE_DB = HOME / "workspace/data/mac-dispatch.db"
KNOWLEDGE_DB = Path("/workspace/opt/knowledge/data/index.db")
RECEIPTS = Path("/workspace/.gjc/knowledge/receipts")
KST = timezone(timedelta(hours=9))
USAGE_FIELDS = ("calls", "total", "cached", "fresh", "output")
NOTE_TYPES = {
    "index": "Indexes",
    "moc": "Maps of content",
    "topic": "Topics",
    "capture": "Captures",
    "project": "Projects",
    "area": "Areas",
    "daily": "Daily notes",
    "weekly": "Weekly notes",
    "archive": "Archives",
    "meta": "Metadata notes",
}

# Paths and age limits match statuswatch.MAC_SIGNALS. Only file metadata is read.
MAC_SIGNALS = (
    (DATA / "ai-work.db", 90 * 60),
    (DATA / "mac-signals/sessions-events", 15 * 60),
    (DATA / "gjc-search/alive", 75),
    (DATA / "mac-signals/youtube-collab", 90 * 60),
    (DATA / "inventory/mac-daily.json", 36 * 60 * 60),
)

E = html.escape


def _read_json(path: Path, max_bytes: int = 2_000_000) -> dict | None:
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > max_bytes:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) and result >= 0 else None


def _valid_usage(rows) -> dict[str, dict[str, int]]:
    if not isinstance(rows, dict):
        return {}
    result = {}
    for name, values in rows.items():
        if not isinstance(name, str) or not name or len(name) > 100 or not isinstance(values, dict):
            continue
        clean = {field: value for field in USAGE_FIELDS if (value := _count(values.get(field))) is not None}
        if clean:
            result[name] = clean
    return result


def load_usage() -> dict:
    """Load the last efficiency report as monitor name -> token usage, without scanning session logs."""
    report = _read_json(USAGE_REPORT)
    return _valid_usage(report.get("usage")) if report else {}


def _display_number(value: int | None) -> str:
    return "Unavailable" if value is None else f"{value:,}"


def _timestamp(value: float | None) -> str:
    if value is None:
        return "Unavailable"
    try:
        moment = datetime.fromtimestamp(value, KST)
    except (OverflowError, OSError, ValueError):
        return "Unavailable"
    return f"{moment:%b} {moment.day}, {moment.year}, {moment:%H:%M} KST"


def _age(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "Unavailable" if seconds is None else "clock is ahead of source"
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))} min"
    if seconds < 86400:
        return f"{seconds / 3600:.1f} hr"
    return f"{seconds / 86400:.1f} days"


def _usage_freshness(now: float) -> tuple[str, str]:
    report = _read_json(USAGE_REPORT)
    if not report:
        return "Unavailable", "No readable local usage snapshot."
    as_of = _number(report.get("as_of"))
    hours = _count(report.get("hours"))
    if as_of is None or hours is None or hours == 0:
        return "Unavailable", "The local report has no valid sample time or window."
    age = now - as_of
    if age < 0:
        status = "Future-dated"
    elif age <= (hours + 2) * 3600:
        status = "Fresh"
    else:
        status = "Stale"
    return f"{_timestamp(as_of)} · {status}", f"Age: {_age(age)} · rolling {hours} hour window; freshness allowance {hours + 2} hours."


def _sum_usage(rows: dict[str, dict[str, int]], field: str) -> int | None:
    if not rows or any(field not in values for values in rows.values()):
        return None
    return sum(values[field] for values in rows.values())


def _read_only_db(path: Path):
    if path.is_symlink() or not path.is_file():
        return None
    return sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)


def _queue_state() -> dict | None:
    try:
        connection = _read_only_db(MAC_QUEUE_DB)
        if connection is None:
            return None
        with closing(connection) as db:
            rows = db.execute("SELECT state, count(*) FROM jobs GROUP BY state").fetchall()
    except (OSError, sqlite3.Error):
        return None
    known = {"waiting": 0, "sending": 0, "review": 0, "sent": 0, "other": 0}
    for state, amount in rows:
        count = _count(amount)
        if count is None:
            continue
        known[state if state in known and state != "other" else "other"] += count
    return known


def _signal_state(now: float) -> dict:
    available = stale = missing = unknown = 0
    ages = []
    for path, threshold in MAC_SIGNALS:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            missing += 1
            continue
        except OSError:
            unknown += 1
            continue
        if not stat.S_ISREG(metadata.st_mode):
            unknown += 1
            continue
        available += 1
        age = now - metadata.st_mtime
        if age < -300:
            unknown += 1
        elif age > threshold:
            stale += 1
        else:
            ages.append(max(0.0, age))
    return {"available": available, "total": len(MAC_SIGNALS), "stale": stale,
            "missing": missing, "unknown": unknown, "oldest_fresh_age": max(ages) if ages else None}


def _receipt_directory(path: Path, limit: int = 500) -> dict | None:
    try:
        metadata = path.lstat()
        if not stat.S_ISDIR(metadata.st_mode):
            return None
        count = 0
        oldest = None
        truncated = False
        with os.scandir(path) as entries:
            for index, entry in enumerate(entries):
                if index >= limit * 4:
                    truncated = True
                    break
                if not entry.name.endswith(".json") or ".json.sync-" in entry.name:
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    modified = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                count += 1
                oldest = modified if oldest is None else min(oldest, modified)
                if count >= limit:
                    truncated = True
                    break
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return None
    return {"count": count, "oldest": oldest, "truncated": truncated}


def _receipt_state() -> dict:
    return {"pending": _receipt_directory(RECEIPTS / "pending"),
            "blocked": _receipt_directory(RECEIPTS / "blocked")}


def _knowledge_state() -> dict | None:
    try:
        connection = _read_only_db(KNOWLEDGE_DB)
        if connection is None:
            return None
        with closing(connection) as db:
            rows = db.execute(
                "SELECT semantic_type, count(*) FROM documents "
                "WHERE kind='vault' AND lower(path) LIKE '%.md' GROUP BY semantic_type"
            ).fetchall()
            compiled_rows = db.execute(
                "SELECT CASE WHEN json_valid(metadata_json) "
                "THEN json_extract(metadata_json, '$.date_compiled') END "
                "FROM documents WHERE kind='vault' AND semantic_type='topic'"
            ).fetchall()
    except (OSError, sqlite3.Error):
        return None
    counts = {kind: 0 for kind in NOTE_TYPES}
    counts["other"] = 0
    for kind, amount in rows:
        count = _count(amount)
        if count is None:
            continue
        counts[kind if kind in NOTE_TYPES else "other"] += count
    dates = []
    for (raw,) in compiled_rows:
        if not isinstance(raw, str) or len(raw) != 10:
            continue
        try:
            dates.append(date.fromisoformat(raw))
        except ValueError:
            continue
    return {"counts": counts, "total": sum(counts.values()),
            "compiled_on": max(dates).isoformat() if dates else None}


def _compiled_freshness(compiled_on: str | None, now: float) -> tuple[str, str]:
    if not compiled_on:
        return "Unavailable", "No compiled topic date in the local index metadata."
    try:
        compiled = date.fromisoformat(compiled_on)
        today = datetime.fromtimestamp(now, KST).date()
    except (OverflowError, OSError, ValueError):
        return "Unavailable", "Compiled date or page time is invalid."
    age_days = (today - compiled).days
    if age_days < 0:
        return f"{compiled_on} · future-dated", "Check source clock and compiler metadata."
    state = "Stale" if age_days >= 3 else "Fresh"
    unit = "day" if age_days == 1 else "days"
    return f"{compiled_on} · {state}", f"Age: {age_days} {unit} · local index metadata; stale after 2 days."


def _receipt_value(snapshot: dict | None, now: float) -> tuple[str, str]:
    if snapshot is None:
        return "Unavailable", "Receipt directory is not readable."
    count = snapshot["count"]
    value = f"{count}+" if snapshot["truncated"] else str(count)
    if count == 0:
        return value, "No receipt files waiting in this directory."
    age = _age(now - snapshot["oldest"]) if snapshot["oldest"] is not None else "Unavailable"
    return value, f"Oldest receipt file: {age} · no filenames or contents displayed."


def _fact(label: str, value: str, note: str = "") -> str:
    note_html = f"<small>{E(note)}</small>" if note else ""
    return f'<div class="sys-fact"><span>{E(label)}</span><strong>{E(value)}</strong>{note_html}</div>'


def render(now: float, usage: dict) -> str:
    """Render a static HTML fragment from local metadata, without content or external requests."""
    rows = _valid_usage(usage)
    facts = [
        _fact("Total tokens", _display_number(_sum_usage(rows, "total")), "Includes broker cache reads."),
        _fact("Cached input tokens", _display_number(_sum_usage(rows, "cached")), "Reused input reported by the broker."),
        _fact("Fresh input tokens", _display_number(_sum_usage(rows, "fresh")), "Uncached input reported by the broker."),
        _fact("Output tokens", _display_number(_sum_usage(rows, "output")), "Generated output reported by the broker."),
        _fact("Assistant calls", _display_number(_sum_usage(rows, "calls"))),
    ]
    cached, total = _sum_usage(rows, "cached"), _sum_usage(rows, "total")
    share = f"{cached / total * 100:.1f}%" if cached is not None and total else ("0%" if cached == 0 and total == 0 else "Unavailable")
    facts.append(_fact("Cache share", share, "Cached tokens as a share of reported total tokens."))
    value, note = _usage_freshness(now)
    facts.extend((
        _fact("Usage freshness", value, note),
        _fact("Scheduled context roll", "10,000 tokens", "Between turns, not a hard per-turn limit."),
        _fact("Interactive DM context", "History retained", "Scheduled roll behavior does not apply to interactive DMs."),
    ))
    ai = (
        '<section class="sys-section" id="ai-usage"><h2>AI usage</h2>'
        '<p class="sys-note">Local broker report for the previous 24 hours. The report is refreshed daily at 07:45 KST. '
        'The broker separates previously cached context from new input and generated output. Model presets select a primary model and an ordered fallback chain. See live setup under Health.</p>'
        f'<div class="sys-facts">{"".join(facts)}</div><p><a href="/usage/">Daily trends and model comparisons →</a></p></section>'
    )

    knowledge = _knowledge_state()
    if knowledge is None:
        knowledge_facts = [_fact("Indexed vault notes", "Unavailable", "Local read-only knowledge index unavailable.")]
        compiled_value, compiled_note = "Unavailable", "No local index metadata."
    else:
        knowledge_facts = [_fact("Indexed vault notes", f"{knowledge['total']:,}", "Markdown note count from local index metadata.")]
        for kind, label in NOTE_TYPES.items():
            knowledge_facts.append(_fact(label, f"{knowledge['counts'][kind]:,}"))
        if knowledge["counts"]["other"]:
            knowledge_facts.append(_fact("Other note types", f"{knowledge['counts']['other']:,}"))
        compiled_value, compiled_note = _compiled_freshness(knowledge["compiled_on"], now)
    knowledge_facts.append(_fact("Latest compile metadata", compiled_value, compiled_note))
    receipts = _receipt_state()
    for key, label in (("pending", "Pending sync receipts"), ("blocked", "Blocked receipts")):
        receipt_value, receipt_note = _receipt_value(receipts[key], now)
        knowledge_facts.append(_fact(label, receipt_value, receipt_note))
    know = (
        '<section class="sys-section" id="knowledge"><h2>Knowledge</h2>'
        '<p class="sys-note">Each capture is validated against a manifest before the writer changes the vault. The writer records a receipt, syncs the commit and indexes notes. Compilation links sources to Atlas topics. Counts and dates come from the index, not the raw vault. '
        'Vault compilation runs daily at 23:30 KST. The hourly receipt sync retries pending work; this page only counts receipt files.</p>'
        f'<div class="sys-facts">{"".join(knowledge_facts)}</div></section>'
    )

    queue = _queue_state()
    if queue is None:
        queue_facts = [_fact("Mac queue", "Unavailable", "Local dispatch database unavailable.")]
    else:
        queue_facts = [
            _fact("Mac queue waiting", f"{queue['waiting']:,}"),
            _fact("Mac queue sending", f"{queue['sending']:,}"),
            _fact("Mac queue review", f"{queue['review']:,}"),
            _fact("Mac queue sent", f"{queue['sent']:,}", "Sent rows are retained for up to 24 hours."),
        ]
        if queue["other"]:
            queue_facts.append(_fact("Mac queue other states", f"{queue['other']:,}"))
    signals = _signal_state(now)
    queue_facts.extend((
        _fact("Mac signals available", f"{signals['available']} / {signals['total']}"),
        _fact("Fresh signals", str(max(0, signals["available"] - signals["stale"] - signals["unknown"]))),
        _fact("Stale signals", str(signals["stale"])),
        _fact("Missing signals", str(signals["missing"])),
        _fact("Signal status unknown", str(signals["unknown"])),
        _fact("Oldest fresh signal", _age(signals["oldest_fresh_age"])),
    ))
    infrastructure = (
        '<section class="sys-section" id="infrastructure"><h2>Infrastructure</h2>'
        '<p class="sys-note">OCI hosts the gateway, worker processes and database. The Mac reports activity independently. Missing or stale signals can mean the Mac is asleep, not that a service failed. A new queue has no database until the first request. '
        'No Ovis, Tailscale, or other remote calls are made; task bodies, queue IDs, pane IDs, and repository names are not shown.</p>'
        f'<div class="sys-facts">{"".join(queue_facts)}</div></section>'
    )
    return (
        '<div class="system-stats">'
        f'<p class="sys-snapshot">Rendered {_timestamp(now)}.</p>'
        f"{infrastructure}{ai}{know}"
        '<p class="sys-note">This static snapshot refreshes every five minutes and reads only bounded local metadata. '
        'It does not scan broker session logs, vault note contents, or queue task bodies.</p>'
        '</div>'
    )
