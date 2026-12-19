#!/usr/bin/env python3
"""Inbox triage: Telegram and Slack messages that need the owner, with their read state.

Two lanes for Telegram and Slack, decided here. `me`: a mention of the owner, a reply to the owner, or a person's DM
(Telegram), and a mention, DM, or reply in a thread the owner wrote in (Slack). Group messages outside those cases are
kept in a separate lane. Bots are never items. The Telegram collector stores raw candidates
and dialog state in tg.db (tg_incoming, tg_dialogs); Slack rows come from data/slack/. This script classifies them into
triage_inbox and decides per item. Mail is the third source: the gmail-push monitor picks mail worth a notice and calls `mail-card`.

Cards: every notice is one Telegram message to the owner with Investigate / Ignore / Read buttons. The gateway's
Telegram adapter (see
docs/system/gajaeway.md) hands each press to `send.js press`, which runs `press` here. Investigate wakes the gajae-way monitor inbox-triage, which answers in
the ops DM; Ignore closes the item; Read marks it read at the source (Telegram through the collector, Slack
conversations.mark, Gmail UNREAD label) and closes it. Slack thread replies have no read API, so their cards have no Read button. A card whose item the owner read or answered elsewhere is closed on the next tick.

  inbox-triage.py tick                 cron every minute: ingest Slack, close replied items, send due cards
  inbox-triage.py mail-card <gmail> <id> <summary>   one mail card (called by the mail monitors)
  inbox-triage.py press <card> <inv|ign|read>                apply a button press (called by send.js buttons)
  inbox-triage.py context <key>...     everything the monitor needs for the given items (thread, state, repo hints)
  inbox-triage.py search <term>...     search the Mac's GJC sessions now for prior work (mac/gjc-search, relay)
  inbox-triage.py status               counts per lane and status

Wait five minutes from each original message before offering an unread request. Read or replied
items close without reminders. Group requests by chat and Slack thread; the newest item anchors the buttons.
"""
import html
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

WS = Path(__file__).resolve().parent.parent
DB = "/workspace/tg/data/tg.db"
SLACK = WS / "data/slack"
SEARCH = WS / "data/gjc-search"
SEARCH_ALIVE_S = 90      # the Mac polls every 25 s; older means it is asleep or offline
SEARCH_WAIT_S = 90
LOG = WS / "data/inbox-triage.log"
KEY = Path("/home/ubuntu/.gajaeway/secrets/inbox-triage.key")
BOT_TOKEN = Path.home() / ".gajaeway/secrets/telegram-token"
PROFILE = json.load(open(os.environ["SEOYU_PROFILE"]))
OWNER_CHAT_ID = str(PROFILE["owner_chat_id"])
MAIL = {"gmail": WS / "data/gmail"}
HOOK = "http://127.0.0.1:8791/hook/585c26be-11e8-454f-9993-9eb0999dfb7a"
DISPATCH = WS / "ops/dispatch.md"
KST = dt.timezone(dt.timedelta(hours=9))
WAIT_S = 300
EXPIRE_S = 3 * 86400   # older open items and cards are closed without a send
MAX_ITEMS = 25         # cards per tick
ASKS = re.compile(r"[?？]|부탁|요청|확인(?:해|\s*(?:가능|좀|바랍|필요))|가능할까|해주세요|해 주세요|봐주|알려|언제|어떻게|"
                  r"\b(?:please|(?:can|could|would|will) you|asap)\b", re.I)
SCHEMA = """
create table if not exists triage_inbox(src text,chat_id text,msg_id text,date integer,lane text,kind text,chat_title text,
  sender text,sender_id text,text text,reply_to text,thread_ts text,link text,status text default 'new',created integer,
  updated integer,primary key(src,chat_id,msg_id));
create index if not exists idx_triage_status on triage_inbox(status,lane);
create table if not exists triage_state(k text primary key,v text);
create table if not exists triage_cards(id integer primary key autoincrement,src text,chat_id text,msg_id text,mode text,
  message_id integer,text text,status text default 'open',action text,created integer,updated integer);
create index if not exists idx_cards_open on triage_cards(status);"""


