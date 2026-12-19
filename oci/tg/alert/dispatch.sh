#!/bin/bash
# Trending release guard: the only way to start the alert daemon or the Telegram sender, and the host side of a
# held trending release. Fixed entrypoints only; not a general command gateway.
#   alert/dispatch.sh alertd                 alertd (from alert/watchdog.sh, under the alertd.lock singleton)
#   alert/dispatch.sh send <args...>         guarded Telegram sender for gajae-way procedures
#   alert/dispatch.sh release hold <token>           durable held state owned by <token> (a deploy run id): no new
#                                                    daemon/sender admission; refused while another token holds it
#   alert/dispatch.sh release drain <token> [secs]   stop alertd after its pass, prove every pre-hold sender/daemon/
#                                                    watchdog exited and no admitted lease remains (75 on timeout, held)
#   alert/dispatch.sh release install <token> <stage> <file...>   exclusively move staged, already verified files live
#   alert/dispatch.sh release migrate <token>        refuse anonymous outbox work, migrate tg.db, bind anchors and record
#                                                    the live manifest as validated
#   alert/dispatch.sh release reopen <sha>           validated manifest == live files == <sha>: next active epoch, alertd
#   alert/dispatch.sh release takeover <old> <new>   explicit recovery of a hold whose deploy run died
#   alert/dispatch.sh release status
# State: data/trending-release.json {epoch, phase: held|active, manifest_sha256}. Missing or malformed state admits
# nothing. Admitted children keep a shared lease on data/trending-release.lock for their whole lifetime and get
# TRENDING_LEASE=1 + TRENDING_RELEASE_EPOCH; the release steps take that lock exclusively. Exit 75 = temporarily held.
set -u
TG=/workspace/tg
STATE=$TG/data/trending-release.json LOCK=$TG/data/trending-release.lock VALID=$TG/data/trending-release-validated.json
# the trending code closure, relative to the deployment root; its "sha256  path" listing is the release manifest
T_FILES="tg/story.js tg/collector.js tg/alert/alertd.js tg/alert/send.js tg/alert/ledger.js tg/alert/dispatch.sh tg/alert/watchdog.sh"
cd "$TG" || exit 1
h256() { if command -v sha256sum >/dev/null; then sha256sum "$@"; else shasum -a 256 "$@"; fi; }
# shellcheck disable=SC2086  # T_FILES is a fixed word list
manifest() { local l; l=$(cd "$(dirname "$TG")" && h256 $T_FILES) || return 1; printf '%s\n' "$l" | h256 | cut -d' ' -f1; }

