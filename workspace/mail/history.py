"""Incrementally hand off Gmail inbox message references to a private SQLite inbox.

The caller supplies an already-authenticated Gmail API service. This module
does not activate Gmail push, manage credentials, fetch message bodies, or log
mail content. A new database starts at the mailbox's current history ID, so it
does not import historical mail.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_HISTORY_ID_RE = re.compile(r"^[0-9]+$")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS gmail_history_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    history_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gmail_inbox_messages (
    message_id TEXT PRIMARY KEY,
    thread_id TEXT,
    history_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gmail_pushes (
    push_id TEXT PRIMARY KEY,
    history_id TEXT NOT NULL
);
"""
_SCHEMA_STATEMENTS = tuple(
    statement.strip() for statement in _SCHEMA.split(";") if statement.strip()
)


class MailHistoryError(RuntimeError):
    """A safe, content-free Gmail history polling failure."""


class StaleHistoryError(MailHistoryError):
    """Gmail no longer retains the stored watermark; polling must stop."""


class InvalidHistoryError(MailHistoryError):
    """Gmail returned a history response that cannot be processed safely."""


@dataclass(frozen=True, slots=True)
class MailReference:
    """A body-free pointer suitable for a private local inbox handoff."""

    message_id: str
    thread_id: str | None
    history_id: str


@dataclass(frozen=True, slots=True)
class PollResult:
    """Summary of one committed history poll."""

    initialized: bool
    duplicate_push: bool
    added: int
    history_id: str


