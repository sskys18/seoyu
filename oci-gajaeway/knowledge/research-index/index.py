"""Guarded incremental knowledge index and immutable source snapshots.

The caller injects the canonical Core and native producer modules. This module
never opens a vault, source database, or source archive for writing.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import sys
import threading
import unicodedata
from typing import Any

INDEX_SCHEMA = "knowledge-index/1"
TOPICS = frozenset({"crypto", "ai"})
TELEGRAM_TOPICS = TOPICS | {"general"}
NATIVE_SCOPES = {"telegram": "telegram", "x": "x"}
_LEGACY_TABLES = frozenset({"docs", "uidmap", "files", "tg_state"})
_INDEX_TABLES = frozenset(
    {
        "documents",
        "chunks",
        "aliases",
        "urls",
        "links",
        "memberships",
        "lineage",
        "native_revisions",
        "source_snapshots",
        "coverage",
        "metadata",
        "chunks_fts",
    }
)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_X_ID = re.compile(r"x/[0-9]+\Z")
_TG_ID = re.compile(r"telegram/-?[0-9]+/[1-9][0-9]*\Z")
_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})\Z"
)


class IndexFailure(RuntimeError):
    """A safe, non-sensitive index contract or source failure."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError, UnicodeError):
        raise IndexFailure("value_not_canonical_json") from None


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _safe_json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise IndexFailure("metadata_key_invalid")
        return {key: _safe_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_json_value(item) for item in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise IndexFailure("metadata_value_invalid")


def _timestamp(value: Any) -> str:
    if not isinstance(value, str) or not _RFC3339.fullmatch(value):
        raise IndexFailure("observed_at_invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("missing timezone")
        return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, ValueError):
        raise IndexFailure("observed_at_invalid") from None


def _module_sha256(module: Any) -> str:
    path = getattr(module, "__file__", None)
    if not isinstance(path, str) or not os.path.isabs(path):
        raise IndexFailure("module_identity_unpinned")
    try:
        with open(path, "rb") as stream:
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
            return digest.hexdigest()
    except OSError:
        raise IndexFailure("module_source_unavailable") from None


def _policy_sha256(core: Any, primary: Any) -> str:
    try:
        implementation = _sha256_bytes(Path(__file__).read_bytes())
    except OSError:
        raise IndexFailure("module_source_unavailable") from None
    sources = {
        "core": _module_sha256(core),
        "primary": _module_sha256(primary),
        "index": implementation,
    }
    return _sha256_bytes(_canonical_json(sources).encode("utf-8"))


def _require_core(core: Any) -> None:
    required = (
        "require_lease",
        "inventory",
        "inventory_stable",
        "eligibility",
        "parse_note",
        "sections",
        "make_source_ref",
        "resolve_source_ref",
        "input_digest",
        "normalize_alias",
        "_alias_identity_owners",
        "_valid_source_ref",
        "_yaml_tree",
        "_date_string",
        "_urls",
        "_safe_path",
        "_reject_symlink_path",
        "capture_source_refs",
        "content_eligibility",
        "markdown_admission",
        "project_metadata",
        "source_ref_admitted",
    )
    if getattr(core, "SCHEMA", None) != "knowledge/1" or any(
        not callable(getattr(core, name, None)) for name in required
    ):
        raise IndexFailure("core_contract_incomplete")


def _require_lease(
    core: Any, lease: Any, writer: str | None = None
) -> tuple[str, dict[str, Any]]:
    if lease is None:
        raise IndexFailure("active_writer_lease_required")
    root = getattr(lease, "vault", None)
    if not isinstance(root, str) or not os.path.isabs(root):
        raise IndexFailure("lease_invalid")
    actual_writer = getattr(lease, "writer", None)
    if not isinstance(actual_writer, str) or (
        writer is not None and actual_writer != writer
    ):
        raise IndexFailure("lease_writer_invalid")
    try:
        core.require_lease(lease, root, actual_writer)
    except Exception:
        raise IndexFailure("active_writer_lease_required") from None
    encoded_sources = getattr(lease, "sources_json", None)
    if not isinstance(encoded_sources, str):
        raise IndexFailure("lease_sources_invalid")
    try:
        sources = json.loads(
            encoded_sources,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
    except (ValueError, TypeError, UnicodeError):
        raise IndexFailure("lease_sources_invalid") from None
    if sources is not None and (
        not isinstance(sources, dict) or set(sources) - {"telegram", "x"}
    ):
        raise IndexFailure("lease_sources_invalid")
    return os.path.realpath(root), sources


def _require_database(connection: sqlite3.Connection, lease: Any) -> None:
    if not isinstance(connection, sqlite3.Connection) or connection.in_transaction:
        raise IndexFailure("index_connection_invalid")
    databases = connection.execute("PRAGMA database_list").fetchall()
    expected = getattr(lease, "db", None)
    if (
        not isinstance(expected, str)
        or len(databases) != 1
        or databases[0][1] != "main"
        or not databases[0][2]
        or os.path.realpath(databases[0][2]) != expected
    ):
        raise IndexFailure("database_binding_mismatch")


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> Any:
    raise ValueError("invalid JSON constant")


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
        )
    }


def _create_schema(
    connection: sqlite3.Connection, *, release: str, policy_sha256: str
) -> None:
    names = _table_names(connection)
    if names & _LEGACY_TABLES:
        raise IndexFailure("legacy_index_schema_unsupported")
    existing = names & _INDEX_TABLES
    if existing and existing != _INDEX_TABLES:
        raise IndexFailure("index_schema_incomplete")
    if not existing:
        try:
            statements = (
                "CREATE TABLE documents("
                "document_id TEXT PRIMARY KEY,path TEXT UNIQUE,"
                "kind TEXT NOT NULL CHECK(kind IN ('vault','telegram','x')),"
                "semantic_type TEXT,title TEXT,date TEXT,aliases_json TEXT NOT NULL,"
                "metadata_json TEXT NOT NULL,file_sha256 TEXT,policy_sha256 TEXT NOT NULL,"
                "current_native_sha256 TEXT)",
                "CREATE TABLE chunks("
                "id INTEGER PRIMARY KEY,document_id TEXT NOT NULL,locator_json TEXT NOT NULL,"
                "role TEXT NOT NULL,text TEXT NOT NULL,section_sha256 TEXT NOT NULL,source_ref_json TEXT,"
                "title TEXT,aliases TEXT NOT NULL,heading TEXT NOT NULL,"
                "UNIQUE(document_id,locator_json))",
                "CREATE INDEX chunks_document ON chunks(document_id)",
                "CREATE TABLE aliases("
                "document_id TEXT NOT NULL,alias TEXT NOT NULL,normalized TEXT NOT NULL,kind TEXT NOT NULL)",
                "CREATE INDEX aliases_normalized ON aliases(normalized)",
                "CREATE TABLE urls("
                "document_id TEXT NOT NULL,url TEXT NOT NULL,UNIQUE(document_id,url))",
                "CREATE INDEX urls_lookup ON urls(url)",
                "CREATE TABLE links("
                "id INTEGER PRIMARY KEY,source_document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,"
                "source_locator_json TEXT NOT NULL,target_document_id TEXT,destination TEXT NOT NULL,"
                "anchor TEXT,kind TEXT NOT NULL CHECK(kind IN ('link','embed')))",
                "CREATE UNIQUE INDEX links_edge_unique ON links("
                "source_document_id,source_locator_json,coalesce(target_document_id,''),destination,coalesce(anchor,''),kind)",
                "CREATE INDEX links_target ON links(target_document_id)",
                "CREATE TABLE memberships("
                "document_id TEXT NOT NULL,topic TEXT NOT NULL CHECK(topic IN ('crypto','ai')),"
                "UNIQUE(document_id,topic))",
                "CREATE TABLE lineage("
                "document_id TEXT NOT NULL,source_document_id TEXT NOT NULL,"
                "UNIQUE(document_id,source_document_id))",
                "CREATE TABLE native_revisions("
                "document_id TEXT NOT NULL,normalized_sha256 TEXT NOT NULL,record_json TEXT NOT NULL,"
                "PRIMARY KEY(document_id,normalized_sha256,record_json))",
                "CREATE TABLE source_snapshots("
                "input_digest TEXT PRIMARY KEY,payload_json TEXT NOT NULL)",
                "CREATE TABLE coverage("
                "scope TEXT NOT NULL,key TEXT NOT NULL,status TEXT NOT NULL,reason TEXT,details_json TEXT NOT NULL,"
                "PRIMARY KEY(scope,key))",
                "CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)",
                "CREATE VIRTUAL TABLE chunks_fts USING fts5("
                "text,title,aliases,heading,content='chunks',content_rowid='id',tokenize='trigram')",
                "CREATE TRIGGER chunks_fts_insert AFTER INSERT ON chunks BEGIN "
                "INSERT INTO chunks_fts(rowid,text,title,aliases,heading) "
                "VALUES(new.id,new.text,new.title,new.aliases,new.heading); END",
                "CREATE TRIGGER chunks_fts_delete AFTER DELETE ON chunks BEGIN "
                "INSERT INTO chunks_fts(chunks_fts,rowid,text,title,aliases,heading) "
                "VALUES('delete',old.id,old.text,old.title,old.aliases,old.heading); END",
                "CREATE TRIGGER chunks_fts_update AFTER UPDATE OF text,title,aliases,heading ON chunks "
                "WHEN old.text IS NOT new.text OR old.title IS NOT new.title "
                "OR old.aliases IS NOT new.aliases OR old.heading IS NOT new.heading BEGIN "
                "INSERT INTO chunks_fts(chunks_fts,rowid,text,title,aliases,heading) "
                "VALUES('delete',old.id,old.text,old.title,old.aliases,old.heading);"
                "INSERT INTO chunks_fts(rowid,text,title,aliases,heading) "
                "VALUES(new.id,new.text,new.title,new.aliases,new.heading); END",
            )
            for statement in statements:
                connection.execute(statement)
        except sqlite3.Error:
            raise IndexFailure("index_schema_create_failed") from None
    else:
        _validate_schema(connection)

    values = {
        "schema": INDEX_SCHEMA,
        "release": release,
        "policy_sha256": policy_sha256,
    }
    for key, value in values.items():
        row = connection.execute(
            "SELECT value FROM metadata WHERE key=?", (key,)
        ).fetchone()
        if row and key == "schema" and row[0] != INDEX_SCHEMA:
            raise IndexFailure("index_schema_version_mismatch")
        connection.execute(
            "INSERT INTO metadata(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def _validate_schema(connection: sqlite3.Connection) -> None:
    expected = {
        "documents": (
            "document_id",
            "path",
            "kind",
            "semantic_type",
            "title",
            "date",
            "aliases_json",
            "metadata_json",
            "file_sha256",
            "policy_sha256",
            "current_native_sha256",
        ),
        "chunks": (
            "id",
            "document_id",
            "locator_json",
            "role",
            "text",
            "section_sha256",
            "source_ref_json",
            "title",
            "aliases",
            "heading",
        ),
        "aliases": ("document_id", "alias", "normalized", "kind"),
        "urls": ("document_id", "url"),
        "links": (
            "id",
            "source_document_id",
            "source_locator_json",
            "target_document_id",
            "destination",
            "anchor",
            "kind",
        ),
        "memberships": ("document_id", "topic"),
        "lineage": ("document_id", "source_document_id"),
        "native_revisions": ("document_id", "normalized_sha256", "record_json"),
        "source_snapshots": ("input_digest", "payload_json"),
        "coverage": ("scope", "key", "status", "reason", "details_json"),
        "metadata": ("key", "value"),
        "chunks_fts": ("text", "title", "aliases", "heading"),
    }
    try:
        if _table_names(connection) & _INDEX_TABLES != _INDEX_TABLES:
            raise IndexFailure("index_schema_incomplete")
        for table, columns in expected.items():
            actual = tuple(
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            )
            if actual != columns:
                raise IndexFailure("index_schema_invalid")
        triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            )
        }
        if (
            not {"chunks_fts_insert", "chunks_fts_delete", "chunks_fts_update"}
            <= triggers
        ):
            raise IndexFailure("index_schema_invalid")
        foreign_keys = connection.execute("PRAGMA foreign_key_list(links)").fetchall()
        if not any(
            row[2] == "documents"
            and row[3] == "source_document_id"
            and row[6].upper() == "CASCADE"
            for row in foreign_keys
        ):
            raise IndexFailure("index_schema_invalid")
        edge_index_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='links_edge_unique'"
        ).fetchone()
        normalized_sql = (
            "".join(edge_index_sql[0].casefold().split()) if edge_index_sql else ""
        )
        if normalized_sql != (
            "createuniqueindexlinks_edge_uniqueonlinks(source_document_id,source_locator_json,coalesce(target_document_id,''),destination,coalesce(anchor,''),kind)"
        ):
            raise IndexFailure("index_schema_invalid")
    except sqlite3.Error:
        raise IndexFailure("index_schema_invalid") from None


def _content_admitted(core: Any, text: str) -> tuple[bool, str]:
    try:
        allowed, reason = core.content_eligibility(text)
    except Exception:
        raise IndexFailure("core_content_eligibility_failed") from None
    if not isinstance(allowed, bool) or not isinstance(reason, str):
        raise IndexFailure("core_content_eligibility_invalid")
    return allowed, reason


