"""Deterministic, collector-free state machine for status transitions."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

TransitionKind = Literal["health", "incident"]


class StatusWatchError(ValueError):
    """A supplied status observation or receipt is invalid."""


@dataclass(frozen=True, slots=True)
class StatusObservation:
    """One synthetic or collected snapshot supplied to the state machine."""

    at: datetime
    health: str | None
    incidents: Sequence[str] = ()
    asleep: bool = False


@dataclass(frozen=True, slots=True)
class Transition:
    """A state change awaiting an explicit notification receipt."""

    transition_id: int
    kind: TransitionKind
    subject: str
    previous: str
    current: str
    at: datetime


@dataclass(frozen=True, slots=True)
class _Snapshot:
    health: str
    incidents: frozenset[str]


def _as_utc(value: object) -> datetime:
    if not isinstance(value, datetime):
        raise StatusWatchError("observation time must be a timezone-aware datetime")
    try:
        if value.tzinfo is None or value.utcoffset() is None:
            raise StatusWatchError("observation time must be a timezone-aware datetime")
        return value.astimezone(UTC)
    except StatusWatchError:
        raise
    except (OverflowError, TypeError, ValueError, OSError):
        raise StatusWatchError(
            "observation time must be a valid timezone-aware datetime"
        ) from None


def _name(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise StatusWatchError(f"{field} must be a non-empty string")
    return value


def _snapshot(observation: StatusObservation) -> _Snapshot | None:
    if type(observation.asleep) is not bool:
        raise StatusWatchError("asleep must be a bool")
    if observation.asleep:
        return None

    health = _name(observation.health, "health")
    incidents = observation.incidents
    if isinstance(incidents, (str, bytes, bytearray)) or not isinstance(
        incidents, Sequence
    ):
        raise StatusWatchError("incidents must be a sequence")
    checked_incidents = tuple(_name(item, "incident") for item in incidents)
    if len(checked_incidents) != len(set(checked_incidents)):
        raise StatusWatchError("incident identifiers must be unique")
    return _Snapshot(health, frozenset(checked_incidents))


class StatusWatch:
    """Track health and incident changes without performing notifications.

    The first awake observation establishes a silent baseline. Sleeping
    observations carry no state: they cannot resolve an incident or restore
    health. After an asleep-to-awake transition, state changes are coalesced
    until ``wake_grace`` has elapsed.

    ``observe`` returns only newly created transitions. All unreceipted
    transitions remain available through ``pending``; a failed notification is
    represented by simply not calling ``acknowledge`` for its transition IDs.
    """

    def __init__(self, *, wake_grace: timedelta) -> None:
        if not isinstance(wake_grace, timedelta) or wake_grace < timedelta(0):
            raise StatusWatchError("wake_grace must be a non-negative timedelta")
        self._wake_grace = wake_grace
        self._last_observed_at: datetime | None = None
        self._state: _Snapshot | None = None
        self._asleep = False
        self._wake_grace_until: datetime | None = None
        self._next_transition_id = 1
        self._pending: list[Transition] = []

    @property
    def pending(self) -> tuple[Transition, ...]:
        """Return all transitions that have not received explicit receipt."""

        return tuple(self._pending)

    def observe(self, observation: StatusObservation) -> tuple[Transition, ...]:
        """Apply one observation and return its newly detected transitions."""

        if not isinstance(observation, StatusObservation):
            raise StatusWatchError("observation must be a StatusObservation")
        at = _as_utc(observation.at)
        if self._last_observed_at is not None and at < self._last_observed_at:
            raise StatusWatchError("observation times must not move backwards")
        current = _snapshot(observation)

        if current is None:
            self._last_observed_at = at
            self._asleep = True
            self._wake_grace_until = None
            return ()

        wake_grace_until = self._wake_grace_until
        if self._asleep:
            try:
                wake_grace_until = at + self._wake_grace
            except OverflowError:
                raise StatusWatchError(
                    "wake grace exceeds the datetime range"
                ) from None

        self._last_observed_at = at
        self._asleep = False
        self._wake_grace_until = wake_grace_until

        if self._state is None:
            self._state = current
            return ()
        if wake_grace_until is not None and at < wake_grace_until:
            return ()

        self._wake_grace_until = None
        return self._record_changes(current, at)

    def acknowledge(self, transition_ids: Sequence[int]) -> None:
        """Clear only transitions named by an explicit receipt.

        A repeated receipt for an already acknowledged ID is harmless. IDs
        that have never been issued are rejected without changing pending
        state.
        """

        if isinstance(transition_ids, (str, bytes, bytearray)) or not isinstance(
            transition_ids, Sequence
        ):
            raise StatusWatchError("transition_ids must be a sequence")
        ids = tuple(transition_ids)
        if any(type(item) is not int or item < 1 for item in ids):
            raise StatusWatchError("transition IDs must be positive integers")
        if len(ids) != len(set(ids)):
            raise StatusWatchError("transition IDs must not contain duplicates")
        if any(item >= self._next_transition_id for item in ids):
            raise StatusWatchError("receipt references an unknown transition")

        acknowledged = set(ids)
        self._pending = [
            transition
            for transition in self._pending
            if transition.transition_id not in acknowledged
        ]

    def _record_changes(
        self, current: _Snapshot, at: datetime
    ) -> tuple[Transition, ...]:
        previous = self._state
        if previous is None:
            self._state = current
            return ()

        created: list[Transition] = []
        if previous.health != current.health:
            created.append(
                self._new_transition(
                    "health", "system", previous.health, current.health, at
                )
            )
        for incident in sorted(previous.incidents ^ current.incidents):
            was_active = incident in previous.incidents
            is_active = incident in current.incidents
            created.append(
                self._new_transition(
                    "incident",
                    incident,
                    "active" if was_active else "inactive",
                    "active" if is_active else "inactive",
                    at,
                )
            )

        self._state = current
        self._pending.extend(created)
        return tuple(created)

    def _new_transition(
        self,
        kind: TransitionKind,
        subject: str,
        previous: str,
        current: str,
        at: datetime,
    ) -> Transition:
        transition = Transition(
            self._next_transition_id, kind, subject, previous, current, at
        )
        self._next_transition_id += 1
        return transition
