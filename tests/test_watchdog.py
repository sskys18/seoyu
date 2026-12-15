"""Synthetic tests for offline watchdog classification and fail-closed input."""

from datetime import UTC, datetime, timedelta

import pytest

from ops.watchdog import (
    ConsumerObservation,
    LeaseObservation,
    StreamObservation,
    WatchdogInputError,
    evaluate_watchdog,
)

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def consumer(consumer_id="worker-1", state="running"):
    return ConsumerObservation(consumer_id, state)


def lease(consumer_id="worker-1", expires_at=None):
    return LeaseObservation(consumer_id, expires_at or NOW + timedelta(minutes=1))


DEFAULT_CONSUMERS = (consumer(),)
DEFAULT_LEASES = (lease(),)


def stream(
    name="mail",
    *,
    mode="continuous",
    state="running",
    consumers=DEFAULT_CONSUMERS,
    leases=DEFAULT_LEASES,
    maintenance_hold=False,
):
    return StreamObservation(
        name,
        mode,
        state,
        consumers=consumers,
        leases=leases,
        maintenance_hold=maintenance_hold,
    )


def decide(observation):
    return evaluate_watchdog((observation,), NOW)[0]


def test_healthy_continuous_stream_with_owned_lease_needs_no_response():
    decision = decide(stream())

    assert decision.status == "healthy"
    assert decision.operator_response == "none"
    assert decision.active_lease_count == 1
    assert decision.stale_lease_count == 0
    assert decision.duplicate_lease_count == 0
    assert decision.missing_consumers == ()


@pytest.mark.parametrize("manager_state", ["stopped", "inactive", "idle"])
def test_scheduled_idle_states_are_normal_transients(manager_state):
    decision = decide(
        stream(
            mode="scheduled",
            state=manager_state,
            consumers=(),
            leases=(),
        )
    )

    assert decision.status == "scheduled_transient"
    assert decision.operator_response == "none"
    assert decision.reasons == ("scheduled_transient",)


def test_scheduled_startup_is_transient_not_a_restart_authorization():
    decision = decide(
        stream(mode="scheduled", state="starting", consumers=(), leases=())
    )

    assert decision.status == "scheduled_transient"
    assert decision.operator_response == "none"
    assert "service_transient" in decision.reasons


def test_running_scheduled_service_still_requires_a_current_lease():
    decision = decide(
        stream(mode="scheduled", state="running", consumers=(), leases=())
    )

    assert decision.status == "attention_required"
    assert decision.operator_response == "operator_review"
    assert "missing_lease" in decision.reasons


def test_continuous_transient_state_only_requests_monitoring():
    decision = decide(stream(state="restarting", consumers=(), leases=()))

    assert decision.status == "transient"
    assert decision.operator_response == "monitor"


@pytest.mark.parametrize("manager_state", ["stopped", "failed", "unhealthy"])
def test_unexpected_stopped_or_unhealthy_continuous_service_needs_review(
    manager_state,
):
    decision = decide(stream(state=manager_state, consumers=(), leases=()))

    assert decision.status == "attention_required"
    assert decision.operator_response == "operator_review"
    assert (
        "service_stopped" in decision.reasons or "service_unhealthy" in decision.reasons
    )


def test_disabled_service_is_distinct_from_a_failed_continuous_service():
    decision = decide(stream(mode="disabled", state="stopped", consumers=(), leases=()))

    assert decision.status == "disabled"
    assert decision.operator_response == "none"


def test_running_disabled_service_is_reported_for_operator_review():
    decision = decide(stream(mode="disabled", state="running", consumers=(), leases=()))

    assert decision.status == "attention_required"
    assert decision.operator_response == "operator_review"
    assert "disabled_service_running" in decision.reasons


def test_maintenance_hold_defers_response_without_hiding_lease_findings():
    observation = stream(
        state="stopped",
        consumers=(),
        leases=(lease("absent-worker"),),
        maintenance_hold=True,
    )
    decision = decide(observation)

    assert decision.status == "maintenance_hold"
    assert decision.operator_response == "defer_for_maintenance"
    assert "missing_consumer" in decision.reasons
    assert "lease_with_inactive_service" in decision.reasons