def read_corpus_receipt(
    connection: sqlite3.Connection, *, lease: Any, core: Any, primary: Any
) -> dict[str, Any]:
    """Read a committed cache under its authenticated release, policy and epoch."""
    _require_core(core)
    _require_lease(core, lease)
    _require_database(connection, lease)
    _validate_schema(connection)
    try:
        values = dict(
            connection.execute(
                "SELECT key,value FROM metadata WHERE key IN "
                "('schema','release','policy_sha256','corpus_receipt')"
            )
        )
        if (
            values.get("schema") != INDEX_SCHEMA
            or values.get("release") != lease.release
            or values.get("policy_sha256") != _policy_sha256(core, primary)
        ):
            raise IndexFailure("index_cache_not_current")
        receipt = json.loads(
            values["corpus_receipt"],
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
        if not isinstance(receipt, dict) or set(receipt) != {
            "schema",
            "release",
            "epoch",
            "policy_sha256",
            "corpus_sha256",
            "membership_snapshot_sha256",
        }:
            raise IndexFailure("corpus_receipt_invalid")
        if (
            receipt["schema"] != core.SCHEMA
            or receipt["release"] != lease.release
            or receipt["epoch"] != lease.epoch
            or receipt["policy_sha256"] != values["policy_sha256"]
        ):
            raise IndexFailure("index_cache_not_current")
        if not isinstance(receipt["corpus_sha256"], str) or not _SHA256.fullmatch(
            receipt["corpus_sha256"]
        ):
            raise IndexFailure("corpus_receipt_invalid")
        membership_sha256 = receipt["membership_snapshot_sha256"]
        if membership_sha256 is not None and (
            not isinstance(membership_sha256, str)
            or not _SHA256.fullmatch(membership_sha256)
        ):
            raise IndexFailure("corpus_receipt_invalid")
        return receipt
    except IndexFailure:
        raise
    except Exception:
        raise IndexFailure("corpus_receipt_invalid") from None


def recorded_snapshot_id(connection: sqlite3.Connection, digest: Any) -> str | None:
    """The immutable snapshot a topic's recorded input_digest refers to: the snapshot itself, or the one recorded for
    that compiler (semantic) digest when the compile was applied. None when no recorded snapshot exists."""
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        return None
    if connection.execute("SELECT 1 FROM source_snapshots WHERE input_digest=?", (digest,)).fetchone():
        return digest
    row = connection.execute(
        "SELECT input_digest FROM source_snapshots WHERE json_extract(payload_json,'$.context.provided.semantic_input_digest')=? "
        "ORDER BY rowid DESC LIMIT 1",
        (digest,),
    ).fetchone()
    return row[0] if row else None


def recorded_snapshot_for_refs(connection: sqlite3.Connection, digest: Any, refs: list[dict[str, Any]], core: Any) -> str | None:
    """Find a recorded semantic snapshot for these exact active refs, not merely the newest digest match."""
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        return None
    wanted = core.input_digest(refs)
    rows = connection.execute(
        "SELECT input_digest FROM source_snapshots WHERE input_digest=? OR "
        "json_extract(payload_json,'$.context.provided.semantic_input_digest')=? ORDER BY rowid DESC",
        (digest, digest),
    ).fetchall()
    for row in rows:
        snapshot = read_source_snapshot(connection, snapshot_id=row[0], core=core)
        if core.input_digest(snapshot["source_refs"]) == wanted:
            return row[0]
    return None


def compilation_state(
    connection: sqlite3.Connection, metadata: Mapping[str, Any], core: Any
) -> tuple[str | None, str | None]:
    """Compare recorded compiled inputs with the current committed projection."""
    if "compiled_from" not in metadata:
        return None, None
    refs = metadata["compiled_from"]
    if not isinstance(refs, list) or any(
        not isinstance(ref, dict) or not core._valid_source_ref(ref) for ref in refs
    ):
        # not-yet-migrated provenance (basename lists): freshness cannot be proved, and nothing is guessed
        return "unknown", "compiled-lineage-invalid"
    if not refs and metadata.get("date_compiled") is None:
        return "uncompiled", "no-compiled-inputs"
    snapshot_id = recorded_snapshot_for_refs(connection, metadata.get("input_digest"), refs, core)
    if snapshot_id is None:
        return ("unknown", "input-context-unavailable") if recorded_snapshot_id(connection, metadata.get("input_digest")) is None else ("stale", "compiled-provenance-changed")
    snapshot = read_source_snapshot(connection, snapshot_id=snapshot_id, core=core)
    context = snapshot["context"]
    recorded_refs = snapshot["source_refs"]
    native_pins = context["consumed_native_sha256"]
    vault_pins = context["consumed_vault_context_sha256"]
    if core.input_digest(refs) != core.input_digest(recorded_refs):
        return "stale", "compiled-provenance-changed"
    closure_refs = context["source_closure"]
    for ref in closure_refs:
        document = connection.execute(
            "SELECT current_native_sha256 FROM documents WHERE document_id=?",
            (ref["document_id"],),
        ).fetchone()
        if document is None:
            return "unavailable", "source-unavailable"
        if ref["path"] is None and native_pins.get(ref["document_id"]) != document[0]:
            return "stale", "source-metadata-changed"
        chunk = connection.execute(
            "SELECT section_sha256 FROM chunks WHERE document_id=? AND locator_json=?",
            (ref["document_id"], _locator_key(ref["locator"])),
        ).fetchone()
        if chunk is None or chunk[0] != ref["section_sha256"]:
            return "stale", "source-section-changed"
        if ref["path"] is not None and Path(ref["path"]).suffix.casefold() == ".md":
            unit = connection.execute(
                "SELECT details_json FROM coverage WHERE scope='vault-unit' AND key=?",
                (ref["path"] + "#" + _locator_key(ref["locator"]),),
            ).fetchone()
            if unit is None:
                return "unavailable", "reference-context-unavailable"
            try:
                current_context = json.loads(unit[0])["reference_context_sha256"]
            except Exception:
                raise IndexFailure("coverage_invalid") from None
            if vault_pins.get(core.input_digest([ref])) != current_context:
                return "stale", "reference-context-changed"
    return "fresh", "compiled-inputs-current"


def _inventory_stamp(inventory: Mapping[str, Any]) -> str:
    rows = []
    for row in inventory.get("files", []):
        rows.append(
            {
                "path": row.get("path"),
                "sha256": row.get("sha256"),
                "eligibility": row.get("eligibility"),
                "reason": row.get("reason"),
                "coverage": row.get("coverage"),
                "media": row.get("media"),
                "detail": row.get("detail"),
                "extractor": row.get("extractor"),
            }
        )
    return _sha256_bytes(_canonical_json(rows).encode("utf-8"))


def _coverage_path(path: str, *, eligible: bool) -> str:
    if eligible:
        return path
    return "sha256:" + _sha256_bytes(path.encode("utf-8"))


def _safe_inventory_reason(
    reason: Any, status: str, entry: Mapping[str, Any] | None = None
) -> str | None:
    safe_codes = {
        "unsafe-path",
        "protected-path",
        "template",
        "sealed-daily-runs",
        "sealed-project-records",
        "sensitive-name",
        "unsupported-media",
        "symlink-escape",
        "symlink-alias",
        "symlink-directory",
        "protected-directory",
    }
    if isinstance(reason, str):
        if reason in safe_codes:
            return reason
        if reason.startswith("read-error:"):
            return "source-read-failed"
    if status == "failed":
        media = entry.get("media") if isinstance(entry, Mapping) else None
        details = entry.get("detail") if isinstance(entry, Mapping) else None
        if not isinstance(details, Mapping):
            details = {}
        error = details.get("error")
        if media == "pdf":
            if error == "encrypted-pdf":
                return "pdf-encrypted"
            failed_pages = details.get("failed_pages")
            if isinstance(failed_pages, list) and failed_pages:
                return "page-extraction-failed"
            if isinstance(error, str) and error.startswith("pdf-extraction:"):
                return "pdf-unreadable"
        elif media == "docx" and isinstance(error, str) and error.startswith(
            "docx-extraction:"
        ):
            return "docx-unreadable"
        elif media == "txt" and isinstance(error, str) and error.startswith(
            "utf8-decode:"
        ):
            return "txt-not-utf8"
        return "source-invalid"
    if not isinstance(reason, str):
        return None
    if status == "excluded":
        return "source-excluded"
    return None


def _read_alias_file(
    core: Any, root: str
) -> tuple[bytes | None, str | None, dict[str, Any]]:
    relative = core.ACE_PATHS["aliases"]
    try:
        absolute = core._safe_path(root, relative)
        core._reject_symlink_path(root, relative)
    except Exception:
        raise IndexFailure("project_alias_source_unsafe") from None
    if not os.path.exists(absolute):
        return None, None, {}
    if not os.path.isfile(absolute) or os.path.islink(absolute):
        raise IndexFailure("project_alias_source_unsafe")
    try:
        raw = Path(absolute).read_bytes()
        text = raw.decode("utf-8")
        metadata, _node = core._yaml_tree(text)
        admitted, _reason = _content_admitted(
            core, _canonical_json(_safe_json_value(metadata))
        )
        if not admitted:
            raise IndexFailure("project_alias_source_excluded")
    except IndexFailure:
        raise
    except Exception:
        raise IndexFailure("project_alias_source_invalid") from None
    if not isinstance(metadata, dict):
        raise IndexFailure("project_alias_source_invalid")
    return raw, _sha256_bytes(raw), metadata


def _alias_file_hash(core: Any, root: str) -> str | None:
    relative = core.ACE_PATHS["aliases"]
    try:
        absolute = core._safe_path(root, relative)
        core._reject_symlink_path(root, relative)
    except Exception:
        raise IndexFailure("project_alias_source_unsafe") from None
    if not os.path.exists(absolute):
        return None
    if not os.path.isfile(absolute) or os.path.islink(absolute):
        raise IndexFailure("project_alias_source_unsafe")
    try:
        return _sha256_bytes(Path(absolute).read_bytes())
    except OSError:
        raise IndexFailure("project_alias_source_invalid") from None


def _safe_details(entry: Mapping[str, Any]) -> dict[str, Any]:
    details = entry.get("detail")
    if not isinstance(details, Mapping):
        return {}
    integer_keys = {
        "sections",
        "characters",
        "pages",
        "paragraphs",
        "tables",
        "unsupported_elements",
    }
    boolean_keys = {"frontmatter", "pixels_read", "ocr"}
    list_keys = {"text_pages", "failed_pages", "text_sources"}
    result: dict[str, Any] = {}
    for key in integer_keys | boolean_keys | list_keys:
        value = details.get(key)
        if (
            key in integer_keys
            and isinstance(value, int)
            and not isinstance(value, bool)
        ):
            result[key] = value
        elif key in boolean_keys and isinstance(value, bool):
            result[key] = value
        elif (
            key in list_keys
            and isinstance(value, list)
            and all(isinstance(item, (str, int)) for item in value)
        ):
            result[key] = value
    return result


def _check_source_ref(core: Any, ref: Any, observed_at: str | None) -> dict[str, Any]:
    if not isinstance(ref, dict) or not core._valid_source_ref(ref):
        raise IndexFailure("core_source_ref_invalid")
    copied = _safe_json_value(ref)
    copied["observed_at"] = observed_at
    return copied


def _metadata_date(
    core: Any, metadata: Mapping[str, Any] | None, entry: Mapping[str, Any]
) -> str | None:
    if isinstance(metadata, Mapping) and metadata.get("date") is not None:
        value = core._date_string(metadata.get("date"))
        if value is None:
            raise IndexFailure("document_date_invalid")
        return value
    date_basis = entry.get("date_basis")
    if isinstance(date_basis, Mapping) and isinstance(date_basis.get("value"), str):
        return date_basis["value"]
    return None


def _locator_key(value: Any) -> str:
    return _canonical_json(_safe_json_value(value))


def _file_read(core: Any, root: str, relative: str, expected_hash: str | None) -> bytes:
    try:
        absolute = core._safe_path(root, relative)
        core._reject_symlink_path(root, relative)
        raw = Path(absolute).read_bytes()
    except Exception:
        raise IndexFailure("vault_source_read_failed") from None
    if not isinstance(expected_hash, str) or _sha256_bytes(raw) != expected_hash:
        raise IndexFailure("vault_source_changed_during_read")
    return raw


def _lineage_for(
    core: Any,
    metadata: Mapping[str, Any],
    document_id: str,
    eligible_paths: set[str],
) -> list[str]:
    result: set[str] = set()
    if metadata.get("type") == "capture":
        try:
            refs = core.capture_source_refs(dict(metadata))
        except Exception:
            raise IndexFailure("capture_lineage_invalid") from None
        for ref in refs:
            if ref["path"] is None or ref["path"] in eligible_paths:
                result.add(ref["document_id"])
    compiled = metadata.get("compiled_from")
    if compiled is not None:
        if not isinstance(compiled, list):
            raise IndexFailure("compiled_lineage_invalid")
        for ref in compiled:
            if not isinstance(ref, dict) or not core._valid_source_ref(ref):
                raise IndexFailure("compiled_lineage_invalid")
            if ref["path"] is None or ref["path"] in eligible_paths:
                result.add(ref["document_id"])
    result.discard(document_id)
    return sorted(result)


def _metadata_for_storage(
    core: Any, path: str, metadata: Mapping[str, Any], targets: dict[str, Any]
) -> dict[str, Any]:
    try:
        result = core.project_metadata(path, dict(metadata), targets)
    except Exception:
        raise IndexFailure("metadata_projection_failed") from None
    if not isinstance(result, dict):
        raise IndexFailure("metadata_projection_invalid")
    return result


def _doc_from_metadata(
    core: Any,
    *,
    path: str,
    file_sha256: str,
    policy_sha256: str,
    metadata: Mapping[str, Any] | None,
    entry: Mapping[str, Any],
) -> dict[str, Any]:
    values = dict(metadata or {})
    aliases = values.get("aliases", [])
    if aliases is None:
        aliases = []
    if not isinstance(aliases, list) or any(
        not isinstance(alias, str) for alias in aliases
    ):
        raise IndexFailure("document_aliases_invalid")
    if any(not alias for alias in aliases):
        raise IndexFailure("document_aliases_invalid")
    title = values.get("title")
    if title is None:
        title = PurePosixPath(path).stem
    if not isinstance(title, str):
        raise IndexFailure("document_title_invalid")
    semantic_type = values.get("type")
    if semantic_type is not None and not isinstance(semantic_type, str):
        raise IndexFailure("document_type_invalid")
    return {
        "document_id": f"vault:{path}",
        "path": path,
        "kind": "vault",
        "semantic_type": semantic_type,
        "title": title,
        "date": _metadata_date(core, metadata, entry),
        "aliases_json": _canonical_json(aliases),
        "metadata_json": _canonical_json(_safe_json_value(values)),
        "file_sha256": file_sha256,
        "policy_sha256": policy_sha256,
        "current_native_sha256": None,
        "chunks": [],
        "aliases": [(alias, "literal") for alias in dict.fromkeys(aliases)],
        "urls": set(),
        "links": [],
        "lineage": [],
    }


def _source_ref_for_section(
    core: Any,
    root: str,
    path: str,
    locator: dict[str, Any],
    observed_at: str | None,
) -> dict[str, Any]:
    try:
        ref = core.make_source_ref(root, path, locator)
    except Exception:
        raise IndexFailure("source_ref_creation_failed") from None
    return _check_source_ref(core, ref, observed_at)


def _chunk(
    *,
    locator: Any,
    role: str,
    text: str,
    section_sha256: str,
    source_ref: dict[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(section_sha256, str) or not _SHA256.fullmatch(section_sha256):
        raise IndexFailure("chunk_hash_invalid")
    return {
        "locator_json": _locator_key(locator),
        "role": role,
        "text": text,
        "section_sha256": section_sha256,
        "source_ref_json": _canonical_json(source_ref)
        if source_ref is not None
        else None,
    }


def _attachment_unit(
    core: Any,
    root: str,
    path: str,
    locator: dict[str, Any],
    observed_at: str,
) -> tuple[dict[str, Any], str]:
    ref = _source_ref_for_section(core, root, path, locator, observed_at)
    try:
        result = core.resolve_source_ref(root, ref)
    except Exception:
        raise IndexFailure("attachment_extraction_failed") from None
    if (
        not isinstance(result, dict)
        or result.get("resolution") != "resolved"
        or not isinstance(result.get("text"), str)
    ):
        raise IndexFailure("attachment_extraction_failed")
    ref["urls"] = []
    if not core._valid_source_ref(ref):
        raise IndexFailure("core_source_ref_invalid")
    return ref, result["text"]


def _safe_projection_reason(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9-]{0,79}", value
    ):
        raise IndexFailure("core_projection_reason_invalid")
    return value


def _project_document(
    core: Any, path: str, text: str, targets: dict[str, dict[str, list[str]]], history_context: Any = None
) -> dict[str, Any]:
    try:
        result = (core.project_document(path, text, targets, history_context=history_context)
                  if history_context is not None else core.project_document(path, text, targets))
    except Exception:
        raise IndexFailure("core_project_document_failed") from None
    if not isinstance(result, dict) or set(result) != {
        "sections",
        "links",
        "assets",
        "omitted",
    }:
        raise IndexFailure("core_project_document_invalid")
    if any(
        not isinstance(result[key], list)
        for key in ("sections", "links", "assets", "omitted")
    ):
        raise IndexFailure("core_project_document_invalid")
    return result


def _consume_projected_markdown(
    core: Any,
    root: str,
    doc: dict[str, Any],
    path: str,
    text: str,
    identities: Mapping[str, Mapping[str, Any]],
    targets: dict[str, dict[str, list[str]]],
    path_documents: Mapping[str, str],
    asset_paths: set[str],
    observed_at: str,
    history_context: Any = None,
) -> tuple[list[dict[str, Any]], set[str], bool]:
    projection = _project_document(core, path, text, targets, history_context)
    if any(
        isinstance(item, dict) and item.get("reason") == "sensitive-content"
        for item in projection["omitted"]
    ):
        return [], set(), True
    projected_rows: dict[str, dict[str, Any]] = {}
    for row in projection["sections"]:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("locator"), dict)
            or not isinstance(row.get("text"), str)
        ):
            raise IndexFailure("core_projected_section_invalid")
        locator_json = _locator_key(row["locator"])
        original = identities.get(locator_json)
        if original is None or locator_json in projected_rows:
            raise IndexFailure("core_projected_section_identity_invalid")
        status = row.get("projection_status")
        if not isinstance(status, str) or status not in {
            "complete",
            "partial",
            "failed",
        }:
            raise IndexFailure("core_projected_section_invalid")
        if status == "failed" and row["text"]:
            raise IndexFailure("core_projected_section_invalid")
        projected_identity = {
            key: _safe_json_value(value)
            for key, value in row.items()
            if key not in {"text", "projection_status", "reference_context_sha256"}
        }
        if set(row) != set(original) | {
            "text",
            "projection_status",
            "reference_context_sha256",
        } or _canonical_json(projected_identity) != _canonical_json(original):
            raise IndexFailure("core_projected_section_identity_invalid")
        context_hash = row["reference_context_sha256"]
        if not isinstance(context_hash, str) or not _SHA256.fullmatch(context_hash):
            raise IndexFailure("core_projected_context_invalid")
        section_hash = row.get("section_sha256")
        role = row.get("role")
        if (
            not isinstance(section_hash, str)
            or not _SHA256.fullmatch(section_hash)
            or not isinstance(role, str)
        ):
            raise IndexFailure("core_projected_section_invalid")
        if status != "failed" and not _content_admitted(core, row["text"])[0]:
            raise IndexFailure("core_document_admission_mismatch")
        projected_rows[locator_json] = row

    asset_list: set[str] = set()
    asset_order: list[str] = []
    for asset in projection["assets"]:
        if (
            not isinstance(asset, str)
            or asset not in asset_paths
            or asset not in targets
        ):
            raise IndexFailure("core_projected_asset_invalid")
        if asset in asset_list:
            raise IndexFailure("core_projected_asset_duplicate")
        asset_list.add(asset)
        asset_order.append(asset)
    if asset_order != sorted(asset_order):
        raise IndexFailure("core_projected_asset_order_invalid")

    links: list[dict[str, Any]] = []
    link_keys: set[tuple[Any, ...]] = set()
    linked_assets: set[str] = set()
    for edge in projection["links"]:
        if not isinstance(edge, dict) or set(edge) != {
            "source_locator",
            "target",
            "anchor",
            "kind",
        }:
            raise IndexFailure("core_projected_link_invalid")
        source_locator = edge["source_locator"]
        if not isinstance(source_locator, dict):
            raise IndexFailure("core_projected_link_invalid")
        source_locator_json = _locator_key(source_locator)
        if source_locator_json not in projected_rows:
            raise IndexFailure("core_projected_link_source_invalid")
        if projected_rows[source_locator_json]["projection_status"] == "failed":
            raise IndexFailure("core_projected_link_source_invalid")
        destination = edge["target"]
        anchor = edge["anchor"]
        kind = edge["kind"]
        if (
            not isinstance(destination, str)
            or not destination
            or destination not in path_documents
            or not isinstance(kind, str)
            or kind not in {"link", "embed"}
        ):
            raise IndexFailure("core_projected_link_invalid")
        if anchor is not None and (not isinstance(anchor, str) or not anchor):
            raise IndexFailure("core_projected_link_invalid")
        if kind == "embed" and destination in asset_paths:
            linked_assets.add(destination)
            if destination not in asset_list:
                raise IndexFailure("core_projected_asset_missing")
        key = (source_locator_json, destination, anchor, kind)
        if key in link_keys:
            continue
        link_keys.add(key)
        links.append(
            {
                "source_locator_json": source_locator_json,
                "target_document_id": path_documents[destination],
                "destination": destination,
                "anchor": anchor,
                "kind": kind,
            }
        )
    if linked_assets != asset_list:
        raise IndexFailure("core_projected_asset_edge_mismatch")

    coverage: list[dict[str, Any]] = []
    visible_anchors: set[str] = set()
    for row in projection["sections"]:
        locator = row["locator"]
        role = row["role"]
        projected_text = row["text"]
        section_hash = row["section_sha256"]
        projection_status = row["projection_status"]
        locator_json = _locator_key(locator)
        unit_key = path + "#" + locator_json
        section_status = (
            "failed"
            if projection_status == "failed"
            else ("text-indexed" if projected_text.strip() else "catalogued-only")
        )
        coverage.append(
            {
                "scope": "vault-unit",
                "key": unit_key,
                "status": section_status,
                "reason": "projection-failed"
                if projection_status == "failed"
                else None,
                "details": {
                    "role": role,
                    "projection_status": projection_status,
                    "reference_context_sha256": row["reference_context_sha256"],
                },
            }
        )
        if projection_status == "failed" or not projected_text.strip():
            continue
        headings = locator.get("headings", [])
        if not isinstance(headings, list) or any(
            not isinstance(heading, str) for heading in headings
        ):
            raise IndexFailure("core_projected_heading_identity_invalid")
        visible_anchors.update(heading for heading in headings if heading)
        doc["urls"].update(core._urls(projected_text))
        source_ref = None
        if role in {"authored", "source"}:
            source_ref = _source_ref_for_section(core, root, path, locator, observed_at)
            if source_ref.get("section_sha256") != section_hash:
                raise IndexFailure("core_projected_source_hash_invalid")
            source_ref["urls"] = sorted(set(core._urls(projected_text)))
            if not core._valid_source_ref(source_ref):
                raise IndexFailure("core_source_ref_invalid")
        doc["chunks"].append(
            _chunk(
                locator=locator,
                role=role,
                text=projected_text,
                section_sha256=section_hash,
                source_ref=source_ref,
            )
        )

    omissions_seen: set[tuple[str, int, int]] = set()
    for omitted in projection["omitted"]:
        if not isinstance(omitted, dict) or set(omitted) != {
            "reason",
            "line_start",
            "line_end",
        }:
            raise IndexFailure("core_projection_omission_invalid")
        reason = _safe_projection_reason(omitted["reason"])
        line_start, line_end = omitted["line_start"], omitted["line_end"]
        if (
            not isinstance(line_start, int)
            or isinstance(line_start, bool)
            or line_start < 1
            or not isinstance(line_end, int)
            or isinstance(line_end, bool)
            or line_end < line_start
        ):
            raise IndexFailure("core_projection_omission_invalid")
        omission_key = (reason, line_start, line_end)
        if omission_key in omissions_seen:
            raise IndexFailure("core_projection_omission_duplicate")
        omissions_seen.add(omission_key)
        coverage.append(
            {
                "scope": "vault-omitted",
                "key": f"{path}#omitted:{line_start}-{line_end}:{reason}",
                "status": "excluded",
                "reason": reason,
                "details": {
                    "line_start": line_start,
                    "line_end": line_end,
                    "presentation": "partial",
                },
            }
        )
    doc["links"] = links
    return coverage, visible_anchors, False


