"""Weekly aggregation consumes committed structured day revisions."""
import contextlib
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import select
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("weekly_revision_test", SCRIPTS / "bucket_week.py")
weekly = importlib.util.module_from_spec(spec)
spec.loader.exec_module(weekly)
report_spec = importlib.util.spec_from_file_location("daily_report_test", SCRIPTS / "render_report.py")
report = importlib.util.module_from_spec(report_spec)
report_spec.loader.exec_module(report)


class WeekRevisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = SCRIPTS.parents[3] / "evidence/test-evidence"
        cls.scratch.mkdir(parents=True, exist_ok=True)

    def test_daily_lock_drains_whole_run_and_hold_refuses_quietly(self):
        shell = (SCRIPTS.parent / "auto_daily.sh").read_text()
        guard = shell.split("\n# DAILY_RUN_BODY\n", 1)[0]
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            root = Path(directory)
            runtime = root / "project/var/knowledge/runtime"
            runtime.mkdir(parents=True)
            fixture = root / "auto_daily.sh"
            os.mkfifo(root / "control")
            fixture.write_text(guard + '\n# DAILY_RUN_BODY\necho started\nread -r value < "$HOME/control"\necho "$value"\n')
            env = {**os.environ, "HOME": str(root), "SEOYU_ROOT": str(root / "project")}
            process = subprocess.Popen(["/bin/bash", str(fixture)], env=env, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(process.stdout.readline().strip(), "started")
                with open(runtime / "daily.lock", "r+") as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with open(root / "control", "w") as control:
                    control.write("finished\n")
                output, error = process.communicate(timeout=10)
                self.assertEqual((process.returncode, output.strip(), error), (0, "finished", ""))
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
            with open(runtime / "daily.lock", "r+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                process = subprocess.Popen(["/bin/bash", str(fixture)], env=env, stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    self.assertFalse(select.select([process.stdout], [], [], 0.2)[0])
                    (runtime / "release-hold.json").write_text("{}")
                    fcntl.flock(lock, fcntl.LOCK_UN)
                    output, error = process.communicate(timeout=10)
                    self.assertEqual((process.returncode, output, error), (0, "", ""))
                    self.assertIn("daily deferred: release hold", (runtime / "daily-hold.log").read_text())
                    self.assertFalse((root / "Documents").exists())
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate()

    def test_freshness_requires_valid_matching_delivery_identity(self):
        shell = (SCRIPTS.parent / "auto_daily.sh").read_text()
        function = "delivery_confirmed() {" + shell.split("delivery_confirmed() {", 1)[1].split("\n}\n", 1)[0] + "\n}"
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            receipt = Path(directory) / "delivery.json"
            def check(value):
                receipt.write_text(json.dumps(value))
                command = function + '\nCHAT=-123 TODAY=261206; delivery_confirmed "$1"'
                return subprocess.run(["/bin/bash", "-c", command, "test", str(receipt)]).returncode
            valid = {"chat_id": -123, "thread_id": None, "critical": False, "message_id": 55, "date": "261206"}
            self.assertEqual(check(valid), 0)
            for field, value in (("date", "261205"), ("chat_id", -999), ("thread_id", 43), ("message_id", 0)):
                self.assertNotEqual(check({**valid, field: value}), 0)

    def test_report_metrics_use_structured_coverage_not_summary_prose(self):
        record = {"coverage": {"github": "complete", "slack": "done", "sessions": "partial"},
                  "sources": {"github": {"commits": [{}], "pull_requests": [{"events": ["opened", "merged"]}]},
                              "slack": {"messages_sent": 7, "channels": {"x": 1}},
                              "sessions": [{"source": "gjc", "session_id": "s", "cost_estimate": None}]}}
        result = report.metrics(record)
        self.assertIn("커밋 1", result)
        self.assertIn("Slack 7", result)
        self.assertIn("세션 1 (부분)", result)
        self.assertNotIn("추정", result)
        self.assertEqual(report.metrics(None), "활동 범위 확인 불가")

    def test_missing_record_is_critical_but_partial_record_is_not(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            root = Path(directory)
            done, summary = root / "done", root / "summary"
            done.touch()
            summary.write_text("STATUS: ok\n")
            spec = f"작업 기록={done}:{summary}:{root / 'log'}"
            record = {"sources": {"sessions": []}, "coverage": {"sessions": "partial"}}
            for value, critical in ((None, True), (record, False)):
                output = io.StringIO()
                with patch.dict("os.environ", {"DAILY_REPORT_VAULT": str(root), "DAILY_REPORT_DATE": "261205"}), \
                     patch.object(report.day_records.DayRecords, "read", return_value=value), contextlib.redirect_stdout(output):
                    report.main(["[데일리] 12/06", spec])
                self.assertEqual("critical" in output.getvalue(), critical)

    def test_completion_marker_uses_verified_record_not_done_marker(self):
        shell = (SCRIPTS.parent / "auto_daily.sh").read_text()
        check = next(line for line in shell.splitlines() if line.startswith("daily_verified()"))
        marker = shell.split("  DAILY_STATUS=failed\n", 1)[1].split("\n  if /usr/bin/ssh", 1)[0]
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            root = Path(directory)
            python = root / "project/var/knowledge/runtime/venv/bin/python"
            python.parent.mkdir(parents=True)
            python.symlink_to(sys.executable)
            vault = root / "vault"
            vault.mkdir()
            done, update, mo, output = (root / name for name in ("daily", "update", "mo", "marker"))
            for path in (done, update, mo):
                path.touch()
            env = {"HOME": str(root), "SEOYU_ROOT": str(root / "project"), "V": str(vault), "REPORT_DATE": "261205", "RENDER": str(SCRIPTS / "render_report.py"),
                   "DAILY_DONE": str(done), "UPDATE_DONE": str(update), "MO_DONE": str(mo),
                   "OCI_MARKER": str(output), "ISO_TODAY": "2026-12-06"}
            command = check + "\nDAILY_STATUS=failed\n" + marker
            subprocess.run(["/bin/bash", "-c", command], env=env, check=True)
            self.assertEqual(json.loads(output.read_text())["jobs"], {"daily": "failed", "update": "ok", "mo": "ok"})
            pointer = vault / ".gjc/evidence/daily-records/days/261205.json"
            pointer.parent.mkdir(parents=True)
            pointer.write_text('{"revision":"broken"}')
            subprocess.run(["/bin/bash", "-c", command], env=env, check=True)
            self.assertEqual(json.loads(output.read_text())["jobs"]["daily"], "failed")
            store = report.day_records.DayRecords(vault)
            revision = store.freeze({"version": 3, "date": "261205", "sources": {}, "coverage": {"sessions": "partial"}})
            manifest = {"root": str(vault), "release": "test", "run_id": f"daily-261205-{revision}", "files": []}
            manifest_hash = report.day_records.digest(json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
            manifest_path, receipt_path = root / "manifest.json", root / "receipt.json"
            manifest_path.write_text(json.dumps(manifest))
            receipt = {"write_state": "applied", "conflicts": [], "epoch": 1, "release": "test", "run_id": manifest["run_id"],
                       "manifest_sha256": manifest_hash, "files": []}
            receipt_path.write_text(json.dumps(receipt))
            store._publish("261205", {"version": 3, "date": "261205", "revision": revision, "epoch": 1,
                                      "receipt_path": str(receipt_path), "receipt_sha256": report.day_records.digest(receipt_path.read_bytes()),
                                      "manifest_path": str(manifest_path), "manifest_sha256": manifest_hash})
            subprocess.run(["/bin/bash", "-c", command], env=env, check=True)
            self.assertEqual(json.loads(output.read_text())["jobs"]["daily"], "ok")

    def test_acknowledged_receipt_recovers_marker_without_send(self):
        shell = (SCRIPTS.parent / "auto_daily.sh").read_text()
        function = "delivery_confirmed() {" + shell.split("delivery_confirmed() {", 1)[1].split("\n}\n", 1)[0] + "\n}"
        recovery = 'if [ ! -f "$SENT" ] && delivery_confirmed' + shell.split('if [ ! -f "$SENT" ] && delivery_confirmed', 1)[1].split('\nif [ ! -f "$SENT" ] && [ ! -f', 1)[0]
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            sent = Path(directory) / "sent"
            Path(str(sent) + ".receipt.json").write_text(json.dumps({"chat_id": -123, "thread_id": None, "critical": True, "message_id": 55, "date": "261206"}))
            command = function + '\nCHAT=-123 TODAY=261206 SENT="$1"\n' + recovery
            subprocess.run(["/bin/bash", "-c", command, "test", str(sent)], check=True)
            self.assertEqual(sent.read_text().strip(), "critical")

    def test_linked_historical_range_keeps_declared_count(self):
        _, prs = weekly.parse_github_section("- **api** 12 PR merged ([#10](https://example/10)-[#21](https://example/21))")
        self.assertEqual(len(prs), 1)
        self.assertEqual((prs[0]["num"], prs[0]["count"]), ("10-21", 12))

    def test_provisional_revision_must_be_inside_week(self):
        class Store:
            def __init__(self, vault, create=False):
                pass
            def read_frozen(self, revision):
                return {"date": "261019"}
        with patch.object(weekly.day_records, "DayRecords", Store), patch.object(weekly, "load_aliases", return_value=({}, {}, {})), patch.object(sys, "argv", ["bucket", "--week", "26-W42", "--provisional", "a" * 64]):
            with self.assertRaisesRegex(ValueError, "outside"):
                weekly.main()

    def test_import_missing_cost_keeps_known_activity(self):
        record = {"origin": "daily-import", "outcomes": {}, "coverage": {},
                  "effort_matches": {"project_of": {"session-aggregate repo": "A"}},
                  "sources": {"github": {}, "slack": {}, "sessions": {"projects": {"repo": 2}}}}
        class Store:
            def __init__(self, vault, create=False):
                pass
            def read(self, date):
                return record if date == "261012" else None
        output = io.StringIO()
        with patch.object(weekly.day_records, "DayRecords", Store), patch.object(weekly, "load_aliases", return_value=({}, {}, {"A": {}})), patch.object(sys, "argv", ["bucket", "--week", "26-W42"]), contextlib.redirect_stdout(output):
            weekly.main()
        effort = json.loads(output.getvalue())["projects"]["A"]
        self.assertEqual(effort["session_count"], 2)
        self.assertIsNone(effort["session_cost"])

    def test_week_straddles_import_and_v3_without_reading_notes(self):
        imported = {"origin": "daily-import", "coverage": {"sessions": "partial"},
                    "effort_matches": {"project_of": {"repo": "A", "session-aggregate repo": "A"}, "unclassified": []},
                    "outcomes": {"A": {"did": ["Old result"], "next": None}},
                    "sources": {"github": {"commits": [{"repo": "repo", "msg": "old", "plus": 1, "minus": 0}],
                                           "pull_requests": []}, "slack": {},
                                "sessions": {"projects": {"repo": 1}, "project_costs": {"repo": "0.25"}, "cost": 0.25}}}
        current = {"version": 3, "coverage": {"sessions": "complete", "operations": "unknown"},
                   "effort_matches": {"project_of": {"repo": "A", "session gjc/s1": "A"}, "unclassified": ["unknown"]},
                   "outcomes": {"projects": [{"name": "A", "did": ["New result"]}]},
                   "sources": {"github": {"commits": [{"repo": "repo", "message": "new", "insertions": 2, "deletions": 0}],
                                          "pull_requests": [{"repo": "repo", "number": 7, "title": "merged", "events": ["merged"]}]},
                               "slack": {}, "sessions": [{"session_id": "s1", "cost_estimate": 0.5, "title": "work"}]}}
        records = {"261012": imported, "261015": current}
        class Store:
            def __init__(self, vault, create=False):
                self.vault = vault
            def read(self, date):
                return records.get(date)
        output = io.StringIO()
        with patch.object(weekly.day_records, "DayRecords", Store), patch.object(weekly, "load_aliases", return_value=({}, {}, {"A": {}})), patch.object(sys, "argv", ["bucket", "--week", "26-W42"]), contextlib.redirect_stdout(output):
            weekly.main()
        data = json.loads(output.getvalue())
        effort = data["projects"]["A"]
        self.assertEqual(data["days_with_data"], ["2026-10-12", "2026-10-15"])
        self.assertEqual(len(data["missing_days"]), 5)
        self.assertEqual((effort["session_count"], effort["session_cost"]), (2, 0.75))
        self.assertEqual(effort["commit_count_by_repo"], {"repo": 2})
        self.assertEqual([row["num"] for row in effort["shipped"]], [7])
        self.assertEqual([row["did"] for row in effort["timeline"]], [["Old result"], ["New result"]])
        self.assertEqual(data["unmapped_units"], ["unknown"])
        self.assertEqual(data["coverage"]["2026-10-15"]["operations"], "unknown")
