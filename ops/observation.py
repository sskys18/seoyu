"""Pure, strict evaluation of supplied G5 observation evidence.

This module only validates in-memory records. It does not read host state, files,
services, or the network, and it never performs operational actions.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

Phase = Literal["A", "M", "B"]
WindowName = Literal["24h", "7d"]

_RELEASE_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_PROFILE_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_WINDOW_DURATIONS = {"24h": timedelta(hours=24), "7d": timedelta(days=7)}
_WINDOW_ORDER = {"24h": 0, "7d": 1}


class ObservationError(ValueError):
    """Supplied G5 observation evidence is malformed or inconsistent."""


@dataclass(frozen=True, slots=True)
class WindowBoundary:
    """The UTC half-open bounds for one required observation window."""

    name: WindowName
    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class NoTrafficExpectation:
    """A planned interval in which one stream is expected to have no effects."""

    window: WindowName
    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class StreamExpectation:
    """Expected owners, schedule, and quiet intervals for one inventory stream."""

    name: str
    enabled_owners: tuple[str, ...]
    paused_owners: tuple[str, ...]
    expected_schedule: str
    no_traffic: tuple[NoTrafficExpectation, ...]


@dataclass(frozen=True, slots=True)
class CoverageInterval:
    """An interval during which the stream's observation source was available."""

    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class TrafficEffect:
    """One observed effect; IDs are unique within each window and stream set."""

    effect_id: str
    owner: str
    at: datetime
    artificial: bool


@dataclass(frozen=True, slots=True)
class LeaseSample:
    """A supplied lease observation at a point within a stream window."""

    owner: str
    observed_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class NoTrafficEvidence:
    """Evidence reference for one expected no-traffic interval."""

    window: WindowName
    start: datetime
    end: datetime
    evidence_ref: str


@dataclass(frozen=True, slots=True)
class GapObservation:
    """A reported activity gap, separate from observation-source coverage."""

    start: datetime
    end: datetime
    reason: str
    evidence_ref: str | None


@dataclass(frozen=True, slots=True)
class StreamWindowObservation:
    """One stream's supplied evidence for either required time window."""

    window: WindowName
    enabled_owners: tuple[str, ...]
    paused_owners: tuple[str, ...]
    observed_schedule: str
    coverage: tuple[CoverageInterval, ...]
    effects: tuple[TrafficEffect, ...]
    leases: tuple[LeaseSample, ...]
    no_traffic_evidence: tuple[NoTrafficEvidence, ...]
    gaps: tuple[GapObservation, ...]


@dataclass(frozen=True, slots=True)
class StreamObservation:
    """The supplied window evidence for one stream in the expected inventory."""

    name: str
    windows: tuple[StreamWindowObservation, ...]


@dataclass(frozen=True, slots=True)
class ObservationReport:
    """Validated immutable evidence, including expected quiet-window proofs."""

    phase: Phase
    release_sha: str
    profile_digest: str
    windows: tuple[WindowBoundary, ...]
    expected_streams: tuple[StreamExpectation, ...]
    streams: tuple[StreamObservation, ...]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ObservationError(message)


def _require_text(value: object, field: str) -> str:
    _require(
        isinstance(value, str)
        and bool(value.strip())
        and value == value.strip()
        and "\x00" not in value,
        f"{field} must be non-empty trimmed text",
    )
    return value


def _as_utc(value: object, field: str) -> datetime:
    _require(isinstance(value, datetime), f"{field} must be a timezone-aware datetime")
    try:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ObservationError(f"{field} must be a timezone-aware datetime")
        return value.astimezone(UTC)
    except ObservationError:
        raise
    except (OverflowError, TypeError, ValueError, OSError):
        raise ObservationError(
            f"{field} must be a valid timezone-aware datetime"
        ) from None


def _sequence(value: object, field: str) -> tuple[object, ...]:
    _require(
        isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)),
        f"{field} must be a sequence",
    )
    return tuple(value)


def _window_name(value: object, field: str) -> WindowName:
    _require(
        isinstance(value, str) and value in _WINDOW_DURATIONS,
        f"{field} must be 24h or 7d",
    )
    return value


def _owners(value: object, field: str) -> tuple[str, ...]:
    owners = tuple(_require_text(item, field) for item in _sequence(value, field))
    _require(len(owners) == len(set(owners)), f"{field} must not contain duplicates")
    return tuple(sorted(owners))


