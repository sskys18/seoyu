"""Read-only adapters for the installed native Telegram and X primary sources.

`iter_primary_sources` emits observation, membership, and coverage events. Native
identity is independent of the database/file container that held an observation.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import time
import uuid
from typing import Any

TOPICS = ("crypto", "ai", "general")
X_BINDING_TOPICS = ("crypto", "ai")
SOURCE_KEYS = ("telegram", "x")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_X_ID = re.compile(r"[0-9]+\Z")
_TG_CHAT_ID = re.compile(r"-?[0-9]+\Z")
_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})\Z"
)

_REPLICA_COLUMNS = (
    ("chat_id", "TEXT", 1),
    ("msg_id", "INTEGER", 2),
    ("username", "TEXT", 0),
    ("title", "TEXT", 0),
    ("chat_type", "TEXT", 0),
    ("date", "INTEGER", 0),
    ("edit_date", "INTEGER", 0),
    ("text", "TEXT", 0),
    ("views", "INTEGER", 0),
    ("forwards", "INTEGER", 0),
    ("reactions", "TEXT", 0),
    ("fwd_from", "TEXT", 0),
    ("links", "TEXT", 0),
    ("first_seen", "INTEGER", 0),
    ("updated", "INTEGER", 0),
    ("is_core", "INTEGER", 0),
    ("sender_id", "TEXT", 0),
    ("reply_to", "INTEGER", 0),
    ("media_type", "TEXT", 0),
    ("grouped_id", "TEXT", 0),
    # forum topic id, appended by oci/tg/collector.js (alter table add column) for the Seoyu forum routing
    ("top_id", "INTEGER", 0),
)
_DUKSUA_COLUMNS = (
    ("id", "INTEGER", 1),
    ("date", "INTEGER", 0),
    ("sender_name", "TEXT", 0),
    ("text", "TEXT", 0),
    ("fwd_from_name", "TEXT", 0),
    ("fwd_link", "TEXT", 0),
    ("links", "TEXT", 0),
)
_REPLICA_SELECT = ",".join(column for column, _, _ in _REPLICA_COLUMNS)
_DUKSUA_SELECT = ",".join(column for column, _, _ in _DUKSUA_COLUMNS)


class PrimarySourceError(ValueError):
    """A source or immutable binding failed a safe, non-sensitive validation."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def normalized_primary_sha256(record: Mapping[str, Any]) -> str:
    """Hash normalized primary fields as UTF-8 canonical JSON.

    The encoding is `json.dumps(record, ensure_ascii=False, sort_keys=True,
    separators=(",", ":"), allow_nan=False).encode("utf-8")`, followed by
    SHA-256. Memberships, observation time, and container provenance are not
    part of `record`; stable primary metadata is. Mutable collection counters
    such as views, reactions, and public metrics stay in `source_payload` and
    are excluded from the normalized primary hash.
    """
    if not isinstance(record, Mapping) or any(not isinstance(key, str) for key in record):
        raise PrimarySourceError("normalized_record_invalid")
    try:
        encoded = json.dumps(
            dict(record), ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise PrimarySourceError("normalized_record_invalid") from None
    return hashlib.sha256(encoded).hexdigest()


def iter_primary_sources(
    sources: Mapping[str, Any] | None,
    *,
    observed_at: str,
) -> Iterator[dict[str, Any]]:
    """Stream native observations, separate memberships, and final coverage.

    Binding contract:
      * `sources` is null, or contains exactly `telegram` and `x`.
      * `telegram` is null or `{replica_db, duksua_db, duksua_chat_id,
        membership_snapshot}`. Database paths are absolute strings or null.
        `membership_snapshot` is `{replica_db_sha256, duksua_db_sha256,
        by_document_id}`. Every native ID in the bound database snapshot must
        appear in `by_document_id`; an empty topic list means explicitly
        unselected. The per-database hashes are SHA-256 of the exact SQLite
        file bytes, checked around a read-only transaction.
      * `x` is null or `{crypto, ai}`, each an absolute directory path or null.
        Files `rN.json` and the raw query responses `foryou/qN.txt` are the
        only accepted primary containers. A bound directory selects its topic.
      * `observed_at` is a required RFC 3339 timestamp with an explicit zone.

    Events have `kind` equal to `observation`, `membership`, or `coverage`.
    A consumer must stage observations and publish them only when the final
    coverage event for that binding is `ok`; failed coverage can follow already
    streamed observations. No source is opened for writing.
    """
    observed = _normalize_rfc3339(observed_at, "observed_at_invalid")
    try:
        bindings = _validate_top_sources(sources)
    except PrimarySourceError as exc:
        yield _coverage("telegram", "failed", exc.code)
        yield _coverage("x", "failed", exc.code, topic="crypto")
        yield _coverage("x", "failed", exc.code, topic="ai")
        return

    telegram = bindings["telegram"]
    if telegram is None:
        yield _coverage("telegram", "unavailable", "source_unavailable")
    else:
        yield from _telegram_events(telegram, observed)

    x_binding = bindings["x"]
    if x_binding is None:
        yield _coverage("x", "unavailable", "source_unavailable", topic="crypto")
        yield _coverage("x", "unavailable", "source_unavailable", topic="ai")
    else:
        try:
            x_dirs = _validate_x_binding(x_binding)
        except PrimarySourceError as exc:
            yield _coverage("x", "failed", exc.code, topic="crypto")
            yield _coverage("x", "failed", exc.code, topic="ai")
        else:
            for topic in X_BINDING_TOPICS:
                directory = x_dirs[topic]
                if directory is None:
                    yield _coverage("x", "unavailable", "source_unavailable", topic=topic)
                else:
                    yield from _x_events(topic, directory, observed)


def _coverage(
    source: str,
    status: str,
    code: str,
    *,
    topic: str | None = None,
    records: int = 0,
    observations: int = 0,
    memberships: int = 0,
    text_records: int = 0,
    media_only_records: int = 0,
    empty_text_records: int = 0,
    unclassified_empty_records: int = 0,
    snapshot_sha256: str | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "kind": "coverage",
        "source": source,
        "status": status,
        "code": code,
        "records": records,
        "observations": observations,
        "memberships": memberships,
        "text_records": text_records,
        "media_only_records": media_only_records,
        "empty_text_records": empty_text_records,
        "unclassified_empty_records": unclassified_empty_records,
        "snapshot_sha256": snapshot_sha256,
    }
    if topic is not None:
        event["topic"] = topic
    return event


def _validate_top_sources(sources: Mapping[str, Any] | None) -> dict[str, Any]:
    if sources is None:
        return {"telegram": None, "x": None}
    if not isinstance(sources, Mapping) or set(sources) != set(SOURCE_KEYS):
        raise PrimarySourceError("source_bindings_invalid")
    return {key: sources[key] for key in SOURCE_KEYS}


def _validate_telegram_binding(binding: Any) -> dict[str, Any]:
    expected = {"replica_db", "duksua_db", "duksua_chat_id", "membership_snapshot"}
    if not isinstance(binding, Mapping) or set(binding) != expected:
        raise PrimarySourceError("telegram_binding_invalid")
    paths: dict[str, str | None] = {}
    for key in ("replica_db", "duksua_db"):
        value = binding[key]
        if value is not None:
            paths[key] = _absolute_path(value)
        else:
            paths[key] = None
    if all(path is None for path in paths.values()):
        raise PrimarySourceError("telegram_binding_has_no_source")

    chat_id = binding["duksua_chat_id"]
    if not isinstance(chat_id, str) or not _TG_CHAT_ID.fullmatch(chat_id) or str(int(chat_id)) != chat_id:
        raise PrimarySourceError("duksua_chat_id_invalid")
    snapshot = binding["membership_snapshot"]
    if not isinstance(snapshot, Mapping) or set(snapshot) != {
        "replica_db_sha256", "duksua_db_sha256", "by_document_id"
    }:
        raise PrimarySourceError("membership_snapshot_invalid")
    expected_hashes: dict[str, str | None] = {}
    for key, path in paths.items():
        value = snapshot[key + "_sha256"]
        if path is None:
            if value is not None:
                raise PrimarySourceError("membership_snapshot_invalid")
            expected_hashes[key] = None
        else:
            if not isinstance(value, str) or not _SHA256.fullmatch(value):
                raise PrimarySourceError("membership_snapshot_invalid")
            expected_hashes[key] = value
    raw_memberships = snapshot["by_document_id"]
    if not isinstance(raw_memberships, Mapping):
        raise PrimarySourceError("membership_snapshot_invalid")
    memberships: dict[str, tuple[str, ...]] = {}
    for document_id, topic_values in raw_memberships.items():
        if not isinstance(document_id, str) or not _valid_telegram_document_id(document_id):
            raise PrimarySourceError("membership_snapshot_invalid")
        if not isinstance(topic_values, list) or any(topic not in TOPICS for topic in topic_values):
            raise PrimarySourceError("membership_snapshot_invalid")
        if len(topic_values) != len(set(topic_values)):
            raise PrimarySourceError("membership_snapshot_invalid")
        memberships[document_id] = tuple(sorted(topic_values))
    return {
        **paths,
        "duksua_chat_id": chat_id,
        "expected_hashes": expected_hashes,
        "memberships": memberships,
    }


def _validate_x_binding(binding: Any) -> dict[str, str | None]:
    if not isinstance(binding, Mapping) or set(binding) != set(X_BINDING_TOPICS):
        raise PrimarySourceError("x_binding_invalid")
    result: dict[str, str | None] = {}
    for topic in X_BINDING_TOPICS:
        value = binding[topic]
        result[topic] = None if value is None else _absolute_path(value)
    return result


def _absolute_path(value: Any) -> str:
    if not isinstance(value, str) or not os.path.isabs(value) or "\x00" in value:
        raise PrimarySourceError("source_path_invalid")
    return os.path.abspath(value)


def _valid_telegram_document_id(value: str) -> bool:
    match = re.fullmatch(r"telegram/(-?[0-9]+)/([1-9][0-9]*)", value)
    if match is None:
        return False
    return str(int(match.group(1))) == match.group(1)


def _normalize_rfc3339(value: Any, code: str) -> str:
    if not isinstance(value, str) or not _RFC3339.fullmatch(value):
        raise PrimarySourceError(code)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise PrimarySourceError(code) from None
    if parsed.tzinfo is None:
        raise PrimarySourceError(code)
    try:
        return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, ValueError):
        raise PrimarySourceError(code) from None


