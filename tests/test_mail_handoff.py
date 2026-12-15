import sqlite3

import pytest

from workspace.mail.handoff import handoff_gmail, handoff_imap, handoff_slack
from workspace.mail.history import read_inbox
from workspace.mail.imap_history import read_imap_inbox
from workspace.mail.slack_history import read_references

ACCOUNT = "synthetic-account@example.invalid"
ROUTE = "owner:private-test-inbox"


def _seed_gmail(path):
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE gmail_inbox_messages "
            "(message_id TEXT PRIMARY KEY, thread_id TEXT, history_id TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO gmail_inbox_messages VALUES (?, ?, ?)",
            ("gmail-message", "gmail-thread", "20"),
        )


def _seed_slack(path):
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE slack_message_refs "
            "(channel_id TEXT NOT NULL, message_ts TEXT NOT NULL, "
            "PRIMARY KEY (channel_id, message_ts))"
        )
        connection.execute(
            "INSERT INTO slack_message_refs VALUES (?, ?)",
            ("C-SYNTHETIC", "30.000001"),
        )


def _seed_imap(path):
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE imap_history_state ("
            "singleton INTEGER PRIMARY KEY, account_id TEXT NOT NULL, "
            "mailbox TEXT NOT NULL, uidvalidity INTEGER NOT NULL, last_uid INTEGER NOT NULL)"
        )
        connection.execute(
            "INSERT INTO imap_history_state VALUES (1, ?, 'INBOX', 7, 41)",
            (ACCOUNT,),
        )
        connection.execute(
            "CREATE TABLE imap_inbox_messages "
            "(uidvalidity INTEGER NOT NULL, uid INTEGER NOT NULL, "
            "PRIMARY KEY (uidvalidity, uid))"
        )
        connection.execute("INSERT INTO imap_inbox_messages VALUES (7, 41)")


def test_local_readers_handoff_with_account_and_route_idempotently(tmp_path):
    gmail_database = tmp_path / "gmail.sqlite3"
    slack_database = tmp_path / "slack.sqlite3"
    imap_database = tmp_path / "imap.sqlite3"
    triage_database = tmp_path / "private" / "triage.sqlite3"
    _seed_gmail(gmail_database)
    _seed_slack(slack_database)
    _seed_imap(imap_database)

    first = (
        handoff_gmail(
            gmail_database,
            triage_database,
            account_ref=ACCOUNT,
            owner_private_route=ROUTE,
        )
        + handoff_slack(
            slack_database,
            triage_database,
            account_ref=ACCOUNT,
            owner_private_route=ROUTE,
        )
        + handoff_imap(
            imap_database,
            triage_database,
            account_ref=ACCOUNT,
            owner_private_route=ROUTE,
        )
    )
    restarted = (
        handoff_gmail(
            gmail_database,
            triage_database,
            account_ref=ACCOUNT,
            owner_private_route=ROUTE,
        )
        + handoff_slack(
            slack_database,
            triage_database,
            account_ref=ACCOUNT,
            owner_private_route=ROUTE,
        )
        + handoff_imap(
            imap_database,
            triage_database,
            account_ref=ACCOUNT,
            owner_private_route=ROUTE,
        )
    )

    assert [item.source for item in first] == ["gmail", "slack", "imap"]
    assert all(item.status == "queued" for item in first)
    assert all(item.account_ref == ACCOUNT for item in first)
    assert all(item.owner_private_route == ROUTE for item in first)
    assert restarted == first
    with sqlite3.connect(triage_database) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM mail_triage_items").fetchone()[0]
            == 3
        )


def test_route_mismatch_quarantines_existing_handoff_without_redirecting(tmp_path):
    gmail_database = tmp_path / "gmail.sqlite3"
    triage_database = tmp_path / "triage.sqlite3"
    _seed_gmail(gmail_database)

    original = handoff_gmail(
        gmail_database,
        triage_database,
        account_ref=ACCOUNT,
        owner_private_route=ROUTE,
    )[0]
    conflict = handoff_gmail(
        gmail_database,
        triage_database,
        account_ref=ACCOUNT,
        owner_private_route="owner:private-other-inbox",
    )[0]

    assert conflict.idempotency_key == original.idempotency_key
    assert conflict.status == "quarantined"
    assert conflict.quarantine_reason == "route_conflict"
    assert conflict.owner_private_route == ROUTE


