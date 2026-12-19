#!/bin/bash
# push.sh: launchd job io.seoyu.efforts-usage (every 60 min and at load). Builds one ai-work record and sends it to
# gajae-way on OCI over a key whose forced command is oci-gajaeway/ops/ai-work-recv.sh (merge + re-render /usage/).
#  - sessions: mac/ai-work/sessions.py (GJC, Codex, Claude sessions of the last 8 days; metadata only).
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
STATE=$ROOT/evidence/ops/ai-work; mkdir -p "$STATE"
PY=/opt/homebrew/bin/python3
now=$(date +%s)
log() { echo "$(date +%FT%T%z) $*"; }

"$PY" "$ROOT/mac/ai-work/sessions.py" 8 > "$STATE/sessions.jsonl"

"$PY" - "$now" "$STATE/sessions.jsonl" > "$STATE/record.json" <<'PY'
import json, sys
print(json.dumps({"collected": int(sys.argv[1]),
                  "sessions": [json.loads(l) for l in open(sys.argv[2]) if l.strip()]}, ensure_ascii=False))
PY
SSH_TARGET=$(jq -er '.oci_ssh_target' "$SEOYU_PROFILE")
res=$(ssh -i "$HOME/.ssh/gajaeway_ai_work_push" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 -T \
  "$SSH_TARGET" < "$STATE/record.json")
log "sessions=$(grep -c '' "$STATE/sessions.jsonl") $res"
