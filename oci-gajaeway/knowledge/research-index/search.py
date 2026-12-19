#!/usr/bin/env python3
"""Read-only, purpose-aware queries over one authenticated knowledge index."""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import PurePosixPath
import re
import sqlite3
import sys
from typing import Any
from urllib.parse import urlsplit

PURPOSES = frozenset({"overview", "evidence", "operational"})
KINDS = frozenset({"note", "attachment", "telegram", "x"})
TOPICS = frozenset({"crypto", "ai"})
_CANDIDATE_LIMIT = 2000
_COLUMNS = (
    "c.id AS chunk_id,d.document_id,c.locator_json,c.role,c.text,c.section_sha256,"
    "c.source_ref_json,c.aliases AS aliases_text,c.heading AS heading_text,"
    "d.path,d.kind,d.semantic_type,d.title,d.date,d.metadata_json,d.file_sha256"
)


_HUB_LEADERS = 10   # best-matching documents a navigation hub is measured against
_NAMED_MIN = 4      # shortest title/alias that counts as the user naming a note
_KOREAN_PARTICLES = (
    "으로",
    "에서",
    "에게서",
    "한테서",
    "께서",
    "에게",
    "한테",
    "부터",
    "까지",
    "이라도",
    "이랑",
    "이나",
    "처럼",
    "보다",
    "조차",
    "마저",
    "밖에",
    "하고",
    "은",
    "는",
    "이",
    "가",
    "을",
    "를",
    "와",
    "과",
    "의",
    "로",
    "에",
    "도",
    "만",
    "나",
    "랑",
    "께",
)