def log(msg):
    with LOG.open("a") as f:
        f.write(f"{dt.datetime.now(KST).isoformat(timespec='seconds')} {msg}\n")


def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("pragma busy_timeout=30000")
    c.executescript(SCHEMA)
    return c


def slack_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("slack_fetch", WS / "ops/slack-fetch.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def slack_token(team):
    return (Path.home() / f".gajaeway/secrets/slack-{team}.token").read_text().strip()


# ---------- Slack ingest ----------

def slack_rows(since):
    rows = []
    for f in sorted(SLACK.glob("*.jsonl")):  # at most 7 days of files (slack-fetch.py prunes)
        for line in f.open(encoding="utf-8"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("team") and float(r["ts"]) >= since:
                rows.append(r)
    return rows


def slack_lane(r, my_threads):
    if r["mine"] or r["bot"]:
        return None
    if r["dm"]:
        return "me", "dm"
    if r["to_me"]:
        return "me", "mention"
    if r["thread_ts"] and (r["team"], r["ch"], r["thread_ts"]) in my_threads:
        return "me", "thread"
    return "company", "chat"


def ingest_slack(c, now):
    rows = slack_rows(now - EXPIRE_S)
    my_threads = {(r["team"], r["ch"], r["thread_ts"] or r["ts"]) for r in rows if r["mine"]}
    n = 0
    for r in rows:
        lane = slack_lane(r, my_threads)
        if not lane:
            continue
        cur = c.execute(
            "insert or ignore into triage_inbox(src,chat_id,msg_id,date,lane,kind,chat_title,sender,text,thread_ts,link,"
            "created,updated) values('slack',?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"{r['team']}:{r['ch']}", r["ts"], int(float(r["ts"])), lane[0], lane[1], f"{r['ws']} {r['where']}",
             r["who"], r["text"], r["thread_ts"], r["link"], now, now))
        n += cur.rowcount
    return n, rows


def tg_lane(r):
    if r["bot"]:
        return None
    if r["mentioned"]:
        return "me", "mention"
    if r["private"]:
        return "me", "dm"
    if r["company"]:
        return "company", "chat"
    return None


def ingest_tg(c, now):
    last = int((c.execute("select v from triage_state where k='tg_rowid'").fetchone() or [0])[0])
    rows = c.execute("select rowid,* from tg_incoming where rowid>? order by rowid", (last,)).fetchall()
    n = 0
    for r in rows:
        lane = tg_lane(r)
        if lane:
            n += c.execute(
                "insert or ignore into triage_inbox(src,chat_id,msg_id,date,lane,kind,chat_title,sender,sender_id,text,"
                "reply_to,link,created,updated) values('tg',?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["chat_id"], str(r["msg_id"]), r["date"], lane[0], lane[1], r["chat_title"], r["sender"],
                 r["sender_id"], r["text"], r["reply_to"], r["link"], now, now)).rowcount
    if rows:
        c.execute("insert or replace into triage_state values('tg_rowid',?)", (str(rows[-1]["rowid"]),))
    return n


def asks(it):
    return bool(ASKS.search(re.sub(r"https?://\S+", "", it["text"] or "")))


# ---------- state ----------

def tg_state(c, it):
    d = c.execute("select * from tg_dialogs where peer=?", (it["chat_id"],)).fetchone()
    if not d:
        return {"read": None, "replied": False, "draft": False}
    msg = int(it["msg_id"])
    return {"read": None if d["read_in"] is None else d["read_in"] >= msg,
            "replied": (d["last_out"] or 0) > it["date"],
            "draft": (d["draft_date"] or 0) > it["date"]}


