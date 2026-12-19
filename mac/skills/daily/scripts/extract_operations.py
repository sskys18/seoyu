#!/usr/bin/env python3
"""Collect bounded operational counts from explicitly supplied read-only SQLite bindings."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from urllib.parse import quote

KST = timezone(timedelta(hours=9))


def _connection(value):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("SQLite binding must be an absolute path")
    cursor = Path(path.anchor)
    for part in path.parts[1:]:
        cursor /= part
        if cursor.is_symlink():
            raise ValueError("SQLite binding contains a symlink")
    if not path.is_file():
        raise ValueError("SQLite binding is unavailable")
    return sqlite3.connect("file:" + quote(os.fspath(path), safe="/") + "?mode=ro", uri=True, timeout=5)


def collect(date, gateway, telegram, forum, broker_usage=None):
    start = datetime.strptime("20" + date, "%Y%m%d").replace(tzinfo=KST)
    end = start + timedelta(days=1)
    utc_start, utc_end = (value.astimezone(timezone.utc).isoformat() for value in (start, end))
    result = {"date": date, "window": {"start": start.isoformat(), "end_exclusive": end.isoformat()}}
    try:
        with _connection(gateway) as db:
            events = db.execute("SELECT stage, count(*), sum(dispatch_attempts) FROM monitor_events "
                                "WHERE julianday(fired_at)>=julianday(?) AND julianday(fired_at)<julianday(?) "
                                "GROUP BY stage", (utc_start, utc_end)).fetchall()
            failures = db.execute("SELECT f.code, e.stage, count(*) FROM monitor_failures f "
                                  "JOIN monitor_events e ON e.event_id=f.event_id "
                                  "WHERE julianday(f.failed_at)>=julianday(?) AND julianday(f.failed_at)<julianday(?) "
                                  "GROUP BY f.code, e.stage", (utc_start, utc_end)).fetchall()
            deliveries = db.execute("SELECT state, count(*), sum(attempts) FROM deliveries "
                                    "WHERE julianday(created_at)>=julianday(?) AND julianday(created_at)<julianday(?) "
                                    "GROUP BY state", (utc_start, utc_end)).fetchall()
        result["gateway"] = {"status": "complete", "runs_by_current_stage": {stage: count for stage, count, _ in events},
                             "dispatch_attempts_for_fired_events": sum(attempts or 0 for _, _, attempts in events),
                             "failures_by_code_and_current_stage": [{"code": code, "stage": stage, "count": count}
                                                                    for code, stage, count in failures],
                             "deliveries_created_by_current_state": {state: count for state, count, _ in deliveries},
                             "delivery_attempts_for_created_deliveries": sum(attempts or 0 for _, _, attempts in deliveries),
                             "coverage": "current states and cumulative attempts, not a historical attempt or confirmation timestamp"}
    except (OSError, ValueError, sqlite3.Error) as error:
        result["gateway"] = {"status": "error", "error": str(error)}
    try:
        with _connection(telegram) as db:
            rows = db.execute("SELECT CAST(top_id AS TEXT), count(*) FROM messages "
                              "WHERE chat_id=? AND date>=? AND date<? GROUP BY top_id", 
                              (str(forum), int(start.timestamp()), int(end.timestamp()))).fetchall()
        result["forum"] = {"status": "complete", "posts_by_topic": {topic if topic is not None else "unknown": count
                                                                    for topic, count in rows},
                           "coverage": "replicated forum messages, not confirmed bot deliveries"}
    except (OSError, ValueError, sqlite3.Error) as error:
        result["forum"] = {"status": "error", "error": str(error)}
    if broker_usage is None:
        result["broker"] = {"status": "unavailable", "reason": "No OCI broker usage input was supplied."}
    else:
        try:
            path = Path(broker_usage)
            if not path.is_absolute() or any(parent.is_symlink() for parent in (path, *path.parents)):
                raise ValueError("Broker usage input must be an absolute non-symlink path")
            broker = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(broker, dict) or set(broker) != {"date", "usage_by_model"} or broker.get("date") != date or not isinstance(broker.get("usage_by_model"), dict):
                raise ValueError("Broker usage input has invalid date or model usage")
            for model, usage in broker["usage_by_model"].items():
                if (not isinstance(model, str) or not model or not isinstance(usage, dict) or set(usage) != {"tokens", "calls"} or
                        any(value is not None and (type(value) is not int or value < 0) for value in usage.values())):
                    raise ValueError("Broker usage contains invalid aggregate fields")
            result["broker"] = {"status": "complete", "usage_by_model": broker["usage_by_model"]}
        except (OSError, ValueError, TypeError) as error:
            result["broker"] = {"status": "error", "error": str(error)}
    result["status"] = ("complete" if all(result[name]["status"] == "complete" for name in ("gateway", "forum", "broker"))
                        else "partial")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True)
    parser.add_argument("--gateway", required=True)
    parser.add_argument("--telegram", required=True)
    parser.add_argument("--forum", required=True)
    parser.add_argument("--broker-usage", help="Private date-matched OCI broker usage input")
    args = parser.parse_args()
    value = collect(args.date, args.gateway, args.telegram, args.forum, args.broker_usage)
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))
    return 0 if value["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
