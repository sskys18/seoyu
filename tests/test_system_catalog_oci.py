import importlib.util
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "oci-gajaeway/ops/system_catalog.py"
spec = importlib.util.spec_from_file_location("system_catalog", SOURCE)
catalog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog)

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 13, 17, 59, 30, tzinfo=KST).timestamp()
CRONTAB = "\n".join((
    "*/5 * * * * /usr/bin/python3 /home/ubuntu/.gajaeway/workspace/ops/statuswatch.py",
    "*/7 * * * * /private/unknown/path-marker --secret command-marker",
))


class SystemCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "gateway.db"
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(
                """
                CREATE TABLE monitors (
                    monitor_id TEXT,
                    name TEXT,
                    trigger_json TEXT,
                    enabled INTEGER
                );
                CREATE TABLE monitor_events (
                    event_id TEXT,
                    monitor_id TEXT,
                    stage TEXT,
                    fired_at TEXT
                );
                """
            )
            connection.executemany(
                "INSERT INTO monitors VALUES (?, ?, ?, ?)",
                [
                    (
                        "private-monitor-id-vault",
                        "vault-compile",
                        '{"kind":"cron","schedule":"30 23 * * *","timezone":"Asia/Seoul",'
                        '"route":"private-route-marker","body":"private-trigger-body"}',
                        1,
                    ),
                    (
                        "private-monitor-id-webhook",
                        "sources-research",
                        '{"kind":"webhook","route":"private-webhook-route",'
                        '"credentialFile":"/private/credential-file-marker"}',
                        1,
                    ),
                    (
                        "private-monitor-id-watcher",
                        "ops-inbox",
                        '{"kind":"watcher","root":"/private/watcher-root-marker","debounceMs":2000}',
                        1,
                    ),
                    (
                        "private-monitor-id-paused",
                        "calendar-schedule",
                        '{"kind":"cron","schedule":"0 8 * * *","timezone":"Asia/Seoul"}',
                        0,
                    ),
                    (
                        "private-monitor-id-unknown",
                        "unknown-monitor-name",
                        '{"kind":"webhook","body":"unknown-trigger-marker"}',
                        1,
                    ),
                ],
            )
            connection.executemany(
                "INSERT INTO monitor_events VALUES (?, ?, ?, ?)",
                [
                    ("private-event-id-1", "private-monitor-id-vault", "delivered", "2026-12-13T08:30:00Z"),
                    ("private-event-id-2", "private-monitor-id-vault", "authored_no_delivery", "2026-12-13T08:35:00Z"),
                    ("private-event-id-3", "private-monitor-id-vault", "failed_no_retry", "2026-12-13T08:40:00Z"),
                    ("private-event-id-4", "private-monitor-id-vault", "skipped", "2026-12-13T08:45:00Z"),
                    ("private-event-id-5", "private-monitor-id-webhook", "delivered", "2026-12-13T07:00:00Z"),
                    ("private-event-id-6", "private-monitor-id-watcher", "skipped", "2026-12-13T06:45:00Z"),
                ],
            )
            connection.commit()

    def tearDown(self):
        self.tmp.cleanup()

    def render(self, usage=None):
        usage = usage or {
            "vault-compile": {"calls": 2, "total": 1234, "cached": 34, "fresh": 1000, "output": 200},
            "unknown-monitor-name": {"total": "private-usage-marker"},
        }
        result = CompletedProcess(
            args=["crontab", "-l"], returncode=0, stdout=CRONTAB, stderr="private-crontab-error-marker"
        )
        with patch.object(catalog.subprocess, "run", return_value=result) as run:
            output = catalog.render(self.db, NOW, usage)
        run.assert_called_once_with(["crontab", "-l"], capture_output=True, text=True, timeout=3, check=False)
        return output

    def test_privacy_allowlists_names_and_renders_native_searchable_details(self):
        output = self.render()
        self.assertIn('<section id="automations" class="sys-section">', output)
        self.assertIn('<details class="sys-job">', output)
        self.assertIn("<h3>Scheduled monitors</h3>", output)
        self.assertIn("<h3>Webhook monitors</h3>", output)
        self.assertIn("<h3>Watcher monitors</h3>", output)
        self.assertIn("<h3>Paused monitors</h3>", output)
        self.assertNotIn("unknown-monitor-name", output)
        self.assertNotIn("private-trigger-body", output)
        self.assertNotIn("unknown-trigger-marker", output)
        self.assertNotIn("private-route-marker", output)
        self.assertNotIn("private-webhook-route", output)
        self.assertNotIn("credential-file-marker", output)
        self.assertNotIn("watcher-root-marker", output)
        self.assertNotIn("private-monitor-id", output)
        self.assertNotIn("private-event-id", output)
        self.assertNotIn("private-usage-marker", output)
        self.assertNotIn("private/unknown/path-marker", output)
        self.assertNotIn("command-marker", output)
        self.assertNotIn("/home/ubuntu", output)
        self.assertNotIn("/workspace/", output)
        self.assertNotIn("/private/", output)
        self.assertNotIn("/Users/", output)
        self.assertNotIn("<h1", output)
        self.assertNotIn("<style", output)

    def test_timing_last_run_and_next_run_follow_live_configuration(self):
        output = self.render()
        self.assertIn("At 23:30 daily (KST).", output)
        self.assertIn("Next run: 2026-12-13 23:30 KST.", output)
        self.assertIn("Last run: 2026-12-13 17:45 KST.", output)
        self.assertIn("Timing: after 2 seconds without a new input change.", output)
        self.assertIn("Next run: event-driven, no fixed time.", output)
        self.assertIn("Next run: paused.", output)
        self.assertIn("1,234 tokens", output)
        self.assertIn("Mac Daily routine", output)
        self.assertIn("06:00 KST, 12:05 retry, and at login or boot.", output)
        self.assertIn("SilverBullet publisher", output)
        self.assertIn("At load and every 5 minutes.", output)

    def test_skipped_events_are_not_success_and_rate_uses_retained_outcomes(self):
        output = self.render()
        self.assertIn("Retained history outcomes: 2 successful, 1 failed; success rate 66.7%.", output)
        self.assertNotIn("Retained history outcomes: 3 successful", output)

    def test_unavailable_database_and_crontab_are_reported_without_details(self):
        missing = Path(self.tmp.name) / "missing.db"
        result = CompletedProcess(
            args=["crontab", "-l"], returncode=1, stdout="", stderr="private-crontab-error-marker"
        )
        with patch.object(catalog.subprocess, "run", return_value=result):
            output = catalog.render(missing, NOW, None)
        self.assertIn("Live gateway monitor data is unavailable.", output)
        self.assertIn("Host crontab is unavailable.", output)
        self.assertIn("Mac launchd jobs", output)
        self.assertNotIn("private-crontab-error-marker", output)
        self.assertNotIn(str(missing), output)

    def test_missing_event_table_keeps_safe_monitor_data_and_marks_history_unavailable(self):
        path = Path(self.tmp.name) / "monitors-only.db"
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(
                "CREATE TABLE monitors (monitor_id TEXT, name TEXT, trigger_json TEXT, enabled INTEGER)"
            )
            connection.execute(
                "INSERT INTO monitors VALUES (?, ?, ?, ?)",
                ("hidden-id", "vault-compile", '{"kind":"cron","schedule":"30 23 * * *",'
                 '"timezone":"Asia/Seoul","root":"hidden-path-marker"}', 1),
            )
            connection.commit()
        with patch.object(catalog, "_read_crontab", return_value=[]):
            output = catalog.render(path, NOW, {})
        self.assertIn("Gateway event history is unavailable", output)
        self.assertIn("At 23:30 daily (KST).", output)
        self.assertIn("Last run: unavailable", output)
        self.assertIn("Recorded outcomes: unavailable", output)
        self.assertNotIn("hidden-id", output)
        self.assertNotIn("hidden-path-marker", output)

    def test_missing_usage_input_is_marked_unavailable(self):
        with patch.object(catalog, "_read_crontab", return_value=[]):
            output = catalog.render(self.db, NOW, None)
        self.assertIn("Usage: unavailable.", output)


if __name__ == "__main__":
    unittest.main()