def _prepare_vault(
    core: Any,
    root: str,
    policy_sha256: str,
    observed_at: str | None,
    *,
    prepared_inventory: Mapping[str, Any] | None = None,
    prepared_alias: tuple[bytes | None, str | None, dict[str, Any]] | None = None,
    history_context: Any = None,
    projection_targets_out: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], dict[str, Any], str | None]:
    if prepared_inventory is None:
        try:
            inventory = core.inventory(root, include_stability=True)
        except Exception:
            raise IndexFailure("vault_inventory_failed") from None
    else:
        inventory = dict(prepared_inventory)
    if not isinstance(inventory, dict) or not isinstance(inventory.get("files"), list):
        raise IndexFailure("vault_inventory_invalid")
    docs: dict[str, dict[str, Any]] = {}
    coverage_rows: list[dict[str, Any]] = []
    pending_markdown: dict[str, dict[str, Any]] = {}
    metadata_for_docs: dict[str, Mapping[str, Any]] = {}

    for entry in inventory["files"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise IndexFailure("vault_inventory_invalid")
        path = entry["path"]
        status = entry.get("coverage")
        if status not in {"text-indexed", "catalogued-only", "excluded", "failed"}:
            raise IndexFailure("vault_inventory_invalid")
        coverage_rows.append(
            {
                "scope": "vault",
                "key": _coverage_path(
                    path,
                    eligible=entry.get("eligibility") is True and status != "excluded",
                ),
                "status": status,
                "reason": _safe_inventory_reason(
                    entry.get("reason"), status, entry
                ),
                "details": _safe_details(entry),
            }
        )
        if entry.get("media") == "directory" or status == "excluded":
            continue
        document_id = f"vault:{path}"
        if status == "failed":
            if Path(path).suffix.casefold() == ".md":
                raise IndexFailure("vault_policy_failed")
            continue
        if entry.get("eligibility") is not True:
            continue
        file_hash = entry.get("sha256")
        if not isinstance(file_hash, str) or not _SHA256.fullmatch(file_hash):
            raise IndexFailure("vault_source_hash_invalid")
        raw = _file_read(core, root, path, file_hash)
        suffix = Path(path).suffix.casefold()
        metadata: dict[str, Any] | None = None
        original_text: str | None = None
        markdown_rows: list[dict[str, Any]] | None = None
        if suffix == ".md":
            try:
                original_text = raw.decode("utf-8")
                allowed, admission_reason = core.markdown_admission(
                    path, original_text
                )
                if not isinstance(allowed, bool) or not isinstance(
                    admission_reason, str
                ):
                    raise IndexFailure("markdown_policy_invalid")
                if not allowed:
                    coverage_rows[-1].update(
                        key=_coverage_path(path, eligible=False),
                        status="excluded",
                        reason=(
                            "sensitive-content"
                            if admission_reason == "sensitive-content"
                            else _safe_inventory_reason(admission_reason, "excluded")
                        ),
                        details={},
                    )
                    continue
                metadata, _body = core.parse_note(original_text)
                metadata = metadata or {}
                markdown_rows = core.sections(path, original_text)
                if not isinstance(markdown_rows, list):
                    raise IndexFailure("core_section_invalid")
                for row in markdown_rows:
                    if not isinstance(row, dict) or not isinstance(
                        row.get("locator"), dict
                    ):
                        raise IndexFailure("core_section_invalid")
                    if not isinstance(row.get("text"), str):
                        raise IndexFailure("core_section_invalid")
                    locator = row["locator"]
                    if locator.get("kind") == "authored-section":
                        headings = locator.get("headings")
                        if not isinstance(headings, list) or any(
                            not isinstance(value, str) for value in headings
                        ):
                            raise IndexFailure("core_section_invalid")
            except IndexFailure:
                raise
            except Exception:
                raise IndexFailure("markdown_policy_failed") from None
        else:
            metadata = _safe_details(entry)
            admitted, _reason = _content_admitted(
                core, _canonical_json(_safe_json_value(metadata))
            )
            if not admitted:
                coverage_rows[-1].update(
                    key=_coverage_path(path, eligible=False),
                    status="excluded",
                    reason="sensitive-content",
                    details={},
                )
                continue
        doc = _doc_from_metadata(
            core,
            path=path,
            file_sha256=file_hash,
            policy_sha256=policy_sha256,
            metadata=metadata,
            entry=entry,
        )
        doc["links"] = []
        if suffix != ".md":
            text_for_gate = doc["title"] + "\n" + doc["aliases_json"]
            admitted, _reason = _content_admitted(core, text_for_gate)
            if not admitted:
                coverage_rows[-1].update(
                    key=_coverage_path(path, eligible=False),
                    status="excluded",
                    reason="sensitive-content",
                    details={},
                )
                continue

        if suffix == ".md":
            try:
                identities: dict[str, dict[str, Any]] = {}
                for row in markdown_rows or []:
                    if not isinstance(row, dict) or not isinstance(
                        row.get("locator"), dict
                    ):
                        raise IndexFailure("core_section_invalid")
                    locator_json = _locator_key(row["locator"])
                    if locator_json in identities or not isinstance(
                        row.get("text"), str
                    ):
                        raise IndexFailure("core_section_invalid")
                    identities[locator_json] = {
                        key: _safe_json_value(value)
                        for key, value in row.items()
                        if key != "text"
                    }
                # A wikilink [[Name]] resolves by file basename first, then title/aliases (same set as the site export)
                names: list[str] = [Path(path).stem]
                metadata_title = (
                    metadata.get("title") if isinstance(metadata, Mapping) else None
                )
                if isinstance(metadata_title, str) and metadata_title:
                    names.append(metadata_title)
                metadata_aliases = (
                    metadata.get("aliases", []) if isinstance(metadata, Mapping) else []
                )
                if metadata_aliases is None:
                    metadata_aliases = []
                if not isinstance(metadata_aliases, list) or any(
                    not isinstance(value, str) for value in metadata_aliases
                ):
                    raise IndexFailure("document_aliases_invalid")
                names.extend(value for value in metadata_aliases if value)
                anchors = {
                    heading
                    for row in markdown_rows or []
                    for heading in row["locator"].get("headings", [])
                    if isinstance(heading, str) and heading
                }
                metadata_for_docs[document_id] = metadata or {}
                docs[document_id] = doc
                pending_markdown[document_id] = {
                    "path": path,
                    "text": original_text or "",
                    "rows": identities,
                    "names": list(dict.fromkeys(names)),
                    "visible_anchors": anchors,
                }
                if any(row.get("role") == "history" for row in markdown_rows):
                    coverage_rows.append({"scope": "vault-history-verification", "key": _coverage_path(path, eligible=False),
                                          "status": "catalogued-only", "reason": "historic-closure", "details": {}})
            except IndexFailure:
                raise
            except Exception:
                raise IndexFailure("markdown_sections_failed") from None
            continue

        denied = False
        unit_coverage: list[dict[str, Any]] = []
        try:
            if suffix == ".txt":
                text_value = raw.decode("utf-8")
                line_count = len(text_value.splitlines())
                if line_count:
                    locator = {"kind": "text-lines", "start": 1, "end": line_count}
                    ref, projected = _attachment_unit(
                        core, root, path, locator, observed_at
                    )
                    admitted, reason = _content_admitted(core, projected)
                    if not admitted:
                        denied = True
                    else:
                        unit_coverage.append(
                            {
                                "scope": "vault-unit",
                                "key": path + "#" + _locator_key(locator),
                                "status": "text-indexed"
                                if projected.strip()
                                else "catalogued-only",
                                "reason": None,
                                "details": {"unit": "text-lines"},
                            }
                        )
                        if projected.strip():
                            doc["chunks"].append(
                                _chunk(
                                    locator=locator,
                                    role="authored",
                                    text=projected,
                                    section_sha256=ref["section_sha256"],
                                    source_ref=ref,
                                )
                            )
                            doc["urls"].update(core._urls(projected))
                else:
                    unit_coverage.append(
                        {
                            "scope": "vault-unit",
                            "key": path + "#empty",
                            "status": "catalogued-only",
                            "reason": None,
                            "details": {"unit": "text-lines"},
                        }
                    )
            elif suffix == ".pdf":
                details = _safe_details(entry)
                pages = details.get("pages", 0)
                if not isinstance(pages, int) or isinstance(pages, bool) or pages < 0:
                    raise IndexFailure("media_inventory_invalid")
                text_pages = set(details.get("text_pages", []))
                failed_pages = set(details.get("failed_pages", []))
                for page in range(1, pages + 1):
                    locator = {"kind": "pdf-page", "page": page}
                    unit_key = path + "#" + _locator_key(locator)
                    if page in failed_pages:
                        unit_coverage.append(
                            {
                                "scope": "vault-unit",
                                "key": unit_key,
                                "status": "failed",
                                "reason": "page-extraction-failed",
                                "details": {"page": page},
                            }
                        )
                        continue
                    if page not in text_pages:
                        unit_coverage.append(
                            {
                                "scope": "vault-unit",
                                "key": unit_key,
                                "status": "catalogued-only",
                                "reason": None,
                                "details": {"page": page},
                            }
                        )
                        continue
                    try:
                        ref, projected = _attachment_unit(
                            core, root, path, locator, observed_at
                        )
                    except IndexFailure:
                        # one unreadable page is a measured failed unit, never a failed refresh
                        unit_coverage.append(
                            {
                                "scope": "vault-unit",
                                "key": unit_key,
                                "status": "failed",
                                "reason": "page-extraction-failed",
                                "details": {"page": page},
                            }
                        )
                        continue
                    admitted, reason = _content_admitted(core, projected)
                    if not admitted:
                        denied = True
                        break
                    unit_coverage.append(
                        {
                            "scope": "vault-unit",
                            "key": unit_key,
                            "status": "text-indexed"
                            if projected.strip()
                            else "catalogued-only",
                            "reason": None,
                            "details": {"page": page},
                        }
                    )
                    if projected.strip():
                        doc["chunks"].append(
                            _chunk(
                                locator=locator,
                                role="authored",
                                text=projected,
                                section_sha256=ref["section_sha256"],
                                source_ref=ref,
                            )
                        )
                        doc["urls"].update(core._urls(projected))
            elif suffix == ".docx":
                details = _safe_details(entry)
                paragraphs, tables = (
                    details.get("paragraphs", 0),
                    details.get("tables", 0),
                )
                if any(
                    isinstance(value, bool) or not isinstance(value, int) or value < 0
                    for value in (paragraphs, tables)
                ):
                    raise IndexFailure("media_inventory_invalid")
                for block in range(1, paragraphs + tables + 1):
                    locator = {"kind": "docx-block", "index": block}
                    unit_key = path + "#" + _locator_key(locator)
                    try:
                        ref, projected = _attachment_unit(
                            core, root, path, locator, observed_at
                        )
                    except IndexFailure:
                        unit_coverage.append(
                            {
                                "scope": "vault-unit",
                                "key": unit_key,
                                "status": "failed",
                                "reason": "block-extraction-failed",
                                "details": {"block": block},
                            }
                        )
                        continue
                    admitted, reason = _content_admitted(core, projected)
                    if not admitted:
                        denied = True
                        break
                    unit_coverage.append(
                        {
                            "scope": "vault-unit",
                            "key": unit_key,
                            "status": "text-indexed"
                            if projected.strip()
                            else "catalogued-only",
                            "reason": None,
                            "details": {"block": block},
                        }
                    )
                    if projected.strip():
                        doc["chunks"].append(
                            _chunk(
                                locator=locator,
                                role="authored",
                                text=projected,
                                section_sha256=ref["section_sha256"],
                                source_ref=ref,
                            )
                        )
                        doc["urls"].update(core._urls(projected))
            else:
                pass
        except IndexFailure:
            raise
        except Exception:
            coverage_rows[-1].update(
                status="failed", reason="media-projection-failed", details={}
            )
            continue

        if denied:
            coverage_rows[-1].update(
                key=_coverage_path(path, eligible=False),
                status="excluded",
                reason="sensitive-content",
                details={},
            )
            continue
        coverage_rows.extend(unit_coverage)
        if isinstance(metadata, Mapping):
            metadata_for_docs[document_id] = metadata
        else:
            metadata_for_docs[document_id] = {}
        docs[document_id] = doc

    if prepared_alias is None:
        alias_raw, alias_hash, alias_data = _read_alias_file(core, root)
    else:
        alias_raw, alias_hash, alias_data = prepared_alias
    if alias_raw is not None:
        coverage_rows.append(
            {
                "scope": "vault-identity",
                "key": core.ACE_PATHS["aliases"],
                "status": "catalogued-only",
                "reason": "identity-input",
                "details": {"sha256": alias_hash},
            }
        )
    _add_project_aliases(docs, alias_data, core)
    path_documents = {
        doc["path"]: document_id
        for document_id, doc in docs.items()
        if isinstance(doc.get("path"), str)
    }
    if len(path_documents) != len(docs):
        raise IndexFailure("vault_target_path_invalid")
    asset_paths = {
        path for path in path_documents if Path(path).suffix.casefold() != ".md"
    }
    anchor_budget = sum(
        len(pending["visible_anchors"]) for pending in pending_markdown.values()
    )
    max_passes = anchor_budget + len(pending_markdown) + 1
    stable_projection_coverage: dict[str, list[dict[str, Any]]] = {}
    for _pass in range(max_passes):
        targets = {
            doc["path"]: {
                "names": list(pending_markdown[document_id]["names"])
                if document_id in pending_markdown
                else [],
                "visible_anchors": sorted(
                    pending_markdown[document_id]["visible_anchors"]
                )
                if document_id in pending_markdown
                else [],
            }
            for document_id, doc in docs.items()
        }
        if len(targets) != len(docs):
            raise IndexFailure("vault_target_path_duplicate")
        changed = False
        next_coverage: dict[str, list[dict[str, Any]]] = {}
        excluded_documents: list[str] = []
        for document_id, pending in list(pending_markdown.items()):
            doc = docs[document_id]
            doc["chunks"] = []
            doc["links"] = []
            doc["urls"] = set()
            doc_coverage, visible_anchors, sensitive = _consume_projected_markdown(
                core,
                root,
                doc,
                pending["path"],
                pending["text"],
                pending["rows"],
                targets,
                path_documents,
                asset_paths,
                observed_at,
                history_context,
            )
            if sensitive:
                excluded_documents.append(document_id)
                continue
            next_coverage[document_id] = doc_coverage
            if visible_anchors != pending["visible_anchors"]:
                pending["visible_anchors"] = visible_anchors
                changed = True
        for document_id in excluded_documents:
            path = pending_markdown[document_id]["path"]
            docs.pop(document_id, None)
            pending_markdown.pop(document_id, None)
            metadata_for_docs.pop(document_id, None)
            path_documents.pop(path, None)
            stable_projection_coverage.pop(document_id, None)
            changed = True
            for row in coverage_rows:
                if row.get("scope") == "vault" and row.get("key") == path:
                    row.update(
                        key=_coverage_path(path, eligible=False),
                        status="excluded",
                        reason="sensitive-content",
                        details={},
                    )
                    break
        if changed:
            stable_projection_coverage = next_coverage
            continue
        stable_projection_coverage = next_coverage
        break
    else:
        raise IndexFailure("core_projection_targets_unstable")
    for document_id in pending_markdown:
        coverage_rows.extend(stable_projection_coverage.get(document_id, []))
    admitted_paths = set(path_documents)
    for document_id, doc in docs.items():
        metadata = metadata_for_docs.get(document_id, {})
        projected_metadata = _metadata_for_storage(core, doc["path"], metadata, targets)
        _metadata_for_storage(
            core,
            doc["path"],
            {
                "title": doc["title"],
                "aliases": [alias for alias, _kind in doc["aliases"]],
            },
            targets,
        )
        doc["aliases_json"] = _canonical_json(
            list(dict.fromkeys(alias for alias, _kind in doc["aliases"]))
        )
        try:
            doc["lineage"] = _lineage_for(
                core, projected_metadata, document_id, admitted_paths
            )
        except IndexFailure as failure:
            if failure.code not in {"capture_lineage_invalid", "compiled_lineage_invalid"}:
                raise
            # The note's own text stays searchable; its missing/invalid typed provenance (a capture without
            # source_refs, or a not-yet-migrated note whose compiled_from is a list of basenames) is reported,
            # never guessed, so it corroborates nothing until the owner repairs or migrates it.
            doc["lineage"] = []
            coverage_rows.append(
                {
                    "scope": "vault-lineage",
                    "key": doc["path"],
                    "status": "failed",
                    "reason": failure.code.replace("_", "-"),
                    "details": {},
                }
            )
        doc["metadata_json"] = _canonical_json(_safe_json_value(projected_metadata))
        for field in ("source", "links"):
            values = projected_metadata.get(field, [])
            if isinstance(values, str):
                values = [values]
            if isinstance(values, list):
                doc["urls"].update(
                    url
                    for value in values
                    if isinstance(value, str)
                    for url in core._urls(value)
                )
        if _canonical_json(_safe_json_value(metadata)) != doc["metadata_json"]:
            coverage_rows.append(
                {
                    "scope": "vault-metadata",
                    "key": doc["path"],
                    "status": "text-indexed",
                    "reason": "metadata-projected",
                    "details": {"projection_status": "partial"},
                }
            )
    for doc in docs.values():
        doc["urls"] = sorted(doc["urls"])
    if projection_targets_out is not None:
        projection_targets_out.update({path: {"names": list(value["names"]), "visible_anchors": list(value["visible_anchors"])}
                                       for path, value in targets.items()})
    return docs, coverage_rows, inventory, alias_hash


def _add_project_aliases(
    docs: dict[str, dict[str, Any]], alias_data: Mapping[str, Any], core: Any
) -> None:
    try:
        core._alias_identity_owners(dict(alias_data))
    except core.KnowledgeError:
        raise IndexFailure("alias_identity_ambiguous") from None
    except Exception:
        raise IndexFailure("project_alias_source_invalid") from None
    projects: dict[str, list[str]] = {}
    for document_id, doc in docs.items():
        if (
            doc.get("semantic_type") != "project"
            or doc.get("kind") != "vault"
            or PurePosixPath(doc["path"]).name != "_index.md"
        ):
            continue
        try:
            metadata = json.loads(doc["metadata_json"])
        except (TypeError, ValueError):
            raise IndexFailure("document_metadata_invalid") from None
        identifiers = {
            value
            for value in (metadata.get("project"), metadata.get("title"))
            if isinstance(value, str)
        }
        for identity in identifiers:
            projects.setdefault(core.normalize_alias(identity), []).append(document_id)
    assigned: dict[str, str] = {}
    for canonical, definition in alias_data.items():
        if not isinstance(canonical, str) or not isinstance(definition, dict):
            raise IndexFailure("project_alias_source_invalid")
        if canonical.startswith("_"):
            continue
        aliases = definition.get("aliases")
        if not isinstance(aliases, list) or any(
            not isinstance(value, str) or not value for value in aliases
        ):
            raise IndexFailure("project_alias_source_invalid")
        matches = sorted(set(projects.get(core.normalize_alias(canonical), [])))
        if len(matches) > 1:
            raise IndexFailure("project_alias_identity_ambiguous")
        if not matches:
            continue
        document_id = matches[0]
        if document_id in assigned and assigned[document_id] != canonical:
            raise IndexFailure("project_alias_identity_ambiguous")
        assigned[document_id] = canonical
        docs[document_id]["aliases"].append((canonical, "project-canonical"))
        docs[document_id]["aliases"].extend(
            (alias, "project-alias") for alias in aliases
        )

    for document_id, doc in docs.items():
        seen: set[tuple[str, str]] = set()
        for alias, kind in doc["aliases"]:
            if not isinstance(alias, str) or not alias:
                raise IndexFailure("document_aliases_invalid")
            core.normalize_alias(alias)
            seen.add((alias, kind))
        doc["aliases"] = sorted(
            seen,
            key=lambda item: (
                core.normalize_alias(item[0]),
                item[0],
                item[1],
            ),
        )


def _native_coverage_key(event: Mapping[str, Any]) -> tuple[str, str] | None:
    source = event.get("source")
    if source == "telegram":
        return ("telegram", "")
    if source == "x" and event.get("topic") in TOPICS:
        return ("x", str(event["topic"]))
    return None


def _native_signature(
    events: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, str], tuple[Any, ...]]:
    result: dict[tuple[str, str], tuple[Any, ...]] = {}
    closed: set[tuple[str, str]] = set()
    for event in events:
        kind = event.get("kind")
        if kind == "coverage":
            key = _native_coverage_key(event)
            if key is None or key in result:
                raise IndexFailure("native_coverage_invalid")
            result[key] = (
                event.get("status"),
                event.get("code"),
                event.get("snapshot_sha256"),
                event.get("records"),
                event.get("observations"),
                event.get("memberships"),
                event.get("membership_snapshot_sha256"),
                event.get("text_records"),
                event.get("media_only_records"),
                event.get("empty_text_records"),
                event.get("unclassified_empty_records"),
                event.get("duksua_db_bound"),
            )
            membership_sha256 = event.get("membership_snapshot_sha256")
            if membership_sha256 is not None and (
                not isinstance(membership_sha256, str)
                or not _SHA256.fullmatch(membership_sha256)
            ):
                raise IndexFailure("native_coverage_invalid")
            closed.add(key)
            continue
        if kind == "observation":
            source = event.get("source")
            topic = event.get("topic_binding") if source == "x" else None
        elif kind == "membership":
            source = event.get("source")
            topic_value = event.get("topic")
            if (
                source not in ("telegram", "x")
                or not isinstance(topic_value, str)
                or (source == "telegram" and topic_value not in TELEGRAM_TOPICS)
                or (source == "x" and topic_value not in TOPICS)
            ):
                raise IndexFailure("native_membership_invalid")
            topic = topic_value if source == "x" else None
        else:
            raise IndexFailure("native_event_invalid")
        key = (source, topic or "") if source in {"telegram", "x"} else None
        if key is None or (source == "x" and topic not in TOPICS) or key in closed:
            raise IndexFailure("native_coverage_order_invalid")
    expected = {("telegram", ""), ("x", "crypto"), ("x", "ai")}
    if set(result) != expected:
        raise IndexFailure("native_coverage_incomplete")
    return result


