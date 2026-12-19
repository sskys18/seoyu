#!/usr/bin/env python3
"""gmail.py: Gmail for the owner's personal Google account.

Scope gmail.modify (owner 2026-12-03): the only write is mark_read (remove UNREAD) for an inbox card's Read button;
nothing here sends, deletes or labels mail otherwise. OAuth client: the existing Google Cloud
project yt-sub-sync-513003 Desktop client (1Password Personal/yt-sub-sync-cli), Gmail API enabled 2026-10-28.
Token: ~/.gajaeway/secrets/gmail.json {client_id, client_secret, refresh_token} (mode 600), separate from YouTube.

  gmail.py auth-url                  print the consent URL (redirect to a closed loopback port; copy the final URL)
  gmail.py auth-code <redirect-url>  exchange the code from that URL and write the token file
  gmail.py watch                     (re)start Gmail push to Pub/Sub topic gmail-inbox (expires after 7 days; daily timer)
  gmail.py pull                      long-running: wait on subscription gmail-inbox-oci and, for each Gmail push, fire
                                     the gmail-push webhook monitor (which runs `fetch`) only when unseen inbox mail exists; acks only after a 202
  gmail.py fetch                     store inbox mail not yet stored into data/gmail/<KST date>.jsonl, and print one
                                     summary line (`- MM-DD HH:MM <id> from | subject`) per mail not yet marked done,
                                     including mail an interrupted turn stored but never classified
                                     (Promotions/Social/Forums skipped; Updates kept: receipts, bookings, security)
  gmail.py done <id>...              mark mail classified; only then does fetch stop listing it and pull stop waking for it
"""
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

HOME = os.path.expanduser("~/.gajaeway")
SECRET = f"{HOME}/secrets/gmail.json"
DATA = f"{HOME}/workspace/data/gmail"
SEEN = f"{DATA}/.seen"  # classified (done)
STORED = f"{DATA}/.stored"  # in a jsonl, not yet done
REDIRECT = "http://127.0.0.1:53682"
SCOPE = "https://www.googleapis.com/auth/gmail.modify https://www.googleapis.com/auth/pubsub"
PROJECT = "yt-sub-sync-513003"
TOPIC = f"projects/{PROJECT}/topics/gmail-inbox"
SUB = f"https://pubsub.googleapis.com/v1/projects/{PROJECT}/subscriptions/gmail-inbox-oci"
HOOK = "http://127.0.0.1:8791/hook/{route}"
HOOK_ROUTE = f"{HOME}/workspace/data/gmail/.push-route"
HOOK_TOKEN = f"{HOME}/secrets/gmail-push-webhook.token"
KST = timezone(timedelta(hours=9))
GOOGLE_LOGIN_HINT = json.load(open(os.environ["SEOYU_PROFILE"]))["google_login_hint"]
os.umask(0o077)


def post(url, fields):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode())
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"{url}: HTTP {e.code} {e.read()[:300].decode(errors='replace')}")


def api(token, path, **params):
    url = f"https://gmail.googleapis.com/gmail/v1/users/me/{path}?{urllib.parse.urlencode(params, doseq=True)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"gmail {path}: HTTP {e.code} {e.read()[:300].decode(errors='replace')}")


def access_token():
    s = json.load(open(SECRET))
    return post("https://oauth2.googleapis.com/token", {"client_id": s["client_id"], "client_secret": s["client_secret"],
                "refresh_token": s["refresh_token"], "grant_type": "refresh_token"})["access_token"]


def call(url, token, body, timeout=30):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def mark_read(mid):
    """The one write: remove UNREAD from one message (inbox card Read button, owner 2026-12-03)."""
    try:
        call(f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{mid}/modify", access_token(),
             {"removeLabelIds": ["UNREAD"]})
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"gmail modify: HTTP {e.code} {e.read()[:200].decode(errors='replace')}")


QUERY = "in:inbox -category:promotions -category:social -category:forums newer_than:2d"


def inbox_ids(token):
    ids, page = [], None
    while True:
        r = api(token, "messages", q=QUERY, maxResults=100, **({"pageToken": page} if page else {}))
        ids += [m["id"] for m in r.get("messages", [])]
        page = r.get("nextPageToken")
        if not page:
            return ids


def ids_in(path):
    return set(open(path).read().split()) if os.path.exists(path) else set()


def write_ids(path, ids):
    with open(path + ".tmp", "w") as f:
        f.write("\n".join(sorted(ids)))
    os.replace(path + ".tmp", path)


def unseen(token):
    """Inbox mail not yet marked done (stored or not: a turn cut off by a gateway restart left it unclassified). A Gmail push fires on any mailbox change (read, label, archive), so the
    monitor is woken only when this is non-empty (12-03: 52 wakes for 26 new mails, most ending [SILENT])."""
    seen = ids_in(SEEN)
    return [i for i in inbox_ids(token) if i not in seen]


def pull_batch(token):
    import time
    got = call(f"{SUB}:pull", token, {"maxMessages": 100}, timeout=90).get("receivedMessages", [])
    if got and len(got) < 100:
        # Extend before coalescing so the first notification cannot expire mid-batch.
        call(f"{SUB}:modifyAckDeadline", token,
             {"ackIds": [m["ackId"] for m in got], "ackDeadlineSeconds": 180})
        time.sleep(20)
        got.extend(call(f"{SUB}:pull", token, {"maxMessages": 100 - len(got),
                                              "returnImmediately": True}, timeout=15).get("receivedMessages", []))
    return got


