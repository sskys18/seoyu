import importlib.util
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "oci-gajaeway" / "ops" / "inbox-triage.py"
NOW = 1_800_000_000

SCHEMA = """
create table tg_incoming(chat_id text,msg_id integer,date integer,mentioned integer,private integer,bot integer,
  company integer,chat_title text,sender text,sender_id text,text text,reply_to integer,link text,created integer,
  primary key(chat_id,msg_id));
create table tg_dialogs(peer text primary key,title text,is_user integer,muted integer,read_in integer,unread integer,
  draft_date integer,top_id integer,last_out integer,seen_id integer,updated integer);
create table tg_requests(id integer primary key autoincrement,type text,params text,status text default 'pending',
  result text,created integer,done integer,not_before integer default 0);
"""


@pytest.fixture
def tri(tmp_path, monkeypatch):
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({
        "owner_chat_id": "1000000001",
        "google_login_hint": "owner@example.com",
        "slack_teams": {"TEXAMPLE1": "ExampleCorp", "TEXAMPLE2": "example-org"},
        "oci_dashboard_url": "https://oci.example:9443",
        "usage_dashboard_url": "https://oci.example/usage/",
        "sessions_base_url": "https://sessions.example",
        "mac_home": "/Users/owner",
        "mac_host": "mac.example",
        "spread_chat_id": -1000000000101,
        "seoyu_root": str(tmp_path / "checkout"),
        "repo_roots": [str(tmp_path / "checkout")],
    }))
    monkeypatch.setenv("SEOYU_PROFILE", str(profile))
    spec = importlib.util.spec_from_file_location("inbox_triage", SRC)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.DB = str(tmp_path / "tg.db")
    m.SLACK = tmp_path / "slack"
    m.SLACK.mkdir()
    m.LOG = tmp_path / "triage.log"
    sqlite3.connect(m.DB).executescript(SCHEMA)
    m.cards, m.hooks, m.calls = [], [], []
    m.post = lambda mode, items: m.hooks.append((mode, [i["key"] for i in items]))

    def bot(method, body):
        m.calls.append((method, body))
        if method == "sendMessage":
            row = body["reply_markup"]["inline_keyboard"][0]
            cid = row[0]["callback_data"].split(":")[1]
            src, chat, msg, mode = sqlite3.connect(m.DB).execute(
                "select src,chat_id,msg_id,mode from triage_cards where id=?", (cid,)).fetchone()
            m.cards.append((mode, f"{src}|{chat}|{msg}", [b["text"] for b in row], body["disable_notification"]))
            return {"message_id": 1000 + len(m.calls)}
        return True
    m.bot = bot
    # m.time is the shared stdlib module: set the clock through monkeypatch so it is restored after each test
    m.at = lambda t: monkeypatch.setattr(m.time, "time", lambda: t)
    m.at(NOW)
    return m


def tg_item(m, msg, lane="me", age=600, chat="-1001", text="hi?", **flags):
    f = {"mentioned": int(lane == "me"), "private": 0, "bot": 0, "company": int(lane == "company"), **flags}
    c = sqlite3.connect(m.DB)
    c.execute("insert into tg_incoming(chat_id,msg_id,date,mentioned,private,bot,company,chat_title,sender,text) "
              "values(?,?,?,?,?,?,?,?,?,?)", (chat, msg, NOW - age, f["mentioned"], f["private"], f["bot"], f["company"],
                                              "room", "kim", text))
    c.commit()


def dialog(m, chat="-1001", read_in=0, last_out=0, draft_date=None):
    c = sqlite3.connect(m.DB)
    c.execute("insert or replace into tg_dialogs(peer,read_in,last_out,draft_date) values(?,?,?,?)",
              (chat, read_in, last_out, draft_date))
    c.commit()


def statuses(m):
    return {r[0]: r[1] for r in sqlite3.connect(m.DB).execute("select msg_id,status from triage_inbox")}


