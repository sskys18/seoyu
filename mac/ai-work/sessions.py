#!/usr/bin/env python3
"""Summarise local AI coding sessions (GJC, Codex CLI, Claude Code) touched in the last N days.

One JSON object per session on stdout: what the work was (project, title, first request) and how it was done (requests,
tool calls by kind, subagents, workflow skills, browser use, models, tokens, active seconds in total and per KST day). Metadata only: no tool output or
reply text. Projects under the profile's private_work_roots keep only the project name; their title and first request are dropped.
"""

from __future__ import annotations

import collections
import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import session_days
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "oci-gajaeway/ops"))
from usage_components import accumulate

HOME = Path.home()
KST = timezone(timedelta(hours=9))
with open(os.environ["SEOYU_PROFILE"], encoding="utf-8") as _profile:
    PRIVATE_ROOTS = tuple(Path(root).expanduser() for root in json.load(_profile)["private_work_roots"])


def private(path: Path) -> bool:
    return any(path == root or root in path.parents for root in PRIVATE_ROOTS)


def project(cwd: str) -> tuple[str, bool]:
    p = Path(cwd or "~")
    company = private(p)
    if p == HOME:
        return "~", company
    return p.name, company


def first_text(content) -> str:
    if isinstance(content, str):
        return content
    for c in content or []:
        if isinstance(c, dict) and c.get("type") in ("text", "input_text") and c.get("text"):
            return c["text"]
    return ""