def test_offset_pages_reach_newer_references_and_restart_idempotently(tmp_path):
    gmail_database = tmp_path / "gmail.sqlite3"
    slack_database = tmp_path / "slack.sqlite3"
    imap_database = tmp_path / "imap.sqlite3"
    triage_database = tmp_path / "private" / "triage.sqlite3"
    _seed_gmail(gmail_database)
    _seed_slack(slack_database)
    _seed_imap(imap_database)
    with sqlite3.connect(gmail_database) as connection:
        connection.execute(
            "INSERT INTO gmail_inbox_messages VALUES (?, ?, ?)",
            ("gmail-message-2", "gmail-thread-2", "21"),
        )
    with sqlite3.connect(slack_database) as connection:
        connection.execute(
            "INSERT INTO slack_message_refs VALUES (?, ?)",
            ("C-SYNTHETIC", "30.000002"),
        )
    with sqlite3.connect(imap_database) as connection:
        connection.execute("INSERT INTO imap_inbox_messages VALUES (7, 42)")

    first_gmail = handoff_gmail(
        gmail_database,
        triage_database,
        account_ref=ACCOUNT,
        owner_private_route=ROUTE,
        limit=1,
    )
    first_slack = handoff_slack(
        slack_database,
        triage_database,
        account_ref=ACCOUNT,
        owner_private_route=ROUTE,
        limit=1,
    )
    first_imap = handoff_imap(
        imap_database,
        triage_database,
        account_ref=ACCOUNT,
        owner_private_route=ROUTE,
        limit=1,
    )
    second_gmail = handoff_gmail(
        gmail_database,
        triage_database,
        account_ref=ACCOUNT,
        owner_private_route=ROUTE,
        limit=1,
        offset=1,
    )
    second_slack = handoff_slack(
        slack_database,
        triage_database,
        account_ref=ACCOUNT,
        owner_private_route=ROUTE,
        limit=1,
        offset=1,
    )
    second_imap = handoff_imap(
        imap_database,
        triage_database,
        account_ref=ACCOUNT,
        owner_private_route=ROUTE,
        limit=1,
        offset=1,
    )
    restarted_gmail = handoff_gmail(
        gmail_database,
        triage_database,
        account_ref=ACCOUNT,
        owner_private_route=ROUTE,
        limit=1,
        offset=1,
    )
    restarted_slack = handoff_slack(
        slack_database,
        triage_database,
        account_ref=ACCOUNT,
        owner_private_route=ROUTE,
        limit=1,
        offset=1,
    )
    restarted_imap = handoff_imap(
        imap_database,
        triage_database,
        account_ref=ACCOUNT,
        owner_private_route=ROUTE,
        limit=1,
        offset=1,
    )

    assert first_gmail[0].reference.message_id == "gmail-message"
    assert first_slack[0].reference.message_id == "30.000001"
    assert first_imap[0].reference.message_id == "7:41"
    assert second_gmail[0].reference.message_id == "gmail-message-2"
    assert second_slack[0].reference.message_id == "30.000002"
    assert second_imap[0].reference.message_id == "7:42"
    assert read_inbox(gmail_database, limit=1, offset=1)[0].message_id == (
        "gmail-message-2"
    )
    assert read_references(slack_database, limit=1, offset=1)[0].message_ts == (
        "30.000002"
    )
    assert read_imap_inbox(
        imap_database, account_id=ACCOUNT, limit=1, offset=1
    )[0].uid == 42
    assert restarted_gmail == second_gmail
    assert restarted_slack == second_slack
    assert restarted_imap == second_imap
    with sqlite3.connect(triage_database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM mail_triage_items"
        ).fetchone()[0] == 6


@pytest.mark.parametrize("offset", [-1, True, 1.5, "1"])
def test_readers_and_handoffs_reject_invalid_offsets(tmp_path, offset):
    missing_database = tmp_path / "not-created.sqlite3"
    readers = (
        lambda: read_inbox(missing_database, offset=offset),
        lambda: read_references(missing_database, offset=offset),
        lambda: read_imap_inbox(missing_database, account_id=ACCOUNT, offset=offset),
        lambda: handoff_gmail(
            missing_database,
            missing_database,
            account_ref=ACCOUNT,
            owner_private_route=ROUTE,
            offset=offset,
        ),
        lambda: handoff_slack(
            missing_database,
            missing_database,
            account_ref=ACCOUNT,
            owner_private_route=ROUTE,
            offset=offset,
        ),
        lambda: handoff_imap(
            missing_database,
            missing_database,
            account_ref=ACCOUNT,
            owner_private_route=ROUTE,
            offset=offset,
        ),
    )
    for read_page in readers:
        with pytest.raises(ValueError, match="offset"):
            read_page()
    assert not missing_database.exists()
