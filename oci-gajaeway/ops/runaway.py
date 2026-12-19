#!/usr/bin/env python3
"""Kill agent-spawned search commands that run away (owner 2026-12-03).

A gajae-way session once left `grep -r ... /` running for 40 minutes at 100% of one of the two cores. Every
`grep`, `rg`, `find` or `du` owned by this user that has run longer than LIMIT_S is killed (SIGTERM, then SIGKILL)
and logged; a kill is one Health-worthy line in the log, nothing is sent. Cron runs it every 5 minutes.
"""
import os
import signal
import time
from pathlib import Path

LIMIT_S = 600
NAMES = {'grep', 'rg', 'find', 'du'}
LOG = Path('/home/ubuntu/.gajaeway/workspace/data/runaway.log')
CLK = os.sysconf('SC_CLK_TCK')


def uptime():
    return float(Path('/proc/uptime').read_text().split()[0])


def runaways(proc=Path('/proc'), uid=os.getuid(), now=None):
    now = uptime() if now is None else now
    for d in proc.iterdir():
        if not d.name.isdigit():
            continue
        try:
            if d.stat().st_uid != uid:
                continue
            stat = (d / 'stat').read_text()
            name = stat[stat.index('(') + 1:stat.rindex(')')]
            if name not in NAMES:
                continue
            start = int(stat[stat.rindex(')') + 2:].split()[19]) / CLK
            age = now - start
            if age > LIMIT_S:
                cmd = (d / 'cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace').strip()
                yield int(d.name), int(age), cmd
        except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
            continue


def main():
    found = list(runaways())
    for pid, _, _ in found:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if found:
        time.sleep(3)
    for pid, age, cmd in found:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        with LOG.open('a') as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} killed pid {pid} after {age}s: {cmd[:300]}\n")


if __name__ == '__main__':
    main()
