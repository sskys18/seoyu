#!/usr/bin/env bash
# OCI cron (owner 2026-11-06): retry pending capture/compile/receipts, then fast-forward the writer vault; alert on failure only.
set -uo pipefail
PENDING_DIR=/workspace/.gjc/knowledge/receipts/pending
SYNCED_DIR=/workspace/.gjc/knowledge/receipts/synced
BLOCKED_DIR=/workspace/.gjc/knowledge/receipts/blocked
SYNC=/home/ubuntu/.gajaeway/workspace/knowledge/vault-pipeline/sync.sh
LOG=/workspace/tg/data/vault-sync.log
SENDER=/workspace/tg/alert/send.js
KNOWLEDGE=/workspace/opt/knowledge/bin/knowledge

if [ -L /workspace/opt/knowledge/capture.lock ]; then
  printf '%s\n' 'capture sync refused: unsafe capture lock' >&2
  exit 1
fi
exec 9>>/workspace/opt/knowledge/capture.lock
flock -x 9 || exit 1
if [ -e /workspace/opt/knowledge/release-hold.json ] || [ -L /workspace/opt/knowledge/release-hold.json ]; then
  printf '%s\n' 'capture sync refused: release held' >&2
  printf '%s\n' "$(date -Is) capture sync refused: release held" >> "$LOG"
  exit 1
fi

FAILED=0   # any failure in this run; the exit status, independent of whether the alert was delivered
report() {
  [ "$RC" -eq 0 ] || FAILED=1
  echo "$(date -Is) rc=$RC $(printf "%s" "$OUT" | tail -1)" >> "$LOG"
  if [ "$RC" -ne 0 ]; then
    ESC=$(printf "%s" "$OUT" | tail -15 | sed -e "s/&/\&amp;/g" -e "s/</\&lt;/g" -e "s/>/\&gt;/g")
    printf "<b>[Vault]</b>\ncapture sync 실패 (rc=%s)\n\n<b>상세</b>\n<blockquote expandable>%s</blockquote>" "$RC" "$ESC" | node "$SENDER" msg >/dev/null
  fi
}

if [ "$#" -ne 0 ]; then
  OUT="usage: capture-sync.sh"
  RC=2
  report
  exit "$RC"
fi

if ! mkdir -p "$SYNCED_DIR" "$BLOCKED_DIR"; then
  OUT="could not create receipt directories: $SYNCED_DIR $BLOCKED_DIR"
  RC=1
  report
  exit "$RC"
fi

export LC_ALL=C
shopt -s nullglob
receipts=("$PENDING_DIR"/*.json)
for receipt in ${receipts[@]+"${receipts[@]}"}; do
  [[ "$receipt" == *.json.sync-*.json ]] && continue
  [[ -f "$receipt" && ! -L "$receipt" ]] || continue
  # A blocked write is never synced; its writer already reported it. Park it so it does not alert every run.
  state=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("write_state", ""))' "$receipt" 2>/dev/null)
  if [ "$state" = blocked ]; then
    if mv -- "$receipt" "$BLOCKED_DIR/"; then
      echo "$(date -Is) rc=0 parked blocked receipt $(basename "$receipt")" >> "$LOG"
    else
      OUT="could not park blocked receipt: $receipt"; RC=1; report
    fi
    continue
  fi

  OUT=$("$SYNC" --receipt "$receipt" --message "Research: captures" 2>&1)
  RC=$?
  if [ "$RC" -eq 0 ]; then
    sidecars=("${receipt}.sync-"*.json)
    moved=1
    for sidecar in "${sidecars[@]}"; do
      if [ -f "$sidecar" ] && ! mv -- "$sidecar" "$SYNCED_DIR/"; then
        OUT="could not move sync receipt: $sidecar"
        RC=1
        moved=0
        break
      fi
    done
    if [ "$moved" -eq 1 ] && ! mv -- "$receipt" "$SYNCED_DIR/"; then
      OUT="could not move capture receipt: $receipt"
      RC=1
    fi
  fi

  report
done

# Keep the writer vault current with origin (Mac Daily, migration, owner edits) even when nothing is pending, so
# search and the nightly compile read the published vault. `knowledge pull` fast-forwards only, under the sync lease
# of an active release; a blocked release, dirty or diverged vault is reported, never overwritten.
OUT=$("$KNOWLEDGE" pull 2>&1)
RC=$?
if [ "$RC" -ne 0 ]; then
  OUT=$(printf '%s\nvault fast-forward failed; local vault left unchanged' "$OUT")
  report
fi
exit "$FAILED"