def _validate_boundaries(value: object) -> tuple[WindowBoundary, ...]:
    boundaries = _sequence(value, "windows")
    _require(len(boundaries) == 2, "exactly 24h and 7d windows are required")
    checked: dict[str, WindowBoundary] = {}
    for item in boundaries:
        _require(
            isinstance(item, WindowBoundary), "each window must be a WindowBoundary"
        )
        name = _window_name(item.name, "window name")
        _require(name not in checked, "window names must be unique")
        start = _as_utc(item.start, "window start")
        end = _as_utc(item.end, "window end")
        _require(
            end - start == _WINDOW_DURATIONS[name],
            f"{name} window has invalid duration",
        )
        checked[name] = WindowBoundary(name, start, end)
    _require(
        set(checked) == set(_WINDOW_DURATIONS),
        "exactly 24h and 7d windows are required",
    )
    _require(checked["24h"].end == checked["7d"].end, "windows must have a common end")
    return tuple(checked[name] for name in ("24h", "7d"))


def _validate_expectations(
    value: object, boundaries: dict[str, WindowBoundary]
) -> tuple[StreamExpectation, ...]:
    expectations = _sequence(value, "expected_streams")
    _require(bool(expectations), "expected stream inventory must not be empty")
    checked: list[StreamExpectation] = []
    names: set[str] = set()
    for item in expectations:
        _require(
            isinstance(item, StreamExpectation),
            "each expectation must be a StreamExpectation",
        )
        name = _require_text(item.name, "stream name")
        _require(name not in names, "expected stream names must be unique")
        names.add(name)
        enabled = _owners(item.enabled_owners, "enabled owners")
        paused = _owners(item.paused_owners, "paused owners")
        _require(
            not set(enabled).intersection(paused),
            "an owner cannot be enabled and paused",
        )
        schedule = _require_text(item.expected_schedule, "expected schedule")
        no_traffic: list[NoTrafficExpectation] = []
        seen_quiet: set[tuple[str, datetime, datetime]] = set()
        for expected in _sequence(item.no_traffic, "no_traffic"):
            _require(
                isinstance(expected, NoTrafficExpectation),
                "each no-traffic expectation must be a NoTrafficExpectation",
            )
            window = _window_name(expected.window, "no-traffic window")
            start = _as_utc(expected.start, "no-traffic start")
            end = _as_utc(expected.end, "no-traffic end")
            boundary = boundaries[window]
            _require(
                boundary.start <= start < end <= boundary.end,
                "no-traffic interval must be inside its window",
            )
            identity = (window, start, end)
            _require(
                identity not in seen_quiet, "no-traffic expectations must be unique"
            )
            seen_quiet.add(identity)
            no_traffic.append(NoTrafficExpectation(window, start, end))
        no_traffic.sort(
            key=lambda item: (_WINDOW_ORDER[item.window], item.start, item.end)
        )
        for left, right in itertools.pairwise(no_traffic):
            if left.window == right.window:
                _require(
                    left.end <= right.start, "no-traffic intervals must not overlap"
                )
        checked.append(
            StreamExpectation(name, enabled, paused, schedule, tuple(no_traffic))
        )
    return tuple(sorted(checked, key=lambda item: item.name))


def _validate_coverage(
    value: object, boundary: WindowBoundary
) -> tuple[CoverageInterval, ...]:
    intervals: list[CoverageInterval] = []
    for item in _sequence(value, "coverage"):
        _require(
            isinstance(item, CoverageInterval),
            "each coverage item must be a CoverageInterval",
        )
        start = _as_utc(item.start, "coverage start")
        end = _as_utc(item.end, "coverage end")
        _require(
            boundary.start <= start < end <= boundary.end,
            "coverage interval is outside its window",
        )
        intervals.append(CoverageInterval(start, end))
    _require(bool(intervals), "coverage must span the complete window")
    _require(
        intervals[0].start == boundary.start,
        "coverage must start at the window boundary",
    )
    previous_end = intervals[0].end
    for interval in intervals[1:]:
        _require(
            interval.start == previous_end,
            "coverage must be continuous without gaps or overlap",
        )
        previous_end = interval.end
    _require(previous_end == boundary.end, "coverage must end at the window boundary")
    return tuple(intervals)