def _validate_native_record(
    core: Any, primary: Any, event: Mapping[str, Any], observed_at: str
) -> dict[str, Any]:
    document_id = event.get("document_id")
    record = event.get("record")
    if not isinstance(document_id, str) or not (
        _X_ID.fullmatch(document_id) or _TG_ID.fullmatch(document_id)
    ):
        raise IndexFailure("native_identity_invalid")
    if not isinstance(record, dict):
        raise IndexFailure("native_record_invalid")
    expected_platform = "x" if document_id.startswith("x/") else "telegram"
    if record.get("platform") != expected_platform:
        raise IndexFailure("native_record_invalid")
    text = record.get("text")
    if text is not None and not isinstance(text, str):
        raise IndexFailure("native_record_invalid")
    if not isinstance(record.get("published_at"), (str, type(None))):
        raise IndexFailure("native_record_invalid")
    ref = event.get("source_ref")
    ref = _check_source_ref(core, ref, observed_at)
    if (
        ref["document_id"] != document_id
        or ref["path"] is not None
        or ref["locator"] != {"kind": "native"}
    ):
        raise IndexFailure("native_source_ref_invalid")
    if record.get("section_sha256") != ref["section_sha256"]:
        raise IndexFailure("native_section_hash_mismatch")
    normalized_hash = event.get("normalized_sha256")
    try:
        actual_hash = primary.normalized_primary_sha256(record)
    except Exception:
        raise IndexFailure("native_record_hash_invalid") from None
    if (
        not isinstance(normalized_hash, str)
        or not _SHA256.fullmatch(normalized_hash)
        or actual_hash != normalized_hash
    ):
        raise IndexFailure("native_record_hash_mismatch")
    normalized_record = _safe_json_value(record)
    return {
        "document_id": document_id,
        "record": normalized_record,
        "record_json": _canonical_json(normalized_record),
        "normalized_sha256": normalized_hash,
        "source_ref": ref,
        "platform": expected_platform,
    }


