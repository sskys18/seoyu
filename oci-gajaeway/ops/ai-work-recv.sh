#!/bin/bash
# ai-work-recv.sh: forced command of the Mac's ai-work-push key on OCI. Stores one ai-work record from stdin
# (ai-work-recv.py: validate, merge into data/ai-work.db) and re-renders the blog's /usage/ page (ai-work-page.py).
# Accepts nothing else.
set -euo pipefail
D=$(dirname "$0")
python3 "$D/ai-work-recv.py"
python3 "$D/ai-work-page.py" "$HOME/.gajaeway/workspace/data/ai-work.db" "$HOME/.gajaeway/broker/agent/sessions" \
  "${AI_WORK_PAGE:-/home/ubuntu/quartz-site/usage}"
