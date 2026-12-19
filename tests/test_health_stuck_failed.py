"""ops/health.sh stuck-failed check: only an overlap=skip monitor is blocked by an event left in `failed`."""

import re
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEALTH = ROOT / "oci-gajaeway/ops/health.sh"
SQL = re.search(r'stuck_failed_sql="(.*?)"\n', HEALTH.read_text(), re.S).group(1)
SCRATCH = ROOT / "evidence" / "test-health-stuck-failed"


class StuckFailed(unittest.TestCase):
    def test_queue_monitor_failed_event_is_not_stuck(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as d:
            db = Path(d) / "gateway.db"
            with sqlite3.connect(db) as c:
                c.execute("create table monitors (monitor_id text, name text, overlap text)")
                c.execute("create table monitor_events (event_id text, monitor_id text, stage text, updated_at text)")
                c.executemany("insert into monitors values (?, ?, ?)",
                              [("q", "memory-canonicalize", "queue")])
                c.executemany("insert into monitor_events values (?, ?, ?, ?)",
                              [("4b0ee463", "q", "failed", "2026-12-06T13:53:40.476Z"),
                               ("old-skip", "s", "failed", "2026-12-06T13:53:40.476Z"),
                               ("new-skip", "s", "failed", "2999-01-01T00:00:00.000Z"),
                               ("done-skip", "s", "delivered", "2026-12-06T13:53:40.476Z")])
            out = subprocess.run(["sqlite3", "-readonly", str(db), SQL], capture_output=True, text=True, check=True)


if __name__ == "__main__":
    unittest.main()