def pull():
    import time
    route = open(HOOK_ROUTE).read().strip()
    hook_token = open(HOOK_TOKEN).read().strip()
    token, born = access_token(), time.time()
    while True:
        if time.time() - born > 3000:  # access tokens last 1 h
            token, born = access_token(), time.time()
        try:
            got = pull_batch(token)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                token, born = access_token(), time.time()
                continue
            raise
        except (TimeoutError, urllib.error.URLError):
            continue  # an idle long poll ends without messages
        if not got:
            continue
        if not unseen(token):
            call(f"{SUB}:acknowledge", token, {"ackIds": [m["ackId"] for m in got]})
            continue
        hist = [json.loads(base64.b64decode(m["message"]["data"])).get("historyId") for m in got]
        req = urllib.request.Request(HOOK.format(route=route), method="POST",
                                     data=json.dumps({"historyIds": hist}).encode(),
                                     headers={"Authorization": f"Bearer {hook_token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            if r.status != 202:
                raise SystemExit(f"gmail-push webhook returned HTTP {r.status}")
        call(f"{SUB}:acknowledge", token, {"ackIds": [m["ackId"] for m in got]})
        print(f"{datetime.now(KST):%F %T} push {len(got)} -> webhook", flush=True)


def stored_rows(ids):
    """Stored records for ids, oldest first (one per id)."""
    rows = {}
    for f in sorted(os.listdir(DATA)):
        if f.endswith(".jsonl"):
            for line in open(f"{DATA}/{f}"):
                r = json.loads(line)
                if r["id"] in ids:
                    rows[r["id"]] = r
    return sorted(rows.values(), key=lambda r: r["date"])


def body_text(payload):
    def walk(p, mime):
        if p.get("mimeType") == mime and p.get("body", {}).get("data"):
            return base64.urlsafe_b64decode(p["body"]["data"]).decode(errors="replace")
        for c in p.get("parts", []) or []:
            t = walk(c, mime)
            if t:
                return t
        return ""
    text = walk(payload, "text/plain")
    if not text:  # HTML-only mail (bookings, receipts): strip tags
        import html
        import re
        raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", walk(payload, "text/html"))
        text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    return " ".join(text.split())


def client():
    """client id/secret: the .client file of a first install, else the current token file (re-consent)."""
    c = json.load(open(SECRET + ".client" if os.path.exists(SECRET + ".client") else SECRET))
    return {"client_id": c["client_id"], "client_secret": c["client_secret"]}


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "auth-url":
        c = client()
        print("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
            "client_id": c["client_id"], "redirect_uri": REDIRECT, "response_type": "code", "access_type": "offline",
            "prompt": "consent", "scope": SCOPE, "login_hint": GOOGLE_LOGIN_HINT}))
    elif cmd == "auth-code" and len(sys.argv) == 3:
        c = client()
        code = urllib.parse.parse_qs(urllib.parse.urlparse(sys.argv[2]).query)["code"][0]
        j = post("https://oauth2.googleapis.com/token", {"code": code, "client_id": c["client_id"],
                 "client_secret": c["client_secret"], "redirect_uri": REDIRECT, "grant_type": "authorization_code"})
        if "refresh_token" not in j:
            sys.exit(f"token exchange: no refresh_token ({j.get('error')})")
        json.dump({**c, "refresh_token": j["refresh_token"]}, open(SECRET, "w"))
        if os.path.exists(SECRET + ".client"):
            os.remove(SECRET + ".client")
        print("wrote", SECRET)
    elif cmd == "watch":
        r = call("https://gmail.googleapis.com/gmail/v1/users/me/watch", access_token(),
                 {"topicName": TOPIC, "labelIds": ["INBOX"], "labelFilterBehavior": "INCLUDE"})
        print("watch until", datetime.fromtimestamp(int(r["expiration"]) / 1000, KST).isoformat(timespec="minutes"))
    elif cmd == "pull":
        pull()
    elif cmd == "fetch":
        token = access_token()
        os.makedirs(DATA, exist_ok=True)
        first = not os.path.exists(SEEN)
        stored = ids_in(STORED)
        pending = unseen(token)
        fresh = [i for i in pending if i not in stored]
        with open(f"{DATA}/{datetime.now(KST):%Y%m%d}.jsonl", "a") as out:
            for mid in reversed(fresh):
                m = api(token, f"messages/{mid}", format="full")
                h = {x["name"].lower(): x["value"] for x in m["payload"].get("headers", [])}
                rec = {"id": mid, "thread": m["threadId"],
                       "date": datetime.fromtimestamp(int(m["internalDate"]) / 1000, KST).isoformat(timespec="minutes"),
                       "from": h.get("from", ""), "to": h.get("to", ""), "subject": h.get("subject", ""),
                       "labels": m.get("labelIds", []), "body": body_text(m["payload"])[:6000] or m.get("snippet", "")}
                out.write(json.dumps(rec, ensure_ascii=False) + "\n")
                out.flush()
                stored.add(mid)
                write_ids(STORED, stored)
        if first:
            write_ids(SEEN, set())
        rows = stored_rows(set(pending))
        print(f"new {len(rows)}" + (" (first run: last 2 days)" if first else ""))
        for r in rows:
            print(f"- {r['date'][5:16]} {r['id']} {r['from'][:60]} | {r['subject'][:120]}")
    elif cmd == "done" and len(sys.argv) > 2:
        ids = set(sys.argv[2:])
        write_ids(SEEN, ids_in(SEEN) | ids)
        write_ids(STORED, ids_in(STORED) - ids)
        print(f"done {len(ids)}")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
