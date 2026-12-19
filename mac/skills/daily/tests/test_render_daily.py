"""Contract tests for pure Daily rendering and stage-only output."""
import copy
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import subprocess
import unittest
from unittest.mock import patch
import uuid
import tempfile

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "render_daily.py"
PROJECT_ROOT = SCRIPT.parents[4]
PROFILE_DIR = tempfile.TemporaryDirectory(prefix="daily-render-profile-")
PROFILE_PATH = Path(PROFILE_DIR.name) / "profile.json"
PROFILE_PATH.write_text(json.dumps({"github_users": ["ExampleUser", "ExampleOrg"],
                                   "seoyu_root": str(PROJECT_ROOT)}), encoding="utf-8")
os.environ["SEOYU_PROFILE"] = str(PROFILE_PATH)
CORE_SPEC = importlib.util.spec_from_file_location(
    "daily_knowledge_core", PROJECT_ROOT / "oci-gajaeway" / "knowledge" / "vault-pipeline" / "vault.py")
core = importlib.util.module_from_spec(CORE_SPEC)
sys.modules[CORE_SPEC.name] = core
CORE_SPEC.loader.exec_module(core)
BUCKET_SPEC = importlib.util.spec_from_file_location("bucket_week_for_render", SCRIPT.parent / "bucket_week.py")
bucket = importlib.util.module_from_spec(BUCKET_SPEC)
BUCKET_SPEC.loader.exec_module(bucket)
SPEC = importlib.util.spec_from_file_location("render_daily", SCRIPT)
writer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(writer)


def github_day(date):
    beginning = writer.day(date)
    return {"status": "complete", "users": list(writer._github_identities()),
            "commits": [], "pull_requests": [], "reviews_given": [],
            "issues": [], "stars": [], "stats": {},
            "coverage": {"activity": "complete", "commit_files": "complete", "stars": "limited",
                         "stars_limitation": "Retained events are not complete history.",
                         "start": beginning.isoformat(),
                         "end_exclusive": (beginning + writer.timedelta(days=1)).isoformat()}}


def snapshot(dates=("261013", "261014")):
    days = {writer.day(date).strftime("%Y-%m-%d"): github_day(date) for date in dates}
    return {"today": "261014", "dates": list(dates), "wikilinks": {},
            "github": {"status": "complete", "days": days,
                       "coverage": {"start": "2026-10-08T00:00:00+09:00",
                                    "end_exclusive": "2026-10-15T00:00:00+09:00"}},
            "slack": {date: {"status": "done", "messages_sent": 0, "approximate": False,
                             "threads": [], "decisions": [], "channels": {}, "my_messages": [],
                             "telegram_bridge": {"status": "done", "tags": {}}} for date in dates},
            "sessions": [],
            "matches": {date: {"project_of": {}, "unclassified": []} for date in dates},
            "summaries": {date: {"overview": "No recorded activity.", "projects": []} for date in dates},
            "insights": {"headline": "Observed workflow", "narrative": "Only supplied facts.",
                         "action": "Review actual failures.", "cross_day": "Spans selected days."},
            "knowledge_links": []}


def session(date="261014", identity="s1", **fields):
    row = {"date": date, "session_id": identity, "source": "gjc", "project": "writer", "usage_scope": "kst_day",
           "start_time": "09:00", "title": "Inspect source", "first_msg": "Check schema",
           "duration_min": 12.0, "cost_estimate": 0.1, "error_count": 0,
           "total_tokens": 100, "total_tools": 9, "tool_counts": {"read": 9},
           "files_touched": ["source.py"], "model": "native-model"}
    row.update(fields)
    return row


def source_ref(path):
    return {
        "document_id": f"vault:{path}",
        "path": path,
        "locator": {"kind": "authored-section", "headings": ["Design"], "occurrence": 1, "part": 1},
        "file_sha256": "a" * 64,
        "section_sha256": "b" * 64,
        "parser": "markdown/1",
        "urls": [],
        "published_at": None,
        "observed_at": None,
    }


def metadata(content):
    return core.parse_note(content)[0]


def canonical_note(date, content):
    if content.startswith("---\n"):
        return content
    return (f'---\ntype: daily\ntitle: "{date}"\ndate: {writer.day(date):%Y-%m-%d}\n'
            "aliases: []\ntags: []\n---\n\n" + content)


