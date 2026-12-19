"""Read and cache receipt-bound Daily contributions for effort consumers."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from zoneinfo import ZoneInfo

from _stage import _reject_symlink_components

sys.path.insert(0, str(Path.home() / ".gjc/agent/skills/daily/scripts"))


def _store(vault):
    import day_records
    return day_records.DayRecords(vault, create=False)


def _contribution(record):
    matches = record.get("effort_matches") or {}
    mapped = matches.get("project_of") or {}
    projects = defaultdict(lambda: {"sessions": 0, "cost": Decimal(0), "cost_known": True, "threads": 0, "active": False})
    sources = record.get("sources") or {}
    github = sources.get("github") or {}
    for item in github.get("commits", []) + github.get("local_commits", []) + github.get("pull_requests", []):
        canonical = mapped.get(item.get("repo"))
        if canonical:
            projects[canonical]["active"] = True
    sessions = sources.get("sessions")
    if isinstance(sessions, dict) and isinstance(sessions.get("rows"), list):
        sessions = sessions["rows"]
    if isinstance(sessions, list):
        for item in sessions:
            canonical = mapped.get("session " + item.get("source", "gjc") + "/" + item.get("session_id", ""))
            if not canonical:
                continue
            entry = projects[canonical]
            entry["sessions"] += 1
            if item["cost_estimate"] is None:
                entry["cost_known"] = False
            else:
                cost = Decimal(str(item["cost_estimate"]))
                if not cost.is_finite() or cost < 0:
                    raise ValueError("Invalid native session cost")
                entry["cost"] += cost
            entry["active"] = True
    elif record.get("origin") == "daily-import" and isinstance(sessions, dict):
        counts, costs = sessions.get("projects"), sessions.get("project_costs")
        exact = {}
        if isinstance(counts, dict) and isinstance(costs, dict) and counts.keys() == costs.keys() and all(value is not None for value in costs.values()):
            exact = {key: Decimal(str(value)) for key, value in costs.items()}
            if any(not value.is_finite() or value < 0 for value in exact.values()):
                raise ValueError("Historical project costs are inconsistent")
            if sessions.get("cost") is not None and sum(exact.values(), Decimal(0)) != Decimal(str(sessions["cost"])):
                raise ValueError("Historical project costs are inconsistent")
        for raw, count in (counts or {}).items():
            if type(count) is not int or count < 0:
                raise ValueError("Invalid historical session count")
            canonical = mapped.get("session-aggregate " + raw)
            if canonical:
                projects[canonical]["sessions"] += count
                if raw in exact:
                    projects[canonical]["cost"] += exact[raw]
                else:
                    projects[canonical]["cost_known"] = False
                projects[canonical]["active"] |= count > 0
    slack = sources.get("slack") or {}
    for thread in slack.get("threads", []):
        canonical = mapped.get("slack " + str(thread.get("channel")))
        if canonical:
            projects[canonical]["threads"] += 1
            projects[canonical]["active"] = True
    outcomes = record.get("outcomes") or {}
    entries = outcomes.items() if record.get("origin") == "daily-import" else (
        (item.get("name"), item) for item in outcomes.get("projects", []))
    for canonical, item in entries:
        if canonical and isinstance(item, dict) and item.get("did"):
            projects[canonical]["active"] = True
    for key, item in projects.items():
        item["cost"] = str(item["cost"])
    return {"projects": dict(projects), "unclassified": matches.get("unclassified") or [],
            "coverage": record.get("coverage") or {}}


def complete(days, missing):
    if missing:
        return False
    for contribution in days.values():
        coverage = contribution["coverage"]
        for source in ("github", "sessions", "slack"):
            value = coverage.get(source)
            if isinstance(value, dict):
                value = value.get("status", value.get("activity"))
            if value not in ("complete", "done"):
                return False
    return True


def load(vault, *, as_of=None, provisional=None):
    """Replace corrected dates, drop expired days, and retain explicitly missing coverage."""
    vault = Path(vault)
    today = as_of or datetime.now(ZoneInfo("Asia/Seoul")).date()
    store = _store(vault)
    frozen = store.read_frozen(provisional) if provisional else None
    if frozen:
        frozen_day = date(2000 + int(frozen["date"][:2]), int(frozen["date"][2:4]), int(frozen["date"][4:]))
        if not 0 <= (today - frozen_day).days <= 90:
            raise ValueError("Provisional Daily revision is outside the rolling window")
    directory = vault / ".gjc/evidence/daily-records"
    _reject_symlink_components(directory)
    directory.mkdir(parents=True, exist_ok=True)
    _reject_symlink_components(directory)
    if directory.is_symlink():
        raise ValueError("Daily cache directory is a symlink")
    lock_path = directory / "aggregate.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = directory / "aggregate-cache.json"
        try:
            old = json.loads(path.read_text()) if path.exists() and not path.is_symlink() else {}
            if not isinstance(old, dict) or old.get("version") != 2:
                old = {}
        except (ValueError, OSError):
            old = {}
        prior = old.get("days", {})
        days, missing = {}, []
        for offset in range(90, -1, -1):
            d = today - timedelta(days=offset)
            short = d.strftime("%y%m%d")
            pointer = {"revision": provisional} if frozen and frozen["date"] == short else store.pointer(short)
            if pointer is None:
                # today is recorded by tomorrow's Daily, so its absence is not a coverage gap yet
                if offset:
                    missing.append(d.isoformat())
                continue
            record = frozen if frozen and frozen["date"] == short else store.read(short)
            revision = pointer["revision"]
            cached = prior.get(short)
            def checksum(value):
                return hashlib.sha256((revision + json.dumps(value, ensure_ascii=False, sort_keys=True,
                                                           separators=(",", ":"))).encode()).hexdigest()
            if (isinstance(cached, dict) and cached.get("revision") == revision and
                    cached.get("checksum") == checksum(cached.get("value"))):
                entry = cached
            else:
                value = _contribution(record)
                entry = {"revision": revision, "value": value, "checksum": checksum(value)}
            days[short] = entry
        data = {"version": 2, "as_of": today.isoformat(), "days": days}
        fd, name = tempfile.mkstemp(prefix=".aggregate-", dir=directory)
        try:
            with os.fdopen(fd, "w") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(data, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)
        return {short: entry["value"] for short, entry in days.items()}, missing
