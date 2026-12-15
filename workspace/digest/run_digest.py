"""Standalone local daily digest preparation and guarded delivery ledger.

Feed configuration is JSON with a ``feeds`` array. Each feed has a stable
``source_id`` and a local ``path`` to either a JSON array of stories or an
object containing ``items``. Story inputs use ``id`` (source-local), optional
``story_id`` (cross-source), ``title``, optional ``url``, ``summary`` and
``published_at`` fields. Only those fields are carried into a prepared digest;
other feed fields are ignored.

Run locally with ``python workspace/digest/run_digest.py CONFIG.json``. The
command only prepares/resumes a digest and never sends it. Integrators must
supply an authenticated provider callable to :func:`commit_prepared`; the
callable must return exactly ``True`` only after confirmed acceptance. Any
exception, false result, or interrupted in-flight call is treated as uncertain
and blocked from retry to avoid duplicate sends.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import (
    Any,
)
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

SEOUL = ZoneInfo("Asia/Seoul")
SLOT_HOUR = 8
SLOT_MINUTE = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS digest_slots (
    slot TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('prepared', 'sending', 'sent', 'uncertain')),
    payload_json TEXT NOT NULL
)
"""
_SOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SENSITIVE_QUERY_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:access.?token|token|secret|password|passwd|auth|authorization|signature|credential|api.?key|private.?key|session)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_TRACKING_QUERY_KEYS = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid"})


class DigestError(Exception):
    """Base error for safe, user-facing digest failures."""


class FeedError(DigestError):
    """A configured feed or story did not satisfy the local feed contract."""


class LedgerError(DigestError):
    """The local prepare/commit ledger could not safely serve the request."""


class NotPreparedError(LedgerError):
    """No prepared entry exists for the requested schedule slot."""


class NotDueError(LedgerError):
    """The scheduled local time for this slot has not arrived yet."""


class DeliveryUncertainError(LedgerError):
    """A slot may have been sent and must not be retried automatically."""


@dataclass(frozen=True)
class LedgerEntry:
    slot: str
    idempotency_key: str
    status: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class _FeedSpec:
    source_id: str
    path: Path


@dataclass(frozen=True)
class _Story:
    source_id: str
    source_key: str
    identity: tuple[str, str]
    title: str
    url: str
    summary: str
    published_at: str

    def rank(self) -> tuple[str, str, str, str, str, str]:
        return (
            self.source_id,
            self.title.casefold(),
            self.title,
            self.url,
            self.summary,
            self.published_at,
        )


def _seoul_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(SEOUL)
    if now.tzinfo is None:
        return now.replace(tzinfo=SEOUL)
    return now.astimezone(SEOUL)


def scheduled_slot(now: datetime | None = None) -> datetime:
    """Return today's 08:01 slot in Asia/Seoul for the supplied instant."""
    local_now = _seoul_now(now)
    return local_now.replace(
        hour=SLOT_HOUR, minute=SLOT_MINUTE, second=0, microsecond=0
    )


def _slot_text(now: datetime | None) -> str:
    return scheduled_slot(now).isoformat(timespec="minutes")


