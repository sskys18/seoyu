import hashlib
import sqlite3

import pytest

from ops import restore_check
from ops.restore_check import (
    RestoreCheckError,
    RestoreExpectation,
    StateExpectation,
    validate_restore,
    validate_timed_restore,
)

CURSOR_VALUE = "synthetic-cursor-marker"
EPOCH_VALUE = 17


@pytest.fixture
def recovery_file(tmp_path):
    database = tmp_path.resolve() / "synthetic-recovery.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
        connection.execute(
            "CREATE TABLE child ("
            "id INTEGER PRIMARY KEY, "
            "parent_id INTEGER NOT NULL REFERENCES parent(id))"
        )
        connection.execute(
            "CREATE TABLE guarded (value INTEGER NOT NULL CHECK (value > 0))"
        )
        connection.execute(
            "CREATE TABLE recovery_state (name TEXT, cursor TEXT, epoch INTEGER)"
        )
        connection.execute("INSERT INTO parent VALUES (1)")
        connection.execute("INSERT INTO child VALUES (1, 1)")
        connection.execute("INSERT INTO guarded VALUES (1)")
        connection.execute(
            "INSERT INTO recovery_state VALUES (?, ?, ?)",
            ("primary", CURSOR_VALUE, EPOCH_VALUE),
        )
    return database


def digest(database):
    return hashlib.sha256(database.read_bytes()).hexdigest()


def expectations():
    return {
        "parent": 1,
        "child": 1,
        "guarded": 1,
        "recovery_state": 1,
    }


def state_expectations(cursor=CURSOR_VALUE, epoch=EPOCH_VALUE):
    return (
        StateExpectation("recovery_state", "name", "primary", "cursor", cursor),
        StateExpectation("recovery_state", "name", "primary", "epoch", epoch),
    )


def timed_checks(database):
    cursor, epoch = state_expectations()
    return {
        "store": RestoreExpectation(
            expected_sha256=digest(database),
            expected_row_counts=expectations(),
            cursor_expectations=(cursor,),
            epoch_expectations=(epoch,),
        )
    }


@pytest.mark.parametrize("duration", [3600, 3600.01])
def test_restore_deadline_includes_final_validation(
    recovery_file, monkeypatch, duration
):
    expected = timed_checks(recovery_file)
    clock = [10]
    monkeypatch.setattr(restore_check.time, "monotonic", lambda: clock[0])

    def restore():
        clock[0] += 1000
        return {"store": recovery_file}

    def validate(*args, **kwargs):
        report = validate_restore(*args, **kwargs)
        clock[0] += duration - 1000
        return report

    monkeypatch.setattr(restore_check, "validate_restore", validate)
    if duration > 3600:
        with pytest.raises(RestoreCheckError, match="exceeded"):
            validate_timed_restore(
                restore, expected_databases=expected, max_seconds=3600
            )
    else:
        result = validate_timed_restore(
            restore, expected_databases=expected, max_seconds=3600
        )
        assert result.elapsed_seconds == duration
        assert dict(result.reports)["store"].epoch_checks == 1
    assert digest(recovery_file) == expected["store"].expected_sha256


@pytest.mark.parametrize("names", [(), ("store", "extra")])
def test_restore_requires_exact_database_set(recovery_file, names):
    with pytest.raises(RestoreCheckError, match="database set"):
        validate_timed_restore(
            lambda: {key: recovery_file for key in names},
            expected_databases=timed_checks(recovery_file),
            max_seconds=3600,
        )


def check(database, *, row_counts=None, cursors=None, epochs=None, sha256=None):
    cursor_expectation, epoch_expectation = state_expectations()
    return validate_restore(
        database,
        expected_sha256=digest(database) if sha256 is None else sha256,
        expected_row_counts=expectations() if row_counts is None else row_counts,
        cursor_expectations=(cursor_expectation,) if cursors is None else cursors,
        epoch_expectations=(epoch_expectation,) if epochs is None else epochs,
    )


def test_validates_standalone_database_without_returning_or_printing_state(
    recovery_file, capsys
):
    before = digest(recovery_file)

    report = check(recovery_file)

    assert report.sha256 == before
    assert report.row_counts == (
        ("child", 1),
        ("guarded", 1),
        ("parent", 1),
        ("recovery_state", 1),
    )
    assert report.cursor_checks == 1
    assert report.epoch_checks == 1
    assert CURSOR_VALUE not in repr(report)
    assert EPOCH_VALUE not in report.__dict__.values()
    assert digest(recovery_file) == before
    assert capsys.readouterr().out == ""
    assert capsys.readouterr().err == ""
    assert not list(recovery_file.parent.glob(recovery_file.name + "-*"))


