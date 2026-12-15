"""Synthetic tests for strict offline G5 observation evaluation."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ops.observation import (
    CoverageInterval,
    GapObservation,
    LeaseSample,
    NoTrafficEvidence,
    NoTrafficExpectation,
    ObservationError,
    StreamExpectation,
    StreamObservation,
    StreamWindowObservation,
    TrafficEffect,
    WindowBoundary,
    evaluate_observation,
)

END = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
RELEASE_SHA = "a" * 40
PROFILE_DIGEST = "b" * 64


def boundaries(end=END):
    return (
        WindowBoundary("24h", end - timedelta(hours=24), end),
        WindowBoundary("7d", end - timedelta(days=7), end),
    )


def expectation(name="mail"):
    short, long = boundaries()
    return StreamExpectation(
        name,
        ("enabled-owner",),
        ("paused-owner",),
        "0 * * * *",
        (
            NoTrafficExpectation(
                "24h",
                short.start + timedelta(hours=1),
                short.start + timedelta(hours=2),
            ),
            NoTrafficExpectation(
                "7d",
                long.start + timedelta(days=1),
                long.start + timedelta(days=1, hours=1),
            ),
        ),
    )


def stream_window(name, boundary, *, effects=(), no_traffic_evidence=(), gaps=()):
    return StreamWindowObservation(
        name,
        ("enabled-owner",),
        ("paused-owner",),
        "0 * * * *",
        (CoverageInterval(boundary.start, boundary.end),),
        tuple(effects),
        (
            LeaseSample(
                "enabled-owner", boundary.end, boundary.end + timedelta(hours=1)
            ),
        ),
        tuple(no_traffic_evidence),
        tuple(gaps),
    )


def valid_observation(
    *, phase="A", expected=None, window_values=None, stream_values=None
):
    expected = (expectation(),) if expected is None else expected
    window_values = boundaries() if window_values is None else window_values
    short, long = window_values
    recent = TrafficEffect(
        "effect-recent", "enabled-owner", END - timedelta(hours=12), False
    )
    older = TrafficEffect(
        "effect-older", "enabled-owner", END - timedelta(days=5), False
    )
    quiet_short = expected[0].no_traffic[0]
    quiet_long = expected[0].no_traffic[1]
    if stream_values is None:
        stream_values = (
            StreamObservation(
                "mail",
                (
                    stream_window(
                        "24h",
                        short,
                        effects=(recent,),
                        no_traffic_evidence=(
                            NoTrafficEvidence(
                                "24h",
                                quiet_short.start,
                                quiet_short.end,
                                "proof:quiet-24h",
                            ),
                        ),
                    ),
                    stream_window(
                        "7d",
                        long,
                        effects=(older, recent),
                        no_traffic_evidence=(
                            NoTrafficEvidence(
                                "7d", quiet_long.start, quiet_long.end, "proof:quiet-7d"
                            ),
                        ),
                    ),
                ),
            ),
        )
    return evaluate_observation(
        phase=phase,
        release_sha=RELEASE_SHA,
        profile_digest=PROFILE_DIGEST,
        expected_streams=expected,
        windows=window_values,
        observations=stream_values,
    )


def test_accepts_all_three_phases_and_preserves_evidence_backed_quiet_windows():
    for phase in ("A", "M", "B"):
        report = valid_observation(phase=phase)

        assert report.phase == phase
        assert [(window.name, window.end) for window in report.windows] == [
            ("24h", END),
            ("7d", END),
        ]
        assert report.expected_streams[0].no_traffic == expectation().no_traffic
        assert [
            (item.window, item.evidence_ref)
            for stream in report.streams
            for window in stream.windows
            for item in window.no_traffic_evidence
        ] == [("24h", "proof:quiet-24h"), ("7d", "proof:quiet-7d")]


def test_requires_exact_stream_inventory():
    with pytest.raises(ObservationError, match="does not exactly match"):
        valid_observation(stream_values=())

    extra = StreamObservation("other", ())
    with pytest.raises(ObservationError, match="does not exactly match"):
        valid_observation(stream_values=(StreamObservation("mail", ()), extra))


def test_requires_exact_enabled_and_paused_owner_sets():
    report = valid_observation()
    stream = report.streams[0]
    short = stream.windows[0]
    bad_short = replace(short, enabled_owners=("enabled-owner", "unexpected"))
    bad_stream = replace(stream, windows=(bad_short, stream.windows[1]))

    with pytest.raises(ObservationError, match="enabled owners"):
        valid_observation(stream_values=(bad_stream,))

    bad_short = replace(short, paused_owners=())
    bad_stream = replace(stream, windows=(bad_short, stream.windows[1]))
    with pytest.raises(ObservationError, match="paused owners"):
        valid_observation(stream_values=(bad_stream,))


def test_rejects_duplicate_or_overlapping_expected_owners():
    with pytest.raises(ObservationError, match="must not contain duplicates"):
        valid_observation(
            expected=(
                StreamExpectation(
                    "mail", ("owner", "owner"), (), "schedule", expectation().no_traffic
                ),
            ),
            stream_values=(),
        )

    with pytest.raises(ObservationError, match="cannot be enabled and paused"):
        valid_observation(
            expected=(
                StreamExpectation(
                    "mail", ("owner",), ("owner",), "schedule", expectation().no_traffic
                ),
            ),
            stream_values=(),
        )


def test_requires_complete_continuous_coverage_for_each_window():
    report = valid_observation()
    stream = report.streams[0]
    short = stream.windows[0]
    boundary = boundaries()[0]
    split_coverage = (
        CoverageInterval(boundary.start, boundary.start + timedelta(hours=12)),
        CoverageInterval(boundary.start + timedelta(hours=12, seconds=1), boundary.end),
    )
    bad_short = replace(short, coverage=split_coverage)
    bad_stream = replace(stream, windows=(bad_short, stream.windows[1]))

    with pytest.raises(ObservationError, match="continuous"):
        valid_observation(stream_values=(bad_stream,))


def test_accepts_adjacent_coverage_intervals_without_gaps():
    report = valid_observation()
    stream = report.streams[0]
    short = stream.windows[0]
    boundary = boundaries()[0]
    midpoint = boundary.start + timedelta(hours=12)
    valid_short = replace(
        short,
        coverage=(
            CoverageInterval(boundary.start, midpoint),
            CoverageInterval(midpoint, boundary.end),
        ),
    )
    valid_stream = replace(stream, windows=(valid_short, stream.windows[1]))

    assert (
        valid_observation(stream_values=(valid_stream,)).streams[0].windows[0].coverage
        == valid_short.coverage
    )


def test_requires_no_traffic_proof_and_rejects_effects_inside_expected_quiet_window():
    report = valid_observation()
    stream = report.streams[0]
    short = stream.windows[0]

    no_proof = replace(short, no_traffic_evidence=())
    with pytest.raises(ObservationError, match="preserved with evidence"):
        valid_observation(
            stream_values=(replace(stream, windows=(no_proof, stream.windows[1])),)
        )

    quiet = expectation().no_traffic[0]
    quiet_effect = TrafficEffect("effect-quiet", "enabled-owner", quiet.start, False)
    bad_short = replace(short, effects=short.effects + (quiet_effect,))
    long = stream.windows[1]
    matching_long = replace(long, effects=long.effects + (quiet_effect,))
    with pytest.raises(ObservationError, match="expected no-traffic"):
        valid_observation(
            stream_values=(replace(stream, windows=(bad_short, matching_long)),)
        )


def test_rejects_duplicate_effects_and_keeps_identical_overlap_across_windows():
    report = valid_observation()
    stream = report.streams[0]
    short = stream.windows[0]
    duplicate = replace(short, effects=short.effects + short.effects)
    with pytest.raises(ObservationError, match="duplicate effect"):
        valid_observation(
            stream_values=(replace(stream, windows=(duplicate, stream.windows[1])),)
        )

    assert [effect.effect_id for effect in report.streams[0].windows[0].effects] == [
        "effect-recent"
    ]
    assert [effect.effect_id for effect in report.streams[0].windows[1].effects] == [
        "effect-older",
        "effect-recent",
    ]


def test_rejects_duplicate_effect_ids_across_streams():
    report = valid_observation()
    mail = report.streams[0]
    archive = StreamObservation(
        "archive",
        tuple(
            replace(
                window,
                enabled_owners=("archive-owner",),
                paused_owners=(),
                effects=tuple(
                    replace(effect, owner="archive-owner") for effect in window.effects
                ),
                leases=(),
                no_traffic_evidence=(),
            )
            for window in mail.windows
        ),
    )
    expectations = (
        expectation(),
        StreamExpectation("archive", ("archive-owner",), (), "0 * * * *", ()),
    )

    with pytest.raises(ObservationError, match="duplicate effect"):
        valid_observation(expected=expectations, stream_values=(mail, archive))


def test_requires_consistent_effect_records_in_overlapping_windows():
    report = valid_observation()
    stream = report.streams[0]
    long = stream.windows[1]
    changed = replace(long.effects[1], at=END - timedelta(hours=11))
    bad_long = replace(long, effects=(long.effects[0], changed))

    with pytest.raises(ObservationError, match="match the overlapping"):
        valid_observation(
            stream_values=(replace(stream, windows=(stream.windows[0], bad_long)),)
        )


def test_rejects_artificial_traffic():
    report = valid_observation()
    stream = report.streams[0]
    short = stream.windows[0]
    artificial = replace(short.effects[0], artificial=True)
    bad_short = replace(short, effects=(artificial,))

    with pytest.raises(ObservationError, match="artificial traffic"):
        valid_observation(
            stream_values=(replace(stream, windows=(bad_short, stream.windows[1])),)
        )


def test_rejects_stale_leases_including_expiry_at_observation_time():
    report = valid_observation()
    stream = report.streams[0]
    short = stream.windows[0]
    stale = LeaseSample("enabled-owner", END, END)
    bad_short = replace(short, leases=(stale,))

    with pytest.raises(ObservationError, match="stale lease"):
        valid_observation(
            stream_values=(replace(stream, windows=(bad_short, stream.windows[1])),)
        )


def test_rejects_schedule_drift():
    report = valid_observation()
    stream = report.streams[0]
    bad_short = replace(stream.windows[0], observed_schedule="5 * * * *")

    with pytest.raises(ObservationError, match="schedule drift"):
        valid_observation(
            stream_values=(replace(stream, windows=(bad_short, stream.windows[1])),)
        )


def test_requires_evidence_for_reported_gaps_and_retains_explained_gap_evidence():
    report = valid_observation()
    stream = report.streams[0]
    short = stream.windows[0]
    boundary = boundaries()[0]
    gap = GapObservation(
        boundary.start + timedelta(hours=5),
        boundary.start + timedelta(hours=6),
        "source maintenance",
        None,
    )
    bad_short = replace(short, gaps=(gap,))
    with pytest.raises(ObservationError, match="unexplained gap"):
        valid_observation(
            stream_values=(replace(stream, windows=(bad_short, stream.windows[1])),)
        )

    explained = replace(gap, evidence_ref="proof:maintenance")
    good_short = replace(short, gaps=(explained,))
    report = valid_observation(
        stream_values=(replace(stream, windows=(good_short, stream.windows[1])),)
    )
    assert report.streams[0].windows[0].gaps == (explained,)


def test_rejects_wrong_window_lengths_or_different_window_ends():
    short, long = boundaries()
    invalid_short = replace(short, start=short.start + timedelta(minutes=1))
    with pytest.raises(ObservationError, match="invalid duration"):
        valid_observation(window_values=(invalid_short, long))

    invalid_long = replace(
        long,
        start=long.start - timedelta(seconds=1),
        end=long.end - timedelta(seconds=1),
    )
    with pytest.raises(ObservationError, match="common end"):
        valid_observation(window_values=(short, invalid_long))


def test_rejects_invalid_phase_hashes_and_naive_timestamps():
    with pytest.raises(ObservationError, match="phase"):
        valid_observation(phase="C")

    with pytest.raises(ObservationError, match="release SHA"):
        evaluate_observation(
            phase="A",
            release_sha="not-a-sha",
            profile_digest=PROFILE_DIGEST,
            expected_streams=(expectation(),),
            windows=boundaries(),
            observations=(),
        )

    with pytest.raises(ObservationError, match="window start"):
        invalid = WindowBoundary("24h", datetime(2026, 12, 14, 12), END)
        valid_observation(window_values=(invalid, boundaries()[1]))


def test_evaluator_does_not_mutate_input_sequences():
    expected = [expectation()]
    input_windows = list(boundaries())
    report = valid_observation(expected=expected, window_values=input_windows)

    assert expected == [expectation()]
    assert input_windows == list(boundaries())
    assert isinstance(report.expected_streams, tuple)
    assert isinstance(report.streams, tuple)
