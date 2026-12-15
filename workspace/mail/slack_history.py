"""Incrementally hand off Slack message references to a private SQLite store.

The caller supplies an already-authenticated client implementing
``conversations_history``. This module does not connect to Slack, use a browser,
fetch message content, or persist message text. Each channel starts at the
current timestamp, so a new database never imports conversation backlog.
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_TIMESTAMP_RE = re.compile(r"^[0-9]{1,20}(?:\.[0-9]{1,9})?$")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS slack_history_state (
    channel_id TEXT PRIMARY KEY,
    checkpoint_ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS slack_message_refs (
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL,
    PRIMARY KEY (channel_id, message_ts)
);
"""
_SCHEMA_STATEMENTS = tuple(
    statement.strip() for statement in _SCHEMA.split(";") if statement.strip()
)


class SlackHistoryError(RuntimeError):
    """A safe, content-free Slack history polling failure."""


class SlackRateLimitedError(SlackHistoryError):
    """Slack rate-limited a request; the affected channel was not checkpointed."""


class InvalidSlackHistoryError(SlackHistoryError):
    """Slack returned a response that cannot be processed safely."""


@dataclass(frozen=True, slots=True)
class SlackReference:
    """A body-free pointer to one message in one channel."""

    channel_id: str
    message_ts: str


@dataclass(frozen=True, slots=True)
class ChannelPollResult:
    """Summary of one channel's committed poll."""

    channel_id: str
    initialized: bool
    added: int
    checkpoint_ts: str


@dataclass(frozen=True, slots=True)
class PollResult:
    """Summary of the requested allowed-channel polls."""

    channels: tuple[ChannelPollResult, ...]

    @property
    def added(self) -> int:
        return sum(channel.added for channel in self.channels)


def _timestamp(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 32
        or not _TIMESTAMP_RE.fullmatch(value)
    ):
        raise InvalidSlackHistoryError("Slack returned an invalid message timestamp")
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise InvalidSlackHistoryError(
            "Slack returned an invalid message timestamp"
        ) from None
    if not parsed.is_finite() or parsed < 0:
        raise InvalidSlackHistoryError("Slack returned an invalid message timestamp")
    whole, separator, fraction = value.partition(".")
    whole = whole.lstrip("0") or "0"
    fraction = fraction.rstrip("0")
    return f"{whole}.{fraction}" if separator and fraction else whole


def _clock_timestamp(clock: Callable[[], int | float]) -> str:
    try:
        value = clock()
    except (RuntimeError, OSError, ValueError, OverflowError):
        raise SlackHistoryError(
            "could not determine the local polling timestamp"
        ) from None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SlackHistoryError("could not determine the local polling timestamp")
    if isinstance(value, float) and not math.isfinite(value):
        raise SlackHistoryError("could not determine the local polling timestamp")
    try:
        parsed = Decimal(str(value))
        if not parsed.is_finite() or parsed < 0:
            raise InvalidOperation
        parsed = parsed.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    except (InvalidOperation, ValueError):
        raise SlackHistoryError(
            "could not determine the local polling timestamp"
        ) from None
    return format(parsed, "f")