def test_tg_lanes_from_raw_flags(tri):
    tg_item(tri, 1, lane="x", mentioned=1)
    tg_item(tri, 2, lane="x", private=1, chat="55")
    tg_item(tri, 3, lane="x", company=1, mentioned=1)
    tg_item(tri, 4, lane="x", private=1, bot=1, chat="56")
    tg_item(tri, 5, lane="x", company=1)
    tg_item(tri, 6, lane="x")
    tri.tick()
    got = {r[0]: (r[1], r[2]) for r in sqlite3.connect(tri.DB).execute("select msg_id,lane,kind from triage_inbox")}
    assert got == {"1": ("me", "mention"), "2": ("me", "dm"), "3": ("me", "mention"), "5": ("company", "chat")}
    tri.tick()  # the rowid cursor does not reread rows
    assert len(got) == sqlite3.connect(tri.DB).execute("select count(*) from triage_inbox").fetchone()[0]


def sent(m):
    return [(mode, key) for mode, key, _, _ in m.cards]


def test_unread_mention_waits_five_minutes(tri):
    tg_item(tri, 10, age=299)
    dialog(tri, read_in=9)
    tri.tick()
    assert not tri.cards
    tri.at(NOW + 1)
    tri.tick()
    tri.tick()
    assert tri.cards == [("suggest", "tg|-1001|10", ["Investigate", "Ignore", "Read"], False)]
    assert statuses(tri) == {"10": "suggested"}


def test_card_layout_escapes_body_and_preserves_first_line_and_keyboard(tri):
    item = {"chat_title": "방 <1>", "sender": "A & B", "date": NOW,
            "text": "긴 <내용> & 질문?", "link": 'https://example.test/?q="x"&a=1'}
    text = tri.card_text(item, "suggest")
    assert text.splitlines()[0] == "<b>[Inbox] 방 &lt;1&gt; · A &amp; B · 01/15 17:00</b>"
    assert "\n\n<b>내용</b>\n<blockquote expandable>긴 &lt;내용&gt; &amp; 질문?</blockquote>" in text
    assert 'href="https://example.test/?q=&quot;x&quot;&amp;a=1"' in text
    assert tri.keyboard(7, True)["inline_keyboard"][0][0]["callback_data"] == "t:7:inv"
    item.update(text="", link="")
    assert tri.card_text(item, "company").endswith("<b>내용</b>\n  · 내용 없음")


def test_read_mention_is_never_reminded(tri):
    tg_item(tri, 10, age=600)
    dialog(tri, read_in=10)
    tri.tick()
    assert tri.cards == [] and statuses(tri) == {"10": "done"}
    tri.at(NOW + 7200)
    tri.tick()
    assert not tri.cards and statuses(tri) == {"10": "done"}


def test_open_draft_holds_the_card(tri):
    tg_item(tri, 10, age=3 * 3600)
    dialog(tri, read_in=9, draft_date=NOW - 60)
    tri.tick()
    tri.tick()
    assert tri.cards == [] and statuses(tri) == {"10": "new"}


def test_reply_closes_item(tri):
    tg_item(tri, 10)
    dialog(tri, read_in=9, last_out=NOW - 1)
    tri.tick()
    assert tri.cards == [] and statuses(tri) == {"10": "done"}


def test_company_card_is_silent_and_only_for_asks(tri):
    tg_item(tri, 1, lane="company", age=300, text="점심 뭐 먹지")
    tg_item(tri, 2, lane="company", age=300, text="paychain 배포 상태 공유")
    tg_item(tri, 3, lane="company", age=300, text="이거 확인 부탁드립니다")
    dialog(tri)
    tri.tick()
    assert [(m, k, s) for m, k, _, s in tri.cards] == [("company", "tg|-1001|3", True)]
    assert statuses(tri) == {"1": "skipped", "2": "skipped", "3": "suggested"}


def test_failed_send_keeps_item_for_retry(tri):
    tg_item(tri, 10)
    dialog(tri)

    def boom(method, body):
        raise RuntimeError("down")
    tri.bot = boom
    tri.tick()
    assert statuses(tri) == {"10": "new"}
    assert sqlite3.connect(tri.DB).execute("select count(*) from triage_cards").fetchone()[0] == 0