class SlackState:
    """last_read per conversation and per thread (one conversations.info / conversations.replies call each per tick)
    and the owner's later posts."""

    def __init__(self, rows):
        self.rows, self.info, self.sf = rows, {}, None

    def last_read(self, team, ch):
        if (team, ch) not in self.info:
            self.sf = self.sf or slack_module()
            try:
                self.info[(team, ch)] = float(self.sf.call(slack_token(team), "conversations.info", channel=ch)
                                              ["channel"].get("last_read") or 0)
            except Exception as e:
                log(f"slack last_read {team}:{ch}: {e}")
                self.info[(team, ch)] = None
        return self.info[(team, ch)]

    def thread_read(self, team, ch, thread):
        """The thread's own read point: the parent message of conversations.replies carries `last_read` for threads the
        owner follows (a thread the owner does not follow has none, so its replies stay unread)."""
        if (team, ch, thread) not in self.info:
            self.sf = self.sf or slack_module()
            try:
                parent = self.sf.call(slack_token(team), "conversations.replies", channel=ch, ts=thread,
                                      limit=1)["messages"][0]
                self.info[(team, ch, thread)] = float(parent.get("last_read") or 0)
            except Exception as e:
                log(f"slack thread last_read {team}:{ch}:{thread}: {e}")
                self.info[(team, ch, thread)] = None
        return self.info[(team, ch, thread)]

    def __call__(self, it):
        team, ch = it["chat_id"].split(":", 1)
        ts = float(it["msg_id"])
        thread = it["thread_ts"]
        # an answer is a later owner post in the same thread, or for a top-level message, top-level or in its own thread
        where = {thread} if thread else {None, it["msg_id"]}
        replied = any(r["mine"] and r["team"] == team and r["ch"] == ch and float(r["ts"]) > ts
                      and r["thread_ts"] in where for r in self.rows)
        if thread is None or thread == it["msg_id"]:
            read_at = self.last_read(team, ch)
        else:
            read_at = self.thread_read(team, ch, thread)
        read = replied or (None if read_at is None else read_at >= ts)
        return {"read": read, "replied": replied, "draft": False}


def state_of(c, it, slack):
    return tg_state(c, it) if it["src"] == "tg" else slack(it)


def setstatus(c, it, status, now):
    c.execute("update triage_inbox set status=?,updated=? where src=? and chat_id=? and msg_id=?",
              (status, now, it["src"], it["chat_id"], it["msg_id"]))


def item_out(it, st):
    return {"key": f"{it['src']}|{it['chat_id']}|{it['msg_id']}", "src": it["src"], "lane": it["lane"],
            "kind": it["kind"], "chat": it["chat_title"], "from": it["sender"],
            "at_kst": dt.datetime.fromtimestamp(it["date"], KST).strftime("%m/%d %H:%M"),
            "text": (it["text"] or "")[:1500], "link": it["link"], "read": st["read"]}


def post(mode, items):
    """Wake the inbox-triage monitor (Investigate presses only)."""
    body = json.dumps({"kind": "inbox_triage", "mode": mode, "count": len(items), "items": items},
                      ensure_ascii=False).encode()
    req = urllib.request.Request(HOOK, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + KEY.read_text().strip()})
    with urllib.request.urlopen(req, timeout=15) as r:
        if r.status // 100 != 2:
            raise RuntimeError(f"webhook answered {r.status}")


# ---------- cards ----------

