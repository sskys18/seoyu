#!/bin/bash
# Mac-side watch (launchd io.seoyu.seoyu-agent-status, every 15 min). Only what gajae-way on OCI cannot do itself;
# component health and gajae-way job failures are reported by ops/health.sh on OCI. Notices go to the owner DM.
#   [Collect] OCI unreachable / back         the OCI host unreachable >= 30 min (gajae-way runs there, so it cannot
#                                             report its own outage), and when it is back
#   [Code] drift                              OCI or site files differ from $SEOYU_PRIVATE/locks/deployed-<host>.sha256 (hourly;
#                                             needs this repo, which lives on the Mac)
#   [Weekly] ...                              Sunday 20:xx weekly summary
# ops/status.sh --print   one-off report on stdout, no Telegram.
set -uo pipefail
. "$(dirname "$0")/lib.sh"
PRINT=0; [ "${1:-}" = "--print" ] && PRINT=1
NOW=$(date +%s); H=$((10#$(TZ=Asia/Seoul date +%H))); DOW=$(TZ=Asia/Seoul date +%u)
get() { cat "$STATE/$1" 2>/dev/null; }
# --print reports only: it never sends and never changes the alert state, so the next real run still notifies.
put() { [ $PRINT = 1 ] || echo "$2" > "$STATE/$1"; }
drop() { [ $PRINT = 1 ] || rm -f "$STATE/$1"; }
# say fails when Telegram did not accept the message; callers record the new state only after a delivered notice,
# so a failed notice is retried on the next run.
say() { if [ $PRINT = 1 ]; then echo "$1"; else log "send: $1"; [ "$(tg "$1")" = 200 ] || { log "send failed"; return 1; }; fi; }

R=$(ox 'cd /workspace/tg && node -e "
const D=require(\"/workspace/tg/gram/node_modules/better-sqlite3\"); const db=new D(\"data/tg.db\",{readonly:true});
const now=Math.floor(Date.now()/1000), n=db.prepare(\"select max(date) d from messages\").get().d||0;
const w=now-7*86400, led=db.prepare(\"select status,count(*) c from duksua_ledger where date>? group by status\").all(w);
const hk=db.prepare(\"select sum(ok) ok, count(*) c from webhook_log where ts>?\").get(w);
const st=db.prepare(\"select count(*) c from stories where alerted=1 and kind<>? and first_ts>?\").get(\"x-topic\",w).c;
const pend=db.prepare(\"select v from alertd_state where k like ?\").all(\"deliv:%\").filter(r=>{const d=JSON.parse(r.v); return d.pending||d.claim;}).length;
let rel=\"none\"; try{ rel=JSON.parse(require(\"fs\").readFileSync(\"data/trending-release.json\",\"utf8\")).phase; }catch{}
console.log(JSON.stringify({newest_min:Math.round((now-n)/60), ledger:led, hooks:hk, alerted7d:st, pending:pend, release:rel}));
" 2>/dev/null' 2>/dev/null)
if [ -z "$R" ]; then
  last=$(get last_ok); [ -z "$last" ] && last=$NOW && put last_ok "$NOW"
  down=$(( (NOW - last) / 60 ))
  [ $PRINT = 1 ] && { echo "oci: unreachable for ${down} min"; exit 0; }
  if [ "$down" -ge 30 ] && [ -z "$(get down_notified)" ]; then
    # a stopped Tailscale on this Mac cuts the SSH path while OCI itself keeps collecting and alerting
    if tailscale status >/dev/null 2>&1; then
      say "[Collect] OCI unreachable for ${down} min. Telegram collection and alerts are stopped." && put down_notified "$NOW oci"
    else
      say "[Collect] This Mac's Tailscale is off: OCI unchecked for ${down} min (OCI may still be running)." && put down_notified "$NOW mac"
    fi
  fi
  exit 0
fi
PREV_OK=$(get last_ok); put last_ok "$NOW"
if [ -n "$(get down_notified)" ]; then
  GAP=$(( (NOW - ${PREV_OK:-$NOW}) / 60 ))
  case "$(get down_notified)" in
    *mac) say "[Collect] Tailscale back. OCI checked again after ~${GAP} min." && drop down_notified ;;
    *) say "[Collect] OCI back after ~${GAP} min." && drop down_notified ;;
  esac
fi
J=$(echo "$R" | head -1)
if [ $PRINT = 1 ]; then
  echo "oci: up"; echo "7d: $J"
fi

# hourly: drift between host files and the last deploy
if [ $PRINT = 1 ] || [ $(( NOW - $(get drift_checked || echo 0) )) -ge 3600 ]; then
  put drift_checked "$NOW"; DRIFT=""
  for T in oci oci-gajaeway; do
    [ -f "$SEOYU_PRIVATE/locks/deployed-$T.sha256" ] || continue
    rx() { ox "$@"; }
    WS=/workspace; [ $T = oci-gajaeway ] && WS=/home/ubuntu/.gajaeway/workspace
    REMOTE=$(cut -d' ' -f3- "$SEOYU_PRIVATE/locks/deployed-$T.sha256" | rx "cd $WS && "'while read -r f; do if [ -f "$f" ]; then sha256sum "$f"; else echo "-  $f"; fi; done' 2>/dev/null)
    [ -n "$REMOTE" ] && DRIFT+=$(diff <(sort "$SEOYU_PRIVATE/locks/deployed-$T.sha256") <(echo "$REMOTE" | sort) | grep '^>' | awk -v t=$T '{print t":"$3}' | tr '\n' ' ')
  done
  [ $PRINT = 1 ] && echo "drift: ${DRIFT:-none}"
  if [ -n "$DRIFT" ] && [ "$DRIFT" != "$(get drift_key)" ]; then say "[Code] drift (changed on host): $DRIFT" && put drift_key "$DRIFT"
  elif [ -z "$DRIFT" ]; then drop drift_key; fi
fi

# weekly summary: Sunday 20:00-20:59 KST, once
WEEK=$(TZ=Asia/Seoul date +%G-%V)
if [ $PRINT = 0 ] && [ "$DOW" = 7 ] && [ "$H" = 20 ] && [ "$(get weekly_sent)" != "$WEEK" ]; then
  LASTBK=$(ls -1 "$ROOT/backup" 2>/dev/null | grep -E '^[0-9]{6}$' | tail -1)
  SUM=$(echo "$J" | python3 -c '
import json,sys; d=json.load(sys.stdin); led={x["status"]:x["c"] for x in d["ledger"]}; hk=d["hooks"] or {}
print(f"trending alerts {d[\"alerted7d\"]} · spread group captured {led.get(\"captured\",0)} / appended {led.get(\"appended\",0)} / skipped {led.get(\"skipped\",0)} / waiting {led.get(\"pending\",0)+led.get(\"sent\",0)} · webhooks ok {hk.get(\"ok\") or 0}/{hk.get(\"c\") or 0}")' 2>/dev/null)
  say "[Weekly] $SUM · last backup ${LASTBK:-none} · code drift $( [ -n "$(get drift_key)" ] && echo yes || echo no)" && put weekly_sent "$WEEK"
fi
exit 0
