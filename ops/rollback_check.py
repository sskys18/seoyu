"""Strict offline validation of paired synthetic writer-rollback drills.

The validator compares caller-supplied, typed observations only. It does not
read evidence files, verify signatures or provenance, contact services, or
perform rollback actions. Callers must provide explicit non-empty expected
stream, acknowledgement, and committed-effect sets for both drills.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

RollbackPhase = Literal["before_writer_release", "after_writer_release"]

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


class RollbackCheckError(ValueError):
    """A rollback drill is malformed or fails an explicit recovery check."""


@dataclass(frozen=True, slots=True)
class StreamExpectation:
    """Explicit per-stream IDs and state expected around one rollback."""

    stream_id: str
    acknowledged_ids: tuple[str, ...]
    committed_effect_ids: tuple[str, ...]
    pre_rollback_owner: str
    recovered_owner: str
    pre_rollback_lease_epoch: int
    recovered_lease_epoch: int
    pre_rollback_checkpoint: int
    recovered_checkpoint: int


@dataclass(frozen=True, slots=True)
class StreamState:
    """One observed stream state at a drill snapshot."""

    stream_id: str
    acknowledged_ids: tuple[str, ...]
    committed_effect_ids: tuple[str, ...]
    owner: str
    lease_epoch: int
    checkpoint: int


@dataclass(frozen=True, slots=True)
class RollbackSnapshot:
    """A timestamped stream inventory with ingress explicitly closed."""

    observed_at: datetime
    ingress_closed: bool
    streams: tuple[StreamState, ...]


@dataclass(frozen=True, slots=True)
class RollbackDrill:
    """A single rollback drill bound to a release and profile digest."""

    release_sha256: str
    profile_sha256: str
    phase: RollbackPhase
    test_version: str
    started_at: datetime
    finished_at: datetime
    expected_stream_ids: tuple[str, ...]
    stream_expectations: tuple[StreamExpectation, ...]
    pre_rollback: RollbackSnapshot
    recovered: RollbackSnapshot


@dataclass(frozen=True, slots=True)
class DrillReport:
    """Counts only; raw stream and event identifiers are not returned."""

    phase: RollbackPhase
    stream_count: int
    acknowledged_id_count: int
    committed_effect_count: int


@dataclass(frozen=True, slots=True)
class RollbackReport:
    """Safe summary for a validated pair of drills."""

    release_sha256: str
    profile_sha256: str
    test_version: str
    writer_release_at: datetime
    before_writer_release: DrillReport
    after_writer_release: DrillReport


def _require_name(value: object, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or "\x00" in value
    ):
        raise RollbackCheckError(f"{field} must be a non-empty identifier")
    return value


def _require_sequence(value: object, field: str) -> tuple[object, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise RollbackCheckError(f"{field} must be a sequence")
    return tuple(value)


def _require_ids(value: object, field: str) -> tuple[str, ...]:
    values = _require_sequence(value, field)
    if not values:
        raise RollbackCheckError(f"explicit non-empty {field} are required")
    checked = tuple(_require_name(item, field) for item in values)
    if len(checked) != len(set(checked)):
        raise RollbackCheckError(f"{field} must not contain duplicates")
    return checked


def _nonnegative_int(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise RollbackCheckError(f"{field} must be a non-negative integer")
    return value


def _as_utc(value: object, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise RollbackCheckError(f"{field} must be a timezone-aware datetime")
    try:
        if value.tzinfo is None or value.utcoffset() is None:
            raise RollbackCheckError(f"{field} must be a timezone-aware datetime")
        return value.astimezone(UTC)
    except RollbackCheckError:
        raise
    except (TypeError, OverflowError, ValueError, OSError):
        raise RollbackCheckError(
            f"{field} must be a valid timezone-aware datetime"
        ) from None


def _validate_expectation(value: object) -> StreamExpectation:
    if not isinstance(value, StreamExpectation):
        raise RollbackCheckError("each stream expectation must be a StreamExpectation")
    _require_name(value.stream_id, "stream id")
    _require_ids(value.acknowledged_ids, "acknowledgement IDs")
    _require_ids(value.committed_effect_ids, "committed effect IDs")
    pre_owner = _require_name(value.pre_rollback_owner, "pre-rollback owner")
    recovered_owner = _require_name(value.recovered_owner, "recovered owner")
    pre_epoch = _nonnegative_int(
        value.pre_rollback_lease_epoch, "pre-rollback lease epoch"
    )
    recovered_epoch = _nonnegative_int(
        value.recovered_lease_epoch, "recovered lease epoch"
    )
    pre_checkpoint = _nonnegative_int(
        value.pre_rollback_checkpoint, "pre-rollback checkpoint"
    )
    recovered_checkpoint = _nonnegative_int(
        value.recovered_checkpoint, "recovered checkpoint"
    )
    if recovered_epoch < pre_epoch:
        raise RollbackCheckError("recovered lease epoch regressed")
    if pre_owner != recovered_owner and recovered_epoch <= pre_epoch:
        raise RollbackCheckError("owner change requires a newer lease epoch")
    if recovered_checkpoint < pre_checkpoint:
        raise RollbackCheckError("recovered checkpoint regressed")
    return value


def _validate_snapshot(
    snapshot: object,
    *,
    field: str,
    expected_streams: frozenset[str],
    expectations: dict[str, StreamExpectation],
    recovered: bool,
) -> datetime:
    if not isinstance(snapshot, RollbackSnapshot):
        raise RollbackCheckError(f"{field} must be a RollbackSnapshot")
    observed_at = _as_utc(snapshot.observed_at, f"{field} timestamp")
    if type(snapshot.ingress_closed) is not bool or not snapshot.ingress_closed:
        raise RollbackCheckError(f"{field} ingress must be explicitly closed")

    stream_values = _require_sequence(snapshot.streams, f"{field} streams")
    if not stream_values:
        raise RollbackCheckError(f"{field} stream evidence must not be empty")

    seen_streams: set[str] = set()
    seen_effects: set[str] = set()
    for raw_state in stream_values:
        if not isinstance(raw_state, StreamState):
            raise RollbackCheckError("each observed stream must be a StreamState")
        stream_id = _require_name(raw_state.stream_id, "stream id")
        if stream_id in seen_streams:
            raise RollbackCheckError("observed stream IDs must be unique")
        seen_streams.add(stream_id)
        expected = expectations.get(stream_id)
        if expected is None:
            raise RollbackCheckError("observed stream set differs from expected set")

        acknowledged = _require_ids(
            raw_state.acknowledged_ids, "observed acknowledgement IDs"
        )
        expected_acknowledged = frozenset(expected.acknowledged_ids)
        observed_acknowledged = frozenset(acknowledged)
        if not expected_acknowledged <= observed_acknowledged:
            raise RollbackCheckError("acknowledged IDs were lost")
        if observed_acknowledged != expected_acknowledged:
            raise RollbackCheckError("unexpected acknowledged IDs were observed")

        effects = _require_ids(
            raw_state.committed_effect_ids, "observed committed effect IDs"
        )
        expected_effects = frozenset(expected.committed_effect_ids)
        observed_effects = frozenset(effects)
        if observed_effects != expected_effects:
            raise RollbackCheckError("committed effects differ from expected set")
        if any(effect_id in seen_effects for effect_id in effects):
            raise RollbackCheckError("duplicate committed effects were observed")
        seen_effects.update(effects)

        owner = _require_name(raw_state.owner, "observed owner")
        epoch = _nonnegative_int(raw_state.lease_epoch, "observed lease epoch")
        checkpoint = _nonnegative_int(raw_state.checkpoint, "observed checkpoint")
        if recovered:
            expected_owner = expected.recovered_owner
            expected_epoch = expected.recovered_lease_epoch
            expected_checkpoint = expected.recovered_checkpoint
        else:
            expected_owner = expected.pre_rollback_owner
            expected_epoch = expected.pre_rollback_lease_epoch
            expected_checkpoint = expected.pre_rollback_checkpoint
        if (owner, epoch, checkpoint) != (
            expected_owner,
            expected_epoch,
            expected_checkpoint,
        ):
            raise RollbackCheckError("owner, lease epoch, or checkpoint mismatch")

    if seen_streams != expected_streams:
        raise RollbackCheckError("observed stream set differs from expected set")
    return observed_at


def _validate_drill(
    drill: object, phase: RollbackPhase
) -> tuple[DrillReport, datetime, datetime]:
    if not isinstance(drill, RollbackDrill):
        raise RollbackCheckError("each drill must be a RollbackDrill")
    if drill.phase != phase:
        raise RollbackCheckError("drill phase does not match its position in the pair")
    for digest in (drill.release_sha256, drill.profile_sha256):
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise RollbackCheckError("release and profile SHA-256 digests are required")
    _require_name(drill.test_version, "test version")

    started_at = _as_utc(drill.started_at, "drill start")
    finished_at = _as_utc(drill.finished_at, "drill finish")
    if started_at >= finished_at:
        raise RollbackCheckError("drill time bounds are empty or reversed")

    expected_stream_values = _require_ids(
        drill.expected_stream_ids, "expected stream IDs"
    )
    expected_streams = frozenset(expected_stream_values)
    expectation_values = _require_sequence(
        drill.stream_expectations, "stream expectations"
    )
    if not expectation_values:
        raise RollbackCheckError("explicit per-stream expectations are required")
    expectations: dict[str, StreamExpectation] = {}
    for raw_expectation in expectation_values:
        expectation = _validate_expectation(raw_expectation)
        if expectation.stream_id in expectations:
            raise RollbackCheckError("stream expectations must be unique")
        expectations[expectation.stream_id] = expectation
    if set(expectations) != expected_streams:
        raise RollbackCheckError("expectation stream set differs from expected set")

    acknowledged_count = sum(
        len(expectation.acknowledged_ids) for expectation in expectations.values()
    )
    effect_ids = [
        effect_id
        for expectation in expectations.values()
        for effect_id in expectation.committed_effect_ids
    ]
    if len(effect_ids) != len(set(effect_ids)):
        raise RollbackCheckError(
            "expected committed effect IDs must be globally unique"
        )

    pre_at = _validate_snapshot(
        drill.pre_rollback,
        field="pre-rollback",
        expected_streams=expected_streams,
        expectations=expectations,
        recovered=False,
    )
    recovered_at = _validate_snapshot(
        drill.recovered,
        field="recovered",
        expected_streams=expected_streams,
        expectations=expectations,
        recovered=True,
    )
    if not started_at <= pre_at < recovered_at <= finished_at:
        raise RollbackCheckError("snapshot timestamps are outside drill time bounds")

    return (
        DrillReport(
            phase=phase,
            stream_count=len(expected_streams),
            acknowledged_id_count=acknowledged_count,
            committed_effect_count=len(effect_ids),
        ),
        started_at,
        finished_at,
    )


def validate_rollback_pair(
    before_writer_release: RollbackDrill,
    after_writer_release: RollbackDrill,
    *,
    writer_release_at: datetime,
) -> RollbackReport:
    """Validate paired drills strictly straddling a supplied writer-release time.

    Both drills must use the same release SHA, profile digest, test version, and
    exact expected stream set. Each drill independently supplies exact expected
    acknowledgement/effect IDs, owners, lease epochs, and checkpoints. All
    snapshots must show closed ingress and fit in their drill's aware timestamp
    bounds; the first drill must finish before, and the second start after, the
    writer-release instant. Effect IDs are treated as globally unique within a
    snapshot. This checks the provided observations only, not their provenance.
    """
    before_report, _before_start, before_finish = _validate_drill(
        before_writer_release, "before_writer_release"
    )
    after_report, after_start, _ = _validate_drill(
        after_writer_release, "after_writer_release"
    )
    release_at = _as_utc(writer_release_at, "writer release time")

    before = before_writer_release
    after = after_writer_release
    if (
        before.release_sha256 != after.release_sha256
        or before.profile_sha256 != after.profile_sha256
        or before.test_version != after.test_version
    ):
        raise RollbackCheckError(
            "drills are not bound to the same release, profile, and test"
        )
    if frozenset(before.expected_stream_ids) != frozenset(after.expected_stream_ids):
        raise RollbackCheckError("drills do not cover the same exact stream set")
    if not before_finish < release_at < after_start:
        raise RollbackCheckError("drill time bounds do not straddle writer release")

    return RollbackReport(
        release_sha256=before.release_sha256,
        profile_sha256=before.profile_sha256,
        test_version=before.test_version,
        writer_release_at=release_at,
        before_writer_release=before_report,
        after_writer_release=after_report,
    )
