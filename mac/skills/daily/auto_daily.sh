#!/bin/bash
exec /usr/bin/python3 - "$0" "$@" <<'PY'
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import sys
from datetime import datetime, timezone

runtime = Path(os.environ["SEOYU_ROOT"]) / "var/knowledge/runtime"
lock = os.open(runtime / "daily.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
try:
    if not stat.S_ISREG(os.fstat(lock).st_mode):
        raise RuntimeError("Daily lock is not a regular file")
    fcntl.flock(lock, fcntl.LOCK_EX)
    opened, named = os.fstat(lock), os.lstat(runtime / "daily.lock")
    if not stat.S_ISREG(named.st_mode) or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
        raise RuntimeError("Daily lock path changed")
    if os.path.lexists(runtime / "release-hold.json"):
        fd = os.open(runtime / "daily-hold.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise RuntimeError("Daily hold log is not a regular file")
            os.write(fd, f"{datetime.now(timezone.utc).isoformat()} daily deferred: release hold\n".encode())
        finally:
            os.close(fd)
        sys.exit(0)
    script = Path(sys.argv[1])
    _, marker, body = script.read_text(encoding="utf-8").partition("\n# DAILY_RUN_BODY\n")
    if not marker:
        raise RuntimeError("Daily run body is missing")
    result = subprocess.run(["/bin/bash", "-c", body, str(script), *sys.argv[2:]], pass_fds=(lock,))
    sys.exit(result.returncode)
finally:
    os.close(lock)
PY
# DAILY_RUN_BODY
# launchd entry: 06:00, 12:05 retry, and at login/boot.
# Runs these jobs in sequence, each at most once per KST day, and reports them to the owner DM (owner 2026-12-11, no forum):
#   1. the automated daily (/skill:daily AUTOMATED_DAILY=1)
#   2. the update skill (/skill:update AUTOMATED_UPDATE=1: Mole, herdr, herdr-web-ui, system packages, GJC; 72h cooldown;
#      the agent runs and repairs the updater)
#   3. the mo skill (/skill:mo AUTOMATED_MO=1, what `gjc -m` runs: Mole cache cleanup and a du audit, report only for big items)
#   4. kernel_watch.sh: read-only CVE-2026-98432 kernel status of our Linux servers (temporary)
# Jobs 1-3 are reported together in one [데일리] message right after the first run of the day; a failed job is marked
# in it and the title ends `· critical`. When a later trigger
# (12:05 or login) completes the failed jobs, one short `· resolved` follow-up is posted. Sequential on purpose: the update reinstalls GJC, which must
# not happen under the running daily. A failed job is retried on the next trigger; a report is resent until Telegram
# accepts it.
set -uo pipefail
export PATH="$HOME/.bun/bin:$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
V="$HOME/Documents/Personal-Vault"
D="$V/.gjc/evidence/daily-auto"; mkdir -p "$D"
U="$HOME/.gjc/evidence/update-auto"; mkdir -p "$U"
MO="$HOME/.gjc/evidence/mo-auto"; mkdir -p "$MO"
TODAY=$(TZ=Asia/Seoul date +%y%m%d); HOUR=$((10#$(TZ=Asia/Seoul date +%H)))
REPORT_DATE=$(python3 -c 'from datetime import datetime, timedelta; import sys; print((datetime.strptime(sys.argv[1], "%y%m%d") - timedelta(days=1)).strftime("%y%m%d"))' "$TODAY")
LOG="$D/$TODAY.log"; LOCK="$D/lock"
: "${SEOYU_PROFILE:?SEOYU_PROFILE is required}"
: "${SEOYU_ROOT:?SEOYU_ROOT is required}"
CHAT=$(jq -er '.owner_chat_id' "$SEOYU_PROFILE") || { echo "owner_chat_id profile key is required" >&2; exit 1; }
OCI_SSH_TARGET=$(jq -er '.oci_ssh_target' "$SEOYU_PROFILE") || { echo "oci_ssh_target profile key is required" >&2; exit 1; }
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }
tg() {  # tg <text> [html]; returns the Telegram response body
  local token; token=$(security find-generic-password -s seoyu-ops-bot -w 2>/dev/null) || { log "no bot token in keychain"; return 1; }
  /usr/bin/curl -fsS -m 20 "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=${CHAT}" --data-urlencode "text=$1" --data-urlencode "disable_web_page_preview=true" ${2:+--data-urlencode "parse_mode=HTML"}
}
deliver() {  # deliver <name> <marker> <text> [critical] [html]: persist the acknowledged message identity before the marker
  local response
  response=$(tg "$3" "${5:-}") || { log "$1 telegram delivery unconfirmed"; return 0; }
  if printf '%s' "$response" | python3 -c '
import json, os, sys, tempfile
path, chat, critical, date = sys.argv[1:]
data = json.load(sys.stdin)
result = data.get("result", {})
if data.get("ok") is not True or result.get("chat", {}).get("id") != int(chat) or result.get("message_thread_id") is not None or type(result.get("message_id")) is not int:
    raise SystemExit(1)
receipt = {"chat_id": int(chat), "thread_id": None, "critical": critical == "critical", "message_id": result["message_id"], "date": date}
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".delivery-")
with os.fdopen(fd, "w") as stream:
    json.dump(receipt, stream, sort_keys=True)
    stream.flush()
    os.fsync(stream.fileno())
os.replace(tmp, path)
fd = os.open(os.path.dirname(path), os.O_RDONLY)
try: os.fsync(fd)
finally: os.close(fd)
' "$2.receipt.json" "$CHAT" "${4:-}" "$TODAY"; then
    touch "$2"
    log "$1 telegram acknowledged"
  else
    log "$1 telegram delivery unconfirmed"
  fi
  return 0
}
delivery_confirmed() {
  python3 -c '
import json, os, stat, sys
path, chat, date = sys.argv[1:]
try:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode): raise ValueError()
        value = json.load(stream)
    assert value.get("date") == date and value.get("chat_id") == int(chat)
    assert value.get("thread_id") is None
    assert type(value.get("message_id")) is int and value["message_id"] > 0
except (OSError, ValueError, TypeError, AssertionError):
    raise SystemExit(1)
' "$1" "$CHAT" "$TODAY"
}
# update and mo run from the agent repo so their sessions file under Workflow (owner 2026-12-05), not home/_tooling
AGENT_REPO="$SEOYU_ROOT"
agent() {  # agent <cwd> <log> <prompt> [extra gjc args...]: one headless gjc run, at most 90 minutes
  local dir=$1 out=$2 prompt=$3; shift 3
  ( cd "$dir" && /usr/bin/perl -e 'alarm shift; exec @ARGV' 5400 gjc "$@" -p --no-pty "$prompt" >> "$out" 2>&1 )
}

SENT="$D/$TODAY.sent"
DAILY_DONE="$D/$TODAY.done"; UPDATE_DONE="$U/$TODAY.done"; MO_DONE="$MO/$TODAY.done"
CLEANUP_DONE="$D/$TODAY.cleanup.done"; CLEANUP_LOG="$D/$TODAY.cleanup.log"
UPDATE_LOG="$U/$TODAY.log"; MO_LOG="$MO/$TODAY.log"
KERNEL_SENT="$D/$TODAY.kernel.sent"
OCI_PUSHED="$D/$TODAY.oci-pushed"; OCI_MARKER="$D/$TODAY.oci.json"
ISO_TODAY=$(TZ=Asia/Seoul date +%F)
# a failed job is still retried after the report went out (12:05, login), until it is done
[ -f "$SENT" ] && [ -f "$KERNEL_SENT" ] && [ -f "$OCI_PUSHED" ] && [ -f "$DAILY_DONE" ] && [ -f "$CLEANUP_DONE" ] && [ -f "$UPDATE_DONE" ] && [ -f "$MO_DONE" ] && exit 0
[ "$HOUR" -lt 6 ] && exit 0                         # boot/login before 06:00: leave it to the 06:00 run
# another run in progress; a lock whose owner died (sleep, power loss, reboot) skips its EXIT trap and is reclaimed
if ! mkdir "$LOCK" 2>/dev/null; then
  LOCK_PID=$(cat "$LOCK/pid" 2>/dev/null)
  [ -n "$LOCK_PID" ] && ps -p "$LOCK_PID" -o command= 2>/dev/null | grep -q auto_daily && exit 0
  log "reclaiming stale lock (pid ${LOCK_PID:-none})"
  rm -rf "$LOCK"; mkdir "$LOCK" 2>/dev/null || exit 0
fi
echo $$ > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT
for i in $(seq 1 30); do /usr/bin/curl -s -m 5 -o /dev/null https://api.github.com && break; sleep 10; done   # network after wake

# 1. daily
SUM="$V/.gjc/evidence/daily-$TODAY/summary.txt"
if [ ! -f "$DAILY_DONE" ]; then
  log "daily start"
  agent "$V" "$LOG" "/skill:daily AUTOMATED_DAILY=1. Run the full daily for today in automated mode (section 7 of the skill): collect, freeze one snapshot, render it with scripts/render_daily.py using config.json's pinned runtime/vault binding and canonical Core guarded apply, refresh efforts, verify and lint. Never write final notes directly or send Telegram from the skill; this wrapper alone delivers the automated summary. Stage, commit and push only this run's own outputs under Calendar/ and Efforts/; never stage Atlas, migration, source/config files or other user work. Write the summary file."
  RC=$?
  STATUS=$(head -n 1 "$SUM" 2>/dev/null)
  log "daily gjc exit $RC, ${STATUS:-no summary}"
  # done only when the skill itself verified the whole run (summary first line); a partial run is retried next trigger
  [ $RC -eq 0 ] && [ "$STATUS" = "STATUS: ok" ] && touch "$DAILY_DONE"
fi

# 2. update: always the agent (/skill:update, automated mode), so a failure the updater scripts cannot detect or
# fix is still diagnosed and repaired in the same run (owner 2026-11-02; a script-only check skipped the agent
# whenever it saw nothing to do)
USUM="$U/$TODAY/summary.txt"
if [ ! -f "$UPDATE_DONE" ]; then
  log "update agent start"
  mkdir -p "$U/$TODAY"; rm -f "$USUM"
  echo "=== $(date '+%F %T') agent run" >> "$UPDATE_LOG"
  agent "$AGENT_REPO" "$UPDATE_LOG" "/skill:update AUTOMATED_UPDATE=1. Update Mole, herdr, herdr-web-ui, every other package manager (system) and GJC with the 72h cooldown in automated mode (section \"Automated run\" of the skill): run the updater, repair and rebase any failed patch, verify, and write the summary file." --allow-home
  RC=$?
  log "update agent exit $RC"
  [ $RC -eq 0 ] && [ "$(head -n 1 "$USUM" 2>/dev/null)" = "STATUS: ok" ] && touch "$UPDATE_DONE"
fi

# 3. mo: the same skill `gjc -m` runs, in automated mode (no prompts, no deletions beyond `mo clean`)
MSUM="$MO/$TODAY/summary.txt"
if [ ! -f "$MO_DONE" ]; then
  log "mo agent start"
  mkdir -p "$MO/$TODAY"; rm -f "$MSUM"
  echo "=== $(date '+%F %T') agent run" >> "$MO_LOG"
  agent "$AGENT_REPO" "$MO_LOG" "/skill:mo AUTOMATED_MO=1. Run the mo skill in automated mode (section \"Automated run\" of the skill) and write the summary file." --allow-home
  RC=$?
  log "mo agent exit $RC"
  [ $RC -eq 0 ] && [ "$(head -n 1 "$MSUM" 2>/dev/null)" = "STATUS: ok" ] && touch "$MO_DONE"
fi

# one [데일리] message right after the first run (owner 2026-12-05: waiting for the 12:05 retry was six hours too late);
# a failed job marks it `· critical` so it reaches the DM, and a later retry posts one short follow-up
RENDER="$(dirname "$0")/scripts/render_report.py"
JOBS=("작업 기록=$DAILY_DONE:$SUM:$LOG" "업데이트=$UPDATE_DONE:$USUM:$UPDATE_LOG" "디스크 정리=$MO_DONE:$MSUM:$MO_LOG")
report() { DAILY_REPORT_VAULT="$V" DAILY_REPORT_DATE="$REPORT_DATE" "$SEOYU_ROOT/var/knowledge/runtime/venv/bin/python" "$RENDER" "$@"; }  # HTML report from committed day inputs
daily_verified() { [ -f "$DAILY_DONE" ] && DAILY_REPORT_VAULT="$V" DAILY_REPORT_DATE="$REPORT_DATE" "$SEOYU_ROOT/var/knowledge/runtime/venv/bin/python" "$RENDER" --check-daily; }
if [ ! -f "$SENT" ] && delivery_confirmed "$SENT.receipt.json"; then
  if [ "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("critical") is True)' "$SENT.receipt.json")" = True ]; then
    printf '%s\n' 'critical' > "$SENT"
  else
    touch "$SENT"
  fi
fi
if [ ! -f "$SENT" ] && [ ! -f "$SENT.receipt.json" ]; then
  {
    REPORT_TITLE="[데일리] $(TZ=Asia/Seoul date +%m/%d)"
    # a failed job needs the owner: ops/FORMAT.md `critical`
    { daily_verified && [ -f "$UPDATE_DONE" ] && [ -f "$MO_DONE" ]; } || REPORT_TITLE="$REPORT_TITLE · critical"
    if [ -f "$SUM" ] && grep -q 'source_hash_mismatch' "$SUM"; then
      REPORT_TITLE='[데일리] knowledge 런타임 불일치, ops/deploy.sh mac-knowledge 필요 · critical'
    fi
    if REPORT_BODY=$(report "$REPORT_TITLE" "${JOBS[@]}"); then
      case "$REPORT_BODY" in *critical*) REPORT_TITLE="$REPORT_TITLE · critical";; esac
      # macOS /bin/bash 3.2 cannot parse a case statement inside $(...), so classify beforehand
      REPORT_LEVEL=
      case "$REPORT_TITLE" in *critical*|Daily\ 실패*) REPORT_LEVEL=critical;; esac
      deliver daily "$SENT" "$REPORT_BODY" "$REPORT_LEVEL" html
    else
      log "daily report rendering failed"
    fi
    [ -f "$SENT" ] && echo "$REPORT_TITLE" > "$SENT"   # the retry follow-up below reads whether this one was critical
  }