def _validate_stream_window(
    value: object,
    expectation: StreamExpectation,
    boundary: WindowBoundary,
    effect_ids: dict[str, set[str]],
) -> StreamWindowObservation:
    _require(
        isinstance(value, StreamWindowObservation),
        "each stream window must be a StreamWindowObservation",
    )
    name = _window_name(value.window, "stream window")
    _require(name == boundary.name, "stream window does not match its boundary")
    enabled = _owners(value.enabled_owners, "observed enabled owners")
    paused = _owners(value.paused_owners, "observed paused owners")
    _require(
        not set(enabled).intersection(paused),
        "an owner cannot be observed enabled and paused",
    )
    _require(
        enabled == expectation.enabled_owners,
        "enabled owners do not match the expected inventory",
    )
    _require(
        paused == expectation.paused_owners,
        "paused owners do not match the expected inventory",
    )
    schedule = _require_text(value.observed_schedule, "observed schedule")
    _require(schedule == expectation.expected_schedule, "schedule drift")
    coverage = _validate_coverage(value.coverage, boundary)

    effects: list[TrafficEffect] = []
    for item in _sequence(value.effects, "effects"):
        _require(isinstance(item, TrafficEffect), "each effect must be a TrafficEffect")
        effect_id = _require_text(item.effect_id, "effect id")
        owner = _require_text(item.owner, "effect owner")
        at = _as_utc(item.at, "effect time")
        _require(type(item.artificial) is bool, "artificial must be a bool")
        _require(not item.artificial, "artificial traffic is not allowed")
        _require(boundary.start <= at < boundary.end, "effect is outside its window")
        _require(owner in enabled, "effect owner is not enabled")
        effect = TrafficEffect(effect_id, owner, at, item.artificial)
        window_effect_ids = effect_ids.setdefault(name, set())
        _require(effect_id not in window_effect_ids, "duplicate effect")
        window_effect_ids.add(effect_id)
        effects.append(effect)
    effects.sort(key=lambda item: (item.at, item.effect_id))

    leases: list[LeaseSample] = []
    seen_leases: set[tuple[str, datetime]] = set()
    for item in _sequence(value.leases, "leases"):
        _require(isinstance(item, LeaseSample), "each lease must be a LeaseSample")
        owner = _require_text(item.owner, "lease owner")
        observed_at = _as_utc(item.observed_at, "lease observation time")
        expires_at = _as_utc(item.expires_at, "lease expiry")
        _require(owner in enabled, "lease owner is not enabled")
        _require(
            boundary.start <= observed_at <= boundary.end,
            "lease observation is outside its window",
        )
        _require(expires_at > observed_at, "stale lease")
        identity = (owner, observed_at)
        _require(identity not in seen_leases, "duplicate lease sample")
        seen_leases.add(identity)
        leases.append(LeaseSample(owner, observed_at, expires_at))
    leases.sort(key=lambda item: (item.observed_at, item.owner, item.expires_at))

    evidence: list[NoTrafficEvidence] = []
    seen_evidence: set[tuple[str, datetime, datetime]] = set()
    for item in _sequence(value.no_traffic_evidence, "no_traffic_evidence"):
        _require(
            isinstance(item, NoTrafficEvidence),
            "each no-traffic item must be a NoTrafficEvidence",
        )
        evidence_window = _window_name(item.window, "no-traffic evidence window")
        start = _as_utc(item.start, "no-traffic evidence start")
        end = _as_utc(item.end, "no-traffic evidence end")
        evidence_ref = _require_text(item.evidence_ref, "no-traffic evidence reference")
        _require(evidence_window == name, "no-traffic evidence has the wrong window")
        _require(
            boundary.start <= start < end <= boundary.end,
            "no-traffic evidence is outside its window",
        )
        identity = (evidence_window, start, end)
        _require(identity not in seen_evidence, "no-traffic evidence must be unique")
        seen_evidence.add(identity)
        evidence.append(NoTrafficEvidence(evidence_window, start, end, evidence_ref))
    evidence.sort(key=lambda item: (item.start, item.end, item.evidence_ref))

    expected_no_traffic = tuple(
        item for item in expectation.no_traffic if item.window == name
    )
    expected_identities = {
        (item.window, item.start, item.end) for item in expected_no_traffic
    }
    _require(
        seen_evidence == expected_identities,
        "expected no-traffic windows must be preserved with evidence",
    )
    for item in evidence:
        _require(
            not any(item.start <= effect.at < item.end for effect in effects),
            "traffic occurred in an expected no-traffic window",
        )

    gaps: list[GapObservation] = []
    seen_gaps: set[tuple[datetime, datetime]] = set()
    for item in _sequence(value.gaps, "gaps"):
        _require(isinstance(item, GapObservation), "each gap must be a GapObservation")
        start = _as_utc(item.start, "gap start")
        end = _as_utc(item.end, "gap end")
        _require(
            boundary.start <= start < end <= boundary.end, "gap is outside its window"
        )
        reason = _require_text(item.reason, "gap reason")
        _require(item.evidence_ref is not None, "unexplained gap")
        evidence_ref = _require_text(item.evidence_ref, "gap evidence reference")
        identity = (start, end)
        _require(identity not in seen_gaps, "gap intervals must be unique")
        seen_gaps.add(identity)
        gaps.append(GapObservation(start, end, reason, evidence_ref))
    gaps.sort(key=lambda item: (item.start, item.end))
    for left, right in itertools.pairwise(gaps):
        _require(left.end <= right.start, "gap intervals must not overlap")

    return StreamWindowObservation(
        name,
        enabled,
        paused,
        schedule,
        coverage,
        tuple(effects),
        tuple(leases),
        tuple(evidence),
        tuple(gaps),
    )