def test_unknown_manager_state_fails_closed_even_during_maintenance():
    decision = decide(stream(state="restarting-ish", maintenance_hold=True))

    assert decision.status == "unknown_manager_state"
    assert decision.operator_response == "operator_review"
    assert "unknown_manager_state" in decision.reasons
    assert "maintenance_hold" in decision.reasons


def test_unknown_consumer_state_fails_closed():
    decision = decide(stream(consumers=(consumer(state="maybe-running"),)))

    assert decision.status == "unknown_consumer_state"
    assert decision.operator_response == "operator_review"
    assert "unknown_consumer_state" in decision.reasons


def test_expiry_at_now_is_stale_and_requires_review():
    decision = decide(stream(leases=(lease(expires_at=NOW),)))

    assert decision.active_lease_count == 0
    assert decision.stale_lease_count == 1
    assert decision.status == "attention_required"
    assert decision.operator_response == "operator_review"
    assert "stale_lease" in decision.reasons


def test_stale_leases_do_not_inflate_active_duplicate_count():
    decision = decide(
        stream(
            leases=(
                lease(expires_at=NOW),
                lease(expires_at=NOW - timedelta(seconds=1)),
                lease(),
            )
        )
    )

    assert decision.active_lease_count == 1
    assert decision.stale_lease_count == 2
    assert decision.duplicate_lease_count == 0


def test_duplicate_active_leases_and_missing_consumer_are_both_reported():
    decision = decide(
        stream(
            consumers=(consumer("present-worker"),),
            leases=(lease("absent-worker"), lease("present-worker")),
        )
    )

    assert decision.active_lease_count == 2
    assert decision.duplicate_lease_count == 1
    assert decision.missing_consumers == ("absent-worker",)
    assert "duplicate_lease" in decision.reasons
    assert "missing_consumer" in decision.reasons
    assert decision.operator_response == "operator_review"


def test_running_service_without_an_active_lease_is_an_anomaly():
    decision = decide(stream(leases=()))

    assert decision.status == "attention_required"
    assert decision.operator_response == "operator_review"
    assert "missing_lease" in decision.reasons


@pytest.mark.parametrize(
    ("consumer_state", "reason"),
    [("stopped", "consumer_stopped"), ("failed", "consumer_unhealthy")],
)
def test_active_lease_owned_by_stopped_or_unhealthy_consumer_is_flagged(
    consumer_state, reason
):
    decision = decide(stream(consumers=(consumer(state=consumer_state),)))

    assert decision.status == "attention_required"
    assert decision.operator_response == "operator_review"
    assert reason in decision.reasons


def test_stream_decisions_are_sorted_and_independent():
    decisions = evaluate_watchdog(
        (
            stream("zeta", state="running"),
            stream("alpha", mode="scheduled", state="stopped", consumers=(), leases=()),
        ),
        NOW,
    )

    assert [(item.stream, item.status) for item in decisions] == [
        ("alpha", "scheduled_transient"),
        ("zeta", "healthy"),
    ]


@pytest.mark.parametrize(
    "streams, now",
    [
        ("not-a-stream-sequence", NOW),
        ((object(),), NOW),
        ((stream(mode="manual"),), NOW),
        ((stream(state=""),), NOW),
        ((stream(maintenance_hold=1),), NOW),
        ((stream(consumers=(consumer(), consumer())),), NOW),
        ((stream(consumers=(object(),)),), NOW),
        ((stream(leases=(object(),)),), NOW),
        ((stream(leases=(lease(expires_at=datetime(2026, 6, 1, 12, 0)),)),), NOW),
        ((stream(name=" "),), NOW),
        ((stream("mail"), stream("mail")), NOW),
        ((stream(),), datetime(2026, 6, 1, 12, 0)),
        ((stream(),), "2026-06-01T12:00:00Z"),
    ],
)
def test_malformed_observations_are_rejected(streams, now):
    with pytest.raises(WatchdogInputError):
        evaluate_watchdog(streams, now)


def test_input_records_are_not_modified():
    consumers = [consumer()]
    leases = [lease()]
    observation = stream(consumers=consumers, leases=leases)
    original_consumers = tuple(consumers)
    original_leases = tuple(leases)

    evaluate_watchdog((observation,), NOW)

    assert tuple(consumers) == original_consumers
    assert tuple(leases) == original_leases
