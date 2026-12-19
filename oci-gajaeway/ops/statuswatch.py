#!/usr/bin/env python3
"""Status-page input of the security harness (owner 2026-11-09): cron runs this every 15 minutes on OCI.

Reads the Statuspage incidents of crypto providers (PAGES) and, only for incidents not seen before whose name or
updates describe a security event (key compromise, unauthorized transactions, breach, exploit), writes one
security_batch file to data/security-inbox/ for the gajae-way monitor ops-security (ops/ops-security.md). Plain outages and
maintenance are skipped. The 2026-10-26 Blockdaemon Solana validator key compromise was posted only on its status page.

  statuswatch.py       check once
State: data/statuswatch.json holds seen provider incidents and Mac signal freshness transitions. The first run of a
provider records its incidents without reporting the backlog. Sustained fetch failures are reported as coverage
unavailable without modifying the provider's seen incident set.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

WS = Path(__file__).resolve().parent.parent
STATE = WS / "data" / "statuswatch.json"
INBOX = WS / "data" / "security-inbox"
LOG = WS / "data" / "statuswatch.log"
KST = timezone(timedelta(hours=9))
MAC_SIGNALS = {
    "ai-work": ("AI-work push", WS / "data" / "ai-work.db", 90 * 60),
    "sessions-events": ("sessions-events receiver", WS / "data" / "mac-signals" / "sessions-events", 15 * 60),
    "gjc-search": ("GJC search relay", WS / "data" / "gjc-search" / "alive", 75),
    "youtube-collab": ("YouTube collaboration push", WS / "data" / "mac-signals" / "youtube-collab", 90 * 60),
    # a partial morning run holds the marker for the 12:05 retry (three jobs, up to 90 minutes each): 06:00 day N to
    # about 16:40 day N+1 is a normal gap (12-05: 26 hours flagged a run still waiting for its retry)
    "daily": ("daily completion marker", WS / "data" / "inventory" / "mac-daily.json", 36 * 60 * 60),
}
# One producer interval after confirmed wake, based on the Mac jobs' normal cadence.
MAC_WAKE_GRACE_SECONDS = {
    "ai-work": 60 * 60,
    "sessions-events": 5 * 60,
    "gjc-search": 25,
    "youtube-collab": 30 * 60,
    "daily": 18 * 60 * 60,
}
# Expected Mac sleep is silent. After confirmed wake, each signal gets one producer interval to resume before alerting.
MAC_HOST = json.load(open(os.environ["SEOYU_PROFILE"]))["mac_host"]
PAGES = {
    "Blockdaemon": "status.blockdaemon.com",
    "Fireblocks": "status.fireblocks.com",
    "Circle": "status.circle.com",
    "Coinbase": "status.coinbase.com",
    "Kraken": "status.kraken.com",
    "Ledger": "status.ledger.com",
    "Infura": "status.infura.io",
    "Alchemy": "status.alchemy.com",
    "Cobo": "status.cobo.com",
}
SECURITY = re.compile(r"compromis|unauthori[sz]ed|private key|breach|exploit|security incident|stolen|drain|hack",
                      re.I)
UA = "gajaeway-statuswatch (+https://github.com/sskys18)"
PAGE_OUTAGE_SECONDS = 60 * 60


def log(msg):
    with LOG.open("a") as f:
        f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {msg}\n")


def incidents(host):
    req = urllib.request.Request(f"https://{host}/api/v2/incidents.json", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["incidents"]


def text_of(inc):
    return "\n\n".join([inc["name"]] + [u.get("body") or "" for u in reversed(inc.get("incident_updates") or [])])


def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {"seen": {}}


def save_state(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    os.replace(tmp, STATE)


def signal_observations():
    observed = {}
    for name, (_, path, _) in MAC_SIGNALS.items():
        try:
            observed[name] = path.stat().st_mtime
        except FileNotFoundError:
            observed[name] = None
        except OSError as error:
            log(f"Mac signal {name}: {type(error).__name__} {str(error)[:200]}")
            observed[name] = None
    return observed


def kst_time(ts):
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(KST).strftime("%m/%d %H:%M KST")


def threshold_text(seconds):
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def mac_signal_problem(label, record, threshold):
    seen = record.get("last_seen")
    if seen is not None:
        detail = f"last seen {kst_time(seen)}"
    else:
        detail = f"not received since {kst_time(record['missing_since'])}"
    return f"Mac signal stale: {label} ({detail}; threshold {threshold_text(threshold)})"


def mac_online():
    """Tailscale's view of the Mac: True/False, or None when tailscale cannot answer (then signals report as usual)."""
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=15, check=True).stdout
        peers = json.loads(out).get("Peer") or {}
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        log(f"tailscale status: {type(error).__name__} {str(error)[:200]}")
        return None
    for peer in peers.values():
        if peer.get("HostName") == MAC_HOST:
            return bool(peer.get("Online"))
    return None