class SearchFailure(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _rows(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    names = [item[0] for item in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor]


def _date_value(value: str) -> date | datetime:
    if not isinstance(value, str):
        raise ValueError("invalid source date")
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return date.fromisoformat(value)
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("source date needs an offset")
    return parsed.astimezone(timezone.utc)


def _within_date(
    value: str | None, lower: date | datetime | None, upper: date | datetime | None
) -> bool:
    if lower is None and upper is None:
        return True
    if value is None:
        return False
    actual = _date_value(value)
    bound = lower if lower is not None else upper
    if isinstance(bound, datetime) and not isinstance(actual, datetime):
        return False
    if not isinstance(bound, datetime) and isinstance(actual, datetime):
        actual = actual.date()
    return (lower is None or actual >= lower) and (upper is None or actual < upper)


def _literal(value: str) -> str:
    return (
        "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    )


def _native_identifier(query: str) -> str | None:
    if re.fullmatch(r"(?:x/[0-9]+|telegram/-?[0-9]+/[1-9][0-9]*)", query):
        return query
    try:
        value = urlsplit(query)
        if (
            value.scheme not in {"http", "https"}
            or value.username is not None
            or value.password is not None
        ):
            return None
        host = value.hostname
        if host in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}:
            match = re.fullmatch(
                r"/(?:[^/]+/status|i/web/status|i/status)/([0-9]+)/?", value.path
            )
            return "x/" + match[1] if match else None
        if host == "t.me":
            match = re.fullmatch(r"/c/([0-9]+)/([1-9][0-9]*)/?", value.path)
            return "telegram/-100" + match[1] + "/" + match[2] if match else None
    except ValueError:
        return None
    return None


def _role_tier(purpose: str, row: dict[str, Any]) -> int:
    role = row["role"]
    if purpose == "overview":
        if row["semantic_type"] in {"topic", "moc", "index"}:
            return 0 if role in {"summary", "navigation"} else 1
        return 2
    if purpose == "evidence":
        return 0 if role in {"primary", "authored", "source", "operational"} else 2
    if row["semantic_type"] in {"project", "area"} or role == "operational":
        return 0
    return 1 if role in {"authored", "source"} else 2


def _kind(row: dict[str, Any]) -> str:
    if row["kind"] != "vault":
        return row["kind"]
    return (
        "note"
        if PurePosixPath(row["path"]).suffix.casefold() == ".md"
        else "attachment"
    )


def _snippet(text: str | None, terms: list[str]) -> str | None:
    if text is None:
        return None
    folded = text.casefold()
    positions = [position for term in terms if (position := folded.find(term)) >= 0]
    first = max(0, min(positions) - 80) if positions else 0
    last = min(len(text), first + 480)
    return ("…" if first else "") + text[first:last] + ("…" if last < len(text) else "")


def _corroborators(connection: sqlite3.Connection, document_id: str) -> list[str]:
    pending = [document_id]
    visited: set[str] = set()
    leaves: set[str] = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        document = connection.execute(
            "SELECT semantic_type FROM documents WHERE document_id=?", (current,)
        ).fetchone()
        parents = (
            [
                row[0]
                for row in connection.execute(
                    "SELECT source_document_id FROM lineage WHERE document_id=? ORDER BY source_document_id",
                    (current,),
                )
            ]
            if document is not None and document[0] == "capture"
            else []
        )
        if parents:
            pending.extend(parents)
        elif document is not None and document[0] == "capture" and connection.execute(
            "SELECT 1 FROM coverage WHERE scope='vault-lineage' AND key=? AND status='failed'",
            (current[len("vault:"):] if current.startswith("vault:") else current,),
        ).fetchone():
            continue   # a capture whose typed provenance failed corroborates nothing, not even itself
        else:
            leaves.add(current)
    return sorted(leaves)


def _coverage(connection: sqlite3.Connection) -> dict[str, int]:
    """Count coverage records, not whole-file completeness or source read successes."""
    counts = {
        key: 0 for key in ("indexed", "catalogued", "excluded", "failed", "unavailable")
    }
    names = {
        "text-indexed": "indexed",
        "catalogued-only": "catalogued",
        "excluded": "excluded",
        "failed": "failed",
        "unavailable": "unavailable",
    }
    for scope, status, count in connection.execute(
        "SELECT scope,status,count(*) FROM coverage GROUP BY scope,status"
    ):
        if scope in {"telegram", "x:crypto", "x:ai"} and status == "ok":
            continue
        if status not in names:
            raise SearchFailure("coverage_invalid")
        counts[names[status]] += count
    for _document_id, chunk_count in connection.execute(
        "SELECT d.document_id,count(c.id) FROM documents d LEFT JOIN chunks c ON c.document_id=d.document_id WHERE d.kind IN ('telegram','x') GROUP BY d.document_id"
    ):
        counts["indexed" if chunk_count else "catalogued"] += 1
    return counts


def _history_metadata(
    row: dict[str, Any],
    *,
    connection: sqlite3.Connection,
    core: Any,
    index: Any,
    lease: Any,
    cache: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    document_id = row["document_id"]
    if document_id not in cache:
        raw = index._file_read(
            core, lease.vault, row["path"], row["file_sha256"]
        ).decode("utf-8")
        metadata, _body = core.parse_note(raw)
        blocks = core.managed_blocks(raw)
        history = blocks.get("history", {}).get("content", "")
        bindings = metadata.get("history_bindings", {}) if isinstance(metadata, dict) else {}
        revisions = core._revision_entries(history)
        cache[document_id] = {
            "history": history, "bindings": bindings,
            "revisions": {revision["id"]: revision for revision in revisions}, "checked": {},
        }
    locator = json.loads(row["locator_json"])
    revision_id = locator.get("revision_id")
    document = cache[document_id]
    if revision_id not in document["checked"]:
        result = None
        try:
            revision = document["revisions"][revision_id]
            binding = document["bindings"][revision_id]
            refs = core._history_binding_refs(revision, document["history"], document["bindings"])
            if refs is not None and (not refs or index.verify_history_binding(
                    connection, lease=lease, binding=binding, refs=refs, core=core) is None):
                result = {"date_compiled": revision["metadata"]["date_compiled"],
                          "compiled_from": refs, "input_digest": binding["relocated_snapshot_id"]}
        except (core.KnowledgeError, KeyError, TypeError, ValueError):
            pass
        document["checked"][revision_id] = result
    return document["checked"][revision_id]


def search(
    connection: sqlite3.Connection,
    *,
    lease: Any,
    core: Any,
    index: Any,
    primary: Any,
    purpose: str,
    query: str,
    kind: str | None = None,
    source_topics: list[str] | tuple[str, ...] = (),
    source_date_from_inclusive: str | None = None,
    source_date_until_exclusive: str | None = None,
    limit: int = 10,
    include_history: bool = False,
) -> dict[str, Any]:
    """Query the committed cache; the installed launcher owns refresh before querying."""
    if not isinstance(purpose, str) or purpose not in PURPOSES:
        raise SearchFailure("purpose_invalid")
    if not isinstance(query, str) or not query.strip():
        raise SearchFailure("query_invalid")
    if kind is not None and (not isinstance(kind, str) or kind not in KINDS):
        raise SearchFailure("kind_invalid")
    if not isinstance(source_topics, (list, tuple)) or any(
        not isinstance(topic, str) or topic not in TOPICS for topic in source_topics
    ):
        raise SearchFailure("source_topics_invalid")
    if (
        type(limit) is not int
        or not 1 <= limit <= 100
        or type(include_history) is not bool
    ):
        raise SearchFailure("query_options_invalid")
    try:
        lower = (
            _date_value(source_date_from_inclusive)
            if source_date_from_inclusive is not None
            else None
        )
        upper = (
            _date_value(source_date_until_exclusive)
            if source_date_until_exclusive is not None
            else None
        )
        if lower is not None and upper is not None:
            if (
                isinstance(lower, datetime) != isinstance(upper, datetime)
                or lower >= upper
            ):
                raise ValueError("invalid source interval")
    except (TypeError, ValueError, OverflowError):
        raise SearchFailure("source_date_bounds_invalid") from None
    try:
        receipt = index.read_corpus_receipt(
            connection, lease=lease, core=core, primary=primary
        )
        normalized = core.normalize_alias(query)
        terms = list(dict.fromkeys(normalized.split()))
        exact_aliases: dict[str, str] = {}
        for document_id, alias in connection.execute(
            "SELECT document_id,alias FROM aliases WHERE normalized=? ORDER BY document_id,alias",
            (normalized,),
        ):
            exact_aliases.setdefault(document_id, alias)
        exact_ids = {
            row[0]
            for row in connection.execute(
                "SELECT document_id FROM documents WHERE document_id=? OR path=?",
                (query.strip(), query.strip()),
            )
        }
        native_id = _native_identifier(query.strip())
        if native_id is not None:
            exact_ids.add(native_id)
        url_ids = {
            row[0]
            for row in connection.execute(
                "SELECT document_id FROM urls WHERE url=?", (query.strip(),)
            )
        }
        candidates: dict[tuple[str, str | None], dict[str, Any]] = {}
        scores: dict[int, float] = {}
        long_terms = [term for term in terms if len(term) >= 3]
        short_terms = [term for term in terms if len(term) < 3]
        if long_terms:
            expression = " OR ".join(
                '"' + term.replace('"', '""') + '"' for term in long_terms
            )
            hits = connection.execute(
                "SELECT rowid,bm25(chunks_fts,1,5,5,3) FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts,1,5,5,3),rowid LIMIT ?",
                (expression, _CANDIDATE_LIMIT),
            ).fetchall()
            scores = {row[0]: row[1] for row in hits}
            if scores:
                placeholders = ",".join("?" for _ in scores)
                for row in _rows(
                    connection.execute(
                        f"SELECT {_COLUMNS} FROM chunks c JOIN documents d ON d.document_id=c.document_id WHERE c.id IN ({placeholders})",
                        tuple(scores),
                    )
                ):
                    candidates[(row["document_id"], row["locator_json"])] = row
        selected = sorted(exact_ids | url_ids | set(exact_aliases))
        if selected:
            placeholders = ",".join("?" for _ in selected)
            for row in _rows(
                connection.execute(
                    f"SELECT {_COLUMNS} FROM documents d LEFT JOIN chunks c ON c.document_id=d.document_id WHERE d.document_id IN ({placeholders}) ORDER BY d.document_id,c.id LIMIT ?",
                    (*selected, _CANDIDATE_LIMIT),
                )
            ):
                candidates[(row["document_id"], row["locator_json"])] = row
        if short_terms:
            clauses = []
            parameters = []
            for term in short_terms:
                clauses.append(
                    "(c.text LIKE ? ESCAPE '\\' OR d.title LIKE ? ESCAPE '\\' OR c.aliases LIKE ? ESCAPE '\\')"
                )
                parameters.extend([_literal(term)] * 3)
            for row in _rows(
                connection.execute(
                    f"SELECT {_COLUMNS} FROM chunks c JOIN documents d ON d.document_id=c.document_id WHERE "
                    + " OR ".join(clauses)
                    + " ORDER BY c.id LIMIT ?",
                    (*parameters, _CANDIDATE_LIMIT),
                )
            ):
                candidates[(row["document_id"], row["locator_json"])] = row
        catalogue_clauses = ["d.title LIKE ? ESCAPE '\\'" for _term in terms]
        if catalogue_clauses:
            for row in _rows(
                connection.execute(
                    f"SELECT {_COLUMNS} FROM documents d LEFT JOIN chunks c ON c.document_id=d.document_id WHERE c.id IS NULL AND ("
                    + " OR ".join(catalogue_clauses)
                    + ") ORDER BY d.document_id LIMIT ?",
                    (*[_literal(term) for term in terms], _CANDIDATE_LIMIT),
                )
            ):
                candidates[(row["document_id"], None)] = row
        # who holds each normalized title/alias (only the ranking purposes that use the signal pay for it)
        name_owners: dict[str, set[str]] = {}
        names_by_document: dict[str, set[str]] = {}
        if purpose in {"overview", "operational"}:
            for document_id, title in connection.execute(
                "SELECT document_id,title FROM documents WHERE title IS NOT NULL"
            ):
                if title.strip():
                    key = core.normalize_alias(title)
                    name_owners.setdefault(key, set()).add(document_id)
                    names_by_document.setdefault(document_id, set()).add(key)
            for document_id, normalized_alias in connection.execute("SELECT document_id,normalized FROM aliases"):
                name_owners.setdefault(normalized_alias, set()).add(document_id)
                names_by_document.setdefault(document_id, set()).add(normalized_alias)

        def _name_occurs(key: str) -> bool:
            boundary = r"(?=$|[^\w])"
            particle = (
                "(?:" + "|".join(map(re.escape, _KOREAN_PARTICLES)) + ")"
                if key[-1].isalnum()
                else None
            )
            suffix = f"(?:{particle}{boundary}|{boundary})" if particle else boundary
            return re.search(r"(?<!\w)" + re.escape(key) + suffix, normalized) is not None

        named_ids = {
            document_id
            for key, owners in name_owners.items()
            if len(key) >= _NAMED_MIN and len(owners) == 1 and _name_occurs(key)
            for document_id in owners
        }
        if named_ids:
            selected_named = sorted(named_ids)
            for start in range(0, len(selected_named), 500):
                document_ids = selected_named[start : start + 500]
                placeholders = ",".join("?" for _ in document_ids)
                for row in _rows(
                    connection.execute(
                        f"SELECT {_COLUMNS} FROM documents d LEFT JOIN chunks c "
                        "ON c.document_id=d.document_id AND c.id=("
                        "SELECT MIN(first_chunk.id) FROM chunks first_chunk "
                        "WHERE first_chunk.document_id=d.document_id) "
                        f"WHERE d.document_id IN ({placeholders}) ORDER BY d.document_id",
                        document_ids,
                    )
                ):
                    candidates[(row["document_id"], row["locator_json"])] = row

        def _named(row: dict[str, Any]) -> bool:
            """Titles and all indexed aliases name only their unique owner on whole-token matches."""
            document_id = row["document_id"]
            return any(
                len(key) >= _NAMED_MIN
                and _name_occurs(key)
                and name_owners.get(key) == {document_id}
                for key in names_by_document.get(document_id, ())
            )

        memberships: dict[str, list[str]] = {}
        for document_id, topic in connection.execute(
            "SELECT document_id,topic FROM memberships ORDER BY document_id,topic"
        ):
            memberships.setdefault(document_id, []).append(topic)
        history_cache: dict[str, dict[str, Any]] = {}
        def _eligible(row: dict[str, Any]) -> bool:
            """Query filters (history, kind, source topics, publication window), applied before any ranking."""
            if row["role"] == "history" and not include_history:
                return False
            if row["role"] == "history":
                row["_history"] = _history_metadata(row, connection=connection, core=core, index=index,
                                                    lease=lease, cache=history_cache)
                if row["_history"] is None:
                    return False
            if kind is not None and _kind(row) != kind:
                return False
            topics = memberships.get(row["document_id"], [])
            if source_topics and not set(source_topics).intersection(topics):
                return False
            ref = json.loads(row["source_ref_json"]) if row["source_ref_json"] is not None else None
            if ref is not None and not core._valid_source_ref(ref):
                raise SearchFailure("source_ref_invalid")
            return _within_date(ref["published_at"] if ref is not None else row["date"], lower, upper)

        # Navigation hubs: for overview/operational questions, a MOC or index note that links to several of the
        # best-matching documents is the place to start, even when its own text does not repeat the words.
        hub_counts: dict[str, int] = {}
        if purpose in {"overview", "operational"} and candidates:
            def _quick(row: dict[str, Any]) -> tuple:
                text = core.normalize_alias(" ".join(str(row[k] or "") for k in ("text", "title", "aliases_text", "heading_text")))
                return (0 if _named(row) else 1, -sum(term in text for term in terms), scores.get(row["chunk_id"], 0.0), row["document_id"])
            leaders: list[str] = []
            for row in sorted((row for row in candidates.values() if _eligible(row)), key=_quick):
                if row["document_id"] not in leaders:
                    leaders.append(row["document_id"])
                if len(leaders) >= _HUB_LEADERS:
                    break
            placeholders = ",".join("?" for _ in leaders)
            for source_id, linked in connection.execute(
                "SELECT l.source_document_id,count(DISTINCT l.target_document_id) FROM links l "
                "JOIN documents d ON d.document_id=l.source_document_id "
                f"WHERE d.semantic_type IN ('moc','index') AND l.target_document_id IN ({placeholders}) "
                "GROUP BY l.source_document_id",
                tuple(leaders),
            ):
                if linked >= 2:
                    hub_counts[source_id] = linked
            missing = sorted(hub for hub in hub_counts if not any(key[0] == hub for key in candidates))
            for hub in missing:
                for row in _rows(
                    connection.execute(
                        f"SELECT {_COLUMNS} FROM documents d LEFT JOIN chunks c ON c.document_id=d.document_id "
                        "WHERE d.document_id=? ORDER BY c.id LIMIT 1",
                        (hub,),
                    )
                ):
                    if _eligible(row):
                        candidates[(row["document_id"], row["locator_json"])] = row
        filtered = []
        for row in candidates.values():
            if not _eligible(row):
                continue
            if kind is not None and _kind(row) != kind:
                continue
            topics = memberships.get(row["document_id"], [])
            if source_topics and not set(source_topics).intersection(topics):
                continue
            ref = (
                json.loads(row["source_ref_json"])
                if row["source_ref_json"] is not None
                else None
            )
            if ref is not None and not core._valid_source_ref(ref):
                raise SearchFailure("source_ref_invalid")
            published = ref["published_at"] if ref is not None else row["date"]
            if not _within_date(published, lower, upper):
                continue
            document_id = row["document_id"]
            exact = (
                0
                if document_id in exact_ids
                or (document_id in url_ids and row["kind"] != "vault")
                else 1
                if document_id in url_ids or document_id in exact_aliases
                else 2
            )
            searchable = core.normalize_alias(
                " ".join(
                    str(row[key] or "")
                    for key in ("text", "title", "aliases_text", "heading_text")
                )
            )
            matched = sum(term in searchable for term in terms)
            # The user named this note: a unique title or alias appears as a whole token sequence.
            named = purpose in {"overview", "operational"} and _named(row)
            row["_ref"] = ref
            row["_published"] = published
            row["_topics"] = topics
            row["_rank"] = (
                exact,
                -hub_counts.get(document_id, 0),   # overview/operational: the map that gathers the matches first
                0 if named else 1,
                -matched,
                _role_tier(purpose, row),
                scores.get(row["chunk_id"], 0.0),
                document_id,
                row["locator_json"] or "",
            )
            filtered.append(row)
        filtered.sort(key=lambda row: row["_rank"])
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in filtered:
            grouped.setdefault(row["document_id"], []).append(row)
        resolved_history: dict[str, list[dict[str, Any]] | None] = {}
        recorded_snapshots: dict[str, dict[str, Any] | None] = {}

        def recorded_snapshot(snapshot_id: Any) -> dict[str, Any] | None:
            if not isinstance(snapshot_id, str) or not re.fullmatch(
                r"[0-9a-f]{64}", snapshot_id
            ):
                return None
            if snapshot_id not in recorded_snapshots:
                recorded_id = index.recorded_snapshot_id(connection, snapshot_id)
                recorded_snapshots[snapshot_id] = (
                    index.read_source_snapshot(
                        connection, snapshot_id=recorded_id, core=core
                    )
                    if recorded_id is not None
                    else None
                )
            return recorded_snapshots[snapshot_id]

        results = []
        for document_id, chunks in list(grouped.items())[:limit]:
            row = chunks[0]
            metadata = json.loads(row["metadata_json"])
            freshness, reason = index.compilation_state(connection, metadata, core)
            sections = []
            for chunk in chunks:
                source_resolutions = None
                corroboration_ids = None
                date_compiled = metadata.get("date_compiled")
                resolution = (
                    "catalogued-only"
                    if chunk["chunk_id"] is None
                    else "resolved"
                    if chunk["_ref"] is not None
                    else None
                )
                if chunk["role"] == "history":
                    historical = chunk["_history"]
                    date_compiled = historical["date_compiled"]
                    snapshot_id = historical["input_digest"]
                    snapshot = recorded_snapshot(snapshot_id)
                    if snapshot is not None:
                        if core.input_digest(
                            historical["compiled_from"]
                        ) != core.input_digest(snapshot["source_refs"]):
                            raise SearchFailure("historical_provenance_mismatch")
                        corroboration_ids = snapshot["context"].get("source_roots")
                    if snapshot_id not in resolved_history:
                        resolved_history[snapshot_id] = (
                            index.resolve_snapshot(
                                connection,
                                vault=lease.vault,
                                snapshot_id=index.recorded_snapshot_id(connection, snapshot_id),
                                core=core,
                            )["results"]
                            if snapshot is not None
                            else None
                        )
                    source_resolutions = resolved_history[snapshot_id]
                    resolution = (
                        "historical-derived"
                        if source_resolutions is not None
                        else "revision-unavailable"
                    )
                elif chunk["role"] == "summary":
                    snapshot = recorded_snapshot(metadata.get("input_digest"))
                    if snapshot is not None and core.input_digest(
                        metadata.get("compiled_from", [])
                    ) == core.input_digest(snapshot["source_refs"]):
                        corroboration_ids = snapshot["context"].get("source_roots")
                else:
                    corroboration_ids = _corroborators(connection, document_id)
                sections.append(
                    {
                        "role": chunk["role"],
                        "locator": json.loads(chunk["locator_json"])
                        if chunk["locator_json"] is not None
                        else None,
                        "snippet": _snippet(chunk["text"], terms),
                        "section_sha256": chunk["section_sha256"],
                        "source_ref": chunk["_ref"],
                        "resolution": resolution,
                        "date_compiled": date_compiled,
                        "source_resolutions": source_resolutions,
                        "corroboration_ids": corroboration_ids,
                    }
                )
            first = sections[0]
            urls = [
                value[0]
                for value in connection.execute(
                    "SELECT url FROM urls WHERE document_id=? ORDER BY url",
                    (document_id,),
                )
            ]
            results.append(
                {
                    "id": document_id,
                    "path": row["path"],
                    "title": row["title"],
                    "kind": _kind(row),
                    "type": row["semantic_type"],
                    "role": first["role"],
                    "locator": first["locator"],
                    "matched_alias": exact_aliases.get(document_id),
                    "snippet": first["snippet"],
                    "urls": urls,
                    "source_topics": row["_topics"],
                    "published_at": row["_published"],
                    "observed_at": row["_ref"]["observed_at"]
                    if row["_ref"] is not None
                    else None,
                    "date_compiled": first["date_compiled"],
                    "freshness": "historical"
                    if first["role"] == "history"
                    else freshness,
                    "freshness_reason": "recorded-revision"
                    if first["role"] == "history"
                    else reason,
                    "section_sha256": first["section_sha256"],
                    "resolution": first["resolution"],
                    "source_ref": first["source_ref"],
                    "sections": sections,
                    "corroboration_ids": first["corroboration_ids"],
                }
            )
        ambiguous_ids = sorted(set(exact_aliases).intersection(grouped))
        ambiguous = (
            [{"alias": query.strip(), "candidates": ambiguous_ids}]
            if len(ambiguous_ids) > 1
            else []
        )
        coverage = _coverage(connection)
        core.require_lease(lease, lease.vault, lease.writer)
        return {
            "schema": core.SCHEMA,
            "release": lease.release,
            "corpus_receipt": receipt,
            "purpose": purpose,
            "query": query,
            "results": results,
            "ambiguous": ambiguous,
            "coverage": coverage,
        }
    except SearchFailure:
        raise
    except index.IndexFailure as exc:
        raise SearchFailure(exc.code) from None
    except Exception:
        raise SearchFailure("search_failed") from None


if __name__ == "__main__":
    print(
        "Use the installed knowledge search command with its pinned runtime.",
        file=sys.stderr,
    )
    raise SystemExit(2)
