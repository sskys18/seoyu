from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ops.rollback_check import (
    RollbackCheckError,
    RollbackDrill,
    RollbackSnapshot,
    StreamExpectation,
    StreamState,
    validate_rollback_pair,
)

START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
RELEASE_AT = START + timedelta(hours=1)
RELEASE_SHA256 = "a" * 64
PROFILE_SHA256 = "b" * 64
TEST_VERSION = "synthetic-rollback/v1"
STREAM_IDS = ("stream-a", "stream-b")


def expectations(*, phase_index):
    epoch = phase_index * 10
    return (
        StreamExpectation(
            stream_id="stream-a",
            acknowledged_ids=("ack-a-1", "ack-a-2"),
            committed_effect_ids=("effect-a-1",),
            pre_rollback_owner="writer-a",
            recovered_owner="rollback-a",
            pre_rollback_lease_epoch=epoch + 1,
            recovered_lease_epoch=epoch + 2,
            pre_rollback_checkpoint=100,
            recovered_checkpoint=100,
        ),
        StreamExpectation(
            stream_id="stream-b",
            acknowledged_ids=("ack-b-1",),
            committed_effect_ids=("effect-b-1",),
            pre_rollback_owner="writer-b",
            recovered_owner="rollback-b",
            pre_rollback_lease_epoch=epoch + 3,
            recovered_lease_epoch=epoch + 4,
            pre_rollback_checkpoint=200,
            recovered_checkpoint=201,
        ),
    )


def state(expectation, *, recovered):
    return StreamState(
        stream_id=expectation.stream_id,
        acknowledged_ids=expectation.acknowledged_ids,
        committed_effect_ids=expectation.committed_effect_ids,
        owner=(
            expectation.recovered_owner if recovered else expectation.pre_rollback_owner
        ),
        lease_epoch=(
            expectation.recovered_lease_epoch
            if recovered
            else expectation.pre_rollback_lease_epoch
        ),
        checkpoint=(
            expectation.recovered_checkpoint
            if recovered
            else expectation.pre_rollback_checkpoint
        ),
    )


def snapshot(expectation_values, *, recovered, observed_at=None, ingress_closed=True):
    return RollbackSnapshot(
        observed_at=observed_at,
        ingress_closed=ingress_closed,
        streams=tuple(
            state(expectation, recovered=recovered)
            for expectation in expectation_values
        ),
    )


def drill(phase, *, phase_index=1, stream_ids=STREAM_IDS):
    expectation_values = expectations(phase_index=phase_index)
    if stream_ids != STREAM_IDS:
        expectation_values = tuple(
            replace(item, stream_id=stream_id)
            for item, stream_id in zip(expectation_values, stream_ids, strict=True)
        )
    if phase == "before_writer_release":
        started_at = START
    else:
        started_at = RELEASE_AT + timedelta(minutes=10)
    return RollbackDrill(
        release_sha256=RELEASE_SHA256,
        profile_sha256=PROFILE_SHA256,
        phase=phase,
        test_version=TEST_VERSION,
        started_at=started_at,
        finished_at=started_at + timedelta(minutes=30),
        expected_stream_ids=stream_ids,
        stream_expectations=expectation_values,
        pre_rollback=snapshot(
            expectation_values,
            recovered=False,
            observed_at=started_at + timedelta(minutes=5),
        ),
        recovered=snapshot(
            expectation_values,
            recovered=True,
            observed_at=started_at + timedelta(minutes=20),
        ),
    )


def pair():
    return (
        drill("before_writer_release", phase_index=1),
        drill("after_writer_release", phase_index=2),
    )


def validate(before=None, after=None, *, writer_release_at=RELEASE_AT):
    default_before, default_after = pair()
    return validate_rollback_pair(
        default_before if before is None else before,
        default_after if after is None else after,
        writer_release_at=writer_release_at,
    )


def test_validates_both_synthetic_drills_with_explicit_stream_state():
    report = validate()

    assert report.release_sha256 == RELEASE_SHA256
    assert report.profile_sha256 == PROFILE_SHA256
    assert report.test_version == TEST_VERSION
    assert report.writer_release_at == RELEASE_AT
    assert report.before_writer_release.stream_count == 2
    assert report.before_writer_release.acknowledged_id_count == 3
    assert report.before_writer_release.committed_effect_count == 2
    assert report.after_writer_release.stream_count == 2
    assert report.after_writer_release.acknowledged_id_count == 3
    assert report.after_writer_release.committed_effect_count == 2
    assert "ack-a-1" not in repr(report)


