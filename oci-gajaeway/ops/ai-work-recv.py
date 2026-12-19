#!/usr/bin/env python3
"""Forced command of the Mac's ai-work-push key on OCI (via ai-work-recv.sh). Reads one JSON object on stdin:

  {"collected": <epoch s>, "sessions": [<mac/ai-work/sessions.py record>...]}

Validates it, merges it into ~/.gajaeway/workspace/data/ai-work.db (sessions by tool+id, so
repeated pushes are idempotent), then re-renders the blog's /usage/ page with ai-work-page.py. Accepts nothing else.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from usage_components import validate_components

DB = Path(os.environ.get("AI_WORK_DB", Path.home() / ".gajaeway/workspace/data/ai-work.db"))
SESSION_KEYS = {"tool", "id", "project", "title", "ask", "start", "end", "requests", "tools", "subagents", "browser",
                "skills", "models", "tokens", "active", "days", "company", "day_usage"}


def validate(doc: dict) -> None:
    assert set(doc) == {"collected", "sessions"} and type(doc["collected"]) is int
    for s in doc["sessions"]:
        assert set(s) == SESSION_KEYS and s["tool"] in ("GJC", "Codex", "Claude")
        assert all(isinstance(s[k], str) for k in ("id", "project", "title", "ask"))
        assert all(type(s[k]) is int for k in ("requests", "subagents", "browser", "tokens", "active"))
        assert isinstance(s["days"], dict) and all(type(v) is int for v in s["days"].values())
        assert isinstance(s["tools"], dict) and isinstance(s["models"], dict) and isinstance(s["skills"], list)
        assert not s["company"] or (s["title"] == "" and s["ask"] == "")
        assert isinstance(s["day_usage"], dict)
        for day, u in s["day_usage"].items():
            assert isinstance(day, str) and set(u) == {"tokens", "cost", "errors", "models", "components"}
            assert u["tokens"] is None or type(u["tokens"]) is int
            assert u["errors"] is None or type(u["errors"]) is int
            assert u["cost"] is None or type(u["cost"]) in (int, float)
            assert isinstance(u["models"], list) and all(isinstance(m, str) for m in u["models"])
            validate_components(u["components"], u["cost"], u["tokens"], u["models"])


def main() -> None:
    raw = sys.stdin.buffer.read(20_000_001)
    if len(raw) > 20_000_000:
        sys.exit("rejected: over 20 MB")
    try:
        doc = json.loads(raw)
        validate(doc)
    except (ValueError, AssertionError, TypeError, KeyError, OverflowError):
        sys.exit("rejected: not an ai-work record")
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB)
    con.executescript("""
      create table if not exists sessions(tool text, id text, project text, company int, title text, ask text,
        start text, "end" text, requests int, tools text, subagents int, browser int, skills text, models text,
        tokens int, active int, days text, day_usage text, primary key(tool, id));
      drop table if exists grok_runs;
      create table if not exists meta(k text primary key, v text);
    """)
    if "day_usage" not in {r[1] for r in con.execute("pragma table_info(sessions)")}:
        con.execute("alter table sessions add column day_usage text")
    with con:
        for s in doc["sessions"]:
            con.execute("insert or replace into sessions values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                s["tool"], s["id"], s["project"], int(s["company"]), s["title"], s["ask"], s["start"], s["end"],
                s["requests"], json.dumps(s["tools"], ensure_ascii=False), s["subagents"], s["browser"],
                json.dumps(s["skills"], ensure_ascii=False), json.dumps(s["models"], ensure_ascii=False), s["tokens"], s["active"], json.dumps(s["days"]),
                json.dumps(s["day_usage"], ensure_ascii=False)))
        con.execute("insert or replace into meta values('collected', ?)", (str(doc["collected"]),))
    con.close()
    os.chmod(DB, 0o600)
    print(f"stored sessions={len(doc['sessions'])}")


if __name__ == "__main__":
    main()
