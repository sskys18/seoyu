from __future__ import annotations

import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from threading import Event

import pytest

from mac.dispatch import DispatchError, DispatchStore, Receipt, dispatch_slot

ANCHOR = datetime(2025, 1, 1, tzinfo=UTC)


def _store(tmp_path):
    return DispatchStore(tmp_path / "private-state")


def _dispatch(
    store,
    execute,
    scheduled_at,
    *,
    now=None,
    grace=timedelta(minutes=10),
):
    return dispatch_slot(
        store,
        "weekly-summary",
        scheduled_at,
        wake_grace=grace,
        execute=execute,
        now=now,
    )


def test_store_uses_private_directory_and_database_modes(tmp_path):
    store = _store(tmp_path)

    assert stat.S_IMODE(store.directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.database.stat().st_mode) == 0o600


def test_existing_non_private_directory_is_rejected_without_chmod(tmp_path):
    state_dir = tmp_path / "shared-state"
    state_dir.mkdir()
    state_dir.chmod(0o755)

    with pytest.raises(DispatchError, match="must be mode 0700"):
        DispatchStore(state_dir)

    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o755


def test_expired_history_is_discarded_before_current_slot_dispatch(tmp_path):
    store = _store(tmp_path)
    scheduled_at = ANCHOR + timedelta(hours=3)
    now = scheduled_at + timedelta(minutes=5)
    calls = []

    expired_history = _dispatch(
        store,
        lambda: calls.append("historical") or Receipt("old-run", "success"),
        ANCHOR + timedelta(hours=2),
        now=now,
    )
    result = _dispatch(
        store,
        lambda: calls.append("latest") or Receipt("run-3", "success"),
        scheduled_at,
        now=now,
    )

    assert expired_history.status == "expired"
    assert result.status == "success"
    assert result.scheduled_at == scheduled_at
    assert calls == ["latest"]
    with sqlite3.connect(store.database) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM dispatch_once").fetchone()[0] == 1
        )


def test_wake_grace_includes_its_boundary_and_expires_after_it(tmp_path):
    store = _store(tmp_path)
    called = []
    slot = ANCHOR + timedelta(hours=1)
    at_boundary = _dispatch(
        store,
        lambda: called.append("boundary") or Receipt("boundary-run", "success"),
        slot,
        now=slot + timedelta(minutes=10),
    )
    expired = _dispatch(
        store,
        lambda: called.append("expired") or Receipt("late-run", "success"),
        ANCHOR + timedelta(hours=2),
        now=ANCHOR + timedelta(hours=2, minutes=10, seconds=1),
    )

    assert at_boundary.status == "success"
    assert at_boundary.scheduled_at == slot
    assert expired.status == "expired"
    assert called == ["boundary"]


def test_explicit_failure_receipt_is_persisted_and_never_retried(tmp_path):
    store = _store(tmp_path)
    now = ANCHOR + timedelta(minutes=1)
    calls = []
    failed = _dispatch(
        store,
        lambda: (
            calls.append("run")
            or Receipt("failure-run", "failure", failure_code="exit_nonzero")
        ),
        now,
        now=now,
    )
    duplicate = _dispatch(
        store,
        lambda: calls.append("retry") or Receipt("retry-run", "success"),
        now,
        now=now,
    )

    assert failed.status == "failure"
    assert failed.receipt_id == "failure-run"
    assert failed.failure_code == "exit_nonzero"
    assert duplicate == failed
    assert calls == ["run"]


def test_exception_records_unknown_and_suppresses_future_attempts(tmp_path):
    store = _store(tmp_path)
    now = ANCHOR + timedelta(minutes=1)
    calls = []

    def uncertain_workflow():
        calls.append("run")
        raise RuntimeError("synthetic details must not be persisted")

    first = _dispatch(store, uncertain_workflow, now, now=now)
    second = _dispatch(
        store,
        lambda: calls.append("retry") or Receipt("retry-run", "success"),
        now,
        now=now,
    )

    assert first.status == "unknown"
    assert second.status == "unknown"
    assert calls == ["run"]
    with sqlite3.connect(store.database) as connection:
        row = connection.execute(
            "SELECT state, receipt_id, failure_code FROM dispatch_once"
        ).fetchone()
    assert row == ("unknown", None, None)
    assert b"synthetic details" not in store.database.read_bytes()


def test_missing_receipt_is_unknown_and_does_not_allow_retry(tmp_path):
    store = _store(tmp_path)
    slot = ANCHOR + timedelta(minutes=1)
    calls = []

    first = _dispatch(store, lambda: calls.append("run"), slot, now=slot)
    second = _dispatch(
        store,
        lambda: calls.append("retry") or Receipt("retry-run", "success"),
        slot,
        now=slot,
    )

    assert first.status == second.status == "unknown"
    assert calls == ["run"]


def test_concurrent_dispatchers_share_one_durable_claim(tmp_path):
    store = _store(tmp_path)
    now = ANCHOR + timedelta(minutes=1)
    entered = Event()
    release = Event()
    calls = []

    def blocking_workflow():
        calls.append("first")
        entered.set()
        assert release.wait(timeout=5)
        return Receipt("concurrent-run", "success")

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(lambda: _dispatch(store, blocking_workflow, now, now=now))
        try:
            assert entered.wait(timeout=5)
            other_store = DispatchStore(store.directory)
            concurrent = _dispatch(
                other_store,
                lambda: calls.append("second") or Receipt("duplicate", "success"),
                now,
                now=now,
            )
        finally:
            release.set()
        completed = first.result(timeout=5)

    assert concurrent.status == "unknown"
    assert completed.status == "success"
    assert calls == ["first"]
    assert (
        _dispatch(
            store,
            lambda: calls.append("later") or Receipt("later", "success"),
            now,
            now=now,
        )
        == completed
    )
    assert calls == ["first"]


def test_future_occurrence_is_not_due_and_naive_time_is_rejected(tmp_path):
    store = _store(tmp_path)
    called = []
    now = ANCHOR
    scheduled_at = now + timedelta(seconds=1)

    not_due = _dispatch(
        store,
        lambda: called.append("run"),
        scheduled_at,
        now=now,
    )
    assert not_due.status == "not_due"
    assert not_due.scheduled_at == scheduled_at
    assert called == []

    try:
        _dispatch(
            store,
            lambda: called.append("run"),
            datetime(2025, 1, 1, 0, 1),
            now=now,
        )
    except ValueError as exc:
        assert "timezone-aware" in str(exc)
    else:
        raise AssertionError("naive dispatch time was accepted")


def test_concrete_fall_back_instants_get_distinct_once_markers(tmp_path):
    store = _store(tmp_path)
    first_slot = datetime(2025, 11, 2, 1, 30, tzinfo=timezone(timedelta(hours=-4)))
    second_slot = datetime(2025, 11, 2, 1, 30, tzinfo=timezone(timedelta(hours=-5)))
    calls = []

    first = _dispatch(
        store,
        lambda: calls.append("first") or Receipt("first-run", "success"),
        first_slot,
        now=first_slot,
    )
    second = _dispatch(
        store,
        lambda: calls.append("second") or Receipt("second-run", "success"),
        second_slot,
        now=second_slot,
    )

    assert first.status == second.status == "success"
    assert first.scheduled_at != second.scheduled_at
    assert calls == ["first", "second"]
