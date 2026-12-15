import hashlib
import socket
import sqlite3
import urllib.request

import pytest

from workspace.knowledge.research_archive import (
    ArchiveError,
    ConflictingReceiptError,
    ConflictingRevisionError,
    DeliveryStateError,
    ResearchArchive,
    StaleRevisionError,
    source_digest,
)


def add_reference(
    archive, report_id="report-1", revision=1, source=b"synthetic source"
):
    return archive.add_reference(
        report_id,
        revision,
        "https://research.example.test/paper/1",
        source_digest(source),
        approved=True,
        is_private=False,
    )


def test_source_digest_hashes_exact_bytes_without_normalization():
    source = b"synthetic source\r\n"

    assert source_digest(source) == hashlib.sha256(source).hexdigest()
    with pytest.raises(TypeError, match="source must be bytes"):
        source_digest("synthetic source")


def test_database_stores_only_reference_metadata_and_digest(tmp_path):
    database = tmp_path / "synthetic-archive.sqlite"
    source = b"synthetic source body must not be archived"
    archive = ResearchArchive(database)
    reference = add_reference(archive, source=source)
    archive.close()

    with sqlite3.connect(database) as connection:
        stored = connection.execute(
            """SELECT report_id, revision, source_reference, source_sha256,
                      delivery_status
                FROM research_references"""
        ).fetchone()
    assert stored == (
        reference.report_id,
        reference.revision,
        reference.source_reference,
        hashlib.sha256(source).hexdigest(),
        "pending",
    )
    assert source not in database.read_bytes()


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"approved": False}, "approved"),
        ({"is_private": True}, "private"),
        ({"approved": 1}, "explicit booleans"),
        ({"source_reference": "https://user:secret@example.test/paper"}, "credentials"),
        ({"source_reference": "https://example.test/paper?token=secret"}, "query data"),
        ({"source_reference": "http://localhost/paper"}, "private host"),
        ({"source_reference": "HTTP://localhost/paper"}, "private host"),
        ({"source_reference": "http://10.0.0.2/paper"}, "private address"),
        ({"source_sha256": "A" * 64}, "lowercase SHA-256"),
        ({"source_sha256": "abcd"}, "lowercase SHA-256"),
    ],
)
def test_rejects_unapproved_private_or_noncanonical_reference(
    tmp_path, overrides, error
):
    archive = ResearchArchive(tmp_path / "synthetic-archive.sqlite")
    values = {
        "report_id": "report-1",
        "revision": 1,
        "source_reference": "https://research.example.test/paper/1",
        "source_sha256": source_digest(b"synthetic source"),
        "approved": True,
        "is_private": False,
    }
    values.update(overrides)

    with pytest.raises(ArchiveError, match=error):
        archive.add_reference(**values)

    assert archive.pending_references() == []
    archive.close()


def test_deduplicates_exact_reference_and_rejects_conflicting_or_stale_revisions(
    tmp_path,
):
    archive = ResearchArchive(tmp_path / "synthetic-archive.sqlite")
    first = add_reference(archive, revision=2)

    assert (
        archive.add_reference(
            first.report_id,
            first.revision,
            first.source_reference,
            first.source_sha256,
            approved=True,
            is_private=False,
        )
        == first
    )
    with pytest.raises(ConflictingRevisionError, match="different source metadata"):
        archive.add_reference(
            "report-1",
            2,
            first.source_reference,
            source_digest(b"different synthetic source"),
            approved=True,
            is_private=False,
        )
    with pytest.raises(StaleRevisionError, match="older than the ledger"):
        add_reference(archive, revision=1)
    with pytest.raises(DeliveryStateError, match="must be confirmed"):
        add_reference(archive, revision=3)

    assert archive.pending_references() == [first]
    archive.close()


def test_receipt_is_required_to_clear_pending_reference_and_survives_reopen(tmp_path):
    database = tmp_path / "synthetic-archive.sqlite"
    archive = ResearchArchive(database)
    reference = add_reference(archive)
    attempt = archive.begin_delivery(reference.report_id, reference.revision)

    assert attempt.attempt == 1
    assert attempt.status == "pending"
    assert archive.pending_references() == [reference]
    with pytest.raises(ArchiveError, match="receipt_id"):
        archive.record_delivery_receipt(
            reference.report_id, reference.revision, attempt.attempt, ""
        )
    assert archive.pending_references() == [reference]

    confirmed = archive.record_delivery_receipt(
        reference.report_id, reference.revision, attempt.attempt, "receipt-synthetic-1"
    )
    assert confirmed.delivery_status == "confirmed"
    assert archive.pending_references() == []
    assert (
        archive.record_delivery_receipt(
            reference.report_id,
            reference.revision,
            attempt.attempt,
            "receipt-synthetic-1",
        )
        == confirmed
    )
    with pytest.raises(ConflictingReceiptError, match="different confirmation"):
        archive.record_delivery_receipt(
            reference.report_id, reference.revision, attempt.attempt, "receipt-other"
        )
    archive.close()

    with ResearchArchive(database) as reopened:
        assert (
            reopened.get_reference(reference.report_id, reference.revision) == confirmed
        )
        assert reopened.pending_references() == []
        history = reopened.delivery_attempts(reference.report_id, reference.revision)
        assert len(history) == 1
        assert history[0].receipt_id == "receipt-synthetic-1"
        assert history[0].status == "confirmed"