def _hash_key(kind: str, parts: Sequence[str]) -> str:
    encoded = json.dumps([kind, *parts], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _normalized_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _normalize_url(value: str) -> tuple[str, str]:
    """Return a safe display URL and a tracking-insensitive identity URL."""
    if not value:
        return "", ""
    try:
        parts = urlsplit(value.strip())
        scheme = parts.scheme.casefold()
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        raise FeedError("invalid story URL") from None
    if (
        scheme not in {"http", "https"}
        or not hostname
        or parts.username is not None
        or parts.password is not None
    ):
        raise FeedError("invalid story URL")
    try:
        host = hostname.encode("idna").decode("ascii").casefold()
    except UnicodeError:
        raise FeedError("invalid story URL") from None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if (
        port is not None
        and not (scheme == "http" and port == 80)
        and not (scheme == "https" and port == 443)
    ):
        host = f"{host}:{port}"
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    safe_pairs = [
        (key, item)
        for key, item in query_pairs
        if not key.casefold().startswith("utm_")
        and key.casefold() not in _TRACKING_QUERY_KEYS
        and not _SENSITIVE_QUERY_RE.search(key)
    ]
    query = urlencode(sorted(safe_pairs))
    display_url = urlunsplit((scheme, host, path, query, ""))
    identity_url = urlunsplit(("", host, path, query, ""))
    return display_url, identity_url


def _read_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise FeedError("could not read configured JSON") from None


def _read_config(config_path: str | Path) -> list[_FeedSpec]:
    config_file = Path(config_path)
    raw = _read_json(config_file)
    if not isinstance(raw, dict) or not isinstance(raw.get("feeds"), list):
        raise FeedError("configuration must contain a feeds array")
    feeds: list[_FeedSpec] = []
    seen_source_ids = set()
    for feed in raw["feeds"]:
        if not isinstance(feed, dict):
            raise FeedError("invalid feed configuration")
        source_id = feed.get("source_id")
        feed_path = feed.get("path")
        if not isinstance(source_id, str) or not _SOURCE_ID_RE.fullmatch(source_id):
            raise FeedError("invalid source identifier")
        if source_id in seen_source_ids:
            raise FeedError("duplicate source identifier")
        if not isinstance(feed_path, str) or not feed_path.strip():
            raise FeedError("invalid feed path")
        seen_source_ids.add(source_id)
        path = Path(feed_path)
        if not path.is_absolute():
            path = config_file.parent / path
        feeds.append(_FeedSpec(source_id=source_id, path=path))
    return feeds


def _story_from_item(source_id: str, item: Any) -> _Story:
    if not isinstance(item, dict):
        raise FeedError("invalid story record")
    title = item.get("title")
    if not isinstance(title, str) or not title.strip():
        raise FeedError("story title is required")
    title = title.strip()
    item_id = item.get("id", "")
    story_id = item.get("story_id", "")
    url_value = item.get("url", "")
    summary = item.get("summary", "")
    published_at = item.get("published_at", "")
    for field, value, max_length in (
        ("id", item_id, 256),
        ("story_id", story_id, 256),
        ("url", url_value, 4096),
        ("summary", summary, 10000),
        ("published_at", published_at, 100),
    ):
        if not isinstance(value, str) or len(value) > max_length:
            raise FeedError(f"invalid story {field}")
    item_id = item_id.strip()
    story_id = story_id.strip()
    summary = summary.strip()
    published_at = published_at.strip()
    url, identity_url = _normalize_url(url_value)
    if story_id:
        identity = ("story_id", _normalized_text(story_id))
    elif identity_url:
        identity = ("url", identity_url)
    else:
        identity = ("title", _normalized_text(title))
    source_identity = item_id if item_id else _hash_key("source-story", identity)
    source_key = _hash_key("source-item", (source_id, source_identity))
    return _Story(
        source_id=source_id,
        source_key=source_key,
        identity=identity,
        title=title,
        url=url,
        summary=summary,
        published_at=published_at,
    )


def _feed_items(raw: Any) -> Iterable[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("items"), list):
        return raw["items"]
    raise FeedError("feed must be a story array or contain items")


def _build_payload(config_path: str | Path, slot: str) -> dict[str, Any]:
    specs = _read_config(config_path)
    source_records: dict[str, _Story] = {}
    for spec in specs:
        for raw_item in _feed_items(_read_json(spec.path)):
            story = _story_from_item(spec.source_id, raw_item)
            previous = source_records.get(story.source_key)
            if previous is None or story.rank() < previous.rank():
                source_records[story.source_key] = story

    grouped: dict[tuple[str, str], list[_Story]] = {}
    for story in source_records.values():
        grouped.setdefault(story.identity, []).append(story)

    output_stories: list[dict[str, Any]] = []
    for identity in sorted(grouped):
        records = grouped[identity]
        representative = min(records, key=lambda record: record.rank())
        merged: dict[str, Any] = {
            "title": representative.title,
            "sources": sorted({record.source_id for record in records}),
        }
        if representative.url:
            merged["url"] = representative.url
        if representative.summary:
            merged["summary"] = representative.summary
        if representative.published_at:
            merged["published_at"] = representative.published_at
        output_stories.append(merged)
    return {"slot": slot, "timezone": "Asia/Seoul", "stories": output_stories}


def _connect(ledger_path: str | Path) -> sqlite3.Connection:
    path = Path(ledger_path)
    if str(ledger_path) == ":memory:":
        raise LedgerError("an on-disk ledger is required")
    connection = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(path), timeout=10, isolation_level=None)
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute(_SCHEMA)
        return connection
    except (OSError, sqlite3.Error):
        if connection is not None:
            connection.close()
        raise LedgerError("could not open local ledger") from None


def _entry_from_row(row: tuple[Any, ...] | None) -> LedgerEntry | None:
    if row is None:
        return None
    try:
        payload = json.loads(row[3])
        if not isinstance(payload, dict):
            raise TypeError
        return LedgerEntry(row[0], row[1], row[2], payload)
    except (TypeError, ValueError, json.JSONDecodeError):
        raise LedgerError("local ledger entry is invalid") from None


def _select_entry(connection: sqlite3.Connection, slot: str) -> LedgerEntry | None:
    row = connection.execute(
        "SELECT slot, idempotency_key, status, payload_json FROM digest_slots WHERE slot = ?",
        (slot,),
    ).fetchone()
    return _entry_from_row(row)


def _idempotency_key(slot: str) -> str:
    return _hash_key("daily-digest-slot-v1", (slot,))


