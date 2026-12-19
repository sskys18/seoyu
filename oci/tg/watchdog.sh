#!/bin/bash
# Only launcher for collector.js. flock -n on data/collector.lock is held for the collector's whole lifetime.
# A collector whose 10-minute heartbeat is older than 25 minutes is hung (11-14): kill it and start a new one.
cd /workspace/tg || exit 1
[ -f data/AUTH_FATAL ] && { echo "$(date -Is) watchdog: AUTH_FATAL present, not starting" >> data/collector.log; exit 0; }
if ! flock -n data/collector.lock true; then
  # a fresh start counts as a beat until its first heartbeat 10 minutes later
  last=$(grep -aE ' heartbeat |watchdog: starting collector' data/collector.log | tail -1 | cut -d' ' -f1)
  age=$(( $(date +%s) - $(date -d "$last" +%s 2>/dev/null || echo 0) ))
  [ "$age" -le 1500 ] && exit 0   # alive
  echo "$(date -Is) watchdog: heartbeat ${age}s old, killing hung collector" >> data/collector.log
  pkill -f '^node /workspace/tg/collector.js' || true
  for _ in $(seq 30); do flock -n data/collector.lock true && break; sleep 1; done
  flock -n data/collector.lock true || { pkill -9 -f '^node /workspace/tg/collector.js'; sleep 2; }
fi
. ./.env
echo "$(date -Is) watchdog: starting collector" >> data/collector.log
TG_COLLECTOR=1 TG_COLLECTOR_LOCKED=1 setsid nohup flock -n data/collector.lock node /workspace/tg/collector.js >> data/collector.log 2>&1 < /dev/null &
