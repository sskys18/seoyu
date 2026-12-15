"""Explicit, read-only local tasks for daily notes and vault cleanup review."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

_MAX_DAILY_ENTRIES = 10_000
_MAX_VAULT_ENTRIES = 50_000
_MAX_VAULT_FILES = 10_000
_MAX_HASHED_BYTES = 512 * 1024 * 1024
_DATE_NOTE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class CatalogError(ValueError):
    """A safe-to-display validation or local scan failure."""


class UnsupportedOperation(CatalogError):
    """Raised when an operation is not explicitly in the catalog."""


@dataclass(frozen=True)
class Operation:
    name: str
    family: str
    description: str
    required_inputs: tuple[str, ...]
    read_only: bool = True


_OPERATIONS = {
    "daily.date_coverage": Operation(
        name="daily.date_coverage",
        family="daily",
        description=(
            "Report present and missing ISO-date Markdown notes in an explicit range. "
            "Reads filenames only."
        ),
        required_inputs=("root", "start", "end"),
    ),
    "vault.cleanup_candidates": Operation(
        name="vault.cleanup_candidates",
        family="vault-cleanup",
        description=(
            "Report empty files and exact-content duplicates for human review. "
            "Never changes or deletes files."
        ),
        required_inputs=("root",),
    ),
}


def get_catalog() -> tuple[Operation, ...]:
    """Return the immutable list of supported local operations."""
    return tuple(_OPERATIONS.values())


def _operation(name: object) -> Operation:
    if not isinstance(name, str) or name not in _OPERATIONS:
        raise UnsupportedOperation("unsupported operation")
    return _OPERATIONS[name]


def _parse_date(value: object, field: str) -> date:
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value):
        raise CatalogError(f"{field} must be an ISO date (YYYY-MM-DD)")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise CatalogError(f"{field} must be a real calendar date") from exc


def _require_root(value: object) -> Path:
    if isinstance(value, os.PathLike):
        try:
            value = os.fspath(value)
        except TypeError as exc:
            raise CatalogError("root must be a filesystem path") from exc
    if not isinstance(value, str) or not value or "\x00" in value:
        raise CatalogError("root must be a filesystem path")

    root = Path(os.path.abspath(value))
    try:
        info = root.lstat()
    except OSError as exc:
        raise CatalogError("root must be an accessible directory") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise CatalogError("root must be a real directory, not a symlink")
    return root


def validate_inputs(operation: object, inputs: object) -> dict[str, object]:
    """Validate a catalog request and return normalized, explicit inputs."""
    spec = _operation(operation)
    if not isinstance(inputs, Mapping):
        raise CatalogError("inputs must be a mapping")

    allowed = set(spec.required_inputs)
    keys = set(inputs)
    if any(not isinstance(key, str) for key in keys):
        raise CatalogError("input names must be strings")
    if keys != allowed:
        raise CatalogError("inputs must contain exactly the required fields")

    normalized: dict[str, object] = {"root": _require_root(inputs["root"])}
    if spec.name == "daily.date_coverage":
        start = _parse_date(inputs["start"], "start")
        end = _parse_date(inputs["end"], "end")
        if end < start:
            raise CatalogError("end must not be before start")
        if (end - start).days + 1 > 366:
            raise CatalogError("date range must not exceed 366 days")
        normalized.update(start=start, end=end)
    return normalized


def execute(operation: object, inputs: object) -> dict[str, Any]:
    """Run one supported local task without network access or file mutation."""
    spec = _operation(operation)
    normalized = validate_inputs(spec.name, inputs)
    if spec.name == "daily.date_coverage":
        return _daily_date_coverage(normalized)
    if spec.name == "vault.cleanup_candidates":
        return _vault_cleanup_candidates(normalized)
    raise UnsupportedOperation("unsupported operation")


def _daily_date_coverage(inputs: Mapping[str, object]) -> dict[str, Any]:
    root = inputs["root"]
    start = inputs["start"]
    end = inputs["end"]
    assert isinstance(root, Path)
    assert isinstance(start, date)
    assert isinstance(end, date)

    present: set[date] = set()
    invalid_date_name_count = 0
    non_date_markdown_count = 0
    skipped_symlink_count = 0
    entries_seen = 0

    try:
        with os.scandir(root) as entries:
            for entry in entries:
                entries_seen += 1
                if entries_seen > _MAX_DAILY_ENTRIES:
                    raise CatalogError("daily directory exceeds the safe scan limit")
                if entry.is_symlink():
                    skipped_symlink_count += 1
                    continue
                if not entry.is_file(follow_symlinks=False) or not entry.name.endswith(
                    ".md"
                ):
                    continue
                match = _DATE_NOTE_RE.fullmatch(entry.name)
                if match is None:
                    non_date_markdown_count += 1
                    continue
                try:
                    note_date = date.fromisoformat(match.group(1))
                except ValueError:
                    invalid_date_name_count += 1
                    continue
                if start <= note_date <= end:
                    present.add(note_date)
    except CatalogError:
        raise
    except OSError as exc:
        raise CatalogError("could not inspect the selected daily directory") from exc

    present_dates = sorted(present)
    missing_dates = [
        (start + timedelta(days=offset)).isoformat()
        for offset in range((end - start).days + 1)
        if start + timedelta(days=offset) not in present
    ]
    return {
        "operation": "daily.date_coverage",
        "read_only": True,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "present_dates": [value.isoformat() for value in present_dates],
        "missing_dates": missing_dates,
        "invalid_date_name_count": invalid_date_name_count,
        "non_date_markdown_count": non_date_markdown_count,
        "skipped_symlink_count": skipped_symlink_count,
    }


def _vault_cleanup_candidates(inputs: Mapping[str, object]) -> dict[str, Any]:
    root = inputs["root"]
    assert isinstance(root, Path)

    pending = [root]
    files: list[tuple[Path, str, os.stat_result]] = []
    entries_seen = 0
    skipped_symlink_count = 0
    skipped_special_count = 0

    try:
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                for entry in sorted(entries, key=lambda item: item.name):
                    entries_seen += 1
                    if entries_seen > _MAX_VAULT_ENTRIES:
                        raise CatalogError("vault exceeds the safe entry limit")
                    if entry.is_symlink():
                        skipped_symlink_count += 1
                    elif entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        info = entry.stat(follow_symlinks=False)
                        files.append(
                            (
                                Path(entry.path),
                                Path(entry.path).relative_to(root).as_posix(),
                                info,
                            )
                        )
                        if len(files) > _MAX_VAULT_FILES:
                            raise CatalogError("vault exceeds the safe file limit")
                    else:
                        skipped_special_count += 1
    except CatalogError:
        raise
    except OSError as exc:
        raise CatalogError("could not inspect the selected vault safely") from exc

    planned_bytes = sum(info.st_size for _, _, info in files)
    if planned_bytes > _MAX_HASHED_BYTES:
        raise CatalogError("vault exceeds the safe content-scan limit")

    empty_files: list[str] = []
    content_groups: dict[tuple[int, str], list[str]] = {}
    bytes_hashed = 0
    for path, relative, expected_info in sorted(files, key=lambda item: item[1]):
        if expected_info.st_size == 0:
            empty_files.append(relative)
            continue
        digest, size = _digest_file(path, expected_info)
        bytes_hashed += size
        content_groups.setdefault((size, digest), []).append(relative)

    candidates: list[dict[str, Any]] = [
        {"kind": "empty_file", "paths": [path], "review_only": True}
        for path in empty_files
    ]
    candidates.extend(
        {
            "kind": "duplicate_content",
            "paths": sorted(paths),
            "review_only": True,
        }
        for paths in content_groups.values()
        if len(paths) > 1
    )
    candidates.sort(key=lambda item: (item["kind"], item["paths"]))
    return {
        "operation": "vault.cleanup_candidates",
        "read_only": True,
        "deletion_performed": False,
        "files_scanned": len(files),
        "bytes_hashed": bytes_hashed,
        "skipped_symlink_count": skipped_symlink_count,
        "skipped_special_count": skipped_special_count,
        "candidate_count": len(candidates),
        "candidates": candidates,
    }


def _digest_file(path: Path, expected_info: os.stat_result) -> tuple[str, int]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise CatalogError("could not read a vault file safely") from exc

    digest = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or _file_identity(
                before
            ) != _file_identity(expected_info):
                raise CatalogError("vault changed during the read-only scan")
            while chunk := stream.read(1024 * 1024):
                total += len(chunk)
                if total > _MAX_HASHED_BYTES:
                    raise CatalogError("vault exceeds the safe content-scan limit")
                digest.update(chunk)
            after = os.fstat(stream.fileno())
            if _file_identity(after) != _file_identity(before):
                raise CatalogError("vault changed during the read-only scan")
    except OSError as exc:
        raise CatalogError("could not read a vault file safely") from exc
    return digest.hexdigest(), total


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
