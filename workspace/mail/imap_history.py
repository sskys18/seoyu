"""Incrementally hand off body-free IMAP UID references to SQLite.

The caller supplies an already-authenticated ``imaplib``-compatible client.
The first poll records the selected folder's UIDNEXT baseline without searching
older mail. Later polls use read-only UID SEARCH over only the newly assigned UID
range. This module never fetches messages, changes flags, or manages credentials.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_MAX_IMAP_NUMBER = 4_294_967_295
_NUMBER_RE = re.compile(r"^[0-9]+$")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS imap_history_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    account_id TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL,
    last_uid INTEGER NOT NULL CHECK (last_uid >= 0)
);
CREATE TABLE IF NOT EXISTS imap_inbox_messages (
    uidvalidity INTEGER NOT NULL,
    uid INTEGER NOT NULL CHECK (uid > 0),
    PRIMARY KEY (uidvalidity, uid)
);
"""
_SCHEMA_STATEMENTS = tuple(
    statement.strip() for statement in _SCHEMA.split(";") if statement.strip()
)


class ImapHistoryError(RuntimeError):
    """A safe, content-free IMAP polling failure."""


class MissingUIDValidityError(ImapHistoryError):
    """The selected folder did not provide the UIDVALIDITY required to poll."""


class MissingUIDNextError(ImapHistoryError):
    """The selected folder did not provide the UIDNEXT required to poll."""


class UIDValidityChangedError(ImapHistoryError):
    """The selected folder has been recreated; polling must stop."""


class AccountBindingError(ImapHistoryError):
    """The database is already bound to a different account or folder."""


class InvalidImapResponseError(ImapHistoryError):
    """The server returned metadata or UIDs that cannot be used safely."""


@dataclass(frozen=True, slots=True)
class ImapReference:
    """A body-free pointer to one message in its account and selected folder."""

    account_id: str
    mailbox: str
    uidvalidity: int
    uid: int


@dataclass(frozen=True, slots=True)
class ImapPollResult:
    """Summary of one committed IMAP poll."""

    initialized: bool
    added: int
    uidvalidity: int
    last_uid: int


