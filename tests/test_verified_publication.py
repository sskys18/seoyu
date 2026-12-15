import hashlib
import subprocess

import pytest

import workspace.publishing.verified as publication
from workspace.publishing.verified import build_verified_projection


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
    git(vault, "config", "user.name", "Publication test")
    git(vault, "config", "user.email", "publication-test@example.invalid")
    write(vault, "Atlas/Notes/topic.md", b"old note\n")
    commit(vault, "initial notes")

    approved_digest = write(
        vault, "Atlas/Notes/topic.md", b"# Approved note\n\nPublic text.\n"
    )
    write(vault, "Atlas/Notes/unapproved.md", b"Must not be projected.\n")
    reference = commit(vault, "sync approved note")
    git(vault, "update-ref", "refs/remotes/origin/main", reference)

    receipt = {
        "schema": "knowledge/1",
        "write_state": "applied",
        "run_id": "synthetic-run",
        "sync": {"state": "succeeded", "reference": reference},
    }
    holds = (tmp_path / "hold-one", tmp_path / "hold-two")
    return vault, reference, receipt, {"topic.md": approved_digest}, holds


def test_projects_only_approved_blobs_from_exact_verified_commit(tmp_path, monkeypatch):
    vault, reference, receipt, approved, holds = make_vault(tmp_path)
    output = tmp_path / "release"

    write(vault, "Atlas/Notes/topic.md", b"Later HEAD content must not appear.\n")
    commit(vault, "later local commit")
    expected_blob = git(vault, "rev-parse", f"{reference}:Atlas/Notes/topic.md")
    original_git = publication._git
    blob_reads = []

    def record_blob_reads(repo, *args):
        if args[:2] == ("cat-file", "blob"):
            blob_reads.append(args[2])
        return original_git(repo, *args)

    monkeypatch.setattr(publication, "_git", record_blob_reads)

    result = build_verified_projection(
        vault, receipt, "synthetic-run", output, approved, holds
    )

    assert result == reference
    index = (output / "index.html").read_text(encoding="utf-8")
    page = (output / "documents/topic.html").read_text(encoding="utf-8")
    assert "topic.md" in index
    assert "Approved note" in page
    assert "Later HEAD content" not in page
    assert "unapproved.md" not in index + page
    assert not (output / "documents/unapproved.html").exists()
    assert blob_reads == [expected_blob]


def test_hold_sentinel_blocks_before_verification_and_during_build(
    tmp_path, monkeypatch
):
    vault, _reference, receipt, approved, holds = make_vault(tmp_path)
    output = tmp_path / "release"
    holds[0].write_text("hold", encoding="utf-8")

    with pytest.raises(ValueError, match="held"):
        build_verified_projection(
            vault, receipt, "synthetic-run", output, approved, holds
        )
    assert not output.exists()

    holds[0].unlink()
    original_build = publication.build_projection

    def build_then_hold(source, destination, allowed):
        original_build(source, destination, allowed)
        holds[1].write_text("hold", encoding="utf-8")

    monkeypatch.setattr(publication, "build_projection", build_then_hold)
    with pytest.raises(ValueError, match="held"):
        build_verified_projection(
            vault, receipt, "synthetic-run", output, approved, holds
        )
    assert not output.exists()
    assert list(tmp_path.glob(".release.verified-*")) == []


def test_hold_sentinel_after_atomic_publish_removes_release(tmp_path, monkeypatch):
    vault, _reference, receipt, approved, holds = make_vault(tmp_path)
    output = tmp_path / "release"
    original_verify = publication.verify_sync
    calls = 0

    def verify_then_hold(*args):
        nonlocal calls
        calls += 1
        result = original_verify(*args)
        if calls == 3:
            holds[0].write_text("hold", encoding="utf-8")
        return result

    monkeypatch.setattr(publication, "verify_sync", verify_then_hold)
    with pytest.raises(ValueError, match="held"):
        build_verified_projection(
            vault, receipt, "synthetic-run", output, approved, holds
        )
    assert not output.exists()
    assert list(tmp_path.glob(".release.verified-*")) == []


def test_rejects_traversal_symlink_blobs_and_hash_drift(tmp_path):
    vault, _reference, receipt, _approved, holds = make_vault(tmp_path)
    with pytest.raises(ValueError, match="visible relative"):
        build_verified_projection(
            vault,
            receipt,
            "synthetic-run",
            tmp_path / "traversal",
            {"../topic.md": "a" * 64},
            holds,
        )
    assert not (tmp_path / "traversal").exists()

    symlink_vault = tmp_path / "symlink-vault"
    symlink_vault.mkdir()
    git(symlink_vault, "init", "--initial-branch=main")
    git(symlink_vault, "config", "user.name", "Publication test")
    git(symlink_vault, "config", "user.email", "publication-test@example.invalid")
    write(symlink_vault, "Atlas/Notes/regular.md", b"regular\n")
    commit(symlink_vault, "initial note")
    (symlink_vault / "Atlas/Notes/link.md").symlink_to("regular.md")
    symlink_ref = commit(symlink_vault, "add symlink")
    git(symlink_vault, "update-ref", "refs/remotes/origin/main", symlink_ref)
    symlink_receipt = {
        "schema": "knowledge/1",
        "write_state": "applied",
        "run_id": "synthetic-run",
        "sync": {"state": "succeeded", "reference": symlink_ref},
    }

    with pytest.raises(ValueError, match="regular file"):
        build_verified_projection(
            symlink_vault,
            symlink_receipt,
            "synthetic-run",
            tmp_path / "symlink-release",
            {"link.md": hashlib.sha256(b"regular.md").hexdigest()},
            holds,
        )
    assert not (tmp_path / "symlink-release").exists()

    wrong_hash = {"topic.md": "0" * 64}
    with pytest.raises(ValueError, match="digest"):
        build_verified_projection(
            vault, receipt, "synthetic-run", tmp_path / "drift", wrong_hash, holds
        )
    assert not (tmp_path / "drift").exists()


def test_rejects_dirty_vault_wrong_run_and_existing_destination(tmp_path):
    vault, _reference, receipt, approved, holds = make_vault(tmp_path)
    dirty_output = tmp_path / "dirty-output"
    write(vault, "untracked.txt", b"dirty\n")
    with pytest.raises(ValueError, match="not clean"):
        build_verified_projection(
            vault, receipt, "synthetic-run", dirty_output, approved, holds
        )
    assert not dirty_output.exists()
    (vault / "untracked.txt").unlink()

    with pytest.raises(ValueError, match="run_id"):
        build_verified_projection(
            vault, receipt, "wrong-run", dirty_output, approved, holds
        )
    assert not dirty_output.exists()

    dirty_output.mkdir()
    marker = dirty_output / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="fresh"):
        build_verified_projection(
            vault, receipt, "synthetic-run", dirty_output, approved, holds
        )
    assert marker.read_text(encoding="utf-8") == "keep"


def test_requires_exactly_two_distinct_hold_paths(tmp_path):
    vault, _reference, receipt, approved, holds = make_vault(tmp_path)

    with pytest.raises(TypeError, match="explicit pair"):
        build_verified_projection(
            vault,
            receipt,
            "synthetic-run",
            tmp_path / "release",
            approved,
            (holds[0],),
        )
    with pytest.raises(ValueError, match="distinct"):
        build_verified_projection(
            vault,
            receipt,
            "synthetic-run",
            tmp_path / "release",
            approved,
            (holds[0], holds[0]),
        )
    assert not (tmp_path / "release").exists()