def _collect_native(
    primary: Any, core: Any, sources: Any, observed_at: str
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[Any, ...]]]:
    if not callable(getattr(primary, "iter_primary_sources", None)) or not callable(
        getattr(primary, "normalized_primary_sha256", None)
    ):
        raise IndexFailure("native_producer_contract_incomplete")
    events: list[dict[str, Any]] = []
    try:
        for event in primary.iter_primary_sources(sources, observed_at=observed_at):
            if not isinstance(event, dict) or event.get("kind") not in {
                "observation",
                "membership",
                "coverage",
            }:
                raise IndexFailure("native_event_invalid")
            events.append(event)
    except IndexFailure:
        raise
    except Exception:
        raise IndexFailure("native_source_read_failed") from None
    signature = _native_signature(events)
    if any(status[0] == "failed" for status in signature.values()):
        raise IndexFailure("native_bound_source_failed")
    return events, signature


def _prepare_native(
    primary: Any,
    core: Any,
    sources: Any,
    observed_at: str,
    policy_sha256: str,
) -> tuple[
    dict[str, dict[str, Any]],
    list[dict[str, Any]],
    dict[tuple[str, str], tuple[Any, ...]],
]:
    events, signature = _collect_native(primary, core, sources, observed_at)
    observations: dict[str, dict[str, Any]] = {}
    memberships: dict[str, set[str]] = {}
    coverage_rows: list[dict[str, Any]] = []
    for event in events:
        kind = event["kind"]
        if kind == "coverage":
            key = _native_coverage_key(event)
            if key is None:
                raise IndexFailure("native_coverage_invalid")
            source, topic = key
            status = event["status"]
            coverage_rows.append(
                {
                    "scope": source if not topic else f"x:{topic}",
                    "key": "source",
                    "status": status,
                    "reason": event.get("code")
                    if isinstance(event.get("code"), str)
                    else None,
                    "details": {
                        name: event.get(name)
                        for name in (
                            "records",
                            "observations",
                            "memberships",
                            "text_records",
                            "media_only_records",
                            "empty_text_records",
                            "unclassified_empty_records",
                            "snapshot_sha256",
                            "membership_snapshot_sha256",
                        )
                    },
                }
            )
            if source == "telegram" and event.get("duksua_db_bound") is False:
                # the legacy 확산 그룹 DB is deliberately unbound: its rows are unknown, never counted as absent
                coverage_rows.append(
                    {
                        "scope": "telegram",
                        "key": "container:duksua_db",
                        "status": "unavailable",
                        "reason": "source_unavailable",
                        "details": {"records": None},
                    }
                )
        elif kind == "observation":
            parsed = _validate_native_record(core, primary, event, observed_at)
            existing = observations.get(parsed["document_id"])
            if existing is not None and (
                existing["normalized_sha256"] != parsed["normalized_sha256"]
                or existing["record_json"] != parsed["record_json"]
            ):
                raise IndexFailure("native_observation_conflict")
            observations[parsed["document_id"]] = parsed
        else:
            document_id, topic, source = (
                event.get("document_id"),
                event.get("topic"),
                event.get("source"),
            )
            if (
                source not in {"telegram", "x"}
                or not isinstance(topic, str)
                or (source == "telegram" and topic not in TELEGRAM_TOPICS)
                or (source == "x" and topic not in TOPICS)
            ):
                raise IndexFailure("native_membership_invalid")
            if not isinstance(document_id, str) or not (
                _X_ID.fullmatch(document_id) or _TG_ID.fullmatch(document_id)
            ):
                raise IndexFailure("native_membership_invalid")
            expected_source = "x" if document_id.startswith("x/") else "telegram"
            if source != expected_source:
                raise IndexFailure("native_membership_invalid")
            if topic in TOPICS:
                memberships.setdefault(document_id, set()).add(topic)

    if set(memberships) - set(observations):
        raise IndexFailure("native_membership_unmatched")
    docs: dict[str, dict[str, Any]] = {}
    for document_id, parsed in observations.items():
        record = parsed["record"]
        record_text = record.get("text")
        gate_text = _canonical_json(
            {key: value for key, value in record.items() if key != "text"}
        )
        allowed, reason = _content_admitted(core, gate_text)
        if allowed and isinstance(record_text, str):
            allowed, reason = _content_admitted(core, record_text)
        if not allowed:
            coverage_rows.append(
                {
                    "scope": parsed["platform"],
                    "key": document_id,
                    "status": "excluded",
                    "reason": reason,
                    "details": {},
                }
            )
            continue
        published = record.get("published_at")
        if isinstance(published, str):
            try:
                published = _timestamp(published)
            except IndexFailure:
                raise IndexFailure("native_published_at_invalid") from None
        elif published is not None:
            raise IndexFailure("native_published_at_invalid")
        title = record.get("title") or record.get("author_name") or document_id
        if not isinstance(title, str):
            raise IndexFailure("native_title_invalid")
        doc_metadata = {
            key: value
            for key, value in record.items()
            if key not in {"text", "section_sha256", "urls", "canonical_url"}
        }
        chunks: list[dict[str, Any]] = []
        if isinstance(record_text, str) and record_text:
            chunks.append(
                _chunk(
                    locator={"kind": "native"},
                    role="primary",
                    text=record_text,
                    section_sha256=record["section_sha256"],
                    source_ref=parsed["source_ref"],
                )
            )
        docs[document_id] = {
            "document_id": document_id,
            "path": None,
            "kind": parsed["platform"],
            "semantic_type": record.get("content_coverage"),
            "title": title,
            "date": published,
            "aliases_json": "[]",
            "metadata_json": _canonical_json(doc_metadata),
            "file_sha256": None,
            "policy_sha256": policy_sha256,
            "current_native_sha256": parsed["normalized_sha256"],
            "chunks": chunks,
            "aliases": [],
            "urls": set(record.get("urls", [])),
            "links": [],
            "lineage": [],
            "memberships": memberships.get(document_id, set()),
            "native_revision": parsed,
        }
    return docs, coverage_rows, signature


def _document_values(doc: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(
        doc[key]
        for key in (
            "document_id",
            "path",
            "kind",
            "semantic_type",
            "title",
            "date",
            "aliases_json",
            "metadata_json",
            "file_sha256",
            "policy_sha256",
            "current_native_sha256",
        )
    )


def _upsert_document(connection: sqlite3.Connection, doc: Mapping[str, Any]) -> bool:
    cursor = connection.execute(
        "INSERT INTO documents(document_id,path,kind,semantic_type,title,date,aliases_json,metadata_json,"
        "file_sha256,policy_sha256,current_native_sha256) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(document_id) DO UPDATE SET path=excluded.path,kind=excluded.kind,"
        "semantic_type=excluded.semantic_type,title=excluded.title,date=excluded.date,"
        "aliases_json=excluded.aliases_json,metadata_json=excluded.metadata_json,"
        "file_sha256=excluded.file_sha256,policy_sha256=excluded.policy_sha256,"
        "current_native_sha256=excluded.current_native_sha256 "
        "WHERE documents.path IS NOT excluded.path OR documents.kind IS NOT excluded.kind "
        "OR documents.semantic_type IS NOT excluded.semantic_type OR documents.title IS NOT excluded.title "
        "OR documents.date IS NOT excluded.date OR documents.aliases_json IS NOT excluded.aliases_json "
        "OR documents.metadata_json IS NOT excluded.metadata_json OR documents.file_sha256 IS NOT excluded.file_sha256 "
        "OR documents.policy_sha256 IS NOT excluded.policy_sha256 "
        "OR documents.current_native_sha256 IS NOT excluded.current_native_sha256",
        _document_values(doc),
    )
    return cursor.rowcount != 0


def _replace_relations(
    connection: sqlite3.Connection, doc: Mapping[str, Any], core: Any
) -> None:
    document_id = doc["document_id"]
    for table in ("aliases", "urls", "memberships", "lineage"):
        connection.execute(f"DELETE FROM {table} WHERE document_id=?", (document_id,))
    connection.execute("DELETE FROM links WHERE source_document_id=?", (document_id,))
    connection.executemany(
        "INSERT INTO aliases(document_id,alias,normalized,kind) VALUES(?,?,?,?)",
        [
            (document_id, alias, core.normalize_alias(alias), kind)
            for alias, kind in doc.get("aliases", [])
        ],
    )
    connection.executemany(
        "INSERT INTO urls(document_id,url) VALUES(?,?)",
        [(document_id, url) for url in sorted(set(doc.get("urls", [])))],
    )
    connection.executemany(
        "INSERT INTO memberships(document_id,topic) VALUES(?,?)",
        [(document_id, topic) for topic in sorted(set(doc.get("memberships", [])))],
    )
    connection.executemany(
        "INSERT INTO lineage(document_id,source_document_id) VALUES(?,?)",
        [(document_id, source_id) for source_id in sorted(set(doc.get("lineage", [])))],
    )
    connection.executemany(
        "INSERT INTO links(source_document_id,source_locator_json,target_document_id,destination,anchor,kind) "
        "VALUES(?,?,?,?,?,?)",
        [
            (
                document_id,
                edge["source_locator_json"],
                edge["target_document_id"],
                edge["destination"],
                edge["anchor"],
                edge["kind"],
            )
            for edge in doc.get("links", [])
        ],
    )


def _sync_chunks(
    connection: sqlite3.Connection,
    doc: Mapping[str, Any],
    core: Any,
    *,
    document_changed: bool,
) -> None:
    document_id = doc["document_id"]
    wanted: set[str] = set()
    for chunk in doc.get("chunks", []):
        locator_json = chunk["locator_json"]
        wanted.add(locator_json)
        source_ref_json = chunk["source_ref_json"]
        if not document_changed and source_ref_json is not None:
            existing = connection.execute(
                "SELECT source_ref_json FROM chunks WHERE document_id=? AND locator_json=?",
                (document_id, locator_json),
            ).fetchone()
            if existing is not None and existing[0] is not None:
                try:
                    previous_ref = json.loads(
                        existing[0],
                        object_pairs_hook=_unique_pairs,
                        parse_constant=_reject_constant,
                    )
                    current_ref = json.loads(
                        source_ref_json,
                        object_pairs_hook=_unique_pairs,
                        parse_constant=_reject_constant,
                    )
                    if not core._valid_source_ref(
                        previous_ref
                    ) or not core._valid_source_ref(current_ref):
                        raise ValueError("invalid source ref")
                    current_ref["observed_at"] = previous_ref["observed_at"]
                except Exception:
                    raise IndexFailure("cached_source_ref_invalid") from None
                if current_ref == previous_ref:
                    source_ref_json = existing[0]
        connection.execute(
            "INSERT INTO chunks(document_id,locator_json,role,text,section_sha256,source_ref_json,title,aliases,heading) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(document_id,locator_json) DO UPDATE SET "
            "role=excluded.role,text=excluded.text,section_sha256=excluded.section_sha256,"
            "source_ref_json=excluded.source_ref_json,title=excluded.title,aliases=excluded.aliases,heading=excluded.heading "
            "WHERE chunks.role IS NOT excluded.role "
            "OR chunks.text IS NOT excluded.text OR chunks.section_sha256 IS NOT excluded.section_sha256 "
            "OR chunks.source_ref_json IS NOT excluded.source_ref_json OR chunks.title IS NOT excluded.title "
            "OR chunks.aliases IS NOT excluded.aliases OR chunks.heading IS NOT excluded.heading",
            (
                document_id,
                locator_json,
                chunk["role"],
                chunk["text"],
                chunk["section_sha256"],
                source_ref_json,
                doc["title"],
                doc["aliases_json"],
                _canonical_json(json.loads(locator_json).get("headings", [])),
            ),
        )
    for (locator_json,) in connection.execute(
        "SELECT locator_json FROM chunks WHERE document_id=?", (document_id,)
    ).fetchall():
        if locator_json not in wanted:
            connection.execute(
                "DELETE FROM chunks WHERE document_id=? AND locator_json=?",
                (document_id, locator_json),
            )


def _store_coverage(
    connection: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]
) -> None:
    connection.execute("DELETE FROM coverage")
    for row in rows:
        connection.execute(
            "INSERT INTO coverage(scope,key,status,reason,details_json) VALUES(?,?,?,?,?)",
            (
                row["scope"],
                row["key"],
                row["status"],
                row.get("reason"),
                _canonical_json(row.get("details", {})),
            ),
        )


