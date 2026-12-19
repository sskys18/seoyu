#!/bin/bash
# push.sh: launchd job io.seoyu.inventory-push (every 6 h and at load). Collects this Mac's software inventory
# (mac/inventory/collect.py: app, Chromium and Homebrew versions only) and sends it to gajae-way on OCI over a key
# whose forced command is oci-gajaeway/ops/inventory-recv.sh (replaces data/inventory/mac.json, nothing else).
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
STATE=$ROOT/evidence/ops/inventory; mkdir -p "$STATE"
/opt/homebrew/bin/python3 "$ROOT/mac/inventory/collect.py" > "$STATE/mac.json"
SSH_TARGET=$(jq -er '.oci_ssh_target' "$SEOYU_PROFILE")
res=$(ssh -i "$HOME/.ssh/gajaeway_inventory_push" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 -T \
  "$SSH_TARGET" < "$STATE/mac.json")
echo "$(date +%FT%T%z) bytes=$(wc -c < "$STATE/mac.json" | tr -d ' ') $res"
