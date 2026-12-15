"""Durable, at-most-once dispatch for scheduled Mac workflows.

This module records a dispatch attempt before calling workflow code. It does not
install launch agents or start processes. An unresolved attempt is never retried:
only an explicit receipt proves success or failure.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_WORKFLOW_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_DATABASE_NAME = "dispatch.sqlite3"
_DATABASE_MODE = 0o600
_DIRECTORY_MODE = 0o700

DispatchStatus = Literal["not_due", "expired", "success", "failure", "unknown"]


class DispatchError(Exception):
    """A safe-to-display error raised when dispatch state cannot be trusted."""


@dataclass(frozen=True)
class Receipt:
    """Explicit evidence that a workflow succeeded or failed."""

    receipt_id: str
    outcome: Literal["success", "failure"]
    failure_code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.receipt_id, str) or not _TOKEN_RE.fullmatch(
            self.receipt_id
        ):
            raise ValueError("receipt_id must be a short identifier")
        if self.outcome == "success":
            if self.failure_code is not None:
                raise ValueError("successful receipts cannot have a failure_code")
        elif self.outcome == "failure":
            if not isinstance(self.failure_code, str) or not _TOKEN_RE.fullmatch(
                self.failure_code
            ):
                raise ValueError("failed receipts require a short failure_code")
        else:
            raise ValueError("receipt outcome must be success or failure")


@dataclass(frozen=True)
class DispatchResult:
    workflow: str
    scheduled_at: datetime | None
    status: DispatchStatus
    receipt_id: str | None = None
    failure_code: str | None = None


class DispatchStore:
    """SQLite once-marker store inside a private directory."""

    def __init__(self, state_dir: str | os.PathLike[str]) -> None:
        self.directory = Path(state_dir)
        self.database = self.directory / _DATABASE_NAME
        self._secure_paths()
        connection = self._connect()
        try:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS dispatch_once (
                    workflow TEXT NOT NULL,
                    slot_us INTEGER NOT NULL,
                    state TEXT NOT NULL CHECK (
                        state IN ('running', 'success', 'failure', 'unknown')
                    ),
                    receipt_id TEXT,
                    failure_code TEXT,
                    PRIMARY KEY (workflow, slot_us),
                    CHECK (
                        (state IN ('success', 'failure') AND
                         receipt_id IS NOT NULL)
                        OR
                        (state IN ('running', 'unknown') AND
                         receipt_id IS NULL AND failure_code IS NULL)
                    ),
                    CHECK (state != 'success' OR failure_code IS NULL),
                    CHECK (state != 'failure' OR failure_code IS NOT NULL)
                )"""
            )
        except sqlite3.Error as exc:
            raise DispatchError("cannot initialize dispatch database") from exc
        finally:
            connection.close()
        self._secure_paths()

    def _secure_paths(self) -> None:
        try:
            created = False
            try:
                self.directory.mkdir(mode=_DIRECTORY_MODE, parents=True, exist_ok=False)
                created = True
            except FileExistsError:
                pass
            directory_info = self.directory.lstat()
            if not stat.S_ISDIR(directory_info.st_mode):
                raise DispatchError("dispatch state path must be a real directory")
            if created:
                os.chmod(self.directory, _DIRECTORY_MODE)
            elif stat.S_IMODE(directory_info.st_mode) != _DIRECTORY_MODE:
                raise DispatchError(
                    "existing dispatch state directory must be mode 0700"
                )

            try:
                database_info = self.database.lstat()
            except FileNotFoundError:
                return
            if not stat.S_ISREG(database_info.st_mode):
                raise DispatchError("dispatch database must be a regular file")
            os.chmod(self.database, _DATABASE_MODE)
        except DispatchError:
            raise
        except OSError as exc:
            raise DispatchError("cannot secure dispatch state directory") from exc

    def _connect(self) -> sqlite3.Connection:
        self._secure_paths()
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                self.database, timeout=30.0, isolation_level=None
            )
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA synchronous = FULL")
            os.chmod(self.database, _DATABASE_MODE)
            return connection
        except (OSError, sqlite3.Error) as exc:
            if connection is not None:
                connection.close()
            raise DispatchError("cannot open dispatch database") from exc

    def _claim(
        self, workflow: str, slot_us: int
    ) -> tuple[str, str | None, str | None] | None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """INSERT OR IGNORE INTO dispatch_once
                   (workflow, slot_us, state)
                   VALUES (?, ?, 'running')""",
                (workflow, slot_us),
            )
            if cursor.rowcount == 1:
                connection.commit()
                return None
            row = connection.execute(
                """SELECT state, receipt_id, failure_code
                   FROM dispatch_once WHERE workflow = ? AND slot_us = ?""",
                (workflow, slot_us),
            ).fetchone()
            connection.commit()
            if row is None:
                raise DispatchError("dispatch marker could not be read")
            return row
        except DispatchError:
            connection.rollback()
            raise
        except sqlite3.Error as exc:
            connection.rollback()
            raise DispatchError("cannot claim dispatch slot") from exc
        finally:
            connection.close()

    def _settle(
        self,
        workflow: str,
        slot_us: int,
        state: Literal["success", "failure", "unknown"],
        receipt_id: str | None = None,
        failure_code: str | None = None,
    ) -> None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """UPDATE dispatch_once
                   SET state = ?, receipt_id = ?, failure_code = ?
                   WHERE workflow = ? AND slot_us = ? AND state = 'running'""",
                (state, receipt_id, failure_code, workflow, slot_us),
            )
            if cursor.rowcount != 1:
                raise DispatchError("dispatch marker could not be settled")
            connection.commit()
        except DispatchError:
            connection.rollback()
            raise
        except sqlite3.Error as exc:
            connection.rollback()
            raise DispatchError("cannot settle dispatch marker") from exc
        finally:
            connection.close()