elif daily_verified && [ -f "$UPDATE_DONE" ] && [ -f "$MO_DONE" ] && [ ! -f "$D/$TODAY.retry.sent" ] \
    && grep -q "critical" "$SENT" 2>/dev/null; then
  if REPORT_BODY=$(report "[데일리] $(TZ=Asia/Seoul date +%m/%d) 재시도 완료 · resolved" "${JOBS[0]}"); then
    deliver retry "$D/$TODAY.retry.sent" "$REPORT_BODY" "" html
  else
    log "retry report rendering failed"
  fi
fi

# Push one KST-dated completion marker through the existing inventory forced-command key. If the report was already
# delivered but this push failed, the next launchd trigger retries only the marker.
if [ -f "$SENT" ] && [ ! -f "$OCI_PUSHED" ] && delivery_confirmed "$SENT.receipt.json"; then
  DAILY_STATUS=failed
  if daily_verified; then DAILY_STATUS=ok; fi
  python3 - "$ISO_TODAY" "$DAILY_STATUS" "$UPDATE_DONE" "$MO_DONE" > "$OCI_MARKER" <<'PY'
import json, os, sys
date, daily, *done = sys.argv[1:]
jobs = {"daily": daily, **{name: "ok" if os.path.isfile(path) else "failed" for name, path in zip(("update", "mo"), done)}}
print(json.dumps({"kind": "daily-completion", "date": date, "jobs": jobs}, separators=(",", ":")))
PY
  if /usr/bin/ssh -i "$HOME/.ssh/gajaeway_inventory_push" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 -T \
      "$OCI_SSH_TARGET" < "$OCI_MARKER" >> "$LOG" 2>&1; then
    touch "$OCI_PUSHED"
    log "OCI daily completion marker stored"
  else
    log "OCI daily completion marker push failed"
  fi
