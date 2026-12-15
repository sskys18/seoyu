"""Verify a completed knowledge sync using only local Git state."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_REMOTE_MAIN = "refs/remotes/origin/main"
_NOTES_DIRECTORY = b"Atlas/Notes"


def _run_git(vault: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "--no-replace-objects",
                "-c",
                "core.fsmonitor=false",
                *args,
            ],
            cwd=vault,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            | {"GIT_NO_LAZY_FETCH": "1"},
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise ValueError("could not inspect vault with git") from exc


def _git_output(vault: Path, *args: str) -> bytes:
    result = _run_git(vault, *args)
    if result.returncode != 0:
        raise ValueError("git could not verify the vault state")
    return result.stdout


def _git_text(vault: Path, *args: str) -> str:
    try:
        return _git_output(vault, *args).decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise ValueError("git returned an invalid object id") from exc


def _is_ancestor(vault: Path, commit: str, descendant: str) -> bool:
    result = _run_git(vault, "merge-base", "--is-ancestor", commit, descendant)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise ValueError("git could not verify commit ancestry")


def verify_sync(vault: Path, receipt: dict, expected_run: str) -> str:
    """Return the synced commit SHA or raise ValueError when evidence is invalid.

    The receipt contract is the knowledge/1 shape: ``run_id``, ``write_state``,
    and ``sync.state`` / ``sync.reference`` are top-level fields. Atlas note
    changes mean at least one changed path under ``Atlas/Notes`` in the commit
    compared with its first parent.
    """
    if (
        not isinstance(receipt, dict)
        or receipt.get("schema") != "knowledge/1"
        or receipt.get("write_state") != "applied"
    ):
        raise ValueError("receipt is not an applied knowledge/1 receipt")
    if not isinstance(expected_run, str) or not expected_run:
        raise ValueError("expected run identity must be a non-empty string")
    if receipt.get("run_id") != expected_run:
        raise ValueError("receipt run_id does not match expected run")

    sync = receipt.get("sync")
    if not isinstance(sync, dict) or sync.get("state") != "succeeded":
        raise ValueError("receipt sync state is not succeeded")
    reference = sync.get("reference")
    if not isinstance(reference, str) or not _OBJECT_ID.fullmatch(reference):
        raise ValueError("receipt sync reference must be a full Git object id")

    try:
        root = vault.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("vault path is unavailable") from exc
    if not root.is_dir():
        raise ValueError("vault path is not a directory")

    top_level_output = _git_output(root, "rev-parse", "--show-toplevel")
    top_level = Path(os.fsdecode(top_level_output).rstrip("\n"))
    try:
        if top_level.resolve(strict=True) != root:
            raise ValueError("vault must be the Git repository root")
    except (OSError, RuntimeError) as exc:
        raise ValueError("could not resolve vault Git root") from exc

    resolved_reference = _git_text(
        root, "rev-parse", "--verify", f"{reference}^{{commit}}"
    )
    if resolved_reference != reference:
        raise ValueError("receipt sync reference is not an exact commit id")
    if not _is_ancestor(root, reference, _REMOTE_MAIN):
        raise ValueError(
            "sync reference is not reachable from refs/remotes/origin/main"
        )
    if not _is_ancestor(root, reference, "HEAD"):
        raise ValueError("HEAD does not include sync reference")

    parent = _git_text(root, "rev-parse", "--verify", f"{reference}^1")
    changed_paths = _git_output(
        root,
        "diff-tree",
        "--no-commit-id",
        "--name-only",
        "-r",
        "-z",
        "--no-renames",
        parent,
        reference,
    ).split(b"\0")
    if not any(
        path == _NOTES_DIRECTORY or path.startswith(_NOTES_DIRECTORY + b"/")
        for path in changed_paths
    ):
        raise ValueError("sync commit contains no Atlas/Notes changes")

    if _git_output(root, "status", "--porcelain=v1", "-z", "--untracked-files=all"):
        raise ValueError("vault is not clean")
    return reference