def _history_id(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise InvalidHistoryError("Gmail returned an invalid history ID")
    text = str(value)
    if len(text) > 64 or not _HISTORY_ID_RE.fullmatch(text):
        raise InvalidHistoryError("Gmail returned an invalid history ID")
    return str(int(text))


def _safe_identifier(value: Any, name: str, *, optional: bool = False) -> str | None:
    if optional and value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 512:
        raise InvalidHistoryError(f"Gmail returned an invalid {name}")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise InvalidHistoryError(f"Gmail returned an invalid {name}") from None
    return value


def _connect(database_path: str | Path) -> sqlite3.Connection:
    path = Path(database_path)
    connection: sqlite3.Connection | None = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            mode = None
        if mode is not None and stat.S_ISLNK(mode):
            raise MailHistoryError("local inbox database must not be a symlink")
        connection = sqlite3.connect(path, timeout=30)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA synchronous = FULL")
        return connection
    except MailHistoryError:
        if connection is not None:
            connection.close()
        raise
    except (OSError, sqlite3.Error):
        if connection is not None:
            connection.close()
        raise MailHistoryError("could not open the private local inbox") from None


def _status_code(error: Exception) -> int | None:
    for name in ("status_code", "status"):
        try:
            value = getattr(error, name, None)
        except (AttributeError, TypeError, ValueError, RuntimeError, OSError):
            value = None
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    try:
        response = getattr(error, "resp", None)
        value = getattr(response, "status", None)
    except (AttributeError, TypeError, ValueError, RuntimeError, OSError):
        value = None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _execute(request: Any, *, history_request: bool = False) -> Mapping[str, Any]:
    try:
        response = request.execute()
    except Exception as error:
        if isinstance(error, (MemoryError, RecursionError)):
            raise
        status = _status_code(error)
    else:
        if not isinstance(response, Mapping):
            raise InvalidHistoryError("Gmail returned an invalid API response")
        return response
    if history_request and status == 404:
        raise StaleHistoryError(
            "Gmail no longer retains the saved history watermark; polling stopped"
        )
    raise MailHistoryError("Gmail API request failed; mail content was not logged")


def _profile_history_id(api: Any) -> str:
    try:
        request = api.users().getProfile(userId="me")
    except (AttributeError, TypeError, ValueError, RuntimeError, OSError):
        raise MailHistoryError("could not request the Gmail profile") from None
    response = _execute(request)
    return _history_id(response.get("historyId"))


def _history_pages(api: Any, start_history_id: str) -> tuple[list[MailReference], str]:
    token: str | None = None
    seen_tokens: set[str] = set()
    references: list[MailReference] = []
    highest_history_id = start_history_id

    while True:
        arguments: dict[str, Any] = {
            "userId": "me",
            "startHistoryId": start_history_id,
            "historyTypes": ["messageAdded"],
        }
        if token is not None:
            arguments["pageToken"] = token
        try:
            request = api.users().history().list(**arguments)
        except (AttributeError, TypeError, ValueError, RuntimeError, OSError):
            raise MailHistoryError("could not request Gmail history") from None
        page = _execute(request, history_request=True)

        page_history_id = _history_id(page.get("historyId"))
        if int(page_history_id) > int(highest_history_id):
            highest_history_id = page_history_id
        records = page.get("history", [])
        if not isinstance(records, list):
            raise InvalidHistoryError("Gmail returned invalid history records")
        for record in records:
            if not isinstance(record, Mapping):
                raise InvalidHistoryError("Gmail returned an invalid history record")
            record_history_id = _history_id(record.get("id"))
            if int(record_history_id) > int(highest_history_id):
                highest_history_id = record_history_id
            additions = record.get("messagesAdded", [])
            if not isinstance(additions, list):
                raise InvalidHistoryError("Gmail returned invalid added messages")
            for addition in additions:
                if not isinstance(addition, Mapping):
                    raise InvalidHistoryError("Gmail returned an invalid added message")
                message = addition.get("message")
                if not isinstance(message, Mapping):
                    raise InvalidHistoryError(
                        "Gmail returned an invalid message reference"
                    )
                labels = message.get("labelIds")
                if labels is not None:
                    if not isinstance(labels, list) or any(
                        not isinstance(label, str) for label in labels
                    ):
                        raise InvalidHistoryError(
                            "Gmail returned invalid message labels"
                        )
                    if "INBOX" not in labels:
                        continue
                references.append(
                    MailReference(
                        message_id=_safe_identifier(message.get("id"), "message ID"),
                        thread_id=_safe_identifier(
                            message.get("threadId"), "thread ID", optional=True
                        ),
                        history_id=record_history_id,
                    )
                )

        next_token = page.get("nextPageToken")
        if next_token in (None, ""):
            break
        if not isinstance(next_token, str) or len(next_token) > 4096:
            raise InvalidHistoryError("Gmail returned an invalid page token")
        if next_token in seen_tokens:
            raise InvalidHistoryError("Gmail repeated a history page token")
        seen_tokens.add(next_token)
        token = next_token

    return references, highest_history_id


def poll_history(
    api: Any,
    database_path: str | Path,
    *,
    push_history_id: str | int | None = None,
    push_id: str | None = None,
) -> PollResult:
    """Poll Gmail history and atomically store body-free inbox references.

    ``api`` is an already-authenticated Google Gmail API service object. The
    first call records ``getProfile().historyId`` and intentionally imports no
    backlog. Later calls list only changes after the stored watermark. Supply
    Pub/Sub notification IDs to suppress duplicate pushes; credentials and
    push activation remain the caller's responsibility.
    """
    if push_history_id is not None:
        push_history_id = _history_id(push_history_id)
    if push_id is not None:
        push_id = _safe_identifier(push_id, "push ID")

    connection = _connect(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _SCHEMA_STATEMENTS:
            connection.execute(statement)
        row = connection.execute(
            "SELECT history_id FROM gmail_history_state WHERE singleton = 1"
        ).fetchone()
        if row is None:
            baseline = _profile_history_id(api)
            connection.execute(
                "INSERT INTO gmail_history_state (singleton, history_id) VALUES (1, ?)",
                (baseline,),
            )
            connection.commit()
            return PollResult(True, False, 0, baseline)

        watermark = _history_id(row[0])
        if push_id is not None:
            duplicate = connection.execute(
                "SELECT 1 FROM gmail_pushes WHERE push_id = ?", (push_id,)
            ).fetchone()
            if duplicate is not None:
                connection.commit()
                return PollResult(False, True, 0, watermark)

        if push_history_id is not None and int(push_history_id) <= int(watermark):
            if push_id is not None:
                connection.execute(
                    "INSERT INTO gmail_pushes (push_id, history_id) VALUES (?, ?)",
                    (push_id, push_history_id),
                )
            connection.commit()
            return PollResult(False, True, 0, watermark)

        references, observed_history_id = _history_pages(api, watermark)
        added = 0
        for reference in references:
            inserted = connection.execute(
                "INSERT OR IGNORE INTO gmail_inbox_messages "
                "(message_id, thread_id, history_id) VALUES (?, ?, ?)",
                (reference.message_id, reference.thread_id, reference.history_id),
            )
            added += inserted.rowcount

        # Another poller may have advanced the watermark while this one fetched.
        current = connection.execute(
            "SELECT history_id FROM gmail_history_state WHERE singleton = 1"
        ).fetchone()
        committed_history_id = max(
            (
                watermark,
                observed_history_id,
                _history_id(current[0]) if current is not None else watermark,
            ),
            key=int,
        )
        connection.execute(
            "UPDATE gmail_history_state SET history_id = ? WHERE singleton = 1",
            (committed_history_id,),
        )

        if push_id is not None and (
            push_history_id is None or int(push_history_id) <= int(committed_history_id)
        ):
            connection.execute(
                "INSERT OR IGNORE INTO gmail_pushes (push_id, history_id) VALUES (?, ?)",
                (push_id, push_history_id or committed_history_id),
            )
        connection.commit()
        return PollResult(False, False, added, committed_history_id)
    except (MailHistoryError, TypeError, ValueError):
        connection.rollback()
        raise
    except sqlite3.Error:
        connection.rollback()
        raise MailHistoryError("could not update the private local inbox") from None
    finally:
        connection.close()


def read_inbox(
    database_path: str | Path, *, limit: int = 100, offset: int = 0
) -> tuple[MailReference, ...]:
    """Read references in first-seen order, starting at a zero-based offset."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    connection = _connect(database_path)
    try:
        rows = connection.execute(
            "SELECT message_id, thread_id, history_id FROM gmail_inbox_messages "
            "ORDER BY rowid LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return tuple(MailReference(*row) for row in rows)
    except sqlite3.Error:
        raise MailHistoryError("could not read the private local inbox") from None
    finally:
        connection.close()
