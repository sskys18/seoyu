#!/bin/bash
# inventory-recv.sh: forced command of the Mac's inventory-push key on OCI. Reads a Mac inventory or the daily
# completion marker and stores it under ~/.gajaeway/workspace/data/inventory/. Accepts nothing else.
set -euo pipefail
D=${INVENTORY_DIR:-$HOME/.gajaeway/workspace/data/inventory}
mkdir -p "$D"; chmod 700 "$D"
tmp=$(mktemp "$D/.mac.XXXXXX")
trap 'rm -f "$tmp"' EXIT
head -c 1000001 > "$tmp"
[ "$(wc -c < "$tmp")" -le 1000000 ] || { echo "rejected: over 1 MB" >&2; exit 2; }
destination=$(python3 - "$tmp" 2>/dev/null <<'PY'
import json, sys
from datetime import date
d = json.load(open(sys.argv[1]))
if d.get("kind") == "daily-completion":
    assert set(d) == {"kind", "date", "jobs"}
    assert isinstance(d["date"], str) and date.fromisoformat(d["date"]).isoformat() == d["date"]
    assert set(d["jobs"]) == {"daily", "update", "mo"}
    assert all(status in ("ok", "failed") for status in d["jobs"].values())
    print("mac-daily.json")
else:
    assert d["host"] == "mac" and isinstance(d["collected"], int)
    assert isinstance(d["os"]["version"], str) and isinstance(d["apps"], list)
    assert all(isinstance(a["name"], str) and isinstance(a["version"], str) for a in d["apps"])
    assert isinstance(d["brew"]["formula"], dict) and isinstance(d["brew"]["cask"], dict)
    print("mac.json")
PY
) || { echo "rejected: not a Mac inventory or daily marker" >&2; exit 2; }
chmod 600 "$tmp"; mv "$tmp" "$D/$destination"
echo "stored $destination"
