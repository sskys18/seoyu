"""Pure offline evaluation of service health and per-stream leases.

The evaluator only interprets supplied observations. It never contacts a
service manager, runs commands, or changes lease or service state.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

ServiceMode = Literal["continuous", "scheduled", "disabled"]
DecisionStatus = Literal[
    "healthy",
    "scheduled_transient",
    "transient",
    "disabled",
    "maintenance_hold",
    "attention_required",
    "unknown_manager_state",
    "unknown_consumer_state",
]
OperatorResponse = Literal[
    "none",
    "monitor",
    "operator_review",
    "defer_for_maintenance",
]

_STATE_CLASSES = {
    "active": "active",
    "healthy": "active",
    "running": "active",
    "starting": "transient",
    "activating": "transient",
    "stopping": "transient",
    "deactivating": "transient",
    "restarting": "transient",
    "reloading": "transient",
    "stopped": "stopped",
    "inactive": "stopped",
    "idle": "stopped",
    "scheduled": "stopped",
    "failed": "unhealthy",
    "error": "unhealthy",
    "unhealthy": "unhealthy",
    "disabled": "disabled",
    "maintenance": "maintenance",
}

_ATTENTION_REASONS = frozenset(
    {
        "service_stopped",
        "service_unhealthy",
        "service_disabled_unexpectedly",
        "disabled_service_running",
        "disabled_service_transitional",
        "stale_lease",
        "duplicate_lease",
        "missing_consumer",
        "consumer_stopped",
        "consumer_unhealthy",
        "consumer_disabled",
        "missing_lease",
        "lease_with_inactive_service",
    }
)


class WatchdogInputError(ValueError):
    """An offline watchdog observation is malformed."""


@dataclass(frozen=True, slots=True)
class LeaseObservation:
    """One consumer's lease for a stream, including its absolute expiry."""

    consumer_id: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ConsumerObservation:
    """A consumer present in the supplied local inventory."""

    consumer_id: str
    manager_state: str


@dataclass(frozen=True, slots=True)
class StreamObservation:
    """One stream and its service-manager, consumer, and lease snapshot."""

    name: str
    mode: ServiceMode
    manager_state: str
    consumers: tuple[ConsumerObservation, ...] = ()
    leases: tuple[LeaseObservation, ...] = ()
    maintenance_hold: bool = False


@dataclass(frozen=True, slots=True)
class StreamDecision:
    """A finding only; it contains no command or mutation to apply."""

    stream: str
    status: DecisionStatus
    operator_response: OperatorResponse
    reasons: tuple[str, ...]
    active_lease_count: int
    stale_lease_count: int
    duplicate_lease_count: int
    missing_consumers: tuple[str, ...]


