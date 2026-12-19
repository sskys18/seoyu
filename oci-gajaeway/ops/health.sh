#!/bin/bash
# Read-only infra health snapshot for the gajae-way infra-health monitor.
# Prints NEW / CLEARED lines for changes since the last run and ONGOING for persisting ones; exit 0 always.
# --peek prints the current PROBLEM lines and leaves the change baseline untouched.
export XDG_RUNTIME_DIR=/run/user/$(id -u) DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$(id -u)/bus
D=/workspace/tg/data
STATE=$HOME/.gajaeway/workspace/ops/.health-last
STATUSWATCH=$HOME/.gajaeway/workspace/ops/statuswatch.py
now=$(date +%s)

site_health() {
  python3 - "$1" <<'PYTHON'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as stream:
        state = json.load(stream)
    if not isinstance(state, dict) or state.get("phase") != "committed" or state.get("committed") is None:
        raise ValueError("uncommitted")
except (OSError, ValueError, TypeError):
    print("PROBLEM blog publication state unavailable or uncommitted")
PYTHON
  local status
  status=$(curl -sS -m 8 -o /dev/null -w '%{http_code}' "$2") || status=""
  [ "$status" = 200 ] || echo "PROBLEM blog origin unavailable or not HTTP 200"
}

telegram_age_problem() {
  local nm
  if ! nm=$(sqlite3 -readonly "$D/tg.db" "select ($now - max(date))/60 from messages" 2>/dev/null) || [[ ! "$nm" =~ ^[0-9]+$ ]]; then
    echo "PROBLEM Telegram message age unavailable"
  elif [ "$1" -ge 8 ] && [ "$nm" -ge 45 ]; then
    echo "PROBLEM no new Telegram messages for 45+ min"
  fi
}

