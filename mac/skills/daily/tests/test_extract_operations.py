"""Read-only operational source coverage and exact KST boundaries."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/extract_operations.py"
spec = importlib.util.spec_from_file_location("operations_test", SCRIPT)
operations = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operations)
SCRATCH = Path(__file__).resolve().parents[4] / ".gjc"


class OperationsTests(unittest.TestCase):
    def test_read_only_counts_distinguish_forum_and_delivery_state(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            gateway, tg = root / "gateway.db", root / "tg.db"
            with sqlite3.connect(gateway) as db:
                db.executescript("CREATE TABLE monitor_events(event_id TEXT, stage TEXT, fired_at TEXT, dispatch_attempts INTEGER);"
                                 "CREATE TABLE monitor_failures(event_id TEXT, code TEXT, failed_at TEXT);"
                                 "CREATE TABLE deliveries(state TEXT, attempts INTEGER, created_at TEXT);")
                db.executemany("INSERT INTO monitor_events VALUES(?,?,?,?)", [
                    ("a", "delivered", "2026-10-12T15:00:00Z", 2),
                    ("b", "failed", "2026-10-13T14:59:59Z", 1),
                    ("c", "failed", "2026-10-13T15:00:00Z", 9)])
                db.execute("INSERT INTO monitor_failures VALUES('b','timeout','2026-10-13T00:00:00Z')")
                db.executemany("INSERT INTO deliveries VALUES(?,?,?)", [("confirmed", 2, "2026-10-13T01:00:00Z"),
                                                                         ("expired", 3, "2026-10-13T02:00:00Z")])
            with sqlite3.connect(tg) as db:
                db.execute("CREATE TABLE messages(chat_id TEXT, top_id INTEGER, date INTEGER)")
                start = int(operations.datetime(2026, 10, 13, tzinfo=operations.KST).timestamp())
                db.executemany("INSERT INTO messages VALUES(?,?,?)", [("-100", 288789, start),
                                                                       ("-100", 292591, start + 86399),
                                                                       ("-100", 292591, start + 86400),
                                                                       ("other", 292591, start)])
            result = operations.collect("261013", gateway, tg, "-100")
            self.assertEqual(result["broker"]["status"], "unavailable")
            self.assertEqual(result["gateway"]["runs_by_current_stage"], {"delivered": 1, "failed": 1})
            self.assertEqual(result["gateway"]["dispatch_attempts_for_fired_events"], 3)
            self.assertEqual(result["gateway"]["deliveries_created_by_current_state"], {"confirmed": 1, "expired": 1})
            self.assertEqual(result["forum"]["posts_by_topic"], {"288789": 1, "292591": 1})
            with sqlite3.connect(gateway) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM monitor_events").fetchone()[0], 3)
            broker = root / "broker.json"
            broker.write_text(json.dumps({"date": "261013", "usage_by_model": {"model": {"calls": 2, "tokens": None}}}))
            result = operations.collect("261013", gateway, tg, "-100", broker)
            self.assertEqual(result["status"], "complete")
            self.assertIsNone(result["broker"]["usage_by_model"]["model"]["tokens"])

    def test_missing_binding_is_error_not_empty_activity(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            result = operations.collect("261013", Path(directory) / "missing", Path(directory) / "missing2", "-100")
            self.assertEqual(result["gateway"]["status"], "error")
            self.assertEqual(result["forum"]["status"], "error")
            self.assertFalse((Path(directory) / "missing").exists())