fi

# 4. kernel CVE watch: read-only; resent on the next trigger until Telegram accepts it
if [ ! -f "$KERNEL_SENT" ]; then
  KREPORT=$(/usr/bin/perl -e 'alarm shift; exec @ARGV' 300 bash "$HOME/.gjc/skills/daily/kernel_watch.sh" 2>&1); KRC=$?
  log "kernel watch exit $KRC"
  deliver kernel "$KERNEL_SENT" "$KREPORT"
fi

# Audit after Daily and its report, independently retried without delaying the report.
if [ -f "$DAILY_DONE" ] && [ ! -f "$CLEANUP_DONE" ]; then
  CLEANUP_SUM="$D/$TODAY.cleanup.$$.summary"
  # Daily's commit invalidates the index; rebuild it once here so the audit's parallel searches do not each wait
  # out a full re-projection on the writer lock
  /usr/bin/perl -e 'alarm shift; exec @ARGV' 900 "$SEOYU_ROOT/var/knowledge/runtime/bin/knowledge" refresh --json > /dev/null 2>> "$LOG"
  log "knowledge refresh exit $?"
  log "vault cleanup start"
  agent "$V" "$CLEANUP_LOG" "/skill:vault-cleanup. Run the documented read-only audit only after the completed Daily. Never edit, move, stage, commit, push or send messages. Write an audit summary to $CLEANUP_SUM, with first line exactly STATUS: ok only after all required audit steps succeed; otherwise STATUS: partial."
  RC=$?
  log "vault cleanup exit $RC"
  [ $RC -eq 0 ] && [ "$(head -n 1 "$CLEANUP_SUM" 2>/dev/null)" = "STATUS: ok" ] && touch "$CLEANUP_DONE"
fi