checks() {
  local q h nm ob ds rh lh qs qe wa
  # Moved from ops/health.sh to Prometheus alerts: user services, collector/alertd, log and listing-feed freshness,
  # listing-feed errors, webhook failures, release holds, reboot flags, apt textfile age, and systemd state.
  # Prometheus/Alertmanager outages and app-specific state below stay in this snapshot.
  h=$((10#$(TZ=Asia/Seoul date +%H)))
  telegram_age_problem "$h"
  ob=$(ls /workspace/tg/alert/outbox/*.html 2>/dev/null | wc -l)
  [ "$ob" -ge 5 ] && echo "PROBLEM alert outbox backlog 5+"
  # the 08:01 digest: the gateway marks its event delivered once any Health note goes out, so a run that never sent
  # (2026-11-12: killed before staging) is visible only here. committed = sent and saved, skipped = nothing to send.
  if [ "$h" -ge 10 ]; then
    ds=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["status"])' "$HOME/.gajaeway/workspace/data/x/runs/$(TZ=Asia/Seoul date +%F)/receipt.json" 2>/dev/null || echo missing)
    case "$ds" in committed|skipped) ;; *) echo "PROBLEM daily digest not sent today (receipt $ds)" ;; esac
  fi
  # An event left in `failed` blocks every later run of an overlap=skip monitor as "still in flight". Settle needs the owner (AGENTS.md 권한).
  stuck_failed_sql="select m.name, e.event_id from monitor_events e join monitors m using(monitor_id)
    where m.overlap='skip' and e.stage='failed' and e.updated_at < strftime('%Y-%m-%dT%H:%M:%fZ','now','-2 hours')"
  sqlite3 -readonly "$HOME/.gajaeway/gateway.db" "$stuck_failed_sql" 2>/dev/null |
    while IFS='|' read -r nm ev; do echo "PROBLEM monitor $nm stuck in failed (settle $ev)"; done
  # A run whose authoring failed ends as authored_no_delivery; only the gateway log shows it.
  journalctl --user -u gajaeway-gateway --since -6h --no-pager -q 2>/dev/null |
    python3 "$HOME/.gajaeway/workspace/ops/dispatchfail.py" "$HOME/.gajaeway/broker/agent/sessions" "$HOME/.gajaeway/gateway.db" |
    while read -r ev; do
      if [ "$ev" = usage_limit ]; then echo "PROBLEM Codex usage limit reached (monitor runs failed in the last 6h)"; continue; fi
      sqlite3 -readonly "$HOME/.gajaeway/gateway.db" "select m.name from monitor_events e join monitors m using(monitor_id)
        where e.event_id='$ev' and not (e.stage='failed_no_retry' and exists
          (select 1 from monitor_failures f where f.event_id=e.event_id and f.code='operator_settled'))"
    done | sort -u | while read -r nm; do
      case "$nm" in PROBLEM*) echo "$nm" ;; *) echo "PROBLEM monitor $nm had an unresolved dispatch failure in the last 6h" ;; esac
    done
  q=$(curl -fsS -m8 'http://localhost:9090/api/v1/query?query=up') || q=""
  python3 -c '
import json, sys
try: r = json.loads(sys.argv[1])["data"]["result"]
except Exception: print("PROBLEM prometheus unreachable")' "$q"
  q=$(curl -fsS -m8 'http://localhost:9093/api/v2/alerts?active=true') || q=""
  python3 -c '
import json, sys
try: a = json.loads(sys.argv[1])
except Exception: print("PROBLEM alertmanager unreachable")' "$q"
  node --no-warnings "$HOME/.gajaeway/workspace/youtube-sync/sync.mjs" status 2>/dev/null | python3 -c '
import json, sys
try: s = json.load(sys.stdin)
except Exception: print("PROBLEM youtube-sync status unreadable"); sys.exit()
if s["authError"]: print("PROBLEM youtube-sync OAuth refresh failing")
if s["playlistFull"]: print("PROBLEM youtube-sync playlist full (5000)")
if s["videos"].get("waiting", 0) - s["waitingBlocked"] > 200: print("PROBLEM youtube-sync over 200 videos waiting (check last_error)")
if s.get("failing", 0) >= 5: print("PROBLEM youtube-sync 5+ videos failing to save (check last_error)")
if s["videos"].get("pending", 0) > 300: print("PROBLEM youtube-sync queue over 300")
if s["channels"] and s["leasesLive"] < s["channels"] * 0.9: print("PROBLEM youtube-sync WebSub leases lapsed")
import time
if not s.get("lastFeedSweep") or time.time() * 1000 - s["lastFeedSweep"] > 2 * 3600e3: print("PROBLEM youtube-sync feed sweep stale (over 2h)")'
  site_health "$HOME/sb-site/state.json" "http://127.0.0.1:8095/"
  # writer vault (fast-forwarded hourly by capture-sync) and the writer Core that owns it
  V=/workspace/Personal-Vault
  notes=$(/workspace/opt/knowledge/venv/bin/python - "$HOME/.gajaeway/workspace/knowledge/vault-pipeline/vault.py" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location('health_core', sys.argv[1])
core = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = core
spec.loader.exec_module(core)
print(core.ACE_PATHS['notes'])
PY
  )
  last_notes=$(git -C "$V" log -1 --format=%ct HEAD -- "$notes" 2>/dev/null)
  if [[ "$last_notes" =~ ^[0-9]+$ ]]; then
    wa=$(( (now - last_notes) / 86400 ))
    [ "$wa" -ge 3 ] && echo "PROBLEM nightly compile has not updated any Atlas note for 3+ days"
  else
    echo "PROBLEM nightly compile freshness unavailable"
  fi
  # exit node: tailnet clients' internet traffic must leave through the Surfshark tunnel, never Oracle's IP (operations.md)
  ip route get 1.1.1.1 from 100.64.0.1 iif tailscale0 2>/dev/null | grep -q 'dev surfshark' || echo "PROBLEM exit-node traffic not routed through Surfshark"
  if [ "${1:-}" = --peek ]; then python3 "$STATUSWATCH" health-peek; fi
}

cur=$(checks "${1:-}" | sort -u)
prev=$(cat "$STATE" 2>/dev/null)
# Missing coverage cannot prove that a previously stale collector recovered.
if [[ "$cur" == *"PROBLEM Telegram message age unavailable"* ]] && [[ "$prev" == *"PROBLEM no new Telegram messages for 45+ min"* ]]; then
  cur=$(printf '%s\n%s\n' "$cur" "PROBLEM no new Telegram messages for 45+ min" | sort -u)
fi
# --peek (morning brief): report the current state without consuming the change baseline of the hourly monitor
if [ "${1:-}" = --peek ]; then printf '%s\n' "$cur" | sed '/^$/d'; echo "checked $(date -Is)"; exit 0; fi
printf '%s\n' "$cur" > "$STATE"
comm -13 <(printf '%s\n' "$prev") <(printf '%s\n' "$cur") | sed '/^$/d; s/^/NEW /'
comm -23 <(printf '%s\n' "$prev") <(printf '%s\n' "$cur") | sed '/^$/d; s/^/CLEARED /'
comm -12 <(printf '%s\n' "$prev") <(printf '%s\n' "$cur") | sed '/^$/d; s/^/ONGOING /'
python3 "$STATUSWATCH" health-changes
echo "checked $(date -Is)"