def test_only_explicit_known_failure_allows_retry_and_keeps_source_pending(tmp_path):
    archive = ResearchArchive(tmp_path / "synthetic-archive.sqlite")
    reference = add_reference(archive)
    with pytest.raises(DeliveryStateError, match="known delivery failure"):
        archive.retry_delivery(reference.report_id, reference.revision)

    first = archive.begin_delivery(reference.report_id, reference.revision)
    with pytest.raises(DeliveryStateError, match="known failure"):
        archive.mark_delivery_failed(
            reference.report_id,
            reference.revision,
            first.attempt,
            known_failure=False,
        )
    assert archive.delivery_attempts(reference.report_id, reference.revision) == [first]

    failed = archive.mark_delivery_failed(
        reference.report_id,
        reference.revision,
        first.attempt,
        known_failure=True,
    )
    assert failed.status == "failed"
    assert failed.known_failure is True
    assert archive.pending_references() == [reference]
    with pytest.raises(DeliveryStateError, match="explicit retry_delivery"):
        archive.begin_delivery(reference.report_id, reference.revision)

    second = archive.retry_delivery(reference.report_id, reference.revision)
    assert second.attempt == 2
    assert second.status == "pending"
    assert archive.pending_references() == [reference]
    with pytest.raises(StaleRevisionError, match="current delivery attempt"):
        archive.mark_delivery_failed(
            reference.report_id,
            reference.revision,
            first.attempt,
            known_failure=True,
        )
    with pytest.raises(StaleRevisionError, match="current delivery attempt"):
        archive.record_delivery_receipt(
            reference.report_id,
            reference.revision,
            first.attempt,
            "receipt-old-attempt",
        )

    confirmed = archive.record_delivery_receipt(
        reference.report_id, reference.revision, second.attempt, "receipt-retry"
    )
    assert confirmed.delivery_status == "confirmed"
    assert archive.pending_references() == []
    attempts = archive.delivery_attempts(reference.report_id, reference.revision)
    assert [item.status for item in attempts] == ["failed", "confirmed"]
    archive.close()


def test_receipt_cannot_confirm_another_reference_and_new_revision_is_monotone(
    tmp_path,
):
    archive = ResearchArchive(tmp_path / "synthetic-archive.sqlite")
    first = add_reference(archive, "report-1", 4)
    first_attempt = archive.begin_delivery(first.report_id, first.revision)
    archive.record_delivery_receipt(
        first.report_id, first.revision, first_attempt.attempt, "receipt-unique"
    )

    next_revision = add_reference(archive, "report-1", 9, b"new synthetic source")
    assert next_revision.revision > first.revision
    second = add_reference(archive, "report-2", 1, b"another synthetic source")
    second_attempt = archive.begin_delivery(second.report_id, second.revision)
    with pytest.raises(ConflictingReceiptError, match="already assigned"):
        archive.record_delivery_receipt(
            second.report_id, second.revision, second_attempt.attempt, "receipt-unique"
        )
    assert archive.pending_references() == [next_revision, second]
    with pytest.raises(StaleRevisionError, match="older than the ledger"):
        add_reference(archive, "report-1", 8, b"stale synthetic source")
    archive.close()


def test_delivery_operations_are_offline_and_never_call_network_senders(
    tmp_path, monkeypatch
):
    def unexpected_network(*_args, **_kwargs):
        pytest.fail("research archive attempted live network activity")

    monkeypatch.setattr(socket, "create_connection", unexpected_network)
    monkeypatch.setattr(urllib.request, "urlopen", unexpected_network)
    archive = ResearchArchive(tmp_path / "synthetic-archive.sqlite")
    reference = add_reference(archive)
    attempt = archive.begin_delivery(reference.report_id, reference.revision)
    confirmed = archive.record_delivery_receipt(
        reference.report_id, reference.revision, attempt.attempt, "receipt-offline"
    )

    assert confirmed.delivery_status == "confirmed"
    archive.close()
