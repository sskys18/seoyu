"""Synthetic state-machine tests for incident and health transitions."""

from datetime import UTC, datetime, timedelta

import pytest

from ops.status_watch import StatusObservation, StatusWatch, StatusWatchError

START = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def observation(
    minute,
    *,
    health="healthy",
    incidents=(),
    asleep=False,
):
    return StatusObservation(
        START + timedelta(minutes=minute), health, incidents, asleep
    )


def watch(grace=timedelta(minutes=3)):
    return StatusWatch(wake_grace=grace)


def test_initial_baseline_is_silent_even_with_existing_failures():
    state = watch()

    assert (
        state.observe(observation(0, health="unhealthy", incidents=("disk", "network")))
        == ()
    )
    assert state.pending == ()
    assert (
        state.observe(observation(1, health="unhealthy", incidents=("disk", "network")))
        == ()
    )
    assert state.pending == ()


def test_health_and_incident_changes_emit_once_in_stable_order():
    state = watch()
    state.observe(observation(0))

    created = state.observe(
        observation(1, health="unhealthy", incidents=("network", "disk"))
    )

    assert [
        (item.kind, item.subject, item.previous, item.current) for item in created
    ] == [
        ("health", "system", "healthy", "unhealthy"),
        ("incident", "disk", "inactive", "active"),
        ("incident", "network", "inactive", "active"),
    ]
    assert [item.transition_id for item in created] == [1, 2, 3]
    assert (
        state.observe(observation(2, health="unhealthy", incidents=("disk", "network")))
        == ()
    )
    assert state.pending == created


def test_sleep_observation_cannot_clear_health_or_resolve_incident():
    state = watch()
    state.observe(observation(0, health="unhealthy", incidents=("disk",)))

    assert (
        state.observe(observation(1, health="healthy", incidents=(), asleep=True)) == ()
    )
    assert state.pending == ()
    assert state.observe(observation(2, health="unhealthy", incidents=("disk",))) == ()
    assert state.observe(observation(5, health="unhealthy", incidents=("disk",))) == ()
    assert state.pending == ()

    recovered = state.observe(observation(6, health="healthy"))
    assert [(item.kind, item.previous, item.current) for item in recovered] == [
        ("health", "unhealthy", "healthy"),
        ("incident", "active", "inactive"),
    ]


def test_wake_grace_coalesces_changes_and_emits_persistent_state_at_boundary():
    state = watch(timedelta(minutes=3))
    state.observe(observation(0))
    state.observe(observation(1, asleep=True, health="healthy"))

    assert (
        state.observe(observation(2, health="unhealthy", incidents=("network",))) == ()
    )
    assert (
        state.observe(observation(4, health="unhealthy", incidents=("network",))) == ()
    )
    assert state.pending == ()

    created = state.observe(observation(5, health="unhealthy", incidents=("network",)))
    assert [(item.kind, item.current) for item in created] == [
        ("health", "unhealthy"),
        ("incident", "active"),
    ]
    assert all(item.at == START + timedelta(minutes=5) for item in created)


def test_changes_that_clear_during_wake_grace_do_not_create_alerts():
    state = watch(timedelta(minutes=3))
    state.observe(observation(0))
    state.observe(observation(1, asleep=True))
    assert state.observe(observation(2, health="unhealthy")) == ()
    assert state.observe(observation(4, health="healthy")) == ()
    assert state.observe(observation(5, health="healthy")) == ()
    assert state.pending == ()


def test_failed_notification_keeps_pending_until_explicit_receipt():
    state = watch()
    state.observe(observation(0))
    failed_delivery = state.observe(
        observation(1, health="unhealthy", incidents=("disk",))
    )

    assert len(failed_delivery) == 2
    assert state.observe(observation(2, health="unhealthy", incidents=("disk",))) == ()
    assert state.pending == failed_delivery

    recovery = state.observe(observation(3))
    assert len(recovery) == 2
    assert state.pending == failed_delivery + recovery

    state.acknowledge((failed_delivery[0].transition_id,))
    assert state.pending == (failed_delivery[1],) + recovery
    state.acknowledge((failed_delivery[0].transition_id,))
    assert state.pending == (failed_delivery[1],) + recovery

    with pytest.raises(StatusWatchError, match="unknown transition"):
        state.acknowledge((10_000,))
    assert state.pending == (failed_delivery[1],) + recovery


def test_invalid_observations_and_receipts_are_rejected_without_state_change():
    state = watch()
    state.observe(observation(1))

    with pytest.raises(StatusWatchError, match="must not move backwards"):
        state.observe(observation(0, health="unhealthy"))
    with pytest.raises(StatusWatchError, match="timezone-aware"):
        state.observe(StatusObservation(datetime(2026, 12, 15, 12), "healthy"))
    with pytest.raises(StatusWatchError, match="unique"):
        state.observe(observation(2, incidents=("disk", "disk")))
    with pytest.raises(StatusWatchError, match="positive integers"):
        state.acknowledge((True,))

    assert state.pending == ()
    assert state.observe(observation(2)) == ()
