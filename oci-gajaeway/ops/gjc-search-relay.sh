#!/bin/bash
# gjc-search-relay.sh: forced command of the Mac's gjc-search key on OCI (owner 2026-11-20). The Mac (mac/gjc-search/
# serve.py) polls with `wait`: the oldest request in data/gjc-search/req/ is printed and moved aside, or nothing after
# 25 s; every wait touches data/gjc-search/alive so inbox-triage.py knows the Mac is listening. `reply <id>` stores the
# answer from stdin (at most 2 MB) as data/gjc-search/res/<id>.json. Accepts nothing else.
set -euo pipefail
D=${GJC_SEARCH_DIR:-$HOME/.gajaeway/workspace/data/gjc-search}
mkdir -p "$D/req" "$D/res"; chmod 700 "$D"
read -r verb arg extra <<< "${SSH_ORIGINAL_COMMAND:-}"
case "$verb" in
  wait)
    [ -z "${arg:-}" ] || { echo "usage: wait" >&2; exit 2; }
    for _ in $(seq 25); do
      touch "$D/alive"
      f=$(ls -1tr "$D/req" 2>/dev/null | head -n 1)
      if [ -n "$f" ]; then cat "$D/req/$f"; echo; rm -f "$D/req/$f"; exit 0; fi
      sleep 1
    done ;;
  reply)
    [[ "${arg:-}" =~ ^[0-9a-f]{32}$ && -z "${extra:-}" ]] || { echo "usage: reply <id>" >&2; exit 2; }
    tmp=$(mktemp "$D/res/.$arg.XXXXXX")
    head -c 2000001 > "$tmp"
    [ "$(wc -c < "$tmp")" -le 2000000 ] || { rm -f "$tmp"; echo "rejected: over 2 MB" >&2; exit 2; }
    chmod 600 "$tmp"; mv "$tmp" "$D/res/$arg.json" ;;
  *) echo "usage: wait | reply <id>" >&2; exit 2 ;;
esac
