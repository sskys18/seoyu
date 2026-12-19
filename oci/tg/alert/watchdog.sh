#!/bin/bash
# Only launcher for alertd.js: flock on data/alertd.lock is held for alertd's whole lifetime, and alert/dispatch.sh
# admits it only under an active trending release (a held release keeps alertd stopped; exit 75 is logged).
cd /workspace/tg || exit 1
flock -n data/alertd.lock true || exit 0   # already running
echo "$(date -Is) watchdog: starting alertd" >> data/alert.log
setsid nohup flock -n data/alertd.lock /workspace/tg/alert/dispatch.sh alertd >> data/alert.log 2>&1 < /dev/null &
