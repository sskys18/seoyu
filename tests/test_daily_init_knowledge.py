"""Exercise the real setup script and canonical writer in private fixture repos."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "mac/skills/daily/morning_routine.sh"
CORE = ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py"
SCRATCH = ROOT / "evidence/test-evidence/knowledge/daily-init-tests"
BINDING = 'K="$SEOYU_ROOT/var/knowledge/runtime"'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical_digest(value):
    return digest(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")).encode("utf-8"))


class DailyInitializationTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(prefix="init-", dir=SCRATCH)
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.vault = self.base / "Personal Vault"
        self.vault.mkdir()
        # These commits belong only to isolated test repositories, not ROOT or V.
        self.git("init", "--quiet")
        self.git("-c", "user.name=Knowledge fixture", "-c",
                 "user.email=fixture@example.invalid", "-c", "core.hooksPath=/dev/null",
                 "commit", "--quiet", "--allow-empty", "-m", "Fixture baseline")
        self.project_root = self.base / "project"
        self.source_root = self.project_root / "oci-gajaeway/knowledge"
        self.installed_core = self.source_root / "vault-pipeline/vault.py"
        self.installed_core.parent.mkdir(parents=True)
        # Install identical canonical bytes, not a substitute test parser.
        self.installed_core.write_bytes(CORE.read_bytes())
        self.runtime = self.project_root / "var/knowledge/runtime"
        (self.runtime / "bin").mkdir(parents=True)
        (self.runtime / "state").mkdir()
        (self.runtime / "data").mkdir()
        # Reuse the pinned test venv without installing a live runtime.
        (self.runtime / "venv").symlink_to(Path(sys.executable).parent.parent,
                                           target_is_directory=True)
        self.release = "d" * 64
        install = {
            "schema": "knowledge/1", "release": self.release,
            "project_root": str(self.project_root), "source_root": str(self.source_root),
            "vault": str(self.vault),
            "db": str(self.runtime / "data/index.db"),
            "python": str(self.runtime / "venv/bin/python"),
            "files": {"vault-pipeline/vault.py": digest(self.installed_core.read_bytes())},
            "sources": {"telegram": None, "x": None},
        }
        (self.runtime / "install.json").write_text(json.dumps(install), encoding="utf-8")
        self.state = {"schema": "knowledge/1", "release": self.release,
                      "epoch": 1, "phase": "active",
                      "manifest_sha256": canonical_digest(install)}
        self.write_state()
        # The harness forwards to the real guarded writer, never a fake receipt.
        launcher = self.runtime / "bin/knowledge"
        launcher.write_text(
            f"#!{sys.executable}\n"
            "import argparse, importlib.util, json, pathlib, sys\n"
            f"spec = importlib.util.spec_from_file_location('knowledge_vault', {str(self.installed_core)!r})\n"
            "vault = importlib.util.module_from_spec(spec)\n"
            "sys.modules['knowledge_vault'] = vault\n"
            "spec.loader.exec_module(vault)\n"
            "parser = argparse.ArgumentParser()\n"
            "parser.add_argument('command', choices=['apply'])\n"
            "parser.add_argument('--writer', required=True)\n"
            "parser.add_argument('--manifest', required=True)\n"
            "parser.add_argument('--journal', required=True)\n"
            "parser.add_argument('--receipt', required=True)\n"
            "args = parser.parse_args()\n"
            "manifest = json.loads(pathlib.Path(args.manifest).read_text())\n"
            f"with vault.write_lease({str(self.runtime)!r}, args.writer) as lease:\n"
            "    result = vault.apply_manifest(manifest['root'], manifest, args.journal, "
            "args.receipt, lease=lease)\n"
            "print(json.dumps(result))\n",
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        original = SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(original.count(BINDING), 1,
                         "Rehearsal may rebind only the fixed runtime literal")
        self.script = self.base / "morning_routine.sh"
        self.script.write_text(original.replace(BINDING,
                               "K=" + shlex.quote(str(self.runtime)), 1), encoding="utf-8")
        (self.base / "ace_paths.py").write_bytes((SCRIPT.parent / "ace_paths.py").read_bytes())
        (self.base / "scripts").mkdir()
        # morning_routine.sh imports day_records and render_daily (which imports apply_project_stage)
        for name in ("day_records.py", "render_daily.py", "apply_project_stage.py"):
            (self.base / "scripts" / name).write_bytes((SCRIPT.parent / "scripts" / name).read_bytes())
        date = dt.datetime.now(ZoneInfo("Asia/Seoul"))
        self.short = date.strftime("%y%m%d")
        self.canonical = self.vault / "Calendar/Daily" / date.strftime("%y-%m") / (self.short + ".md")
        self.legacy = self.vault / (self.short + ".md")
        self.environment = dict(os.environ, SEOYU_ROOT=str(self.base / "repo"), PYTHONDONTWRITEBYTECODE="1",
                                TMPDIR=str(self.base))

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.vault), *args], check=True,
                              capture_output=True, text=True)

    def write_state(self):
        (self.runtime / "state/release.json").write_text(json.dumps(self.state), encoding="utf-8")

    def run_setup(self):
        return subprocess.run(["/bin/bash", str(self.script)], env=self.environment,
                              capture_output=True, text=True, timeout=30)

    def test_create_proves_real_canonical_write_and_receipt_digest(self):
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        content = self.canonical.read_bytes()
        self.assertIn(b"aliases: []\n", content)
        self.assertIn(b"## TODO\n", content)
        self.assertFalse(self.legacy.exists())
        receipts = list((self.vault / ".gjc/evidence/daily-init").rglob("receipt.json"))
        self.assertEqual(len(receipts), 1)
        receipt = json.loads(receipts[0].read_text())
        manifest = json.loads((receipts[0].parent / "manifest.json").read_text())
        self.assertEqual(receipt["manifest_sha256"], canonical_digest(manifest))
        self.assertEqual(receipt["files"][0]["after_sha256"], digest(content))
        self.assertEqual(receipt["write_state"], "applied")

    def test_existing_authored_note_is_byte_and_mtime_noop(self):
        self.canonical.parent.mkdir(parents=True)
        original = "# Existing daily\n\n## TODO\n- [ ] Keep authored work\n".encode()
        self.canonical.write_bytes(original)
        log = self.vault / "Calendar/Logs" / (self.short + ".md")
        log.parent.mkdir(parents=True)
        log_content = f"<!-- daily:log:{self.short} -->\n# Existing detail\n".encode()
        log.write_bytes(log_content)
        before = self.canonical.stat().st_mtime_ns
        log_before = log.stat().st_mtime_ns
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.canonical.read_bytes(), original)
        self.assertEqual(self.canonical.stat().st_mtime_ns, before)
        self.assertEqual(log.read_bytes(), log_content)
        self.assertEqual(log.stat().st_mtime_ns, log_before)
        self.assertFalse((self.vault / ".gjc/evidence/daily-init").exists())

    def test_legacy_root_blocks_identical_and_divergent_pairs(self):
        self.canonical.parent.mkdir(parents=True)
        original = b"# Daily\n\n## TODO\n- [ ] Preserve root\n"
        self.legacy.write_bytes(original)
        for canonical in (original, b"# Daily\n\n## TODO\n- [ ] Preserve different copy\n"):
            with self.subTest(identical=canonical == original):
                self.canonical.write_bytes(canonical)
                result = self.run_setup()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("migration-required", result.stderr)
                self.assertEqual(self.legacy.read_bytes(), original)
                self.assertEqual(self.canonical.read_bytes(), canonical)

    def test_symlink_and_empty_collisions_preserve_targets(self):
        self.canonical.parent.mkdir(parents=True)
        outside = self.base / "authored.md"
        outside.write_bytes(b"Do not touch this authored target\n")
        self.canonical.symlink_to(outside)
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.canonical.is_symlink())
        self.assertEqual(outside.read_bytes(), b"Do not touch this authored target\n")
        self.canonical.unlink()
        self.canonical.touch()
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.canonical.read_bytes(), b"")

    def test_directory_and_dangling_symlink_collisions_and_unrelated_notes_untouched(self):
        self.canonical.parent.mkdir(parents=True)
        unrelated = {self.vault / "000101.md": "root old", self.vault / "a b.md": "space",
                     self.vault / "Daily/00-01/000101.md": "archived"}
        for path, text in unrelated.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.canonical.mkdir()
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.canonical.is_dir())
        self.canonical.rmdir()
        missing = self.vault / "missing.md"
        self.canonical.symlink_to(missing)
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(missing.exists())
        self.assertTrue(self.canonical.is_symlink())
        for path, text in unrelated.items():
            self.assertEqual(path.read_text(encoding="utf-8"), text)
        self.assertFalse((self.vault / "a_b.md").exists())

    def test_blocked_release_never_creates_final_note(self):
        self.state["phase"] = "blocked"
        self.write_state()
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.canonical.exists())
        self.assertFalse(self.legacy.exists())


if __name__ == "__main__":
    unittest.main()
