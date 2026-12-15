import sqlite3
import stat

import pytest

from workspace.mail.imap_history import (
    AccountBindingError,
    ImapHistoryError,
    ImapReference,
    MissingUIDNextError,
    MissingUIDValidityError,
    UIDValidityChangedError,
    poll_imap_history,
    read_imap_inbox,
)


class FakeImap:
    def __init__(self, metadata, searches=()):
        self.metadata = list(metadata) if isinstance(metadata, list) else [metadata]
        self.searches = list(searches)
        self.select_calls = []
        self.response_calls = []
        self.uid_calls = []
        self.current_metadata = None

    def select(self, mailbox, readonly=False):
        self.select_calls.append((mailbox, readonly))
        self.current_metadata = self.metadata.pop(0)
        return "OK", [b"0"]

    def response(self, name):
        self.response_calls.append(name)
        value = self.current_metadata.get(name)
        return name, None if value is None else [value]

    def uid(self, command, *arguments):
        self.uid_calls.append((command, *arguments))
        response = self.searches.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _state(database):
    with sqlite3.connect(database) as connection:
        return connection.execute(
            "SELECT account_id, mailbox, uidvalidity, last_uid "
            "FROM imap_history_state WHERE singleton = 1"
        ).fetchone()


def test_first_poll_sets_uidnext_baseline_without_searching_historical_mail(tmp_path):
    database = tmp_path / "private" / "imap.sqlite3"
    client = FakeImap({"UIDVALIDITY": b"7", "UIDNEXT": b"40"}, [("OK", [b"1 2"])])

    result = poll_imap_history(client, database, account_id="account@example.invalid")

    assert result.initialized is True
    assert result.added == 0
    assert result.uidvalidity == 7
    assert result.last_uid == 39
    assert _state(database) == ("account@example.invalid", "INBOX", 7, 39)
    assert client.select_calls == [("INBOX", True)]
    assert client.uid_calls == []
    assert read_imap_inbox(database, account_id="account@example.invalid") == ()
    assert database.stat().st_mode & 0o777 == stat.S_IRUSR | stat.S_IWUSR


def test_incremental_uid_search_stores_only_new_body_free_references(tmp_path):
    database = tmp_path / "imap.sqlite3"
    client = FakeImap(
        [
            {"UIDVALIDITY": b"12", "UIDNEXT": b"21"},
            {"UIDVALIDITY": b"12", "UIDNEXT": b"25"},
        ],
        [("OK", [b"21 23 23"])],
    )
    poll_imap_history(client, database, account_id="acct-1")

    result = poll_imap_history(client, database, account_id="acct-1")

    assert result.initialized is False
    assert result.added == 2
    assert result.uidvalidity == 12
    assert result.last_uid == 24
    assert client.select_calls == [("INBOX", True), ("INBOX", True)]
    assert client.uid_calls == [("SEARCH", None, "UID", "21:24")]
    assert read_imap_inbox(database, account_id="acct-1") == (
        ImapReference("acct-1", "INBOX", 12, 21),
        ImapReference("acct-1", "INBOX", 12, 23),
    )
    with sqlite3.connect(database) as connection:
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(imap_inbox_messages)")
        }
    assert columns == {"uidvalidity", "uid"}
    assert all(call[0] == "SEARCH" for call in client.uid_calls)


def test_empty_uid_range_advances_only_to_uidnext_without_search(tmp_path):
    database = tmp_path / "imap.sqlite3"
    client = FakeImap(
        [
            {"UIDVALIDITY": b"4", "UIDNEXT": b"9"},
            {"UIDVALIDITY": b"4", "UIDNEXT": b"9"},
        ]
    )
    poll_imap_history(client, database, account_id="acct")

    result = poll_imap_history(client, database, account_id="acct")

    assert result.added == 0
    assert result.last_uid == 8
    assert client.uid_calls == []


def test_missing_uidvalidity_on_initial_select_blocks_initialization(tmp_path):
    database = tmp_path / "imap.sqlite3"
    client = FakeImap({"UIDNEXT": b"10"})

    with pytest.raises(MissingUIDValidityError, match="UIDVALIDITY"):
        poll_imap_history(client, database, account_id="acct")

    with sqlite3.connect(database) as connection:
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    assert tables == []
    assert client.uid_calls == []


