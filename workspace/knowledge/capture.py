"""Capture explicitly approved local notes into the local knowledge index.

The source is the exact commit named by a locally verified knowledge receipt.
No remote is contacted and no file outside the approved ``Atlas/Notes`` paths
is read. Run ``python -m workspace.knowledge.capture --help`` for the CLI.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath

from workspace.knowledge.index import KnowledgeIndex
from workspace.knowledge.verify import verify_sync

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_NOTES_PREFIX = "Atlas/Notes/"


def _approved_notes(approved: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(approved, Mapping):
        raise TypeError("approved must map relative note paths to sha256 digests")
    if not approved:
        raise ValueError("at least one approved note is required")

    result: dict[str, str] = {}
    for relative, digest in approved.items():
        if not isinstance(relative, str) or not isinstance(digest, str):
            raise TypeError("approved paths and digests must be strings")
        try:
            relative.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise ValueError("approved paths must be valid UTF-8") from None
        path = PurePosixPath(relative)
        if (
            not relative
            or relative.startswith("/")
            or "\\" in relative
            or "\x00" in relative
            or path.is_absolute()
            or path.as_posix() != relative
            or any(
                part in {"", ".", ".."} or part.startswith(".")
                for part in relative.split("/")
            )
            or path.suffix != ".md"
        ):
            raise ValueError("approved paths must be visible relative Markdown paths")
        if _SHA256.fullmatch(digest) is None:
            raise ValueError("approved digests must be lowercase sha256 hex")
        result[relative] = digest
    return result


def _grants_for(
    approved: Mapping[str, str], grants: Mapping[str, Iterable[str]]
) -> dict[str, tuple[str, ...]]:
    if not isinstance(grants, Mapping):
        raise TypeError("grants must map approved note paths to principals")
    if set(grants) != set(approved):
        raise ValueError("grants must be supplied for exactly the approved notes")

    normalized: dict[str, tuple[str, ...]] = {}
    for relative, values in grants.items():
        if values is None or isinstance(values, (str, bytes)):
            raise ValueError("each grant must be an iterable of exact principals")
        try:
            principals = tuple(values)
        except TypeError:
            raise ValueError(
                "each grant must be an iterable of exact principals"
            ) from None
        if not principals or any(
            not isinstance(principal, str) or not principal.strip()
            for principal in principals
        ):
            raise ValueError("every approved note requires explicit principals")
        normalized[relative] = tuple(sorted(set(principals)))
    return normalized


def _canonical_hold_pair(
    hold_sentinels: tuple[Path, Path],
) -> tuple[Path, Path]:
    if not isinstance(hold_sentinels, tuple) or len(hold_sentinels) != 2:
        raise TypeError("hold_sentinels must be an explicit pair of paths")
    canonical: list[Path] = []
    for sentinel in hold_sentinels:
        if not isinstance(sentinel, Path):
            raise TypeError("hold sentinel paths must be pathlib.Path values")
        try:
            canonical.append(sentinel.parent.resolve(strict=False) / sentinel.name)
        except (OSError, RuntimeError):
            raise ValueError("could not safely resolve hold sentinel path") from None
    if canonical[0] == canonical[1]:
        raise ValueError("hold sentinel paths must be distinct")
    return canonical[0], canonical[1]


def _check_hold(hold_sentinels: tuple[Path, Path]) -> None:
    for sentinel in hold_sentinels:
        try:
            sentinel.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise ValueError(
                "could not inspect hold sentinel; capture is held"
            ) from None
        raise ValueError("knowledge capture is held by a hold sentinel")


def _git(vault: Path, *args: str) -> bytes:
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update({"GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"})
    try:
        result = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "--no-replace-objects",
                "-c",
                "core.fsmonitor=false",
                *args,
            ],
            cwd=vault,
            env=environment,
            capture_output=True,
            check=False,
        )
    except OSError:
        raise ValueError("could not read the verified local Git commit") from None
    if result.returncode != 0:
        raise ValueError("could not read the verified local Git commit")
    return result.stdout


def _approved_blob_ids(
    vault: Path, commit: str, approved: Mapping[str, str]
) -> dict[str, str]:
    found: dict[str, str] = {}
    for relative in approved:
        requested_path = _NOTES_PREFIX + relative
        tree = _git(
            vault,
            "--literal-pathspecs",
            "ls-tree",
            "-r",
            "-z",
            "--full-tree",
            commit,
            "--",
            requested_path,
        )
        entries = [entry for entry in tree.split(b"\0") if entry]
        if len(entries) != 1:
            raise ValueError("an approved note is missing from the verified commit")
        try:
            metadata, path = entries[0].split(b"\t", 1)
            mode, kind, object_id = metadata.split(b" ")
        except ValueError:
            raise ValueError("verified commit tree has malformed entries") from None
        if path != requested_path.encode("utf-8"):
            raise ValueError("verified commit tree returned an unexpected path")
        if mode not in {b"100644", b"100755"} or kind != b"blob":
            raise ValueError(
                "approved note is not a regular file in the verified commit"
            )
        try:
            found[relative] = object_id.decode("ascii")
        except UnicodeDecodeError:
            raise ValueError("verified commit tree has an invalid blob id") from None
    return found


def _read_approved_blobs(
    vault: Path, blob_ids: Mapping[str, str], approved: Mapping[str, str]
) -> dict[str, str]:
    documents: dict[str, str] = {}
    for relative, object_id in blob_ids.items():
        blob = _git(vault, "cat-file", "blob", object_id)
        if hashlib.sha256(blob).hexdigest() != approved[relative]:
            raise ValueError(
                "approved note digest does not match the verified commit blob"
            )
        try:
            content = blob.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise ValueError("approved note is not valid UTF-8 text") from None
        if not content.strip():
            raise ValueError("approved note must contain non-whitespace text")
        documents[relative] = content
    return documents


def _require_database_outside_vault(database: Path, vault: Path) -> Path:
    try:
        root = vault.resolve(strict=True)
        database_path = database.resolve(strict=False)
    except (OSError, RuntimeError):
        raise ValueError("could not safely resolve vault and index paths") from None
    if database_path == root or root in database_path.parents:
        raise ValueError("knowledge index database must be outside the vault")
    return database_path


def capture_to_index(
    vault: Path,
    receipt: dict,
    expected_run: str,
    database: Path,
    approved: Mapping[str, str],
    grants: Mapping[str, Iterable[str]],
    hold_sentinels: tuple[Path, Path],
) -> dict[str, str]:
    """Index only pinned, explicitly approved notes from a verified local sync.

    ``approved`` keys are visible Markdown paths relative to ``Atlas/Notes``;
    values are lowercase SHA-256 digests of the exact expected file bytes.
    ``grants`` must contain a non-empty explicit principal list for every
    approved note. Return a mapping of index document IDs to content revisions.
    """
    if not isinstance(vault, Path) or not isinstance(database, Path):
        raise TypeError("vault and database must be pathlib.Path values")
    approved_notes = _approved_notes(approved)
    note_grants = _grants_for(approved_notes, grants)
    hold_pair = _canonical_hold_pair(hold_sentinels)

    _check_hold(hold_pair)
    commit = verify_sync(vault, receipt, expected_run)
    blob_ids = _approved_blob_ids(vault, commit, approved_notes)
    documents = _read_approved_blobs(vault, blob_ids, approved_notes)
    index_path = _require_database_outside_vault(database, vault)

    if verify_sync(vault, receipt, expected_run) != commit:
        raise ValueError("verified sync changed during knowledge capture")
    _check_hold(hold_pair)

    revisions: dict[str, str] = {}
    with KnowledgeIndex(index_path) as index:
        for relative, content in documents.items():
            document_id = _NOTES_PREFIX + relative
            revisions[document_id] = index.index_document(
                document_id,
                content,
                principals=note_grants[relative],
            )
    return revisions


def _assignment(value: str, name: str) -> tuple[str, str]:
    key, separator, item = value.partition("=")
    if not separator or not key or not item:
        raise ValueError(f"{name} must use PATH=VALUE syntax")
    return key, item


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Index explicitly approved Markdown from a verified local knowledge "
            "sync; no network access is used."
        )
    )
    parser.add_argument(
        "--vault", required=True, type=Path, help="local Git vault root"
    )
    parser.add_argument(
        "--receipt", required=True, type=Path, help="local sync receipt JSON"
    )
    parser.add_argument("--expected-run", required=True, help="receipt run identity")
    parser.add_argument(
        "--database", required=True, type=Path, help="local SQLite index path"
    )
    parser.add_argument(
        "--hold-sentinel",
        action="append",
        required=True,
        type=Path,
        help="explicit hold path; supply two distinct paths",
    )
    parser.add_argument(
        "--approve",
        action="append",
        required=True,
        metavar="PATH=SHA256",
        help="approved Markdown path relative to Atlas/Notes and pinned digest",
    )
    parser.add_argument(
        "--grant",
        action="append",
        required=True,
        metavar="PATH=PRINCIPAL",
        help="explicit search principal for a path; repeat to add principals",
    )
    arguments = parser.parse_args(argv)

    try:
        if len(arguments.hold_sentinel) != 2:
            raise ValueError("exactly two distinct hold sentinels are required")
        approved: dict[str, str] = {}
        for value in arguments.approve:
            relative, digest = _assignment(value, "--approve")
            if relative in approved:
                raise ValueError("each approved note may be supplied only once")
            approved[relative] = digest
        grants: dict[str, list[str]] = {}
        for value in arguments.grant:
            relative, principal = _assignment(value, "--grant")
            grants.setdefault(relative, []).append(principal)
        with arguments.receipt.open("r", encoding="utf-8") as receipt_file:
            receipt = json.load(receipt_file)
        if not isinstance(receipt, dict) or not receipt:
            raise ValueError("receipt must be a JSON object")
        revisions = capture_to_index(
            arguments.vault,
            receipt,
            arguments.expected_run,
            arguments.database,
            approved,
            grants,
            tuple(arguments.hold_sentinel),
        )
    except (OSError, ValueError, TypeError, sqlite3.Error):
        print("knowledge capture failed; source text was not logged", file=sys.stderr)
        return 2

    print(
        f"indexed {len(revisions)} approved documents from sync "
        f"{receipt['sync']['reference']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