def prepare(
    config_path: str | Path,
    ledger_path: str | Path,
    now: datetime | None = None,
) -> LedgerEntry:
    """Prepare or resume the slot without invoking a delivery provider."""
    slot = _slot_text(now)
    connection = _connect(ledger_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        existing = _select_entry(connection, slot)
        connection.commit()
    except sqlite3.Error:
        connection.rollback()
        raise LedgerError("could not read local ledger") from None
    finally:
        connection.close()
    if existing is not None:
        return existing

    payload = _build_payload(config_path, slot)
    payload_json = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    key = _idempotency_key(slot)
    connection = _connect(ledger_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        existing = _select_entry(connection, slot)
        if existing is not None:
            connection.commit()
            return existing
        connection.execute(
            "INSERT INTO digest_slots (slot, idempotency_key, status, payload_json) VALUES (?, ?, 'prepared', ?)",
            (slot, key, payload_json),
        )
        connection.commit()
        return LedgerEntry(slot, key, "prepared", payload)
    except sqlite3.Error:
        connection.rollback()
        raise LedgerError("could not prepare local ledger entry") from None
    finally:
        connection.close()


def get_entry(ledger_path: str | Path, slot: str) -> LedgerEntry | None:
    """Read a slot's current state without changing it."""
    connection = _connect(ledger_path)
    try:
        return _select_entry(connection, slot)
    except sqlite3.Error:
        raise LedgerError("could not read local ledger") from None
    finally:
        connection.close()


def _change_status(
    ledger_path: str | Path, slot: str, expected: str, status: str
) -> None:
    connection = _connect(ledger_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        result = connection.execute(
            "UPDATE digest_slots SET status = ? WHERE slot = ? AND status = ?",
            (status, slot, expected),
        )
        if result.rowcount != 1:
            connection.rollback()
            raise LedgerError("local ledger state changed")
        connection.commit()
    except sqlite3.Error:
        connection.rollback()
        raise LedgerError("could not update local ledger") from None
    finally:
        connection.close()


def _mark_uncertain(ledger_path, slot, reason):
    try:
        _change_status(ledger_path, slot, "sending", "uncertain")
    except LedgerError:
        return DeliveryUncertainError(
            "could not record uncertain outcome; retry is blocked"
        )
    return DeliveryUncertainError(reason + "; retry is blocked")


def commit_prepared(
    ledger_path: str | Path,
    slot: str,
    provider: Callable[[Mapping[str, Any], str], Any],
    now: datetime | None = None,
) -> LedgerEntry:
    """Deliver one prepared slot through an injected authenticated provider.

    The provider receives ``(payload, idempotency_key)`` and must return
    exactly ``True`` only after confirmed acceptance. Provider credentials and
    transport setup remain entirely outside this module. Any non-confirmed
    result is recorded as uncertain and cannot be automatically retried.
    """
    if not callable(provider):
        raise TypeError("provider must be callable")
    connection = _connect(ledger_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        entry = _select_entry(connection, slot)
        if entry is None:
            connection.rollback()
            raise NotPreparedError("slot has not been prepared")
        if entry.status == "sent":
            connection.commit()
            return entry
        if entry.status != "prepared":
            connection.rollback()
            raise DeliveryUncertainError("slot delivery is uncertain; retry is blocked")
        try:
            scheduled = datetime.fromisoformat(entry.slot)
        except ValueError:
            connection.rollback()
            raise LedgerError("local ledger slot is invalid") from None
        if scheduled.tzinfo is None or _seoul_now(now) < scheduled.astimezone(SEOUL):
            connection.rollback()
            raise NotDueError("scheduled slot is not due")
        updated = connection.execute(
            "UPDATE digest_slots SET status = 'sending' WHERE slot = ? AND status = 'prepared'",
            (slot,),
        )
        if updated.rowcount != 1:
            connection.rollback()
            raise DeliveryUncertainError("slot delivery is uncertain; retry is blocked")
        connection.commit()
    except sqlite3.Error:
        connection.rollback()
        raise LedgerError("could not claim local ledger entry") from None
    finally:
        connection.close()

    try:
        confirmed = provider(entry.payload, entry.idempotency_key)
    except (OSError, RuntimeError, ValueError, DigestError):
        # Provider failures must not expose response bodies or trigger replay.
        raise _mark_uncertain(
            ledger_path, slot, "provider outcome is uncertain"
        ) from None
    if confirmed is not True:
        raise _mark_uncertain(ledger_path, slot, "provider did not confirm acceptance")
    try:
        _change_status(ledger_path, slot, "sending", "sent")
    except LedgerError:
        raise DeliveryUncertainError(
            "provider accepted the digest but ledger confirmation failed"
        ) from None
    completed = get_entry(ledger_path, slot)
    if completed is None or completed.status != "sent":
        raise DeliveryUncertainError(
            "provider accepted the digest but ledger confirmation failed"
        )
    return completed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Prepare or resume a local daily digest; does not send."
    )
    parser.add_argument(
        "config", help="path to a local sanitized JSON feed configuration"
    )
    parser.add_argument(
        "--ledger", default=".digest-ledger.sqlite3", help="local SQLite ledger path"
    )
    arguments = parser.parse_args(argv)
    try:
        entry = prepare(arguments.config, arguments.ledger)
    except (DigestError, OSError, ValueError, sqlite3.Error):
        print(
            "digest preparation failed; feed contents were not logged", file=sys.stderr
        )
        return 2
    print(f"{entry.status} slot={entry.slot} stories={len(entry.payload['stories'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
