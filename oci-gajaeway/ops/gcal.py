#!/usr/bin/env python3
"""gcal.py: read-only Google Calendar for the owner's personal Google account.

Scope calendar.readonly only: this cannot create, edit or delete events. OAuth client: the same Google Cloud project
yt-sub-sync-513003 Desktop client as gmail.py (Calendar API enabled 2026-11-15). Token:
~/.gajaeway/secrets/gcal.json {client_id, client_secret, refresh_token} (mode 600), separate from Gmail and YouTube.

  gcal.py auth-url                  print the consent URL (redirect to a closed loopback port; copy the final URL)
  gcal.py auth-code <redirect-url>  exchange the code from that URL and write the token file
  gcal.py agenda [days]             events from now through the next <days> days (default 1), every calendar the
                                    account shows, one line each: `MM/DD HH:MM-HH:MM title @location [calendar]`
  gcal.py day <YYYY-MM-DD>          all events on that KST date
  gcal.py soon <minutes>            timed events starting within the next <minutes>, for reminders
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

HOME = os.path.expanduser("~/.gajaeway")
SECRET = f"{HOME}/secrets/gcal.json"
CLIENT = f"{HOME}/secrets/gmail.json"
REDIRECT = "http://127.0.0.1:53682"
SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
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
    url = f"https://www.googleapis.com/calendar/v3/{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"calendar {path}: HTTP {e.code} {e.read()[:300].decode(errors='replace')}")


def token():
    s = json.load(open(SECRET))
    return post("https://oauth2.googleapis.com/token", {"client_id": s["client_id"], "client_secret": s["client_secret"],
                "refresh_token": s["refresh_token"], "grant_type": "refresh_token"})["access_token"]


def events(start, end):
    t = token()
    out = []
    for cal in api(t, "users/me/calendarList")["items"]:
        if cal.get("selected") is False:
            continue
        page = None
        while True:
            r = api(t, f"calendars/{urllib.parse.quote(cal['id'])}/events", singleEvents="true", orderBy="startTime",
                    timeMin=start.isoformat(), timeMax=end.isoformat(), maxResults=250, **({"pageToken": page} if page else {}))
            for e in r.get("items", []):
                if e.get("status") == "cancelled":
                    continue
                s, en = e["start"], e["end"]
                all_day = "date" in s
                st = datetime.fromisoformat(s["date"]).replace(tzinfo=KST) if all_day else datetime.fromisoformat(s["dateTime"]).astimezone(KST)
                et = datetime.fromisoformat(en["date"]).replace(tzinfo=KST) if all_day else datetime.fromisoformat(en["dateTime"]).astimezone(KST)
                out.append({"start": st, "end": et, "all_day": all_day, "title": e.get("summary", "(제목 없음)"),
                            "location": e.get("location", ""), "calendar": cal.get("summaryOverride") or cal.get("summary", "")})
            page = r.get("nextPageToken")
            if not page:
                break
    return sorted(out, key=lambda x: (x["start"], not x["all_day"]))


def line(e):
    if e["all_day"]:
        last = e["end"] - timedelta(days=1)
        when = f"{e['start']:%m/%d}" + (f"-{last:%m/%d}" if last.date() != e["start"].date() else "") + " 종일"
    else:
        when = f"{e['start']:%m/%d %H:%M}-{e['end']:%H:%M}"
    return f"{when} {e['title']}" + (f" @{e['location']}" if e["location"] else "") + f" [{e['calendar']}]"


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "auth-url":
        c = json.load(open(CLIENT))
        print("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
            "client_id": c["client_id"], "redirect_uri": REDIRECT, "response_type": "code", "access_type": "offline",
            "prompt": "consent", "scope": SCOPE, "login_hint": GOOGLE_LOGIN_HINT}))
    elif cmd == "auth-code" and len(sys.argv) == 3:
        c = json.load(open(CLIENT))
        code = urllib.parse.parse_qs(urllib.parse.urlparse(sys.argv[2]).query)["code"][0]
        j = post("https://oauth2.googleapis.com/token", {"code": code, "client_id": c["client_id"],
                 "client_secret": c["client_secret"], "redirect_uri": REDIRECT, "grant_type": "authorization_code"})
        if "refresh_token" not in j:
            sys.exit(f"token exchange: no refresh_token ({j.get('error')})")
        json.dump({"client_id": c["client_id"], "client_secret": c["client_secret"], "refresh_token": j["refresh_token"]},
                  open(SECRET, "w"))
        print("wrote", SECRET)
    elif cmd == "agenda":
        now = datetime.now(KST)
        days = int(sys.argv[2]) if len(sys.argv) > 2 else 1
        end = (now + timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
        rows = [e for e in events(now.replace(hour=0, minute=0, second=0, microsecond=0), end) if e["end"] > now]
        print("\n".join(line(e) for e in rows) or "no events")
    elif cmd == "day" and len(sys.argv) == 3:
        d = datetime.combine(date.fromisoformat(sys.argv[2]), datetime.min.time(), KST)
        print("\n".join(line(e) for e in events(d, d + timedelta(days=1))) or "no events")
    elif cmd == "soon" and len(sys.argv) == 3:
        now = datetime.now(KST)
        rows = [e for e in events(now, now + timedelta(minutes=int(sys.argv[2]))) if not e["all_day"] and e["start"] >= now]
        print("\n".join(line(e) for e in rows))
    else:
        sys.exit(__doc__)


main()