def bot(method, body):
    req = urllib.request.Request(f"https://api.telegram.org/bot{BOT_TOKEN.read_text().strip()}/{method}",
                                 data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        res = json.loads(e.read() or b"{}")
    if not res.get("ok"):
        raise RuntimeError(f"{method}: {res.get('description')}")
    return res["result"]


def can_read(src, it):
    """Sources with a read API: Telegram (collector), Slack top-level messages and DMs, Gmail."""
    if src == "tg" or src == "gmail":
        return True
    if src == "slack":
        return not it["thread_ts"] or it["thread_ts"] == it["msg_id"]
    return False


def esc(s):
    return html.escape(s or "", quote=False)


def card_text(it, mode):
    head = {"suggest": "Inbox", "company": "Inbox · company"}[mode]
    when = dt.datetime.fromtimestamp(it["date"], KST).strftime("%m/%d %H:%M")
    body = " ".join((it["text"] or "").split())
    body = body[:600] + ("…" if len(body) > 600 else "")
    link = f'\n  · <a href="{html.escape(it["link"], quote=True)}">원문</a>' if it["link"] else ""
    detail = f"<blockquote expandable>{esc(body)}</blockquote>" if body else "  · 내용 없음"
    return (f"<b>[{head}] {esc(it['chat_title'])} · {esc(it['sender'])} · {when}</b>"
            f"\n\n<b>내용</b>\n{detail}{link}")


def keyboard(card_id, readable):
    row = [{"text": "Investigate", "callback_data": f"t:{card_id}:inv"},
           {"text": "Ignore", "callback_data": f"t:{card_id}:ign"}]
    if readable:
        row.append({"text": "Read", "callback_data": f"t:{card_id}:read"})
    return {"inline_keyboard": [row]}


def send_card(c, src, chat_id, msg_id, mode, text, readable, silent, now):
    """Record the card first so the button carries its id; a failed send drops the row and raises."""
    with c:
        cid = c.execute("insert into triage_cards(src,chat_id,msg_id,mode,text,created,updated) values(?,?,?,?,?,?,?)",
                        (src, chat_id, msg_id, mode, text, now, now)).lastrowid
    try:
        res = bot("sendMessage", {"chat_id": OWNER_CHAT_ID, "text": text, "parse_mode": "HTML",
                                  "link_preview_options": {"is_disabled": True}, "disable_notification": silent,
                                  "reply_markup": keyboard(cid, readable)})
    except Exception:
        with c:
            c.execute("delete from triage_cards where id=?", (cid,))
        raise
    with c:
        c.execute("update triage_cards set message_id=? where id=?", (res["message_id"], cid))
    return cid


def close_card(c, card, action, label, now):
    """Mark the card handled and replace its buttons with the outcome (the text stays)."""
    with c:
        c.execute("update triage_cards set status='closed',action=?,updated=? where id=?", (action, now, card["id"]))
    if card["message_id"]:
        try:
            bot("editMessageText", {"chat_id": OWNER_CHAT_ID, "message_id": card["message_id"], "parse_mode": "HTML",
                                    "text": f"{card['text']}\n\n<b>처리 결과</b>\n  · {esc(label)}",
                                    "link_preview_options": {"is_disabled": True}})
        except Exception as e:
            log(f"card {card['id']} edit: {e!r}")


def decide(c, now, slack):
    groups = {}
    opened = {}
    items = c.execute("select * from triage_inbox where status in ('new','seen','suggested') "
                      "order by date, cast(msg_id as real)").fetchall()
    for it in items:
        if it["status"] == "seen" or now - it["date"] > EXPIRE_S:
            setstatus(c, it, "done", now)
            continue
        if it["status"] == "new" and not asks(it):
            setstatus(c, it, "skipped", now)
            continue
        timestamp = float(it["msg_id"]) if it["src"] == "slack" else it["date"]
        if now - timestamp < WAIT_S:
            continue
        st = state_of(c, it, slack)
        key = (it["src"], it["chat_id"], it["thread_ts"])
        if st["replied"] or st["read"]:
            setstatus(c, it, "done", now)
        elif it["status"] == "suggested":
            opened[key] = it
        elif st["read"] is not None and not st["draft"]:
            groups.setdefault(key, []).append(it)
    return [(batch, opened.get(key)) for key, batch in groups.items()][:MAX_ITEMS]


def notify(c, batch, previous, now):
    it = batch[-1]
    mode = "suggest" if any(row["lane"] == "me" for row in batch) else "company"
    card = None
    if previous:
        card = c.execute("select * from triage_cards where src=? and chat_id=? and msg_id=? and status='open'",
                         (previous["src"], previous["chat_id"], previous["msg_id"])).fetchone()
    readable = can_read(it["src"], it)
    if card or len(batch) > 1:
        # Keep the original request visible without growing past the Telegram limit.
        parts = [(row["sender"] or "") + ": " + (row["text"] or "") for row in batch]
        if card:
            parts.insert(0, (previous["sender"] or "") + ": " + (previous["text"] or ""))
        it = dict(it, text=" / ".join(part[:180] for part in parts[-3:]))
    text = card_text(it, mode)
    if card:
        bot("editMessageText", {"chat_id": OWNER_CHAT_ID, "message_id": card["message_id"], "text": text,
            "parse_mode": "HTML", "link_preview_options": {"is_disabled": True},
            "reply_markup": keyboard(card["id"], readable)})
    else:
        send_card(c, it["src"], it["chat_id"], it["msg_id"], mode, text, readable, mode == "company", now)
    with c:
        if card:
            c.execute("update triage_cards set msg_id=?,text=?,updated=? where id=?", (it["msg_id"], text, now, card["id"]))
            setstatus(c, previous, "done", now)
        for row in batch[:-1]:
            setstatus(c, row, "done", now)
        setstatus(c, it, "suggested", now)


def close_stale_cards(c, now):
    """A card whose item was answered or read elsewhere (or expired) loses its buttons."""
    for card in c.execute("select * from triage_cards where status='open' and src in ('tg','slack')").fetchall():
        it = c.execute("select status from triage_inbox where src=? and chat_id=? and msg_id=?",
                       (card["src"], card["chat_id"], card["msg_id"])).fetchone()
        if not it or it["status"] in ("done", "skipped"):
            close_card(c, card, "elsewhere", "읽음·답함 (다른 곳에서)", now)
    for card in c.execute("select * from triage_cards where status='open' and created<?", (now - EXPIRE_S,)).fetchall():
        close_card(c, card, "expired", "만료", now)


def tick():
    now = int(time.time())
    c = db()
    with c:
        added, rows = ingest_slack(c, now)
        added += ingest_tg(c, now)
    slack = SlackState(rows)
    with c:
        due = decide(c, now, slack)
    sent = []
    for batch, previous in due:
        try:
            notify(c, batch, previous, now)
            sent.append("card")
        except Exception as e:
            log(f"card {batch[-1]['src']}: {type(e).__name__}")
    close_stale_cards(c, now)
    if added or sent:
        log(f"new+{added} " + " ".join(sent))


# ---------- mail ----------

def mail_row(src, mid):
    key = "id"
    for f in sorted(MAIL[src].glob("*.jsonl"), reverse=True)[:7]:
        for line in f.open(encoding="utf-8"):
            r = json.loads(line)
            if r.get(key) == mid:
                return r
    return None


def mail_card(src, mid, summary):
    if src not in MAIL:
        sys.exit("source must be gmail")
    r = mail_row(src, mid)
    if not r:
        sys.exit(f"{src} {mid}: not in data/{MAIL[src].name}/ of the last 7 days")
    c, now = db(), int(time.time())
    if c.execute("select 1 from triage_cards where src=? and msg_id=?", (src, mid)).fetchone():
        print(f"card already sent for {src} {mid}")
        return
    head = "Mail·personal"
    link = f'\n  · <a href="https://mail.google.com/mail/u/0/#all/{html.escape(mid, quote=True)}">원문</a>' 
    detail = f"<blockquote expandable>{esc(summary[:700])}</blockquote>" if summary else "  · 요약 없음"
    text = (f"<b>[{head}] {esc(r['from'][:80])} · {esc(r['date'][5:16].replace('T', ' '))}</b>\n"
            f"\n<b>메일</b>\n  · {esc(r['subject'][:200])}\n"
            f"{detail}{link}")
    cid = send_card(c, src, USER_MAIL[src], mid, "mail", text, True, False, now)
    print(f"card {cid} sent")


USER_MAIL = {"gmail": PROFILE["google_login_hint"]}


# ---------- presses ----------

def mark_read(c, card):
    src = card["src"]
    if src == "tg":
        rid = c.execute("insert into tg_requests(type,params) values('mark_read',?)",
                        (json.dumps({"chats": [{"peer": card["chat_id"], "max_id": int(card["msg_id"])}]}),)).lastrowid
        c.commit()
        end = time.time() + 120
        while time.time() < end:
            time.sleep(2)
            status, result = c.execute("select status,result from tg_requests where id=?", (rid,)).fetchone()
            if status == "done":
                if not json.loads(result)["marked"]:
                    raise RuntimeError("chat not found by the collector")
                return
            if status == "error":
                raise RuntimeError(result)
        raise RuntimeError("collector did not serve mark_read in 120s")
    if src == "slack":
        team, ch = card["chat_id"].split(":", 1)
        slack_module().mark(slack_token(team), ch, card["msg_id"])
        return
    if src == "gmail":
        gmail_module().mark_read(card["msg_id"])
        return
    raise RuntimeError(f"{src} has no read state")


def gmail_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gmail", WS / "ops/gmail.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def press(card_id, action):
    """Apply one owner press. Prints the short answer shown on the button (answerCallbackQuery)."""
    c, now = db(), int(time.time())
    card = c.execute("select * from triage_cards where id=?", (int(card_id),)).fetchone()
    if not card:
        print("Unknown card")
        return
    if card["status"] != "open":
        print("Already handled")
        return
    item = c.execute("select * from triage_inbox where src=? and chat_id=? and msg_id=?",
                     (card["src"], card["chat_id"], card["msg_id"])).fetchone()
    if action == "ign":
        if item:
            with c:
                setstatus(c, item, "ignored", now)
        close_card(c, card, "ignore", "무시함", now)
        print("Ignored")
    elif action == "read":
        try:
            mark_read(c, card)
        except Exception as e:
            log(f"press {card_id} read: {e!r}")
            print(f"Read failed: {str(e)[:120]}")
            return
        if item:
            with c:
                setstatus(c, item, "done", now)
        close_card(c, card, "read", "읽음 처리함", now)
        print("Marked read")
    elif action == "inv":
        if item:
            payload = item_out(item, {"read": False})
        else:
            payload = {"key": f"{card['src']}|{card['msg_id']}", "src": card["src"], "chat": card["chat_id"],
                       "text": re.sub(r"<[^>]+>", "", card["text"])}
        post("investigate", [payload])
        close_card(c, card, "investigate", "조사 중: 결과는 ops DM", now)
        print("Investigating")
    else:
        print("Unknown action")



# ---------- context for the monitor ----------

def keyword_repos():
    """Keyword -> Mac folder table of ops/dispatch.md (the same table dispatch uses to pick a repository)."""
    out = []
    for line in DISPATCH.read_text().splitlines():
        m = re.match(r"\|\s*([^|]+?)\s*\|\s*(~/[^|\s]+)\s*\|", line)
        if m:
            out.append(([k.strip().lower() for k in m.group(1).split(",") if k.strip()], m.group(2)))
    return out


def repo_hints(text):
    low = (text or "").lower()
    return sorted({folder for keys, folder in keyword_repos() if any(k in low for k in keys)})


def tg_around(c, chat, msg_id, before=15, after=5):
    rid = c.execute("insert into tg_requests(type,params) values('around',?)",
                    (json.dumps({"chat": chat, "id": int(msg_id), "before": before, "after": after}),)).lastrowid
    c.commit()
    end = time.time() + 120
    while time.time() < end:
        time.sleep(3)
        status, result = c.execute("select status,result from tg_requests where id=?", (rid,)).fetchone()
        if status == "done":
            return json.loads(result)["messages"]
        if status == "error":
            return [{"error": result}]
    return [{"error": "collector did not serve the request in 120s"}]


def slack_around(it):
    team, ch = it["chat_id"].split(":", 1)
    sf, tok = slack_module(), slack_token(team)
    if it["thread_ts"]:
        ms = sf.call(tok, "conversations.replies", channel=ch, ts=it["thread_ts"], limit=30)["messages"]
    else:
        ms = sf.call(tok, "conversations.history", channel=ch, latest=it["msg_id"], inclusive="true", limit=15)["messages"]
        ms += sf.call(tok, "conversations.history", channel=ch, oldest=it["msg_id"], limit=5)["messages"]
    seen, out = set(), []
    for m in sorted(ms, key=lambda m: float(m["ts"])):
        if m["ts"] not in seen:
            seen.add(m["ts"])
            out.append({"ts": m["ts"], "user": m.get("user") or m.get("username"), "text": m.get("text") or ""})
    return out


def context(keys):
    c = db()
    rows = SlackState(slack_rows(time.time() - EXPIRE_S))
    out = []
    for key in keys:
        src, chat, msg = key.split("|", 2)
        it = c.execute("select * from triage_inbox where src=? and chat_id=? and msg_id=?", (src, chat, msg)).fetchone()
        if not it:
            out.append({"key": key, "error": "unknown item"})
            continue
        st = state_of(c, it, rows)
        try:
            thread = tg_around(c, chat, msg) if src == "tg" else slack_around(it)
        except Exception as e:
            thread = [{"error": repr(e)}]
        text = " ".join([it["text"] or "", it["chat_title"] or ""] + [m.get("text") or "" for m in thread])
        out.append({**item_out(it, st), "status": it["status"], "state": st, "thread": thread,
                    "repos": repo_hints(text)})
    print(json.dumps(out, ensure_ascii=False, indent=1))


def search(terms):
    """Ask the Mac (mac/gjc-search/serve.py) to search its raw GJC sessions now; it polls the relay every 25 s."""
    alive = SEARCH / "alive"
    if not alive.exists() or time.time() - alive.stat().st_mtime > SEARCH_ALIVE_S:
        sys.exit("Mac offline (session search not polling); searched nothing")
    rid = uuid.uuid4().hex
    (SEARCH / "req").mkdir(parents=True, exist_ok=True)
    tmp = SEARCH / "req" / f".{rid}"
    tmp.write_text(json.dumps({"id": rid, "terms": terms}, ensure_ascii=False))
    tmp.rename(SEARCH / "req" / rid)
    res = SEARCH / "res" / f"{rid}.json"
    end = time.time() + SEARCH_WAIT_S
    while time.time() < end:
        if res.exists():
            out = json.loads(res.read_text())
            res.unlink()
            print(json.dumps(out, ensure_ascii=False, indent=1))
            return
        time.sleep(1)
    (SEARCH / "req" / rid).unlink(missing_ok=True)
    sys.exit(f"Mac did not answer in {SEARCH_WAIT_S}s; searched nothing")


def status():
    c = db()
    for r in c.execute("select src,lane,status,count(*) n from triage_inbox group by 1,2,3 order by 1,2,3"):
        print(f"{r['src']} {r['lane']} {r['status']} {r['n']}")


if __name__ == "__main__":
    a = sys.argv[1:]
    try:
        if a == ["tick"]:
            tick()
        elif a[:1] == ["context"] and len(a) > 1:
            context(a[1:])
        elif a[:1] == ["search"] and len(a) > 1:
            search(a[1:])
        elif a[:1] == ["mail-card"] and len(a) == 4:
            mail_card(a[1], a[2], a[3])
        elif a[:1] == ["press"] and len(a) == 3:
            press(a[1], a[2])
        elif a == ["status"]:
            status()
        else:
            sys.exit(__doc__)
    except Exception as e:
        if a == ["tick"]:
            log(f"error: {e!r}")
        raise