def update_mac_signals(state, observations, now, online=True):
    records = state.setdefault("mac_signals", {})
    changes = state.setdefault("mac_changes", [])
    emitted = []
    was_offline = "mac_offline_since" in state
    if online is False:
        state["mac_offline_since"] = now
    elif was_offline:
        state.pop("mac_offline_since")
        if online is True:
            for name in MAC_SIGNALS:
                record = records.setdefault(name, {"stale": False})
                record["wake_grace_started_at"] = now
                record["wake_grace_until"] = now + MAC_WAKE_GRACE_SECONDS[name]
    offline = "mac_offline_since" in state
    for name, (label, _, threshold) in MAC_SIGNALS.items():
        record = records.setdefault(name, {"stale": False})
        observed = observations.get(name)
        if observed is not None:
            observed = float(observed)
            wake_started_at = record.get("wake_grace_started_at")
            if wake_started_at is not None and observed >= wake_started_at:
                record.pop("wake_grace_started_at", None)
                record.pop("wake_grace_until", None)
            record["last_seen"] = observed
            record.pop("missing_since", None)
        elif record.get("last_seen") is None:
            record.setdefault("missing_since", now)
        last_seen = record.get("last_seen")
        reference = last_seen if last_seen is not None else record["missing_since"]
        stale = now - reference > threshold
        was_stale = record.get("stale") is True
        reported = record.get("reported", was_stale)
        wake_grace_until = record.get("wake_grace_until")
        in_wake_grace = stale and wake_grace_until is not None and now < wake_grace_until
        if offline:
            # Sleeping is expected; keep the freshness state but do not create changes.
            pass
        elif in_wake_grace:
            pass
        elif stale and not reported:
            emitted.append(f"NEW {mac_signal_problem(label, record, threshold)}")
            reported = True
        elif reported and not stale:
            emitted.append(f"CLEARED Mac signal recovered: {label} at {kst_time(now)}")
            reported = False
        if wake_grace_until is not None and now >= wake_grace_until:
            record.pop("wake_grace_started_at", None)
            record.pop("wake_grace_until", None)
        record.update({"stale": stale, "reported": reported, "threshold_seconds": threshold, "checked_at": now})
    changes.extend(emitted)
    return emitted


def health_problems(state, now=None):
    pages = [f"PROBLEM status provider unavailable: {name}"
             for name, record in state.get("page_outages", {}).items() if record.get("reported")]
    if "mac_offline_since" in state:
        return pages
    if now is None:
        now = time.time()
    records = state.get("mac_signals", {})
    return pages + [f"PROBLEM {mac_signal_problem(label, records[name], threshold)}"
            for name, (label, _, threshold) in MAC_SIGNALS.items()
            if records.get(name, {}).get("stale") is True and records[name].get("reported", True)
            and now >= records[name].get("wake_grace_until", 0)]


def update_page_coverage(state, name, available, now):
    outages = state.setdefault("page_outages", {})
    changes = state.setdefault("mac_changes", [])
    if available:
        record = outages.pop(name, None)
        if record and record.get("reported"):
            changes.append(f"CLEARED status provider available: {name}")
        return
    record = outages.setdefault(name, {"since": now, "reported": False})
    if not record["reported"] and now - record["since"] >= PAGE_OUTAGE_SECONDS:
        record["reported"] = True
        changes.append(f"NEW status provider unavailable: {name}")


def take_mac_changes(state):
    pending = state.get("mac_changes", [])
    changes = [change for change in pending
               if not change.startswith(("NEW Mac offline ", "CLEARED Mac back online "))]
    if pending:
        state["mac_changes"] = []
        save_state(state)
    return changes


def main():
    state = load_state()
    seen = state.setdefault("seen", {})
    items = []
    for name, host in PAGES.items():
        try:
            incs = incidents(host)
        except Exception as e:  # one unreachable page must not stop the others
            log(f"{name}: {type(e).__name__} {str(e)[:200]}")
            update_page_coverage(state, name, False, time.time())
            continue
        update_page_coverage(state, name, True, time.time())
        known = set(seen.get(name, []))
        if name in seen:
            for inc in incs:
                if inc["id"] in known or not SECURITY.search(text_of(inc)):
                    continue
                items.append({"source": "status", "key": f"status:{host}:{inc['id']}", "provider": name,
                              "url": inc.get("shortlink") or f"https://{host}/incidents/{inc['id']}",
                              "text": text_of(inc)[:3000], "impact": inc.get("impact"), "status": inc.get("status"),
                              "created_at": inc.get("created_at")})
        seen[name] = sorted(inc["id"] for inc in incs)  # an incident that left the feed does not come back
    state["pages"] = PAGES
    state["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    for change in update_mac_signals(state, signal_observations(), time.time(), mac_online()):
        log(change)
    if items:
        INBOX.mkdir(parents=True, exist_ok=True)
        dest = INBOX / f"{time.strftime('%Y%m%d-%H%M%S')}-status.json"
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps({"kind": "security_batch", "items": items}, ensure_ascii=False, indent=1))
        os.replace(tmp, dest)
        log(f"batch {dest.name}: {len(items)} incidents")
    save_state(state)


if __name__ == "__main__":
    if sys.argv[1:] == ["health-peek"]:
        for line in health_problems(load_state()):
            print(line)
    elif sys.argv[1:] == ["health-changes"]:
        for line in take_mac_changes(load_state()):
            print(line)
    else:
        main()
