"""Exercise knowledge runtime installation in an evidence-only scratch tree."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "ops/deploy.sh"
SCRATCH = ROOT / "evidence/test-evidence/knowledge/release-runtime-tests"
SOURCES = (
    "knowledge.py",
    "vault-pipeline/vault.py",
    "vault-pipeline/crosswalk.py",
    "vault-pipeline/compile.py",
    "research-index/index.py",
    "research-index/primary_sources.py",
    "research-index/search.py",
)
SITE_POLICY_SOURCES = ("site/vault_export.py", "site/prep_content.py")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_sha(value: dict) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return sha(encoded)


def expected_launcher(python: str, source: Path, runtime: Path) -> str:
    bootstrap = (
        "import importlib.util,os,sys;"
        f"K={str(runtime.resolve())!r};P={str(source.resolve())!r};"
        "spec=importlib.util.spec_from_file_location('_knowledge_cli',os.path.join(P,'knowledge.py'));"
        "module=importlib.util.module_from_spec(spec);"
        "sys.modules[spec.name]=module;"
        "spec.loader.exec_module(module);"
        "sys.exit(module.main(sys.argv[1:],runtime=K))"
    )
    return (
        "#!/bin/sh\nset -eu\n"
        f"exec {shlex.quote(python)} -I -c {shlex.quote(bootstrap)} \"$@\"\n"
    )


class KnowledgeRuntimeInstallTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="runtime-", dir=SCRATCH)
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.project = self.base / "project"
        self.source = self.project / "oci-gajaeway/knowledge"
        self.runtime = self.project / "var/knowledge/runtime"
        self.vault = self.base / "vault"
        self.source.mkdir(parents=True)
        self.vault.mkdir()
        for relative in SOURCES:
            target = self.source / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / "oci-gajaeway/knowledge" / relative).read_bytes())
        (self.source / "requirements-knowledge.txt").write_bytes(
            (ROOT / "oci-gajaeway/knowledge/requirements-knowledge.txt").read_bytes()
        )
        self.environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")

    def install(self, project=None, source=None, runtime=None, vault=None):
        project = project or self.project
        source = source or self.source
        runtime = runtime or self.runtime
        vault = vault or self.vault
        command = 'source "$1"; shift; install_knowledge_runtime "$@"'
        return subprocess.run(
            [
                "/bin/bash", "-c", command, "bash", str(DEPLOY), str(project),
                str(source), str(runtime), str(vault),
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=180,
        )

    def test_install_manifest_launcher_and_cli_contract(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        install_path = self.runtime / "install.json"
        install = json.loads(install_path.read_text(encoding="utf-8"))
        expected_files = {relative: sha((self.source / relative).read_bytes()) for relative in SOURCES}
        self.assertEqual(install["schema"], "knowledge/1")
        self.assertEqual(install["project_root"], str(self.project.resolve()))
        self.assertEqual(install["source_root"], str(self.source.resolve()))
        self.assertEqual(install["vault"], str(self.vault.resolve()))
        self.assertEqual(install["db"], str((self.runtime / "data/index.db").resolve()))
        self.assertEqual(install["files"], expected_files)
        self.assertIsNone(install["sources"])
        self.assertTrue(all(Path(install[key]).is_absolute() for key in ("project_root", "source_root", "vault", "db", "python", "python_base")))
        self.assertTrue(install["python_version"])
        self.assertTrue(install["python_abi"])

        launcher = self.runtime / "bin/knowledge"
        self.assertEqual(
            launcher.read_text(encoding="utf-8"),
            expected_launcher(install["python"], self.source, self.runtime),
        )
        self.assertTrue(launcher.stat().st_mode & 0o111)
        self.assertIn("include-system-site-packages = false", (self.runtime / "venv/pyvenv.cfg").read_text())

        state = json.loads((self.runtime / "state/release.json").read_text(encoding="utf-8"))
        self.assertEqual(state["phase"], "active")
        self.assertEqual(state["release"], install["release"])
        self.assertEqual(state["manifest_sha256"], canonical_sha(install))
        self.assertTrue((self.runtime / "data/index.db").is_file())
        self.assertFalse((self.runtime / "data/index.db").is_symlink())
        launched = subprocess.run([str(launcher), "--help"], env=self.environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(launched.returncode, 0, launched.stdout + launched.stderr)
        searched = subprocess.run(
            [str(launcher), "search", "evidence", "probe", "--json"],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(searched.returncode, 0, searched.stdout + searched.stderr)
        search_result = json.loads(searched.stdout)
        self.assertEqual(search_result["release"], install["release"])
        self.assertEqual(search_result["purpose"], "evidence")
        self.assertIsInstance(search_result["results"], list)

    def test_failed_real_refresh_blocks_and_restores_previous_release(self):
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        old_install = (self.runtime / "install.json").read_bytes()
        old_launcher = (self.runtime / "bin/knowledge").read_bytes()
        old_requirements = (self.runtime / "state/requirements.sha256").read_bytes()
        old_state = json.loads((self.runtime / "state/release.json").read_text())
        external_db = self.base / "external-index.db"
        external_db.write_bytes(b"preserve external target")
        index_db = self.runtime / "data/index.db"
        index_db.unlink()
        index_db.symlink_to(external_db)

        failed = self.install()

        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("real binding refresh failed", failed.stderr)
        state = json.loads((self.runtime / "state/release.json").read_text())
        self.assertEqual(state["phase"], "blocked")
        self.assertEqual(state["release"], old_state["release"])
        self.assertEqual(state["epoch"], old_state["epoch"])
        self.assertEqual(state["manifest_sha256"], old_state["manifest_sha256"])
        self.assertEqual((self.runtime / "install.json").read_bytes(), old_install)
        self.assertEqual((self.runtime / "bin/knowledge").read_bytes(), old_launcher)
        self.assertEqual((self.runtime / "state/requirements.sha256").read_bytes(), old_requirements)
        self.assertTrue(index_db.is_symlink())
        self.assertEqual(external_db.read_bytes(), b"preserve external target")

    def test_site_install_pins_and_stages_site_policy_helpers(self):
        project = self.base / "site-project"
        source = project / ".knowledge/code"
        runtime = project / ".knowledge"
        vault = project / "vault"
        source.mkdir(parents=True)
        vault.mkdir()
        for relative in SOURCES:
            target = source / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((self.source / relative).read_bytes())
        (source / "requirements-knowledge.txt").write_bytes(
            (ROOT / "oci-gajaeway/knowledge/requirements-knowledge.txt").read_bytes()
        )
        for relative in SITE_POLICY_SOURCES:
            target = source / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / "site" / relative.removeprefix("site/")).read_bytes())

        result = self.install(project=project, source=source, runtime=runtime, vault=vault)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        install = json.loads((runtime / "install.json").read_text(encoding="utf-8"))
        expected = {
            relative: sha((source / relative).read_bytes())
            for relative in (*SOURCES, *SITE_POLICY_SOURCES)
        }
        self.assertEqual(install["files"], expected)

    def test_idempotent_install_keeps_release_identity(self):
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        state_before = json.loads((self.runtime / "state/release.json").read_text())
        manifest_before = (self.runtime / "install.json").read_bytes()
        second = self.install()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        state_after = json.loads((self.runtime / "state/release.json").read_text())
        self.assertEqual(state_after["phase"], "active")
        self.assertEqual(state_after["release"], state_before["release"])
        self.assertEqual(state_after["epoch"], state_before["epoch"])
        self.assertEqual((self.runtime / "install.json").read_bytes(), manifest_before)

    def test_failed_source_probe_blocks_without_replacing_previous_release(self):
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        old_install = (self.runtime / "install.json").read_bytes()
        old_launcher = (self.runtime / "bin/knowledge").read_bytes()
        old_requirements = (self.runtime / "state/requirements.sha256").read_bytes()
        old_state = json.loads((self.runtime / "state/release.json").read_text())

        (self.source / "research-index/index.py").write_text("def broken(:\n", encoding="utf-8")
        failed = self.install()
        self.assertNotEqual(failed.returncode, 0)
        state = json.loads((self.runtime / "state/release.json").read_text())
        self.assertEqual(state["phase"], "blocked")
        self.assertEqual(state["release"], old_state["release"])
        self.assertEqual(state["epoch"], old_state["epoch"])
        self.assertEqual(state["manifest_sha256"], old_state["manifest_sha256"])
        self.assertEqual((self.runtime / "install.json").read_bytes(), old_install)
        self.assertEqual((self.runtime / "bin/knowledge").read_bytes(), old_launcher)
        self.assertEqual((self.runtime / "state/requirements.sha256").read_bytes(), old_requirements)

    def test_missing_vault_blocks_and_does_not_create_or_modify_it(self):
        self.vault.rmdir()
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.vault.exists())
        state = json.loads((self.runtime / "state/release.json").read_text())
        self.assertEqual(state["phase"], "blocked")

class QuiesceDrainTests(unittest.TestCase):
    def setUp(self):
        SCRATCH_ROOT = ROOT / "evidence/test-evidence/knowledge/release-runtime-tests"
        SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="drain-", dir=SCRATCH_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.runtime = Path(self.temporary.name) / "runtime"
        (self.runtime / "state").mkdir(parents=True)
        (self.runtime / "state/release.json").write_text(json.dumps({"epoch": 1, "manifest_sha256": "0" * 64, "phase": "active", "release": "r", "schema": "knowledge/1"}))

    def hold_lock(self, seconds):
        holder = subprocess.Popen([sys.executable, "-c", (
            "import fcntl,sys,time; f=open(sys.argv[1],'a+b'); fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
            "print('held', flush=True); time.sleep(float(sys.argv[2]))"), str(self.runtime / "writer.lock"), str(seconds)],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        return holder

    def quiesce(self, bound):
        return subprocess.run(["bash", "-c", 'source ops/deploy.sh; quiesce_knowledge_runtime "$1" "$2"', "_", str(self.runtime), str(bound)],
                              cwd=ROOT, capture_output=True, text=True, timeout=60)

    def test_quiesce_waits_for_an_in_flight_writer_then_quiesces(self):
        self.hold_lock(2)
        result = self.quiesce(30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("knowledge writer drained after", result.stderr)
        self.assertEqual(json.loads((self.runtime / "state/release.json").read_text())["phase"], "quiescing")

    def test_quiesce_gives_up_after_its_bound_and_leaves_the_release_alone(self):
        self.hold_lock(10)
        result = self.quiesce(1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("has not drained within 1s", result.stderr)
        self.assertEqual(json.loads((self.runtime / "state/release.json").read_text())["phase"], "active")


if __name__ == "__main__":
    unittest.main()