def _safe_identifier(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError(f"{name} must be a nonempty string of at most 512 characters")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise ValueError(f"{name} must be valid UTF-8") from None
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{name} must not contain control characters")
    return value


def _allowed_channels(channels: Iterable[str]) -> tuple[str, ...]:
    if channels is None or isinstance(channels, (str, bytes)):
        raise ValueError("allowed_channels must be an explicit iterable of channel IDs")
    try:
        supplied = tuple(channels)
    except TypeError:
        raise ValueError(
            "allowed_channels must be an explicit iterable of channel IDs"
        ) from None
    result: list[str] = []
    seen: set[str] = set()
    for channel in supplied:
        channel_id = _safe_identifier(channel, "channel ID")
        if channel_id not in seen:
            result.append(channel_id)
            seen.add(channel_id)
    return tuple(result)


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
            raise SlackHistoryError(
                "local Slack reference database must not be a symlink"
            )
        connection = sqlite3.connect(path, timeout=30)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA synchronous = FULL")
        return connection
    except SlackHistoryError:
        if connection is not None:
            connection.close()
        raise
    except (OSError, sqlite3.Error):
        if connection is not None:
            connection.close()
        raise SlackHistoryError(
            "could not open the private local Slack database"
        ) from None


def _attribute(value: Any, name: str) -> Any:
    try:
        return getattr(value, name, None)
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return None


def _status_code(error: Exception) -> int | None:
    for candidate in (error, _attribute(error, "response"), _attribute(error, "resp")):
        for name in ("status_code", "status"):
            value = _attribute(candidate, name)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def _error_code(value: Any) -> Any:
    data = _attribute(value, "data")
    if isinstance(data, Mapping):
        return data.get("error")
    response = _attribute(value, "response")
    data = _attribute(response, "data")
    if isinstance(data, Mapping):
        return data.get("error")
    return None


def _is_rate_limited(error: Exception) -> bool:
    if _status_code(error) == 429:
        return True
    code = _error_code(error)
    return isinstance(code, str) and code in {"ratelimited", "rate_limited"}


def _request_page(
    client: Any,
    *,
    channel_id: str,
    latest: str,
    oldest: str | None = None,
    cursor: str | None = None,
    limit: int = 200,
) -> Mapping[str, Any]:
    arguments: dict[str, Any] = {
        "channel": channel_id,
        "latest": latest,
        "inclusive": True,
        "limit": limit,
    }
    if oldest is not None:
        arguments["oldest"] = oldest
    if cursor is not None:
        arguments["cursor"] = cursor
    try:
        response = client.conversations_history(**arguments)
    except Exception as error:
        if isinstance(error, (MemoryError, RecursionError)):
            raise
        if _is_rate_limited(error):
            raise SlackRateLimitedError(
                "Slack rate limit encountered; channel polling stopped"
            ) from None
        raise SlackHistoryError("Slack history request failed") from None
    if not isinstance(response, Mapping):
        raise InvalidSlackHistoryError("Slack returned an invalid history response")
    if response.get("ok") is not True:
        error_code = response.get("error")
        if isinstance(error_code, str) and error_code in {
            "ratelimited",
            "rate_limited",
        }:
            raise SlackRateLimitedError(
                "Slack rate limit encountered; channel polling stopped"
            )
        raise SlackHistoryError("Slack history request failed")
    return response


def _next_cursor(page: Mapping[str, Any]) -> str | None:
    metadata = page.get("response_metadata", {})
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, Mapping):
        raise InvalidSlackHistoryError("Slack returned invalid pagination metadata")
    cursor = metadata.get("next_cursor")
    if cursor in (None, ""):
        if page.get("has_more") is True:
            raise InvalidSlackHistoryError("Slack history pagination was incomplete")
        if "has_more" in page and not isinstance(page.get("has_more"), bool):
            raise InvalidSlackHistoryError("Slack returned invalid pagination metadata")
        return None
    if not isinstance(cursor, str) or len(cursor) > 4096:
        raise InvalidSlackHistoryError("Slack returned an invalid page cursor")
    if "has_more" in page and not isinstance(page.get("has_more"), bool):
        raise InvalidSlackHistoryError("Slack returned invalid pagination metadata")
    return cursor


def _history_pages(
    client: Any,
    channel_id: str,
    oldest: str,
    latest: str,
) -> tuple[SlackReference, ...]:
    cursor: str | None = None
    seen_cursors: set[str] = set()
    references: list[SlackReference] = []
    while True:
        page = _request_page(
            client,
            channel_id=channel_id,
            oldest=oldest,
            latest=latest,
            cursor=cursor,
        )
        messages = page.get("messages")
        if not isinstance(messages, list):
            raise InvalidSlackHistoryError("Slack returned invalid history messages")
        for message in messages:
            if not isinstance(message, Mapping):
                raise InvalidSlackHistoryError(
                    "Slack returned an invalid message reference"
                )
            references.append(SlackReference(channel_id, _timestamp(message.get("ts"))))
        next_cursor = _next_cursor(page)
        if next_cursor is None:
            break
        if next_cursor in seen_cursors:
            raise InvalidSlackHistoryError("Slack repeated a history page cursor")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return tuple(references)


