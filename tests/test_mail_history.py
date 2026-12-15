import sqlite3
import stat
from types import SimpleNamespace

import pytest

from workspace.mail.history import (
    MailHistoryError,
    MailReference,
    StaleHistoryError,
    poll_history,
    read_inbox,
)


class FakeRequest:
    def __init__(self, response):
        self.response = response

    def execute(self):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class FakeHistory:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def list(self, **arguments):
        self.calls.append(arguments)
        return FakeRequest(self.responses.pop(0))


class FakeUsers:
    def __init__(self, profile, history):
        self.profile = profile
        self._history = history
        self.profile_calls = []

    def getProfile(self, **arguments):
        self.profile_calls.append(arguments)
        return FakeRequest(self.profile)

    def history(self):
        return self._history


class FakeGmail:
    def __init__(self, profile, history):
        self._users = FakeUsers(profile, history)

    def users(self):
        return self._users


def _inbox_message(message_id, *, thread_id=None, labels=None, **extra):
    message = {"id": message_id, **extra}
    if thread_id is not None:
        message["threadId"] = thread_id
    if labels is not None:
        message["labelIds"] = labels
    return {"message": message}


def _record(history_id, *messages):
    return {"id": history_id, "messagesAdded": list(messages)}


def _watermark(database):
    with sqlite3.connect(database) as connection:
        return connection.execute(
            "SELECT history_id FROM gmail_history_state WHERE singleton = 1"
        ).fetchone()[0]


def test_first_poll_sets_current_baseline_without_importing_backlog(tmp_path):
    history = FakeHistory(
        [{"historyId": "999", "history": [_record("998", _inbox_message("old"))]}]
    )
    api = FakeGmail({"historyId": "1000"}, history)
    database = tmp_path / "private" / "mail.sqlite3"

    result = poll_history(api, database)

    assert result.initialized is True
    assert result.added == 0
    assert result.history_id == "1000"
    assert history.calls == []
    assert read_inbox(database) == ()
    assert database.stat().st_mode & 0o777 == stat.S_IRUSR | stat.S_IWUSR


def test_polls_all_pages_and_hands_off_only_body_free_inbox_references(tmp_path):
    history = FakeHistory(
        [
            {
                "historyId": "105",
                "history": [
                    _record(
                        "101",
                        _inbox_message(
                            "message-1",
                            thread_id="thread-1",
                            labels=["INBOX", "UNREAD"],
                            snippet="private snippet",
                            payload={"body": {"data": "private raw body"}},
                        ),
                        _inbox_message("sent-message", labels=["SENT"]),
                    )
                ],
                "nextPageToken": "page-2",
            },
            {
                "historyId": "106",
                "history": [
                    _record(
                        "105",
                        _inbox_message(
                            "message-2", thread_id="thread-2", labels=["INBOX"]
                        ),
                    )
                ],
            },
        ]
    )
    api = FakeGmail({"historyId": "100"}, history)
    database = tmp_path / "mail.sqlite3"
    assert poll_history(api, database).initialized

    result = poll_history(
        api, database, push_history_id="105", push_id="pubsub-message-1"
    )

    assert result.added == 2
    assert result.history_id == "106"
    assert history.calls == [
        {
            "userId": "me",
            "startHistoryId": "100",
            "historyTypes": ["messageAdded"],
        },
        {
            "userId": "me",
            "startHistoryId": "100",
            "historyTypes": ["messageAdded"],
            "pageToken": "page-2",
        },
    ]
    assert read_inbox(database) == (
        MailReference("message-1", "thread-1", "101"),
        MailReference("message-2", "thread-2", "105"),
    )
    with sqlite3.connect(database) as connection:
        stored = " ".join(
            str(row)
            for row in connection.execute(
                "SELECT message_id, thread_id, history_id FROM gmail_inbox_messages"
            )
        )
    assert "private raw body" not in stored
    assert "private snippet" not in stored
    assert "sent-message" not in stored


def test_duplicate_and_stale_pushes_do_not_call_history_api(tmp_path):
    history = FakeHistory([{"historyId": "20", "history": []}])
    api = FakeGmail({"historyId": "10"}, history)
    database = tmp_path / "mail.sqlite3"
    poll_history(api, database)
    first = poll_history(api, database, push_history_id="20", push_id="push-1")
    calls_after_first = len(history.calls)

    repeated = poll_history(api, database, push_history_id="20", push_id="push-1")
    older = poll_history(api, database, push_history_id="19", push_id="push-old")

    assert first.duplicate_push is False
    assert repeated.duplicate_push is True
    assert older.duplicate_push is True
    assert len(history.calls) == calls_after_first


def test_message_handoff_is_idempotent_across_later_history_records(tmp_path):
    history = FakeHistory(
        [
            {
                "historyId": "12",
                "history": [
                    _record(
                        "11",
                        _inbox_message("same", thread_id="thread", labels=["INBOX"]),
                        _inbox_message("new", thread_id="thread-2", labels=["INBOX"]),
                    )
                ],
            }
        ]
    )
    api = FakeGmail({"historyId": "10"}, history)
    database = tmp_path / "mail.sqlite3"
    poll_history(api, database)

    first = poll_history(api, database, push_history_id="11", push_id="push-1")
    history.responses.append(
        {"historyId": "13", "history": [_record("13", _inbox_message("same"))]}
    )
    second = poll_history(api, database, push_history_id="13", push_id="push-2")

    assert first.added == 2
    assert second.added == 0
    assert [item.message_id for item in read_inbox(database)] == ["same", "new"]


def test_stale_watermark_stops_without_reset_or_content_leak(tmp_path):
    class StaleResponse(Exception):
        resp = SimpleNamespace(status=404)

    history = FakeHistory([StaleResponse("private response body")])
    api = FakeGmail({"historyId": "10"}, history)
    database = tmp_path / "mail.sqlite3"
    poll_history(api, database)

    with pytest.raises(StaleHistoryError) as raised:
        poll_history(api, database, push_history_id="11", push_id="retry-me")

    assert "private response body" not in str(raised.value)
    assert _watermark(database) == "10"
    assert read_inbox(database) == ()
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM gmail_pushes").fetchone()[0] == 0
        )


def test_failed_later_page_rolls_back_inbox_watermark_and_push_id(tmp_path):
    class ServerError(Exception):
        status_code = 503

    history = FakeHistory(
        [
            {
                "historyId": "11",
                "history": [_record("11", _inbox_message("uncommitted"))],
                "nextPageToken": "page-2",
            },
            ServerError("raw body must not escape"),
        ]
    )
    api = FakeGmail({"historyId": "10"}, history)
    database = tmp_path / "mail.sqlite3"
    poll_history(api, database)

    with pytest.raises(MailHistoryError) as raised:
        poll_history(api, database, push_history_id="11", push_id="retry-me")

    assert "raw body must not escape" not in str(raised.value)
    assert _watermark(database) == "10"
    assert read_inbox(database) == ()
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM gmail_pushes").fetchone()[0] == 0
        )


def test_duplicate_message_records_are_inserted_once(tmp_path):
    history = FakeHistory(
        [
            {
                "historyId": "11",
                "history": [
                    _record(
                        "11",
                        _inbox_message("duplicate", labels=["INBOX"]),
                        _inbox_message("duplicate", labels=["INBOX"]),
                    )
                ],
            }
        ]
    )
    api = FakeGmail({"historyId": "10"}, history)
    database = tmp_path / "mail.sqlite3"
    poll_history(api, database)

    result = poll_history(api, database, push_history_id="11")

    assert result.added == 1
    assert len(read_inbox(database)) == 1