def _identity(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError(
            f"{name} must be a non-empty string of at most 1024 characters"
        )
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise ValueError(f"{name} must be valid UTF-8") from None
    if "\x00" in value or "\r" in value or "\n" in value:
        raise ValueError(f"{name} contains an invalid control character")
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
            raise ImapHistoryError("local IMAP database must not be a symlink")
        connection = sqlite3.connect(path, timeout=30)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA synchronous = FULL")
        return connection
    except ImapHistoryError:
        if connection is not None:
            connection.close()
        raise
    except (OSError, sqlite3.Error):
        if connection is not None:
            connection.close()
        raise ImapHistoryError("could not open the private IMAP database") from None


def _ok(status: Any) -> bool:
    if isinstance(status, bytes):
        try:
            status = status.decode("ascii")
        except UnicodeDecodeError:
            return False
    return isinstance(status, str) and status.upper() == "OK"


def _response_number(client: Any, name: str) -> int:
    try:
        response = client.response(name)
    except Exception as error:
        if isinstance(error, (MemoryError, RecursionError)):
            raise
        raise ImapHistoryError("could not read selected-folder metadata") from None

    missing_error = (
        MissingUIDValidityError if name == "UIDVALIDITY" else MissingUIDNextError
    )
    if not isinstance(response, tuple) or len(response) != 2:
        raise InvalidImapResponseError("IMAP returned invalid selected-folder metadata")
    response_name, values = response
    if isinstance(response_name, bytes):
        try:
            response_name = response_name.decode("ascii")
        except UnicodeDecodeError:
            response_name = ""
    if not isinstance(response_name, str) or response_name.upper() != name:
        raise missing_error(f"selected folder is missing {name}; polling stopped")
    if values is None:
        raise missing_error(f"selected folder is missing {name}; polling stopped")
    if isinstance(values, (bytes, str)):
        values = [values]
    if not isinstance(values, (list, tuple)) or len(values) != 1 or values[0] is None:
        raise missing_error(f"selected folder is missing {name}; polling stopped")

    value = values[0]
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            raise InvalidImapResponseError(
                "IMAP returned invalid selected-folder metadata"
            ) from None
    if not isinstance(value, str) or len(value) > 10 or not _NUMBER_RE.fullmatch(value):
        raise InvalidImapResponseError("IMAP returned invalid selected-folder metadata")
    number = int(value)
    if number < 1 or number > _MAX_IMAP_NUMBER:
        raise InvalidImapResponseError("IMAP returned invalid selected-folder metadata")
    return number


def _select_readonly(client: Any, mailbox: str) -> tuple[int, int]:
    try:
        response = client.select(mailbox, readonly=True)
    except Exception as error:
        if isinstance(error, (MemoryError, RecursionError)):
            raise
        raise ImapHistoryError("could not select the IMAP folder read-only") from None
    if not isinstance(response, tuple) or not response or not _ok(response[0]):
        raise ImapHistoryError("could not select the IMAP folder read-only")
    uidvalidity = _response_number(client, "UIDVALIDITY")
    uidnext = _response_number(client, "UIDNEXT")
    return uidvalidity, uidnext


def _search_uids(client: Any, first_uid: int, last_uid: int) -> tuple[int, ...]:
    try:
        status, data = client.uid("SEARCH", None, "UID", f"{first_uid}:{last_uid}")
    except Exception as error:
        if isinstance(error, (MemoryError, RecursionError)):
            raise
        raise ImapHistoryError("IMAP UID SEARCH failed") from None
    if not _ok(status):
        raise ImapHistoryError("IMAP UID SEARCH failed")
    if data is None:
        return ()
    if not isinstance(data, (list, tuple)) or len(data) != 1:
        raise InvalidImapResponseError("IMAP returned invalid UID SEARCH results")
    result = data[0]
    if result is None or result == b"" or result == "":
        return ()
    if isinstance(result, bytes):
        try:
            result = result.decode("ascii")
        except UnicodeDecodeError:
            raise InvalidImapResponseError(
                "IMAP returned invalid UID SEARCH results"
            ) from None
    if not isinstance(result, str):
        raise InvalidImapResponseError("IMAP returned invalid UID SEARCH results")

    uids: set[int] = set()
    for token in result.split():
        if len(token) > 10 or not _NUMBER_RE.fullmatch(token):
            raise InvalidImapResponseError("IMAP returned invalid UID SEARCH results")
        uid = int(token)
        if uid < first_uid or uid > last_uid or uid > _MAX_IMAP_NUMBER:
            raise InvalidImapResponseError("IMAP returned an out-of-range UID")
        uids.add(uid)
    return tuple(sorted(uids))


def poll_imap_history(
    client: Any,
    database_path: str | Path,
    *,
    account_id: str,
    mailbox: str = "INBOX",
) -> ImapPollResult:
    """Poll newly assigned UIDs using an injected authenticated client.

    A database binds to one account and mailbox. A new database starts at
    ``UIDNEXT - 1`` without searching historical UIDs. Subsequent calls search
    only the unseen UID range; a missing or changed UIDVALIDITY blocks polling
    rather than risking references to a different mailbox incarnation.
    """
    account_id = _identity(account_id, "account_id")
    mailbox = _identity(mailbox, "mailbox")
    connection = _connect(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _SCHEMA_STATEMENTS:
            connection.execute(statement)

        row = connection.execute(
            "SELECT account_id, mailbox, uidvalidity, last_uid "
            "FROM imap_history_state WHERE singleton = 1"
        ).fetchone()
        if row is not None:
            if row[0] != account_id:
                raise AccountBindingError(
                    "IMAP database is bound to a different account"
                )
            if row[1] != mailbox:
                raise AccountBindingError(
                    "IMAP database is bound to a different mailbox"
                )

        uidvalidity, uidnext = _select_readonly(client, mailbox)
        latest_uid = uidnext - 1
        if row is None:
            connection.execute(
                "INSERT INTO imap_history_state "
                "(singleton, account_id, mailbox, uidvalidity, last_uid) "
                "VALUES (1, ?, ?, ?, ?)",
                (account_id, mailbox, uidvalidity, latest_uid),
            )
            connection.commit()
            return ImapPollResult(True, 0, uidvalidity, latest_uid)

        stored_uidvalidity, last_uid = row[2], row[3]
        if (
            not isinstance(stored_uidvalidity, int)
            or not 1 <= stored_uidvalidity <= _MAX_IMAP_NUMBER
            or not isinstance(last_uid, int)
            or not 0 <= last_uid <= _MAX_IMAP_NUMBER
        ):
            raise InvalidImapResponseError("stored IMAP polling state is invalid")
        if uidvalidity != stored_uidvalidity:
            raise UIDValidityChangedError(
                "selected folder UIDVALIDITY changed; polling stopped"
            )
        if latest_uid < last_uid:
            raise InvalidImapResponseError("selected folder UIDNEXT moved backwards")

        uids = ()
        if latest_uid > last_uid:
            uids = _search_uids(client, last_uid + 1, latest_uid)
        added = 0
        for uid in uids:
            inserted = connection.execute(
                "INSERT OR IGNORE INTO imap_inbox_messages (uidvalidity, uid) "
                "VALUES (?, ?)",
                (uidvalidity, uid),
            )
            added += inserted.rowcount
        connection.execute(
            "UPDATE imap_history_state SET last_uid = ? WHERE singleton = 1",
            (latest_uid,),
        )
        connection.commit()
        return ImapPollResult(False, added, uidvalidity, latest_uid)
    except ImapHistoryError:
        connection.rollback()
        raise
    except sqlite3.Error:
        connection.rollback()
        raise ImapHistoryError("could not update the private IMAP database") from None
    finally:
        connection.close()


def read_imap_inbox(
    database_path: str | Path,
    *,
    account_id: str,
    mailbox: str = "INBOX",
    limit: int = 100,
    offset: int = 0,
) -> tuple[ImapReference, ...]:
    """Read references in first-seen order, starting at a zero-based offset."""
    account_id = _identity(account_id, "account_id")
    mailbox = _identity(mailbox, "mailbox")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a nonnegative integer")

    connection = _connect(database_path)
    try:
        has_state = connection.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type = 'table' AND name = 'imap_history_state'"
        ).fetchone()
        if has_state is None:
            return ()
        state = connection.execute(
            "SELECT account_id, mailbox FROM imap_history_state WHERE singleton = 1"
        ).fetchone()
        if state is None:
            return ()
        if state[0] != account_id:
            raise AccountBindingError("IMAP database is bound to a different account")
        if state[1] != mailbox:
            raise AccountBindingError("IMAP database is bound to a different mailbox")
        rows = connection.execute(
            "SELECT uidvalidity, uid FROM imap_inbox_messages "
            "ORDER BY rowid LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return tuple(
            ImapReference(account_id, mailbox, uidvalidity, uid)
            for uidvalidity, uid in rows
        )
    except ImapHistoryError:
        raise
    except sqlite3.Error:
        raise ImapHistoryError("could not read the private IMAP database") from None
    finally:
        connection.close()