def _ensure_schema(connection: sqlite3.Connection) -> None:
    try:
        for statement in _SCHEMA_STATEMENTS:
            connection.execute(statement)
        connection.commit()
    except sqlite3.Error:
        connection.rollback()
        raise SlackHistoryError(
            "could not initialize the private local Slack database"
        ) from None


def poll_history(
    client: Any,
    database_path: str | Path,
    *,
    allowed_channels: Iterable[str],
    clock: Callable[[], int | float] = time.time,
) -> PollResult:
    """Poll only explicitly allowed channels and atomically save their references.

    New channels are initialized at the current timestamp without importing
    backlog. Existing channels fetch the bounded interval after their saved
    timestamp. Message references and their channel checkpoint commit together;
    API, pagination, validation, and rate-limit failures leave that channel
    unchanged. The injected client is expected to implement
    ``conversations_history(channel=..., oldest=..., latest=..., cursor=...)``.
    """
    channels = _allowed_channels(allowed_channels)
    if not channels:
        return PollResult(())

    connection = _connect(database_path)
    try:
        _ensure_schema(connection)
        channel_results: list[ChannelPollResult] = []
        for channel_id in channels:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT checkpoint_ts FROM slack_history_state WHERE channel_id = ?",
                    (channel_id,),
                ).fetchone()
                latest = _clock_timestamp(clock)
                if row is None:
                    # The timestamp bound is the baseline. The response itself
                    # is deliberately discarded, so existing history is not imported.
                    _request_page(
                        client,
                        channel_id=channel_id,
                        latest=latest,
                        limit=1,
                    )
                    connection.execute(
                        "INSERT INTO slack_history_state (channel_id, checkpoint_ts) "
                        "VALUES (?, ?)",
                        (channel_id, latest),
                    )
                    connection.commit()
                    channel_results.append(
                        ChannelPollResult(channel_id, True, 0, latest)
                    )
                    continue

                checkpoint = _timestamp(row[0])
                if Decimal(latest) <= Decimal(checkpoint):
                    connection.commit()
                    channel_results.append(
                        ChannelPollResult(channel_id, False, 0, checkpoint)
                    )
                    continue

                references = _history_pages(client, channel_id, checkpoint, latest)
                added = 0
                for reference in references:
                    timestamp = Decimal(reference.message_ts)
                    if not Decimal(checkpoint) < timestamp <= Decimal(latest):
                        continue
                    inserted = connection.execute(
                        "INSERT OR IGNORE INTO slack_message_refs "
                        "(channel_id, message_ts) VALUES (?, ?)",
                        (reference.channel_id, reference.message_ts),
                    )
                    added += inserted.rowcount
                connection.execute(
                    "UPDATE slack_history_state SET checkpoint_ts = ? "
                    "WHERE channel_id = ?",
                    (latest, channel_id),
                )
                connection.commit()
                channel_results.append(
                    ChannelPollResult(channel_id, False, added, latest)
                )
            except (SlackHistoryError, ValueError):
                connection.rollback()
                raise
            except sqlite3.Error:
                connection.rollback()
                raise SlackHistoryError(
                    "could not update the private local Slack database"
                ) from None
        return PollResult(tuple(channel_results))
    finally:
        connection.close()


def read_references(
    database_path: str | Path, *, limit: int = 100, offset: int = 0
) -> tuple[SlackReference, ...]:
    """Read references in first-seen order, starting at a zero-based offset."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    connection = _connect(database_path)
    try:
        rows = connection.execute(
            "SELECT channel_id, message_ts FROM slack_message_refs "
            "ORDER BY rowid LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return tuple(SlackReference(*row) for row in rows)
    except sqlite3.Error:
        raise SlackHistoryError(
            "could not read the private local Slack database"
        ) from None
    finally:
        connection.close()
