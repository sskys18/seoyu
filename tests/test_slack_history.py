import sqlite3
import stat

import pytest

from workspace.mail.slack_history import (
    InvalidSlackHistoryError,
    SlackHistoryError,
    SlackRateLimitedError,
    SlackReference,
    poll_history,
    read_references,
)


class FakeSlack:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def conversations_history(self, **arguments):
        self.calls.append(arguments)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _page(*messages, cursor=None, has_more=None):
    response = {"ok": True, "messages": list(messages)}
    if cursor is not None:
        response["response_metadata"] = {"next_cursor": cursor}
    if has_more is not None:
        response["has_more"] = has_more
    return response


def _message(timestamp, **extra):
    return {"ts": timestamp, **extra}


def _checkpoint(database, channel_id):
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT checkpoint_ts FROM slack_history_state WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
    return None if row is None else row[0]


def _references(database):
    with sqlite3.connect(database) as connection:
        return connection.execute(
            "SELECT channel_id, message_ts FROM slack_message_refs ORDER BY rowid"
        ).fetchall()


def test_new_channel_sets_baseline_without_importing_backlog(tmp_path):
    database = tmp_path / "private" / "slack.sqlite3"
    client = FakeSlack(
        [
            _page(
                _message("90.000001", text="synthetic old private message"),
                cursor="older-page",
                has_more=True,
            )
        ]
    )

    result = poll_history(
        client,
        database,
        allowed_channels={"C-SYNTHETIC"},
        clock=lambda: 100,
    )

    assert result.added == 0
    assert result.channels[0].initialized is True
    assert result.channels[0].checkpoint_ts == "100.000000"
    assert _references(database) == []
    assert client.calls == [
        {
            "channel": "C-SYNTHETIC",
            "latest": "100.000000",
            "inclusive": True,
            "limit": 1,
        }
    ]
    assert database.stat().st_mode & 0o777 == stat.S_IRUSR | stat.S_IWUSR


def test_paginates_only_allowed_channel_and_persists_body_free_references(tmp_path):
    database = tmp_path / "slack.sqlite3"
    client = FakeSlack(
        [
            _page(_message("99.0", text="old backlog content")),
            _page(
                _message("101.000001", text="secret page one"),
                cursor="cursor-2",
                has_more=True,
            ),
            _page(_message("102.000003", text="secret page two")),
        ]
    )
    poll_history(client, database, allowed_channels=("C-ALLOWED",), clock=lambda: 100)

    result = poll_history(
        client, database, allowed_channels=("C-ALLOWED",), clock=lambda: 103
    )

    assert result.added == 2
    assert read_references(database) == (
        SlackReference("C-ALLOWED", "101.000001"),
        SlackReference("C-ALLOWED", "102.000003"),
    )
    assert client.calls == [
        {
            "channel": "C-ALLOWED",
            "latest": "100.000000",
            "inclusive": True,
            "limit": 1,
        },
        {
            "channel": "C-ALLOWED",
            "latest": "103.000000",
            "oldest": "100",
            "inclusive": True,
            "limit": 200,
        },
        {
            "channel": "C-ALLOWED",
            "latest": "103.000000",
            "oldest": "100",
            "inclusive": True,
            "limit": 200,
            "cursor": "cursor-2",
        },
    ]
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT channel_id, checkpoint_ts FROM slack_history_state"
        ).fetchall() == [("C-ALLOWED", "103.000000")]
        assert connection.execute(
            "PRAGMA table_info(slack_message_refs)"
        ).fetchall() == [
            (0, "channel_id", "TEXT", 1, None, 1),
            (1, "message_ts", "TEXT", 1, None, 2),
        ]
    assert "secret page one" not in database.read_bytes().decode("latin-1")
    assert "secret page two" not in database.read_bytes().decode("latin-1")
    assert "old backlog content" not in database.read_bytes().decode("latin-1")


def test_restart_deduplicates_references_and_advances_channel_checkpoint(tmp_path):
    database = tmp_path / "slack.sqlite3"
    client = FakeSlack(
        [
            _page(),
            _page(_message("150.000001")),
            _page(_message("150.000001"), _message("250.000002")),
        ]
    )
    poll_history(client, database, allowed_channels=("C-ONE",), clock=lambda: 100)
    first = poll_history(
        client, database, allowed_channels=("C-ONE",), clock=lambda: 200
    )
    second = poll_history(
        client, database, allowed_channels=("C-ONE",), clock=lambda: 300
    )

    assert first.added == 1
    assert second.added == 1
    assert _checkpoint(database, "C-ONE") == "300.000000"
    assert _references(database) == [
        ("C-ONE", "150.000001"),
        ("C-ONE", "250.000002"),
    ]