def _microseconds(value: datetime) -> int:
    delta = value.astimezone(UTC) - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _require_datetime(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{field} must be a timezone-aware datetime")
    if value.utcoffset() is None:
        raise ValueError(f"{field} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _duration_microseconds(value: timedelta, field: str, *, allow_zero: bool) -> int:
    if not isinstance(value, timedelta):
        raise TypeError(f"{field} must be a timedelta")
    result = (value.days * 86_400 + value.seconds) * 1_000_000 + value.microseconds
    if result < 0 or (result == 0 and not allow_zero):
        requirement = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{field} must be {requirement}")
    return result


def dispatch_slot(
    store: DispatchStore,
    workflow: str,
    scheduled_at: datetime,
    *,
    wake_grace: timedelta,
    execute: Callable[[], Receipt],
    now: datetime | None = None,
) -> DispatchResult:
    """Dispatch one schedule-selected occurrence, if it is within wake grace.

    The caller supplies one concrete scheduled instant, not a backlog of missed
    occurrences. Expired occurrences are discarded and this function never
    enumerates older slots. A durable marker is committed before ``execute`` is
    called. Exceptions and non-receipt returns settle as unknown and permanently
    suppress retries for that occurrence.
    """
    if not isinstance(workflow, str) or not _WORKFLOW_RE.fullmatch(workflow):
        raise ValueError("workflow must be a short identifier")
    if not callable(execute):
        raise TypeError("execute must be callable")

    grace_us = _duration_microseconds(wake_grace, "wake_grace", allow_zero=True)
    scheduled_utc = _require_datetime(scheduled_at, "scheduled_at")
    current_utc = _require_datetime(
        now if now is not None else datetime.now(UTC), "now"
    )
    slot_us = _microseconds(scheduled_utc)
    current_us = _microseconds(current_utc)
    if current_us < slot_us:
        return DispatchResult(workflow, scheduled_utc, "not_due")
    if current_us - slot_us > grace_us:
        return DispatchResult(workflow, scheduled_utc, "expired")

    existing = store._claim(workflow, slot_us)
    if existing is not None:
        state, receipt_id, failure_code = existing
        status: DispatchStatus = state if state in {"success", "failure"} else "unknown"
        return DispatchResult(workflow, scheduled_utc, status, receipt_id, failure_code)

    try:
        receipt = execute()
    except Exception as error:
        store._settle(workflow, slot_us, "unknown")
        if isinstance(error, (MemoryError, RecursionError)):
            raise
        return DispatchResult(workflow, scheduled_utc, "unknown")

    if not isinstance(receipt, Receipt):
        store._settle(workflow, slot_us, "unknown")
        return DispatchResult(workflow, scheduled_utc, "unknown")

    state: Literal["success", "failure"] = receipt.outcome
    store._settle(
        workflow,
        slot_us,
        state,
        receipt.receipt_id,
        receipt.failure_code,
    )
    return DispatchResult(
        workflow,
        scheduled_utc,
        state,
        receipt.receipt_id,
        receipt.failure_code,
    )
