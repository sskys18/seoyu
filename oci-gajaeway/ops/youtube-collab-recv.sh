#!/bin/bash
# youtube-collab-recv.sh: forced command of the Mac's youtube-collab key on OCI. Reads YouTube video ids (one per line,
# at most 500) seen in the owner's logged-in subscription feed and hands them to youtube-sync, which queues the ones it
# has never seen (collaboration uploads by channels the owner does not follow). An empty-feed heartbeat only updates its
# freshness marker. Accepts nothing else.
set -euo pipefail
ids=$(head -c 10001 | tr -d '\r')
[ "${#ids}" -le 10000 ] || { echo "rejected: over 10 KB" >&2; exit 2; }
[ -n "$ids" ] || { echo "rejected: empty" >&2; exit 2; }
SIGNALS=$HOME/.gajaeway/workspace/data/mac-signals
if [ "$ids" = "YTCOLLAB-HEARTBEAT" ]; then
  mkdir -p "$SIGNALS"; touch "$SIGNALS/youtube-collab"
  echo "stored youtube-collab heartbeat"
  exit 0
fi
n=0
for id in $ids; do
  [[ $id =~ ^[A-Za-z0-9_-]{11}$ ]] || { echo "rejected: bad id" >&2; exit 2; }
  n=$((n + 1))
done
[ "$n" -le 500 ] || { echo "rejected: over 500 ids" >&2; exit 2; }
/usr/bin/node --no-warnings "$HOME/.gajaeway/workspace/youtube-sync/sync.mjs" enqueue-ids $ids
mkdir -p "$SIGNALS"; touch "$SIGNALS/youtube-collab"
