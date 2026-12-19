#!/usr/bin/env python3
"""GJC native-event union and KST day projection for the unified AI-work collector.

Session-day counts are distinct from session IDs. Duration is an elapsed event
window, not active work time. Use sessions.py as the collector entry point.
"""

import json
import math
import os
import re
from datetime import datetime, timezone, timedelta
from collections import defaultdict

KST = timezone(timedelta(hours=9))

def format_duration(minutes: float) -> str:
    """Format duration: <1m → '1m', 1-59m → 'Xm', 60+ → 'XhYm'."""
    if minutes < 1:
        return "1m"
    if minutes < 60:
        return f"{int(minutes)}m"
    h = int(minutes // 60)
    m = int(minutes % 60)
    return f"{h}h{m}m" if m > 0 else f"{h}h"


def parse_timestamp(ts: str) -> datetime:
    """Require an ISO timestamp with an explicit UTC offset."""
    if not isinstance(ts, str):
        raise ValueError("Missing or non-string timestamp")
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"Naive timestamp: {ts!r}")
    return parsed


_GJC_FILE_KEYS = ("path", "file", "file_path", "filename")


class SourceError(ValueError):
    """A source cannot safely contribute to the report."""


def _gjc_basename(val):
    return os.path.basename(str(val).split(":", 1)[0])


def _is_compacted(event):
    # A pruned tool result (message.prunedAt) is a compacted copy too: migrated session
    # stores keep the same event with its output replaced.
    encoded = json.dumps(event, ensure_ascii=False)
    return bool(event.get("evictedContent") or event["message"].get("prunedAt")
                or "__gjcColdSpillArguments" in encoded
                or "[Compacted history content evicted" in encoded)


def _accounting_identity(event):
    message = event["message"]
    calls = [(item.get("id"), item.get("name")) for item in message.get("content", [])
             if isinstance(item, dict) and item.get("type") == "toolCall"]
    return (parse_timestamp(event["timestamp"]), message.get("role"),
            message.get("usage"), message.get("model"), message.get("isError"), calls)


def _add_event(events, obj, filepath):
    previous = events.get(obj["id"])
    if previous is not None and previous != obj:
        previous_compacted, current_compacted = _is_compacted(previous), _is_compacted(obj)
        if ((previous_compacted or current_compacted)
                and _accounting_identity(previous) == _accounting_identity(obj)):
            if previous_compacted and not current_compacted:
                events[obj["id"]] = obj
            return
        raise SourceError(f"{filepath}: conflicting native event ID {obj['id']}")
    events[obj["id"]] = obj


def _read_source(filepath, window=None):
    # Read one JSONL record at a time, validating even discarded events.
    # Only a demonstrably completed in-flight tail is excluded from the snapshot.
    header = None
    events = {}
    with open(filepath, "rb") as stream:
        number = 0
        while True:
            line = stream.readline()
            if not line:
                break
            number += 1
            if not line.strip():
                continue
            recovered_tail = False
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                if not line.endswith(b"\n"):
                    appended = stream.readline()
                    if appended:
                        try:
                            obj = json.loads(line + appended)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            pass
                        else:
                            recovered_tail = True
                if not recovered_tail:
                    raise SourceError(f"{filepath}:{number}: invalid JSONL") from exc
            if not isinstance(obj, dict):
                raise SourceError(f"{filepath}:{number}: expected object")
            if header is None:
                if obj.get("type") != "session":
                    raise SourceError(f"{filepath}: missing native session header")
                if not isinstance(obj.get("id"), str) or not obj["id"]:
                    raise SourceError(f"{filepath}: missing native session ID")
                try:
                    parse_timestamp(obj.get("timestamp"))
                except (ValueError, TypeError) as exc:
                    raise SourceError(f"{filepath}: invalid header timestamp") from exc
                if not recovered_tail:
                    header = obj
                continue
            if obj.get("type") == "session":
                raise SourceError(f"{filepath}: multiple session headers")
            if obj.get("type") == "header_patch":
                patch = obj.get("patch")
                if not isinstance(patch, dict):
                    raise SourceError(f"{filepath}: invalid header patch")
                if "title" in patch:
                    if not isinstance(patch["title"], str):
                        raise SourceError(f"{filepath}: invalid patched title")
                    header["title"] = patch["title"]
                continue
            if not isinstance(obj.get("type"), str) or not obj["type"]:
                raise SourceError(f"{filepath}: missing event type")
            if obj["type"] != "message":
                continue
            event_id = obj.get("id")
            if not isinstance(event_id, str) or not event_id:
                raise SourceError(f"{filepath}: missing native event ID")
            try:
                timestamp = parse_timestamp(obj.get("timestamp"))
            except (ValueError, TypeError) as exc:
                raise SourceError(f"{filepath}: event {event_id}: invalid timestamp") from exc
            if not isinstance(obj.get("type"), str) or not obj["type"]:
                raise SourceError(f"{filepath}: event {event_id}: missing event type")
            if obj["type"] == "message":
                msg = obj.get("message")
                if not isinstance(msg, dict) or not isinstance(msg.get("role"), str) or not msg["role"]:
                    raise SourceError(f"{filepath}: event {event_id}: invalid message")
                if not isinstance(msg.get("content", []), (list, str)):
                    raise SourceError(f"{filepath}: event {event_id}: invalid content")
                if msg.get("usage") is not None and not isinstance(msg["usage"], dict):
                    raise SourceError(f"{filepath}: event {event_id}: invalid usage")
                msg = {key: value for key, value in msg.items() if key != "providerPayload"}
                if isinstance(msg.get("content"), list):
                    msg["content"] = [{key: value for key, value in item.items() if key != "thinkingSignature"}
                                      if isinstance(item, dict) else item for item in msg["content"]]
                obj = dict(obj, message=msg)
            if not recovered_tail and (window is None or window[0] <= timestamp < window[1]):
                _add_event(events, obj, filepath)
    if header is None:
        raise SourceError(f"{filepath}: missing native session header")
    return header, events