def test_old_items_expire_without_send(tri):
    tg_item(tri, 10, age=tri.EXPIRE_S + 1)
    tri.tick()
    assert tri.cards == [] and statuses(tri) == {"10": "done"}


def card_id(m):
    return sqlite3.connect(m.DB).execute("select max(id) from triage_cards").fetchone()[0]


def test_ignore_press_closes_item_and_card(tri, capsys):
    tg_item(tri, 10)
    dialog(tri)
    tri.tick()
    cid = card_id(tri)
    tri.press(cid, "ign")
    assert capsys.readouterr().out.strip() == "Ignored"
    assert statuses(tri) == {"10": "ignored"}
    edit = tri.calls[-1]
    assert edit[0] == "editMessageText" and "reply_markup" not in edit[1] and edit[1]["text"].endswith("<b>처리 결과</b>\n  · 무시함")
    tri.press(cid, "read")
    assert capsys.readouterr().out.strip() == "Already handled"
    tri.at(NOW + 7200)
    tri.tick()
    assert len(tri.cards) == 1


def test_read_press_marks_telegram_read_through_collector(tri, capsys, monkeypatch):
    tg_item(tri, 10)
    dialog(tri)
    tri.tick()
    cid = card_id(tri)
    monkeypatch.setattr(tri.time, "sleep", lambda s: None)
    real_db = tri.db

    def serving_db():
        c = real_db()
        orig = c.execute

        class C:
            def __getattr__(self, n):
                return getattr(c, n)

            def __enter__(self):
                return c.__enter__()

            def __exit__(self, *a):
                return c.__exit__(*a)

            def execute(self, sql, args=()):
                cur = orig(sql, args)
                if sql.startswith("insert into tg_requests"):
                    req = json.loads(args[0])
                    assert req == {"chats": [{"peer": "-1001", "max_id": 10}]}
                    orig("update tg_requests set status='done',result=? where id=?",
                         (json.dumps({"marked": 1, "requested": 1, "missing": []}), cur.lastrowid))
                return cur
        return C()
    tri.db = serving_db
    tri.press(cid, "read")
    assert capsys.readouterr().out.strip() == "Marked read"
    assert statuses(tri) == {"10": "done"}


def test_read_press_failure_keeps_card_open(tri, capsys):
    tri.mark_read = lambda c, card: (_ for _ in ()).throw(RuntimeError("no scope"))
    tg_item(tri, 10)
    dialog(tri)
    tri.tick()
    cid = card_id(tri)
    tri.press(cid, "read")
    assert capsys.readouterr().out.strip() == "Read failed: no scope"
    assert sqlite3.connect(tri.DB).execute("select status from triage_cards where id=?", (cid,)).fetchone()[0] == "open"


def test_investigate_press_wakes_the_monitor(tri, capsys):
    tg_item(tri, 10)
    dialog(tri)
    tri.tick()
    tri.press(card_id(tri), "inv")
    assert capsys.readouterr().out.strip() == "Investigating"
    assert tri.hooks == [("investigate", ["tg|-1001|10"])]


def test_card_closes_when_read_elsewhere(tri):
    tg_item(tri, 10)
    dialog(tri)
    tri.tick()
    dialog(tri, read_in=10)
    tri.tick()
    assert statuses(tri) == {"10": "done"}
    assert tri.calls[-1][0] == "editMessageText"
    assert "\n\n<b>처리 결과</b>\n  · " in tri.calls[-1][1]["text"]
    assert sqlite3.connect(tri.DB).execute("select action from triage_cards").fetchone()[0] == "elsewhere"


