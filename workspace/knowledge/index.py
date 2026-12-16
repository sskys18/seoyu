"""A small SQLite full-text index for explicitly granted local documents."""

from __future__ import annotations

import hashlib
import math
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Self

DEFAULT_RESULT_LIMIT = 10
MAX_RESULT_LIMIT = 50
MAX_SNIPPET_CHARS = 240
_SNIPPET_TOKENS = 32


@dataclass(frozen=True, slots=True)
class SearchResult:
    document_id: str
    revision: str
    snippet: str


def _required_text(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _timestamp(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite Unix timestamp")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite Unix timestamp") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite Unix timestamp")
    return result


def _bounded_snippet(value: str) -> str:
    if len(value) <= MAX_SNIPPET_CHARS:
        return value
    return value[: MAX_SNIPPET_CHARS - 1] + "…"


class KnowledgeIndex:
    """Index text supplied by the caller, never read documents from disk.

    A document is stored only when at least one exact principal is explicitly
    supplied. Expiration values are Unix timestamps in seconds. Existing
    indexes can also be opened read-only for search.
    """

    def __init__(
        self, database: str | Path = ":memory:", *, read_only: bool = False
    ) -> None:
        if not isinstance(read_only, bool):
            raise TypeError("read_only must be a boolean")
        if read_only:
            path = Path(database).expanduser().resolve(strict=True)
            self._connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
            self._connection.row_factory = sqlite3.Row
            return

        self._connection = sqlite3.connect(str(database))
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        with self._connection:
            self._connection.execute(
                """CREATE TABLE IF NOT EXISTS documents (
                    document_id TEXT PRIMARY KEY COLLATE BINARY,
                    revision TEXT NOT NULL,
                    body TEXT NOT NULL,
                    expires_at REAL
                )"""
            )
            self._connection.execute(
                """CREATE TABLE IF NOT EXISTS document_acl (
                    document_id TEXT NOT NULL
                        REFERENCES documents(document_id) ON DELETE CASCADE,
                    principal TEXT NOT NULL COLLATE BINARY,
                    PRIMARY KEY (document_id, principal)
                )"""
            )
            self._connection.execute(
                """CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts
                    USING fts5(document_id UNINDEXED, body, tokenize='unicode61')"""
            )
            self._connection.execute(
                """CREATE TRIGGER IF NOT EXISTS documents_fts_insert
                    AFTER INSERT ON documents BEGIN
                        INSERT INTO knowledge_fts(document_id, body)
                        VALUES (new.document_id, new.body);
                    END"""
            )
            self._connection.execute(
                """CREATE TRIGGER IF NOT EXISTS documents_fts_update
                    AFTER UPDATE OF document_id, body ON documents BEGIN
                        DELETE FROM knowledge_fts
                        WHERE document_id = old.document_id;
                        INSERT INTO knowledge_fts(document_id, body)
                        VALUES (new.document_id, new.body);
                    END"""
            )
            self._connection.execute(
                """CREATE TRIGGER IF NOT EXISTS documents_fts_delete
                    AFTER DELETE ON documents BEGIN
                        DELETE FROM knowledge_fts
                        WHERE document_id = old.document_id;
                    END"""
            )

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def index_document(
        self,
        document_id: str,
        content: str,
        *,
        principals: Iterable[str],
        expires_at: float | None = None,
    ) -> str:
        """Insert or replace caller-provided text and its complete ACL.

        The returned revision is the SHA-256 digest of the exact UTF-8 content,
        so identical content has the same revision across updates and restarts.
        """
        document_id = _required_text("document_id", document_id)
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be a non-empty string")
        if not principals or isinstance(principals, (str, bytes)):
            raise ValueError("principals must be an iterable of exact identities")
        try:
            granted = sorted({_required_text("principal", item) for item in principals})
        except TypeError as exc:
            raise ValueError(
                "principals must be an iterable of exact identities"
            ) from exc
        if not granted:
            raise ValueError("at least one principal must be explicitly granted")

        expiry = None if expires_at is None else _timestamp("expires_at", expires_at)
        revision = hashlib.sha256(content.encode("utf-8")).hexdigest()
        with self._connection:
            self._connection.execute(
                """INSERT INTO documents(document_id, revision, body, expires_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(document_id) DO UPDATE SET
                        revision = excluded.revision,
                        body = excluded.body,
                        expires_at = excluded.expires_at""",
                (document_id, revision, content, expiry),
            )
            self._connection.execute(
                "DELETE FROM document_acl WHERE document_id = ?", (document_id,)
            )
            self._connection.executemany(
                "INSERT INTO document_acl(document_id, principal) VALUES (?, ?)",
                ((document_id, principal) for principal in granted),
            )
        return revision

    def search(
        self,
        query: str,
        principal: str,
        *,
        limit: int = DEFAULT_RESULT_LIMIT,
        now: float | None = None,
    ) -> list[SearchResult]:
        """Return bounded snippets only for documents granted to this principal."""
        query = _required_text("query", query)
        principal = _required_text("principal", principal)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        if limit == 0:
            return []
        result_limit = min(limit, MAX_RESULT_LIMIT)
        instant = time.time() if now is None else _timestamp("now", now)

        with self._connection:
            rows = self._connection.execute(
                """SELECT d.document_id, d.revision,
                          snippet(knowledge_fts, 1, '', '', '…', ?) AS snippet
                    FROM knowledge_fts
                    JOIN documents AS d
                      ON d.document_id = knowledge_fts.document_id
                    JOIN document_acl AS acl
                      ON acl.document_id = d.document_id
                     AND acl.principal = ?
                    WHERE knowledge_fts MATCH ?
                      AND (d.expires_at IS NULL OR d.expires_at > ?)
                    ORDER BY bm25(knowledge_fts), d.document_id COLLATE BINARY
                    LIMIT ?""",
                (_SNIPPET_TOKENS, principal, query, instant, result_limit),
            ).fetchall()
        return [
            SearchResult(
                document_id=row["document_id"],
                revision=row["revision"],
                snippet=_bounded_snippet(row["snippet"]),
            )
            for row in rows
        ]

    def revoke(self, document_id: str, principal: str) -> bool:
        """Revoke one exact principal, purging the document when none remain."""
        document_id = _required_text("document_id", document_id)
        principal = _required_text("principal", principal)
        with self._connection:
            result = self._connection.execute(
                "DELETE FROM document_acl WHERE document_id = ? AND principal = ?",
                (document_id, principal),
            )
            revoked = result.rowcount > 0
            if revoked:
                remaining = self._connection.execute(
                    "SELECT 1 FROM document_acl WHERE document_id = ? LIMIT 1",
                    (document_id,),
                ).fetchone()
                if remaining is None:
                    self._connection.execute(
                        "DELETE FROM documents WHERE document_id = ?", (document_id,)
                    )
        return revoked

    def withdraw(self, document_id: str) -> bool:
        """Withdraw and physically remove a document and its full-text entry."""
        document_id = _required_text("document_id", document_id)
        with self._connection:
            result = self._connection.execute(
                "DELETE FROM documents WHERE document_id = ?", (document_id,)
            )
        return result.rowcount > 0

    def purge_expired(self, *, now: float | None = None) -> int:
        """Physically remove documents whose expiration is at or before now."""
        instant = time.time() if now is None else _timestamp("now", now)
        with self._connection:
            result = self._connection.execute(
                "DELETE FROM documents WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (instant,),
            )
        return result.rowcount