def _source_paths(root):
    # Unlike glob, scandir does not hide missing or unreadable directories.
    paths = []
    with os.scandir(root) as projects:
        for project in projects:
            if not project.name.startswith(".") and project.is_dir():
                with os.scandir(project.path) as entries:
                    for entry in entries:
                        if not entry.name.startswith(".") and entry.name.endswith(".jsonl"):
                            if not entry.is_file():
                                raise SourceError(f"{entry.path}: not a regular source file")
                            # GJC creates the session file before its header; a 0-byte file is a session that never
                            # started (12-05: one blocked the whole daily), not a corrupt source.
                            if entry.stat().st_size == 0:
                                continue
                            paths.append(entry.path)
    return sorted(paths)


def _load_sessions(paths, window=None):
    sessions = {}
    for filepath in paths:
        header, events = _read_source(filepath, window)
        if not events:
            continue
        session = sessions.setdefault(header["id"], {
            "header": header, "events": {}, "source_files": []})
        original = session["header"]
        # Copied title updates are descriptive, not usage. Use first-source title.
        if (parse_timestamp(original["timestamp"]) != parse_timestamp(header["timestamp"])
                or original.get("cwd") != header.get("cwd")):
            raise SourceError(f"{filepath}: conflicting session header {header['id']}")
        session["source_files"].append(filepath)
        for obj in events.values():
            _add_event(session["events"], obj, filepath)
    return sessions


def _user_text(content):
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(item.get("text", "") for item in content
                         if isinstance(item, dict) and item.get("type") == "text")
    else:
        raise SourceError("Invalid user content")
    # Remove only known injected context blocks, never all XML-start prompts.
    for tag in ("system-reminder", "environment_context", "environment_details", "workspace-tree"):
        text = re.sub(rf"<{tag}(?:\s[^>]*)?>.*?</{tag}>", "", text, flags=re.DOTALL)
    return text.strip()


EXCHANGE_LIMIT = 12


def _clip(text, limit):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def _kst_clock(event):
    return parse_timestamp(event["timestamp"]).astimezone(KST).strftime("%H:%M")