@pytest.mark.parametrize("phase", ["before_writer_release", "after_writer_release"])
def test_rejects_empty_stream_evidence(phase):
    before, after = pair()
    target = before if phase == "before_writer_release" else after
    target = replace(
        target,
        pre_rollback=replace(target.pre_rollback, streams=()),
    )
    with pytest.raises(RollbackCheckError, match="stream evidence must not be empty"):
        validate(
            target if phase == "before_writer_release" else before,
            target if phase == "after_writer_release" else after,
        )


def test_rejects_empty_expected_stream_set():
    before, _ = pair()
    with pytest.raises(RollbackCheckError, match="expected stream IDs"):
        validate(replace(before, expected_stream_ids=()))


@pytest.mark.parametrize("field", ["acknowledged_ids", "committed_effect_ids"])
def test_rejects_empty_expected_acknowledgement_or_effect_evidence(field):
    before, _ = pair()
    expected = replace(before.stream_expectations[0], **{field: ()})
    with pytest.raises(RollbackCheckError, match="explicit non-empty"):
        validate(
            replace(
                before,
                stream_expectations=(expected, *before.stream_expectations[1:]),
            )
        )


def test_rejects_missing_or_extra_streams_in_observation():
    before, _ = pair()
    missing = replace(
        before.pre_rollback,
        streams=before.pre_rollback.streams[:1],
    )
    with pytest.raises(RollbackCheckError, match="stream set differs"):
        validate(replace(before, pre_rollback=missing))

    extra_state = replace(before.pre_rollback.streams[0], stream_id="stream-c")
    extra = replace(
        before.pre_rollback,
        streams=(*before.pre_rollback.streams, extra_state),
    )
    with pytest.raises(RollbackCheckError, match="stream set differs"):
        validate(replace(before, pre_rollback=extra))


def test_rejects_duplicate_observed_streams():
    before, _ = pair()
    duplicate = replace(
        before.pre_rollback,
        streams=(*before.pre_rollback.streams, before.pre_rollback.streams[0]),
    )
    with pytest.raises(RollbackCheckError, match="stream IDs must be unique"):
        validate(replace(before, pre_rollback=duplicate))


def test_rejects_lost_acknowledged_id_and_unexpected_acknowledgement():
    before, _ = pair()
    stream = before.recovered.streams[0]
    lost = replace(stream, acknowledged_ids=("ack-a-1",))
    recovered = replace(
        before.recovered,
        streams=(lost, *before.recovered.streams[1:]),
    )
    with pytest.raises(RollbackCheckError, match="acknowledged IDs were lost"):
        validate(replace(before, recovered=recovered))

    unexpected = replace(
        stream, acknowledged_ids=(*stream.acknowledged_ids, "ack-extra")
    )
    recovered = replace(
        before.recovered,
        streams=(unexpected, *before.recovered.streams[1:]),
    )
    with pytest.raises(RollbackCheckError, match="unexpected acknowledged IDs"):
        validate(replace(before, recovered=recovered))


def test_rejects_duplicate_acknowledgement_ids():
    before, _ = pair()
    stream = before.pre_rollback.streams[0]
    duplicated = replace(stream, acknowledged_ids=(*stream.acknowledged_ids, "ack-a-1"))
    observed = replace(
        before.pre_rollback,
        streams=(duplicated, *before.pre_rollback.streams[1:]),
    )
    with pytest.raises(
        RollbackCheckError,
        match="acknowledgement IDs must not contain duplicates",
    ):
        validate(replace(before, pre_rollback=observed))


def test_rejects_missing_or_unexpected_committed_effects():
    before, _ = pair()
    stream = before.recovered.streams[0]
    missing = replace(stream, committed_effect_ids=("effect-other",))
    recovered = replace(
        before.recovered,
        streams=(missing, *before.recovered.streams[1:]),
    )
    with pytest.raises(RollbackCheckError, match="committed effects differ"):
        validate(replace(before, recovered=recovered))

    duplicate = replace(
        stream,
        committed_effect_ids=("effect-a-1", "effect-a-1"),
    )
    recovered = replace(
        before.recovered,
        streams=(duplicate, *before.recovered.streams[1:]),
    )
    with pytest.raises(
        RollbackCheckError,
        match="committed effect IDs must not contain duplicates",
    ):
        validate(replace(before, recovered=recovered))


