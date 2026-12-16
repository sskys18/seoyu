import json
import subprocess
import sys
from pathlib import Path

from workspace.knowledge.index import (
    MAX_RESULT_LIMIT,
    MAX_SNIPPET_CHARS,
    KnowledgeIndex,
)
from workspace.knowledge.search import main

_ROOT = Path(__file__).resolve().parents[1]


def make_index(tmp_path):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    database = private / "knowledge.sqlite"
    with KnowledgeIndex(database) as index:
        index.index_document(
            "notes/active",
            "searchmarker " + "ordinary " * 100 + "raw-body-tail-marker",
            principals=("alice",),
        )
        index.index_document(
            "notes/expired",
            "searchmarker expired synthetic content",
            principals=("alice",),
            expires_at=1,
        )
        index.index_document(
            "notes/revoked",
            "searchmarker revoked synthetic content",
            principals=("alice", "bob"),
        )
        assert index.revoke("notes/revoked", "alice") is True
        index.index_document(
            "notes/bob-only",
            "searchmarker restricted synthetic content",
            principals=("bob",),
        )
    database.chmod(0o600)
    return database


def test_module_search_reads_private_index_and_returns_only_bounded_snippets(
    tmp_path,
):
    database = make_index(tmp_path)
    original = database.read_bytes()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "workspace.knowledge.search",
            "--database",
            str(database),
            "--principal",
            "alice",
            "--query",
            "searchmarker",
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert [row["document_id"] for row in payload["results"]] == ["notes/active"]
    assert set(payload["results"][0]) == {"document_id", "revision", "snippet"}
    assert len(payload["results"][0]["snippet"]) <= MAX_SNIPPET_CHARS
    assert "raw-body-tail-marker" not in result.stdout
    assert database.read_bytes() == original


def test_invalid_principal_gets_no_results(tmp_path, capsys):
    database = make_index(tmp_path)

    assert (
        main(
            [
                "--database",
                str(database),
                "--principal",
                "mallory",
                "--query",
                "searchmarker",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"results": []}


def test_revoked_principal_is_hidden_but_remaining_grantee_can_search(tmp_path, capsys):
    database = make_index(tmp_path)
    arguments = ["--database", str(database), "--query", "revoked"]

    assert main([*arguments, "--principal", "alice"]) == 0
    assert json.loads(capsys.readouterr().out) == {"results": []}

    assert main([*arguments, "--principal", "bob"]) == 0
    rows = json.loads(capsys.readouterr().out)["results"]
    assert [row["document_id"] for row in rows] == ["notes/revoked"]


def test_result_limit_is_capped(tmp_path, capsys):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    database = private / "knowledge.sqlite"
    with KnowledgeIndex(database) as index:
        for number in range(MAX_RESULT_LIMIT + 5):
            index.index_document(
                f"notes/{number:03}",
                f"capmarker {number} " + "ordinary " * 100,
                principals=("alice",),
            )
    database.chmod(0o600)

    assert (
        main(
            [
                "--database",
                str(database),
                "--principal",
                "alice",
                "--query",
                "capmarker",
                "--limit",
                "1000",
            ]
        )
        == 0
    )
    rows = json.loads(capsys.readouterr().out)["results"]
    assert len(rows) == MAX_RESULT_LIMIT
    assert all(len(row["snippet"]) <= MAX_SNIPPET_CHARS for row in rows)


def test_typo_does_not_create_a_database(tmp_path, capsys):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    typo = private / "knowlege.sqlite"

    assert (
        main(
            [
                "--database",
                str(typo),
                "--principal",
                "alice",
                "--query",
                "searchmarker",
            ]
        )
        == 2
    )
    assert not typo.exists()
    assert capsys.readouterr().out == ""


def test_rejects_symlink_and_non_private_index(tmp_path, capsys):
    database = make_index(tmp_path)
    link = database.with_name("index-link.sqlite")
    link.symlink_to(database)
    arguments = ["--principal", "alice", "--query", "searchmarker"]

    assert main(["--database", str(link), *arguments]) == 2
    link.unlink()

    database.chmod(0o644)
    assert main(["--database", str(database), *arguments]) == 2
    assert capsys.readouterr().out == ""
