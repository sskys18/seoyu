"""Aggregate bounded synthetic usage records without retaining private labels."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

MAX_RECORDS = 100_000


class UsageError(ValueError):
    """Supplied usage or ownership records are invalid or inconsistent."""


@dataclass(frozen=True, slots=True)
class UsageTotals:
    """Token counts only; ``input_tokens`` includes the cached input subset.

    No event, session, or owner labels are retained.
    """

    event_count: int
    session_count: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int

    @property
    def uncached_input_tokens(self) -> int:
        """Input tokens excluding the cached subset of ``input_tokens``."""
        return self.input_tokens - self.cached_input_tokens


@dataclass(frozen=True, slots=True)
class UsageReport:
    """Aggregates for one half-open UTC window.

    ``owner_groups`` contains one anonymous aggregate per distinct owner seen
    during the window, ordered by the first event attributed to that owner.
    It intentionally contains no owner or session labels and is not a stable
    owner identifier across reports.
    """

    window_start: datetime
    window_end: datetime
    totals: UsageTotals
    owner_groups: tuple[UsageTotals, ...]


@dataclass(frozen=True, slots=True)
class _UsageEvent:
    event_id: str
    occurred_at: datetime
    session_id: str
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class _OwnershipSnapshot:
    session_id: str
    owner: str
    effective_at: datetime


@dataclass(slots=True)
class _Accumulator:
    event_count: int = 0
    sessions: set[str] = field(default_factory=set)
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0

    def add(self, event: _UsageEvent) -> None:
        self.event_count += 1
        self.sessions.add(event.session_id)
        self.input_tokens += event.input_tokens
        self.cached_input_tokens += event.cached_input_tokens
        self.output_tokens += event.output_tokens

    def freeze(self) -> UsageTotals:
        return UsageTotals(
            event_count=self.event_count,
            session_count=len(self.sessions),
            input_tokens=self.input_tokens,
            cached_input_tokens=self.cached_input_tokens,
            output_tokens=self.output_tokens,
        )


def _records(value: object, field_name: str) -> tuple[Mapping[str, object], ...]:
    if (
        not isinstance(value, Sequence)
        or isinstance(value, (str, bytes, bytearray))
        or len(value) > MAX_RECORDS
    ):
        raise UsageError(f"{field_name} must be a bounded sequence of records")
    records = tuple(value)
    if any(not isinstance(record, Mapping) for record in records):
        raise UsageError(f"{field_name} entries must be mappings")
    return records


def _fields(
    record: Mapping[str, object], required: frozenset[str], record_name: str
) -> None:
    if not all(isinstance(key, str) for key in record):
        raise UsageError(f"{record_name} fields must be text")
    keys = set(record)
    missing = required - keys
    if missing:
        raise UsageError(f"{record_name} missing required fields")
    if keys - required:
        raise UsageError(f"{record_name} has unexpected fields")


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise UsageError(f"{name} must be non-empty text")
    return value


def _timestamp(value: object, name: str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(
                value[:-1] + "+00:00" if value.endswith("Z") else value
            )
        except ValueError:
            raise UsageError(f"{name} must be an ISO timestamp") from None
    if not isinstance(value, datetime):
        raise UsageError(f"{name} must be a timezone-aware timestamp")
    try:
        offset = value.utcoffset()
    except (OverflowError, ValueError):
        raise UsageError(f"{name} must be a timezone-aware timestamp") from None
    if value.tzinfo is None or offset is None:
        raise UsageError(f"{name} must be a timezone-aware timestamp")
    try:
        return value.astimezone(UTC)
    except (OverflowError, ValueError):
        raise UsageError(f"{name} is outside the supported timestamp range") from None


def _count(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise UsageError(f"{name} must be a non-negative integer")
    return value


def _usage_event(record: Mapping[str, object]) -> _UsageEvent:
    required = frozenset(
        {
            "event_id",
            "occurred_at",
            "session_id",
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
        }
    )
    _fields(record, required, "usage event")
    event = _UsageEvent(
        event_id=_text(record["event_id"], "event_id"),
        occurred_at=_timestamp(record["occurred_at"], "occurred_at"),
        session_id=_text(record["session_id"], "session_id"),
        input_tokens=_count(record["input_tokens"], "input_tokens"),
        cached_input_tokens=_count(
            record["cached_input_tokens"], "cached_input_tokens"
        ),
        output_tokens=_count(record["output_tokens"], "output_tokens"),
    )
    if event.cached_input_tokens > event.input_tokens:
        raise UsageError("cached_input_tokens cannot exceed input_tokens")
    return event


def _ownership_snapshot(record: Mapping[str, object]) -> _OwnershipSnapshot:
    required = frozenset({"session_id", "owner", "effective_at"})
    _fields(record, required, "ownership snapshot")
    return _OwnershipSnapshot(
        session_id=_text(record["session_id"], "session_id"),
        owner=_text(record["owner"], "owner"),
        effective_at=_timestamp(record["effective_at"], "effective_at"),
    )


def aggregate_usage(
    events: Sequence[Mapping[str, object]],
    ownership_snapshots: Sequence[Mapping[str, object]],
    window_start: datetime | str,
    window_end: datetime | str,
) -> UsageReport:
    """Count supplied records within ``[window_start, window_end)``.

    Inputs are local synthetic records, not collected from a host or provider.
    Event IDs may repeat only for identical normalized records. Ownership is
    resolved from the latest snapshot effective at or before each event time.
    """
    start = _timestamp(window_start, "window_start")
    end = _timestamp(window_end, "window_end")
    if start >= end:
        raise UsageError("window_start must be earlier than window_end")

    event_records = _records(events, "events")
    snapshot_records = _records(ownership_snapshots, "ownership_snapshots")

    unique_events: dict[str, _UsageEvent] = {}
    for record in event_records:
        event = _usage_event(record)
        previous = unique_events.get(event.event_id)
        if previous is not None and previous != event:
            raise UsageError("conflicting records share an event_id")
        unique_events[event.event_id] = event

    # A session can have only one owner at a given effective instant. Repeated
    # identical snapshots are harmless and are collapsed before lookup.
    histories: dict[str, dict[datetime, str]] = {}
    for record in snapshot_records:
        snapshot = _ownership_snapshot(record)
        history = histories.setdefault(snapshot.session_id, {})
        previous_owner = history.get(snapshot.effective_at)
        if previous_owner is not None and previous_owner != snapshot.owner:
            raise UsageError("conflicting owners share a snapshot timestamp")
        history[snapshot.effective_at] = snapshot.owner

    ordered_histories: dict[str, tuple[list[datetime], list[str]]] = {}
    for session_id, history in histories.items():
        times = sorted(history)
        ordered_histories[session_id] = (times, [history[time] for time in times])
    total = _Accumulator()
    owner_totals: dict[str, _Accumulator] = {}
    in_window = sorted(
        (event for event in unique_events.values() if start <= event.occurred_at < end),
        key=lambda event: event.occurred_at,
    )
    for event in in_window:
        history = ordered_histories.get(event.session_id)
        if history is None:
            raise UsageError("in-window usage event has no ownership snapshot")
        times, owners = history
        snapshot_index = bisect_right(times, event.occurred_at) - 1
        if snapshot_index < 0:
            raise UsageError("in-window usage event predates its ownership snapshot")
        owner = owners[snapshot_index]
        total.add(event)
        owner_totals.setdefault(owner, _Accumulator()).add(event)

    return UsageReport(
        window_start=start,
        window_end=end,
        totals=total.freeze(),
        owner_groups=tuple(
            accumulator.freeze() for accumulator in owner_totals.values()
        ),
    )