def _validate_stream(
    value: object,
    expectation: StreamExpectation,
    boundaries: dict[str, WindowBoundary],
    effect_ids: dict[str, set[str]],
) -> StreamObservation:
    _require(
        isinstance(value, StreamObservation), "each stream must be a StreamObservation"
    )
    name = _require_text(value.name, "observed stream name")
    _require(name == expectation.name, "stream name does not match expected inventory")
    windows: dict[str, StreamWindowObservation] = {}
    for item in _sequence(value.windows, "stream windows"):
        _require(
            isinstance(item, StreamWindowObservation),
            "each stream window must be a StreamWindowObservation",
        )
        window_name = _window_name(item.window, "stream window")
        _require(window_name not in windows, "stream windows must be unique")
        windows[window_name] = _validate_stream_window(
            item, expectation, boundaries[window_name], effect_ids
        )
    _require(
        set(windows) == set(_WINDOW_DURATIONS), "each stream needs 24h and 7d evidence"
    )

    short = windows["24h"]
    long = windows["7d"]
    short_effects = {item.effect_id: item for item in short.effects}
    long_effects = {item.effect_id: item for item in long.effects}
    _require(
        all(
            long_effects.get(effect_id) == effect
            for effect_id, effect in short_effects.items()
        ),
        "24h effects must match the overlapping 7d evidence",
    )
    short_start = boundaries["24h"].start
    _require(
        all(
            effect.at < short_start or short_effects.get(effect_id) == effect
            for effect_id, effect in long_effects.items()
        ),
        "7d effects in the 24h interval must match 24h evidence",
    )
    return StreamObservation(name, tuple(windows[item] for item in ("24h", "7d")))


def evaluate_observation(
    *,
    phase: Phase,
    release_sha: str,
    profile_digest: str,
    expected_streams: Sequence[StreamExpectation],
    windows: Sequence[WindowBoundary],
    observations: Sequence[StreamObservation],
) -> ObservationReport:
    """Validate one A/M/B report against its exact inventory and time windows.

    Windows use half-open UTC bounds. The 24h window must be the final 24 hours
    of the 7d window. Effects are unique per window; the same effect may appear
    in both overlapping windows only when its complete record is identical.
    Every expected quiet interval must retain a matching evidence reference.
    """

    _require(
        isinstance(phase, str) and phase in ("A", "M", "B"),
        "phase must be A, M, or B",
    )
    _require(
        isinstance(release_sha, str)
        and _RELEASE_SHA_RE.fullmatch(release_sha) is not None,
        "release SHA must be 40 or 64 lowercase hexadecimal characters",
    )
    _require(
        isinstance(profile_digest, str)
        and _PROFILE_DIGEST_RE.fullmatch(profile_digest) is not None,
        "profile digest must be 64 lowercase hexadecimal characters",
    )
    boundary_values = _validate_boundaries(windows)
    boundaries = {item.name: item for item in boundary_values}
    expectations = _validate_expectations(expected_streams, boundaries)

    observation_values = _sequence(observations, "observations")
    expected_by_name = {item.name: item for item in expectations}
    observation_names: list[str] = []
    for item in observation_values:
        _require(
            isinstance(item, StreamObservation),
            "each stream must be a StreamObservation",
        )
        observation_names.append(_require_text(item.name, "observed stream name"))
    _require(
        len(observation_names) == len(set(observation_names)),
        "observed stream names must be unique",
    )
    _require(
        set(observation_names) == set(expected_by_name),
        "observed stream inventory does not exactly match expectations",
    )

    effect_ids: dict[str, set[str]] = {}
    checked_by_name: dict[str, StreamObservation] = {}
    for item in observation_values:
        expectation = expected_by_name[item.name]
        checked_by_name[item.name] = _validate_stream(
            item, expectation, boundaries, effect_ids
        )
    return ObservationReport(
        phase,
        release_sha,
        profile_digest,
        boundary_values,
        expectations,
        tuple(checked_by_name[name] for name in sorted(checked_by_name)),
    )