def clean(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s[:n] + ("…" if len(s) > n else "")


def finish(rec: dict, company: bool) -> dict | None:
    if not rec["requests"]:
        return None
    if company:
        rec["title"] = ""
        rec["ask"] = ""
    rec["company"] = company
    del rec["_last"]
    rec["tools"] = dict(collections.Counter(rec["tools"]).most_common(8))
    rec["models"] = dict(collections.Counter(rec["models"]).most_common(3))
    rec["skills"] = sorted(set(rec["skills"]))
    for usage in rec["day_usage"].values():
        tokens_unknown, tokens_seen = usage.pop("_tokens_unknown"), usage.pop("_tokens_seen")
        cost_unknown, cost_seen = usage.pop("_cost_unknown"), usage.pop("_cost_seen")
        errors_known = usage.pop("_errors_known")
        errors_unknown = usage.pop("_errors_unknown")
        usage["tokens"] = None if tokens_unknown or not tokens_seen else usage["tokens"]
        usage["cost"] = None if cost_unknown or not cost_seen else float(usage["cost"])
        usage["errors"] = usage["errors"] if errors_known and not errors_unknown else None
        usage["models"] = sorted(set(usage["models"]))
    return rec


def new(tool: str, sid: str, cwd: str, title: str) -> tuple[dict, bool]:
    proj, company = project(cwd)
    return {"tool": tool, "id": sid, "project": proj, "title": clean(title or "", 80), "ask": "", "start": None,
            "end": None, "requests": 0, "tools": [], "subagents": 0, "browser": 0, "skills": [], "models": [],
            "tokens": 0, "active": 0, "days": {}, "day_usage": {}, "_last": None}, company


def usage_day(rec, ts):
    if not ts:
        return None
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Session event timestamp requires a timezone")
    date = parsed.astimezone(KST).date().isoformat()
    return rec["day_usage"].setdefault(date, {"tokens": 0, "cost": Decimal(0), "errors": 0, "models": [], "components": {},
                                              "_tokens_seen": False, "_tokens_unknown": False,
                                              "_cost_seen": False, "_cost_unknown": False, "_errors_known": False,
                                              "_errors_unknown": False})


def add_usage(day, tokens, cost, model=None):
    if day is None:
        return
    if type(tokens) is int and tokens >= 0:
        day["tokens"] += tokens
        day["_tokens_seen"] = True
    else:
        day["_tokens_unknown"] = True
    if isinstance(cost, (int, float, str)) and not isinstance(cost, bool):
        value = Decimal(str(cost))
        if not value.is_finite() or value < 0:
            raise ValueError("Invalid session cost")
        day["cost"] += value
        day["_cost_seen"] = True
    else:
        day["_cost_unknown"] = True
    if model:
        day["models"].append(model)


def stamp(rec: dict, ts: str | None) -> None:
    """Track first/last activity and active seconds (gaps over 10 minutes are idle, e.g. a resumed session)."""
    if not ts:
        return
    usage_day(rec, ts)
    t = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    if rec["_last"] is not None and 0 < t - rec["_last"] <= 600:
        rec["active"] += int(t - rec["_last"])
        day = datetime.fromtimestamp(t, KST).strftime("%Y-%m-%d")
        rec["days"][day] = rec["days"].get(day, 0) + int(t - rec["_last"])
    rec["_last"] = t
    rec["start"] = rec["start"] or ts
    rec["end"] = ts


def automated(text: str) -> str:
    """Label for scripted sessions (launchd Daily etc.), so their prompt is not shown as a title."""
    t = text.lstrip()
    if t.startswith("AUTOMATED_DAILY=1"):
        return "자동 실행: Daily " + ("research compile" if "COMPILE_ONLY" in t[:80] else "루틴")
    return ""


def is_user_turn(text: str) -> bool:
    t = text.lstrip()
    return bool(t) and not t.startswith(("<system", "<user_instructions", "<environment_context", "[Request interrupted"))


def gjc(path: Path) -> dict | None:
    header, events = session_days._read_source(path)
    return gjc_session(header, events)


def gjc_session(header, events):
    rec, company = new("GJC", header["id"], header.get("cwd", ""), header.get("title", ""))
    for d in sorted(events.values(), key=lambda event: (session_days.parse_timestamp(event["timestamp"]), event["id"])):
        stamp(rec, d.get("timestamp"))
        usage_day(rec, d.get("timestamp"))["_errors_known"] = True
        m = d.get("message") or {}
        if m.get("role") == "user" and d.get("type") == "message":
            t = first_text(m.get("content"))
            if is_user_turn(t):
                rec["requests"] += 1
                if not rec["ask"]:
                    rec["ask"] = clean(t, 120)
                    if automated(t):
                        rec["title"] = rec["ask"] = automated(t)
        elif m.get("role") == "assistant":
            usage = m.get("usage") or {}
            rec["tokens"] += usage.get("totalTokens", 0)
            tokens = usage.get("totalTokens")
            if tokens is None and type(usage.get("input")) is int and type(usage.get("output")) is int:
                tokens = usage["input"] + usage["output"]
            cost = usage.get("cost")
            day = usage_day(rec, d.get("timestamp"))
            add_usage(day, tokens, cost.get("total") if isinstance(cost, dict) else None, m.get("model"))
            if m.get("model"):
                accumulate(day["components"], m["model"], usage)
                rec["models"].append(m["model"])
            for c in m.get("content") or []:
                if not (isinstance(c, dict) and c.get("type") == "toolCall"):
                    continue
                name, args = c.get("name", "?"), c.get("arguments") or {}
                rec["tools"].append(name)
                if name == "task":
                    rec["subagents"] += max(len(args.get("tasks") or []), 1)
                elif name == "skill" and args.get("name"):
                    rec["skills"].append(args["name"])
                elif name == "bash" and "aside " in str(args.get("command", ""))[:200]:
                    rec["browser"] += 1
        elif m.get("role") == "toolResult":
            day = usage_day(rec, d.get("timestamp"))
            if type(m.get("isError")) is not bool:
                day["_errors_unknown"] = True
            elif m["isError"]:
                day["errors"] += 1
    return finish(rec, company)


def codex(path: Path) -> dict | None:
    rec = company = None
    previous_tokens = 0
    model = None
    for line in path.open(errors="replace"):
        try:
            d = json.loads(line)
        except ValueError as error:
            raise ValueError(f"Invalid Codex session JSONL: {path}") from error
        t, p = d.get("type"), d.get("payload") or {}
        if t == "session_meta":
            rec, company = new("Codex", p.get("id", path.stem), p.get("cwd", ""), "")
            continue
        if rec is None:
            return None
        stamp(rec, d.get("timestamp"))
        if t == "turn_context" and p.get("model"):
            rec["models"].append(p["model"])
            model = p["model"]
            usage_day(rec, d.get("timestamp"))["models"].append(model)
        elif t == "response_item" and p.get("type") == "message" and p.get("role") == "user":
            txt = first_text(p.get("content"))
            if is_user_turn(txt):
                rec["requests"] += 1
                rec["ask"] = rec["ask"] or clean(txt, 120)
                rec["title"] = rec["title"] or clean(txt, 80)
        elif t == "response_item" and p.get("type") in ("function_call", "custom_tool_call", "local_shell_call"):
            name = p.get("name") or p.get("type")
            rec["tools"].append(name)
            if "aside " in str(p.get("arguments", ""))[:300]:
                rec["browser"] += 1
        elif t == "event_msg" and p.get("type") == "token_count":
            info = (p.get("info") or {}).get("total_token_usage") or {}
            total = info.get("total_tokens")
            delta = total - previous_tokens if type(total) is int and total >= previous_tokens else None
            if type(total) is int:
                previous_tokens = total
                rec["tokens"] = max(rec["tokens"], total)
            add_usage(usage_day(rec, d.get("timestamp")), delta, None, model)
    return finish(rec, company) if rec else None


def claude(path: Path) -> dict | None:
    rec = company = None
    for line in path.open(errors="replace"):
        try:
            d = json.loads(line)
        except ValueError as error:
            raise ValueError(f"Invalid Claude session JSONL: {path}") from error
        if rec is None and d.get("cwd"):
            rec, company = new("Claude", d.get("sessionId", path.stem), d["cwd"], "")
        if rec is None:
            continue
        if d.get("type") == "summary" and d.get("summary"):
            rec["title"] = clean(d["summary"], 80)
        stamp(rec, d.get("timestamp"))
        m = d.get("message") or {}
        if d.get("type") == "user" and not d.get("isSidechain") and m.get("role") == "user":
            txt = first_text(m.get("content"))
            if is_user_turn(txt):
                rec["requests"] += 1
                rec["ask"] = rec["ask"] or clean(txt, 120)
                rec["title"] = rec["title"] or clean(txt, 80)
        elif d.get("type") == "assistant":
            u = m.get("usage") or {}
            rec["tokens"] += sum(u.get(k, 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            values = [u.get(k) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
            tokens = sum(values) if all(type(value) is int and value >= 0 for value in values) else None
            add_usage(usage_day(rec, d.get("timestamp")), tokens, None, m.get("model"))
            if m.get("model"):
                rec["models"].append(m["model"])
            for c in m.get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    name, args = c.get("name", "?"), c.get("input") or {}
                    rec["tools"].append(name)
                    if name in ("Task", "Agent"):
                        rec["subagents"] += 1
                    elif name == "Skill" and args.get("skill"):
                        rec["skills"].append(args["skill"])
                    elif name == "Bash" and "aside " in str(args.get("command", ""))[:200]:
                        rec["browser"] += 1
    return finish(rec, company) if rec else None


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--daily":
        sys.argv.pop(1)
        daily_main()
        return
    days = float(sys.argv[1]) if len(sys.argv) > 1 else 8
    since = time.time() - days * 86400
    gjc_root = HOME / ".gjc/agent/sessions"
    if gjc_root.is_dir():
        paths = [path for path in session_days._source_paths(gjc_root) if Path(path).stat().st_mtime >= since]
        for session in session_days._load_sessions(paths).values():
            rec = gjc_session(session["header"], session["events"])
            if rec:
                print(json.dumps(rec, ensure_ascii=False))
    sources = [
        (HOME / ".codex/sessions", "*/*/*/*.jsonl", codex),
        (HOME / ".claude/projects", "*/*.jsonl", claude),
    ]
    for root, pattern, parse in sources:
        if not root.is_dir():
            continue
        for f in root.glob(pattern):
            if f.stat().st_mtime < since:
                continue
            rec = parse(f)
            if rec:
                print(json.dumps(rec, ensure_ascii=False))


def daily_main(argv=None):
    parser = argparse.ArgumentParser(description="Collect unified per-KST-day session metadata")
    parser.add_argument("--date", required=True)
    parser.add_argument("--week", action="store_true")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--patterns", action="store_true")
    parser.add_argument("--gjc-dir", type=Path, default=HOME / ".gjc/agent/sessions")
    parser.add_argument("--codex-dir", type=Path, default=HOME / ".codex/sessions")
    parser.add_argument("--claude-dir", type=Path, default=HOME / ".claude/projects")
    args = parser.parse_args(argv)
    window = session_days._date_window(args.date, args.week)
    rows, coverage = [], {}
    try:
        if not args.gjc_dir.is_dir():
            raise FileNotFoundError("GJC session source is unavailable")
        gjc_rows = session_days.extract_sessions(str(args.gjc_dir), args.date, args.full, args.patterns, args.week)
        for row in gjc_rows:
            cwd = Path(row.get("cwd") or "~")
            if private(cwd):
                row.update(title="", first_msg="", exchanges=[], files_touched=[], intents=[])
                for field in ("user_prompts", "tool_sequence", "file_sequence"):
                    if field in row:
                        row[field] = []
        rows.extend(gjc_rows)
        coverage["gjc"] = {"status": "complete", "usage": "partial" if any(
            row["total_tokens"] is None or row["cost_estimate"] is None or row["error_count"] is None
            for row in gjc_rows) else "complete"}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        coverage["gjc"] = {"status": "error", "error": str(error)}
    for source, root, pattern, parse in (("codex", args.codex_dir, "*/*/*/*.jsonl", codex),
                                         ("claude", args.claude_dir, "*/*.jsonl", claude)):
        provider_rows = []
        try:
            if not root.is_dir():
                raise FileNotFoundError(f"{source} session source is unavailable")
            for path in root.glob(pattern):
                rec = parse(path)
                if not rec:
                    continue
                for iso_date, usage in rec["day_usage"].items():
                    instant = datetime.fromisoformat(iso_date).replace(tzinfo=KST)
                    if window and not window[0] <= instant < window[1]:
                        continue
                    active = rec["days"].get(iso_date)
                    provider_rows.append({"date": instant.strftime("%y%m%d"), "source": source,
                                          "session_id": rec["id"], "project": rec["project"],
                                          "usage_scope": "kst_day", "start_time": "", "title": rec["title"],
                                          "duration_min": None if active is None else active / 60,
                                          "cost_estimate": usage["cost"], "error_count": usage["errors"],
                                          "total_tokens": usage["tokens"], "total_tools": None,
                                          "model": usage["models"][0] if len(usage["models"]) == 1 else None})
            rows.extend(provider_rows)
            coverage[source] = {"status": "complete", "usage": "partial" if any(
                row["total_tokens"] is None or row["cost_estimate"] is None or row["error_count"] is None
                for row in provider_rows) else "complete"}
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            coverage[source] = {"status": "error", "error": str(error)}
    rows.sort(key=lambda row: (row["date"], row["source"], row["session_id"]))
    status = "complete" if all(value["status"] == "complete" and value.get("usage", "complete") == "complete"
                               for value in coverage.values()) else "partial"
    print(json.dumps({"status": status, "rows": rows, "coverage": coverage}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    main()
