"""Validate an isolated SQLite recovery candidate without changing or displaying data."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_VIRTUAL_TABLE = re.compile(r"\s*CREATE\s+VIRTUAL\s+TABLE\b", re.IGNORECASE)
_SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
type SQLiteValue = str | int | float | bytes | None


class RestoreCheckError(ValueError):
    """A recovery candidate failed a privacy-safe validation check."""


@dataclass(frozen=True)
class StateExpectation:
    """Require exactly one state row selected by a key to have an expected value."""

    table: str
    key_column: str
    key_value: SQLiteValue
    value_column: str
    expected_value: SQLiteValue


@dataclass(frozen=True)
class RestoreReport:
    """Safe validation metadata; no cursor, epoch, or row contents are returned."""

    sha256: str
    row_counts: tuple[tuple[str, int], ...]
    cursor_checks: int
    epoch_checks: int


@dataclass(frozen=True)
class RestoreExpectation:
    """Explicit validation inputs for one expected restored database."""

    expected_sha256: str
    expected_row_counts: Mapping[str, int]
    cursor_expectations: Sequence[StateExpectation]
    epoch_expectations: Sequence[StateExpectation]


@dataclass(frozen=True)
class TimedRestoreReport:
    """Elapsed recovery time and safe reports for each restored database."""

    elapsed_seconds: float
    reports: tuple[tuple[str, RestoreReport], ...]


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise RestoreCheckError("invalid SQLite identifier")
    if value.lower().startswith("sqlite_"):
        raise RestoreCheckError("internal SQLite objects are not valid expectations")
    return f'"{value}"'


def _sqlite_value(value: object) -> bool:
    if value is None or type(value) in (str, int, bytes):
        return True
    return type(value) is float and isfinite(value)


def _state_expectations(
    expectations: Sequence[StateExpectation], kind: str
) -> tuple[StateExpectation, ...]:
    if isinstance(expectations, (str, bytes)):
        raise RestoreCheckError(f"explicit {kind} expectations are required")
    try:
        items = tuple(expectations)
    except TypeError:
        raise RestoreCheckError(f"explicit {kind} expectations are required") from None
    if not items:
        raise RestoreCheckError(f"explicit {kind} expectations are required")

    seen = set()
    for item in items:
        if not isinstance(item, StateExpectation):
            raise RestoreCheckError(f"invalid {kind} expectation")
        _identifier(item.table)
        _identifier(item.key_column)
        _identifier(item.value_column)
        if not _sqlite_value(item.key_value) or not _sqlite_value(item.expected_value):
            raise RestoreCheckError(f"invalid {kind} expectation")
        identity = (
            item.table.lower(),
            item.key_column.lower(),
            item.key_value,
            item.value_column.lower(),
        )
        if identity in seen:
            raise RestoreCheckError(f"duplicate {kind} expectation")
        seen.add(identity)
    return items


def _row_count_expectations(expected: Mapping[str, int]) -> dict[str, int]:
    if not isinstance(expected, Mapping) or not expected:
        raise RestoreCheckError("explicit row-count expectations are required")
    result = {}
    seen = set()
    for table, count in expected.items():
        _identifier(table)
        if type(count) is not int or count < 0 or table.lower() in seen:
            raise RestoreCheckError("invalid row-count expectation")
        result[table] = count
        seen.add(table.lower())
    return result


def _database_path(database: str | os.PathLike[str]) -> Path:
    try:
        path = Path(os.path.abspath(os.fspath(database)))
        if not path.name:
            raise RestoreCheckError("database must be a regular file")
        for candidate in (*reversed(path.parents), path):
            info = candidate.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise RestoreCheckError("symbolic links are not allowed")
            if candidate == path:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise RestoreCheckError("database must be an unlinked regular file")
            elif not stat.S_ISDIR(info.st_mode):
                raise RestoreCheckError("database path has an unsafe parent")
        return path
    except RestoreCheckError:
        raise
    except (OSError, TypeError, ValueError):
        raise RestoreCheckError("database path is unsafe or unreadable") from None


def _reject_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise RestoreCheckError("SQLite sidecar state is unreadable") from None
        raise RestoreCheckError("SQLite sidecar state is ambiguous")


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _check_snapshot(path: Path, fd: int, signature: tuple[int, ...]) -> None:
    for candidate in (*reversed(path.parents), path):
        info = candidate.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise RestoreCheckError("symbolic links are not allowed")
        if candidate == path:
            if not stat.S_ISREG(info.st_mode) or _signature(info) != signature:
                raise RestoreCheckError("database changed during validation")
        elif not stat.S_ISDIR(info.st_mode):
            raise RestoreCheckError("database path has an unsafe parent")
    if _signature(os.fstat(fd)) != signature:
        raise RestoreCheckError("database changed during validation")
    _reject_sidecars(path)


def _hash_file(fd: int) -> str:
    os.lseek(fd, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    while block := os.read(fd, 1024 * 1024):
        digest.update(block)
    return digest.hexdigest()


def _require_table(connection: sqlite3.Connection, table: str) -> None:
    rows = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchmany(2)
    if (
        len(rows) != 1
        or rows[0][0] is None
        or _VIRTUAL_TABLE.match(_SQL_COMMENT.sub(" ", rows[0][0]))
    ):
        raise RestoreCheckError(
            "expected ordinary SQLite table is missing or ambiguous"
        )


def _reject_virtual_tables(connection: sqlite3.Connection) -> None:
    definitions = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table'"
    )
    for (definition,) in definitions:
        if definition is None or _VIRTUAL_TABLE.match(
            _SQL_COMMENT.sub(" ", definition)
        ):
            raise RestoreCheckError("virtual SQLite tables are not accepted")


def _check_state(
    connection: sqlite3.Connection,
    expectations: Sequence[StateExpectation],
    kind: str,
) -> None:
    for item in expectations:
        _require_table(connection, item.table)
        query = (
            f"SELECT {_identifier(item.value_column)} "
            f"FROM {_identifier(item.table)} "
            f"WHERE {_identifier(item.key_column)} = ?"
        )
        rows = connection.execute(query, (item.key_value,)).fetchmany(2)
        if len(rows) != 1 or rows[0][0] != item.expected_value:
            raise RestoreCheckError(f"{kind} state expectation failed")


def validate_restore(
    database: str | os.PathLike[str],
    *,
    expected_sha256: str,
    expected_row_counts: Mapping[str, int],
    cursor_expectations: Sequence[StateExpectation],
    epoch_expectations: Sequence[StateExpectation],
) -> RestoreReport:
    """Validate a single standalone database read-only against explicit expectations.

    The supplied digest is mandatory. WAL, shared-memory, and rollback-journal
    sidecars, symlinked paths, hard-linked files, and non-default journal modes
    are rejected. The caller must provide at least one row-count, cursor, and
    epoch expectation; only counts and the file digest appear in the report.
    The caller is responsible for supplying an isolated synthetic file and a
    digest from a trusted source; this function does not establish provenance.
    """
    if not isinstance(expected_sha256, str) or not _SHA256.fullmatch(expected_sha256):
        raise RestoreCheckError("a lowercase SHA-256 digest is required")
    counts = _row_count_expectations(expected_row_counts)
    cursors = _state_expectations(cursor_expectations, "cursor")
    epochs = _state_expectations(epoch_expectations, "epoch")
    path = _database_path(database)
    _reject_sidecars(path)

    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise RestoreCheckError("safe no-follow file opening is unavailable")
    flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise RestoreCheckError("database is unsafe or unreadable") from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RestoreCheckError("database must be an unlinked regular file")
        signature = _signature(info)
        _check_snapshot(path, fd, signature)
        digest = _hash_file(fd)
        if digest != expected_sha256:
            raise RestoreCheckError("database digest mismatch")
        _check_snapshot(path, fd, signature)

        try:
            with closing(
                sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
            ) as connection:
                connection.execute("PRAGMA query_only = ON")
                connection.execute("PRAGMA trusted_schema = OFF")

                databases = connection.execute("PRAGMA database_list").fetchall()
                if len(databases) != 1 or databases[0][1] != "main":
                    raise RestoreCheckError("database connection state is ambiguous")

                journal_modes = connection.execute(
                    "PRAGMA main.journal_mode"
                ).fetchall()
                if journal_modes != [("delete",)]:
                    raise RestoreCheckError("database journal state is ambiguous")

                _reject_virtual_tables(connection)

                # SQLite can skip CHECK constraints on a read-only connection.
                # Validate a writable in-memory snapshot, never the source file.
                with closing(sqlite3.connect(":memory:")) as snapshot:
                    connection.backup(snapshot)
                    snapshot.execute("PRAGMA trusted_schema = OFF")
                    integrity = snapshot.execute("PRAGMA integrity_check")
                    first = integrity.fetchone()
                    if first != ("ok",) or integrity.fetchone() is not None:
                        raise RestoreCheckError("SQLite integrity check failed")

                if (
                    connection.execute("PRAGMA foreign_key_check").fetchone()
                    is not None
                ):
                    raise RestoreCheckError("SQLite foreign-key check failed")

                actual_counts = {}
                for table, expected_count in counts.items():
                    _require_table(connection, table)
                    quoted = _identifier(table)
                    actual = connection.execute(
                        f"SELECT count(*) FROM {quoted}"
                    ).fetchone()
                    if actual is None or actual[0] != expected_count:
                        raise RestoreCheckError("SQLite row-count check failed")
                    actual_counts[table] = actual[0]

                _check_state(connection, cursors, "cursor")
                _check_state(connection, epochs, "epoch")
        except RestoreCheckError:
            raise
        except sqlite3.Error:
            raise RestoreCheckError("SQLite recovery checks failed") from None

        _check_snapshot(path, fd, signature)
        if _hash_file(fd) != expected_sha256:
            raise RestoreCheckError("database changed during validation")
        return RestoreReport(
            sha256=digest,
            row_counts=tuple(sorted(actual_counts.items())),
            cursor_checks=len(cursors),
            epoch_checks=len(epochs),
        )
    except RestoreCheckError:
        raise
    except (OSError, ValueError):
        raise RestoreCheckError("database validation failed") from None
    finally:
        os.close(fd)


def validate_timed_restore(
    restore: Callable[[], Mapping[str, str | os.PathLike[str]]],
    *,
    expected_databases: Mapping[str, RestoreExpectation],
    max_seconds: float,
) -> TimedRestoreReport:
    """Run an offline restore and validate every expected database within a target.

    Timing starts immediately before the callback and ends after the final
    database validation. Restored paths remain caller-owned on success and
    failure; this function never removes them.
    """
    if not callable(restore):
        raise RestoreCheckError("an offline restore callback is required")
    if type(max_seconds) not in (int, float):
        raise RestoreCheckError("max_seconds must be a finite positive number")
    try:
        target_seconds = float(max_seconds)
    except OverflowError:
        raise RestoreCheckError(
            "max_seconds must be a finite positive number"
        ) from None
    if not isfinite(target_seconds) or target_seconds <= 0:
        raise RestoreCheckError("max_seconds must be a finite positive number")
    if not isinstance(expected_databases, Mapping) or not expected_databases:
        raise RestoreCheckError("explicit expected databases are required")

    checks = tuple(expected_databases.items())
    if any(
        not isinstance(name, str)
        or not name.strip()
        or not isinstance(expectation, RestoreExpectation)
        for name, expectation in checks
    ):
        raise RestoreCheckError("invalid expected database checks")
    expected_names = {name for name, _ in checks}

    started = time.monotonic()
    restored_paths = restore()
    if not isinstance(restored_paths, Mapping):
        raise RestoreCheckError("restore callback must return database paths by name")
    restored_items = tuple(restored_paths.items())
    if any(not isinstance(name, str) or not name.strip() for name, _ in restored_items):
        raise RestoreCheckError("restore callback returned invalid database names")
    paths_by_name = dict(restored_items)
    if set(paths_by_name) != expected_names:
        raise RestoreCheckError("restored database set does not match expectations")

    reports = []
    for name, expectation in sorted(checks):
        reports.append(
            (
                name,
                validate_restore(
                    paths_by_name[name],
                    expected_sha256=expectation.expected_sha256,
                    expected_row_counts=expectation.expected_row_counts,
                    cursor_expectations=expectation.cursor_expectations,
                    epoch_expectations=expectation.epoch_expectations,
                ),
            )
        )

    elapsed = time.monotonic() - started
    if not isfinite(elapsed) or elapsed < 0:
        raise RestoreCheckError("monotonic timer returned an invalid duration")
    if elapsed > target_seconds:
        raise RestoreCheckError("recovery validation exceeded the time target")
    return TimedRestoreReport(elapsed_seconds=elapsed, reports=tuple(reports))