def _daily_record(session, day, events, full, patterns):
    header = session["header"]
    sources = session["source_files"]
    cwd = header.get("cwd")
    project = os.path.basename(cwd.rstrip("/")) if cwd else os.path.basename(os.path.dirname(sources[0]))
    first_ts = parse_timestamp(events[0]["timestamp"]).astimezone(KST)
    last_ts = parse_timestamp(events[-1]["timestamp"]).astimezone(KST)
    elapsed = (last_ts - first_ts).total_seconds() / 60
    tools = defaultdict(int)
    files = set()
    inputs = outputs = turns = errors = 0
    cost = 0.0
    usage_seen = False
    tokens_known = cost_known = errors_known = True
    model = first_msg = None
    prompts, tool_sequence, file_sequence, intents = [], [], [], []
    exchanges = []
    for obj in events:
        msg = obj["message"]
        role = msg.get("role")
        if role == "user":
            text = _user_text(msg.get("content", []))
            if text:
                turns += 1
                first_msg = first_msg if first_msg is not None else text
                prompts.append(text.replace("\n", " ")[:150])
                exchanges.append({"at": _kst_clock(obj), "prompt": _clip(text, 300), "result": ""})
        elif role == "assistant":
            usage = msg.get("usage") or {}
            usage_seen = True
            if type(usage.get("input")) is int and type(usage.get("output")) is int:
                if usage["input"] < 0 or usage["output"] < 0:
                    raise SourceError("Negative native token usage")
                inputs += usage["input"]
                outputs += usage["output"]
            else:
                tokens_known = False
            native_cost = usage.get("cost") or {}
            if isinstance(native_cost, dict) and type(native_cost.get("total")) in (int, float):
                if not math.isfinite(native_cost["total"]) or native_cost["total"] < 0:
                    raise SourceError("Invalid native cost estimate")
                cost += native_cost["total"]
            else:
                cost_known = False
            model = model or msg.get("model")
            content = msg.get("content", [])
            if not isinstance(content, list):
                raise SourceError(f"{header['id']}: invalid assistant content")
            reply = "\n".join(item.get("text", "") for item in content
                              if isinstance(item, dict) and item.get("type") == "text").strip()
            if reply:
                # The last text of a turn is the agent's report of what that turn did.
                if not exchanges:
                    exchanges.append({"at": _kst_clock(obj), "prompt": None, "result": ""})
                exchanges[-1]["result"] = _clip(reply, 800)
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "toolCall":
                    continue
                name = item.get("name", "unknown")
                tools[name] += 1
                args = item.get("arguments") or {}
                fp = next((args[key] for key in _GJC_FILE_KEYS if args.get(key)), "")
                if not fp and isinstance(args.get("paths"), list) and args["paths"]:
                    fp = args["paths"][0]
                if fp and name in ("read", "edit", "write"):
                    files.add(_gjc_basename(fp))
                tool_sequence.append(name)
                if fp:
                    file_sequence.append(_gjc_basename(fp))
                if item.get("intent"):
                    intents.append(item["intent"])
        elif role == "toolResult":
            if type(msg.get("isError")) is not bool:
                errors_known = False
            elif msg["isError"]:
                errors += 1
    title = (header.get("title") or "").strip()
    if not title and first_msg:
        title = re.sub(r"<[^>]+>", "", first_msg.replace("\n", " ")).strip()[:80]
    result = {
        "file": sources[0], "source_files": list(sources),
        "session_id": header["id"], "project": project, "date": day,
        "started_at": parse_timestamp(header["timestamp"]).astimezone(KST).isoformat(),
        "start_time": first_ts.strftime("%H:%M"), "usage_scope": "kst_day",
        "duration": format_duration(elapsed), "duration_min": round(elapsed, 1),
        "duration_scope": "elapsed_event_window_not_work_time",
        "window_started_at": first_ts.isoformat(), "window_ended_at": last_ts.isoformat(),
        "title": title, "tool_counts": dict(sorted(tools.items(), key=lambda pair: -pair[1])),
        "total_tools": sum(tools.values()), "turns": turns,
        "total_tokens": inputs + outputs if usage_seen and tokens_known else None,
        "input_tokens": inputs if usage_seen and tokens_known else None,
        "output_tokens": outputs if usage_seen and tokens_known else None,
        "source": "gjc", "agent": "gjc", "model": model, "cwd": cwd,
        "cost_estimate": round(cost, 4) if usage_seen and cost_known else None,
        "error_count": errors if errors_known else None,
    }
    if full or patterns:
        result.update(cwd=cwd, files_touched=sorted(files)[:20], total_files=len(files),
                      first_msg=(first_msg or "")[:200], intents=intents[:20],
                      exchanges=exchanges[-EXCHANGE_LIMIT:])
    if patterns:
        result.update(user_prompts=prompts[:20], tool_sequence=tool_sequence[:50],
                      file_sequence=file_sequence[:30])
    return result


def _date_window(date, week=False):
    if date == "all":
        if week:
            raise ValueError("--week requires a YYMMDD date, not all")
        return None
    if not re.fullmatch(r"[0-9]{6}", date):
        raise ValueError("Date must be YYMMDD or all")
    ending_day = datetime.strptime(date, "%y%m%d").replace(tzinfo=KST)
    return ending_day - timedelta(days=6 if week else 0), ending_day + timedelta(days=1)


def _daily_rows(sessions, full, patterns):
    rows = []
    for session in sessions.values():
        days = defaultdict(list)
        ordered = sorted(session["events"].values(),
                         key=lambda event: (parse_timestamp(event["timestamp"]), event["id"]))
        for event in ordered:
            if event.get("type") != "message":
                continue
            ts = parse_timestamp(event["timestamp"])
            days[ts.astimezone(KST).strftime("%y%m%d")].append(event)
        for day, events in days.items():
            rows.append(_daily_record(session, day, events, full, patterns))
    return sorted(rows, key=lambda row: (row["date"], row["start_time"], row["session_id"]))


def extract_sessions(gjc_dir, date="all", full=False, patterns=False, week=False):
    """Return session-days, defaulting to all history; week ends on date in KST."""
    window = _date_window(date, week)
    return _daily_rows(_load_sessions(_source_paths(gjc_dir), window), full, patterns)


def extract_gjc_session(filepath, full=False, patterns=False, date="all"):
    """Return daily rows from one source, not lifetime totals."""
    window = _date_window(date)
    return _daily_rows(_load_sessions([filepath], window), full, patterns)