def test_digest_is_mandatory_and_must_match_before_sqlite_is_opened(
    recovery_file, monkeypatch
):
    from ops import restore_check

    def unexpected_connect(*args, **kwargs):
        pytest.fail("SQLite opened despite a digest mismatch")

    monkeypatch.setattr(restore_check.sqlite3, "connect", unexpected_connect)
    with pytest.raises(RestoreCheckError, match="digest mismatch"):
        check(recovery_file, sha256="0" * 64)


def test_rejects_invalid_digest_and_missing_expectation_groups(recovery_file):
    with pytest.raises(RestoreCheckError, match="SHA-256"):
        validate_restore(
            recovery_file,
            expected_sha256="not-a-digest",
            expected_row_counts=expectations(),
            cursor_expectations=state_expectations()[:1],
            epoch_expectations=state_expectations()[1:],
        )

    with pytest.raises(RestoreCheckError, match="explicit cursor"):
        validate_restore(
            recovery_file,
            expected_sha256=digest(recovery_file),
            expected_row_counts=expectations(),
            cursor_expectations=(),
            epoch_expectations=state_expectations()[1:],
        )


def test_expected_digest_argument_cannot_be_omitted(recovery_file):
    with pytest.raises(TypeError, match="expected_sha256"):
        validate_restore(
            recovery_file,
            expected_row_counts=expectations(),
            cursor_expectations=state_expectations()[:1],
            epoch_expectations=state_expectations()[1:],
        )


def test_rejects_sqlite_integrity_failure_without_exposing_database_values(
    recovery_file,
):
    with sqlite3.connect(recovery_file) as connection:
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute("INSERT INTO guarded VALUES (0)")

    with pytest.raises(RestoreCheckError, match="integrity check failed") as raised:
        check(recovery_file, row_counts={**expectations(), "guarded": 2})
    assert "guarded" not in str(raised.value)
    assert "0" not in str(raised.value)


def test_rejects_foreign_key_violations(recovery_file):
    with sqlite3.connect(recovery_file) as connection:
        connection.execute("INSERT INTO child VALUES (2, 404)")

    with pytest.raises(RestoreCheckError, match="foreign-key check failed"):
        check(recovery_file, row_counts={**expectations(), "child": 2})


def test_rejects_row_count_mismatch(recovery_file):
    with pytest.raises(RestoreCheckError, match="row-count check failed"):
        check(recovery_file, row_counts={**expectations(), "child": 4})


@pytest.mark.parametrize("kind", ["cursor", "epoch"])
def test_rejects_cursor_or_epoch_mismatch_without_echoing_expected_values(
    recovery_file, kind
):
    cursor, epoch = state_expectations(
        cursor="wrong-synthetic-cursor", epoch=EPOCH_VALUE + 1
    )
    state = (cursor,) if kind == "cursor" else (epoch,)
    call = {"cursors": state} if kind == "cursor" else {"epochs": state}

    with pytest.raises(RestoreCheckError) as raised:
        check(recovery_file, **call)
    assert "wrong-synthetic-cursor" not in str(raised.value)
    assert str(EPOCH_VALUE + 1) not in str(raised.value)


def test_rejects_duplicate_rows_for_a_cursor_or_epoch_key(recovery_file):
    with sqlite3.connect(recovery_file) as connection:
        connection.execute(
            "INSERT INTO recovery_state VALUES (?, ?, ?)",
            ("primary", "second-synthetic-cursor", EPOCH_VALUE),
        )

    with pytest.raises(RestoreCheckError, match="cursor state expectation failed"):
        check(recovery_file, row_counts={**expectations(), "recovery_state": 2})


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_rejects_sqlite_sidecars_as_ambiguous_state(recovery_file, suffix):
    sidecar = recovery_file.with_name(recovery_file.name + suffix)
    sidecar.write_bytes(b"synthetic sidecar")

    with pytest.raises(RestoreCheckError, match="sidecar state is ambiguous"):
        check(recovery_file)


def test_rejects_symlinked_database_and_symlinked_parent(recovery_file, tmp_path):
    tmp_path = tmp_path.resolve()
    link = tmp_path / "database-link.sqlite"
    link.symlink_to(recovery_file)
    with pytest.raises(RestoreCheckError, match="symbolic links"):
        check(link)

    parent_link = tmp_path / "linked-directory"
    parent_link.symlink_to(recovery_file.parent, target_is_directory=True)
    with pytest.raises(RestoreCheckError, match="symbolic links"):
        check(parent_link / recovery_file.name)


def test_rejects_hard_linked_database(recovery_file, tmp_path):
    tmp_path = tmp_path.resolve()
    second_link = tmp_path / "second-name.sqlite"
    second_link.hardlink_to(recovery_file)

    with pytest.raises(RestoreCheckError, match="unlinked regular file"):
        check(recovery_file)
