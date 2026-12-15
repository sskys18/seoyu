import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from workspace.mail.history import MailReference
from workspace.mail.triage import (
    InvalidTriageInput,
    InvalidTriageState,
    TriageItemNotFound,
    claim,
    ingest,
    settle,
)


def _ingest(
    database,
    *,
    source="gmail",
    account_ref="acct-1",
    reference: MailReference | None = None,
    route="owner:private-inbox",
):
    return ingest(
        database,
        source=source,
        account_ref=account_ref,
        reference=(
            MailReference("message-1", "thread-1", "101")
            if reference is None
            else reference
        ),
        owner_private_route=route,
    )


def test_ingest_is_once_per_source_account_thread_and_message_reference(tmp_path):
    database = tmp_path / "private" / "triage.sqlite3"
    original = _ingest(database)
    duplicate = _ingest(
        database,
        reference=MailReference("message-1", "thread-1", "102"),
    )
    other_source = _ingest(database, source="slack")
    other_account = _ingest(database, account_ref="acct-2")
    other_message = _ingest(
        database,
        reference=MailReference("message-2", "thread-1", "101"),
    )
    other_thread = _ingest(
        database,
        reference=MailReference("message-1", "thread-2", "101"),
    )
    threadless = _ingest(
        database,
        reference=MailReference("message-without-thread", None, "103"),
    )

    assert original.status == "queued"
    assert duplicate == original
    assert original.idempotency_key == duplicate.idempotency_key
    assert original.reference.history_id == "101"
    assert (
        len(
            {
                original.idempotency_key,
                other_source.idempotency_key,
                other_account.idempotency_key,
                other_message.idempotency_key,
                other_thread.idempotency_key,
                threadless.idempotency_key,
            }
        )
        == 6
    )
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM mail_triage_items").fetchone()[0]
            == 6
        )
    assert threadless.reference.thread_id is None


def test_claim_is_atomic_single_use_and_receipt_backed_settlement_is_idempotent(
    tmp_path,
):
    database = tmp_path / "triage.sqlite3"
    queued = _ingest(database)

    claimed = claim(database, idempotency_key=queued.idempotency_key)
    repeated_claim = claim(database, idempotency_key=queued.idempotency_key)

    assert claimed is not None
    assert claimed.status == "claimed"
    assert claimed.owner_private_route == "owner:private-inbox"
    assert repeated_claim is None

    settled = settle(
        database,
        idempotency_key=queued.idempotency_key,
        outcome="confirmed",
        receipt_id="local-receipt-1",
    )
    repeated_settlement = settle(
        database,
        idempotency_key=queued.idempotency_key,
        outcome="confirmed",
        receipt_id="local-receipt-1",
    )

    assert settled.status == "settled"
    assert settled.receipt_id == "local-receipt-1"
    assert repeated_settlement == settled
    assert claim(database, idempotency_key=queued.idempotency_key) is None


def test_missing_receipt_is_rejected_and_ambiguous_outcome_is_quarantined(
    tmp_path,
):
    database = tmp_path / "triage.sqlite3"
    queued = _ingest(database)
    assert claim(database, idempotency_key=queued.idempotency_key) is not None

    with pytest.raises(InvalidTriageInput):
        settle(
            database,
            idempotency_key=queued.idempotency_key,
            outcome="confirmed",
        )

    quarantined = settle(
        database,
        idempotency_key=queued.idempotency_key,
        outcome="ambiguous",
    )
    repeated_ambiguous = settle(
        database,
        idempotency_key=queued.idempotency_key,
        outcome="ambiguous",
    )

    assert quarantined.status == "quarantined"
    assert quarantined.quarantine_reason == "ambiguous_outcome"
    assert repeated_ambiguous == quarantined
    assert claim(database, idempotency_key=queued.idempotency_key) is None


def test_conflicting_route_or_receipt_is_quarantined_not_redirected_or_replayed(
    tmp_path,
):
    database = tmp_path / "triage.sqlite3"
    queued = _ingest(database)
    route_conflict = _ingest(database, route="owner:other-private-inbox")

    assert route_conflict.status == "quarantined"
    assert route_conflict.quarantine_reason == "route_conflict"
    assert route_conflict.owner_private_route == "owner:private-inbox"
    assert claim(database, idempotency_key=queued.idempotency_key) is None

    next_queued = _ingest(
        database,
        reference=MailReference("message-2", "thread-1", "102"),
    )
    assert claim(database, idempotency_key=next_queued.idempotency_key) is not None
    assert (
        settle(
            database,
            idempotency_key=next_queued.idempotency_key,
            outcome="confirmed",
            receipt_id="receipt-a",
        ).status
        == "settled"
    )
    conflict = settle(
        database,
        idempotency_key=next_queued.idempotency_key,
        outcome="confirmed",
        receipt_id="receipt-b",
    )

    assert conflict.status == "quarantined"
    assert conflict.quarantine_reason == "settlement_conflict"
    assert conflict.receipt_id == "receipt-a"


def test_claim_and_settlement_require_existing_and_claimed_item(tmp_path):
    database = tmp_path / "triage.sqlite3"
    queued = _ingest(database)

    with pytest.raises(TriageItemNotFound):
        settle(
            database,
            idempotency_key="0" * 64,
            outcome="ambiguous",
        )
    with pytest.raises(InvalidTriageState):
        settle(
            database,
            idempotency_key=queued.idempotency_key,
            outcome="confirmed",
            receipt_id="receipt-before-claim",
        )
    assert claim(database, idempotency_key=queued.idempotency_key) is not None


def test_ingest_rejects_untyped_message_payload_and_requires_private_route(tmp_path):
    database = tmp_path / "triage.sqlite3"
    with pytest.raises(TypeError):
        ingest(
            database,
            source="gmail",
            account_ref="acct-1",
            reference=MailReference("message-1", "thread-1", "101"),
        )
    with pytest.raises(InvalidTriageInput):
        _ingest(
            database,
            reference={
                "id": "message-1",
                "threadId": "thread-1",
                "payload": {"body": "synthetic private body"},
                "access_token": "synthetic credential",
            },
        )
    assert not database.exists()


def test_competing_claims_only_return_one_claim(tmp_path):
    database = tmp_path / "triage.sqlite3"
    queued = _ingest(database)

    def try_claim():
        return claim(database, idempotency_key=queued.idempotency_key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: try_claim(), range(2)))

    assert sum(item is not None for item in results) == 1
    assert [item.status for item in results if item is not None] == ["claimed"]
