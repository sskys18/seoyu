"""Private, reference-only local mail triage handoff.

The module accepts :class:`workspace.mail.history.MailReference` values and
stores only stable source/account/message references and an explicitly chosen
owner-private route. It has no provider integration and never sends mail or
reads credentials or message bodies. The route is an opaque local label; the
caller is responsible for supplying a route that is owner-private.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from workspace.mail.history import MailReference

_IDENTIFIER_LIMIT = 512
_IDEMPOTENCY_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_triage_items (
    source TEXT NOT NULL,
    account_ref TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    history_id TEXT NOT NULL,
    owner_private_route TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('queued', 'claimed', 'settled', 'quarantined')
    ),
    idempotency_key TEXT NOT NULL UNIQUE,
    receipt_id TEXT,
    quarantine_reason TEXT,
    PRIMARY KEY (source, account_ref, thread_id, message_id)
)
"""


class TriageError(RuntimeError):
    """A safe, content-free local triage handoff error."""


class InvalidTriageInput(TriageError):
    """A source, account, reference, route, or receipt is invalid."""


class TriageItemNotFound(TriageError):
    """No queue entry exists for the supplied idempotency key."""


class InvalidTriageState(TriageError):
    """The requested transition is not valid for this queue entry."""


@dataclass(frozen=True, slots=True)
class TriageItem:
    source: str
    account_ref: str
    reference: MailReference
    owner_private_route: str
    status: Literal["queued", "claimed", "settled", "quarantined"]
    idempotency_key: str
    receipt_id: str | None
    quarantine_reason: str | None


def _identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > _IDENTIFIER_LIMIT:
        raise InvalidTriageInput(f"invalid {name}")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise InvalidTriageInput(f"invalid {name}") from None
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise InvalidTriageInput(f"invalid {name}")
    return value


def _optional_identifier(value: object, name: str) -> str | None:
    return None if value is None else _identifier(value, name)


def _reference(value: object) -> MailReference:
    if not isinstance(value, MailReference):
        raise InvalidTriageInput("reference must be a body-free MailReference")
    message_id = _identifier(value.message_id, "message reference")
    thread_id = _optional_identifier(value.thread_id, "thread reference")
    history_id = _identifier(value.history_id, "history reference")
    return MailReference(message_id, thread_id, history_id)


