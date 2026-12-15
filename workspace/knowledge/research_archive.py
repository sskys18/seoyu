"""Offline ledger for approved, nonprivate research report references.

The archive stores reference metadata and caller-computed SHA-256 digests only.
It never reads a source, contacts a destination, or sends a report. Delivery is
confirmed only when a caller records an external receipt identifier.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Self
from urllib.parse import urlsplit

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_MAX_REFERENCE_LENGTH = 2048
_MAX_IDENTIFIER_LENGTH = 256


class ArchiveError(ValueError):
    """Base class for invalid archive operations."""


class StaleRevisionError(ArchiveError):
    """Raised when a report revision does not advance the ledger."""


class ConflictingRevisionError(ArchiveError):
    """Raised when an existing report revision is resubmitted differently."""


class DeliveryStateError(ArchiveError):
    """Raised when a delivery transition lacks the required evidence."""


class ConflictingReceiptError(ArchiveError):
    """Raised when a receipt is reused or conflicts with a recorded receipt."""


@dataclass(frozen=True, slots=True)
class ResearchReference:
    report_id: str
    revision: int
    source_reference: str
    source_sha256: str
    delivery_status: str


@dataclass(frozen=True, slots=True)
class DeliveryAttempt:
    report_id: str
    revision: int
    attempt: int
    status: str
    known_failure: bool
    receipt_id: str | None


def _identifier(name: str, value: str, *, maximum: int = _MAX_IDENTIFIER_LENGTH) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > maximum
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ArchiveError(f"{name} must be a bounded, non-empty single-line string")
    return value


def _revision(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ArchiveError("revision must be a positive integer")
    return value


def _source_reference(value: str) -> str:
    value = _identifier("source_reference", value, maximum=_MAX_REFERENCE_LENGTH)
    if "\n" in value or "\r" in value:
        raise ArchiveError("source_reference must be a single-line public reference")

    is_http_url = value[:7].lower() == "http://" or value[:8].lower() == "https://"
    if "://" in value and not is_http_url:
        raise ArchiveError("source_reference must use HTTP or HTTPS URLs")
    if is_http_url:
        try:
            parsed = urlsplit(value)
            hostname = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise ArchiveError("source_reference must be a valid public URL") from exc
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise ArchiveError(
                "source_reference must not contain credentials or query data"
            )
        normalized_host = hostname.lower().rstrip(".")
        if normalized_host == "localhost" or normalized_host.endswith(
            (".localhost", ".local", ".internal")
        ):
            raise ArchiveError("source_reference must not identify a private host")
        try:
            address = ipaddress.ip_address(normalized_host)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ArchiveError("source_reference must not identify a private address")
    return value


def _source_sha256(value: str) -> str:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise ArchiveError("source_sha256 must be the exact lowercase SHA-256 digest")
    return value


def _record(row: sqlite3.Row) -> ResearchReference:
    return ResearchReference(
        report_id=row["report_id"],
        revision=row["revision"],
        source_reference=row["source_reference"],
        source_sha256=row["source_sha256"],
        delivery_status=row["delivery_status"],
    )


def _attempt(row: sqlite3.Row) -> DeliveryAttempt:
    return DeliveryAttempt(
        report_id=row["report_id"],
        revision=row["revision"],
        attempt=row["attempt"],
        status=row["status"],
        known_failure=bool(row["known_failure"]),
        receipt_id=row["receipt_id"],
    )


class ResearchArchive:
    """Append-only, local SQLite ledger for nonprivate research references.

    The caller supplies the exact digest computed from source bytes. Source
    bytes and report bodies are not accepted or stored. Delivery methods only
    record local state; they never invoke a sender or access the network.
    """

    def __init__(self, database: str | Path = ":memory:") -> None:
        self._connection = sqlite3.connect(str(database), isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._closed = False
        self._connection.executescript(
            """CREATE TABLE IF NOT EXISTS research_references (
                    report_id TEXT NOT NULL COLLATE BINARY,
                    revision INTEGER NOT NULL CHECK (revision > 0),
                    source_reference TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL
                        CHECK (length(source_sha256) = 64
                               AND source_sha256 = lower(source_sha256)),
                    delivery_status TEXT NOT NULL
                        CHECK (delivery_status IN ('pending', 'confirmed')),
                    PRIMARY KEY (report_id, revision)
                );
                CREATE TABLE IF NOT EXISTS delivery_attempts (
                    report_id TEXT NOT NULL COLLATE BINARY,
                    revision INTEGER NOT NULL,
                    attempt INTEGER NOT NULL CHECK (attempt > 0),
                    status TEXT NOT NULL
                        CHECK (status IN ('pending', 'failed', 'confirmed')),
                    known_failure INTEGER NOT NULL DEFAULT 0
                        CHECK (known_failure IN (0, 1)),
                    receipt_id TEXT UNIQUE,
                    PRIMARY KEY (report_id, revision, attempt),
                    FOREIGN KEY (report_id, revision)
                        REFERENCES research_references(report_id, revision)
                );
                CREATE INDEX IF NOT EXISTS research_references_pending
                    ON research_references(delivery_status, report_id, revision);
            """
        )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        if self._closed:
            raise RuntimeError("research archive is closed")
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield self._connection
        except BaseException:
            self._connection.rollback()
            raise
        else:
            self._connection.commit()

    def close(self) -> None:
        if not self._closed:
            self._connection.close()
            self._closed = True

    def __enter__(self) -> Self:
        if self._closed:
            raise RuntimeError("research archive is closed")
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def add_reference(
        self,
        report_id: str,
        revision: int,
        source_reference: str,
        source_sha256: str,
        *,
        approved: bool,
        is_private: bool,
    ) -> ResearchReference:
        """Record an explicitly approved, nonprivate source reference.

        Exact repeats are idempotent. A changed record at the same revision
        conflicts, older revisions are stale, and a newer revision is blocked
        until its predecessor has receipt-backed confirmation.
        """
        report_id = _identifier("report_id", report_id)
        revision = _revision(revision)
        source_reference = _source_reference(source_reference)
        source_sha256 = _source_sha256(source_sha256)
        if type(approved) is not bool or type(is_private) is not bool:
            raise ArchiveError("approval and privacy status must be explicit booleans")
        if not approved:
            raise ArchiveError("only explicitly approved references may be archived")
        if is_private:
            raise ArchiveError("private source references may not be archived")

        with self._transaction() as connection:
            existing = connection.execute(
                """SELECT * FROM research_references
                    WHERE report_id = ? AND revision = ?""",
                (report_id, revision),
            ).fetchone()
            if existing is not None:
                same = (
                    existing["source_reference"] == source_reference
                    and existing["source_sha256"] == source_sha256
                )
                if not same:
                    raise ConflictingRevisionError(
                        "report revision already exists with different source metadata"
                    )
                return _record(existing)

            latest = connection.execute(
                """SELECT revision, delivery_status FROM research_references
                    WHERE report_id = ? ORDER BY revision DESC LIMIT 1""",
                (report_id,),
            ).fetchone()
            if latest is not None:
                if revision < latest["revision"]:
                    raise StaleRevisionError("report revision is older than the ledger")
                if revision == latest["revision"]:
                    raise ConflictingRevisionError(
                        "report revision conflicts with the ledger"
                    )
                if latest["delivery_status"] != "confirmed":
                    raise DeliveryStateError(
                        "pending source must be confirmed before advancing its revision"
                    )

            connection.execute(
                """INSERT INTO research_references(
                        report_id, revision, source_reference, source_sha256,
                        delivery_status
                    ) VALUES (?, ?, ?, ?, 'pending')""",
                (report_id, revision, source_reference, source_sha256),
            )
            row = connection.execute(
                """SELECT * FROM research_references
                    WHERE report_id = ? AND revision = ?""",
                (report_id, revision),
            ).fetchone()
            assert row is not None
            return _record(row)

    def get_reference(self, report_id: str, revision: int) -> ResearchReference | None:
        report_id = _identifier("report_id", report_id)
        revision = _revision(revision)
        if self._closed:
            raise RuntimeError("research archive is closed")
        row = self._connection.execute(
            """SELECT * FROM research_references
                WHERE report_id = ? AND revision = ?""",
            (report_id, revision),
        ).fetchone()
        return None if row is None else _record(row)

    def pending_references(self) -> list[ResearchReference]:
        """Return all sources retained pending a delivery receipt."""
        if self._closed:
            raise RuntimeError("research archive is closed")
        rows = self._connection.execute(
            """SELECT * FROM research_references
                WHERE delivery_status = 'pending'
                ORDER BY report_id COLLATE BINARY, revision"""
        ).fetchall()
        return [_record(row) for row in rows]

    def _reference_row(
        self, connection: sqlite3.Connection, report_id: str, revision: int
    ) -> sqlite3.Row:
        row = connection.execute(
            """SELECT * FROM research_references
                WHERE report_id = ? AND revision = ?""",
            (report_id, revision),
        ).fetchone()
        if row is None:
            raise DeliveryStateError("research reference does not exist")
        latest = connection.execute(
            """SELECT revision FROM research_references
                WHERE report_id = ? ORDER BY revision DESC LIMIT 1""",
            (report_id,),
        ).fetchone()
        if latest is None or latest["revision"] != revision:
            raise StaleRevisionError("only the latest report revision may be delivered")
        return row

    def _latest_attempt_row(
        self, connection: sqlite3.Connection, report_id: str, revision: int
    ) -> sqlite3.Row | None:
        return connection.execute(
            """SELECT * FROM delivery_attempts
                WHERE report_id = ? AND revision = ?
                ORDER BY attempt DESC LIMIT 1""",
            (report_id, revision),
        ).fetchone()

    def begin_delivery(self, report_id: str, revision: int) -> DeliveryAttempt:
        """Record the first delivery attempt without sending anything."""
        report_id = _identifier("report_id", report_id)
        revision = _revision(revision)
        with self._transaction() as connection:
            reference = self._reference_row(connection, report_id, revision)
            if reference["delivery_status"] != "pending":
                raise DeliveryStateError(
                    "confirmed references cannot be delivered again"
                )
            latest = self._latest_attempt_row(connection, report_id, revision)
            if latest is not None:
                if latest["status"] == "pending":
                    return _attempt(latest)
                if latest["status"] == "failed":
                    raise DeliveryStateError(
                        "known failure requires explicit retry_delivery"
                    )
                raise DeliveryStateError("reference already has a confirmed delivery")
            connection.execute(
                """INSERT INTO delivery_attempts(
                        report_id, revision, attempt, status, known_failure
                    ) VALUES (?, ?, 1, 'pending', 0)""",
                (report_id, revision),
            )
            row = self._latest_attempt_row(connection, report_id, revision)
            assert row is not None
            return _attempt(row)

    def mark_delivery_failed(
        self,
        report_id: str,
        revision: int,
        attempt: int,
        *,
        known_failure: bool,
    ) -> DeliveryAttempt:
        """Record a positively known failed attempt, never an uncertain one."""
        report_id = _identifier("report_id", report_id)
        revision = _revision(revision)
        attempt = _revision(attempt)
        if type(known_failure) is not bool or not known_failure:
            raise DeliveryStateError(
                "retry is allowed only after an explicit known failure"
            )

        with self._transaction() as connection:
            reference = self._reference_row(connection, report_id, revision)
            if reference["delivery_status"] != "pending":
                raise DeliveryStateError("confirmed references cannot be marked failed")
            row = connection.execute(
                """SELECT * FROM delivery_attempts
                    WHERE report_id = ? AND revision = ? AND attempt = ?""",
                (report_id, revision, attempt),
            ).fetchone()
            if row is None:
                raise DeliveryStateError("delivery attempt does not exist")
            latest = self._latest_attempt_row(connection, report_id, revision)
            assert latest is not None
            if latest["attempt"] != attempt:
                raise StaleRevisionError("only the current delivery attempt may fail")
            if row["status"] == "failed" and row["known_failure"] == 1:
                return _attempt(row)
            if row["status"] != "pending":
                raise DeliveryStateError("only a pending attempt can be marked failed")
            connection.execute(
                """UPDATE delivery_attempts SET status = 'failed', known_failure = 1
                    WHERE report_id = ? AND revision = ? AND attempt = ?""",
                (report_id, revision, attempt),
            )
            failed = self._latest_attempt_row(connection, report_id, revision)
            assert failed is not None
            return _attempt(failed)

    def retry_delivery(self, report_id: str, revision: int) -> DeliveryAttempt:
        """Create a new attempt only after the current attempt's known failure."""
        report_id = _identifier("report_id", report_id)
        revision = _revision(revision)
        with self._transaction() as connection:
            reference = self._reference_row(connection, report_id, revision)
            if reference["delivery_status"] != "pending":
                raise DeliveryStateError("confirmed references cannot be retried")
            latest = self._latest_attempt_row(connection, report_id, revision)
            if (
                latest is None
                or latest["status"] != "failed"
                or not latest["known_failure"]
            ):
                raise DeliveryStateError(
                    "retry requires an explicitly recorded known delivery failure"
                )
            next_attempt = latest["attempt"] + 1
            connection.execute(
                """INSERT INTO delivery_attempts(
                        report_id, revision, attempt, status, known_failure
                    ) VALUES (?, ?, ?, 'pending', 0)""",
                (report_id, revision, next_attempt),
            )
            row = self._latest_attempt_row(connection, report_id, revision)
            assert row is not None
            return _attempt(row)

    def record_delivery_receipt(
        self,
        report_id: str,
        revision: int,
        attempt: int,
        receipt_id: str,
    ) -> ResearchReference:
        """Confirm delivery with a unique, caller-supplied external receipt ID."""
        report_id = _identifier("report_id", report_id)
        revision = _revision(revision)
        attempt = _revision(attempt)
        receipt_id = _identifier("receipt_id", receipt_id)

        with self._transaction() as connection:
            reference = self._reference_row(connection, report_id, revision)
            attempt_row = connection.execute(
                """SELECT * FROM delivery_attempts
                    WHERE report_id = ? AND revision = ? AND attempt = ?""",
                (report_id, revision, attempt),
            ).fetchone()
            if attempt_row is None:
                raise DeliveryStateError("delivery attempt does not exist")
            latest = self._latest_attempt_row(connection, report_id, revision)
            assert latest is not None
            if latest["attempt"] != attempt:
                raise StaleRevisionError(
                    "receipt does not match the current delivery attempt"
                )
            if attempt_row["status"] == "confirmed":
                if attempt_row["receipt_id"] != receipt_id:
                    raise ConflictingReceiptError(
                        "delivery already has a different confirmation receipt"
                    )
                return _record(reference)
            if attempt_row["status"] != "pending":
                raise DeliveryStateError("a failed attempt cannot be confirmed")

            receipt_owner = connection.execute(
                "SELECT report_id, revision, attempt FROM delivery_attempts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if receipt_owner is not None:
                raise ConflictingReceiptError(
                    "receipt ID is already assigned to another attempt"
                )
            connection.execute(
                """UPDATE delivery_attempts
                    SET status = 'confirmed', receipt_id = ?
                    WHERE report_id = ? AND revision = ? AND attempt = ?""",
                (receipt_id, report_id, revision, attempt),
            )
            connection.execute(
                """UPDATE research_references SET delivery_status = 'confirmed'
                    WHERE report_id = ? AND revision = ?""",
                (report_id, revision),
            )
            row = connection.execute(
                """SELECT * FROM research_references
                    WHERE report_id = ? AND revision = ?""",
                (report_id, revision),
            ).fetchone()
            assert row is not None
            return _record(row)

    def delivery_attempts(self, report_id: str, revision: int) -> list[DeliveryAttempt]:
        report_id = _identifier("report_id", report_id)
        revision = _revision(revision)
        if self._closed:
            raise RuntimeError("research archive is closed")
        rows = self._connection.execute(
            """SELECT * FROM delivery_attempts
                WHERE report_id = ? AND revision = ? ORDER BY attempt""",
            (report_id, revision),
        ).fetchall()
        return [_attempt(row) for row in rows]


def source_digest(source: bytes) -> str:
    """Compute a digest for caller-held source bytes without retaining them."""
    if not isinstance(source, bytes):
        raise TypeError("source must be bytes")
    return hashlib.sha256(source).hexdigest()