class RenderDailyTests(unittest.TestCase):
    def setUp(self):
        self.scratch = PROJECT_ROOT / ".gjc" / "test-scratch" / ("daily-render-" + uuid.uuid4().hex)
        self.scratch.mkdir(parents=True)
        self.vault = self.scratch / "vault"
        self.vault.mkdir()
        self.stage = self.scratch / "stage"
        self.data = snapshot()

    def tearDown(self):
        shutil.rmtree(self.scratch)

    def archive(self, date="261014", content=None):
        path = writer.note_path(self.vault, date)
        if content is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                content = content.decode("utf-8")
            path.write_text(canonical_note(date, content), encoding="utf-8")
        return path

    def stage_data(self, data=None, stage=None):
        return writer.stage_snapshot(data or self.data, self.vault, stage or self.stage,
                                     project_root=PROJECT_ROOT, core=core)

    def test_schema_three_pair_preserves_authored_todo_and_core_accepts(self):
        original = canonical_note("261014", "# 261014\n\n## TODO\n\n- [ ] Owner's task  \n\n")
        original = core.patch_frontmatter(original, {"daily_schema": 3})
        note = self.archive("261014", original)
        rendered = writer.render_snapshot(snapshot(("261014",)), self.vault, core=core)
        after = rendered[note]
        self.assertIn("- [ ] Owner's task  \n\n", after)
        self.assertEqual(core.parse_note(after)[0]["daily_schema"], 3)
        relative = note.relative_to(self.vault).as_posix()
        self.assertTrue(core._validate_patch(relative, "daily", original, after, "patch"))
        log = writer.log_path(self.vault, "261014")
        self.assertEqual(core._validate_patch(log.relative_to(self.vault).as_posix(), "daily", None,
                                              rendered[log], "create"), ["daily:log"])

    def test_operations_keeps_recovered_failures_out_of_headline(self):
        source = {"date": "261014", "window": {"start": "2026-10-14T00:00:00+09:00",
                                                  "end_exclusive": "2026-10-15T00:00:00+09:00"},
                  "gateway": {"status": "complete", "runs_by_current_stage": {"failed": 1, "delivered": 1},
                              "deliveries_created_by_current_state": {"confirmed": 1},
                              "failures_by_code_and_current_stage": [{"code": "timeout", "stage": "failed", "count": 1},
                                                                     {"code": "timeout", "stage": "delivered", "count": 3}]},
                  "forum": {"status": "complete", "posts_by_topic": {"288789": 2}}}
        summary, detail = writer.operations_sections(source, "261014")
        self.assertIn("unresolved failures: 1", summary)
        self.assertNotIn("unresolved failures: 4", summary)
        self.assertIn('"count": 3', detail)
        self.assertIn("currently confirmed: 1", summary)

    def test_partial_provider_usage_stays_unknown_without_losing_sessions(self):
        data = snapshot(("261014",))
        incomplete = session("261014", "codex-1", source="codex", cost_estimate=None,
                             total_tokens=None, error_count=None, total_tools=None, duration_min=None)
        data["sessions"] = {"status": "partial", "rows": [incomplete],
                            "coverage": {"codex": {"status": "complete", "usage": "partial"},
                                         "claude": {"status": "error", "error": "unavailable"}}}
        data["matches"]["261014"]["unclassified"] = ["session codex/codex-1"]
        output = writer.render_snapshot(data, self.vault, core=core)
        note = output[writer.note_path(self.vault, "261014")]
        detail = output[writer.log_path(self.vault, "261014")]
        stats = metadata(note)["stats"]["sessions"]
        self.assertEqual(stats["session_days"], 1)
        self.assertIsNone(stats["cost"])
        self.assertIsNone(stats["tokens"])
        self.assertIsNone(stats["errors"])
        self.assertIn("without error coverage", detail)
        self.assertEqual(metadata(note)["stat_coverage"]["sessions"]["status"], "partial")

    def test_partial_second_file_never_publishes_day_and_recovery_reuses_manifest(self):
        data = snapshot(("261014",))
        stage = self.scratch / "vault/.gjc/evidence/recovery/staged"
        saved = {}
        class Lease:
            vault = str(self.vault)
            release = "fixture"
            epoch = 1
        @contextlib.contextmanager
        def lease(*_args):
            yield Lease()
        def receipt(manifest, state):
            return {"schema": core.SCHEMA, "release": "fixture", "epoch": 1, "run_id": manifest["run_id"],
                    "manifest_sha256": hashlib.sha256(json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                    "write_state": state, "conflicts": [] if state == "applied" else [{"reason": "fixture"}],
                    "files": [{key: row[key] for key in ("path", "before_sha256", "after_sha256")}
                              for row in manifest["files"]]}
        def apply(vault, manifest, journal, receipt_path, lease):
            saved["manifest"] = manifest
            row = manifest["files"][0]
            path = Path(vault) / row["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(row["content"])
            journal.write_text(json.dumps({"manifest": manifest}))
            saved["receipt_path"] = receipt_path
            result = receipt(manifest, "partial")
            return result
        def recover(vault, journal, action, lease):
            self.assertEqual(action, "resume")
            for row in saved["manifest"]["files"]:
                path = Path(vault) / row["path"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(row["content"])
            result = receipt(saved["manifest"], "applied")
            saved["receipt_path"].write_text(json.dumps(result))
            return result
        with patch.object(core, "write_lease", side_effect=lease), patch.object(core, "require_lease"), patch.object(core, "_git_head", return_value="a" * 40), \
             patch.object(core, "_validate_patch", wraps=core._validate_patch) as validate_patch, \
             patch.object(core, "apply_manifest", side_effect=apply) as apply_call, patch.object(core, "recover", side_effect=recover) as recover_call:
            with self.assertRaisesRegex(RuntimeError, "partial"):
                writer.apply_snapshot(data, self.vault, self.scratch, stage, project_root=PROJECT_ROOT, core=core)
            self.assertIsNone(writer.day_records.DayRecords(self.vault).pointer("261014"))
            with self.assertRaisesRegex(ValueError, "cannot accept an effort stage"):
                writer.apply_snapshot(data, self.vault, self.scratch, stage, project_root=PROJECT_ROOT,
                                      core=core, project_stage="different-stage")
            result = writer.apply_snapshot(data, self.vault, self.scratch, stage, project_root=PROJECT_ROOT, core=core)
            writer.apply_snapshot(data, self.vault, self.scratch, stage, project_root=PROJECT_ROOT, core=core)
            self.assertEqual(apply_call.call_count, 1)
            self.assertEqual(recover_call.call_count, 1)
            self.assertTrue(validate_patch.call_args_list)
            self.assertTrue(all(call.args[5] == str(self.vault) and isinstance(call.args[6], Lease)
                                for call in validate_patch.call_args_list))
        self.assertIn("261014", result["applied_days"])
        self.assertEqual(writer.day_records.DayRecords(self.vault).read("261014")["date"], "261014")

    def test_multi_date_effort_stage_rejected_before_any_write(self):
        with self.assertRaisesRegex(ValueError, "exactly one"):
            writer.apply_snapshot(self.data, self.vault, self.scratch, self.stage,
                                  project_root=PROJECT_ROOT, core=core, project_stage="unused")
        self.assertFalse((self.vault / ".gjc").exists())

    def test_retained_sources_merge_committed_inputs_and_matches(self):
        data = snapshot(("261014",))
        data.update(today=None, kept={"261014": ["slack", "sessions"]})
        old = snapshot(("261014",))
        old["sessions"] = [session()]
        old["slack"]["261014"]["channels"] = {"dev": 2}
        old["matches"]["261014"]["project_of"] = {"session gjc/s1": "A", "slack dev": "A"}
        prior = writer.day_records.from_snapshot(old, "261014")
        with patch.object(writer.day_records.DayRecords, "read", return_value=prior):
            effective = writer.effective_snapshot(data, self.vault)
        self.assertEqual(effective["sessions"], old["sessions"])
        self.assertEqual(effective["slack"], old["slack"])
        self.assertEqual(effective["matches"], old["matches"])
        self.assertEqual(writer.day_records.from_snapshot(effective, "261014")["sources"]["sessions"], old["sessions"])
        self.assertNotIn("kept", effective)

        multi = snapshot(("261013", "261014"))
        multi.update(today=None, kept={"261014": ["sessions"]}, sessions={"status": "error", "error": "unavailable"})
        with patch.object(writer.day_records.DayRecords, "read", return_value=prior):
            effective = writer.effective_snapshot(multi, self.vault)
        self.assertEqual(effective["sessions"]["status"], "partial")
        self.assertEqual(effective["sessions"]["rows"], old["sessions"])
        data["sessions"] = {"status": "error", "error": "unavailable"}
        with patch.object(writer.day_records.DayRecords, "read", return_value=prior):
            effective = writer.effective_snapshot(data, self.vault)
        self.assertEqual(effective["sessions"], old["sessions"])

    @staticmethod
    def staged_content(result, date="261014"):
        row = next(row for row in result["staged"] if row["path"].endswith(date + ".md"))
        return Path(row["staged_path"]).read_bytes()

    def test_render_is_pure_and_returns_only_selected_canonical_paths(self):
        before = copy.deepcopy(self.data)
        rendered = writer.render_snapshot(self.data, self.vault, core=core)
        self.assertEqual(set(rendered), {path for date in self.data["dates"]
                                         for path in (writer.note_path(self.vault, date), writer.log_path(self.vault, date))})
        self.assertFalse((self.vault / "Daily").exists())
        self.assertFalse(list(self.vault.rglob("*.md")))
        self.assertEqual(self.data, before)

    def test_canonical_core_is_a_required_explicit_dependency(self):
        with self.assertRaises(TypeError):
            writer.render_snapshot(self.data, self.vault)
        with self.assertRaises(TypeError):
            writer.stage_snapshot(self.data, self.vault, self.stage, project_root=PROJECT_ROOT)
        self.assertFalse(self.stage.exists())

    def test_render_preserves_unowned_yaml_bytes_and_authored_prose(self):
        retained = [
            "title: '261014' # authored title comment",
            "aliases: [literal_alias] # authored flow list",
            "manual: {owner: 'me'} # authored unrelated mapping",
        ]
        original = ("---\ntype: daily\n" + retained[0] + "\ndate: 2026-10-14\n" +
                    retained[1] + "\ntags: []\n" + retained[2] + "\n---\n\n" +
                    "# 261014\n\n## TODO\n\n- [ ] Preserve this task\n\n## Personal\n\nAuthored prose.\n")
        path = self.archive(content=original)
        before = path.stat().st_mtime_ns
        result = writer.render_snapshot(snapshot(("261014",)), self.vault, core=core)[path]
        for line in retained:
            self.assertIn(line + "\n", result)
        self.assertIn("- [ ] Preserve this task", result)
        self.assertIn("## Personal\n\nAuthored prose.\n", result)
        self.assertEqual(path.read_bytes(), original.encode())
        self.assertEqual(path.stat().st_mtime_ns, before)

    def test_existing_note_without_canonical_metadata_blocks_for_migration(self):
        path = writer.note_path(self.vault, "261014")
        path.parent.mkdir(parents=True)
        path.write_text("# Existing note\n\n## TODO\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "reviewed migration"):
            writer.render_snapshot(snapshot(("261014",)), self.vault, core=core)
        self.assertEqual(path.read_text(encoding="utf-8"), "# Existing note\n\n## TODO\n")

    def test_unselected_today_stays_out_of_the_batch(self):
        now = core.dt.date.today()
        today_name, yesterday = now.strftime("%y%m%d"), (now - writer.timedelta(days=1)).strftime("%y%m%d")
        data = snapshot((yesterday,))
        data["today"] = today_name
        data["github"]["coverage"] = {"start": (writer.day(today_name) - writer.timedelta(days=7)).isoformat(),
                                      "end_exclusive": writer.day(today_name).isoformat()}
        data["knowledge_links"] = [{
            "topic_path": "Project/Herdr/_index",
            "reason": "Frozen authored context.",
            "source_refs": [source_ref("Project/Herdr/Design.md")],
        }]
        today_original = (f'---\ntype: daily\ntitle: "{today_name}"\ndate: {now.isoformat()}\naliases: []\ntags: []\n'
                          "daily_schema: 2\nstats: {github: null, slack: null, sessions: null}\n"
                          f"stat_coverage: {{}}\n---\n\n# {today_name}\n\n## TODO\n\n- [ ] Keep this task\n")
        today = self.archive(today_name, today_original)
        rendered = writer.render_snapshot(data, self.vault, core=core)
        self.assertEqual(set(rendered), {writer.note_path(self.vault, yesterday), writer.log_path(self.vault, yesterday)})
        self.assertNotIn("## Workflow Insights", rendered[writer.note_path(self.vault, yesterday)])
        self.assertNotIn("Knowledge context", rendered[writer.note_path(self.vault, yesterday)])
        self.assertEqual(today.read_text(), today_original)
        self.assertIn("## Atlas", rendered[writer.note_path(self.vault, yesterday)])
        result = self.stage_data(data)
        yesterday_path = writer.note_path(self.vault, yesterday).relative_to(self.vault).as_posix()
        log_path = writer.log_path(self.vault, yesterday).relative_to(self.vault).as_posix()
        self.assertEqual(result["days"].keys(), {yesterday})
        self.assertEqual(result["canonical_notes"], {yesterday: yesterday_path})
        self.assertEqual({row["path"] for row in result["staged"]}, {yesterday_path, log_path})
        self.assertEqual(today.read_text(), today_original)

    def test_unselected_today_does_not_require_a_setup_note(self):
        rendered = writer.render_snapshot(snapshot(("261013",)), self.vault, core=core)
        self.assertEqual(set(rendered), {writer.note_path(self.vault, "261013"), writer.log_path(self.vault, "261013")})
        self.assertFalse(writer.note_path(self.vault, "261014").exists())

    def test_staged_result_preserves_frozen_knowledge_refs(self):
        data = snapshot(("261014",))
        link = {"topic_path": "Project/Herdr/_index", "reason": "Selected authored context.",
                "source_refs": [source_ref("Project/Herdr/Design.md")]}
        data["knowledge_links"] = [link]
        data["wikilinks"] = {"Design": "[[Project/Other/_index]]"}
        result = self.stage_data(data)
        self.assertEqual(result["knowledge_refs"], [link])
        result["knowledge_refs"][0]["reason"] = "mutated result"
        self.assertEqual(data["knowledge_links"], [link])
        content = self.staged_content(result)
        self.assertNotIn("Project/Herdr/Design.md", content.decode("utf-8"))
        self.assertNotIn("vault:Project/Herdr/Design.md", content.decode("utf-8"))
        self.assertNotIn("Project/Other/_index", content.decode("utf-8"))
        row = result["staged"][0]
        self.assertEqual(row["after_sha256"], hashlib.sha256(content).hexdigest())
        self.assertIsNone(row["before_sha256"])

    def test_seven_kst_date_boundary_rejects_an_eighth_date_before_staging(self):
        data = snapshot(("261007",))
        with self.assertRaisesRegex(ValueError, "seven KST dates"):
            self.stage_data(data)
        self.assertFalse(self.stage.exists())

    def test_all_seven_selected_dates_are_staged_without_an_eighth(self):
        dates = tuple((writer.day("261014") - writer.timedelta(days=offset)).strftime("%y%m%d")
                      for offset in range(6, -1, -1))
        result = self.stage_data(snapshot(dates))
        self.assertEqual(set(result["days"]), set(dates))
        self.assertEqual(set(result["canonical_notes"]), set(dates))
        self.assertEqual({Path(row["path"]).stem for row in result["staged"]}, set(dates))
        self.assertEqual(len(result["staged"]), 14)

    def test_stage_only_preserves_final_bytes_mtime_and_missing_note_paths(self):
        existing = self.archive(content=b"# Personal\n\n## TODO\n\n- [ ] Keep\n")
        before_bytes = existing.read_bytes()
        before_mtime = existing.stat().st_mtime_ns
        result = self.stage_data()
        self.assertEqual(existing.read_bytes(), before_bytes)
        self.assertEqual(existing.stat().st_mtime_ns, before_mtime)
        self.assertFalse(writer.note_path(self.vault, "261013").exists())
        self.assertEqual(result["canonical_notes"], {
            "261013": "Calendar/Daily/26-10/261013.md", "261014": "Calendar/Daily/26-10/261014.md"})
        existing_entry = next(row for row in result["staged"] if row["path"].endswith("Daily/26-10/261014.md"))
        self.assertEqual(existing_entry["before_sha256"], hashlib.sha256(before_bytes).hexdigest())
        self.assertNotIn("written", result)
        self.assertNotIn("applied", result)

    def test_missing_final_note_parent_is_never_created(self):
        data = snapshot(("261014",))
        result = self.stage_data(data)
        self.assertFalse((self.vault / "Daily").exists())
        self.assertFalse(writer.note_path(self.vault, "261014").exists())
        self.assertTrue(Path(result["staged"][0]["staged_path"]).is_file())

    def test_identical_stage_is_not_rewritten_and_drift_is_refused(self):
        first = self.stage_data(snapshot(("261014",)))
        paths = [Path(row["staged_path"]) for row in first["staged"]]
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
        with patch.object(writer, "_write_stage_artifact", side_effect=AssertionError("rewrite")):
            second = self.stage_data(snapshot(("261014",)))
        self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths})
        self.assertEqual(first, second)
        paths[0].write_bytes(b"intervening stage edit")
        with self.assertRaisesRegex(ValueError, "Staged artifact drift"):
            self.stage_data(snapshot(("261014",)))

    def test_matching_divergent_empty_and_symlink_legacy_notes_all_block(self):
        cases = ("matching", "divergent", "empty", "symlink")
        for case in cases:
            with self.subTest(case=case):
                root = self.scratch / case
                vault = root / "vault"
                vault.mkdir(parents=True)
                stage = root / "stage"
                canonical = writer.note_path(vault, "261014")
                canonical.parent.mkdir(parents=True)
                canonical.write_bytes(b"# Canonical\n")
                legacy = vault / "261014.md"
                if case == "matching":
                    legacy.write_bytes(canonical.read_bytes())
                elif case == "divergent":
                    legacy.write_bytes(b"# Different\n")
                elif case == "empty":
                    legacy.touch()
                else:
                    target = root / "target.md"
                    target.write_bytes(canonical.read_bytes())
                    legacy.symlink_to(target)
                with self.assertRaisesRegex(ValueError, "migration-required"):
                    writer.stage_snapshot(snapshot(("261014",)), vault, stage,
                                          project_root=PROJECT_ROOT, core=core)
                self.assertTrue(legacy.is_symlink() if case == "symlink" else legacy.exists())
                self.assertFalse(stage.exists())
                self.assertEqual(canonical.read_bytes(), b"# Canonical\n")

    def test_empty_or_symlink_canonical_collisions_block(self):
        for case in ("empty", "symlink"):
            with self.subTest(case=case):
                root = self.scratch / ("canonical-" + case)
                vault = root / "vault"
                vault.mkdir(parents=True)
                canonical = writer.note_path(vault, "261014")
                canonical.parent.mkdir(parents=True)
                if case == "empty":
                    canonical.touch()
                else:
                    target = root / "target.md"
                    target.write_text("# Outside\n", encoding="utf-8")
                    canonical.symlink_to(target)
                with self.assertRaisesRegex(ValueError, "empty|symlink"):
                    writer.stage_snapshot(snapshot(("261014",)), vault, root / "stage",
                                          project_root=PROJECT_ROOT, core=core)
                self.assertFalse((root / "stage").exists())

    def test_full_batch_errors_and_bad_paths_fail_before_stage_artifacts(self):
        data = snapshot()
        data["sessions"] = [session(), session()]
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.stage_data(data)
        self.assertFalse(self.stage.exists())

        data = snapshot()
        first = self.archive("261013", "# Valid first note\n")
        later = self.archive("261014")
        later.mkdir()
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            self.stage_data(data)
        self.assertTrue(first.is_file())
        self.assertFalse(self.stage.exists())

    def test_failed_sources_are_null_while_other_successes_and_todos_remain(self):
        data = snapshot(("261014",))
        data["slack"]["261014"] = {"status": "error", "error": "Search failed"}
        commit = {"repo": "owner/repo", "sha": "abc123", "message": "Keep successful GitHub",
                  "timestamp": "2026-10-14T01:00:00Z", "insertions": 2, "deletions": 1,
                  "files_changed": 1}
        data["github"]["days"]["2026-10-14"]["commits"] = [commit]
        data["sessions"] = [session()]
        data["matches"]["261014"]["unclassified"] = ["owner/repo", "session gjc/s1"]
        authored = "# Note\n\n## TODO\n\n- [ ] Keep this task\n\n## Journal\n\nAuthored prose.\n"
        self.archive(content=authored)
        result = self.stage_data(data)
        content = self.staged_content(result)
        meta = metadata(content.decode("utf-8"))
        self.assertEqual(meta["daily_schema"], 3)
        self.assertIsNone(meta["stats"]["slack"])
        self.assertIsNotNone(meta["stats"]["github"])
        self.assertIsNotNone(meta["stats"]["sessions"])
        self.assertIn("Source failure: Slack", content.decode("utf-8"))
        log = next(Path(row["staged_path"]).read_text() for row in result["staged"] if "/Logs/" in row["path"])
        self.assertIn("- **repo** 1 commits +2 -1", log)
        self.assertIn("Inspect source", log)
        self.assertIn("- [ ] Keep this task", content.decode("utf-8"))
        self.assertIn("Authored prose.", content.decode("utf-8"))

    def test_failed_session_statistics_are_null_not_zero(self):
        data = snapshot(("261014",))
        data["github"] = {"status": "error", "error": "API denied"}
        data["sessions"] = {"status": "error", "error": "Malformed transcript"}
        result = self.stage_data(data)
        content = self.staged_content(result, "261014").decode("utf-8")
        self.assertIsNone(metadata(content)["stats"]["github"])
        self.assertIsNone(metadata(content)["stats"]["sessions"])
        self.assertIsNone(result["batch_sessions"])
        self.assertIsNone(result["days"]["261014"]["session_count"])
        self.assertIn("Source failure: Sessions", content)
        self.assertIn("Source failure: GitHub", content)
        self.assertNotIn("- Slack:", content)
        log = next(Path(row["staged_path"]).read_text() for row in result["staged"] if "/Logs/" in row["path"])
        self.assertIn("## Errors - WARNING: Unavailable", log)
        self.assertIn("## Slack - No activity", log)

    def test_source_byte_change_during_render_aborts_before_staging(self):
        data = snapshot(("261014",))
        canonical = self.archive(content="# Original\n")
        real_operations = writer.operations_sections

        def mutate(source, date):
            result = real_operations(source, date)
            canonical.write_text("# User intervened\n", encoding="utf-8")
            return result

        with patch.object(writer, "operations_sections", side_effect=mutate):
            with self.assertRaisesRegex(RuntimeError, "Intervening modification"):
                self.stage_data(data)
        self.assertEqual(canonical.read_text(encoding="utf-8"), "# User intervened\n")
        self.assertFalse(self.stage.exists())

    def test_stage_root_must_stay_under_an_explicit_gjc_directory(self):
        outside = PROJECT_ROOT / "stage-outside-gjc"
        with self.assertRaisesRegex(ValueError, "inside project_root/.gjc or vault/.gjc"):
            self.stage_data(snapshot(("261014",)), outside)
        self.assertFalse(outside.exists())

    def test_summary_leads_the_note_and_says_what_was_done(self):
        self.data["summaries"]["261013"] = {
            "overview": "Shipped the gateway retry.",
            "projects": [{"name": "gateway", "did": ["Retried idle sockets (gateway#4)"],
                          "next": "Watch the error rate"}]}
        rendered = writer.render_snapshot(self.data, self.vault, core=core)
        content = rendered[writer.note_path(self.vault, "261013")]
        self.assertIn("## Focus\n\nShipped the gateway retry.", content)
        self.assertIn("### gateway\n- Retried idle sockets (gateway#4)", content)
        self.assertIn("- gateway: Watch the error rate", content)
        self.assertLess(content.index("## Focus"), content.index("## Efforts"))
        self.assertLess(content.index("## TODO"), content.index("## Focus"))
        for broken in ({}, {"261013": self.data["summaries"]["261013"]},
                       dict(self.data["summaries"], **{"261013": {"overview": "", "projects": []}}),
                       dict(self.data["summaries"], **{"261013": {"overview": "x", "projects": [
                           {"name": "gateway", "did": []}]}})):
            data = copy.deepcopy(self.data)
            data["summaries"] = broken
            with self.subTest(summaries=broken), self.assertRaises(ValueError):
                writer.render_snapshot(data, self.vault, core=core)

    def test_decisions_and_insights_lead_the_summary(self):
        self.data["summaries"]["261013"] = {
            "overview": "Done.", "decisions": ["SSM only (s1)"], "insights": ["Probe was too tight (s2)"],
            "projects": [{"name": "gateway", "did": ["Retried (gateway#4)"]}]}
        content = writer.render_snapshot(self.data, self.vault, core=core)[writer.note_path(self.vault, "261013")]
        self.assertIn("Done.\n\n**결정**\n- SSM only (s1)\n\n**인사이트**\n- Probe was too tight (s2)", content)
        self.assertIn("### gateway\n- Retried (gateway#4)", content)
        broken = copy.deepcopy(self.data)
        broken["summaries"]["261013"]["decisions"] = [""]
        with self.assertRaises(ValueError):
            writer.render_snapshot(broken, self.vault, core=core)

    def test_backfill_keeps_sources_that_aged_out(self):
        data = copy.deepcopy(self.data)
        data.update(today=None, insights=None, kept={"261014": ["slack", "sessions"]})
        data["sessions"] = [row for row in data["sessions"] if row["date"] != "261014"]
        self.archive("261014", "# 261014\n\n## TODO\n\n## Slack - 3 messages\nOld slack.\n\n"
                                "## Sessions\nOld sessions.\n")
        content = writer.render_snapshot(data, self.vault, core=core)[writer.note_path(self.vault, "261014")]
        self.assertIn("## Slack - 3 messages\nOld slack.", content)
        self.assertIn("## Sessions\nOld sessions.", content)
        self.assertIn("## Focus", content)
        for broken in ({"kept": {"261014": ["github"]}}, {"kept": {"261099": ["slack"]}},
                       {"today": self.data["today"], "insights": self.data["insights"]}):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                writer.validate(dict(data, **broken))

    def test_pull_requests_link_to_github_and_equal_subjects_are_not_dropped(self):
        self.assertEqual(writer.pr_ref("o/api", 4), "[#4](https://github.com/o/api/pull/4)")
        self.assertEqual(writer.pr_ref("Mine/a/b", 4), "#4")
        github = self.data["github"]["days"]["2026-10-13"]
        base = {"body": "", "insertions": 1, "deletions": 0, "timestamp": "2026-10-13T01:00:00+09:00",
                "files_changed": 1}
        github["commits"] = [dict(base, repo="o/api", sha="a" * 40, message="fix: patch vite (#9)")]
        github["local_commits"] = [dict(base, repo="Mine/x/api", sha="b" * 40, message="fix: patch vite"),
                                   dict(base, repo="Mine/x/api", sha="c" * 40, message="feat: other")]
        self.data["matches"]["261013"]["unclassified"] = ["o/api", "Mine/x/api"]
        rendered = writer.render_snapshot(self.data, self.vault, core=core)
        self.assertIn("## GitHub - 3 commits (2 local)", rendered[writer.log_path(self.vault, "261013")])

    def test_repository_links_never_nest_inside_hub_headings(self):
        hub = self.vault / "Efforts/On/Personal-Vault/_index.md"
        hub.parent.mkdir(parents=True)
        hub.write_text("# Personal-Vault\n", encoding="utf-8")
        self.data["wikilinks"] = {"Personal-Vault": "[[Project/Personal-Vault/_index]]"}
        self.data["summaries"]["261013"] = {"overview": "Done.", "projects": [
            {"name": "Personal-Vault", "did": ["Home 노트 추가 (522391e)"]}]}
        content = writer.render_snapshot(self.data, self.vault, core=core)[writer.note_path(self.vault, "261013")]
        self.assertIn("### [[Efforts/On/Personal-Vault/_index|Personal-Vault]]\n- Home", content)
        self.assertNotIn("[[Project/[[", content)

    def test_repository_links_keep_the_matched_name_visible(self):
        self.data["wikilinks"] = {"kimp": "[[Project/Quant/_index]]"}
        self.data["summaries"]["261013"] = {"overview": "Done.", "projects": [
            {"name": "Quant", "did": ["**kimp** 선물 시장 추가 (6d92fc1)"]}]}
        content = writer.render_snapshot(self.data, self.vault, core=core)[writer.note_path(self.vault, "261013")]
        self.assertIn("- **kimp** 선물 시장 추가", content)

    def test_project_headings_link_to_existing_hubs_only(self):
        hub = self.vault / "Efforts/On/Workflow/_index.md"
        hub.parent.mkdir(parents=True)
        hub.write_text("# Workflow\n", encoding="utf-8")
        self.data["summaries"]["261013"] = {"overview": "Done.", "projects": [
            {"name": "Workflow", "did": ["**Mac** Node v24 (session 01a15df7)"]},
            {"name": "Unlisted", "did": ["무언가 (abc1234)"]},
            {"name": "Transition", "did": ["토스 이력서 수정 (session 01a22fea)"]}]}
        content = writer.render_snapshot(self.data, self.vault, core=core)[writer.note_path(self.vault, "261013")]
        self.assertIn("### [[Efforts/On/Workflow/_index|Workflow]]\n- **Mac** Node v24", content)
        self.assertIn("### Unlisted\n", content)
        self.assertIn("### Transition\n- 토스 이력서 수정", content)

    def test_project_proposals_render_for_the_owner_and_stay_out_of_project_timelines(self):
        self.data["summaries"]["261013"] = {
            "overview": "Done.", "projects": [{"name": "Workflow", "did": ["**Mac** Node v24 (session 01a15df7)"]}],
            "proposals": [{"unit": "session 01a15d99", "project": "HanKey", "new_project": True,
                           "reason": "한영 전환 앱 개발"}]}
        content = writer.render_snapshot(self.data, self.vault, core=core)[writer.note_path(self.vault, "261013")]
        self.assertIn("- Pending effort match: session 01a15d99 -> HanKey: 한영 전환 앱 개발", content)
        self.assertGreater(content.index("Pending effort match"), content.index("## Next"))
        self.assertIn("### Workflow\n- **Mac** Node v24 (session 01a15df7)", content)
        broken = copy.deepcopy(self.data)
        broken["summaries"]["261013"]["proposals"] = [{"unit": "x", "project": "y"}]
        with self.assertRaises(ValueError):
            writer.render_snapshot(broken, self.vault, core=core)

    def test_records_under_the_summary_are_one_line_each(self):
        github = self.data["github"]["days"]["2026-10-13"]
        capture = {"repo": "o/vault", "message": "Research: capture", "body": "",
                   "insertions": 5, "deletions": 0, "timestamp": "2026-10-13T01:00:00+09:00"}
        github["commits"] = [dict(capture, sha=f"{i:040x}", files_changed=1) for i in range(3)] + [
            {"repo": "o/api", "sha": "f" * 40, "message": "fix(api): retry", "body": "Idle sockets drop.",
             "insertions": 9, "deletions": 2, "timestamp": "2026-10-13T02:00:00+09:00", "files_changed": 1}]
        github["pull_requests"] = [{"repo": "o/api", "number": 4, "title": "Retry", "events": ["opened"],
                                    "additions": 9, "deletions": 2, "body": "Adds retries."}]
        self.data["slack"]["261013"].update(messages_sent=1, channels={"#ops": 1}, my_messages=[
            {"channel": "#ops", "time": "10:05", "text": "Deploying the retry now"}])
        self.data["sessions"] = [session("261013", exchanges=[
            {"at": "09:00", "prompt": "Fix the retry bug", "result": "Fixed and deployed."}])]
        self.data["matches"]["261013"]["unclassified"] = ["o/vault", "o/api", "slack #ops", "session gjc/s1"]
        content = writer.render_snapshot(self.data, self.vault, core=core)[
            writer.note_path(self.vault, "261013")]
        self.data["sessions"].append(session("261013", "s2", project="writer", title="x" * 80, error_count=4))
        self.data["matches"]["261013"]["unclassified"].append("session gjc/s2")
        content = writer.render_snapshot(self.data, self.vault, core=core)[writer.log_path(self.vault, "261013")]
        section = lambda name: content[content.index("## " + name):].split("\n## ", 1)[0].rstrip("\n")
        self.assertEqual(section("GitHub").splitlines()[2:], [
            "- **vault** 3 commits +15 -0", "- **api** 1 commits +9 -2 · 1 PR opened ([#4](https://github.com/o/api/pull/4))"])
        pr = lambda number, event: {"number": number, "events": [event]}
        self.assertEqual(writer.repo_line("o/big", [], [pr(n, "merged") for n in range(10, 16)] + [pr(20, "opened")]),
                         "- **big** 6 PR merged ([#10](https://github.com/o/big/pull/10)-[#15](https://github.com/o/big/pull/15))"
                         " · 1 PR opened ([#20](https://github.com/o/big/pull/20))")
        self.assertEqual(section("Slack").splitlines()[2:], ["- **#ops** (1): Deploying the retry now"])
        self.assertIn("## Errors - 0 unresolved, 4 resolution unknown", section("Errors"))
        self.assertNotIn("unresolved: 4", section("Errors"))
        self.assertEqual(section("Sessions").splitlines()[4:], [
            "- **writer** 2 sessions, ~$0.20, 4 raw error events: Inspect source; " + "x" * 47 + "..."])
        for noise in ("Touched:", "read: 9", "Asked:", "Idle sockets drop", "Adds retries",
                      "Coverage:", "Stars", "Identities", "Density"):
            self.assertNotIn(noise, content)

    def test_backfill_renders_past_dates_without_insights(self):
        data = copy.deepcopy(self.data)
        data.update(today=None, insights=None)
        self.archive("261014", "# 261014\n\n## TODO\n- [ ] Keep me\n\n## Workflow Insights\nThat morning.\n")
        content = writer.render_snapshot(data, self.vault, core=core)[writer.note_path(self.vault, "261014")]
        self.assertIn("## Workflow Insights\nThat morning.\n", content)
        self.assertEqual(content.count("## Workflow Insights"), 1)
        self.assertEqual(writer.run_label(data), "backfill-261014")
        for broken in ({"knowledge_links": [{"topic_path": "x"}]},
                       {"dates": [writer.datetime.now(writer.KST).strftime("%y%m%d")]}):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                writer.validate(dict(data, **broken))

    def test_legacy_sections_are_preserved_while_v3_regions_are_added(self):
        self.archive("261013", "# 261013\n\n## TODO\n- [ ] Keep me\n\n"
                               "## GitHub \u2014 3 commits\nOld.\n\n## Claude Sessions \u2014 2\nKept.\n\n"
                               "## Slack \u2014 No activity\n\n## Errors \u2014 clean\n\n## Notes\nMine.\n")
        content = writer.render_snapshot(self.data, self.vault, core=core)[writer.note_path(self.vault, "261013")]
        for heading in ("## Focus", "## Efforts", "## Atlas", "## Operations", "## Next"):
            self.assertEqual(content.count(heading), 1, heading)
        self.assertIn("## Claude Sessions \u2014 2\nKept.", content)
        self.assertIn("## Notes\nMine.", content)
        self.assertIn("## GitHub \u2014 3 commits\nOld.", content)

    def test_sections_split_by_authored_ones_are_replaced_in_place(self):
        header = core.patch_frontmatter("", {"type": "daily", "title": "261013", "date": "2026-10-13",
                                             "aliases": [], "tags": [], "daily_schema": 3, "stats": {},
                                             "stat_coverage": {}})
        self.archive("261013", header + "# 261013\n\n## TODO\n- [ ] Keep me\n\n## GitHub - old\nOld.\n\n"
                                        "## Skill Usage\nAuthored.\n\n## Slack - old\nOld.\n")
        path = writer.note_path(self.vault, "261013")
        before = path.read_text(encoding="utf-8")
        after = writer.render_snapshot(self.data, self.vault, core=core)[path]
        headings = [line.split(" - ")[0] for line in after.splitlines() if line.startswith("## ")]
        self.assertEqual(headings, ["## TODO", "## GitHub", "## Skill Usage", "## Slack", "## Focus",
                                    "## Efforts", "## Atlas", "## Operations", "## Next"])
        self.assertIn("## Skill Usage\nAuthored.\n", after)
        core._validate_patch(path.relative_to(self.vault).as_posix(), "daily", before,
                             after, "patch")

    def test_local_commits_count_in_the_github_record(self):
        day = self.data["github"]["days"]["2026-10-13"]
        day["local_commits"] = [{"repo": "Mine/tool", "sha": "e" * 40, "message": "fix: unpushed", "body": "",
                                 "insertions": 4, "deletions": 1, "timestamp": "2026-10-13T03:00:00+09:00",
                                 "files_changed": 1, "pushed": False, "source": "local"}]
        self.data["matches"]["261013"]["unclassified"] = ["Mine/tool"]
        rendered = writer.render_snapshot(self.data, self.vault, core=core)
        self.assertIn("## GitHub - 1 commits (1 local), 0 PRs merged, +4 -1\n", rendered[writer.log_path(self.vault, "261013")])
        self.assertIn("- **tool** 1 commits +4 -1", rendered[writer.log_path(self.vault, "261013")])
        self.assertIn("local_commits: 1", rendered[writer.note_path(self.vault, "261013")])

    def test_standalone_invocation_fails_with_installed_stage_guidance(self):
        completed = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True,
                                   text=True, check=False)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("installed knowledge daily stage command", completed.stderr)


if __name__ == "__main__":
    unittest.main()
