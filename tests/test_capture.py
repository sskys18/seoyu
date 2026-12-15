import hashlib
import json
import subprocess

import pytest

from workspace.knowledge.capture import capture_to_index, main
from workspace.knowledge.index import KnowledgeIndex


def git(repo, *args):
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def write(root, relative, content):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


def commit(repo, message):
    git(repo, "add", "--all")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def make_vault(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    git(vault, "init", "--initial-branch=main")
    git(vault, "config", "user.name", "Knowledge capture test")
    git(vault, "config", "user.email", "knowledge-capture@example.invalid")
    write(vault, "Atlas/Notes/topic.md", b"Initial note.\n")
    commit(vault, "initial vault")

    digest = write(
        vault,
        "Atlas/Notes/topic.md",
        b"# Approved topic\n\nThe synthetic quasar token is searchable.\n",
    )
    write(
        vault,
        "Atlas/Notes/unapproved.md",
        b"unapproved obsidian must stay out of the index\n",
    )
    reference = commit(vault, "sync approved topic")
    git(vault, "update-ref", "refs/remotes/origin/main", reference)
    receipt = {
        "schema": "knowledge/1",
        "write_state": "applied",
        "run_id": "synthetic-run",
        "sync": {"state": "succeeded", "reference": reference},
    }
    holds = (tmp_path / "hold-one", tmp_path / "hold-two")
    return vault, receipt, {"topic.md": digest}, holds


def capture(vault, receipt, approved, holds, database, grants=None):
    return capture_to_index(
        vault,
        receipt,
        "synthetic-run",
        database,
        approved,
        grants if grants is not None else {"topic.md": ("alice", "bob")},
        holds,
    )


def test_captures_only_approved_notes_and_search_withdrawal_uses_existing_index(
    tmp_path,
):
    vault, receipt, approved, holds = make_vault(tmp_path)
    database = tmp_path / "knowledge.sqlite"
    with KnowledgeIndex(database) as index:
        index.index_document(
            "existing/document",
            "Existing synthetic copper record.",
            principals=("alice",),
        )

    revisions = capture(vault, receipt, approved, holds, database)
    assert revisions == {
        "Atlas/Notes/topic.md": hashlib.sha256(
            b"# Approved topic\n\nThe synthetic quasar token is searchable.\n"
        ).hexdigest()
    }

    with KnowledgeIndex(database) as index:
        results = index.search("quasar", "alice")
        assert len(results) == 1
        assert results[0].document_id == "Atlas/Notes/topic.md"
        assert results[0].revision == revisions["Atlas/Notes/topic.md"]
        assert index.search("quasar", "bob")[0].document_id == "Atlas/Notes/topic.md"
        assert index.search("quasar", "mallory") == []
        assert index.search("obsidian", "alice") == []
        assert len(index.search("copper", "alice")) == 1

        assert index.withdraw("Atlas/Notes/topic.md") is True
        assert index.withdraw("Atlas/Notes/topic.md") is False
        assert index.search("quasar", "alice") == []
        assert index.search("quasar", "bob") == []


def test_hold_refuses_capture_before_sync_verification(tmp_path):
    vault, _receipt, approved, holds = make_vault(tmp_path)
    holds[0].symlink_to(tmp_path / "missing-target")
    database = tmp_path / "knowledge.sqlite"

    with pytest.raises(ValueError, match="held"):
        capture(vault, {"invalid": True}, approved, holds, database)

    assert not database.exists()


def test_rejects_dirty_or_unverified_sync_before_indexing(tmp_path):
    vault, receipt, approved, holds = make_vault(tmp_path)
    database = tmp_path / "knowledge.sqlite"
    (vault / "untracked.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not clean"):
        capture(vault, receipt, approved, holds, database)
    assert not database.exists()

    (vault / "untracked.txt").unlink()
    pending = {
        **receipt,
        "sync": {"state": "pending", "reference": receipt["sync"]["reference"]},
    }
    with pytest.raises(ValueError, match="sync state"):
        capture(vault, pending, approved, holds, database)
    assert not database.exists()


def test_rejects_path_traversal_digest_drift_and_missing_grants(tmp_path):
    vault, receipt, approved, holds = make_vault(tmp_path)
    database = tmp_path / "knowledge.sqlite"

    with pytest.raises(ValueError, match="visible relative"):
        capture(
            vault,
            receipt,
            {"../outside.md": approved["topic.md"]},
            holds,
            database,
            grants={"../outside.md": ("alice",)},
        )
    with pytest.raises(ValueError, match="digest"):
        capture(
            vault,
            receipt,
            {"topic.md": "0" * 64},
            holds,
            database,
        )
    with pytest.raises(ValueError, match="exactly the approved notes"):
        capture(vault, receipt, approved, holds, database, grants={})
    assert not database.exists()


def test_rejects_symlink_note_and_index_inside_vault(tmp_path):
    vault, receipt, _approved, holds = make_vault(tmp_path)
    (vault / "Atlas/Notes/link.md").symlink_to("topic.md")
    reference = commit(vault, "add note symlink")
    git(vault, "update-ref", "refs/remotes/origin/main", reference)
    receipt = {**receipt, "sync": {"state": "succeeded", "reference": reference}}

    with pytest.raises(ValueError, match="regular file"):
        capture(
            vault,
            receipt,
            {"link.md": hashlib.sha256(b"topic.md").hexdigest()},
            holds,
            tmp_path / "knowledge.sqlite",
            grants={"link.md": ("alice",)},
        )
    with pytest.raises(ValueError, match="outside the vault"):
        capture(
            vault,
            receipt,
            {
                "topic.md": hashlib.sha256(
                    b"# Approved topic\n\nThe synthetic quasar token is searchable.\n"
                ).hexdigest()
            },
            holds,
            vault / "knowledge.sqlite",
        )
    assert not (vault / "knowledge.sqlite").exists()


def test_cli_accepts_explicit_approvals_and_grants(tmp_path, capsys):
    vault, receipt, approved, holds = make_vault(tmp_path)
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    database = tmp_path / "knowledge.sqlite"
    args = [
        "--vault",
        str(vault),
        "--receipt",
        str(receipt_path),
        "--expected-run",
        "synthetic-run",
        "--database",
        str(database),
        "--hold-sentinel",
        str(holds[0]),
        "--hold-sentinel",
        str(holds[1]),
        "--approve",
        f"topic.md={approved['topic.md']}",
        "--grant",
        "topic.md=alice",
    ]

    assert main(args) == 0
    assert "indexed 1 approved documents" in capsys.readouterr().out
    with KnowledgeIndex(database) as index:
        assert len(index.search("quasar", "alice")) == 1
