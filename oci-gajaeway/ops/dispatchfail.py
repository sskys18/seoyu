#!/usr/bin/env python3
"""Split gateway `monitor dispatch failed` events into Codex usage-limit failures and the rest (ops/health.sh).

stdin: gateway journal lines. argv[1]: broker agent sessions dir (one JSONL per agent session). argv[2]: gateway.db.
stdout: `usage_limit` once if any failure came within LIMIT_WINDOW seconds after a usage-limit error turn and that
event has not been authored since (the gateway retries it after the provider cooldown), then the event id of every other failed event, one per line.
An event whose every failure was in the bind phase (no agent session yet, so no turn ran and nothing was lost) and
that was authored on a later retry is recovered and not printed (2026-12-02: memory-canonicalize broker bind timeout).
So is a failed batch event whose every item (reply_key / research_key / msg_key) a later event of the same monitor
carried and that later event was authored: alertd re-emits unanswered items after 2h (2026-12-03: duksua-research
relay_timeout while the session compacted, retry hit output_pending, alertd re-sent reply 73087). A watcher event's
item is its inbox file: ops/xwatch.py renames a file left unprocessed to <stem>-r.json, which fires a new event
(2026-12-03: security relay_timeout during compaction).
An event whose every failure was a provider transport failure (the provider never produced the turn, e.g.
server_is_overloaded) and that the gateway's own retry later delivered is recovered too. So is a submission-phase failure (the runtime accepted the prompt
but no agent run started, so nothing was sent; the gateway rolls the session and replays the event): 2026-12-04 gmail-push
session_submission_wedged at 14:11 KST while the session compacted, replayed and authored 14:12. So is a relay timeout
or an `output_pending` read (the session was compacting; the gateway retries the same event) that a later retry
authored: 2026-12-04 x-trending-oci relay_timeout at 10:04 KST, output_pending twice, authored 11:19.
So is a relay hello that never arrived at attach (the stream never opened, no prompt sent) or a bind failure mixed
with other recoverable failures: 2026-12-05 infra-health relay_hello_missing at 15:42 KST, bind timeout 15:44, authored 15:58.
A cron tick of a channel-less monitor (memory-*: each run redoes the whole job and posts nothing) whose every failure
sent nothing and gave up is recovered once a later tick of the same monitor was authored (2026-12-05: memory-canonicalize
bind timeout, relay_hello_missing, bind timeout at 15:40-15:43 KST under 100% CPU; the 21:40 tick redoes it).
An event still in flight (the gateway's own retry queue) whose every failure sent nothing is pending, not lost, for
PENDING_GRACE after its last update; past that it is reported (2026-12-05: memory-canonicalize broker bind timeout at
21:41 KST paged while the event sat `batched` awaiting retry; the 15:40 event took 70 min to author).
A send refused with endpoint_stale (the broker dropped the session, the prompt never reached it; the gateway rebinds)
sent nothing too (2026-12-07: security endpoint_stale at send 04:25 KST, then bind timeout 04:26 while the host was
at load 6 on 2 vCPU). endpoint_stale at `status` stays reported: the turn may have run.
"""
import json
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

LIMIT_WINDOW = 60
SCAN_AGE = 7 * 3600
PENDING_GRACE = 2 * 3600
IN_FLIGHT = ("admitted", "batched", "dispatched", "failed")
FAIL = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z) error monitor dispatch failed \(\w+\): events ([0-9a-f-]{36})")
# the gateway coalesces repeats into one later line; the repeat happened at last=, not at the line's own time
# (2026-12-05: infra-health quota failure at 08:43:52Z logged as `x1 (identical, ... last=...)` at 08:52:48Z)
REPEAT = re.compile(r" x\d+ \(identical, first=\S+ last=(\S+?)\)")


