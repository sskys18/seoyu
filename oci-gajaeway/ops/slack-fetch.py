#!/usr/bin/env python3
"""Read configured Slack workspaces with the official Web API and store new messages.

OCI cron runs every minute for inbox triage. The user tokens of the
private "GJC Reader" app live in ~/.gajaeway/secrets/slack-<team>.token (mode 600); only read methods are called, except
`mark` (conversations.mark) for the inbox card Read button (owner 2026-12-03).
CodeVASP is not read: it is used only when the owner asks. Output: one JSON line per message, appended to
data/slack/<KST date>.jsonl with the fields slack-brief reads ({ws, ts, where, who, text, link}) and the fields
inbox-triage.py reads ({team, ch, thread_ts, dm, mine, to_me, bot}); 7 days kept.
A run catches up at most 48 h after a gap.
"""
import datetime as dt
import json
import os
import os
from pathlib import Path
import sys
import time
import urllib.parse
import urllib.request

WORKSPACE = Path.home() / ".gajaeway/workspace"
SECRETS = Path.home() / ".gajaeway/secrets"
DATA = WORKSPACE / "data/slack"
TEAMS = json.load(open(os.environ["SEOYU_PROFILE"]))["slack_teams"]
READ = {"search.messages", "users.info", "auth.test", "conversations.info", "conversations.replies", "conversations.history"}
KST = dt.timezone(dt.timedelta(hours=9))
CATCH_UP = 48 * 3600


def call(token, method, **args):
    if method not in READ:
        raise ValueError(f"refusing non-read Slack method {method}")
    body = urllib.parse.urlencode({k: str(v) for k, v in args.items()}).encode()
    for _ in range(5):
        request = urllib.request.Request(f"https://slack.com/api/{method}", data=body,
                                         headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                time.sleep(min(int(exc.headers.get("Retry-After", "5")), 60))
                continue
            raise
        if not data.get("ok"):
            raise RuntimeError(f"{method}: {data.get('error')}")
        return data
    raise RuntimeError(f"{method}: rate limited")


def mark(token, channel, ts):
    """The one write: move the owner's read point in a channel or DM to ts (inbox card Read button, owner 2026-12-03)."""
    body = urllib.parse.urlencode({"channel": channel, "ts": ts}).encode()
    request = urllib.request.Request("https://slack.com/api/conversations.mark", data=body,
                                     headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = json.load(response)
    if not data.get("ok"):
        raise RuntimeError(f"conversations.mark: {data.get('error')}")


def thread_of(permalink):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(permalink or "").query)
    return (q.get("thread_ts") or [None])[0]


def fetch(team, token, since):
    day = dt.datetime.fromtimestamp(since - 86400, KST).strftime("%Y-%m-%d")
    me = call(token, "auth.test")["user_id"]
    names, out, page, pages = {}, [], 1, 1
    while page <= min(pages, 20):
        result = call(token, "search.messages", query=f"after:{day}", sort="timestamp", sort_dir="asc",
                      count=100, page=page)
        messages = result["messages"]
        pages = int(messages.get("paging", {}).get("pages") or 1)
        for m in messages["matches"]:
            if float(m["ts"]) < since:
                continue
            ch = m.get("channel") or {}
            where = "DM" if ch.get("is_im") else "group-DM" if ch.get("is_mpim") else "#" + (ch.get("name") or "?")
            who = m.get("username") or m.get("user") or "?"
            if m.get("user"):
                if m["user"] not in names:
                    try:
                        user = call(token, "users.info", user=m["user"])["user"]
                        names[m["user"]] = user.get("real_name") or user.get("name") or m["user"]
                    except Exception:
                        names[m["user"]] = m["user"]
                who = names[m["user"]]
            text = m.get("text") or ""
            out.append({"ws": TEAMS[team], "ts": m["ts"], "where": where, "who": who,
                        "text": text, "link": m.get("permalink") or "",
                        "team": team, "ch": ch.get("id"), "thread_ts": thread_of(m.get("permalink")),
                        "dm": bool(ch.get("is_im") or ch.get("is_mpim")), "mine": m.get("user") == me,
                        "to_me": f"<@{me}>" in text, "bot": bool(m.get("bot_id") or m.get("subtype") == "bot_message")})
        page += 1
    return out


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA, 0o700)
    now = time.time()
    state = DATA / ".last_ts"
    since = float(state.read_text()) if state.exists() else now - 86400
    since = max(since, now - CATCH_UP)
    rows, counts = [], {}
    for team in TEAMS:
        token = (SECRETS / f"slack-{team}.token").read_text().strip()
        got = fetch(team, token, since)
        counts[TEAMS[team]] = len(got)
        rows.extend(got)
    rows.sort(key=lambda r: float(r["ts"]))
    target = DATA / (dt.datetime.now(KST).strftime("%Y%m%d") + ".jsonl")
    with open(target, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.chmod(target, 0o600)
    state.write_text(str(now))
    for old in DATA.glob("*.jsonl"):
        if old.stat().st_mtime < now - 7 * 86400:
            old.unlink()
    print(f"{dt.datetime.now(KST).isoformat(timespec='seconds')} since={int(since)} "
          + " ".join(f"{k}={v}" for k, v in counts.items()) + f" stored {len(rows)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"slack-fetch failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