def test_missing_uidnext_blocks_initialization(tmp_path):
    client = FakeImap({"UIDVALIDITY": b"5"})

    with pytest.raises(MissingUIDNextError, match="UIDNEXT"):
        poll_imap_history(client, tmp_path / "imap.sqlite3", account_id="acct")

    assert client.uid_calls == []


def test_missing_uidvalidity_after_initialization_preserves_watermark(tmp_path):
    database = tmp_path / "imap.sqlite3"
    client = FakeImap(
        [
            {"UIDVALIDITY": b"5", "UIDNEXT": b"10"},
            {"UIDNEXT": b"12"},
        ]
    )
    poll_imap_history(client, database, account_id="acct")

    with pytest.raises(MissingUIDValidityError, match="UIDVALIDITY"):
        poll_imap_history(client, database, account_id="acct")

    assert _state(database) == ("acct", "INBOX", 5, 9)
    assert client.uid_calls == []


def test_changed_uidvalidity_blocks_without_resetting_or_searching(tmp_path):
    database = tmp_path / "imap.sqlite3"
    client = FakeImap(
        [
            {"UIDVALIDITY": b"5", "UIDNEXT": b"10"},
            {"UIDVALIDITY": b"6", "UIDNEXT": b"2"},
        ]
    )
    poll_imap_history(client, database, account_id="acct")

    with pytest.raises(UIDValidityChangedError, match="UIDVALIDITY changed"):
        poll_imap_history(client, database, account_id="acct")

    assert _state(database) == ("acct", "INBOX", 5, 9)
    assert client.uid_calls == []
    assert read_imap_inbox(database, account_id="acct") == ()


def test_database_account_and_folder_binding_is_enforced_before_select(tmp_path):
    database = tmp_path / "imap.sqlite3"
    poll_imap_history(
        FakeImap({"UIDVALIDITY": b"5", "UIDNEXT": b"10"}),
        database,
        account_id="acct-a",
    )
    other_account = FakeImap({"UIDVALIDITY": b"5", "UIDNEXT": b"10"})
    other_folder = FakeImap({"UIDVALIDITY": b"5", "UIDNEXT": b"10"})

    with pytest.raises(AccountBindingError, match="different account"):
        poll_imap_history(other_account, database, account_id="acct-b")
    with pytest.raises(AccountBindingError, match="different mailbox"):
        poll_imap_history(
            other_folder, database, account_id="acct-a", mailbox="Archive"
        )
    with pytest.raises(AccountBindingError, match="different account"):
        read_imap_inbox(database, account_id="acct-b")

    assert other_account.select_calls == []
    assert other_folder.select_calls == []
    assert _state(database) == ("acct-a", "INBOX", 5, 9)


def test_failed_search_does_not_advance_state_or_expose_server_error(tmp_path):
    database = tmp_path / "imap.sqlite3"
    client = FakeImap(
        [
            {"UIDVALIDITY": b"5", "UIDNEXT": b"10"},
            {"UIDVALIDITY": b"5", "UIDNEXT": b"12"},
        ],
        [RuntimeError("private body and password=do-not-store")],
    )
    poll_imap_history(client, database, account_id="acct")

    with pytest.raises(ImapHistoryError) as raised:
        poll_imap_history(client, database, account_id="acct")

    assert "private body" not in str(raised.value)
    assert "do-not-store" not in str(raised.value)
    assert _state(database) == ("acct", "INBOX", 5, 9)
    assert read_imap_inbox(database, account_id="acct") == ()


def test_out_of_range_search_uid_is_rejected_without_advancing_state(tmp_path):
    database = tmp_path / "imap.sqlite3"
    client = FakeImap(
        [
            {"UIDVALIDITY": b"5", "UIDNEXT": b"10"},
            {"UIDVALIDITY": b"5", "UIDNEXT": b"12"},
        ],
        [("OK", [b"11 12"])],
    )
    poll_imap_history(client, database, account_id="acct")

    with pytest.raises(ImapHistoryError, match="out-of-range UID"):
        poll_imap_history(client, database, account_id="acct")

    assert _state(database) == ("acct", "INBOX", 5, 9)
    assert read_imap_inbox(database, account_id="acct") == ()
