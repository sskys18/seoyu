#!/usr/bin/env bash
set -euo pipefail
if [ -e /workspace/opt/knowledge/release-hold.json ] || [ -L /workspace/opt/knowledge/release-hold.json ]; then
  printf '%s\n' 'knowledge sync refused: release held' >&2
  printf '%s\n' "$(date -Is) knowledge sync refused: release held" >> /workspace/tg/data/vault-sync.log
  exit 1
fi
exec /workspace/opt/knowledge/bin/knowledge sync "$@"