def test_gmail_card(tri, tmp_path, capsys):
    gmail = tmp_path / "gmail"
    gmail.mkdir()
    (gmail / "20270115.jsonl").write_text(json.dumps(
        {"id": "abc", "date": "2027-01-15T09:01+09:00", "from": "Kim <k@x.io>", "subject": "결제 실패 <확인>"}) + "\n")
    tri.MAIL = {"gmail": gmail}
    tri.mail_card("gmail", "abc", "카드 결제 실패, 오늘까지 수단 변경")
    tri.mail_card("gmail", "abc", "again")
    assert capsys.readouterr().out.splitlines()[-1] == "card already sent for gmail abc"
    assert [(m, k, b) for m, k, b, _ in tri.cards] == [
        ("mail", "gmail|owner@example.com|abc", ["Investigate", "Ignore", "Read"])]
    assert "결제 실패 &lt;확인&gt;" in tri.calls[0][1]["text"]
    assert "\n\n<b>메일</b>\n  · 결제 실패 &lt;확인&gt;\n<blockquote expandable>" in tri.calls[0][1]["text"]
    with pytest.raises(SystemExit):
        tri.mail_card("gmail", "missing", "x")


def slack_line(**kw):
    base = {"ws": "ExampleCorp", "where": "#dev", "who": "lee", "text": "check?", "link": "", "team": "TEXAMPLE1", "ch": "C1",
            "thread_ts": None, "dm": False, "mine": False, "to_me": False, "bot": False}
    base.update(kw)
    return base