def _require_name(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise WatchdogInputError(f"{field} must be a non-empty string")
    return value


def _as_utc(value: object, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise WatchdogInputError(f"{field} must be a timezone-aware datetime")
    try:
        if value.tzinfo is None or value.utcoffset() is None:
            raise WatchdogInputError(f"{field} must be a timezone-aware datetime")
        return value.astimezone(UTC)
    except WatchdogInputError:
        raise
    except (TypeError, OverflowError, ValueError, OSError):
        raise WatchdogInputError(
            f"{field} must be a valid timezone-aware datetime"
        ) from None


def _require_sequence(value: object, field: str) -> tuple[object, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise WatchdogInputError(f"{field} must be a sequence")
    return tuple(value)


def _validate_stream(value: object) -> StreamObservation:
    if not isinstance(value, StreamObservation):
        raise WatchdogInputError("each stream must be a StreamObservation")
    _require_name(value.name, "stream name")
    if value.mode not in ("continuous", "scheduled", "disabled"):
        raise WatchdogInputError(
            "stream mode must be continuous, scheduled, or disabled"
        )
    if not isinstance(value.manager_state, str) or not value.manager_state.strip():
        raise WatchdogInputError("manager state must be a non-empty string")
    if type(value.maintenance_hold) is not bool:
        raise WatchdogInputError("maintenance_hold must be a bool")

    consumers = _require_sequence(value.consumers, "consumers")
    seen_consumers: set[str] = set()
    checked_consumers: list[ConsumerObservation] = []
    for consumer in consumers:
        if not isinstance(consumer, ConsumerObservation):
            raise WatchdogInputError("each consumer must be a ConsumerObservation")
        consumer_id = _require_name(consumer.consumer_id, "consumer id")
        if consumer_id in seen_consumers:
            raise WatchdogInputError("consumer ids must be unique within a stream")
        seen_consumers.add(consumer_id)
        if (
            not isinstance(consumer.manager_state, str)
            or not consumer.manager_state.strip()
        ):
            raise WatchdogInputError(
                "consumer manager state must be a non-empty string"
            )
        checked_consumers.append(consumer)

    leases = _require_sequence(value.leases, "leases")
    checked_leases: list[LeaseObservation] = []
    for lease in leases:
        if not isinstance(lease, LeaseObservation):
            raise WatchdogInputError("each lease must be a LeaseObservation")
        _require_name(lease.consumer_id, "lease consumer id")
        _as_utc(lease.expires_at, "lease expiry")
        checked_leases.append(lease)
    return StreamObservation(
        value.name,
        value.mode,
        value.manager_state,
        consumers=tuple(checked_consumers),
        leases=tuple(checked_leases),
        maintenance_hold=value.maintenance_hold,
    )


def _evaluate_stream(stream: StreamObservation, now_utc: datetime) -> StreamDecision:
    manager_class = _STATE_CLASSES.get(stream.manager_state)
    consumer_states = {
        item.consumer_id: item.manager_state for item in stream.consumers
    }
    consumer_classes = {
        consumer_id: _STATE_CLASSES.get(state)
        for consumer_id, state in consumer_states.items()
    }

    active_leases: list[LeaseObservation] = []
    stale_lease_count = 0
    for lease in stream.leases:
        if _as_utc(lease.expires_at, "lease expiry") > now_utc:
            active_leases.append(lease)
        else:
            stale_lease_count += 1

    missing_consumers = tuple(
        sorted(
            {
                lease.consumer_id
                for lease in active_leases
                if lease.consumer_id not in consumer_states
            }
        )
    )
    reasons: list[str] = []
    unknown_manager = manager_class is None
    unknown_consumer = any(state is None for state in consumer_classes.values())

    if unknown_manager:
        reasons.append("unknown_manager_state")
    if unknown_consumer:
        reasons.append("unknown_consumer_state")

    maintenance = stream.maintenance_hold or manager_class == "maintenance"
    if maintenance:
        reasons.append("maintenance_hold")
    elif stream.mode == "disabled":
        if manager_class == "active":
            reasons.append("disabled_service_running")
        elif manager_class == "transient":
            reasons.append("disabled_service_transitional")
        else:
            reasons.append("service_disabled")
    elif manager_class == "active":
        reasons.append("service_running")
    elif manager_class == "transient":
        reasons.append("service_transient")
    elif manager_class == "stopped":
        if stream.mode == "scheduled":
            reasons.append("scheduled_transient")
        else:
            reasons.append("service_stopped")
    elif manager_class == "unhealthy":
        reasons.append("service_unhealthy")
    elif manager_class == "disabled":
        reasons.append("service_disabled_unexpectedly")

    active_count = len(active_leases)
    if stale_lease_count:
        reasons.append("stale_lease")
    if active_count > 1:
        reasons.append("duplicate_lease")
    if missing_consumers:
        reasons.append("missing_consumer")

    for lease in active_leases:
        consumer_class = consumer_classes.get(lease.consumer_id)
        if consumer_class == "stopped":
            reasons.append("consumer_stopped")
        elif consumer_class == "unhealthy":
            reasons.append("consumer_unhealthy")
        elif consumer_class == "disabled":
            reasons.append("consumer_disabled")

    if stream.mode != "disabled" and manager_class == "active" and active_count == 0:
        reasons.append("missing_lease")
    if active_count and manager_class in ("stopped", "unhealthy", "disabled"):
        reasons.append("lease_with_inactive_service")

    # Preserve stable reason ordering while collapsing repeated lease findings.
    reason_tuple = tuple(dict.fromkeys(reasons))
    attention = any(reason in _ATTENTION_REASONS for reason in reason_tuple)

    if unknown_manager:
        status: DecisionStatus = "unknown_manager_state"
    elif unknown_consumer:
        status = "unknown_consumer_state"
    elif maintenance:
        status = "maintenance_hold"
    elif attention:
        status = "attention_required"
    elif stream.mode == "disabled":
        status = "disabled"
    elif manager_class == "transient":
        status = "scheduled_transient" if stream.mode == "scheduled" else "transient"
    elif stream.mode == "scheduled" and manager_class == "stopped":
        status = "scheduled_transient"
    else:
        status = "healthy"

    if unknown_manager or unknown_consumer:
        response: OperatorResponse = "operator_review"
    elif maintenance:
        response = "defer_for_maintenance"
    elif attention:
        response = "operator_review"
    elif status == "transient":
        response = "monitor"
    else:
        response = "none"

    return StreamDecision(
        stream=stream.name,
        status=status,
        operator_response=response,
        reasons=reason_tuple,
        active_lease_count=active_count,
        stale_lease_count=stale_lease_count,
        duplicate_lease_count=max(0, active_count - 1),
        missing_consumers=missing_consumers,
    )


def evaluate_watchdog(
    streams: Sequence[StreamObservation], now: datetime
) -> tuple[StreamDecision, ...]:
    """Evaluate a complete offline snapshot without taking operational action.

    Lease expiry is inclusive: a lease expiring exactly at ``now`` is stale.
    Unknown manager or consumer states are reported for operator review instead
    of being interpreted as healthy or as authorization to restart anything.
    """

    now_utc = _as_utc(now, "now")
    stream_values = _require_sequence(streams, "streams")
    checked = tuple(_validate_stream(item) for item in stream_values)
    names = [stream.name for stream in checked]
    if len(names) != len(set(names)):
        raise WatchdogInputError("stream names must be unique")
    ordered = sorted(checked, key=lambda item: item.name)
    return tuple(_evaluate_stream(stream, now_utc) for stream in ordered)