state_get() {   # prints "<phase> <epoch> <manifest> <owner|->" or fails
  node -e 'const s=JSON.parse(require("fs").readFileSync(process.argv[1],"utf8"));
    if(!["held","active"].includes(s.phase)||!/^\d+$/.test(String(s.epoch))||!/^([0-9a-f]{64}|none)$/.test(String(s.manifest_sha256)))process.exit(1);
    console.log(s.phase,s.epoch,s.manifest_sha256,s.owner||"-")' "$STATE" 2>/dev/null
}
state_put() {   # <phase> <epoch> <manifest> [owner]: atomic, durable
  local tmp="$STATE.tmp.$$" owner=""
  [ -n "${4:-}" ] && owner=",\"owner\":\"$4\""
  printf '{"epoch":%s,"phase":"%s","manifest_sha256":"%s"%s}\n' "$2" "$1" "$3" "$owner" > "$tmp" && sync "$tmp" 2>/dev/null; mv -f "$tmp" "$STATE" && sync
}
token_ok() { [[ "${1:-}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]]; }
# start time of a live process (empty when it exited; a zombie has exited and awaits only its parent's reap)
starttime() {
  if [ -r "/proc/$1/stat" ]; then sed 's/^.*) //' "/proc/$1/stat" | awk '$1 != "Z" {print $20}'
  else ps -o stat=,lstart= -p "$1" 2>/dev/null | awk '$1 !~ /^Z/ {$1=""; print}'; fi
}
held() { echo "dispatch: trending release held ($1); nothing was started or sent, retry later" >&2; exit 75; }

admit() {
  exec 9<>"$LOCK" || held "lock unavailable"
  flock -s -w 20 9 || held "release step in progress"
  local s; s=$(state_get) || held "release state missing or malformed"
  set -- $s
  [ "$1" = active ] || held "phase $1"
  export TRENDING_LEASE=1 TRENDING_RELEASE_EPOCH="$2" TRENDING_LEASE_FD=9
}

drain() {   # [timeout seconds]
  local limit=${1:-180} end p snap=""
  end=$(( $(date +%s) + limit ))
  # snapshot every pre-hold daemon/sender/watchdog by pid + start time; later guarded starts are refused anyway
  for p in $(pgrep -f "$TG/(alert/(alertd|send)\\.js|alert/watchdog\\.sh)" || true); do
    [ "$p" = $$ ] || snap="$snap $p"
  done
  local starts=""; for p in $snap; do starts="$starts $p=$(starttime "$p" | tr ' ' '_')"; done
  # alertd sleeps between passes; stop it only while no sender of its flush is running
  while :; do
    if ! pgrep -f "$TG/alert/send\.js" >/dev/null; then pkill -TERM -f "^node $TG/alert/alertd\.js" || true; break; fi
    [ "$(date +%s)" -ge "$end" ] && { echo "drain: a sender is still running" >&2; return 75; }
    sleep 1
  done
  local e; for e in $starts; do
    p=${e%%=*}
    while [ -n "$(starttime "$p")" ] && [ "$(starttime "$p" | tr ' ' '_')" = "${e#*=}" ]; do
      [ "$(date +%s)" -ge "$end" ] && { echo "drain: pre-hold process still running: $(ps -o pid=,args= -p "$p")" >&2; return 75; }
      sleep 1
    done
  done
  exec 8<>"$LOCK" && flock -x -w $(( end - $(date +%s) > 1 ? end - $(date +%s) : 1 )) 8 || { echo "drain: an admitted lease is still held" >&2; return 75; }
  flock -u 8; echo "drained"
}

exclusive() {   # [token]: rest of the step holds the release lock + alertd singleton lock, on a hold owned by token
  exec 8<>"$LOCK"; flock -x -w 30 8 || { echo "release: lease busy, drain first" >&2; exit 75; }
  exec 7<>"$TG/data/alertd.lock"; flock -x -w 30 7 || { echo "release: alertd still running, drain first" >&2; exit 75; }
  local s; s=$(state_get) || { echo "release: state missing" >&2; exit 75; }
  set -- $s; [ "$1" = held ] || { echo "release: not held" >&2; exit 2; }
  if [ -n "${OWNER_REQUIRED:-}" ] && [ "$4" != "$OWNER_REQUIRED" ]; then echo "release: held by another run ($4)" >&2; exit 3; fi
}

case "${1:-}" in
  alertd) admit; exec node "$TG/alert/alertd.js" ;;
  send) shift; admit; exec node "$TG/alert/send.js" "$@" ;;
  release)
    case "${2:-}" in
      hold)
        tok=${3:-}; token_ok "$tok" || { echo "hold: run token required" >&2; exit 2; }
        exec 6<>"$LOCK.hold"; flock -x -w 30 6 || exit 75
        s=$(state_get) && set -- $s || set -- none 0 none -
        if [ "$1" = held ] && [ "$4" != - ] && [ "$4" != "$tok" ]; then echo "hold: already held by run $4 (finish it or takeover)" >&2; exit 3; fi
        state_put held "$2" "$3" "$tok"; rm -f "$VALID"; sync; echo "held (epoch $2, run $tok)" ;;
      takeover)
        old=${3:-} new=${4:-}; token_ok "$old" && token_ok "$new" || { echo "takeover: old and new run tokens required" >&2; exit 2; }
        exec 6<>"$LOCK.hold"; flock -x -w 30 6 || exit 75
        s=$(state_get) && set -- $s || { echo "takeover: no release state" >&2; exit 2; }
        [ "$1" = held ] && [ "$4" = "$old" ] || { echo "takeover: not held by $old" >&2; exit 3; }
        state_put held "$2" "$3" "$new"; rm -f "$VALID"; sync; echo "held (epoch $2, run $new)" ;;
      drain)
        tok=${3:-} limit=${4:-180}; s=$(state_get) && set -- $s
        [ "${1:-}" = held ] && [ "${4:-}" = "$tok" ] || { echo "drain: not held by run $tok" >&2; exit 2; }
        drain "$limit" || exit 75 ;;
      install)
        tok=${3:-} stage=${4:-}; shift 4 2>/dev/null || { echo "install: token, stage and files required" >&2; exit 2; }
        token_ok "$tok" && [ -d "$stage" ] && [ $# -gt 0 ] || { echo "install: token, stage and files required" >&2; exit 2; }
        OWNER_REQUIRED=$tok exclusive
        ws=$(dirname "$TG")
        for f in "$@"; do
          case "$f" in tg/*) ;; *) echo "install: $f is outside tg/" >&2; exit 2 ;; esac
          [ -f "$stage/$f" ] || { echo "install: $stage/$f missing" >&2; exit 3; }
        done
        for f in "$@"; do mkdir -p "$ws/$(dirname "$f")" && mv -f "$stage/$f" "$ws/$f" || exit 3; done
        sync; echo "installed $#" ;;
      migrate)
        tok=${3:-}; token_ok "$tok" || { echo "migrate: run token required" >&2; exit 2; }
        OWNER_REQUIRED=$tok exclusive
        anon=$(find "$TG/alert/outbox" -maxdepth 1 -name '*.html' 2>/dev/null | wc -l)
        [ "$anon" -eq 0 ] || { echo "migrate: $anon anonymous outbox file(s) need an exact disposition first" >&2; exit 3; }
        node -e 'const L=require(process.argv[1]); const db=L.openDb(); L.migrate(db); L.migrate(db);' "$TG/alert/ledger.js" || exit 3
        node "$TG/alert/ledger.js" anchors --apply || { echo "migrate: anchor conflicts, see report" >&2; exit 3; }
        m=$(manifest); [[ "$m" =~ ^[0-9a-f]{64}$ ]] || { echo "migrate: cannot hash the trending files" >&2; exit 3; }
        printf '{"manifest_sha256":"%s"}\n' "$m" > "$VALID.tmp" && mv -f "$VALID.tmp" "$VALID" && sync
        echo "migrated (manifest $m)" ;;
      reopen)
        sha=${3:-}; [[ "$sha" =~ ^[0-9a-f]{64}$ ]] || { echo "reopen: manifest sha256 required" >&2; exit 2; }
        exclusive; read -r _ epoch _ _ <<< "$(state_get)"; set -- held "$epoch"
        m=$(manifest)
        [ "$m" = "$sha" ] || { echo "reopen: live trending files do not match manifest $sha" >&2; exit 3; }
        node -e 'process.exit(JSON.parse(require("fs").readFileSync(process.argv[1],"utf8")).manifest_sha256===process.argv[2]?0:1)' "$VALID" "$sha" 2>/dev/null \
          || { echo "reopen: no successful migrate/inventory for this manifest since the hold" >&2; exit 3; }
        node -e 'const L=require(process.argv[1]); const db=L.openDb();
          const cols=db.prepare("pragma table_info(stories)").all().map(c=>c.name);
          if(!["tg_message_id","last_render_sha","edit_dead"].every(c=>cols.includes(c))) { console.error("reopen: schema not migrated"); process.exit(3); }
          const live=db.prepare("select k,v from alertd_state where k like ?").all("deliv:%").filter(r=>JSON.parse(r.v).claim);
          if(live.length) { console.error("reopen: unresolved delivery claims: "+live.map(r=>r.k).join(" ")); process.exit(3); }' "$TG/alert/ledger.js" || exit 3
        state_put active $(( $2 + 1 )) "$sha"
        flock -u 7; flock -u 8
        setsid "$TG/alert/watchdog.sh" </dev/null >/dev/null 2>&1
        echo "active (epoch $(( $2 + 1 )))" ;;
      status) state_get || echo "no release state" ;;
      *) echo "usage: dispatch.sh release hold|drain|install|migrate|reopen|takeover|status" >&2; exit 2 ;;
    esac ;;
  *) echo "dispatch: unknown entrypoint" >&2; exit 2 ;;
esac
