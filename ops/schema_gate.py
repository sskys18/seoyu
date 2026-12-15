"""Compare two isolated SQLite schema fixtures without modifying either file."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote

TARGET_SCHEMA_VERSION = 45
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class SchemaGateError(ValueError):
    """A redacted, stable failure code for offline schema qualification."""

    def __init__(
        self,
        code: str,
        *,
        left_ddl_sha256: str | None = None,
        right_ddl_sha256: str | None = None,
    ):
        self.code = code
        self.left_ddl_sha256 = left_ddl_sha256
        self.right_ddl_sha256 = right_ddl_sha256
        super().__init__(code)


@dataclass(frozen=True)
class SchemaComparison:
    schema_version: int
    migration_count: int
    left_ddl_sha256: str
    right_ddl_sha256: str


def _fixture_path(value: str | os.PathLike[str]) -> Path:
    try:
        path = Path(value).absolute()
        info = path.lstat()
    except (OSError, TypeError, ValueError):
        raise SchemaGateError("fixture_unreadable") from None

    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
    ):
        raise SchemaGateError("fixture_not_isolated")

    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except OSError:
        raise SchemaGateError("fixture_unreadable") from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SchemaGateError("fixture_not_isolated")

    for suffix in _SIDECAR_SUFFIXES:
        try:
            Path(f"{resolved}{suffix}").lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise SchemaGateError("fixture_not_isolated") from None
        raise SchemaGateError("fixture_not_isolated")

    return resolved


def _normalize_ddl(sql: str) -> str:
    """Collapse formatting whitespace while preserving quoted SQL content."""
    output: list[str] = []
    pending_space = False
    quote_end: str | None = None
    index = 0

    while index < len(sql):
        char = sql[index]
        if quote_end is not None:
            output.append(char)
            if char == quote_end:
                if (
                    quote_end != "]"
                    and index + 1 < len(sql)
                    and sql[index + 1] == quote_end
                ):
                    output.append(sql[index + 1])
                    index += 1
                else:
                    quote_end = None
        elif char.isspace():
            pending_space = True
        elif char in "(),;":
            while output and output[-1] == " ":
                output.pop()
            output.append(char)
            pending_space = False
        else:
            if pending_space and output and output[-1] not in "(,;":
                output.append(" ")
            output.append(char)
            pending_space = False
            if char in "'\"`":
                quote_end = char
            elif char == "[":
                quote_end = "]"
        index += 1

    return "".join(output).strip()


def _ddl_sha256(connection: sqlite3.Connection) -> str:
    try:
        rows = connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE type IN ('table', 'index', 'view', 'trigger') "
            "AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    except sqlite3.Error:
        raise SchemaGateError("corrupt_schema") from None

    objects: list[tuple[str, str, str, str]] = []
    for kind, name, table_name, sql in rows:
        if not all(isinstance(value, str) for value in (kind, name, table_name, sql)):
            raise SchemaGateError("corrupt_schema")
        objects.append((kind, name, table_name, _normalize_ddl(sql)))
    objects.sort(
        key=lambda item: tuple(part.casefold() for part in item[:3]) + item[:3]
    )
    payload = json.dumps(objects, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(payload).hexdigest()


def _validate_required_tables(connection: sqlite3.Connection) -> None:
    expected = {
        "schema_migrations": {"version": ("INTEGER", 1), "applied_at": ("TEXT", 0)},
        "broker_authority": {"singleton": ("INTEGER", 1), "authority_key": ("TEXT", 0)},
    }
    for table, columns in expected.items():
        try:
            rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
        except sqlite3.Error:
            raise SchemaGateError("corrupt_schema") from None
        actual = {row[1]: row for row in rows}
        if set(actual) != set(columns):
            raise SchemaGateError("corrupt_schema")
        for name, (declared_type, primary_key) in columns.items():
            row = actual.get(name)
            if (
                row is None
                or str(row[2]).upper() != declared_type
                or row[5] != primary_key
            ):
                raise SchemaGateError("corrupt_schema")
        if table == "schema_migrations" and actual["applied_at"][3] != 1:
            raise SchemaGateError("corrupt_schema")
        if table == "broker_authority" and actual["authority_key"][3] != 1:
            raise SchemaGateError("corrupt_schema")


def _migration_versions(connection: sqlite3.Connection) -> list[int]:
    try:
        rows = connection.execute(
            "SELECT version, typeof(version) FROM schema_migrations ORDER BY version"
        ).fetchall()
    except sqlite3.Error:
        raise SchemaGateError("corrupt_schema") from None
    if any(kind != "integer" or type(version) is not int for version, kind in rows):
        raise SchemaGateError("corrupt_schema")

    versions = [version for version, _ in rows]
    if versions != list(range(1, len(versions) + 1)):
        raise SchemaGateError("migration_gap")
    if not versions or versions[-1] != TARGET_SCHEMA_VERSION:
        raise SchemaGateError("schema_version_mismatch")
    return versions


def _broker_authority_hash(connection: sqlite3.Connection) -> str:
    try:
        rows = connection.execute(
            "SELECT singleton, authority_key FROM broker_authority"
        ).fetchall()
    except sqlite3.Error:
        raise SchemaGateError("corrupt_schema") from None
    if len(rows) != 1 or rows[0][0] != 1 or not isinstance(rows[0][1], str):
        raise SchemaGateError("corrupt_schema")

    authority_key = rows[0][1]
    try:
        authority = json.loads(authority_key)
    except (json.JSONDecodeError, TypeError):
        raise SchemaGateError("corrupt_schema") from None
    if (
        not isinstance(authority, list)
        or len(authority) != 2
        or not all(isinstance(item, str) for item in authority)
        or not authority[0]
        or not os.path.isabs(authority[0])
        or os.path.normpath(authority[0]) != authority[0]
        or "\0" in authority[0]
        or not authority[1].strip()
        or "\0" in authority[1]
    ):
        raise SchemaGateError("corrupt_schema")
    try:
        return hashlib.sha256(authority_key.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        raise SchemaGateError("corrupt_schema") from None


def _integrity_check(connection: sqlite3.Connection) -> None:
    try:
        cursor = connection.execute("PRAGMA integrity_check")
        first = cursor.fetchone()
        if first is None or first[0] != "ok" or cursor.fetchone() is not None:
            raise SchemaGateError("corrupt_schema")
    except sqlite3.Error:
        raise SchemaGateError("corrupt_schema") from None


def _inspect_fixture(path: Path, expected_authority_sha256: str) -> tuple[int, str]:
    uri = f"file:{quote(str(path), safe='/')}?mode=ro&immutable=1"
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=0)
        connection.execute("PRAGMA query_only = ON")
        _integrity_check(connection)
        _validate_required_tables(connection)
        versions = _migration_versions(connection)
        if not hmac.compare_digest(
            _broker_authority_hash(connection), expected_authority_sha256
        ):
            raise SchemaGateError("authority_mismatch")
        return versions[-1], _ddl_sha256(connection)
    except SchemaGateError:
        raise
    except (OSError, sqlite3.Error, UnicodeError, ValueError, TypeError):
        raise SchemaGateError("corrupt_schema") from None
    finally:
        if connection is not None:
            connection.close()


def compare_fixtures(
    left: str | os.PathLike[str],
    right: str | os.PathLike[str],
    expected_authority_sha256: str,
) -> SchemaComparison:
    """Compare explicit isolated fixtures against schema v45 and an authority digest."""
    if not isinstance(expected_authority_sha256, str) or not _SHA256_RE.fullmatch(
        expected_authority_sha256
    ):
        raise SchemaGateError("invalid_authority_digest")

    left_path = _fixture_path(left)
    right_path = _fixture_path(right)
    try:
        if left_path.samefile(right_path):
            raise SchemaGateError("fixtures_not_distinct")
    except OSError:
        raise SchemaGateError("fixture_unreadable") from None

    left_version, left_fingerprint = _inspect_fixture(
        left_path, expected_authority_sha256
    )
    right_version, right_fingerprint = _inspect_fixture(
        right_path, expected_authority_sha256
    )
    if left_version != right_version:
        raise SchemaGateError("schema_version_mismatch")
    if left_fingerprint != right_fingerprint:
        raise SchemaGateError(
            "schema_fingerprint_mismatch",
            left_ddl_sha256=left_fingerprint,
            right_ddl_sha256=right_fingerprint,
        )
    return SchemaComparison(
        schema_version=left_version,
        migration_count=TARGET_SCHEMA_VERSION,
        left_ddl_sha256=left_fingerprint,
        right_ddl_sha256=right_fingerprint,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--left-fixture", required=True, metavar="FIXTURE")
    parser.add_argument("--right-fixture", required=True, metavar="FIXTURE")
    parser.add_argument("--authority-sha256", required=True, metavar="SHA256")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        result = compare_fixtures(
            arguments.left_fixture, arguments.right_fixture, arguments.authority_sha256
        )
    except SchemaGateError as error:
        output = {"status": "reject", "error": error.code}
        if error.left_ddl_sha256 is not None and error.right_ddl_sha256 is not None:
            output["left_ddl_sha256"] = error.left_ddl_sha256
            output["right_ddl_sha256"] = error.right_ddl_sha256
        print(json.dumps(output, sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps({"status": "match", **asdict(result)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