def _store_native_revision(
    connection: sqlite3.Connection, doc: Mapping[str, Any]
) -> None:
    parsed = doc.get("native_revision")
    if not isinstance(parsed, Mapping):
        return
    connection.execute(
        "INSERT OR IGNORE INTO native_revisions(document_id,normalized_sha256,record_json) VALUES(?,?,?)",
        (doc["document_id"], parsed["normalized_sha256"], parsed["record_json"]),
    )


def _delete_document(connection: sqlite3.Connection, document_id: str) -> None:
    connection.execute("DELETE FROM chunks WHERE document_id=?", (document_id,))
    for table in ("aliases", "urls", "memberships", "lineage"):
        connection.execute(f"DELETE FROM {table} WHERE document_id=?", (document_id,))
    connection.execute("DELETE FROM links WHERE source_document_id=?", (document_id,))
    connection.execute("DELETE FROM documents WHERE document_id=?", (document_id,))


def _validate_alias_collisions(
    docs: Mapping[str, Mapping[str, Any]], core: Any
) -> None:
    owners: dict[str, str] = {}
    paths: dict[str, str] = {}
    for document_id, doc in docs.items():
        if doc.get("path") is not None:
            normalized_path = unicodedata.normalize("NFC", doc["path"]).casefold()
            if normalized_path in paths and paths[normalized_path] != document_id:
                raise IndexFailure("document_path_identity_ambiguous")
            paths[normalized_path] = document_id
        for alias, kind in doc.get("aliases", []):
            if kind == "literal":
                continue
            normalized = core.normalize_alias(alias)
            prior = owners.get(normalized)
            if prior is not None and prior != document_id:
                raise IndexFailure("alias_identity_ambiguous")
            owners[normalized] = document_id


def _source_inventory_stable(
    core: Any, root: str, before: Mapping[str, Any], alias_hash: str | None
) -> bool:
    try:
        if not core.inventory_stable(root, dict(before)):
            return False
        return _alias_file_hash(core, root) == alias_hash
    except Exception:
        return False


def _read_inventory_cache(
    connection: sqlite3.Connection,
    *,
    lease: Any,
    core: Any,
    primary: Any,
    root: str,
    policy_sha256: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    if _table_names(connection) & _INDEX_TABLES != _INDEX_TABLES:
        return None, None, None
    try:
        receipt = read_corpus_receipt(
            connection, lease=lease, core=core, primary=primary
        )
        row = connection.execute(
            "SELECT value FROM metadata WHERE key='vault_inventory_cache'"
        ).fetchone()
        if row is None:
            return None, None, None
        cache = json.loads(
            row[0],
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
        if not isinstance(cache, dict) or set(cache) != {
            "schema",
            "root",
            "release",
            "epoch",
            "policy_sha256",
            "alias_hash",
            "inventory",
        }:
            return None, None, None
        alias_hash = cache["alias_hash"]
        if alias_hash is not None and (
            not isinstance(alias_hash, str) or not _SHA256.fullmatch(alias_hash)
        ):
            return None, None, None
        inventory = cache["inventory"]
        if (
            cache["schema"] != "vault-inventory-cache/1"
            or cache["root"] != root
            or cache["release"] != lease.release
            or cache["epoch"] != lease.epoch
            or cache["policy_sha256"] != policy_sha256
            or receipt["policy_sha256"] != policy_sha256
            or not isinstance(inventory, dict)
            or inventory.get("schema") != core.SCHEMA
            or inventory.get("root") != root
            or not isinstance(inventory.get("files"), list)
        ):
            return None, None, None
        seen: set[str] = set()
        for entry in inventory["files"]:
            if (
                not isinstance(entry, dict)
                or "path" in entry
                or not isinstance(entry.get("path_hash"), str)
                or not _SHA256.fullmatch(entry["path_hash"])
            ):
                return None, None, None
            path = entry["path_hash"]
            digest = entry.get("sha256")
            if path in seen or (digest is not None and not _SHA256.fullmatch(digest)):
                return None, None, None
            seen.add(path)
        return inventory, receipt, alias_hash
    except (IndexFailure, sqlite3.Error, TypeError, ValueError, UnicodeError):
        return None, None, None


def _make_corpus_receipt(
    core: Any,
    lease: Any,
    policy_sha256: str,
    inventory: Mapping[str, Any],
    alias_hash: str | None,
    native_docs: Mapping[str, Mapping[str, Any]],
    native_coverage: list[dict[str, Any]],
    native_signature: Mapping[tuple[str, str], tuple[Any, ...]],
) -> dict[str, Any]:
    membership_snapshot = native_signature[("telegram", "")][6]
    corpus_inputs = {
        "vault": _inventory_stamp(inventory),
        "aliases": alias_hash,
        "sources": lease.sources_json,
        "membership_snapshot_sha256": membership_snapshot,
        "native": [
            [document_id, doc["current_native_sha256"], sorted(doc["memberships"])]
            for document_id, doc in sorted(native_docs.items())
        ],
        "native_coverage": [
            [
                row["scope"],
                row["key"],
                row["status"],
                row.get("reason"),
                row.get("details", {}),
            ]
            for row in sorted(
                native_coverage, key=lambda row: (row["scope"], row["key"])
            )
        ],
        "native_coverage_signature": [
            [source, topic, list(signature)]
            for (source, topic), signature in sorted(native_signature.items())
        ],
    }
    return {
        "schema": core.SCHEMA,
        "release": lease.release,
        "epoch": lease.epoch,
        "policy_sha256": policy_sha256,
        "membership_snapshot_sha256": membership_snapshot,
        "corpus_sha256": _sha256_bytes(
            _canonical_json(corpus_inputs).encode("utf-8")
        ),
    }


def _history_snapshot_sha256(connection: sqlite3.Connection) -> str:
    """Digest of the content-addressed source snapshots that history bindings resolve against."""
    digest = hashlib.sha256()
    for row in connection.execute(
        "SELECT input_digest,payload_json FROM source_snapshots ORDER BY input_digest"
    ):
        digest.update(_canonical_json([row[0], row[1]]).encode("utf-8") + b"\n")
    return digest.hexdigest()


def _inventory_cache_value(
    inventory: Mapping[str, Any],
    lease: Any,
    policy_sha256: str,
    alias_hash: str | None,
) -> str:
    cache_inventory = dict(inventory)
    cache_inventory.pop("_stability", None)
    cache_files = []
    for entry in inventory["files"]:
        cached = dict(entry)
        path = cached.pop("path")
        cached["path_hash"] = _sha256_bytes(path.encode("utf-8"))
        cache_files.append(cached)
    cache_inventory["files"] = cache_files
    return _canonical_json(
        {
            "schema": "vault-inventory-cache/1",
            "root": inventory["root"],
            "release": lease.release,
            "epoch": lease.epoch,
            "policy_sha256": policy_sha256,
            "alias_hash": alias_hash,
            "inventory": cache_inventory,
        }
    )


def _native_sources_stable(
    primary: Any,
    core: Any,
    sources: Any,
    observed_at: str,
    before: Mapping[tuple[str, str], tuple[Any, ...]],
) -> bool:
    try:
        _events, after = _collect_native(primary, core, sources, observed_at)
        return dict(before) == dict(after)
    except Exception:
        return False


def refresh(
    connection: sqlite3.Connection,
    *,
    lease: Any,
    observed_at: str,
    core: Any,
    primary: Any,
) -> dict[str, Any]:
    """Atomically rebuild the current index projection under an active sync lease."""
    _require_core(core)
    root, sources = _require_lease(core, lease, "sync")
    if not callable(getattr(core, "project_document", None)):
        raise IndexFailure("core_project_document_required")
    observed = _timestamp(observed_at)
    _require_database(connection, lease)
    policy_sha256 = _policy_sha256(core, primary)
    try:
        cached_inventory, cached_receipt, cached_alias_hash = _read_inventory_cache(
            connection,
            lease=lease,
            core=core,
            primary=primary,
            root=root,
            policy_sha256=policy_sha256,
        )
        prepared_inventory = None
        prepared_alias = None
        if cached_inventory is not None:
            prepared_inventory = core.inventory(
                root, previous=cached_inventory, include_stability=True
            )
            alias_hash = _alias_file_hash(core, root)
            if alias_hash != cached_alias_hash:
                prepared_alias = _read_alias_file(core, root)
                alias_hash = prepared_alias[1]
            native_docs, native_coverage, native_signature = _prepare_native(
                primary, core, sources, observed, policy_sha256
            )
            current_receipt = _make_corpus_receipt(
                core,
                lease,
                policy_sha256,
                prepared_inventory,
                alias_hash,
                native_docs,
                native_coverage,
                native_signature,
            )
            # A history verdict reads the vault and native corpus (both in the receipt) and the stored source
            # snapshots; it is reusable only while the snapshot set it was computed against is unchanged.
            has_history = connection.execute("SELECT 1 FROM coverage WHERE scope='vault-history-verification' LIMIT 1").fetchone() is not None
            recorded_history = connection.execute(
                "SELECT value FROM metadata WHERE key='history_snapshot_sha256'"
            ).fetchone()
            history_current = not has_history or (
                recorded_history is not None
                and recorded_history[0] == _history_snapshot_sha256(connection)
            )
            if current_receipt == cached_receipt and history_current:
                connection.execute("PRAGMA foreign_keys=ON")
                if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                    raise IndexFailure("index_foreign_keys_unavailable")
                if _source_inventory_stable(
                    core, root, prepared_inventory, alias_hash
                ) and _native_sources_stable(
                    primary, core, sources, observed, native_signature
                ):
                    try:
                        core.require_lease(lease, root, lease.writer)
                    except Exception:
                        raise IndexFailure("active_writer_lease_required") from None
                    counts = {
                        "documents": connection.execute(
                            "SELECT count(*) FROM documents"
                        ).fetchone()[0],
                        "chunks": connection.execute(
                            "SELECT count(*) FROM chunks"
                        ).fetchone()[0],
                        "links": connection.execute(
                            "SELECT count(*) FROM links"
                        ).fetchone()[0],
                        "coverage": connection.execute(
                            "SELECT count(*) FROM coverage"
                        ).fetchone()[0],
                        "native_revisions": connection.execute(
                            "SELECT count(*) FROM native_revisions"
                        ).fetchone()[0],
                    }
                    return {
                        "status": "refreshed",
                        "schema": INDEX_SCHEMA,
                        "release": lease.release,
                        "policy_sha256": policy_sha256,
                        "corpus_receipt": current_receipt,
                        "counts": counts,
                    }
        else:
            native_docs, native_coverage, native_signature = _prepare_native(
                primary, core, sources, observed, policy_sha256
            )

        history_connection = sqlite3.connect(Path(lease.db).as_uri() + "?mode=ro", uri=True)
        try:
            vault_docs, vault_coverage, vault_inventory, alias_hash = _prepare_vault(
                core,
                root,
                policy_sha256,
                observed,
                prepared_inventory=prepared_inventory,
                prepared_alias=prepared_alias,
                # one refresh reads one fixed vault, so each history binding is verified once (see compile._projection_context)
                history_context={"index": sys.modules[__name__], "connection": history_connection, "lease": lease,
                                 "verdicts": {}},
            )
        finally:
            history_connection.close()
    except IndexFailure:
        raise
    except Exception:
        raise IndexFailure("refresh_preparation_failed") from None

    try:
        connection.execute("PRAGMA foreign_keys=ON")
        if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise IndexFailure("index_foreign_keys_unavailable")
        connection.execute("BEGIN IMMEDIATE")
        _create_schema(connection, release=lease.release, policy_sha256=policy_sha256)
        old_ids = {
            row[0] for row in connection.execute("SELECT document_id FROM documents")
        }
        all_docs = {**vault_docs, **native_docs}
        _validate_alias_collisions(all_docs, core)

        for document_id, doc in all_docs.items():
            document_changed = _upsert_document(connection, doc)
            _sync_chunks(connection, doc, core, document_changed=document_changed)
        for document_id, doc in all_docs.items():
            _replace_relations(connection, doc, core)
            _store_native_revision(connection, doc)

        for document_id in old_ids - set(all_docs):
            _delete_document(connection, document_id)

        _store_coverage(connection, [*vault_coverage, *native_coverage])
        corpus_receipt = _make_corpus_receipt(
            core,
            lease,
            policy_sha256,
            vault_inventory,
            alias_hash,
            native_docs,
            native_coverage,
            native_signature,
        )
        connection.execute(
            "INSERT INTO metadata(key,value) VALUES('corpus_receipt',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_canonical_json(corpus_receipt),),
        )
        connection.execute(
            "INSERT INTO metadata(key,value) VALUES('vault_inventory_cache',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (
                _inventory_cache_value(
                    vault_inventory, lease, policy_sha256, alias_hash
                ),
            ),
        )
        connection.execute(
            "INSERT INTO metadata(key,value) VALUES('history_snapshot_sha256',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_history_snapshot_sha256(connection),),
        )
        if not _source_inventory_stable(core, root, vault_inventory, alias_hash):
            raise IndexFailure("vault_source_changed_before_publish")
        if not _native_sources_stable(
            primary, core, sources, observed, native_signature
        ):
            raise IndexFailure("native_source_changed_before_publish")
        core.require_lease(lease, root, lease.writer)
        connection.commit()
    except Exception as exc:
        if connection.in_transaction:
            connection.rollback()
        if isinstance(exc, IndexFailure):
            raise
        if isinstance(exc, sqlite3.Error):
            raise IndexFailure("index_transaction_failed") from None
        raise IndexFailure("refresh_publish_failed") from None

    counts = {
        "documents": connection.execute("SELECT count(*) FROM documents").fetchone()[0],
        "chunks": connection.execute("SELECT count(*) FROM chunks").fetchone()[0],
        "links": connection.execute("SELECT count(*) FROM links").fetchone()[0],
        "coverage": connection.execute("SELECT count(*) FROM coverage").fetchone()[0],
        "native_revisions": connection.execute(
            "SELECT count(*) FROM native_revisions"
        ).fetchone()[0],
    }
    return {
        "status": "refreshed",
        "schema": INDEX_SCHEMA,
        "release": lease.release,
        "policy_sha256": policy_sha256,
        "corpus_receipt": corpus_receipt,
        "counts": counts,
    }


def _snapshot_refs(core: Any, refs: Any) -> list[dict[str, Any]]:
    if not isinstance(refs, list):
        raise IndexFailure("source_refs_invalid")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ref in refs:
        if not isinstance(ref, dict) or not core._valid_source_ref(ref):
            raise IndexFailure("source_ref_invalid")
        canonical = _canonical_json(_safe_json_value(ref))
        if canonical not in seen:
            result.append(json.loads(canonical))
            seen.add(canonical)
    return result


def _ref_sort_key(ref: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        ref.get("document_id", ""),
        _canonical_json(ref.get("locator", {})),
        ref.get("section_sha256", ""),
    )


def _capture_roots(
    core: Any, root: str, refs: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str]]:
    all_refs = list(refs)
    seen = {_canonical_json(ref) for ref in all_refs}
    pending = list(refs)
    parents: dict[str, set[str]] = {}
    while pending:
        ref = pending.pop()
        parents.setdefault(ref["document_id"], set())
        if ref.get("path") is None:
            continue
        path = ref.get("path")
        if not isinstance(path, str):
            continue
        try:
            absolute = core._safe_path(root, path)
            core._reject_symlink_path(root, path)
            raw = Path(absolute).read_bytes()
            if _sha256_bytes(raw) != ref.get("file_sha256"):
                resolution = core.resolve_source_ref(root, ref)
                if resolution.get("resolution") != "resolved":
                    raise IndexFailure("snapshot_source_unavailable")
            text = (
                raw.decode("utf-8") if Path(path).suffix.casefold() == ".md" else None
            )
            metadata, _body = core.parse_note(text) if text is not None else (None, "")
        except IndexFailure:
            raise
        except Exception:
            raise IndexFailure("snapshot_source_unavailable") from None
        if not isinstance(metadata, Mapping):
            continue
        discovered: list[Any] = []
        if metadata.get("type") == "capture":
            try:
                discovered.extend(core.capture_source_refs(dict(metadata)))
            except Exception:
                raise IndexFailure("capture_lineage_invalid") from None
        for nested in discovered:
            parents[ref["document_id"]].add(nested["document_id"])
            key = _canonical_json(_safe_json_value(nested))
            if key not in seen:
                copy = json.loads(key)
                seen.add(key)
                all_refs.append(copy)
                pending.append(copy)
    visiting: set[str] = set()
    resolved: dict[str, set[str]] = {}

    def roots(document_id: str) -> set[str]:
        if document_id in visiting:
            raise IndexFailure("capture_lineage_invalid")
        if document_id not in resolved:
            visiting.add(document_id)
            ancestors = parents[document_id]
            resolved[document_id] = (
                set().union(*(roots(parent) for parent in ancestors))
                if ancestors
                else {document_id}
            )
            visiting.remove(document_id)
        return resolved[document_id]

    source_roots = sorted(set().union(*(roots(ref["document_id"]) for ref in refs)))
    return sorted(all_refs, key=_ref_sort_key), source_roots


