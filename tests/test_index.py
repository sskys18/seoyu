import hashlib
import sqlite3

import pytest

from workspace.knowledge.index import (
    MAX_RESULT_LIMIT,
    MAX_SNIPPET_CHARS,
    KnowledgeIndex,
)


def test_only_explicitly_granted_exact_principal_can_search(tmp_path):
    database = tmp_path / "synthetic-index.sqlite"
    with KnowledgeIndex(database) as index:
        revision = index.index_document(
            "notes/one",
            "The cobalt kestrel record is local synthetic content.",
            principals=("alice",),
        )

        results = index.search("kestrel", "alice")
        assert len(results) == 1
        assert results[0].document_id == "notes/one"
        assert results[0].revision == revision
        assert "kestrel" in results[0].snippet
        assert index.search("kestrel", "Alice") == []
        assert index.search("kestrel", "alice-admin") == []


def test_content_revisions_are_stable_and_updates_replace_indexed_content(tmp_path):
    database = tmp_path / "synthetic-index.sqlite"
    first_content = "Synthetic document about amber galaxies."
    first_revision = hashlib.sha256(first_content.encode("utf-8")).hexdigest()
    with KnowledgeIndex(database) as index:
        assert (
            index.index_document(
                "notes/revisioned", first_content, principals=("alice",)
            )
            == first_revision
        )
        assert (
            index.index_document(
                "notes/revisioned", first_content, principals=("alice",)
            )
            == first_revision
        )

        updated_revision = index.index_document(
            "notes/revisioned",
            "Synthetic document about violet comets.",
            principals=("bob",),
        )
        assert updated_revision != first_revision
        assert index.search("galaxies", "alice") == []
        assert index.search("comets", "alice") == []
        results = index.search("comets", "bob")
        assert len(results) == 1
        assert results[0].revision == updated_revision

    with KnowledgeIndex(database) as reopened:
        results = reopened.search("comets", "bob")
        assert len(results) == 1
        assert results[0].revision == updated_revision


def test_expiration_is_hidden_at_boundary_and_purged(tmp_path):
    database = tmp_path / "synthetic-index.sqlite"
    with KnowledgeIndex(database) as index:
        index.index_document(
            "notes/temporary",
            "Synthetic orchid content expires soon.",
            principals=("alice",),
            expires_at=200,
        )
        index.index_document(
            "notes/permanent",
            "Synthetic orchid content remains available.",
            principals=("alice",),
        )

        assert len(index.search("orchid", "alice", now=199)) == 2
        at_expiry = index.search("orchid", "alice", now=200)
        assert [result.document_id for result in at_expiry] == ["notes/permanent"]
        assert index.purge_expired(now=200) == 1
        assert index.purge_expired(now=200) == 0


def test_withdrawal_and_last_acl_revocation_remove_stored_content(tmp_path):
    database = tmp_path / "synthetic-index.sqlite"
    with KnowledgeIndex(database) as index:
        index.index_document(
            "notes/withdrawn",
            "Synthetic withdrawal keyword.",
            principals=("alice", "bob"),
        )
        assert index.withdraw("notes/withdrawn") is True
        assert index.withdraw("notes/withdrawn") is False
        assert index.search("withdrawal", "alice") == []

        index.index_document(
            "notes/revoked",
            "Synthetic revocation keyword.",
            principals=("alice", "bob"),
        )
        assert index.revoke("notes/revoked", "alice") is True
        assert index.search("revocation", "alice") == []
        assert len(index.search("revocation", "bob")) == 1
        assert index.revoke("notes/revoked", "bob") is True
        assert index.search("revocation", "bob") == []

    with sqlite3.connect(database) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM documents WHERE document_id IN (?, ?)",
                ("notes/withdrawn", "notes/revoked"),
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT count(*) FROM knowledge_fts WHERE document_id IN (?, ?)",
                ("notes/withdrawn", "notes/revoked"),
            ).fetchone()[0]
            == 0
        )


def test_result_count_and_snippet_length_are_bounded(tmp_path):
    database = tmp_path / "synthetic-index.sqlite"
    with KnowledgeIndex(database) as index:
        for number in range(MAX_RESULT_LIMIT + 3):
            index.index_document(
                f"synthetic/{number:03}",
                f"quartz {'x' * 500} quartz",
                principals=("alice",),
            )

        results = index.search("quartz", "alice", limit=MAX_RESULT_LIMIT + 100)
        assert len(results) == MAX_RESULT_LIMIT
        assert all(len(result.snippet) <= MAX_SNIPPET_CHARS for result in results)
        assert len(index.search("quartz", "alice", limit=2)) == 2
        assert index.search("quartz", "alice", limit=0) == []


def test_documents_require_nonempty_explicit_grants(tmp_path):
    with KnowledgeIndex(tmp_path / "synthetic-index.sqlite") as index:
        with pytest.raises(ValueError):
            index.index_document("notes/ungranted", "synthetic text", principals=())
        with pytest.raises(ValueError):
            index.index_document("notes/invalid", "synthetic text", principals="alice")
        assert index.search("synthetic", "alice") == []
