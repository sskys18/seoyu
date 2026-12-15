import subprocess

import pytest

from workspace.knowledge.verify import verify_sync


def git(repo, *args):
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def init_vault(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    git(vault, "init", "--initial-branch=main")
    git(vault, "config", "user.name", "Knowledge test")
    git(vault, "config", "user.email", "knowledge-test@example.invalid")
    write(vault, "Atlas/Notes/topic.md", "before\n")
    git(vault, "add", "--all")
    git(vault, "commit", "-m", "initial vault")
    baseline = git(vault, "rev-parse", "HEAD")
    return vault, baseline


def write(vault, relative, content):
    path = vault / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def commit(vault, message):
    git(vault, "add", "--all")
    git(vault, "commit", "-m", message)
    return git(vault, "rev-parse", "HEAD")


def set_local_origin_main(vault, revision):
    git(vault, "update-ref", "refs/remotes/origin/main", revision)


def make_receipt(reference, **overrides):
    receipt = {
        "schema": "knowledge/1",
        "write_state": "applied",
        "run_id": "run-2026-01",
        "sync": {"state": "succeeded", "reference": reference},
    }
    receipt.update(overrides)
    return receipt


def synced_vault(tmp_path, relative="Atlas/Notes/topic.md"):
    vault, _baseline = init_vault(tmp_path)
    write(vault, relative, "after\n")
    reference = commit(vault, "update vault")
    set_local_origin_main(vault, reference)
    return vault, reference


def test_verify_sync_accepts_clean_commit_reachable_from_local_origin_main(tmp_path):
    vault, reference = synced_vault(tmp_path)

    assert verify_sync(vault, make_receipt(reference), "run-2026-01") == reference


def test_verify_sync_accepts_head_descendant_of_reference(tmp_path):
    vault, reference = synced_vault(tmp_path)
    write(vault, "Inbox/item.md", "later change\n")
    commit(vault, "later commit")

    assert verify_sync(vault, make_receipt(reference), "run-2026-01") == reference


def test_verify_sync_rejects_unsucceeded_receipt(tmp_path):
    vault, reference = synced_vault(tmp_path)
    receipt = make_receipt(reference, sync={"state": "pending", "reference": reference})

    with pytest.raises(ValueError, match="sync state"):
        verify_sync(vault, receipt, "run-2026-01")


def test_verify_sync_requires_expected_run_identity(tmp_path):
    vault, reference = synced_vault(tmp_path)

    with pytest.raises(ValueError, match="run_id"):
        verify_sync(vault, make_receipt(reference), "different-run")


def test_verify_sync_requires_full_exact_commit_id(tmp_path):
    vault, reference = synced_vault(tmp_path)

    with pytest.raises(ValueError, match="full Git object id"):
        verify_sync(vault, make_receipt(reference[:8]), "run-2026-01")


def test_verify_sync_requires_reference_reachable_from_local_origin_main(tmp_path):
    vault, baseline = init_vault(tmp_path)
    write(vault, "Atlas/Notes/topic.md", "after\n")
    reference = commit(vault, "update note")
    set_local_origin_main(vault, baseline)

    with pytest.raises(ValueError, match="origin/main"):
        verify_sync(vault, make_receipt(reference), "run-2026-01")


def test_verify_sync_requires_head_to_include_reference(tmp_path):
    vault, baseline = init_vault(tmp_path)
    write(vault, "Atlas/Notes/topic.md", "after\n")
    reference = commit(vault, "update note")
    set_local_origin_main(vault, reference)
    git(vault, "reset", "--hard", baseline)

    with pytest.raises(ValueError, match="HEAD"):
        verify_sync(vault, make_receipt(reference), "run-2026-01")


def test_verify_sync_requires_changes_under_atlas_notes(tmp_path):
    vault, reference = synced_vault(tmp_path, "Inbox/item.md")

    with pytest.raises(ValueError, match="Atlas/Notes"):
        verify_sync(vault, make_receipt(reference), "run-2026-01")


def test_verify_sync_rejects_dirty_vault(tmp_path):
    vault, reference = synced_vault(tmp_path)
    write(vault, "untracked.txt", "local change\n")

    with pytest.raises(ValueError, match="not clean"):
        verify_sync(vault, make_receipt(reference), "run-2026-01")


def test_verify_sync_rejects_tracked_worktree_changes(tmp_path):
    vault, reference = synced_vault(tmp_path)
    write(vault, "Atlas/Notes/topic.md", "uncommitted change\n")

    with pytest.raises(ValueError, match="not clean"):
        verify_sync(vault, make_receipt(reference), "run-2026-01")
