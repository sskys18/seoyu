"""Reproduce the authority boundary that blocks the OCI writer transfer."""

import json
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import unittest
from unittest import mock

import pytest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "oci-gajaeway/knowledge"


def git(*args, cwd):
    return subprocess.run(
        ["git", *args], cwd=cwd, text=True, capture_output=True, check=False
    )


def receipt_archive(path, receipt):
    records = {
        "telegram-admissions.json": {"schema": "knowledge/1", "by_document_id": {"telegram/-123/1": ["crypto"]}},
        "synced/capture.json": receipt,
        "pending/unverified.json": {"schema": "knowledge/1"},
    }
    with tarfile.open(path, "w:gz") as archive:
        for name, document in records.items():
            data = json.dumps(document).encode()
            info = tarfile.TarInfo(f".gjc/knowledge/receipts/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path


def test_oci_compiler_protects_authored_regions_and_replay(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "oci_compile_fixture", ROOT / "tests/test_compile_knowledge.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.delitem(sys.modules, "knowledge_vault", raising=False)
    module.compiler = module.load_module(
        "oci_knowledge_compile", SOURCE / "vault-pipeline/compile.py"
    )
    module.core = module.compiler._load_core()
    suite = unittest.TestSuite(
        module.CompileKnowledgeTests(name)
        for name in (
            "test_first_compile_uses_only_managed_regions_and_no_history",
            "test_unchanged_replay_is_a_noop",
        )
    )
    result = unittest.TestResult()
    suite.run(result)
    assert result.wasSuccessful(), (result.errors, result.failures)


def test_oci_layout_is_explicit_and_rejects_other_source_roots(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "oci_vault_layout", SOURCE / "vault-pipeline/vault.py"
    )
    core = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = core
    spec.loader.exec_module(core)
    monkeypatch.setattr(core.os.path, "realpath", lambda path: str(path))
    core._validate_runtime_layout(
        "/workspace", "/home/ubuntu/.gajaeway/workspace/knowledge", "/workspace/opt/knowledge", "capture", False
    )
    core._validate_runtime_layout(
        "/repo", "/repo/oci-gajaeway/knowledge", "/repo/var/knowledge/runtime", "capture", False
    )
    try:
        core._validate_runtime_layout(
            "/workspace", "/untrusted-knowledge", "/workspace/opt/knowledge", "capture", False
        )
    except core.KnowledgeError:
        pass
    else:
        raise AssertionError("unapproved source root was accepted")


def test_backup_receipts_are_preserved_but_never_admitted(tmp_path):
    spec = importlib.util.spec_from_file_location("oci_reconcile", SOURCE / "reconcile.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    archive = receipt_archive(tmp_path / "state.tgz", {"schema": "knowledge/1"})
    destination = tmp_path / "receipt-staging"
    result = module.stage(archive, destination)
    assert result["activation_allowed"] is False
    assert len(result["receipts"]) > 0
    assert all(item["status"] == "unverified" for item in result["receipts"].values())
    assert (destination / "admissions/telegram-admissions.json").is_file()
    assert not (destination / "pending").exists()
    try:
        module.stage(archive, destination)
    except ValueError:
        pass
    else:
        raise AssertionError("staging overwrote an existing destination")


def test_commit_verification_rejects_wrong_hash_and_foreign_commit(tmp_path):
    spec = importlib.util.spec_from_file_location("oci_reconcile_checks", SOURCE / "reconcile.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert git("init", "-b", "main", cwd=tmp_path).returncode == 0
    assert git("config", "user.name", "Test", cwd=tmp_path).returncode == 0
    assert git("config", "user.email", "test@example.invalid", cwd=tmp_path).returncode == 0
    (tmp_path / "note.md").write_bytes(b"source\n")
    assert git("add", "note.md", cwd=tmp_path).returncode == 0
    assert git("commit", "-m", "capture", cwd=tmp_path).returncode == 0
    commit = git("rev-parse", "HEAD", cwd=tmp_path).stdout.strip()
    receipt = {"write_state": "applied", "sync": {"state": "succeeded", "reference": commit},
               "files": [{"path": "note.md", "after_sha256": hashlib.sha256(b"source\n").hexdigest()}]}
    assert module.verify_commit(receipt, tmp_path)
    receipt["files"][0]["after_sha256"] = "0" * 64
    assert not module.verify_commit(receipt, tmp_path)
    receipt["sync"]["reference"] = "0" * 40
    assert not module.verify_commit(receipt, tmp_path)


def test_backup_against_synthetic_vault_read_only(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    assert git("init", "-b", "main", cwd=vault).returncode == 0
    (vault / "note.md").write_bytes(b"source\n")
    assert git("add", "note.md", cwd=vault).returncode == 0
    assert git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "capture", cwd=vault).returncode == 0
    commit = git("rev-parse", "HEAD", cwd=vault).stdout.strip()
    receipt = {"schema": "knowledge/1", "write_state": "applied", "sync": {"state": "succeeded", "reference": commit},
               "files": [{"path": "note.md", "after_sha256": hashlib.sha256(b"source\n").hexdigest()}]}
    archive = receipt_archive(tmp_path / "state.tgz", receipt)
    spec = importlib.util.spec_from_file_location("oci_reconcile_backup", SOURCE / "reconcile.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    before = git("rev-parse", "HEAD", cwd=vault).stdout
    result = module.stage(archive, tmp_path / "staging", vault)
    assert before == git("rev-parse", "HEAD", cwd=vault).stdout
    assert (vault / "note.md").read_bytes() == b"source\n"
    assert git("status", "--porcelain", cwd=vault).stdout == ""
    assert result["activation_allowed"] is False
    assert result["receipts"]["synced/capture.json"]["status"] == "commit-and-files-verified"
    assert result["receipts"]["pending/unverified.json"]["status"] == "unverified"


def test_oci_capture_core_create_append_and_conflict(tmp_path):
    fixture_spec = importlib.util.spec_from_file_location("oci_capture_fixture", ROOT / "tests/test_vault_knowledge.py")
    fixture = importlib.util.module_from_spec(fixture_spec)
    fixture_spec.loader.exec_module(fixture)
    core_spec = importlib.util.spec_from_file_location("oci_capture_core", SOURCE / "vault-pipeline/vault.py")
    core = importlib.util.module_from_spec(core_spec)
    sys.modules[core_spec.name] = core
    core_spec.loader.exec_module(core)
    fixture.vault = core
    _, _, vault, runtime = fixture.runtime_fixture(tmp_path)
    assert git("init", "-b", "main", cwd=vault).returncode == 0
    assert git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "baseline", cwd=vault).returncode == 0
    path = "Atlas/Sources/ai/26-10/261018_capture.md"
    note = ("---\ntype: capture\ntitle: Capture\ndate: 2026-10-18\naliases: []\ntags: []\n"
            "source: https://example.invalid/post\norigin: x/fixture\nkind: post\ntickers: []\nlinks: []\n"
            "importance: normal\ntopics: []\n---\n# Capture\nEvidence.\n")
    note = core.patch_frontmatter(note, {"source_refs": [fixture.native_ref("x/71001")]})
    appended = note + "Additional evidence.\n"
    with core.write_lease(runtime, "capture") as lease:
        create = fixture.manifest_for(vault, lease, "capture", [fixture.create_entry(path, note, ["capture:create"])])
        with mock.patch.object(core, "_apply_journal_entry", wraps=core._apply_journal_entry) as write:
            receipt = core.apply_manifest(vault, create, ".gjc/evidence/create.journal.json", ".gjc/evidence/create.json", lease)
        assert receipt["write_state"] == "applied" and write.call_count == 1
        assert (vault / path).read_bytes() == note.encode()
        patch = fixture.manifest_for(vault, lease, "capture", [fixture.patch_entry(path, note, appended, "capture", ["capture:append"])])
        with mock.patch.object(core, "_apply_journal_entry", wraps=core._apply_journal_entry) as write:
            receipt = core.apply_manifest(vault, patch, ".gjc/evidence/append.journal.json", ".gjc/evidence/append.json", lease)
        assert receipt["write_state"] == "applied" and write.call_count == 1
        assert (vault / path).read_bytes() == appended.encode()
        with mock.patch.object(core, "_apply_journal_entry", wraps=core._apply_journal_entry) as write:
            with pytest.raises(core.KnowledgeError):
                core.apply_manifest(vault, patch, ".gjc/evidence/conflict.journal.json", ".gjc/evidence/conflict.json", lease)
        assert write.call_count == 0
        assert (vault / path).read_bytes() == appended.encode()


def test_oci_capture_core_push_then_ledger_ack_end_to_end(tmp_path):
    """ops/capture.md flow: Core applies the capture, the vault pushes, and only then does ledger.js ACK it."""
    import shutil
    bs = ROOT / "oci/tg/gram/node_modules/better-sqlite3"
    if not bs.exists() or shutil.which("node") is None:
        pytest.skip("better-sqlite3 test install is unavailable")
    fixture_spec = importlib.util.spec_from_file_location("oci_ack_fixture", ROOT / "tests/test_vault_knowledge.py")
    fixture = importlib.util.module_from_spec(fixture_spec)
    fixture_spec.loader.exec_module(fixture)
    core_spec = importlib.util.spec_from_file_location("oci_ack_core", SOURCE / "vault-pipeline/vault.py")
    core = importlib.util.module_from_spec(core_spec)
    sys.modules[core_spec.name] = core
    core_spec.loader.exec_module(core)
    fixture.vault = core
    _, _, vault, runtime = fixture.runtime_fixture(tmp_path)
    ident = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    bare = tmp_path / "remote.git"
    assert git("init", "--bare", "-b", "main", str(bare), cwd=tmp_path).returncode == 0
    assert git("init", "-b", "main", cwd=vault).returncode == 0
    assert git(*ident, "commit", "--allow-empty", "-m", "baseline", cwd=vault).returncode == 0
    assert git("remote", "add", "origin", str(bare), cwd=vault).returncode == 0
    assert git("push", "-q", "-u", "origin", "main", cwd=vault).returncode == 0
    assert git("remote", "set-head", "origin", "main", cwd=vault).returncode == 0

    msg_id = 4242
    document_id = f"telegram/-1000000000101/{msg_id}"
    path = "Atlas/Sources/crypto/26-11/261106_capture.md"
    note = ("---\ntype: capture\ntitle: Capture\ndate: 2026-11-06\naliases: []\ntags: []\n"
            "source: https://example.invalid/post\norigin: telegram/spread-group\nkind: post\ntickers: []\nlinks: []\n"
            "importance: normal\ntopics: []\n---\n# Capture\nEvidence.\n")
    note = core.patch_frontmatter(note, {"source_refs": [fixture.native_ref(document_id)]})
    with core.write_lease(runtime, "capture") as lease:
        manifest = fixture.manifest_for(vault, lease, "capture", [fixture.create_entry(path, note, ["capture:create"])])
        applied = core.apply_manifest(vault, manifest, ".gjc/evidence/ack.journal.json", ".gjc/evidence/ack.json", lease)
    assert applied["write_state"] == "applied"
    assert git("add", "--", path, cwd=vault).returncode == 0
    assert git(*ident, "commit", "-q", "-m", "Research: capture 261106", cwd=vault).returncode == 0
    commit = git("rev-parse", "HEAD", cwd=vault).stdout.strip()
    receipt = {"write_state": "applied", "sync": {"state": "succeeded", "reference": commit},
               "files": [{"path": path, "after_sha256": hashlib.sha256((vault / path).read_bytes()).hexdigest()}]}

    tg = tmp_path / "tg"
    (tg / "data").mkdir(parents=True)
    (tg / "alert").mkdir()
    source = (ROOT / "oci/tg/alert/ledger.js").read_text()
    source = (source.replace("/workspace/tg/gram/node_modules/better-sqlite3", str(bs))
              .replace("/workspace/tg", str(tg)).replace("/home/ubuntu/quartz-site/vault", str(vault)))
    ledger = tg / "alert/ledger.js"
    ledger.write_text(source)
    db = tg / "data/tg.db"
    subprocess.run(["node", "-e", f"""const D=require({json.dumps(str(bs))});const db=new D({json.dumps(str(db))});
db.exec('create table duksua_ledger(msg_key text primary key, msg_id integer, date integer, text text, links text, status text, reason text, capture text, sent_ts integer, updated integer)');
db.prepare('insert into duksua_ledger values(?,?,?,?,?,?,?,?,?,?)').run('k',{msg_id},1,'x','[]','sent',null,null,1,1);"""], check=True)

    def mark(payload, *args):
        return subprocess.run(["node", str(ledger), "mark", "k", *args], input=json.dumps(payload),
                              capture_output=True, text=True,
                              env={**os.environ, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"})

    def status():
        out = subprocess.run(["node", "-e", f"const D=require({json.dumps(str(bs))});console.log(JSON.stringify(new D({json.dumps(str(db))},{{readonly:true}}).prepare('select status,capture_commit from duksua_ledger').get()))"],
                             capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    args = ("captured", "OCI capture", path, "--sync-receipt", "-")
    assert mark(receipt, *args).returncode == 2, "ACK before push must be refused"
    assert status()["status"] == "sent"
    assert git("push", "-q", "origin", "main", cwd=vault).returncode == 0
    done = mark(receipt, *args)
    assert done.returncode == 0, done.stdout + done.stderr
    assert status() == {"status": "captured", "capture_commit": commit}
    again = mark(receipt, *args)
    assert again.returncode == 0 and status() == {"status": "captured", "capture_commit": commit}


def test_oci_capture_core_rejects_missing_typed_lineage():
    spec = importlib.util.spec_from_file_location("oci_missing_lineage_core", SOURCE / "vault-pipeline/vault.py")
    core = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = core
    spec.loader.exec_module(core)
    note = ("---\ntype: capture\ntitle: Capture\ndate: 2026-10-18\naliases: []\ntags: []\n"
            "source: https://example.invalid/post\norigin: x/fixture\nkind: post\ntickers: []\nlinks: []\n"
            "importance: normal\ntopics: []\n---\n# Capture\nEvidence.\n")
    with pytest.raises(core.KnowledgeError, match="source_refs"):
        core._validate_capture("Atlas/Sources/ai/26-10/261018_capture.md", None, note, "create")


