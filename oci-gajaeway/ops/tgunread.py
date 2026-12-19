#!/usr/bin/env python3
"""07:00 KST unread summary of the owner's unmuted Telegram chats (owner 2026-11-17).

  tgunread.py fetch            queue an `unread` request (with messages) to the collector, wait, save
                               data/tg-unread/<KST date>.json, print every unread message
  tgunread.py deliver <md>     send the summary file to the owner DM (split at 4000 chars); only when every part was
                               sent, queue `mark_read` for the chats of today's fetch, up to the message last fetched

Messages that arrive after `fetch` stay unread. The collector is the only Telegram session client (tg_requests queue).
"""
import datetime
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

OWNER_CHAT_ID = str(json.load(open(os.environ["SEOYU_PROFILE"]))["owner_chat_id"])
DB = "/workspace/tg/data/tg.db"
TOKEN = os.path.expanduser("~/.gajaeway/secrets/telegram-token")
DIR = os.path.expanduser("~/.gajaeway/workspace/data/tg-unread")
KST = datetime.timezone(datetime.timedelta(hours=9))


def today():
    return datetime.datetime.now(KST).strftime("%Y-%m-%d")


def request(kind, params, timeout):
    db = sqlite3.connect(DB, timeout=30)
    rid = db.execute("insert into tg_requests(type,params) values(?,?)", (kind, json.dumps(params))).lastrowid
    db.commit()
    end = time.time() + timeout
    while time.time() < end:
        time.sleep(5)
        status, result = db.execute("select status,result from tg_requests where id=?", (rid,)).fetchone()
        if status == "done":
            return json.loads(result)
        if status == "error":
            sys.exit(f"{kind} request {rid} failed: {result}")
    sys.exit(f"{kind} request {rid} not served in {timeout}s (collector down?)")


def fetch():
    res = request("unread", {"messages": True}, 600)
    os.makedirs(DIR, exist_ok=True)
    path = os.path.join(DIR, today() + ".json")
    with open(path, "w") as f:
        json.dump(res, f, ensure_ascii=False)
    print(f"saved {path}: {res['unread']} unread in {res['chats']} unmuted chats")
    for row in res["rows"]:
        print(f"\n## {row['title']} ({row['type']}, {row['unread']} unread, {row['mentions']} mentions of owner)")
        for m in row["messages"]:
            t = datetime.datetime.fromtimestamp(m["date"], KST).strftime("%m-%d %H:%M")
            who = "owner" if m["out"] else (m["from"] or "?")
            extra = "".join([f" [{m['media']}]" if m["media"] else "", " [@owner]" if m["mentioned"] else "",
                             f" [reply to {m['reply_to']}]" if m["reply_to"] else ""])
            print(f"- {t} #{m['id']} {who}{extra}: {m['text']}")


def send(text):
    token = open(TOKEN).read().strip()
    data = urllib.parse.urlencode({"chat_id": OWNER_CHAT_ID, "text": text, "disable_web_page_preview": "true"}).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30) as r:
        res = json.load(r)
    if not res.get("ok"):
        sys.exit(f"sendMessage: {res.get('description')}")


def parts(text, size=4000):
    out, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > size:
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:size])
            line = line[size:]
        if len(cur) + len(line) > size:
            out.append(cur)
            cur = ""
        cur += line
    if cur.strip():
        out.append(cur)
    return out


def deliver(md):
    snap = os.path.join(DIR, today() + ".json")
    if not os.path.isfile(snap):
        sys.exit(f"no fetch for today: {snap}")
    if os.path.getmtime(md) < os.path.getmtime(snap):
        # a summary written before this fetch belongs to an earlier run (2026-12-12: deliver ran in parallel with the
        # write and sent the previous test run's file first)
        sys.exit(f"stale summary: {md} is older than {snap}; write the summary first")
    rows = json.load(open(snap))["rows"]
    text = open(md).read().strip()
    if not text:
        sys.exit("empty summary")
    for p in parts(text):
        send(p)
    chats = [{"peer": r["peer"], "max_id": max([m["id"] for m in r["messages"]] or [r["max_id"]])} for r in rows]
    res = request("mark_read", {"chats": chats}, 300) if chats else {"marked": 0, "requested": 0, "missing": []}
    print(f"sent; marked read {res['marked']}/{res['requested']}" + (f", missing {res['missing']}" if res["missing"] else ""))


if __name__ == "__main__":
    if sys.argv[1:] == ["fetch"]:
        fetch()
    elif len(sys.argv) == 3 and sys.argv[1] == "deliver":
        deliver(sys.argv[2])
    else:
        sys.exit(__doc__)