def _epoch_to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise PrimarySourceError("record_timestamp_invalid")
    try:
        return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        raise PrimarySourceError("record_timestamp_invalid") from None


def _source_ref(
    document_id: str,
    section_sha256: str,
    urls: list[str],
    published_at: str | None,
    observed_at: str,
) -> dict[str, Any]:
    return {
        "document_id": document_id,
        "path": None,
        "locator": {"kind": "native"},
        "file_sha256": None,
        "section_sha256": section_sha256,
        "parser": None,
        "urls": urls,
        "published_at": published_at,
        "observed_at": observed_at,
    }


def _text_sha256(text: str | None) -> str:
    return hashlib.sha256((text if text is not None else "").encode("utf-8")).hexdigest()


def _unique_strings(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _content_coverage(text: str | None, has_media: bool | None) -> str:
    if text:
        return "text"
    if has_media is None:
        return "empty-text-unclassified"
    return "media-only" if has_media else "empty-text"


def _validate_int_or_none(value: Any, code: str, *, minimum: int | None = None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise PrimarySourceError(code)
    if minimum is not None and value < minimum:
        raise PrimarySourceError(code)
    return value


def _validate_text_or_none(value: Any, code: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise PrimarySourceError(code)
    return value


def _json_column(value: Any, expected_type: type, code: str) -> Any:
    if value is None:
        return None
    if not isinstance(value, str):
        raise PrimarySourceError(code)
    try:
        decoded = json.loads(value, object_pairs_hook=_unique_object_pairs, parse_constant=_reject_json_constant)
    except (ValueError, TypeError, UnicodeError):
        raise PrimarySourceError(code) from None
    if not isinstance(decoded, expected_type):
        raise PrimarySourceError(code)
    return decoded


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_json_constant(_value: str) -> Any:
    raise ValueError("invalid JSON constant")


def _sqlite_file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        raise PrimarySourceError("source_read_failed") from None
    return digest.hexdigest()


def _sidecar_paths(path: str) -> tuple[str, ...]:
    return tuple(path + suffix for suffix in ("-wal", "-shm", "-journal"))


def _require_no_sqlite_sidecars(path: str) -> None:
    if any(os.path.lexists(sidecar) for sidecar in _sidecar_paths(path)):
        raise PrimarySourceError("unsafe_sqlite_sidecar")


@contextmanager
def _readonly_messages(path: str, columns: tuple[tuple[str, str, int], ...]) -> Iterator[tuple[sqlite3.Connection, str]]:
    if os.path.islink(path) or not os.path.isfile(path):
        raise PrimarySourceError("source_missing")
    _require_no_sqlite_sidecars(path)
    try:
        # A mode=ro connection can still create WAL/SHM files when opened.
        # Reject the persistent journal flag first; immutable also closes that race.
        with open(path, "rb") as source:
            header = source.read(20)
        if len(header) != 20 or header[:16] != b"SQLite format 3\x00":
            raise PrimarySourceError("sqlite_header_invalid")
        if 2 in header[18:20]:
            raise PrimarySourceError("unsafe_sqlite_wal")
        if header[18:20] != b"\x01\x01":
            raise PrimarySourceError("sqlite_header_invalid")
        uri = Path(path).as_uri() + "?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
        connection.row_factory = sqlite3.Row
    except PrimarySourceError:
        raise
    except (OSError, sqlite3.Error, ValueError):
        raise PrimarySourceError("sqlite_open_failed") from None
    before_hash: str | None = None
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).casefold() == "wal":
            raise PrimarySourceError("unsafe_sqlite_wal")
        _require_no_sqlite_sidecars(path)
        _validate_message_schema(connection, columns)
        before_hash = _sqlite_file_sha256(path)
        yield connection, before_hash
        after_hash = _sqlite_file_sha256(path)
        _require_no_sqlite_sidecars(path)
        if before_hash != after_hash:
            raise PrimarySourceError("source_changed_during_read")
        connection.execute("ROLLBACK")
    except PrimarySourceError:
        raise
    except (OSError, sqlite3.Error, ValueError):
        raise PrimarySourceError("sqlite_read_failed") from None
    finally:
        connection.close()


def _validate_message_schema(
    connection: sqlite3.Connection,
    columns: tuple[tuple[str, str, int], ...],
) -> None:
    rows = list(connection.execute("PRAGMA table_info(messages)"))
    if not rows:
        raise PrimarySourceError("sqlite_schema_invalid")
    if len(rows) != len(columns):
        raise PrimarySourceError("sqlite_schema_invalid")
    for row, (name, declared_type, primary_key_position) in zip(rows, columns):
        if (
            row["name"] != name
            or (row["type"] or "").upper() != declared_type
            or row["pk"] != primary_key_position
        ):
            raise PrimarySourceError("sqlite_schema_invalid")


@dataclass(frozen=True)
class TelegramSnapshot:
    sources: dict[str, Any]
    membership_snapshot_sha256: str
    by_document_id: dict[str, list[str]]


def _canonical_json_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise PrimarySourceError("source_fingerprint_failed") from None


def _valid_admissions(value: Any) -> dict[str, list[str]]:
    if not isinstance(value, Mapping) or set(value) != {"schema", "by_document_id"}:
        raise PrimarySourceError("telegram_admissions_invalid")
    if value.get("schema") != "knowledge/1":
        raise PrimarySourceError("telegram_admissions_invalid")
    records = value.get("by_document_id")
    if not isinstance(records, Mapping):
        raise PrimarySourceError("telegram_admissions_invalid")
    result: dict[str, list[str]] = {}
    for document_id, topics in records.items():
        if (
            not isinstance(document_id, str)
            or not _valid_telegram_document_id(document_id)
            or not isinstance(topics, list)
            or not topics
            or any(not isinstance(topic, str) or topic not in TOPICS for topic in topics)
            or topics != sorted(set(topics))
        ):
            raise PrimarySourceError("telegram_admissions_invalid")
        result[document_id] = list(topics)
    return result


def _has_symlink_component(path: str) -> bool:
    absolute = os.path.abspath(path)
    current = os.path.splitdrive(absolute)[0] + os.sep
    for part in Path(absolute).parts[1:]:
        current = os.path.join(current, part)
        if os.path.islink(current):
            return True
    return False


def _private_cache_root(path: str) -> str:
    if not isinstance(path, str) or not os.path.isabs(path) or "\x00" in path:
        raise PrimarySourceError("primary_snapshot_cache_invalid")
    absolute = os.path.abspath(path)
    if _has_symlink_component(absolute):
        raise PrimarySourceError("primary_snapshot_cache_invalid")
    parent = os.path.dirname(absolute)
    for directory in (parent, absolute):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        except OSError:
            raise PrimarySourceError("primary_snapshot_cache_invalid") from None
        try:
            info = os.stat(directory, follow_symlinks=False)
        except OSError:
            raise PrimarySourceError("primary_snapshot_cache_invalid") from None
        if (
            not stat.S_ISDIR(info.st_mode)
            or stat.S_IMODE(info.st_mode) & 0o077
            or os.path.islink(directory)
        ):
            raise PrimarySourceError("primary_snapshot_cache_invalid")
    return absolute


def _clean_primary_cache(path: str) -> None:
    try:
        entries = list(os.scandir(path))
    except OSError:
        raise PrimarySourceError("primary_snapshot_cache_invalid") from None
    for entry in entries:
        if not re.fullmatch(r"[0-9a-f]{32}", entry.name) or not entry.is_dir(
            follow_symlinks=False
        ):
            raise PrimarySourceError("primary_snapshot_cache_invalid")
        try:
            shutil.rmtree(entry.path)
        except OSError:
            raise PrimarySourceError("primary_snapshot_cleanup_failed") from None


def _backup_sqlite_readonly(source: str, destination: str) -> str:
    """Back up one stable SQLite view from a read-only, non-immutable connection."""
    if (
        not isinstance(source, str)
        or not os.path.isabs(source)
        or os.path.realpath(source) != source
        or _has_symlink_component(source)
        or os.path.islink(source)
        or not os.path.isfile(source)
    ):
        raise PrimarySourceError("source_missing")
    try:
        source_stat = os.stat(source, follow_symlinks=False)
        if not stat.S_ISREG(source_stat.st_mode):
            raise PrimarySourceError("source_missing")
        with open(source, "rb") as stream:
            header = stream.read(20)
        if len(header) != 20 or header[:16] != b"SQLite format 3\x00":
            raise PrimarySourceError("sqlite_header_invalid")
        # A WAL source from the OCI writer is read through its WAL by the
        # backup API without blocking the writer; its -wal/-shm files are the writer's. A rollback-journal source
        # must have no sidecar, since a hot journal cannot be recovered by a read-only connection.
        wal = header[18:20] == b"\x02\x02"
        if not wal and header[18:20] != b"\x01\x01":
            raise PrimarySourceError("sqlite_header_invalid")
        if not wal:
            _require_no_sqlite_sidecars(source)
        available = shutil.disk_usage(os.path.dirname(destination)).free
        if available < 2 * source_stat.st_size:
            raise PrimarySourceError("primary_snapshot_space_insufficient")

        uri = Path(source).as_uri() + "?mode=ro"
        source_connection = sqlite3.connect(
            uri, uri=True, isolation_level=None, timeout=1.0
        )
        source_connection.row_factory = sqlite3.Row
        destination_connection: sqlite3.Connection | None = None
        try:
            source_connection.execute("PRAGMA query_only=ON")
            mode = source_connection.execute("PRAGMA journal_mode").fetchone()[0]
            if (str(mode).casefold() == "wal") != wal:
                raise PrimarySourceError("sqlite_header_invalid")
            if not wal:
                _require_no_sqlite_sidecars(source)
            _validate_message_schema(source_connection, _REPLICA_COLUMNS)
            current_stat = os.stat(source, follow_symlinks=False)
            if (current_stat.st_dev, current_stat.st_ino) != (
                source_stat.st_dev,
                source_stat.st_ino,
            ):
                raise PrimarySourceError("sqlite_read_failed")

            destination_connection = sqlite3.connect(
                destination, isolation_level=None, timeout=1.0
            )
            destination_connection.execute("PRAGMA journal_mode=DELETE")
            deadline = time.monotonic() + 30.0

            def check_deadline(_status: int, _remaining: int, _total: int) -> None:
                if time.monotonic() > deadline:
                    raise TimeoutError

            source_connection.backup(
                destination_connection,
                pages=256,
                progress=check_deadline,
                sleep=0.01,
            )
            destination_connection.commit()
            # the copy inherits the source header; the disposable copy is always a rollback-journal file
            destination_connection.execute("PRAGMA journal_mode=DELETE")
            if not wal:
                _require_no_sqlite_sidecars(source)
        finally:
            if destination_connection is not None:
                destination_connection.close()
            source_connection.close()

        os.chmod(destination, 0o600)
        _require_no_sqlite_sidecars(destination)
        with _readonly_messages(destination, _REPLICA_COLUMNS) as (copy_connection, _copy_hash):
            for row in copy_connection.execute("SELECT chat_id,msg_id FROM messages"):
                chat_id, message_id = row["chat_id"], row["msg_id"]
                if (
                    not isinstance(chat_id, str)
                    or not _TG_CHAT_ID.fullmatch(chat_id)
                    or str(int(chat_id)) != chat_id
                    or isinstance(message_id, bool)
                    or not isinstance(message_id, int)
                    or message_id <= 0
                ):
                    raise PrimarySourceError("record_identity_invalid")
            copied_hash = _sqlite_file_sha256(destination)
        return copied_hash
    except PrimarySourceError:
        raise
    except TimeoutError:
        raise PrimarySourceError("sqlite_read_failed") from None
    except (OSError, sqlite3.Error, ValueError, TypeError):
        raise PrimarySourceError("sqlite_read_failed") from None


@contextmanager
def snapshot_telegram_sources(
    binding: Mapping[str, Any],
    *,
    admissions: Mapping[str, Any],
    cache_root: str,
    requested_ids: tuple[str, ...] | list[str] = (),
    topic: str | None = None,
) -> Iterator[TelegramSnapshot]:
    """Yield a disposable replica backup and complete explicit membership map."""
    expected = {"replica_db", "duksua_db", "duksua_chat_id", "admissions_file"}
    if not isinstance(binding, Mapping) or set(binding) != expected:
        raise PrimarySourceError("telegram_binding_invalid")
    replica_db = binding["replica_db"]
    if (
        not isinstance(replica_db, str)
        or not os.path.isabs(replica_db)
        or os.path.realpath(replica_db) != replica_db
        or _has_symlink_component(replica_db)
    ):
        raise PrimarySourceError("source_path_invalid")
    if binding["duksua_db"] is not None:
        raise PrimarySourceError("telegram_binding_invalid")
    admissions_file = binding["admissions_file"]
    if (
        not isinstance(admissions_file, str)
        or not os.path.isabs(admissions_file)
        or os.path.realpath(admissions_file) != admissions_file
        or _has_symlink_component(admissions_file)
    ):
        raise PrimarySourceError("telegram_admissions_path_invalid")
    chat_id = binding["duksua_chat_id"]
    if (
        not isinstance(chat_id, str)
        or not _TG_CHAT_ID.fullmatch(chat_id)
        or str(int(chat_id)) != chat_id
    ):
        raise PrimarySourceError("duksua_chat_id_invalid")
    admissions_map = _valid_admissions(admissions)
    if (
        not isinstance(requested_ids, (tuple, list))
        or any(
            not isinstance(document_id, str)
            or not _valid_telegram_document_id(document_id)
            for document_id in requested_ids
        )
        or len(set(requested_ids)) != len(requested_ids)
        or (topic is not None and (not isinstance(topic, str) or topic not in TOPICS))
        or (requested_ids and topic is None)
    ):
        raise PrimarySourceError("primary_ids_invalid")

    cache = _private_cache_root(cache_root)
    _clean_primary_cache(cache)
    operation_dir = os.path.join(cache, uuid.uuid4().hex)
    created = False
    try:
        os.mkdir(operation_dir, 0o700)
        created = True
        copy_path = os.path.join(operation_dir, "replica.db")
        replica_hash = _backup_sqlite_readonly(replica_db, copy_path)
        by_document_id: dict[str, list[str]] = {}
        with _readonly_messages(copy_path, _REPLICA_COLUMNS) as (
            copy_connection,
            checked_copy_hash,
        ):
            if checked_copy_hash != replica_hash:
                raise PrimarySourceError("sqlite_read_failed")
            observed_ids: set[str] = set()
            for row in copy_connection.execute("SELECT chat_id,msg_id FROM messages"):
                chat_id_value, message_id = row["chat_id"], row["msg_id"]
                if (
                    not isinstance(chat_id_value, str)
                    or not _TG_CHAT_ID.fullmatch(chat_id_value)
                    or str(int(chat_id_value)) != chat_id_value
                    or isinstance(message_id, bool)
                    or not isinstance(message_id, int)
                    or message_id <= 0
                ):
                    raise PrimarySourceError("record_identity_invalid")
                document_id = f"telegram/{chat_id_value}/{message_id}"
                observed_ids.add(document_id)
                topics = set(admissions_map.get(document_id, ()))
                if document_id in requested_ids:
                    topics.add(topic)
                by_document_id[document_id] = sorted(topics)
        if not set(requested_ids) <= observed_ids:
            raise PrimarySourceError("primary_id_not_bound")

        membership_snapshot = {
            "replica_db_sha256": replica_hash,
            "duksua_db_sha256": None,
            "by_document_id": by_document_id,
        }
        membership_bytes = _canonical_json_bytes(membership_snapshot)
        membership_path = os.path.join(operation_dir, "membership.json")
        descriptor = os.open(
            membership_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(membership_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        admissions_sha256 = _canonical_sha256(
            {"schema": "knowledge/1", "by_document_id": admissions_map}
        )
        membership_snapshot_sha256 = _canonical_sha256(
            {
                "container": replica_db,
                "replica_db_sha256": replica_hash,
                "admissions_sha256": admissions_sha256,
                "membership_json_sha256": hashlib.sha256(membership_bytes).hexdigest(),
            }
        )
        adapter_binding = {
            "replica_db": copy_path,
            "duksua_db": None,
            "duksua_chat_id": binding["duksua_chat_id"],
            "membership_snapshot": membership_snapshot,
        }
        yield TelegramSnapshot(
            sources={"telegram": adapter_binding, "x": None},
            membership_snapshot_sha256=membership_snapshot_sha256,
            by_document_id=by_document_id,
        )
    except PrimarySourceError:
        raise
    except OSError:
        raise PrimarySourceError("primary_snapshot_cache_invalid") from None
    finally:
        if created and os.path.lexists(operation_dir):
            try:
                if os.path.islink(operation_dir):
                    raise OSError
                shutil.rmtree(operation_dir)
            except OSError:
                raise PrimarySourceError("primary_snapshot_cleanup_failed") from None


def _telegram_events(binding: Any, observed_at: str) -> Iterator[dict[str, Any]]:
    record_count = 0
    observation_count = 0
    membership_count = 0
    text_count = 0
    media_count = 0
    empty_count = 0
    unclassified_count = 0
    snapshot_sha256: str | None = None
    try:
        config = _validate_telegram_binding(binding)
        membership_map: dict[str, tuple[str, ...]] = config["memberships"]
        expected_ids = config["expected_hashes"]
        active_paths = {
            "replica_db": config["replica_db"],
            "duksua_db": config["duksua_db"],
        }
        primary_hashes: dict[str, str] = {}
        contents: dict[str, str] = {}
        content_status: dict[str, str] = {}
        identities: set[str] = set()
        conflicts = False

        for container in ("replica_db", "duksua_db"):
            path = active_paths[container]
            if path is None:
                continue
            columns = _REPLICA_COLUMNS if container == "replica_db" else _DUKSUA_COLUMNS
            with _readonly_messages(path, columns) as (connection, source_hash):
                if source_hash != expected_ids[container]:
                    raise PrimarySourceError("membership_snapshot_stale")
                contents[container] = source_hash
                query = _REPLICA_SELECT if container == "replica_db" else _DUKSUA_SELECT
                for row in connection.execute(f"SELECT {query} FROM messages ORDER BY 1,2" if container == "replica_db" else f"SELECT {query} FROM messages ORDER BY id"):
                    if container == "replica_db":
                        document_id, record, payload = _normalize_replica_row(row)
                    else:
                        document_id, record, payload = _normalize_duksua_row(
                            row, config["duksua_chat_id"]
                        )
                    digest = normalized_primary_sha256(record)
                    prior = primary_hashes.get(document_id)
                    if prior is not None and prior != digest:
                        conflicts = True
                    else:
                        primary_hashes[document_id] = digest
                    identities.add(document_id)
                    content = record["content_coverage"]
                    previous_content = content_status.setdefault(document_id, content)
                    if previous_content != content:
                        conflicts = True
                    record_count = len(identities)
                    observation_count += 1
                    if content == "text":
                        text_count += 1
                    elif content == "media-only":
                        media_count += 1
                    elif content == "empty-text":
                        empty_count += 1
                    else:
                        unclassified_count += 1
                    if membership_map.get(document_id):
                        yield {
                            "kind": "observation",
                            "source": "telegram",
                            "container": container,
                            "document_id": document_id,
                            "record": record,
                            "source_payload": payload,
                            "normalized_sha256": digest,
                            "source_ref": _source_ref(
                                document_id, record["section_sha256"], record["urls"],
                                record["published_at"], observed_at
                            ),
                        }

        snapshot_sha256 = _canonical_sha256(contents)
        if set(membership_map) != identities:
            if set(membership_map) - identities:
                raise PrimarySourceError("membership_evidence_unmatched")
            raise PrimarySourceError("membership_evidence_incomplete")
        if conflicts:
            raise PrimarySourceError("incompatible_native_observations")

        for document_id in sorted(membership_map):
            for topic in membership_map[document_id]:
                yield {
                    "kind": "membership",
                    "source": "telegram",
                    "document_id": document_id,
                    "topic": topic,
                }
                membership_count += 1
        yield _coverage(
            "telegram", "ok", "source_read",
            records=record_count,
            observations=observation_count,
            memberships=membership_count,
            text_records=text_count,
            media_only_records=media_count,
            empty_text_records=empty_count,
            unclassified_empty_records=unclassified_count,
            snapshot_sha256=snapshot_sha256,
        )
    except PrimarySourceError as exc:
        yield _coverage(
            "telegram", "failed", exc.code,
            records=record_count,
            observations=observation_count,
            memberships=membership_count,
            text_records=text_count,
            media_only_records=media_count,
            empty_text_records=empty_count,
            unclassified_empty_records=unclassified_count,
            snapshot_sha256=snapshot_sha256,
        )
    except Exception:
        yield _coverage(
            "telegram", "failed", "source_read_failed",
            records=record_count,
            observations=observation_count,
            memberships=membership_count,
            text_records=text_count,
            media_only_records=media_count,
            empty_text_records=empty_count,
            unclassified_empty_records=unclassified_count,
            snapshot_sha256=snapshot_sha256,
        )


def _normalize_replica_row(row: sqlite3.Row) -> tuple[str, dict[str, Any], dict[str, Any]]:
    chat_id = row["chat_id"]
    msg_id = row["msg_id"]
    if not isinstance(chat_id, str) or not _TG_CHAT_ID.fullmatch(chat_id) or str(int(chat_id)) != chat_id:
        raise PrimarySourceError("record_identity_invalid")
    if isinstance(msg_id, bool) or not isinstance(msg_id, int) or msg_id <= 0:
        raise PrimarySourceError("record_identity_invalid")
    text = _validate_text_or_none(row["text"], "record_text_invalid")
    published_at = _epoch_to_iso(row["date"])
    edited_at = _epoch_to_iso(row["edit_date"])
    username = _validate_text_or_none(row["username"], "record_metadata_invalid")
    title = _validate_text_or_none(row["title"], "record_metadata_invalid")
    chat_type = _validate_text_or_none(row["chat_type"], "record_metadata_invalid")
    sender_id = _validate_text_or_none(row["sender_id"], "record_author_invalid")
    if sender_id is not None and not _TG_CHAT_ID.fullmatch(sender_id):
        raise PrimarySourceError("record_author_invalid")
    media_type = _validate_text_or_none(row["media_type"], "record_metadata_invalid")
    grouped_id = _validate_text_or_none(row["grouped_id"], "record_metadata_invalid")
    reply_to = _validate_int_or_none(row["reply_to"], "record_metadata_invalid", minimum=0)
    views = _validate_int_or_none(row["views"], "record_metadata_invalid", minimum=0)
    forwards = _validate_int_or_none(row["forwards"], "record_metadata_invalid", minimum=0)
    _validate_int_or_none(row["first_seen"], "record_metadata_invalid", minimum=0)
    _validate_int_or_none(row["updated"], "record_metadata_invalid", minimum=0)
    core = _validate_int_or_none(row["is_core"], "record_metadata_invalid", minimum=0)
    if core not in (0, 1):
        raise PrimarySourceError("record_metadata_invalid")
    links = _json_column(row["links"], list, "record_links_invalid") or []
    if any(not isinstance(link, str) for link in links):
        raise PrimarySourceError("record_links_invalid")
    _json_column(row["reactions"], dict, "record_metadata_invalid")   # validated, not part of the record
    forwarded_from = _json_column(row["fwd_from"], dict, "record_metadata_invalid")
    document_id = f"telegram/{chat_id}/{msg_id}"
    canonical_url = _telegram_url(chat_id, username, msg_id)
    urls = _unique_strings(([canonical_url] if canonical_url else []) + links)
    category = _content_coverage(text, bool(media_type))
    record = {
        "platform": "telegram",
        "platform_id": {"chat_id": chat_id, "message_id": msg_id},
        "author_id": sender_id,
        "author_name": None,
        "published_at": published_at,
        "text": text,
        "section_sha256": _text_sha256(text),
        "canonical_url": canonical_url,
        "urls": urls,
        "content_coverage": category,
        "metadata": {
            "edited_at": edited_at,
            "media_type": media_type,
            "reply_to_message_id": reply_to,
            "grouped_id": grouped_id,
            "forwarded_from": forwarded_from,
        },
    }
    payload = {
        "chat_id": chat_id,
        "msg_id": msg_id,
        "username": username,
        "title": title,
        "chat_type": chat_type,
        "date": row["date"],
        "edit_date": row["edit_date"],
        "text": text,
        "views": views,
        "forwards": forwards,
        "reactions": row["reactions"],
        "fwd_from": row["fwd_from"],
        "links": row["links"],
        "sender_id": sender_id,
        "reply_to": reply_to,
        "media_type": media_type,
        "grouped_id": grouped_id,
    }
    return document_id, record, payload


def _normalize_duksua_row(
    row: sqlite3.Row,
    chat_id: str,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    msg_id = row["id"]
    if isinstance(msg_id, bool) or not isinstance(msg_id, int) or msg_id <= 0:
        raise PrimarySourceError("record_identity_invalid")
    text = _validate_text_or_none(row["text"], "record_text_invalid")
    published_at = _epoch_to_iso(row["date"])
    sender_name = _validate_text_or_none(row["sender_name"], "record_author_invalid")
    forwarded_name = _validate_text_or_none(row["fwd_from_name"], "record_metadata_invalid")
    forward_link = _validate_text_or_none(row["fwd_link"], "record_metadata_invalid")
    links = _json_column(row["links"], list, "record_links_invalid") or []
    if any(not isinstance(link, str) for link in links):
        raise PrimarySourceError("record_links_invalid")
    if forward_link:
        links.append(forward_link)
    canonical_url = _telegram_url(chat_id, None, msg_id)
    urls = _unique_strings(([canonical_url] if canonical_url else []) + links)
    category = _content_coverage(text, None)
    document_id = f"telegram/{chat_id}/{msg_id}"
    record = {
        "platform": "telegram",
        "platform_id": {"chat_id": chat_id, "message_id": msg_id},
        "author_id": None,
        "author_name": sender_name,
        "published_at": published_at,
        "text": text,
        "section_sha256": _text_sha256(text),
        "canonical_url": canonical_url,
        "urls": urls,
        "content_coverage": category,
        "metadata": {
            "edited_at": None,
            "media_type": None,
            "reply_to_message_id": None,
            "grouped_id": None,
            "forwarded_from": {"name": forwarded_name, "url": forward_link}
            if forwarded_name is not None or forward_link is not None else None,
        },
    }
    payload = {
        "id": msg_id,
        "date": row["date"],
        "sender_name": sender_name,
        "text": text,
        "fwd_from_name": forwarded_name,
        "fwd_link": forward_link,
        "links": row["links"],
    }
    return document_id, record, payload


def _telegram_url(chat_id: str, username: str | None, msg_id: int) -> str | None:
    if username:
        if not re.fullmatch(r"[A-Za-z0-9_]+", username):
            raise PrimarySourceError("record_metadata_invalid")
        return f"https://t.me/{username}/{msg_id}"
    if chat_id.startswith("-100") and len(chat_id) > 4:
        return f"https://t.me/c/{chat_id[4:]}/{msg_id}"
    return None


def _canonical_sha256(value: Any) -> str:
    try:
        encoded = json.dumps(
            value, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise PrimarySourceError("source_fingerprint_failed") from None
    return hashlib.sha256(encoded).hexdigest()


def _x_events(topic: str, directory: str, observed_at: str) -> Iterator[dict[str, Any]]:
    records: dict[str, str] = {}
    identities: set[str] = set()
    conflict = False
    observation_count = 0
    text_count = 0
    media_count = 0
    empty_count = 0
    unclassified_count = 0
    snapshot_sha256: str | None = None
    try:
        containers = _scan_x_containers(directory)
        if not containers:
            raise PrimarySourceError("no_primary_response_files")
        manifest: list[dict[str, str]] = []
        for relative, kind, path in containers:
            try:
                raw = Path(path).read_bytes()
            except OSError:
                raise PrimarySourceError("source_read_failed") from None
            container_sha256 = hashlib.sha256(raw).hexdigest()
            manifest.append({"path": relative, "sha256": container_sha256})
            if kind == "json":
                response = _strict_json_bytes(raw)
            else:
                response = _strict_raw_response_text(raw)
            posts, users = _unpack_x_response(response)
            container_ids: set[str] = set()
            for post in posts:
                document_id, record, payload = _normalize_x_post(post, users)
                if document_id in container_ids:
                    raise PrimarySourceError("duplicate_native_record")
                container_ids.add(document_id)
                digest = normalized_primary_sha256(record)
                prior = records.get(document_id)
                if prior is not None and prior != digest:
                    conflict = True
                else:
                    records[document_id] = digest
                identities.add(document_id)
                category = record["content_coverage"]
                if category == "text":
                    text_count += 1
                elif category == "media-only":
                    media_count += 1
                elif category == "empty-text":
                    empty_count += 1
                else:
                    unclassified_count += 1
                observation_count += 1
                yield {
                    "kind": "observation",
                    "source": "x",
                    "topic_binding": topic,
                    "container": relative,
                    "document_id": document_id,
                    "record": record,
                    "source_payload": payload,
                    "normalized_sha256": digest,
                    "source_ref": _source_ref(
                        document_id, record["section_sha256"], record["urls"],
                        record["published_at"], observed_at
                    ),
                }

        current_containers = _scan_x_containers(directory)
        if [(item[0], item[1]) for item in current_containers] != [
            (item[0], item[1]) for item in containers
        ]:
            raise PrimarySourceError("source_changed_during_read")
        for (relative, _kind, path), item in zip(containers, manifest):
            try:
                current_hash = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            except OSError:
                raise PrimarySourceError("source_changed_during_read") from None
            if current_hash != item["sha256"] or relative != item["path"]:
                raise PrimarySourceError("source_changed_during_read")
        snapshot_sha256 = _canonical_sha256(manifest)
        if conflict:
            raise PrimarySourceError("incompatible_native_observations")
        for document_id in sorted(identities):
            yield {
                "kind": "membership",
                "source": "x",
                "document_id": document_id,
                "topic": topic,
            }
        yield _coverage(
            "x", "ok", "source_read", topic=topic,
            records=len(identities),
            observations=observation_count,
            memberships=len(identities),
            text_records=text_count,
            media_only_records=media_count,
            empty_text_records=empty_count,
            unclassified_empty_records=unclassified_count,
            snapshot_sha256=snapshot_sha256,
        )
    except PrimarySourceError as exc:
        yield _coverage(
            "x", "failed", exc.code, topic=topic,
            records=len(identities),
            observations=observation_count,
            text_records=text_count,
            media_only_records=media_count,
            empty_text_records=empty_count,
            unclassified_empty_records=unclassified_count,
            snapshot_sha256=snapshot_sha256,
        )
    except Exception:
        yield _coverage(
            "x", "failed", "source_read_failed", topic=topic,
            records=len(identities),
            observations=observation_count,
            text_records=text_count,
            media_only_records=media_count,
            empty_text_records=empty_count,
            unclassified_empty_records=unclassified_count,
            snapshot_sha256=snapshot_sha256,
        )


def _scan_x_containers(directory: str) -> list[tuple[str, str, str]]:
    if os.path.islink(directory) or not os.path.isdir(directory):
        raise PrimarySourceError("source_missing")
    found: list[tuple[str, str, str]] = []
    def walk_error(_error: OSError) -> None:
        raise PrimarySourceError("source_read_failed")

    for root, dirs, files in os.walk(directory, topdown=True, onerror=walk_error, followlinks=False):
        dirs.sort()
        files.sort()
        if any(os.path.islink(os.path.join(root, child)) for child in dirs):
            raise PrimarySourceError("unsafe_source_symlink")
        for name in files:
            absolute = os.path.join(root, name)
            if name.startswith("r") and name.endswith(".json") and name[1:-5].isdigit():
                if os.path.islink(absolute) or not os.path.isfile(absolute):
                    raise PrimarySourceError("unsafe_source_symlink")
                found.append((Path(absolute).relative_to(directory).as_posix(), "json", absolute))
            elif name.startswith("q") and name.endswith(".txt") and os.path.basename(root) == "foryou":
                if not name[1:-4].isdigit():
                    raise PrimarySourceError("unknown_primary_container")
                if os.path.islink(absolute) or not os.path.isfile(absolute):
                    raise PrimarySourceError("unsafe_source_symlink")
                found.append((Path(absolute).relative_to(directory).as_posix(), "raw_text", absolute))
    found.sort(key=lambda item: item[0])
    return found


def _strict_json_bytes(raw: bytes) -> Any:
    try:
        text = raw.decode("utf-8")
        return json.loads(text, object_pairs_hook=_unique_object_pairs, parse_constant=_reject_json_constant)
    except (UnicodeError, ValueError, TypeError):
        raise PrimarySourceError("invalid_primary_json") from None


def _strict_raw_response_text(raw: bytes) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise PrimarySourceError("invalid_primary_text") from None
    start = text.find("{")
    if start < 0:
        raise PrimarySourceError("invalid_primary_text")
    try:
        response, end = json.JSONDecoder(
            object_pairs_hook=_unique_object_pairs,
            parse_constant=_reject_json_constant,
        ).raw_decode(text[start:])
    except (ValueError, TypeError):
        raise PrimarySourceError("invalid_primary_text") from None
    trailer = text[start + end:].strip()
    if trailer and any(not line.strip().startswith("X reads left") for line in trailer.splitlines() if line.strip()):
        raise PrimarySourceError("invalid_primary_text")
    return response


def _unpack_x_response(response: Any) -> tuple[list[Any], dict[str, str | None]]:
    if not isinstance(response, dict):
        raise PrimarySourceError("unknown_x_response_format")
    data = response.get("result", response)
    if not isinstance(data, dict) or "data" not in data or not isinstance(data["data"], list):
        raise PrimarySourceError("unknown_x_response_format")
    includes = data.get("includes", {})
    if not isinstance(includes, dict):
        raise PrimarySourceError("x_includes_invalid")
    users_raw = includes.get("users", [])
    if not isinstance(users_raw, list):
        raise PrimarySourceError("x_includes_invalid")
    users: dict[str, str | None] = {}
    for user in users_raw:
        if not isinstance(user, dict):
            raise PrimarySourceError("x_includes_invalid")
        user_id = user.get("id")
        username = user.get("username")
        if not isinstance(user_id, str) or not _X_ID.fullmatch(user_id):
            raise PrimarySourceError("x_includes_invalid")
        if username is not None and (not isinstance(username, str) or not username):
            raise PrimarySourceError("x_includes_invalid")
        if user_id in users:
            raise PrimarySourceError("x_includes_invalid")
        users[user_id] = username
    for post in data["data"]:
        if not isinstance(post, dict):
            raise PrimarySourceError("x_post_invalid")
    return data["data"], users


def _normalize_x_post(post: Any, users: Mapping[str, str | None]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    post_id = post.get("id")
    author_id = post.get("author_id")
    text = post.get("text")
    created_at = post.get("created_at")
    if not isinstance(post_id, str) or not _X_ID.fullmatch(post_id):
        raise PrimarySourceError("x_post_identity_invalid")
    if not isinstance(author_id, str) or not _X_ID.fullmatch(author_id):
        raise PrimarySourceError("x_post_author_invalid")
    if not isinstance(text, str):
        raise PrimarySourceError("x_post_text_invalid")
    published_at = _normalize_rfc3339(created_at, "x_post_timestamp_invalid")
    author_name = users.get(author_id)
    canonical_url = f"https://x.com/i/status/{post_id}"
    entities = post.get("entities", {})
    if entities is not None and not isinstance(entities, dict):
        raise PrimarySourceError("x_post_metadata_invalid")
    entities = entities or {}
    raw_urls = entities.get("urls", [])
    if not isinstance(raw_urls, list):
        raise PrimarySourceError("x_post_metadata_invalid")
    urls: list[str] = []
    for item in raw_urls:
        if not isinstance(item, dict):
            raise PrimarySourceError("x_post_metadata_invalid")
        value = item.get("expanded_url") or item.get("url")
        if value is not None and not isinstance(value, str):
            raise PrimarySourceError("x_post_metadata_invalid")
        if value:
            urls.append(value)
    has_attachments = "attachments" in post
    attachments = post.get("attachments", {})
    if attachments is not None and not isinstance(attachments, dict):
        raise PrimarySourceError("x_post_metadata_invalid")
    attachments = attachments or {}
    media_keys = attachments.get("media_keys", [])
    if not isinstance(media_keys, list) or any(not isinstance(key, str) for key in media_keys):
        raise PrimarySourceError("x_post_metadata_invalid")
    metadata = {key: value for key, value in post.items() if key not in {
        "id", "author_id", "created_at", "text", "public_metrics"
    }}
    record_urls = _unique_strings([canonical_url] + urls)
    record = {
        "platform": "x",
        "platform_id": post_id,
        "author_id": author_id,
        "author_name": author_name,
        "published_at": published_at,
        "text": text,
        "section_sha256": _text_sha256(text),
        "canonical_url": canonical_url,
        "urls": record_urls,
        "content_coverage": _content_coverage(
            text, bool(media_keys) if has_attachments else None
        ),
        "metadata": metadata,
    }
    return f"x/{post_id}", record, post
