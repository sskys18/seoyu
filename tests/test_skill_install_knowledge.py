"""Exercise Mac skill installation and the OCI knowledge backup exporter without host access."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "ops/deploy.sh"
SCRATCH = ROOT / "evidence/test-evidence/knowledge/skill-install-tests"


class MacSkillInstallTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="skills-", dir=SCRATCH)
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.source = self.base / "mirror"
        self.target = self.base / "gjc/skills"
        self.lock = self.base / "ops/deployed-mac-skills.sha256"
        for name in ("daily", "vault-cleanup"):
            shutil.copytree(ROOT / "mac/skills" / name, self.source / name, symlinks=True)
        aliases = (
            (self.base / ".gjc/agent/skills/daily", self.target / "daily"),
            (self.base / ".claude/skills/vault-cleanup", self.target / "vault-cleanup"),
        )
        for alias, destination in aliases:
            alias.parent.mkdir(parents=True, exist_ok=True)
            alias.symlink_to(destination, target_is_directory=True)
        self.environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")

    def install(self):
        command = 'source "$1"; shift; install_mac_skills "$@"'
        return subprocess.run(
            [
                "/bin/bash", "-c", command, "bash", str(DEPLOY), str(self.source),
                str(self.target), str(self.lock),
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_install_verifies_mirror_hashes_and_preserves_symlinks(self):
        target = self.target / "daily/SKILL.md"
        target.parent.mkdir(parents=True)
        resolved = target.parent / "installed-renderer.md"
        source_file = self.source / "daily/SKILL.md"
        resolved.write_bytes(source_file.read_bytes())
        resolved.chmod(stat.S_IMODE(source_file.stat().st_mode))
        target.symlink_to(resolved.name)

        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(target.is_symlink())
        self.assertEqual(target.resolve(), resolved.resolve())
        source_file.write_text("guarded renderer release", encoding="utf-8")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(target.is_symlink())
        self.assertEqual(target.readlink(), Path(resolved.name))
        self.assertEqual(resolved.read_bytes(), source_file.read_bytes())
        for mirror_entry in self.source.rglob("*"):
            if not mirror_entry.is_file() or mirror_entry.is_symlink() or "__pycache__" in mirror_entry.parts:
                continue
            installed = self.target / mirror_entry.relative_to(self.source)
            if not installed.is_symlink():
                self.assertEqual(
                    installed.read_bytes(), mirror_entry.read_bytes(), str(mirror_entry)
                )
                self.assertEqual(
                    stat.S_IMODE(installed.stat().st_mode),
                    stat.S_IMODE(mirror_entry.stat().st_mode),
                    str(mirror_entry),
                )
        lock_entries = {
            line.split("  ", 1)[1]: line.split("  ", 1)[0]
            for line in self.lock.read_text(encoding="utf-8").splitlines()
        }
        self.assertIn("daily/SKILL.md", lock_entries)

    def test_target_skill_root_directory_symlink_is_preserved(self):
        target = self.target / "daily"
        target.parent.mkdir(parents=True)
        target.symlink_to(self.source / "daily", target_is_directory=True)

        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(target.is_symlink())
        self.assertEqual(target.resolve(), (self.source / "daily").resolve())
        self.assertTrue(self.lock.exists())

    def test_subdirectory_symlink_installs_into_resolved_target(self):
        target_daily = self.target / "daily"
        target_daily.mkdir(parents=True)
        resolved = target_daily / "resolved-agents"
        resolved.mkdir()
        alias = target_daily / "agents"
        alias.symlink_to(resolved.name, target_is_directory=True)
        source_agents = self.source / "daily/agents"
        for source_file in source_agents.rglob("*"):
            if source_file.is_file() and not source_file.is_symlink():
                destination = resolved / source_file.relative_to(source_agents)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_file, destination)
        source_file = source_agents / "session-wrap.md"
        resolved_file = resolved / source_file.name

        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        source_file.write_text("updated resolved agent", encoding="utf-8")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.readlink(), Path(resolved.name))
        self.assertEqual(resolved_file.read_bytes(), source_file.read_bytes())

    def test_external_skill_aliases_resolve_to_matching_install_roots(self):
        aliases = (
            (self.base / ".gjc/agent/skills/daily", self.target / "daily"),
            (self.base / ".claude/skills/vault-cleanup", self.target / "vault-cleanup"),
        )

        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for alias, destination in aliases:
            self.assertTrue(alias.is_symlink())
            self.assertEqual(alias.resolve(), destination.resolve())

    def test_owner_only_skill_files_survive_reinstall_and_are_not_drift(self):
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stderr)
        plan = self.target / "daily/docs/plans/owner-plan.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("owner plan", encoding="utf-8")
        backup = self.target / "daily/SKILL.md.bak-261016"
        backup.write_text("owner backup", encoding="utf-8")
        second = self.install()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(plan.read_text(encoding="utf-8"), "owner plan")
        self.assertEqual(backup.read_text(encoding="utf-8"), "owner backup")
        self.assertNotIn("owner-plan.md", self.lock.read_text(encoding="utf-8"))
        managed = self.target / "daily/SKILL.md"
        managed.write_text("edited live", encoding="utf-8")
        drifted = self.install()
        self.assertNotEqual(drifted.returncode, 0)
        self.assertIn("drift", drifted.stderr)
        self.assertEqual(managed.read_text(encoding="utf-8"), "edited live")

    def test_interpreter_caches_are_neither_installed_nor_drift(self):
        cache = self.source / "daily/scripts/__pycache__/render_daily.cpython-314.pyc"
        cache.parent.mkdir(exist_ok=True)
        cache.write_bytes(b"mirror cache")
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertFalse((self.target / "daily/scripts/__pycache__").exists())
        self.assertNotIn("__pycache__", self.lock.read_text(encoding="utf-8"))
        live = self.target / "daily/scripts/__pycache__/render_daily.cpython-314.pyc"
        live.parent.mkdir()
        live.write_bytes(b"written by a run of the installed skill")
        second = self.install()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(live.read_bytes(), b"written by a run of the installed skill")

    def test_aliases_reached_through_a_symlinked_parent_install(self):
        # the real layout: ~/.gjc/agent/skills and ~/.claude/skills are symlinks to ~/.gjc/skills
        import shutil
        for parent in (self.base / ".gjc/agent/skills", self.base / ".claude/skills"):
            if parent.is_symlink() or parent.is_file():
                parent.unlink()
            elif parent.exists():
                shutil.rmtree(parent)
            parent.parent.mkdir(parents=True, exist_ok=True)
            parent.symlink_to(self.target, target_is_directory=True)
        installed = self.install()
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertTrue((self.base / ".gjc/agent/skills").is_symlink())
        self.assertTrue((self.target / "daily/SKILL.md").is_file())

    def test_external_skill_alias_mismatch_refuses_before_writing(self):
        alias = self.base / ".gjc/agent/skills/daily"
        outside = self.base / "outside"
        outside.mkdir()
        alias.unlink()
        alias.symlink_to(outside, target_is_directory=True)

        refused = self.install()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("approved root", refused.stderr)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.lock.exists())
        self.assertEqual(list(outside.iterdir()), [])

    def test_destination_symlink_chain_leaving_approved_roots_is_refused(self):
        target = self.target / "daily/SKILL.md"
        target.parent.mkdir(parents=True)
        chain = target.parent / "renderer.md"
        outside = self.base / "outside.md"
        outside.write_text("outside renderer", encoding="utf-8")
        chain.symlink_to(outside)
        target.symlink_to(chain.name)

        refused = self.install()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("approved roots", refused.stderr)
        self.assertTrue(target.is_symlink())
        self.assertEqual(outside.read_text(encoding="utf-8"), "outside renderer")
        self.assertFalse((self.target / "vault-cleanup/SKILL.md").exists())
        self.assertFalse(self.lock.exists())

    def test_live_drift_refuses_install_without_overwriting_user_change(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        target = self.target / "daily/SKILL.md"
        lock_before = self.lock.read_bytes()
        target.write_text("local drift", encoding="utf-8")

        refused = self.install()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("live skill drift", refused.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "local drift")
        self.assertEqual(self.lock.read_bytes(), lock_before)


class KnowledgeBackupContractTests(unittest.TestCase):
    def test_backup_keeps_private_recovery_and_immutable_provenance(self):
        backup = (ROOT / "ops/backup.sh").read_text(encoding="utf-8")
        self.assertIn(".gjc/knowledge/receipts", backup)
        self.assertIn(".gjc/evidence/knowledge", backup)
        self.assertIn("Personal-Vault/.gjc/evidence/knowledge", backup)
        self.assertIn(
            "tar czf - \"$@\"",
            backup,
            "the full receipt and evidence trees preserve private journals",
        )
        self.assertIn(
            "opt/knowledge/install.json opt/knowledge/state/release.json .gjc/knowledge/receipts",
            backup,
        )
        self.assertNotIn("opt/knowledge/receipts", backup)
        self.assertIn("source_snapshots", backup)
        self.assertIn("native_revisions", backup)

    def test_provenance_export_round_trips_only_the_immutable_tables(self):
        backup = (ROOT / "ops/backup.sh").read_text(encoding="utf-8")
        marker = "ox '/workspace/opt/knowledge/venv/bin/python -' <<'PY'"
        command_start = backup.index(marker)
        start = backup.index("\n", command_start) + 1
        end = backup.index("\nPY\n", start)
        SCRATCH.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="backup-", dir=SCRATCH)
        self.addCleanup(temporary.cleanup)
        index_db = Path(temporary.name) / "index-export-source.db"
        with sqlite3.connect(index_db) as connection:
            connection.executescript(
                "CREATE TABLE source_snapshots(input_digest TEXT PRIMARY KEY,payload_json TEXT NOT NULL);"
                "CREATE TABLE native_revisions(document_id TEXT NOT NULL,normalized_sha256 TEXT NOT NULL,"
                "record_json TEXT NOT NULL,PRIMARY KEY(document_id,normalized_sha256,record_json));"
                "CREATE TABLE chunks(text TEXT NOT NULL);"
            )
            connection.execute(
                "INSERT INTO source_snapshots VALUES(?, ?)",
                ("input-hash", '{"title":"owner\'s note"}'),
            )
            connection.execute(
                "INSERT INTO native_revisions VALUES(?, ?, ?)",
                ("telegram/12/34", "native-hash", '{"label":"보존"}'),
            )
            connection.execute("INSERT INTO chunks VALUES(?)", ("rebuildable",))
        connection.close()

        exporter = backup[start:end].replace(
            "/workspace/opt/knowledge/data/index.db", str(index_db)
        )
        result = subprocess.run(
            [sys.executable, "-c", exporter],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        restored = sqlite3.connect(":memory:")
        restored.executescript(result.stdout)
        self.assertEqual(
            restored.execute("SELECT * FROM source_snapshots").fetchall(),
            [("input-hash", '{"title":"owner\'s note"}')],
        )
        self.assertEqual(
            restored.execute("SELECT * FROM native_revisions").fetchall(),
            [("telegram/12/34", "native-hash", '{"label":"보존"}')],
        )
        self.assertIsNone(
            restored.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks'"
            ).fetchone()
        )
        restored.close()


if __name__ == "__main__":
    unittest.main()
