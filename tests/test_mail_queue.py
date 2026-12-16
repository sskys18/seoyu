import json
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

ACCOUNT = "synthetic-account@example.invalid"
ROUTE = "owner:private-test-inbox"
PRIVATE_CONTENT = "synthetic private message body MUST_NOT_LEAK"
ROOT = Path(__file__).resolve().parents[1]


def _seed_gmail(path):
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE gmail_inbox_messages "
            "(message_id TEXT PRIMARY KEY, thread_id TEXT, history_id TEXT NOT NULL, "
            "body TEXT)"
        )
        connection.executemany(
            "INSERT INTO gmail_inbox_messages VALUES (?, ?, ?, ?)",
            [
                ("gmail-message-1", "gmail-thread-1", "20", PRIVATE_CONTENT),
                ("gmail-message-2", "gmail-thread-2", "21", PRIVATE_CONTENT),
            ],
        )


def _seed_slack(path):
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE slack_message_refs "
            "(channel_id TEXT NOT NULL, message_ts TEXT NOT NULL, text TEXT, "
            "PRIMARY KEY (channel_id, message_ts))"
        )
        connection.executemany(
            "INSERT INTO slack_message_refs VALUES (?, ?, ?)",
            [
                ("C-SYNTHETIC", "30.000001", PRIVATE_CONTENT),
                ("C-SYNTHETIC", "30.000002", PRIVATE_CONTENT),
            ],
        )


def _seed_imap(path):
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE imap_history_state ("
            "singleton INTEGER PRIMARY KEY, account_id TEXT NOT NULL, "
            "mailbox TEXT NOT NULL, uidvalidity INTEGER NOT NULL, last_uid INTEGER NOT NULL)"
        )
        connection.execute(
            "INSERT INTO imap_history_state VALUES (1, ?, 'INBOX', 7, 13)",
            (ACCOUNT,),
        )
        connection.execute(
            "CREATE TABLE imap_inbox_messages "
            "(uidvalidity INTEGER NOT NULL, uid INTEGER NOT NULL, subject TEXT, "
            "PRIMARY KEY (uidvalidity, uid))"
        )
        connection.executemany(
            "INSERT INTO imap_inbox_messages VALUES (7, ?, ?)",
            [(12, PRIVATE_CONTENT), (13, PRIVATE_CONTENT)],
        )


def _seed_histories(tmp_path):
    gmail = tmp_path / "gmail.sqlite3"
    slack = tmp_path / "slack.sqlite3"
    imap = tmp_path / "imap.sqlite3"
    _seed_gmail(gmail)
    _seed_slack(slack)
    _seed_imap(imap)
    for path in (gmail, slack, imap):
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return gmail, slack, imap


def _invoke(gmail, slack, imap, triage, *, offset):
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "workspace.mail.queue",
            "--gmail-db",
            str(gmail),
            "--slack-db",
            str(slack),
            "--imap-db",
            str(imap),
            "--triage-db",
            str(triage),
            "--account-ref",
            ACCOUNT,
            "--owner-private-route",
            ROUTE,
            "--limit",
            "1",
            "--offset",
            str(offset),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )


def _assert_page_counts(result, per_source):
    assert result.returncode == 0
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload == {
        "by_source": {"gmail": per_source, "imap": per_source, "slack": per_source},
        "by_status": {
            "claimed": 0,
            "quarantined": 0,
            "queued": per_source * 3,
            "settled": 0,
        },
        "total": per_source * 3,
    }
    private_values = (
        ACCOUNT,
        ROUTE,
        PRIVATE_CONTENT,
        "gmail-message-1",
        "gmail-thread-1",
        "C-SYNTHETIC",
        "30.000001",
        "7:12",
    )
    for private_value in private_values:
        assert private_value not in result.stdout


def test_single_source_and_no_source(tmp_path, capsys):
    from workspace.mail.queue import main

    gmail, _, _ = _seed_histories(tmp_path)
    triage = tmp_path / "private" / "triage.sqlite3"
    args = [
        "--account-ref",
        ACCOUNT,
        "--owner-private-route",
        ROUTE,
        "--triage-db",
        str(triage),
    ]
    assert main(args) == 1
    assert not triage.exists()
    assert main([*args, "--gmail-db", str(gmail)]) == 0
    assert json.loads(capsys.readouterr().out)["by_source"] == {"gmail": 2}


def test_python_module_queues_bounded_pages_and_replay_is_idempotent(tmp_path):
    gmail, slack, imap = _seed_histories(tmp_path)
    triage = tmp_path / "private" / "triage.sqlite3"

    first_page = _invoke(gmail, slack, imap, triage, offset=0)
    _assert_page_counts(first_page, 1)
    assert str(tmp_path) not in first_page.stdout

    replay = _invoke(gmail, slack, imap, triage, offset=0)
    _assert_page_counts(replay, 1)

    second_page = _invoke(gmail, slack, imap, triage, offset=1)
    _assert_page_counts(second_page, 1)
    second_page_replay = _invoke(gmail, slack, imap, triage, offset=1)
    _assert_page_counts(second_page_replay, 1)

    with sqlite3.connect(triage) as connection:
        assert connection.execute(
            "SELECT source, status, COUNT(*) FROM mail_triage_items "
            "GROUP BY source, status ORDER BY source"
        ).fetchall() == [
            ("gmail", "queued", 2),
            ("imap", "queued", 2),
            ("slack", "queued", 2),
        ]
    assert stat.S_IMODE(triage.stat().st_mode) == 0o600


def test_missing_history_path_fails_before_creating_or_mutating_triage(tmp_path):
    gmail, _, imap = _seed_histories(tmp_path)
    missing_slack = tmp_path / "missing-slack.sqlite3"
    triage = tmp_path / "private" / "triage.sqlite3"

    result = _invoke(gmail, missing_slack, imap, triage, offset=0)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "mail queue failed\n"
    assert not missing_slack.exists()
    assert not triage.exists()
    assert ACCOUNT not in result.stderr
    assert str(tmp_path) not in result.stderr


def test_symlink_history_path_fails_closed(tmp_path):
    gmail, slack, imap = _seed_histories(tmp_path)
    linked = tmp_path / "gmail-link.sqlite3"
    linked.symlink_to(gmail)
    triage = tmp_path / "private" / "triage.sqlite3"

    result = _invoke(linked, slack, imap, triage, offset=0)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "mail queue failed\n"
    assert not triage.exists()


def test_invalid_page_bounds_fail_without_creating_triage(tmp_path):
    gmail, slack, imap = _seed_histories(tmp_path)
    triage = tmp_path / "private" / "triage.sqlite3"

    for invalid_flag, invalid_value in (("--limit", "1001"), ("--offset", "1000001")):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "workspace.mail.queue",
                "--gmail-db",
                str(gmail),
                "--slack-db",
                str(slack),
                "--imap-db",
                str(imap),
                "--triage-db",
                str(triage),
                "--account-ref",
                ACCOUNT,
                "--owner-private-route",
                ROUTE,
                invalid_flag,
                invalid_value,
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == "mail queue failed\n"
        assert not triage.exists()
