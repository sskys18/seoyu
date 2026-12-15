"""Tests for local synthetic usage aggregation."""

from datetime import UTC, datetime

import pytest

from ops.usage import UsageError, aggregate_usage

START = datetime(2026, 12, 1, tzinfo=UTC)
END = datetime(2026, 12, 2, tzinfo=UTC)


def event(
    event_id="event-1",
    *,
    occurred_at="2026-12-01T00:00:00Z",
    session_id="session-private",
    input_tokens=10,
    cached_input_tokens=3,
    output_tokens=4,
):
    return {
        "event_id": event_id,
        "occurred_at": occurred_at,
        "session_id": session_id,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens,
    }


def snapshot(
    session_id="session-private",
    owner="owner-private",
    effective_at="2026-11-30T00:00:00Z",
):
    return {
        "session_id": session_id,
        "owner": owner,
        "effective_at": effective_at,
    }


def test_uses_half_open_window_and_counts_cached_input_separately():
    report = aggregate_usage(
        [
            event("before", occurred_at="2026-11-30T23:59:59Z"),
            event("at-start"),
            event(
                "inside",
                occurred_at="2026-12-01T12:00:00Z",
                input_tokens=6,
                cached_input_tokens=2,
                output_tokens=1,
            ),
            event("at-end", occurred_at="2026-12-02T00:00:00Z"),
        ],
        [snapshot()],
        START,
        END,
    )

    assert report.totals.event_count == 2
    assert report.totals.session_count == 1
    assert report.totals.input_tokens == 16
    assert report.totals.cached_input_tokens == 5
    assert report.totals.uncached_input_tokens == 11
    assert report.totals.output_tokens == 5
    assert report.owner_groups == (report.totals,)


def test_uses_ownership_effective_at_each_event_and_hides_private_labels():
    report = aggregate_usage(
        [
            event(
                "earlier",
                occurred_at="2026-12-01T09:59:59Z",
                input_tokens=2,
                cached_input_tokens=1,
            ),
            event("after-change", occurred_at="2026-12-01T10:00:00Z", input_tokens=5),
            event(
                "other-session",
                occurred_at="2026-12-01T11:00:00Z",
                session_id="another-private-session",
                input_tokens=7,
            ),
        ],
        [
            snapshot(owner="secret-owner-alpha"),
            snapshot(owner="secret-owner-beta", effective_at="2026-12-01T10:00:00Z"),
            snapshot(
                session_id="another-private-session",
                owner="secret-owner-beta",
            ),
        ],
        START,
        END,
    )

    assert report.totals.input_tokens == 14
    assert [group.input_tokens for group in report.owner_groups] == [2, 12]
    rendered = repr(report)
    for private_label in (
        "secret-owner-alpha",
        "secret-owner-beta",
        "session-private",
        "another-private-session",
        "earlier",
        "after-change",
    ):
        assert private_label not in rendered


def test_deduplicates_only_identical_event_ids():
    duplicate = event()
    report = aggregate_usage(
        [duplicate, dict(duplicate)],
        [snapshot()],
        START,
        END,
    )

    assert report.totals.event_count == 1
    assert report.totals.input_tokens == 10

    with pytest.raises(UsageError, match="conflicting records"):
        aggregate_usage(
            [duplicate, event(input_tokens=11)],
            [snapshot()],
            START,
            END,
        )


@pytest.mark.parametrize(
    ("record", "expected_error"),
    [
        (event() | {"output_tokens": None}, "output_tokens"),
        (
            {key: value for key, value in event().items() if key != "session_id"},
            "missing required fields",
        ),
    ],
)
def test_rejects_incomplete_or_invalid_usage_fields(record, expected_error):
    with pytest.raises(UsageError, match=expected_error):
        aggregate_usage([record], [snapshot()], START, END)


@pytest.mark.parametrize(
    "record",
    [
        {key: value for key, value in snapshot().items() if key != "owner"},
        snapshot(owner=" "),
    ],
)
def test_rejects_missing_or_empty_ownership_fields(record):
    with pytest.raises(UsageError):
        aggregate_usage([event()], [record], START, END)


def test_requires_an_event_time_ownership_snapshot():
    with pytest.raises(UsageError, match="predates"):
        aggregate_usage(
            [event()],
            [snapshot(effective_at="2026-12-01T00:00:01Z")],
            START,
            END,
        )

    with pytest.raises(UsageError, match="no ownership snapshot"):
        aggregate_usage([event()], [], START, END)


def test_rejects_conflicting_owner_snapshots_at_the_same_instant():
    with pytest.raises(UsageError, match="conflicting owners"):
        aggregate_usage(
            [event()],
            [snapshot(owner="owner-one"), snapshot(owner="owner-two")],
            START,
            END,
        )


def test_rejects_naive_timestamps_invalid_bounds_and_impossible_cache_counts():
    with pytest.raises(UsageError, match="timezone-aware"):
        aggregate_usage(
            [event(occurred_at="2026-12-01T00:00:00")],
            [snapshot()],
            START,
            END,
        )

    with pytest.raises(UsageError, match="earlier"):
        aggregate_usage([], [], END, START)

    with pytest.raises(UsageError, match="cannot exceed"):
        aggregate_usage(
            [event(input_tokens=2, cached_input_tokens=3)],
            [snapshot()],
            START,
            END,
        )
