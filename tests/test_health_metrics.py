"""Health metrics for gajae-way webhook and monitor events."""

import datetime
import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "oci-gajaeway/ops/health-metrics.py"
spec = importlib.util.spec_from_file_location("health_metrics", SRC)
hm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hm)

NOW = 1_796_262_000.0  # 2026-12-03T01:40:00Z
RECENT = "2026-12-03T01:25:00.000Z"
OLD = "2026-12-02T20:00:00.000Z"


class GatewayWebhookFailures(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "gateway.db"
        with sqlite3.connect(self.db) as db:
            db.executescript(
                """
                CREATE TABLE monitors (monitor_id TEXT, name TEXT, trigger_json TEXT);
                CREATE TABLE monitor_events (event_id TEXT, monitor_id TEXT, stage TEXT);
                CREATE TABLE monitor_failures (event_id TEXT, failed_at TEXT);
                INSERT INTO monitors VALUES ('g','gmail-push','{"kind":"webhook"}'),
                                            ('h','health-check','{"kind":"webhook"}'),
                                            ('a','ops-alert','{"kind":"webhook"}'),
                                            ('c','digest','{"kind":"cron"}');
                """
            )

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, event, monitor, stage, *failed_at):
        with sqlite3.connect(self.db) as db:
            monitor_id, = db.execute("SELECT monitor_id FROM monitors WHERE name=?", (monitor,)).fetchone()
            db.execute("INSERT INTO monitor_events VALUES (?,?,?)", (event, monitor_id, stage))
            db.executemany("INSERT INTO monitor_failures VALUES (?,?)", [(event, stamp) for stamp in failed_at])

    def counts(self):
        return hm.gateway_webhook_failures(NOW, self.db)

    def test_recovered_and_retrying_events_do_not_count(self):
        self.add("recovered", "gmail-push", "authored_no_delivery", RECENT, RECENT)
        self.add("delivered", "health-check", "delivered", RECENT)
        self.add("retrying", "gmail-push", "failed", RECENT)
        self.assertEqual(self.counts(), {"gmail-push": 0, "health-check": 0})

    def test_recent_terminal_failures_count_once_per_event(self):
        self.add("failed", "gmail-push", "failed_no_retry", RECENT, RECENT, RECENT)
        self.add("old", "health-check", "failed_no_retry", OLD)
        self.assertEqual(self.counts(), {"gmail-push": 1, "health-check": 0})

    def test_alert_and_cron_monitors_are_excluded(self):
        self.add("alert", "ops-alert", "failed_no_retry", RECENT)
        self.add("cron", "digest", "failed_no_retry", RECENT)
        self.assertEqual(set(self.counts()), {"gmail-push", "health-check"})


class MonitorMetricsTests(unittest.TestCase):
    def test_service_list_is_gajaeway(self):
        self.assertEqual(
            hm.USER_SERVICES,
            ("gajaeway-broker", "gajaeway-gateway", "gajaeway-adapter-telegram", "youtube-sync"),
        )

    def test_monitor_stages_skip_disabled_and_old_events(self):
        now = datetime.datetime(2026, 12, 3, 12, tzinfo=datetime.timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gateway.db"
            with sqlite3.connect(path) as db:
                db.executescript(
                    """
                    CREATE TABLE monitors (monitor_id TEXT, name TEXT, enabled INT);
                    CREATE TABLE monitor_events (event_id TEXT, monitor_id TEXT, stage TEXT, fired_at TEXT);
                    INSERT INTO monitors VALUES ('a','sources-stars',1),('b','old',0),('c','never',1);
                    INSERT INTO monitor_events VALUES
                      ('1','a','delivered','2026-12-03T08:00:00.000Z'),
                      ('2','a','failed_no_retry','2026-12-03T09:00:00.000Z'),
                      ('3','a','delivered','2026-12-01T08:00:00.000Z'),
                      ('4','b','delivered','2026-12-03T08:00:00.000Z');
                    """
                )
            counts, last_ok = hm.monitor_stages(now, path)
        self.assertEqual(counts, {("sources-stars", "delivered"): 1,
                                  ("sources-stars", "failed_no_retry"): 1})
        self.assertEqual(last_ok["sources-stars"], datetime.datetime(
            2026, 12, 3, 8, tzinfo=datetime.timezone.utc).timestamp())
        self.assertEqual(last_ok["never"], 0.0)
        self.assertNotIn("old", last_ok)


if __name__ == "__main__":
    unittest.main()
