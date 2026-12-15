import hashlib
import json
import sqlite3

import pytest

from ops.schema_gate import SchemaGateError, compare_fixtures, main

AUTHORITY_KEY = json.dumps(
    ["/tmp/schema-gate-fixture-agent", "fixture-broker"],
    ensure_ascii=False,
    separators=(",", ":"),
)
AUTHORITY_SHA256 = hashlib.sha256(AUTHORITY_KEY.encode("utf-8")).hexdigest()


def fixture(path, *, version=45, authority_key=AUTHORITY_KEY, payload_ddl=None):
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);"
        "CREATE TABLE broker_authority (singleton INTEGER PRIMARY KEY CHECK(singleton = 1), authority_key TEXT NOT NULL);"
    )
    connection.executemany(
        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
        ((version, "fixture") for version in range(1, version + 1)),
    )
    connection.execute(
        "INSERT INTO broker_authority(singleton, authority_key) VALUES (1, ?)",
        (authority_key,),
    )
    if payload_ddl is not None:
        connection.execute(payload_ddl)
    connection.commit()
    connection.close()


def test_matches_same_version_fixtures_with_normalized_ddl(tmp_path):
    left = tmp_path / "left.sqlite"
    right = tmp_path / "right.sqlite"
    fixture(
        left, payload_ddl="CREATE TABLE payload ( value TEXT NOT NULL, count INTEGER )"
    )
    fixture(
        right, payload_ddl="CREATE TABLE payload(value TEXT NOT NULL,count INTEGER)"
    )

    result = compare_fixtures(left, right, AUTHORITY_SHA256)

    assert result.schema_version == 45
    assert result.migration_count == 45
    assert result.left_ddl_sha256 == result.right_ddl_sha256


def test_rejects_v43_against_v45_without_autoupgrade_or_writes(tmp_path):
    older = tmp_path / "version-43.sqlite"
    current = tmp_path / "version-45.sqlite"
    fixture(older, version=43)
    fixture(current)
    original = older.read_bytes()

    with pytest.raises(SchemaGateError, match="schema_version_mismatch"):
        compare_fixtures(older, current, AUTHORITY_SHA256)

    assert older.read_bytes() == original
    with sqlite3.connect(f"file:{older}?mode=ro", uri=True) as connection:
        assert (
            connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[
                0
            ]
            == 43
        )
    assert not (tmp_path / "version-43.sqlite-wal").exists()
    assert not (tmp_path / "version-43.sqlite-journal").exists()


def test_rejects_migration_gaps(tmp_path):
    left = tmp_path / "gap.sqlite"
    right = tmp_path / "current.sqlite"
    fixture(left)
    fixture(right)
    with sqlite3.connect(left) as connection:
        connection.execute("DELETE FROM schema_migrations WHERE version = 12")

    with pytest.raises(SchemaGateError, match="migration_gap"):
        compare_fixtures(left, right, AUTHORITY_SHA256)


def test_rejects_mismatched_broker_authority_hash(tmp_path):
    left = tmp_path / "wrong-authority.sqlite"
    right = tmp_path / "current.sqlite"
    wrong_key = json.dumps(
        ["/tmp/other-fixture-agent", "fixture-broker"], separators=(",", ":")
    )
    fixture(left, authority_key=wrong_key)
    fixture(right)

    with pytest.raises(SchemaGateError, match="authority_mismatch"):
        compare_fixtures(left, right, AUTHORITY_SHA256)


def test_rejects_different_normalized_schema_fingerprints(tmp_path):
    left = tmp_path / "left.sqlite"
    right = tmp_path / "right.sqlite"
    fixture(left, payload_ddl="CREATE TABLE payload(value TEXT NOT NULL)")
    fixture(right, payload_ddl="CREATE TABLE payload(value INTEGER NOT NULL)")

    with pytest.raises(SchemaGateError, match="schema_fingerprint_mismatch"):
        compare_fixtures(left, right, AUTHORITY_SHA256)


def test_rejects_corrupt_database_without_exposing_contents(tmp_path):
    corrupt = tmp_path / "corrupt.sqlite"
    reference = tmp_path / "reference.sqlite"
    secret = b"synthetic-corrupt-fixture-private-marker"
    corrupt.write_bytes(secret)
    fixture(reference)

    with pytest.raises(SchemaGateError, match="corrupt_schema"):
        compare_fixtures(corrupt, reference, AUTHORITY_SHA256)

    assert corrupt.read_bytes() == secret


def test_rejects_structurally_corrupt_schema(tmp_path):
    corrupt = tmp_path / "wrong-schema.sqlite"
    reference = tmp_path / "reference.sqlite"
    connection = sqlite3.connect(corrupt)
    connection.executescript(
        "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL);"
        "CREATE TABLE broker_authority (singleton INTEGER PRIMARY KEY CHECK(singleton = 1), authority_key TEXT NOT NULL);"
    )
    connection.executemany(
        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
        ((str(version), "fixture") for version in range(1, 46)),
    )
    connection.execute(
        "INSERT INTO broker_authority(singleton, authority_key) VALUES (1, ?)",
        (AUTHORITY_KEY,),
    )
    connection.commit()
    connection.close()
    fixture(reference)

    with pytest.raises(SchemaGateError, match="corrupt_schema"):
        compare_fixtures(corrupt, reference, AUTHORITY_SHA256)


def test_cli_failure_redacts_fixture_paths_and_authority_key(tmp_path, capsys):
    older = tmp_path / "private-fixture-name.sqlite"
    current = tmp_path / "other-private-fixture.sqlite"
    fixture(older, version=43)
    fixture(current)

    result = main(
        [
            "--left-fixture",
            str(older),
            "--right-fixture",
            str(current),
            "--authority-sha256",
            AUTHORITY_SHA256,
        ]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "schema_version_mismatch" in captured.err
    assert str(tmp_path) not in captured.out + captured.err
    assert "private-fixture-name" not in captured.out + captured.err
    assert AUTHORITY_KEY not in captured.out + captured.err
    assert AUTHORITY_SHA256 not in captured.out + captured.err


def test_cli_reports_only_fingerprints_for_schema_mismatch(tmp_path, capsys):
    left = tmp_path / "private-left.sqlite"
    right = tmp_path / "private-right.sqlite"
    fixture(left, payload_ddl="CREATE TABLE payload(value TEXT)")
    fixture(right, payload_ddl="CREATE TABLE payload(value INTEGER)")

    result = main(
        [
            "--left-fixture",
            str(left),
            "--right-fixture",
            str(right),
            "--authority-sha256",
            AUTHORITY_SHA256,
        ]
    )

    captured = capsys.readouterr()
    output = json.loads(captured.err)
    assert result == 1
    assert output["error"] == "schema_fingerprint_mismatch"
    assert output["left_ddl_sha256"] != output["right_ddl_sha256"]
    assert str(tmp_path) not in captured.out + captured.err
    assert AUTHORITY_KEY not in captured.out + captured.err
    assert AUTHORITY_SHA256 not in captured.out + captured.err


def test_rejects_same_fixture_twice(tmp_path):
    path = tmp_path / "same.sqlite"
    fixture(path)

    with pytest.raises(SchemaGateError, match="fixtures_not_distinct"):
        compare_fixtures(path, path, AUTHORITY_SHA256)
