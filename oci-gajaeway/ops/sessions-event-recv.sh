#!/bin/bash
# Forced command for the Mac Herdr event listener. Filter watched events, then POST only the JSON payload.
# A listener heartbeat updates a separate freshness file and never wakes the owner-DM monitor.
set -euo pipefail
D=$(dirname "$0")
TOKEN_FILE="$HOME/.gajaeway/secrets/sessions-event-webhook.token"
HOOK="http://127.0.0.1:8791/hook/9848794b-4eb8-4af4-8f91-35351dcc9cce"

raw=$(head -c 4097)
if [ "$raw" = '{"kind":"heartbeat"}' ]; then
  SIGNAL_DIR=$HOME/.gajaeway/workspace/data/mac-signals
  mkdir -p "$SIGNAL_DIR"; touch "$SIGNAL_DIR/sessions-events"
  exit 0
fi
payload=$(printf '%s' "$raw" | python3 "$D/sessions.py" event)
[ -n "$payload" ] || exit 0
[ -r "$TOKEN_FILE" ] || { echo "webhook credential unavailable" >&2; exit 1; }
IFS= read -r token < "$TOKEN_FILE"
[ -n "$token" ] || { echo "webhook credential is empty" >&2; exit 1; }

code=$(printf 'header = "Authorization: Bearer %s"\nheader = "Content-Type: application/json"\n' "$token" |
  curl --config - --silent --show-error --fail --connect-timeout 3 --max-time 15 \
    --output /dev/null --write-out '%{http_code}' --data-binary "$payload" "$HOOK")
[ "$code" = 202 ] || { echo "webhook returned HTTP $code" >&2; exit 1; }