def write_slack(m, rows):
    (m.SLACK / "20270115.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_slack_lanes_and_replied_thread(tri):
    t0 = NOW - 900
    write_slack(tri, [
        slack_line(ts=f"{t0}.1", text="hey <@U1> can you check?", to_me=True),
        slack_line(ts=f"{t0 + 1}.1", ch="D1", dm=True, where="DM"),
        slack_line(ts=f"{t0 + 2}.1", thread_ts=f"{t0 - 50}.1", mine=True),          # owner wrote in that thread
        slack_line(ts=f"{t0 + 3}.1", thread_ts=f"{t0 - 50}.1"),                     # someone answers in it
        slack_line(ts=f"{t0 + 4}.1", bot=True),
        slack_line(ts=f"{t0 + 5}.1", text="FYI"),
    ])
    tri.SlackState.last_read = lambda self, team, ch: 0.0
    tri.SlackState.thread_read = lambda self, team, ch, thread: 0.0
    tri.tick()
    lanes = {r[0]: (r[1], r[2]) for r in sqlite3.connect(tri.DB).execute("select msg_id,lane,kind from triage_inbox")}
    assert lanes == {f"{t0}.1": ("me", "mention"), f"{t0 + 1}.1": ("me", "dm"), f"{t0 + 3}.1": ("me", "thread"),
                     f"{t0 + 5}.1": ("company", "chat")}
    got = {(m, k, tuple(b)) for m, k, b, _ in tri.cards if m == "suggest"}
    assert got == {("suggest", f"slack|TEXAMPLE1:C1|{t0}.1", ("Investigate", "Ignore", "Read")),
                   ("suggest", f"slack|TEXAMPLE1:D1|{t0 + 1}.1", ("Investigate", "Ignore", "Read")),
                   ("suggest", f"slack|TEXAMPLE1:C1|{t0 + 3}.1", ("Investigate", "Ignore"))}   # thread reply: no read API


def test_slack_read_by_last_read(tri):
    t0 = NOW - 900
    write_slack(tri, [slack_line(ts=f"{t0}.1", ch="D1", dm=True)])
    tri.SlackState.last_read = lambda self, team, ch: float(t0) + 0.5
    tri.tick()
    assert tri.cards == [] and statuses(tri) == {f"{t0}.1": "done"}


def test_slack_thread_reply_read_by_thread_last_read(tri):
    t0 = NOW - 960
    write_slack(tri, [slack_line(ts=f"{t0}.1", thread_ts=f"{t0 - 50}.1", text="확인 부탁드립니다?"),
                      slack_line(ts=f"{t0 + 1}.1", thread_ts=f"{t0 - 60}.1", text="확인 부탁드립니다?")])
    tri.SlackState.last_read = lambda self, team, ch: 0.0  # the channel read point never covers thread replies
    tri.SlackState.thread_read = lambda self, team, ch, thread: float(t0) + 0.5 if thread == f"{t0 - 50}.1" else 0.0
    tri.tick()
    assert statuses(tri) == {f"{t0}.1": "done", f"{t0 + 1}.1": "suggested"}
    assert sent(tri) == [("company", f"slack|TEXAMPLE1:C1|{t0 + 1}.1")]


def test_slack_owner_reply_closes(tri):
    t0 = NOW - 900
    write_slack(tri, [slack_line(ts=f"{t0}.1", ch="D1", dm=True), slack_line(ts=f"{t0 + 5}.1", ch="D1", dm=True, mine=True)])
    tri.SlackState.last_read = lambda self, team, ch: 0.0
    tri.tick()
    assert tri.cards == [] and statuses(tri) == {f"{t0}.1": "done"}


def test_repo_hints_use_dispatch_table(tri):
    tri.DISPATCH = tri.LOG.parent / "dispatch.md"
    tri.DISPATCH.write_text("| payments | ~/Projects/sample-app |\n")
    assert "~/Projects/sample-app" in tri.repo_hints("payments deploy")
    assert tri.repo_hints("lunch?") == []



def test_search_reports_mac_offline(tri, tmp_path):
    tri.SEARCH = tmp_path / "gjc-search"
    with pytest.raises(SystemExit, match="Mac offline"):
        tri.search(["paychain"])


def test_relay_round_trip(tmp_path):
    relay = ROOT / "oci-gajaeway" / "ops" / "gjc-search-relay.sh"
    env = {"GJC_SEARCH_DIR": str(tmp_path), "PATH": "/usr/bin:/bin:/opt/homebrew/bin"}
    (tmp_path / "req").mkdir()
    rid = "a" * 32
    (tmp_path / "req" / rid).write_text(json.dumps({"id": rid, "terms": ["x"]}))
    out = subprocess.run(["bash", str(relay)], env={**env, "SSH_ORIGINAL_COMMAND": "wait"}, capture_output=True,
                         text=True, check=True).stdout
    assert json.loads(out)["id"] == rid and not (tmp_path / "req" / rid).exists() and (tmp_path / "alive").exists()
    subprocess.run(["bash", str(relay)], env={**env, "SSH_ORIGINAL_COMMAND": f"reply {rid}"}, input='{"ok":1}',
                   text=True, check=True)
    assert json.loads((tmp_path / "res" / f"{rid}.json").read_text()) == {"ok": 1}
    bad = subprocess.run(["bash", str(relay)], env={**env, "SSH_ORIGINAL_COMMAND": "reply ../x"}, capture_output=True)
    assert bad.returncode == 2
    assert subprocess.run(["bash", str(relay)], env={**env, "SSH_ORIGINAL_COMMAND": "rm -rf /"},
                          capture_output=True).returncode == 2


def test_slack_waits_from_original_timestamp_and_skips_read_errors(tri):
    ts = f"{NOW-300}.3"
    write_slack(tri, [slack_line(ts=ts, dm=True)])
    tri.SlackState.last_read = lambda *args: None
    tri.tick()
    assert not tri.cards
    tri.at(NOW+1)
    tri.tick()
    assert not tri.cards
    tri.SlackState.last_read = lambda *args: 0
    tri.tick()
    assert len(tri.cards) == 1


def test_telegram_group_and_update_one_card(tri):
    dialog(tri)
    tg_item(tri, 1, text="Are you free?")
    tg_item(tri, 2, text="Can you reply?")
    tg_item(tri, 3, age=260, text="When?")
    tg_item(tri, 4, text="Thanks")
    tri.tick()
    assert len(tri.cards) == 1 and "Are you free?" in tri.calls[0][1]["text"]
    assert statuses(tri)["4"] == "skipped"
    tri.at(NOW+40)
    tri.tick()
    assert [call[0] for call in tri.calls] == ["sendMessage", "editMessageText"]
    assert "When?" in tri.calls[-1][1]["text"]
    tri.press(card_id(tri), "ign")
    assert statuses(tri)["3"] == "ignored"
