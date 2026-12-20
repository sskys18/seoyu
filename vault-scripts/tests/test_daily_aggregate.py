"""Receipt-bound incremental activity windows."""
import datetime as dt
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
SCRATCH = SCRIPTS.parent / "evidence/test-evidence/vault-scripts"
SCRATCH.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(SCRIPTS))
import _day_inputs
import aggregate
import write_activity


class AggregateTests(unittest.TestCase):
    def test_all_staged_script_sources_compile_without_legacy_paths(self):
        for path in SCRIPTS.glob("*.py"):
            source = path.read_text(encoding="utf-8")
            compile(source, str(path), "exec")
            self.assertNotIn("Project/", source, path.name)
            self.assertNotIn("Area/Transition", source, path.name)

    def test_unknown_cost_is_not_rendered_as_zero(self):
        self.assertEqual(write_activity.fmt_money(None), "unknown")

    def test_partial_unified_provider_rows_keep_unknown_cost(self):
        record = {"outcomes": {}, "coverage": {"sessions": "partial"},
                  "effort_matches": {"project_of": {"session codex/s": "A"}},
                  "sources": {"github": {}, "slack": {}, "sessions": {"status": "partial", "rows": [
                      {"source": "codex", "session_id": "s", "cost_estimate": None}]}}}
        result = _day_inputs._contribution(record)["projects"]["A"]
        self.assertEqual(result["sessions"], 1)
        self.assertFalse(result["cost_known"])

    def test_git_scan_is_cached_per_kst_day_and_alias_revision(self):
        daily_scripts = SCRIPTS.parent / "mac/skills/daily/scripts"
        sys.path.insert(0, str(daily_scripts))
        spec = importlib.util.spec_from_file_location("git_scan_test", SCRIPTS / "git-scan.py")
        scan = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scan)
        root = SCRATCH
        with tempfile.TemporaryDirectory(dir=root) as directory:
            vault = Path(directory)
            aliases = vault / "aliases.yaml"
            aliases.write_text("A:\n  aliases: [repo]\n")
            repo = vault / "repo"
            repo.mkdir()
            with patch.object(scan, "VAULT", vault), patch.object(scan, "ALIASES", aliases), \
                 patch.object(scan, "discover_repos", return_value=[repo]), \
                 patch.object(scan, "git_count", side_effect=[1, 2, 2, 3]) as count:
                first = scan.scan("261205")
                self.assertEqual(first, scan.scan("261205"))
                self.assertEqual(count.call_count, 2)
                aliases.write_text("A:\n  aliases: [repo, other]\n")
                second = scan.scan("261205")
                self.assertNotEqual(first["input_version"], second["input_version"])
                self.assertEqual(count.call_count, 4)

    def test_cutoffs_corrections_and_expiration(self):
        root = SCRATCH
        with tempfile.TemporaryDirectory(dir=root) as directory:
            vault = Path(directory)
            today = dt.date(2026, 12, 5)
            records = {}
            for age in (30, 31, 90, 91):
                key = (today - dt.timedelta(days=age)).strftime("%y%m%d")
                records[key] = {"version": 3, "date": key, "coverage": {"sessions": "complete"},
                                "outcomes": {}, "effort_matches": {"project_of": {"session gjc/s": "A"}},
                                "sources": {"sessions": [{"session_id": "s", "cost_estimate": 0.5}],
                                            "github": {}, "slack": {}}}
            revisions = {key: key for key in records}
            class Store:
                def pointer(self, day):
                    return {"revision": revisions[day]} if day in records else None
                def read(self, day):
                    return records[day]
            with patch.object(_day_inputs, "_store", return_value=Store()), patch.object(aggregate, "VAULT", vault):
                agg, days, missing, _ = aggregate.collect(as_of=today)
                self.assertNotIn(today.isoformat(), missing)
                self.assertIn((today - dt.timedelta(days=1)).isoformat(), missing)
                self.assertEqual(len(agg["A"]["dates_30"]), 1)
                self.assertEqual(len(agg["A"]["dates_90"]), 3)
                self.assertEqual(agg["A"]["sessions_30"], 1)
                self.assertTrue(missing)
                self.assertEqual(len(days), 3)
                day30 = (today - dt.timedelta(days=30)).strftime("%y%m%d")
                records[day30]["sources"]["sessions"][0]["cost_estimate"] = 1.25
                revisions[day30] = "corrected"
                corrected, _, _, _ = aggregate.collect(as_of=today)
                self.assertEqual(str(corrected["A"]["cost_30"]), "1.25")
                later, _, _, _ = aggregate.collect(as_of=today + dt.timedelta(days=1))
                self.assertEqual(len(later["A"]["dates_30"]), 0)
                self.assertEqual(len(later["A"]["dates_90"]), 2)

    def test_partial_history_preserves_hub_fields_and_marks_dashboard(self):
        class Stage:
            def __init__(self):
                self.writes = {}
            def write_text(self, path, text):
                self.writes[path] = text
        stage = Stage()
        aggregate.update_index_frontmatter({}, {"A": {}}, stage, complete=False)
        self.assertEqual(stage.writes, {})
        with patch.object(aggregate, "hub", return_value=None):
            aggregate.write_dashboard({}, {"A": {}}, ["2026-12-01"], {}, stage, coverage_complete=False)
        self.assertIn("Coverage: partial", stage.writes[aggregate.DASHBOARD])
        # Core lints generated project notes like any vault note: frontmatter date is required
        self.assertRegex(stage.writes[aggregate.DASHBOARD], r"(?m)^date: \d{4}-\d{2}-\d{2}$")
        self.assertIn("unknown", stage.writes[aggregate.DASHBOARD])

    def test_unregistered_outcome_names_are_unmapped_not_hub_lookups(self):
        class Stage:
            def __init__(self):
                self.writes = {}
            def write_text(self, path, text):
                self.writes[path] = text
        stage = Stage()
        entry = {"dates_30": set(), "dates_90": {dt.date(2026, 11, 24), dt.date(2026, 12, 1)}, "sessions_30": 0,
                 "cost_30": 0, "cost_known": True, "threads_30": 0, "last": dt.date(2026, 12, 1)}
        with patch.object(aggregate, "hub", return_value=None) as hub:
            aggregate.write_dashboard({"Area/Transition/_board": entry}, {"A": {}}, [], {}, stage,
                                      coverage_complete=True)
        hub.assert_called_once_with(aggregate.VAULT, "A", stage)
        self.assertIn("- Area/Transition/_board: 2 day(s)", stage.writes[aggregate.DASHBOARD])

    def test_import_without_project_costs_preserves_count_as_unknown_cost(self):
        record = {"origin": "daily-import", "outcomes": {}, "coverage": {},
                  "effort_matches": {"project_of": {"session-aggregate repo": "A"}},
                  "sources": {"sessions": {"projects": {"repo": 2}}, "github": {}, "slack": {}}}
        result = _day_inputs._contribution(record)["projects"]["A"]
        self.assertEqual(result["sessions"], 2)
        self.assertFalse(result["cost_known"])