def _validate_source_snapshot_payload(
    payload: Any, snapshot_id: str, core: Any
) -> dict[str, Any]:
    if (
        not isinstance(payload, dict)
        or set(payload) != {"input_digest", "source_refs", "context", "consumed"}
        or payload.get("input_digest") != snapshot_id
    ):
        raise IndexFailure("source_snapshot_corrupt")
    refs = payload["source_refs"]
    context = payload["context"]
    consumed = payload["consumed"]
    context_keys = {
        "provided",
        "consumed_native_sha256",
        "consumed_vault_context_sha256",
        "source_closure",
        "source_roots",
    }
    if (
        not isinstance(refs, list)
        or not isinstance(context, dict)
        or set(context) != context_keys
        or not isinstance(consumed, dict)
    ):
        raise IndexFailure("source_snapshot_corrupt")
    closure = context["source_closure"]
    if not isinstance(closure, list):
        raise IndexFailure("source_snapshot_corrupt")
    try:
        normalized_refs = _snapshot_refs(core, refs)
        normalized_closure = _snapshot_refs(core, closure)
    except IndexFailure:
        raise IndexFailure("source_snapshot_corrupt") from None
    if (
        len(normalized_refs) != len(refs)
        or normalized_refs != refs
        or normalized_refs != sorted(normalized_refs, key=_ref_sort_key)
    ):
        raise IndexFailure("source_snapshot_corrupt")
    if (
        len(normalized_closure) != len(closure)
        or normalized_closure != sorted(normalized_closure, key=_ref_sort_key)
        or not {
            _canonical_json(ref) for ref in normalized_refs
        } <= {_canonical_json(ref) for ref in normalized_closure}
    ):
        raise IndexFailure("source_snapshot_corrupt")
    closure_ids = {ref["document_id"] for ref in normalized_closure}
    source_roots = context["source_roots"]
    if (
        not isinstance(source_roots, list)
        or any(not isinstance(value, str) for value in source_roots)
        or source_roots != sorted(set(source_roots))
        or not set(source_roots) <= closure_ids
    ):
        raise IndexFailure("source_snapshot_corrupt")
    native_ids = {
        ref["document_id"] for ref in normalized_closure if ref["path"] is None
    }
    native_pins = context["consumed_native_sha256"]
    if (
        not isinstance(native_pins, dict)
        or set(native_pins) != native_ids
        or any(
            not isinstance(value, str) or not _SHA256.fullmatch(value)
            for value in native_pins.values()
        )
        or consumed != native_pins
    ):
        raise IndexFailure("source_snapshot_corrupt")
    vault_pins = context["consumed_vault_context_sha256"]
    expected_vault_pins = {
        core.input_digest([ref])
        for ref in normalized_closure
        if ref["path"] is not None
    }
    if (
        not isinstance(vault_pins, dict)
        or set(vault_pins) != expected_vault_pins
        or any(
            not isinstance(key, str)
            or not _SHA256.fullmatch(key)
            or not isinstance(value, str)
            or not _SHA256.fullmatch(value)
            for key, value in vault_pins.items()
        )
    ):
        raise IndexFailure("source_snapshot_corrupt")
    try:
        if core.input_digest(normalized_refs, context) != snapshot_id:
            raise IndexFailure("source_snapshot_corrupt")
    except IndexFailure:
        raise
    except Exception:
        raise IndexFailure("source_snapshot_corrupt") from None
    return payload


# One compile-apply snapshots every answered topic twice; projecting the whole vault for each call made a 53-topic
# run take hours (2026-10-25). The projection is reused while the vault inventory and alias file are unchanged.
_SNAPSHOT_VIEWS_CACHE: dict[tuple[str, str], tuple[Any, ...]] = {}


def _snapshot_views(
    core: Any, root: str, refs: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], set[str]]:
    if not any(ref["path"] is not None for ref in refs):
        return {}, {}, {}, set()
    key = (root, _module_sha256(core))
    cached = _SNAPSHOT_VIEWS_CACHE.get(key)
    if cached is not None and _source_inventory_stable(core, root, cached[0], cached[1]):
        return cached[2]
    _SNAPSHOT_VIEWS_CACHE.pop(key, None)
    projection_targets: dict[str, Any] = {}
    try:
        docs, coverage, inventory, alias_hash = _prepare_vault(
            core, root, key[1], None, projection_targets_out=projection_targets
        )
    except IndexFailure:
        raise IndexFailure("snapshot_policy_blocked") from None
    if not _source_inventory_stable(core, root, inventory, alias_hash):
        raise IndexFailure("snapshot_source_changed_before_publish")
    views = _snapshot_view_maps(docs, coverage, inventory)
    _SNAPSHOT_VIEWS_CACHE[key] = (inventory, alias_hash, views, projection_targets)
    return views


