"""Guarded Daily rendering contract tests."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "render_daily.py"
ROOT = SCRIPT.parents[4]
EVIDENCE = ROOT / "evidence/test-evidence/knowledge/01a14d38-3828-738a-b68f-68b33aebb93f"
PROFILE_DIR = tempfile.TemporaryDirectory(prefix="daily-contract-profile-")
PROFILE_PATH = Path(PROFILE_DIR.name) / "profile.json"
PROFILE_PATH.write_text(json.dumps({"github_users": ["ExampleUser", "ExampleOrg"],
                                   "seoyu_root": str(ROOT)}), encoding="utf-8")
os.environ["SEOYU_PROFILE"] = str(PROFILE_PATH)


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


core = load_module("daily_knowledge_core", ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py")
writer = load_module("daily_knowledge_renderer", SCRIPT)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def github_day(date_value: str) -> dict:
    beginning = writer.day(date_value)
    return {
        "status": "complete",
        "users": list(writer._github_identities()),
        "commits": [],
        "pull_requests": [],
        "reviews_given": [],
        "issues": [],
        "stars": [],
        "stats": {},
        "coverage": {
            "activity": "complete",
            "commit_files": "complete",
            "stars": "limited",
            "stars_limitation": "Retained events are not complete history.",
            "start": beginning.isoformat(),
            "end_exclusive": (beginning + timedelta(days=1)).isoformat(),
        },
    }


def daily_snapshot(today):
    dates = [
        (today - timedelta(days=offset)).strftime("%y%m%d")
        for offset in range(6, -1, -1)
    ]
    days = {writer.day(date).strftime("%Y-%m-%d"): github_day(date) for date in dates}
    slack = {
        date: {
            "status": "done",
            "messages_sent": 0,
            "approximate": False,
            "threads": [],
            "decisions": [],
            "channels": {},
            "my_messages": [],
            "telegram_bridge": {"status": "done", "tags": {}},
        }
        for date in dates
    }
    slack[dates[3]] = {"status": "error", "error": "Search unavailable"}
    return {
        "today": today.strftime("%y%m%d"),
        "dates": dates,
        "wikilinks": {},
        "github": {
            "status": "complete",
            "days": days,
            "coverage": {
                "start": writer.day(dates[0]).isoformat(),
                "end_exclusive": (writer.day(dates[-1]) + timedelta(days=1)).isoformat(),
            },
        },
        "slack": slack,
        "sessions": {"status": "error", "error": "Transcript unavailable"},
        "matches": {date: {"project_of": {}, "unclassified": []} for date in dates},
        "insights": {
            "headline": "Observed work remains grounded.",
            "narrative": "Only the frozen snapshot is used.",
            "action": "Review the reported source gaps.",
            "cross_day": "No additional activity is inferred.",
        },
        "knowledge_links": [],
        "summaries": {date: {"overview": "No recorded activity.", "projects": []} for date in dates},
    }


def existing_note(date_value: str, snapshot: dict) -> str:
    date_iso = writer.day(date_value).date().isoformat()
    # stale status suffixes on purpose: a rerender may change them (Core keys the owned section by its prefix)
    body = (
        f"# {date_value}\n\n"
        "## GitHub - Previous\n\nOld generated GitHub section.\n\n"
        "## Errors - Previous\n\nOld generated errors section.\n\n"
        "## Slack - Previous\n\nOld generated Slack section.\n\n"
        "## Sessions\n\nOld generated sessions section.\n\n"
    )
    if date_value == snapshot["today"]:
        body += "## Workflow Insights\n\nOld generated workflow section.\n\n"
    body += (
        "## TODO\n\n- [ ] Preserve this open task\n\n"
        "## Personal\n\nAuthored prose bytes must remain unchanged.\n"
    )
    return (
        "---\n"
        "type: daily\n"
        f'title: "{date_value}"\n'
        f"date: {date_iso}\n"
        "aliases: []\n"
        "tags: []\n"
        "daily_schema: 3\n"
        "stats: {github: null, slack: null, sessions: null}\n"
        "stat_coverage: {}\n"
        "---\n\n"
        + body
    )


class DailyRuntime:
    def __init__(self, base: Path):
        self.project = base / "project"
        self.source = self.project / "oci-gajaeway" / "knowledge"
        self.runtime = self.project / "var/knowledge/runtime"
        self.vault = base / "vault"
        for directory in (self.source, self.runtime / "state", self.vault):
            directory.mkdir(parents=True, exist_ok=True)
        installed_core = self.source / "vault-pipeline/vault.py"
        installed_core.parent.mkdir(parents=True)
        installed_core.write_bytes(
            (ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py").read_bytes()
        )
        pinned_source = self.source / "fixture-source.py"
        pinned_source.write_text("pinned fixture\n", encoding="utf-8")
        install = {
            "schema": core.SCHEMA,
            "release": "daily-fixture-release",
            "project_root": str(self.project.resolve()),
            "source_root": str(self.source.resolve()),
            "vault": str(self.vault.resolve()),
            "db": str((self.runtime / "data/index.db").resolve()),
            "python": sys.executable,
            "files": {
                "vault-pipeline/vault.py": sha(installed_core.read_bytes()),
                "fixture-source.py": sha(pinned_source.read_bytes()),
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
        (self.runtime / "install.json").write_text(
            json.dumps(install), encoding="utf-8"
        )
        (self.runtime / "state/release.json").write_text(
            json.dumps(release), encoding="utf-8"
        )


class DailyKnowledgeContractTests(unittest.TestCase):
    def setUp(self):
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(
            prefix="daily-knowledge-", dir=EVIDENCE
        )
        self.base = Path(self.temporary.name)
        self.workspace = DailyRuntime(self.base)
        self.today = writer.datetime.now().date()
        self.snapshot = daily_snapshot(self.today)
        for date_value in self.snapshot["dates"]:
            path = writer.note_path(self.workspace.vault, date_value)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                existing_note(date_value, self.snapshot), encoding="utf-8"
            )

    def tearDown(self):
        self.temporary.cleanup()

    def apply(self, stage_name: str):
        stage = (
            self.workspace.vault
            / ".gjc/evidence/daily-contract"
            / stage_name
            / "staged"
        )
        return writer.apply_snapshot(
            self.snapshot,
            self.workspace.vault,
            self.workspace.runtime,
            stage,
            project_root=self.workspace.project,
            core=core,
        )

    def test_interactive_guarded_render_preserves_contracts_and_never_sends(self):
        frozen = deepcopy(self.snapshot)
        self.assertEqual(len(self.snapshot["dates"]), 7)
        self.assertEqual(
            {tuple(day["users"]) for day in self.snapshot["github"]["days"].values()},
            {writer._github_identities()},
        )
        originals = {
            writer.note_path(self.workspace.vault, date_value):
            writer.note_path(self.workspace.vault, date_value).read_bytes()
            for date_value in self.snapshot["dates"]
        }

        first = self.apply("first")
        self.assertEqual(self.snapshot, frozen)
        self.assertEqual(set(first["applied_days"]), set(self.snapshot["dates"]))
        preserved = (
            b"## TODO\n\n- [ ] Preserve this open task\n\n"
            b"## Personal\n\nAuthored prose bytes must remain unchanged.\n"
        )
        for date_value, result in first["applied_days"].items():
            receipt = json.loads(Path(result["receipt_path"]).read_text())
            manifest = json.loads(Path(result["manifest_path"]).read_text())
            self.assertEqual(receipt["write_state"], "applied")
            self.assertEqual(len(receipt["files"]), 2)
            self.assertEqual(manifest["schema"], "knowledge/1")
            self.assertEqual(manifest["writer"], "daily")
            self.assertEqual(len(manifest["files"]), 2)
            entry = next(item for item in manifest["files"] if "/Daily/" in item["path"])
            path = self.workspace.vault / entry["path"]
            before = originals[path]
            after = path.read_bytes()
            before_text = before.decode("utf-8")
            after_text = after.decode("utf-8")
            self.assertEqual(entry["before_sha256"], sha(before))
            self.assertEqual(entry["after_sha256"], sha(after))
            self.assertEqual(
                entry["protected_sha256"],
                core.protected_digest(entry["path"], before_text, "daily"),
            )
            self.assertEqual(
                entry["regions"],
                core._validate_patch(
                    entry["path"], "daily", before_text, after_text, "patch"
                ),
            )
            self.assertEqual(
                core.protected_digest(entry["path"], before_text, "daily"),
                core.protected_digest(entry["path"], after_text, "daily"),
            )
            self.assertIn(preserved, after)
            metadata = core.parse_note(after_text)[0]
            self.assertEqual(metadata["daily_schema"], 3)
            self.assertIsNone(metadata["stats"]["sessions"])
            if date_value == self.snapshot["dates"][3]:
                self.assertIsNone(metadata["stats"]["slack"])
                self.assertIn("Source failure: Slack", after_text)

        final_bytes = {path: path.read_bytes() for path in originals}
        final_mtimes = {path: path.stat().st_mtime_ns for path in originals}
        second = self.apply("second")
        self.assertEqual(self.snapshot, frozen)
        self.assertEqual(
            final_bytes, {path: path.read_bytes() for path in originals}
        )
        self.assertEqual(
            final_mtimes, {path: path.stat().st_mtime_ns for path in originals}
        )
        self.assertEqual({date: result["revision"] for date, result in second["applied_days"].items()},
                         {date: result["revision"] for date, result in first["applied_days"].items()})

    def test_config_binds_the_pinned_runtime_search_and_vault(self):
        config = json.loads(
            (ROOT / "mac/skills/daily/config.json").read_text(encoding="utf-8")
        )
        binding = config["knowledge"]
        self.assertEqual(
            binding["runtime"],
            "$SEOYU_ROOT/var/knowledge/runtime",
        )
        self.assertEqual(binding["search"], binding["runtime"] + "/bin/knowledge")
        self.assertEqual(binding["vault"], "$HOME/Documents/Personal-Vault")

    def test_installed_script_loads_authenticated_core_from_configured_runtime(self):
        skill = self.base / "fake-home/.gjc/skills/daily"
        scripts = skill / "scripts"
        scripts.mkdir(parents=True)
        copied_script = scripts / "render_daily.py"
        shutil.copyfile(SCRIPT, copied_script)
        (skill / "config.json").write_text(json.dumps({
            "knowledge": {
                "runtime": str(self.workspace.runtime),
                "vault": str(self.workspace.vault),
                "search": str(self.workspace.runtime / "bin/knowledge"),
            }
        }), encoding="utf-8")
        installed_writer = load_module("daily_installed_renderer_test", copied_script)
        snapshot_path = self.workspace.vault / ".gjc/evidence/daily-contract/snapshot.json"
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_path.write_text(json.dumps(self.snapshot), encoding="utf-8")
        captured = {}

        def capture_apply(snapshot, vault, runtime, stage_root, *, project_root, core, project_stage):
            captured.update({"project_root": project_root, "core": core})
            return {
                "applied_days": {},
            }

        with patch.object(installed_writer, "apply_snapshot", side_effect=capture_apply):
            self.assertEqual(installed_writer.main(["--snapshot", str(snapshot_path)]), 0)
        self.assertEqual(captured["project_root"], self.workspace.project)
        self.assertEqual(
            Path(captured["core"].__file__).resolve(),
            (self.workspace.source / "vault-pipeline/vault.py").resolve(),
        )

    def test_runtime_manifest_and_core_source_hash_are_required_before_import(self):
        release_path = self.workspace.runtime / "state/release.json"
        original_release = release_path.read_bytes()
        release = json.loads(original_release)
        release["manifest_sha256"] = "0" * 64
        release_path.write_text(json.dumps(release), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "release manifest"):
            writer._load_configured_runtime(self.workspace.runtime)

        release_path.write_bytes(original_release)
        installed_core = self.workspace.source / "vault-pipeline/vault.py"
        installed_core.write_text("not valid Python\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "does not match the install manifest"):
            writer._load_configured_runtime(self.workspace.runtime)


if __name__ == "__main__":
    unittest.main()