def test_rate_limit_on_later_page_rolls_back_only_that_channel(tmp_path):
    class RateLimit(Exception):
        status_code = 429

    database = tmp_path / "slack.sqlite3"
    client = FakeSlack(
        [
            _page(),
            _page(),
            _page(_message("150.000001"), cursor="next", has_more=True),
            RateLimit("synthetic private response details"),
        ]
    )
    poll_history(
        client,
        database,
        allowed_channels=("C-ONE", "C-TWO"),
        clock=lambda: 100,
    )

    with pytest.raises(SlackRateLimitedError) as raised:
        poll_history(
            client,
            database,
            allowed_channels=("C-ONE",),
            clock=lambda: 200,
        )

    assert "synthetic private response details" not in str(raised.value)
    assert _checkpoint(database, "C-ONE") == "100.000000"
    assert _references(database) == []


def test_each_channel_commits_atomically_without_blocking_prior_channel(tmp_path):
    class RateLimit(Exception):
        status_code = 429

    database = tmp_path / "slack.sqlite3"
    client = FakeSlack(
        [
            _page(),
            _page(),
            _page(_message("150.000001")),
            RateLimit("not exposed"),
        ]
    )
    poll_history(
        client,
        database,
        allowed_channels=("C-ONE", "C-TWO"),
        clock=lambda: 100,
    )

    with pytest.raises(SlackRateLimitedError):
        poll_history(
            client,
            database,
            allowed_channels=("C-ONE", "C-TWO"),
            clock=lambda: 200,
        )

    assert _checkpoint(database, "C-ONE") == "200.000000"
    assert _checkpoint(database, "C-TWO") == "100.000000"
    assert _references(database) == [("C-ONE", "150.000001")]


def test_api_errors_are_sanitized_and_do_not_advance_checkpoint(tmp_path):
    database = tmp_path / "slack.sqlite3"
    client = FakeSlack([_page(), RuntimeError("synthetic confidential message body")])
    poll_history(client, database, allowed_channels=("C-ONE",), clock=lambda: 100)

    with pytest.raises(SlackHistoryError) as raised:
        poll_history(client, database, allowed_channels=("C-ONE",), clock=lambda: 200)

    assert "synthetic confidential message body" not in str(raised.value)
    assert _checkpoint(database, "C-ONE") == "100.000000"
    assert _references(database) == []


def test_rate_limited_api_response_fails_closed(tmp_path):
    database = tmp_path / "slack.sqlite3"
    client = FakeSlack(
        [
            _page(),
            {"ok": False, "error": "ratelimited", "detail": "private text"},
        ]
    )
    poll_history(client, database, allowed_channels=("C-ONE",), clock=lambda: 100)

    with pytest.raises(SlackRateLimitedError) as raised:
        poll_history(client, database, allowed_channels=("C-ONE",), clock=lambda: 200)

    assert "private text" not in str(raised.value)
    assert _checkpoint(database, "C-ONE") == "100.000000"
    assert _references(database) == []


def test_invalid_pagination_fails_closed_without_checkpoint_advance(tmp_path):
    database = tmp_path / "slack.sqlite3"
    client = FakeSlack(
        [
            _page(),
            _page(_message("150.000001"), has_more=True),
        ]
    )
    poll_history(client, database, allowed_channels=("C-ONE",), clock=lambda: 100)

    with pytest.raises(InvalidSlackHistoryError):
        poll_history(client, database, allowed_channels=("C-ONE",), clock=lambda: 200)

    assert _checkpoint(database, "C-ONE") == "100.000000"
    assert _references(database) == []


def test_empty_allowed_set_performs_no_client_or_database_work(tmp_path):
    database = tmp_path / "not-created.sqlite3"
    client = FakeSlack([])

    result = poll_history(client, database, allowed_channels=(), clock=lambda: 100)

    assert result.channels == ()
    assert client.calls == []
    assert not database.exists()