def snapshot_projection_targets(core: Any, root: str, refs: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the exact stable target namespace used to compute snapshot context pins."""
    _snapshot_views(core, root, refs)
    cached = _SNAPSHOT_VIEWS_CACHE.get((root, _module_sha256(core)))
    if cached is None:
        return {}
    return {path: {"names": list(value["names"]), "visible_anchors": list(value["visible_anchors"])}
            for path, value in cached[3].items()}


def _snapshot_view_maps(
    docs: dict[str, Any], coverage: list[dict[str, Any]], inventory: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], set[str]]:
    units = {row["key"]: row for row in coverage if row["scope"] == "vault-unit"}
    targets = {
        doc["path"]: {
            "names": [],
            "visible_anchors": sorted(
                {
                    heading
                    for chunk in doc["chunks"]
                    for heading in json.loads(chunk["locator_json"]).get("headings", [])
                }
            ),
        }
        for doc in docs.values()
    }
    paths = {row["path"] for row in inventory["files"]}
    return docs, units, targets, paths


def _resolve_vault_snapshot_ref(
    core: Any,
    root: str,
    ref: dict[str, Any],
    views: tuple,
    recorded_context: dict[str, str] | None,
) -> dict[str, Any]:
    docs, units, targets, paths = views
    try:
        result = core.resolve_source_ref(root, ref)
    except Exception:
        return {"resolution": "revision-unavailable", "text": None}
    doc = docs.get(ref["document_id"])
    if doc is None:
        if ref["path"] in paths or not core.eligibility(ref["path"])[0]:
            raise IndexFailure("snapshot_policy_blocked")
        return {"resolution": "revision-unavailable", "text": None}
    if not core.source_ref_admitted(ref, targets):
        raise IndexFailure("snapshot_policy_blocked")
    if isinstance(result, dict) and result.get("resolution") == "excluded":
        raise IndexFailure("snapshot_policy_blocked")
    if not isinstance(result, dict) or result.get("resolution") != "resolved":
        return {"resolution": "revision-unavailable", "text": None}
    locator = _locator_key(ref["locator"])
    unit = units.get(ref["path"] + "#" + locator)
    if unit is None:
        raise IndexFailure("snapshot_policy_blocked")
    if (
        Path(ref["path"]).suffix.casefold() == ".md"
        and unit["details"].get("projection_status") != "complete"
    ):
        raise IndexFailure("snapshot_policy_blocked")
    if unit["status"] != "text-indexed":
        return {"resolution": "revision-unavailable", "text": None}
    if Path(ref["path"]).suffix.casefold() == ".md":
        context_hash = unit["details"]["reference_context_sha256"]
    else:
        context_hash = _sha256_bytes(
            _canonical_json(
                {"parser": ref["parser"], "kind": ref["locator"]["kind"]}
            ).encode("utf-8")
        )
    if recorded_context is None:
        try:
            _file_read(core, root, ref["path"], ref["file_sha256"])
        except IndexFailure:
            return {"resolution": "revision-unavailable", "text": None}
    elif recorded_context.get(core.input_digest([ref])) != context_hash:
        return {"resolution": "revision-unavailable", "text": None}
    matches = [
        chunk
        for chunk in doc["chunks"]
        if chunk["locator_json"] == locator
        and chunk["section_sha256"] == ref["section_sha256"]
        and chunk["source_ref_json"] is not None
    ]
    if len(matches) != 1:
        return {"resolution": "revision-unavailable", "text": None}
    actual_ref = json.loads(matches[0]["source_ref_json"])
    if any(
        actual_ref[key] != value
        for key, value in ref.items()
        if key not in {"observed_at", "file_sha256"}
    ):
        return {"resolution": "revision-unavailable", "text": None}
    return {
        "resolution": "resolved",
        "text": matches[0]["text"],
        "reference_context_sha256": context_hash,
    }


def _resolve_for_snapshot(
    connection: sqlite3.Connection,
    core: Any,
    root: str,
    refs: list[dict[str, Any]],
    recorded: dict[str, str] | None,
    recorded_vault: dict[str, str] | None,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str]]:
    outcomes: list[dict[str, Any]] = []
    consumed: dict[str, str] = {}
    consumed_vault: dict[str, str] = {}
    views = _snapshot_views(core, root, refs)
    for ref in refs:
        document_id = ref["document_id"]
        if ref["path"] is None:
            if not core.source_ref_admitted(ref, {}):
                raise IndexFailure("snapshot_policy_blocked")
            if recorded is None:
                # a reference names the text it read by section hash, so a post edited after capture still
                # resolves to the stored revision the capture read; the current revision wins when it matches.
                # A document that is no longer indexed (its source was unbound) resolves nothing new.
                current = connection.execute(
                    "SELECT current_native_sha256 FROM documents WHERE document_id=?",
                    (document_id,),
                ).fetchone()
                rows = connection.execute(
                    "SELECT normalized_sha256,record_json FROM native_revisions "
                    "WHERE document_id=? ORDER BY normalized_sha256=? DESC,normalized_sha256",
                    (document_id, current[0] if current else None),
                ).fetchall() if current else []
            else:
                rows = connection.execute(
                    "SELECT normalized_sha256,record_json FROM native_revisions "
                    "WHERE document_id=? AND normalized_sha256=? ORDER BY record_json",
                    (document_id, recorded.get(document_id)),
                ).fetchall()
            matches: list[tuple[str, dict[str, Any], str]] = []
            for normalized_hash, record_json in rows:
                try:
                    record = json.loads(
                        record_json,
                        object_pairs_hook=_unique_pairs,
                        parse_constant=_reject_constant,
                    )
                    canonical = _canonical_json(record)
                except Exception:
                    raise IndexFailure("native_revision_corrupt") from None
                if (
                    canonical != record_json
                    or _sha256_bytes(record_json.encode("utf-8")) != normalized_hash
                ):
                    raise IndexFailure("native_revision_corrupt")
                if record.get("section_sha256") == ref["section_sha256"]:
                    matches.append((normalized_hash, record, record_json))
            if recorded is None:
                # revisions sharing a section hash carry the same text; the first in that fixed order is used
                matches = matches[:1]
            if len(matches) != 1:
                outcomes.append(
                    {
                        "source_ref": ref,
                        "resolution": "revision-unavailable"
                        if not matches
                        else "ambiguous",
                        "text": None,
                        "section_sha256": ref["section_sha256"],
                    }
                )
                continue
            normalized_hash, record, _record_json = matches[0]
            if document_id in consumed and consumed[document_id] != normalized_hash:
                raise IndexFailure("snapshot_native_revision_ambiguous")
            consumed[document_id] = normalized_hash
            metadata_allowed, _reason = _content_admitted(
                core,
                _canonical_json(
                    {key: value for key, value in record.items() if key != "text"}
                ),
            )
            text_allowed = True
            if isinstance(record.get("text"), str):
                text_allowed, _reason = _content_admitted(core, record["text"])
            if not metadata_allowed or not text_allowed:
                result = {"resolution": "excluded", "text": None}
            else:
                result = core.resolve_source_ref(
                    root,
                    ref,
                    {
                        document_id: {
                            "text": record.get("text"),
                            "section_sha256": record.get("section_sha256"),
                        }
                    },
                )
        else:
            result = _resolve_vault_snapshot_ref(core, root, ref, views, recorded_vault)
            if result.get("resolution") == "resolved":
                consumed_vault[core.input_digest([ref])] = result[
                    "reference_context_sha256"
                ]
        if isinstance(result, dict) and result.get("resolution") == "resolved":
            resolved_text = result.get("text")
            if not isinstance(resolved_text, str):
                result = {"resolution": "revision-unavailable", "text": None}
            else:
                allowed, _reason = _content_admitted(core, resolved_text)
                if not allowed:
                    result = {"resolution": "excluded", "text": None}
        if not isinstance(result, dict) or result.get("resolution") != "resolved":
            resolution = result.get("resolution") if isinstance(result, dict) else None
            outcomes.append(
                {
                    "source_ref": ref,
                    "resolution": resolution
                    if isinstance(resolution, str)
                    else "revision-unavailable",
                    "text": None,
                    "section_sha256": ref["section_sha256"],
                }
            )
        else:
            outcomes.append(
                {
                    "source_ref": ref,
                    "resolution": "resolved",
                    "text": result.get("text"),
                    "section_sha256": ref["section_sha256"],
                }
            )
    return (
        outcomes,
        dict(sorted(consumed.items())),
        dict(sorted(consumed_vault.items())),
    )


def _snapshot_outcome_stamp(outcomes: Iterable[Mapping[str, Any]]) -> str:
    return _sha256_bytes(
        _canonical_json(
            [
                {
                    "source_ref": row.get("source_ref"),
                    "resolution": row.get("resolution"),
                    "text": row.get("text"),
                    "section_sha256": row.get("section_sha256"),
                }
                for row in outcomes
            ]
        ).encode("utf-8")
    )


def source_snapshot(
    connection: sqlite3.Connection,
    *,
    lease: Any,
    refs: list[dict[str, Any]],
    context: Any,
    core: Any,
    expected_closure: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist an immutable, content-addressed set of resolved source inputs."""
    _require_core(core)
    root, _sources = _require_lease(core, lease)
    _require_database(connection, lease)
    declared_refs = sorted(_snapshot_refs(core, refs), key=_ref_sort_key)
    source_closure, source_roots = _capture_roots(core, root, declared_refs)
    context_value = _safe_json_value(context)
    recorded_native = None
    if expected_closure is not None:
        if (not isinstance(expected_closure, Mapping)
                or set(expected_closure) != {"source_closure", "source_roots", "consumed_native_sha256"}
                or not isinstance(expected_closure["consumed_native_sha256"], Mapping)
                or any(not isinstance(key, str) or not isinstance(value, str) or not _SHA256.fullmatch(value)
                       for key, value in expected_closure["consumed_native_sha256"].items())):
            raise IndexFailure("snapshot_expected_closure_mismatch")
        if lease.writer == "migration" and lease.maintenance:
            recorded_native = dict(expected_closure["consumed_native_sha256"])
    try:
        connection.execute("BEGIN IMMEDIATE")
        names = _table_names(connection)
        if not {"native_revisions", "source_snapshots"} <= names:
            raise IndexFailure("index_schema_uninitialized")
        outcomes, consumed, consumed_vault = _resolve_for_snapshot(
            connection, core, root, source_closure, recorded_native, None
        )
        if any(row["resolution"] != "resolved" for row in outcomes):
            raise IndexFailure("snapshot_reference_unresolved")
        if expected_closure is not None:
            if (not isinstance(expected_closure, Mapping)
                    or set(expected_closure) != {"source_closure", "source_roots", "consumed_native_sha256"}
                    or core.input_digest(expected_closure["source_closure"]) != core.input_digest(source_closure)
                    or expected_closure["source_roots"] != source_roots
                    or expected_closure["consumed_native_sha256"] != consumed):
                raise IndexFailure("snapshot_expected_closure_mismatch")
            for ref in expected_closure["source_closure"]:
                path = ref.get("path")
                if path is not None and Path(path).suffix.casefold() != ".md":
                    core._reject_symlink_path(root, path)
                    if core._current_hash(core._safe_path(root, path)) != ref["file_sha256"]:
                        raise IndexFailure("snapshot_expected_closure_mismatch")
        post_declared_refs = sorted(_snapshot_refs(core, refs), key=_ref_sort_key)
        post_closure, post_roots = _capture_roots(core, root, post_declared_refs)
        post_outcomes, post_consumed, post_vault = _resolve_for_snapshot(
            connection, core, root, post_closure, recorded_native, None
        )
        if (
            post_declared_refs != declared_refs
            or post_closure != source_closure
            or post_roots != source_roots
            or post_consumed != consumed
            or post_vault != consumed_vault
            or _snapshot_outcome_stamp(post_outcomes)
            != _snapshot_outcome_stamp(outcomes)
        ):
            raise IndexFailure("snapshot_source_changed_before_publish")
        effective_context = {
            "provided": context_value,
            "consumed_native_sha256": consumed,
            "consumed_vault_context_sha256": consumed_vault,
            "source_closure": source_closure,
            "source_roots": source_roots,
        }
        input_digest = core.input_digest(declared_refs, effective_context)
        if not isinstance(input_digest, str) or not _SHA256.fullmatch(input_digest):
            raise IndexFailure("core_input_digest_invalid")
        payload = {
            "input_digest": input_digest,
            "source_refs": declared_refs,
            "context": effective_context,
            "consumed": consumed,
        }
        _validate_source_snapshot_payload(payload, input_digest, core)
        payload_json = _canonical_json(payload)
        existing = connection.execute(
            "SELECT payload_json FROM source_snapshots WHERE input_digest=?",
            (input_digest,),
        ).fetchone()
        if existing is None:
            connection.execute(
                "INSERT INTO source_snapshots(input_digest,payload_json) VALUES(?,?)",
                (input_digest, payload_json),
            )
        else:
            try:
                stored = json.loads(
                    existing[0],
                    object_pairs_hook=_unique_pairs,
                    parse_constant=_reject_constant,
                )
            except Exception:
                raise IndexFailure("source_snapshot_corrupt") from None
            _validate_source_snapshot_payload(stored, input_digest, core)
            # The digest deliberately ignores observation times (observed_at, published_at, ...), so re-snapshotting
            # unchanged inputs from a later prepare carries new times; the first stored payload stays canonical.
            if _canonical_json(core._digest_value(stored)) != _canonical_json(core._digest_value(payload)):
                raise IndexFailure("source_snapshot_corrupt")
            payload = stored
        core.require_lease(lease, root, lease.writer)
        connection.commit()
        return payload
    except Exception as exc:
        if connection.in_transaction:
            connection.rollback()
        if isinstance(exc, IndexFailure):
            raise
        if isinstance(exc, sqlite3.Error):
            raise IndexFailure("source_snapshot_transaction_failed") from None
        raise IndexFailure("source_snapshot_failed") from None


def read_source_snapshot(
    connection: sqlite3.Connection,
    *,
    snapshot_id: str,
    core: Any,
) -> dict[str, Any]:
    """Authenticate immutable provenance without reading current source content."""
    _require_core(core)
    if not isinstance(snapshot_id, str) or not _SHA256.fullmatch(snapshot_id):
        raise IndexFailure("snapshot_id_invalid")
    if not isinstance(connection, sqlite3.Connection) or connection.in_transaction:
        raise IndexFailure("index_connection_invalid")
    try:
        schema_row = connection.execute(
            "SELECT value FROM metadata WHERE key='schema'"
        ).fetchone()
        if schema_row is None or schema_row[0] != INDEX_SCHEMA:
            raise IndexFailure("index_schema_uninitialized")
        row = connection.execute(
            "SELECT payload_json FROM source_snapshots WHERE input_digest=?",
            (snapshot_id,),
        ).fetchone()
        if row is None:
            raise IndexFailure("source_snapshot_missing")
        payload = json.loads(
            row[0], object_pairs_hook=_unique_pairs, parse_constant=_reject_constant
        )
        return _validate_source_snapshot_payload(payload, snapshot_id, core)
    except IndexFailure:
        raise
    except sqlite3.Error:
        raise IndexFailure("source_snapshot_read_failed") from None
    except Exception:
        raise IndexFailure("source_snapshot_corrupt") from None


def resolve_snapshot(
    connection: sqlite3.Connection,
    *,
    vault: str,
    snapshot_id: str,
    core: Any,
) -> dict[str, Any]:
    """Resolve pinned inputs without substituting current native or vault context."""
    if not isinstance(vault, str) or not os.path.isabs(vault):
        raise IndexFailure("vault_root_invalid")
    payload = read_source_snapshot(connection, snapshot_id=snapshot_id, core=core)
    try:
        outcomes, _resolved_pins, _vault_pins = _resolve_for_snapshot(
            connection,
            core,
            vault,
            payload["context"]["source_closure"],
            payload["consumed"],
            payload["context"]["consumed_vault_context_sha256"],
        )
        return {**payload, "results": outcomes}
    except IndexFailure:
        raise
    except Exception:
        raise IndexFailure("source_snapshot_resolution_failed") from None


_HISTORY_VERIFICATION = threading.local()


def verify_history_binding(
    connection: sqlite3.Connection, *, lease: Any, binding: Mapping[str, Any],
    refs: list[dict[str, Any]], core: Any,
) -> str | None:
    """Return an unavailability reason, or None for a currently admitted closure."""
    if getattr(_HISTORY_VERIFICATION, "active", False):
        return "source-closure-unverified"
    _HISTORY_VERIFICATION.active = True
    try:
        root, _sources = _require_lease(core, lease)
        _require_database(connection, lease)
        if (not isinstance(binding, Mapping) or binding.get("status") != "bound"
                or binding.get("verifier_version") != "history-binding/1"
                or binding.get("refs") != refs or not refs):
            return "source-closure-unverified"
        snapshot_id = binding.get("relocated_snapshot_id")
        snapshot = read_source_snapshot(connection, snapshot_id=snapshot_id, core=core)
        names = ("source_closure", "source_roots", "consumed_native_sha256", "consumed_vault_context_sha256")
        if binding.get("closure_pins") != {name: snapshot["context"][name] for name in names}:
            return "source-closure-unverified"
        if core.input_digest(refs) != core.input_digest(snapshot["source_refs"]):
            return "source-closure-unverified"
        closure, roots = _capture_roots(core, root, refs)
        if (core.input_digest(closure) != core.input_digest(snapshot["context"]["source_closure"])
                or sorted(roots) != sorted(snapshot["context"]["source_roots"])):
            return "source-closure-unverified"
        for ref in closure:
            path = ref.get("path")
            if path is None:
                member = connection.execute(
                    "SELECT kind,current_native_sha256 FROM documents WHERE document_id=?",
                    (ref["document_id"],),
                ).fetchone()
                if (member is None or member[0] != ref["document_id"].split("/", 1)[0]
                        or not isinstance(member[1], str) or not _SHA256.fullmatch(member[1])
                        or connection.execute(
                            "SELECT 1 FROM native_revisions WHERE document_id=? AND normalized_sha256=?",
                            (ref["document_id"], member[1]),
                        ).fetchone() is None):
                    return "native-unbound"
            elif Path(path).suffix.casefold() != ".md":
                core._reject_symlink_path(root, path)
                if core._current_hash(core._safe_path(root, path)) != ref["file_sha256"]:
                    return "source-closure-unverified"
        resolved = resolve_snapshot(connection, vault=root, snapshot_id=snapshot_id, core=core)
        outcomes = resolved["results"]
        if (len(outcomes) != len(closure)
                or any(item.get("resolution") != "resolved" for item in outcomes)
                or core.input_digest([item["source_ref"] for item in outcomes]) != core.input_digest(closure)):
            return "source-closure-unverified"
        core.require_lease(lease, root, lease.writer)
        return None
    except (IndexFailure, core.KnowledgeError, sqlite3.Error, OSError, KeyError, TypeError, ValueError):
        return "source-closure-unverified"
    finally:
        _HISTORY_VERIFICATION.active = False