def test_rejects_duplicate_effect_ids_in_expected_streams():
    before, _ = pair()
    duplicate = replace(
        before.stream_expectations[1],
        committed_effect_ids=("effect-a-1",),
    )
    expectations_with_duplicate = (
        before.stream_expectations[0],
        duplicate,
    )
    with pytest.raises(RollbackCheckError, match="globally unique"):
        validate(replace(before, stream_expectations=expectations_with_duplicate))


@pytest.mark.parametrize("snapshot_field", ["pre_rollback", "recovered"])
def test_rejects_open_or_unproven_ingress(snapshot_field):
    before, _ = pair()
    observed = getattr(before, snapshot_field)
    with pytest.raises(RollbackCheckError, match="ingress must be explicitly closed"):
        validate(
            replace(
                before,
                **{snapshot_field: replace(observed, ingress_closed=False)},
            )
        )


def test_rejects_owner_lease_epoch_and_checkpoint_mismatches():
    before, _ = pair()
    stream = before.recovered.streams[0]
    wrong_owner = replace(stream, owner="unexpected-owner")
    with pytest.raises(RollbackCheckError, match="owner, lease epoch, or checkpoint"):
        validate(
            replace(
                before,
                recovered=replace(
                    before.recovered,
                    streams=(wrong_owner, *before.recovered.streams[1:]),
                ),
            )
        )

    regressed_epoch = replace(before.stream_expectations[0], recovered_lease_epoch=1)
    with pytest.raises(RollbackCheckError, match="lease epoch regressed"):
        validate(
            replace(
                before,
                stream_expectations=(regressed_epoch, *before.stream_expectations[1:]),
            )
        )

    regressed_checkpoint = replace(
        before.stream_expectations[0], recovered_checkpoint=99
    )
    with pytest.raises(RollbackCheckError, match="checkpoint regressed"):
        validate(
            replace(
                before,
                stream_expectations=(
                    regressed_checkpoint,
                    *before.stream_expectations[1:],
                ),
            )
        )


def test_owner_change_requires_a_new_lease_epoch():
    before, _ = pair()
    invalid = replace(
        before.stream_expectations[0],
        recovered_lease_epoch=before.stream_expectations[0].pre_rollback_lease_epoch,
    )
    with pytest.raises(RollbackCheckError, match="owner change requires a newer"):
        validate(
            replace(
                before,
                stream_expectations=(invalid, *before.stream_expectations[1:]),
            )
        )


@pytest.mark.parametrize("field", ["release_sha256", "profile_sha256", "test_version"])
def test_pair_must_bind_the_same_release_profile_and_test(field):
    before, after = pair()
    changed = "c" * 64 if field.endswith("sha256") else "different-test/v1"
    with pytest.raises(RollbackCheckError, match="same release, profile, and test"):
        validate(before, replace(after, **{field: changed}))


def test_pair_must_bind_the_same_exact_stream_set():
    before, _ = pair()
    after = drill(
        "after_writer_release",
        phase_index=2,
        stream_ids=("stream-a", "stream-c"),
    )
    with pytest.raises(RollbackCheckError, match="same exact stream set"):
        validate(before, after)


def test_rejects_phase_label_mismatch():
    before, _after = pair()
    with pytest.raises(RollbackCheckError, match="phase does not match"):
        validate(replace(before, phase="after_writer_release"))


def test_drills_must_strictly_straddle_writer_release_time():
    before, after = pair()
    with pytest.raises(RollbackCheckError, match="do not straddle"):
        validate(before, after, writer_release_at=before.started_at)

    overlaps_release = replace(after, started_at=RELEASE_AT)
    with pytest.raises(RollbackCheckError, match="do not straddle"):
        validate(before, overlaps_release)


def test_rejects_naive_and_out_of_bounds_timestamps():
    before, _ = pair()
    with pytest.raises(RollbackCheckError, match="timezone-aware"):
        validate(replace(before, started_at=before.started_at.replace(tzinfo=None)))

    out_of_bounds = replace(
        before.recovered,
        observed_at=before.finished_at + timedelta(seconds=1),
    )
    with pytest.raises(RollbackCheckError, match="outside drill time bounds"):
        validate(replace(before, recovered=out_of_bounds))


def test_rejects_reversed_snapshot_order_and_invalid_digest():
    before, _ = pair()
    reversed_recovery = replace(
        before.recovered,
        observed_at=before.pre_rollback.observed_at,
    )
    with pytest.raises(RollbackCheckError, match="outside drill time bounds"):
        validate(replace(before, recovered=reversed_recovery))

    with pytest.raises(RollbackCheckError, match="SHA-256 digests"):
        validate(replace(before, release_sha256="not-a-digest"))
