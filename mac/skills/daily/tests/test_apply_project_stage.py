"""Contract tests for the single guarded Daily project-stage apply."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "mac/skills/daily/scripts/apply_project_stage.py"
CORE_PATH = ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py"
CORE_SPEC = importlib.util.spec_from_file_location("daily_project_stage_test_core", CORE_PATH)
core = importlib.util.module_from_spec(CORE_SPEC)
sys.modules[CORE_SPEC.name] = core
CORE_SPEC.loader.exec_module(core)
SPEC = importlib.util.spec_from_file_location("apply_project_stage", SCRIPT)
apply_project_stage = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = apply_project_stage
SPEC.loader.exec_module(apply_project_stage)
sys.path.insert(0, str(SCRIPT.parent))
import day_records


class ApplyProjectStageTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / ".gjc" / "test-scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(
            prefix="daily-project-stage-", dir=scratch
        )
        self.base = Path(self.temporary.name)
        self.vault = self.base / "vault"
        self.vault.mkdir()
        self.hub = self.vault / "Efforts" / "On" / "Acme" / "_index.md"
        self.original_hub = (
            "---\ntype: project\ntitle: Acme\nmention_30d: 1\n---\n"
            "# Acme\n\nOverview.\n"
        )
        self.hub.parent.mkdir(parents=True)
        self.hub.write_text(self.original_hub, encoding="utf-8")
        subprocess.run(["git", "-C", str(self.vault), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.vault), "add", "Efforts"], check=True)
        subprocess.run([
            "git", "-C", str(self.vault), "-c", "user.name=Daily Test",
            "-c", "user.email=daily-test@example.invalid", "commit", "-qm", "fixture",
        ], check=True)

        self.project_root = self.base / "project"
        self.source_root = self.project_root / "oci-gajaeway" / "knowledge"
        self.runtime = self.project_root / "var" / "knowledge" / "runtime"
        self.config_path = self.base / "config.json"
        self._configure_runtime()
        store = day_records.DayRecords(self.vault)
        self.revision = store.freeze({"version": 3, "date": "261023"})
        receipt = self.base / "daily-receipt.json"
        files = []
        for relative in ("Calendar/Daily/26-10/261023.md", "Calendar/Logs/261023.md"):
            artifact = self.vault / relative
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_text(relative)
            files.append({"path": relative, "before_sha256": None, "after_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()})
        manifest = {"schema": core.SCHEMA, "root": str(self.vault), "writer": "daily", "release": "fixture", "moves": [],
                    "run_id": "daily-261023-" + self.revision, "files": files}
        manifest_path = self.base / "daily-manifest.json"
        manifest_path.write_text(json.dumps(manifest))
        manifest_hash = hashlib.sha256(json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        receipt.write_text(json.dumps({"schema": core.SCHEMA, "run_id": manifest["run_id"], "release": "fixture", "epoch": 1, "manifest_sha256": manifest_hash,
                                       "write_state": "applied", "conflicts": [], "files": files}))
        with store.locked("261023"):
            with patch.object(core, "require_lease"):
                store.commit("261023", self.revision, receipt, None, manifest_path=manifest_path,
                             core=core, lease=SimpleNamespace(release="fixture", epoch=1))

    def tearDown(self):
        self.temporary.cleanup()

    def _configure_runtime(self):
        (self.runtime / "state").mkdir(parents=True, exist_ok=True)
        installed_core = self.source_root / "vault-pipeline" / "vault.py"
        installed_core.parent.mkdir(parents=True, exist_ok=True)
        installed_core.write_bytes(CORE_PATH.read_bytes())
        pinned = self.source_root / "pinned.txt"
        pinned.write_text("fixture\n", encoding="utf-8")
        install = {
            "schema": core.SCHEMA,
            "release": "project-stage-test",
            "project_root": str(self.project_root.resolve()),
            "source_root": str(self.source_root.resolve()),
            "vault": str(self.vault.resolve()),
            "db": str((self.runtime / "data" / "index.db").resolve()),
            "python": sys.executable,
            "files": {
                "vault-pipeline/vault.py": hashlib.sha256(installed_core.read_bytes()).hexdigest(),
                "pinned.txt": hashlib.sha256(pinned.read_bytes()).hexdigest(),
            },
            "sources": None,
        }
        release = {
            "schema": core.SCHEMA,
            "release": install["release"],
            "epoch": 1,
            "phase": "active",
            "manifest_sha256": core.install_manifest_sha256(install),
        }
        (self.runtime / "install.json").write_text(json.dumps(install), encoding="utf-8")
        (self.runtime / "state" / "release.json").write_text(
            json.dumps(release), encoding="utf-8"
        )
        self.config_path.write_text(json.dumps({
            "knowledge": {
                "runtime": str(self.runtime),
                "vault": str(self.vault),
                "search": str(self.runtime / "bin" / "knowledge"),
            }
        }), encoding="utf-8")

    def make_stage(self, files=None):
        stage = (
            self.vault / ".gjc" / "evidence" / "daily-261023"
            / "project-stage-fixture"
        )
        (stage / "files").mkdir(parents=True, exist_ok=True)
        metadata = {
            "schema": "daily.project-stage.v1",
            "vault": str(self.vault),
            "runtime": str(self.runtime),
            "baseline": core._git_head(self.vault),
            "revision": self.revision,
        }
        (stage / "stage.json").write_text(
            json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        for relative, content in (files or {}).items():
            if relative.startswith("Project/Acme/"):
                relative = relative.replace("Project/Acme/", "Efforts/On/Acme/", 1)
            elif relative.startswith("Project/"):
                relative = relative.replace("Project/", "Efforts/", 1)
            path = stage / "files" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, str):
                content = content.encode("utf-8")
            path.write_bytes(content)
        return stage

    def run_command(self, argv):
        errors, output = io.StringIO(), io.StringIO()
        if argv[0] == "apply":
            argv = ["apply-committed", *argv[1:]]
        elif argv[0] == "init":
            argv = [*argv, "--provisional", self.revision]
        with (patch.object(apply_project_stage, "CONFIG_PATH", self.config_path),
              patch.object(apply_project_stage, "_load_core", return_value=core),
              contextlib.redirect_stderr(errors), contextlib.redirect_stdout(output)):
            result = apply_project_stage.main(argv)
        return result, output.getvalue(), errors.getvalue()

    def test_all_staged_project_outputs_apply_in_one_verified_receipt(self):
        # a blank line before the new heading would change the authored section above it
        after_hub = self.original_hub.replace("mention_30d: 1", "mention_30d: 2") + (
            "## Weekly Log\n\n### This Week (26-W42) - 2026-10-19 → 2026-10-25\n\n"
            "*Idle this week.*\n"
        )
        dashboard = "---\ntype: project\ntitle: Dashboard\ndate: 2026-10-23\nproject: Dashboard\ntags: []\naliases: []\n---\n# Dashboard\n"
        activity = "---\ntype: project\ntitle: Acme\ndate: 2026-10-23\nproject: Acme\ntags: []\naliases: []\n---\n# Activity\n\nObserved.\n"
        stage = self.make_stage({
            "Efforts/On/Acme/_index.md": after_hub,
            "Efforts/_dashboard.md": dashboard,
            "Efforts/On/Acme/activity/26-W42.md": activity,
        })

        result, output, error = self.run_command(["apply", "--stage", str(stage)])
        self.assertEqual(result, 0, error)
        summary = json.loads(output)
        self.assertEqual(summary["files"], [
            "Efforts/On/Acme/_index.md",
            "Efforts/On/Acme/activity/26-W42.md",
            "Efforts/_dashboard.md",
        ])
        self.assertEqual(self.hub.read_text(encoding="utf-8"), after_hub)
        self.assertEqual((self.vault / "Efforts" / "_dashboard.md").read_text(encoding="utf-8"), dashboard)
        self.assertEqual((self.vault / "Efforts" / "On" / "Acme" / "activity" / "26-W42.md").read_text(encoding="utf-8"), activity)

        receipt_path = Path(summary["receipt"])
        manifest_path = stage / "manifest.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual([item["regions"] for item in manifest["files"]], [
            ["daily:project-metadata:mention_30d", "daily:project-weekly-log"],
            ["daily:project-activity"], ["daily:project-dashboard"],
        ])
        manifest_hash = hashlib.sha256(json.dumps(
            manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        self.assertEqual(receipt["schema"], core.SCHEMA)
        self.assertEqual(receipt["write_state"], "applied")
        self.assertEqual(receipt["manifest_sha256"], manifest_hash)
        self.assertEqual(len(receipt["files"]), 3)

    def test_stale_baseline_is_refused_before_lease_or_apply_artifacts(self):
        stage = self.make_stage({"Project/_dashboard.md": "---\ntype: project\ntitle: Dashboard\ndate: 2026-10-23\nproject: Dashboard\ntags: []\naliases: []\n---\n# Dashboard\n"})
        stage_json = stage / "stage.json"
        metadata = json.loads(stage_json.read_text(encoding="utf-8"))
        metadata["baseline"] = "0" * 40
        stage_json.write_text(json.dumps(metadata), encoding="utf-8")
        with patch.object(core, "write_lease") as lease:
            result, _output, error = self.run_command(["apply", "--stage", str(stage)])
        self.assertNotEqual(result, 0)
        self.assertIn("baseline", error)
        lease.assert_not_called()
        self.assertFalse((stage / "manifest.json").exists())
        self.assertFalse((self.vault / "Efforts" / "_dashboard.md").exists())

    def test_staged_symlink_is_refused_without_changing_the_vault(self):
        stage = self.make_stage()
        outside = self.base / "outside.md"
        outside.write_text("---\ntype: dashboard\n---\n# External\n", encoding="utf-8")
        staged = stage / "files" / "Efforts" / "_dashboard.md"
        staged.parent.mkdir(parents=True)
        staged.symlink_to(outside)
        result, _output, error = self.run_command(["apply", "--stage", str(stage)])
        self.assertNotEqual(result, 0)
        self.assertIn("Symlink", error)
        self.assertFalse((self.vault / "Efforts" / "_dashboard.md").exists())
        self.assertFalse((stage / "manifest.json").exists())

    def test_non_utf8_staged_file_is_refused(self):
        stage = self.make_stage({"Project/_dashboard.md": b"\xff"})
        result, _output, error = self.run_command(["apply", "--stage", str(stage)])
        self.assertNotEqual(result, 0)
        self.assertIn("UTF-8", error)
        self.assertFalse((self.vault / "Efforts" / "_dashboard.md").exists())
        self.assertFalse((stage / "manifest.json").exists())

    def test_identical_staged_file_is_skipped_without_a_lease_or_receipt(self):
        stage = self.make_stage({"Project/Acme/_index.md": self.original_hub})
        before = self.hub.read_bytes()
        with patch.object(core, "write_lease") as lease:
            result, output, error = self.run_command(["apply", "--stage", str(stage)])
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output), {"files": [], "receipt": None})
        lease.assert_not_called()
        self.assertEqual(self.hub.read_bytes(), before)
        for name in ("manifest.json", "journal.json", "receipt.json"):
            self.assertFalse((stage / name).exists())

    def test_empty_stage_is_a_noop_without_a_lease_or_receipt(self):
        stage = self.make_stage()
        before = self.hub.read_bytes()
        with patch.object(core, "write_lease") as lease:
            result, output, error = self.run_command(["apply", "--stage", str(stage)])
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output), {"files": [], "receipt": None})
        lease.assert_not_called()
        self.assertEqual(self.hub.read_bytes(), before)
        for name in ("manifest.json", "journal.json", "receipt.json"):
            self.assertFalse((stage / name).exists())

    def test_init_creates_kst_stage_with_private_permissions(self):
        result, output, error = self.run_command(["init"])
        self.assertEqual(result, 0, error)
        stage = Path(output.strip())
        self.assertTrue(stage.is_absolute())
        self.assertRegex(stage.parent.name, r"daily-\d{6}\Z")
        self.assertRegex(stage.name, r"project-stage-[0-9a-f-]{36}\Z")
        self.assertEqual(stat.S_IMODE(stage.stat().st_mode), 0o700)
        metadata = json.loads((stage / "stage.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata, {
            "schema": "daily.project-stage.v1",
            "vault": str(self.vault),
            "runtime": str(self.runtime),
            "baseline": core._git_head(self.vault),
            "revision": self.revision,
        })
        self.assertTrue((stage / "files").is_dir())

    def test_staged_files_outside_files_directory_are_refused(self):
        stage = self.make_stage({"Project/_dashboard.md": "---\ntype: project\ntitle: Dashboard\ndate: 2026-10-23\nproject: Dashboard\ntags: []\naliases: []\n---\n# Dashboard\n"})
        (stage / "unexpected.txt").write_text("no", encoding="utf-8")
        result, _output, error = self.run_command(["apply", "--stage", str(stage)])
        self.assertNotEqual(result, 0)
        self.assertIn("outside files/", error)
        self.assertFalse((self.vault / "Efforts" / "_dashboard.md").exists())


if __name__ == "__main__":
    unittest.main()