def _identity_key(source: str, account_ref: str, reference: MailReference) -> str:
    value = json.dumps(
        [
            "mail-triage-v1",
            source,
            account_ref,
            reference.thread_id or "",
            reference.message_id,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _connect(database_path: str | Path) -> sqlite3.Connection:
    connection: sqlite3.Connection | None = None
    try:
        path = Path(database_path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            mode = None
        if mode is not None and stat.S_ISLNK(mode):
            raise TriageError("triage database must not be a symlink")
        connection = sqlite3.connect(path, timeout=30)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA synchronous = FULL")
        return connection
    except TriageError:
        if connection is not None:
            connection.close()
        raise
    except (OSError, sqlite3.Error, TypeError, ValueError):
        if connection is not None:
            connection.close()
        raise TriageError("could not open the private local triage database") from None


def _item(row: tuple[object, ...]) -> TriageItem:
    (
        source,
        account_ref,
        thread_id,
        message_id,
        history_id,
        route,
        status,
        idempotency_key,
        receipt_id,
        quarantine_reason,
    ) = row
    return TriageItem(
        source=source,
        account_ref=account_ref,
        reference=MailReference(message_id, thread_id or None, history_id),
        owner_private_route=route,
        status=status,
        idempotency_key=idempotency_key,
        receipt_id=receipt_id,
        quarantine_reason=quarantine_reason,
    )


_SELECT_ITEM = """
SELECT source, account_ref, thread_id, message_id, history_id,
       owner_private_route, status, idempotency_key, receipt_id,
       quarantine_reason
FROM mail_triage_items
"""


def ingest(
    database_path: str | Path,
    *,
    source: str,
    account_ref: str,
    reference: MailReference,
    owner_private_route: str,
) -> TriageItem:
    """Queue one body-free source reference for an explicit private route.

    Re-ingesting the same source/account/thread/message tuple returns the
    original queue record. A conflicting route quarantines that record rather
    than silently redirecting an existing handoff.
    """
    source = _identifier(source, "source")
    account_ref = _identifier(account_ref, "account reference")
    reference = _reference(reference)
    owner_private_route = _identifier(owner_private_route, "owner-private route")
    thread_id = reference.thread_id or ""
    idempotency_key = _identity_key(source, account_ref, reference)

    connection = _connect(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(_SCHEMA)
        existing = connection.execute(
            _SELECT_ITEM + " WHERE source = ? AND account_ref = ? AND thread_id = ? "
            "AND message_id = ?",
            (source, account_ref, thread_id, reference.message_id),
        ).fetchone()
        if existing is None:
            connection.execute(
                "INSERT INTO mail_triage_items "
                "(source, account_ref, thread_id, message_id, history_id, "
                "owner_private_route, status, idempotency_key) "
                "VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)",
                (
                    source,
                    account_ref,
                    thread_id,
                    reference.message_id,
                    reference.history_id,
                    owner_private_route,
                    idempotency_key,
                ),
            )
        elif existing[5] != owner_private_route:
            connection.execute(
                "UPDATE mail_triage_items SET status = 'quarantined', "
                "quarantine_reason = 'route_conflict' "
                "WHERE source = ? AND account_ref = ? AND thread_id = ? "
                "AND message_id = ?",
                (source, account_ref, thread_id, reference.message_id),
            )
        row = connection.execute(
            _SELECT_ITEM + " WHERE source = ? AND account_ref = ? AND thread_id = ? "
            "AND message_id = ?",
            (source, account_ref, thread_id, reference.message_id),
        ).fetchone()
        connection.commit()
        if row is None:
            raise TriageError("could not read the queued triage reference")
        return _item(row)
    except (TriageError, InvalidTriageInput):
        connection.rollback()
        raise
    except sqlite3.Error:
        connection.rollback()
        raise TriageError("could not queue the private triage reference") from None
    finally:
        connection.close()


def claim(database_path: str | Path, *, idempotency_key: str) -> TriageItem | None:
    """Atomically claim a queued item once; never reissue a prior claim."""
    idempotency_key = _identifier(idempotency_key, "idempotency key")
    if not _IDEMPOTENCY_KEY_RE.fullmatch(idempotency_key):
        raise InvalidTriageInput("invalid idempotency key")
    connection = _connect(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(_SCHEMA)
        updated = connection.execute(
            "UPDATE mail_triage_items SET status = 'claimed' "
            "WHERE idempotency_key = ? AND status = 'queued'",
            (idempotency_key,),
        )
        if updated.rowcount != 1:
            connection.commit()
            return None
        row = connection.execute(
            _SELECT_ITEM + " WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        connection.commit()
        if row is None:
            raise TriageError("could not read the claimed triage reference")
        return _item(row)
    except sqlite3.Error:
        connection.rollback()
        raise TriageError("could not claim the private triage reference") from None
    finally:
        connection.close()


def settle(
    database_path: str | Path,
    *,
    idempotency_key: str,
    outcome: Literal["confirmed", "ambiguous"],
    receipt_id: str | None = None,
) -> TriageItem:
    """Settle a claimed item only with a receipt, or quarantine ambiguity.

    This records an external consumer's outcome but does not perform delivery.
    An ambiguous outcome is terminal and cannot be automatically replayed.
    """
    idempotency_key = _identifier(idempotency_key, "idempotency key")
    if not _IDEMPOTENCY_KEY_RE.fullmatch(idempotency_key):
        raise InvalidTriageInput("invalid idempotency key")
    if not isinstance(outcome, str) or outcome not in {"confirmed", "ambiguous"}:
        raise InvalidTriageInput("outcome must be confirmed or ambiguous")
    if outcome == "confirmed":
        receipt_id = _identifier(receipt_id, "receipt reference")
    elif receipt_id is not None:
        raise InvalidTriageInput("ambiguous outcomes cannot carry a receipt")

    connection = _connect(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(_SCHEMA)
        row = connection.execute(
            _SELECT_ITEM + " WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if row is None:
            raise TriageItemNotFound("triage reference was not found")

        status = row[6]
        if status == "claimed":
            if outcome == "confirmed":
                connection.execute(
                    "UPDATE mail_triage_items SET status = 'settled', receipt_id = ? "
                    "WHERE idempotency_key = ? AND status = 'claimed'",
                    (receipt_id, idempotency_key),
                )
            else:
                connection.execute(
                    "UPDATE mail_triage_items SET status = 'quarantined', "
                    "quarantine_reason = 'ambiguous_outcome' "
                    "WHERE idempotency_key = ? AND status = 'claimed'",
                    (idempotency_key,),
                )
        elif status == "settled":
            if outcome != "confirmed" or receipt_id != row[8]:
                connection.execute(
                    "UPDATE mail_triage_items SET status = 'quarantined', "
                    "quarantine_reason = 'settlement_conflict' "
                    "WHERE idempotency_key = ? AND status = 'settled'",
                    (idempotency_key,),
                )
        elif status == "queued":
            raise InvalidTriageState(
                "triage reference must be claimed before settlement"
            )

        updated = connection.execute(
            _SELECT_ITEM + " WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        connection.commit()
        if updated is None:
            raise TriageError("could not read the settled triage reference")
        return _item(updated)
    except (TriageError, InvalidTriageInput):
        connection.rollback()
        raise
    except sqlite3.Error:
        connection.rollback()
        raise TriageError("could not settle the private triage reference") from None
    finally:
        connection.close()