def ts(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def limit_times(sessions, now):
    out = []
    for path in sessions.rglob("*.jsonl"):
        if now - path.stat().st_mtime > SCAN_AGE:
            continue
        with path.open(errors="replace") as f:
            for line in f:
                if "usage_limit_reached" not in line and "usage limit" not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                msg = entry.get("message") or {}
                err = msg.get("errorMessage") or ""
                if msg.get("stopReason") == "error" and ("usage_limit_reached" in err or "usage limit" in err):
                    out.append(ts(entry["timestamp"]))
    return out


def recovered_at_bind(db, ev):
    fails = db.execute("select detail, failed_at from monitor_failures where event_id = ?", (ev,)).fetchall()
    authored = db.execute("select authored_at from authored_outputs where event_id = ?", (ev,)).fetchone()
    return (bool(fails) and authored is not None
            and all('"phase":"bind"' in d and '"sessionId":null' in d for d, _ in fails)
            and all(authored[0] > at for _, at in fails))


NOTHING_SENT = ('"category":"provider_transport"', '"phase":"submission"', '"code":"relay_timeout"',
                '"code":"output_pending"', '"code":"relay_hello_missing"', '"phase":"bind"',
                '"step":"send","code":"endpoint_stale"')


EXPIRED = re.compile(r"delivery [0-9a-f-]{36} expired after \d+ attempts")


def recovered_after_retry(db, ev):
    fails = db.execute("select detail, failed_at from monitor_failures where event_id = ?", (ev,)).fetchall()
    row = db.execute("select stage from monitor_events where event_id = ?", (ev,)).fetchone()
    authored = db.execute("select authored_at from authored_outputs where event_id = ?", (ev,)).fetchone()
    if not (fails and row and authored and row[0] in ("delivered", "authored_no_delivery")):
        return False
    turns = [(d, at) for d, at in fails if not EXPIRED.match(d)]
    # an expired delivery is lost until `gajaeway ops redeliver` succeeds, which moves the event to `delivered`
    if len(turns) < len(fails) and row[0] != "delivered":
        return False
    return (all(any(k in d for k in NOTHING_SENT) for d, _ in turns)
            and all(authored[0] > at for _, at in turns))


ITEM_KEYS = ("reply_key", "research_key", "msg_key", "post_id")
DONE = ("authored", "delivered", "authored_no_delivery")


def item_ids(payload):
    data = json.loads(payload)
    if data.get("path"):
        name = Path(data["path"]).name
        return {name[:-len("-r.json")] + ".json" if name.endswith("-r.json") else name}
    if data.get("kind") == "x_trend_batch":   # ops/xtrend.py offers a failed batch's candidates again
        return {c["id"] for c in data.get("candidates") or []}
    items = data.get("items") or []
    ids = set()
    for item in items:
        key = next((item[k] for k in ITEM_KEYS if item.get(k)), None)
        if key is None:
            return set()
        ids.add(key)
    return ids


def recovered_by_reemit(db, ev):
    row = db.execute("select monitor_id, payload_json, fired_at from monitor_events where event_id = ?", (ev,)).fetchone()
    if not row:
        return False
    need = item_ids(row[1])
    if not need:
        return False
    later = db.execute("select payload_json from monitor_events where monitor_id = ? and fired_at > ? and stage in (?, ?, ?)",
                       (row[0], row[2], *DONE)).fetchall()
    for (payload,) in later:
        need -= item_ids(payload)
    return not need


def recovered_by_next_tick(db, ev):
    row = db.execute("select e.monitor_id, e.payload_json, e.fired_at, m.channel_target_json from monitor_events e"
                     " join monitors m using(monitor_id) where e.event_id = ?", (ev,)).fetchone()
    if not row or row[3] is not None or set(json.loads(row[1])) != {"at"}:
        return False
    fails = db.execute("select detail from monitor_failures where event_id = ?", (ev,)).fetchall()
    if not fails or not all(any(k in d for k in NOTHING_SENT) for (d,) in fails):
        return False
    later = db.execute("select 1 from monitor_events e join authored_outputs a using(event_id)"
                       " where e.monitor_id = ? and e.fired_at > ?", (row[0], row[2])).fetchone()
    return later is not None


def retry_pending(db, ev, now):
    row = db.execute("select stage, updated_at from monitor_events where event_id = ?", (ev,)).fetchone()
    if not row or row[0] not in IN_FLIGHT or not row[1] or now - ts(row[1]) > PENDING_GRACE:
        return False
    fails = db.execute("select detail from monitor_failures where event_id = ?", (ev,)).fetchall()
    return bool(fails) and all(any(k in d for k in NOTHING_SENT) for (d,) in fails)


def main():
    now = time.time()
    limits = limit_times(Path(sys.argv[1]), now)
    db = sqlite3.connect(f"file:{sys.argv[2]}?mode=ro", uri=True)
    quota, other = [], []
    for line in sys.stdin:
        m = FAIL.search(line)
        if not m:
            continue
        rep = REPEAT.search(line)
        at = ts(rep.group(1) if rep else m.group(1))
        if any(0 <= at - t <= LIMIT_WINDOW for t in limits):
            if m.group(2) not in quota:
                quota.append(m.group(2))
        elif m.group(2) not in other:
            other.append(m.group(2))
    # a quota-failed event that the gateway retried after the provider cooldown and authored lost nothing
    # (2026-12-05: infra-health hit usage_limit_reached at 17:42-17:55 KST, authored 18:58 KST)
    if any(db.execute("select 1 from authored_outputs where event_id = ?", (ev,)).fetchone() is None for ev in quota):
        print("usage_limit")
    for ev in other:
        if not (recovered_at_bind(db, ev) or recovered_after_retry(db, ev) or recovered_by_reemit(db, ev)
                or recovered_by_next_tick(db, ev) or retry_pending(db, ev, now)):
            print(ev)


if __name__ == "__main__":
    main()
