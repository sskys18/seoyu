#!/usr/bin/env python3
"""listing-feed.py: hands new Upbit/Bithumb listings to the gajae-way monitor sources-listing.

Event-driven (owner 2026-11-17, replaces the every-minute cron): the Telegram collector starts it when
@seoyu_trading_bot posts a `🟢 신규 상장` alert in the forum Listing topic. Reads the trading-module listing feed
over Tailscale and, for listing rows not seen before, POSTs {kind: "listing_research_batch", count, items} to the
monitor's local webhook.
  listing-feed.py           check once
  listing-feed.py --event   check up to 6 times, 10 s apart, until a new row is sent (the alert can precede the feed)
State: data/listing-feed.json {"seen": [row keys], "updated": iso}. The first run records the current rows
without sending the backlog. A fetch or post error is logged and the run exits non-zero; unsent rows stay
unseen so the next run retries them.
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

WS = Path(__file__).resolve().parent.parent
STATE = WS / "data" / "listing-feed.json"
LOG = WS / "data" / "listing-feed.log"
KEY = Path("/home/ubuntu/.gajaeway/secrets/listing-research.key")
DASHBOARD = json.load(open(os.environ["SEOYU_PROFILE"]))["oci_dashboard_url"]
FEED = DASHBOARD + "/api/listings"
HOOK = "http://127.0.0.1:8791/hook/aba18c0c-0bcb-4345-9480-728d806f38ec"
EXCHANGES = ("upbit", "bithumb")
SEEN_CAP = 5000


def log(msg):
    with LOG.open("a") as f:
        f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {msg}\n")


def row_key(row):
    return f"{row['exchange']}|{row.get('market')}|{','.join(row.get('symbols') or [])}|{row['at']}"


def notice_urls(feed):
    """Official notice page per (exchange, symbol), from the exchange-specific lists."""
    urls = {}
    for exchange in EXCHANGES:
        for n in feed[exchange]:
            notice_id = str(n.get("notice_id") or "")
            valid_id = (bool(re.fullmatch(r"[0-9A-Fa-f-]+", notice_id)) if exchange == "upbit"
                        else bool(re.fullmatch(r"[0-9]+", notice_id)) and int(notice_id) > 0)
            if n.get("kind") not in ("new_listing", "market_addition") or not valid_id or not n.get("title"):
                continue
            url = (f"https://upbit.com/service_center/notice?id={notice_id}" if exchange == "upbit"
                   else f"https://feed.bithumb.com/notice/{notice_id}")
            for symbol in n.get("symbols") or []:
                urls.setdefault((exchange, symbol), set()).add((n["title"], url))
    return urls


def same_origin(url):
    parsed = urllib.parse.urlsplit(url)
    dashboard = urllib.parse.urlsplit(DASHBOARD)
    return (parsed.scheme == "https" and dashboard.scheme == "https" and parsed.hostname == dashboard.hostname
            and parsed.port == dashboard.port and parsed.username is None and parsed.password is None)


class DashboardRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not same_origin(newurl):
            raise ValueError("dashboard redirect outside confirmed origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_dashboard(url, timeout):
    if not same_origin(url):
        raise ValueError("dashboard URL outside confirmed origin")
    return urllib.request.build_opener(DashboardRedirect()).open(url, timeout=timeout)


def token_opens(token_id):
    """The feed's token id is not stable yet (#43): link it only if the dashboard knows it right now."""
    try:
        with open_dashboard(f"{DASHBOARD}/api/token/{urllib.parse.quote(str(token_id), safe='')}", timeout=10) as r:
            return r.status == 200
    except Exception:
        return False


def item_for(row, urls):
    symbols = row.get("symbols") or []
    official = set().union(*(urls.get((row["exchange"], s), set()) for s in symbols))
    notice = next(iter(official)) if len(official) == 1 and all(urls.get((row["exchange"], s)) == official for s in symbols) else None
    token_ids = row.get("token_ids") or {}
    return {
        "exchange": row["exchange"],
        "market": row.get("market"),
        "symbols": symbols,
        "title": notice[0] if notice else row.get("title"),
        "at": row["at"],
        "notice_url": notice[1] if notice else None,
        "source_url": row.get("source_url"),
        "dashboard": {s: f"{DASHBOARD}/#{t}?tab=sources" for s, t in token_ids.items() if t and token_opens(t)},
        "depth": "deep",
    }


def main() -> int:
    with open_dashboard(FEED, timeout=15) as r:
        feed = json.load(r)
    if not isinstance(feed, dict) or any(not isinstance(feed.get(k), list) for k in ("venues", *EXCHANGES)):
        raise ValueError("malformed listings feed: expected venues, upbit and bithumb arrays")
    if any(not isinstance(v, dict) or "exchange" not in v or (v["exchange"] is not None and not isinstance(v["exchange"], str))
           or not isinstance(v.get("is_listing"), bool) for v in feed["venues"]):
        raise ValueError("malformed listings feed: invalid venue")
    if any(not isinstance(n, dict) for k in EXCHANGES for n in feed[k]):
        raise ValueError("malformed listings feed: invalid notice")
    rows = [v for v in feed["venues"] if v.get("is_listing") and v.get("exchange") in EXCHANGES]
    if any(not isinstance(v.get("at"), str) or not v["at"] or not isinstance(v.get("market"), str) or not v["market"]
           or not isinstance(v.get("symbols"), list)
           or any(not isinstance(s, str) for s in v["symbols"]) for v in rows):
        raise ValueError("malformed listings feed: invalid listing row")
    first_run = not STATE.exists()
    seen = [] if first_run else json.loads(STATE.read_text())["seen"]
    seen_set = set(seen)
    new = [v for v in rows if row_key(v) not in seen_set]
    if new and not first_run:
        urls = notice_urls(feed)
        items = [item_for(v, urls) for v in new]
        body = json.dumps({"kind": "listing_research_batch", "count": len(items), "items": items},
                          ensure_ascii=False).encode()
        req = urllib.request.Request(HOOK, data=body, method="POST", headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + KEY.read_text().strip(),
        })
        with urllib.request.urlopen(req, timeout=15) as r:
            if r.status // 100 != 2:
                raise RuntimeError(f"webhook answered {r.status}")
        log(f"sent {len(items)}: " + ", ".join(f"{i['exchange']}:{'/'.join(i['symbols'])}" for i in items))
    seen = (seen + [row_key(v) for v in new])[-SEEN_CAP:]
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"seen": seen, "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z")}))
    tmp.replace(STATE)
    if first_run:
        log(f"seeded {len(new)} rows without sending")
        return 0
    return len(new)


if __name__ == "__main__":
    try:
        tries = 6 if sys.argv[1:] == ["--event"] else 1
        for i in range(tries):
            if main() or i == tries - 1:
                break
            time.sleep(10)
        if tries > 1:
            log(f"event run done after {i + 1} check(s)")
    except Exception as e:  # logged for health.sh; cron mail is not read
        log(f"error: {e!r}")
        sys.exit(1)
