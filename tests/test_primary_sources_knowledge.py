"""Synthetic contract tests for the native primary-source adapters.

Fixture files are created only below the repository's .gjc evidence tree.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "primary_sources_knowledge_contract_test",
    ROOT / "oci-gajaeway" / "knowledge" / "research-index" / "primary_sources.py",
)
assert SPEC is not None and SPEC.loader is not None
primary = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = primary
SPEC.loader.exec_module(primary)
SCRATCH = ROOT / "evidence" / "test-evidence" / "knowledge" / "primary-sources-tests"
OBSERVED_1 = "2026-10-18T11:00:00Z"
OBSERVED_2 = "2026-10-18T13:00:00+01:00"
CHAT_ID = "-1001234567890"
SPREAD_CHAT_ID = "-1000000000101"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def create_replica(path: Path, rows: list[dict] | None = None) -> None:
    import sqlite3

    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE messages("
        "chat_id TEXT,msg_id INTEGER,username TEXT,title TEXT,chat_type TEXT,date INTEGER,"
        "edit_date INTEGER,text TEXT,views INTEGER,forwards INTEGER,reactions TEXT,fwd_from TEXT,"
        "links TEXT,first_seen INTEGER,updated INTEGER,is_core INTEGER,sender_id TEXT,reply_to INTEGER,"
        "media_type TEXT,grouped_id TEXT,top_id INTEGER,PRIMARY KEY(chat_id,msg_id))"
    )
    insert = (
        "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    for row in rows or []:
        values = (
            row.get("chat_id", CHAT_ID), row["msg_id"], row.get("username"), row.get("title", "Fixture"),
            row.get("chat_type", "channel"), row.get("date", 1792300000), row.get("edit_date"),
            row.get("text", "Primary Telegram post"), row.get("views"), row.get("forwards"),
            row.get("reactions"), row.get("fwd_from"), row.get("links", "[]"),
            row.get("first_seen", 1792300100), row.get("updated", 1792300100), row.get("is_core", 0),
            row.get("sender_id", "12345"), row.get("reply_to"), row.get("media_type"),
            row.get("grouped_id"), row.get("top_id"),
        )
        db.execute(insert, values)
    db.commit()
    db.close()


def create_spread_source(path: Path, rows: list[dict] | None = None) -> None:
    import sqlite3

    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE messages("
        "id INTEGER PRIMARY KEY,date INTEGER,sender_name TEXT,text TEXT,"
        "fwd_from_name TEXT,fwd_link TEXT,links TEXT)"
    )
    for row in rows or []:
        db.execute(
            "INSERT INTO messages VALUES(?,?,?,?,?,?,?)",
            (row["id"], row.get("date", 1792300000), row.get("sender_name", "Fixture Author"),
             row.get("text", "Spread group primary post"), row.get("fwd_from_name"), row.get("fwd_link"),
             row.get("links", "[]")),
        )
    db.commit()
    db.close()


def telegram_binding(
    replica_db: Path | None,
    duksua_db: Path | None = None,
    memberships: dict[str, list[str]] | None = None,
) -> dict:
    return {
        "replica_db": str(replica_db.resolve()) if replica_db is not None else None,
        "duksua_db": str(duksua_db.resolve()) if duksua_db is not None else None,
        "duksua_chat_id": SPREAD_CHAT_ID,
        "membership_snapshot": {
            "replica_db_sha256": sha(replica_db.read_bytes()) if replica_db is not None else None,
            "duksua_db_sha256": sha(duksua_db.read_bytes()) if duksua_db is not None else None,
            "by_document_id": memberships or {},
        },
    }


def installed_telegram_binding(replica_db: Path) -> dict:
    return {
        "replica_db": str(replica_db.resolve()),
        "duksua_db": None,
        "duksua_chat_id": SPREAD_CHAT_ID,
        "admissions_file": str((replica_db.parent / "telegram-admissions.json").resolve()),
    }


def x_response(posts: list[dict], *, users: list[dict] | None = None, wrapper: bool = False) -> dict:
    payload = {"data": posts, "includes": {"users": users or []}, "meta": {"result_count": len(posts)}}
    return {"result": payload} if wrapper else payload


def x_post(post_id: str, text: str = "Original X post", **fields) -> dict:
    return {
        "id": post_id,
        "author_id": "9001",
        "created_at": "2026-10-18T01:02:03Z",
        "text": text,
        **fields,
    }


def write_x_json(directory: Path, filename: str, response: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(json.dumps(response, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return path


def source_bindings(*, telegram=None, crypto=None, ai=None) -> dict:
    return {
        "telegram": telegram,
        "x": {
            "crypto": str(crypto.resolve()) if crypto is not None else None,
            "ai": str(ai.resolve()) if ai is not None else None,
        },
    }


def events(sources: dict, observed_at: str = OBSERVED_1) -> list[dict]:
    return list(primary.iter_primary_sources(sources, observed_at=observed_at))


def observations(items: list[dict], source: str | None = None) -> list[dict]:
    return [item for item in items if item["kind"] == "observation" and (source is None or item["source"] == source)]


def memberships(items: list[dict], source: str | None = None) -> list[dict]:
    return [item for item in items if item["kind"] == "membership" and (source is None or item["source"] == source)]


def coverage(items: list[dict], source: str, topic: str | None = None) -> dict:
    rows = [item for item in items if item["kind"] == "coverage" and item["source"] == source]
    if topic is not None:
        rows = [item for item in rows if item.get("topic") == topic]
    else:
        rows = [item for item in rows if "topic" not in item]
    assert len(rows) == 1
    return rows[0]


class NativePrimarySourceTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="native-", dir=SCRATCH)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_snapshot_backup_is_fresh_complete_and_fingerprint_is_path_independent(self) -> None:
        db_path = self.root / "tg.db"
        create_replica(db_path, [{"msg_id": 7, "text": "First post"}])
        cache_root = self.root / "runtime" / "cache" / "primary"
        cache_root.parent.parent.mkdir(parents=True)
        admissions = {
            "schema": "knowledge/1",
            "by_document_id": {f"telegram/{CHAT_ID}/7": ["crypto"]},
        }
        operation_dirs = []

        with primary.snapshot_telegram_sources(
            installed_telegram_binding(db_path),
            admissions=admissions,
            cache_root=str(cache_root),
        ) as snapshot:
            first_fingerprint = snapshot.membership_snapshot_sha256
            first_copy = Path(snapshot.sources["telegram"]["replica_db"])
            operation_dirs.append(first_copy.parent)
            result = events(snapshot.sources)
            self.assertEqual(coverage(result, "telegram")["status"], "ok")
            self.assertEqual(
                snapshot.by_document_id,
                {f"telegram/{CHAT_ID}/7": ["crypto"]},
            )
        self.assertFalse(operation_dirs[0].exists())

        with primary.snapshot_telegram_sources(
            installed_telegram_binding(db_path),
            admissions=admissions,
            cache_root=str(cache_root),
        ) as repeated:
            self.assertNotEqual(
                Path(repeated.sources["telegram"]["replica_db"]).parent,
                operation_dirs[0],
            )
            self.assertEqual(repeated.membership_snapshot_sha256, first_fingerprint)

        import sqlite3

        connection = sqlite3.connect(db_path)
        connection.execute(
            "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                CHAT_ID, 8, None, "Fixture", "channel", 1792300000, None,
                "Appended after first operation", None, None, None, None, "[]",
                1792300100, 1792300100, 0, "12345", None, None, None, None,
            ),
        )
        connection.commit()
        connection.close()
        with primary.snapshot_telegram_sources(
            installed_telegram_binding(db_path),
            admissions=admissions,
            cache_root=str(cache_root),
        ) as appended:
            self.assertNotEqual(appended.membership_snapshot_sha256, first_fingerprint)
            self.assertEqual(
                appended.by_document_id,
                {
                    f"telegram/{CHAT_ID}/7": ["crypto"],
                    f"telegram/{CHAT_ID}/8": [],
                },
            )
            result = events(appended.sources)
            self.assertEqual(
                coverage(result, "telegram")["status"],
                "ok",
                coverage(result, "telegram"),
            )
            self.assertEqual(coverage(result, "telegram")["records"], 2)
        self.assertEqual(list(cache_root.iterdir()), [])

        admitted_ai = {
            "schema": "knowledge/1",
            "by_document_id": {
                f"telegram/{CHAT_ID}/7": ["ai", "crypto"],
            },
        }
        with primary.snapshot_telegram_sources(
            installed_telegram_binding(db_path),
            admissions=admitted_ai,
            cache_root=str(cache_root),
        ) as union:
            self.assertNotEqual(
                union.membership_snapshot_sha256,
                appended.membership_snapshot_sha256,
            )
            self.assertEqual(
                union.by_document_id[f"telegram/{CHAT_ID}/7"], ["ai", "crypto"]
            )

    def test_wal_replica_with_a_live_writer_backs_up_to_a_rollback_copy(self) -> None:
        import sqlite3

        db_path = self.root / "tg.db"
        create_replica(db_path, [{"msg_id": 7, "text": "First post"}])
        writer = sqlite3.connect(db_path)
        self.addCleanup(writer.close)
        self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                CHAT_ID, 8, None, "Fixture", "channel", 1792300000, None,
                "Only in the WAL", None, None, None, None, "[]",
                1792300100, 1792300100, 0, "12345", None, None, None, None,
            ),
        )
        writer.commit()
        self.assertTrue(Path(f"{db_path}-wal").exists())
        cache_root = self.root / "runtime" / "cache" / "primary"
        cache_root.parent.parent.mkdir(parents=True)
        admissions = {"schema": "knowledge/1", "by_document_id": {f"telegram/{CHAT_ID}/8": ["crypto"]}}
        with primary.snapshot_telegram_sources(
            installed_telegram_binding(db_path), admissions=admissions, cache_root=str(cache_root)
        ) as snapshot:
            copy = Path(snapshot.sources["telegram"]["replica_db"])
            self.assertEqual(copy.read_bytes()[18:20], b"\x01\x01", "the copy is a rollback-journal file")
            self.assertFalse([p.name for p in copy.parent.iterdir() if p.name.startswith(copy.name + "-")], "no copy sidecars")
            result = events(snapshot.sources)
            self.assertEqual(coverage(result, "telegram")["status"], "ok")
            self.assertEqual(coverage(result, "telegram")["records"], 2, "uncheckpointed WAL rows are included")
            self.assertEqual(snapshot.by_document_id[f"telegram/{CHAT_ID}/8"], ["crypto"])
            writer.execute("UPDATE messages SET text='writer is not blocked' WHERE msg_id=7")
            writer.commit()
        self.assertEqual(list(cache_root.iterdir()), [])

    def test_backup_failure_cleans_operation_directory(self) -> None:
        db_path = self.root / "tg.db"
        create_replica(db_path, [{"msg_id": 9}])
        cache_root = self.root / "runtime" / "cache" / "primary"
        cache_root.parent.parent.mkdir(parents=True)
        admissions = {"schema": "knowledge/1", "by_document_id": {}}

        with mock.patch.object(
            primary,
            "_backup_sqlite_readonly",
            side_effect=primary.PrimarySourceError("sqlite_read_failed"),
        ):
            with self.assertRaises(primary.PrimarySourceError) as failure:
                with primary.snapshot_telegram_sources(
                    installed_telegram_binding(db_path),
                    admissions=admissions,
                    cache_root=str(cache_root),
                ):
                    self.fail("failed backup yielded a snapshot")

        self.assertEqual(failure.exception.code, "sqlite_read_failed")
        self.assertEqual(list(cache_root.iterdir()), [])

    def test_telegram_two_memberships_are_one_exact_native_identity(self) -> None:
        db_path = self.root / "tg.db"
        create_replica(db_path, [{"msg_id": 7, "username": "fixture_channel", "text": "A primary post"}])
        binding = telegram_binding(
            db_path,
            memberships={f"telegram/{CHAT_ID}/7": ["ai", "crypto"]},
        )
        before = db_path.read_bytes()
        result = events(source_bindings(telegram=binding))

        rows = observations(result, "telegram")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["document_id"], f"telegram/{CHAT_ID}/7")
        self.assertEqual(rows[0]["record"]["platform_id"], {"chat_id": CHAT_ID, "message_id": 7})
        self.assertEqual(rows[0]["record"]["author_id"], "12345")
        self.assertEqual(rows[0]["record"]["canonical_url"], "https://t.me/fixture_channel/7")
        self.assertEqual(rows[0]["record"]["section_sha256"], sha(b"A primary post"))
        self.assertEqual(rows[0]["source_ref"]["section_sha256"], sha(b"A primary post"))
        self.assertEqual(
            [(item["document_id"], item["topic"]) for item in memberships(result, "telegram")],
            [(f"telegram/{CHAT_ID}/7", "ai"), (f"telegram/{CHAT_ID}/7", "crypto")],
        )
        self.assertEqual(set(rows[0]["source_ref"]), {
            "document_id", "path", "locator", "file_sha256", "section_sha256", "parser",
            "urls", "published_at", "observed_at",
        })
        self.assertIsNone(rows[0]["source_ref"]["path"])
        self.assertIsNone(rows[0]["source_ref"]["file_sha256"])
        self.assertEqual(rows[0]["source_ref"]["locator"], {"kind": "native"})
        self.assertEqual(coverage(result, "telegram")["status"], "ok")
        self.assertEqual(db_path.read_bytes(), before)
        self.assertFalse(any(Path(str(db_path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")))

    def test_one_telegram_container_keeps_distinct_message_ids_and_explicit_unselected(self) -> None:
        db_path = self.root / "tg.db"
        create_replica(db_path, [{"msg_id": 10}, {"msg_id": 11, "text": "Second post"}])
        selection = {
            f"telegram/{CHAT_ID}/10": ["crypto"],
            f"telegram/{CHAT_ID}/11": [],
        }
        result = events(source_bindings(telegram=telegram_binding(db_path, memberships=selection)))

        self.assertEqual(
            {item["document_id"] for item in observations(result, "telegram")},
            {f"telegram/{CHAT_ID}/10"},
        )
        self.assertEqual(
            [(item["document_id"], item["topic"]) for item in memberships(result, "telegram")],
            [(f"telegram/{CHAT_ID}/10", "crypto")],
        )
        self.assertEqual(coverage(result, "telegram")["records"], 2)
        self.assertEqual(coverage(result, "telegram")["observations"], 2)

    def test_spread_group_peer_id_and_membership_are_explicit(self) -> None:
        db_path = self.root / "spread.db"
        create_spread_source(db_path, [{"id": 29, "sender_name": "Owner", "text": "Spread group original"}])
        binding = telegram_binding(
            None,
            duksua_db=db_path,
            memberships={f"telegram/{SPREAD_CHAT_ID}/29": ["crypto"]},
        )
        result = events(source_bindings(telegram=binding))
        row = observations(result, "telegram")[0]
        self.assertEqual(row["document_id"], f"telegram/{SPREAD_CHAT_ID}/29")
        self.assertEqual(row["record"]["author_name"], "Owner")
        self.assertEqual(row["record"]["canonical_url"], "https://t.me/c/0000000101/29")
        self.assertEqual(memberships(result, "telegram")[0]["topic"], "crypto")
        self.assertEqual(coverage(result, "telegram")["status"], "ok")

    def test_identical_x_post_observed_in_two_topics_has_one_identity_and_two_memberships(self) -> None:
        crypto = self.root / "crypto"
        ai = self.root / "ai"
        response = x_response(
            [x_post("123456789", "Same native post")],
            users=[{"id": "9001", "username": "writer"}],
        )
        write_x_json(crypto, "r001.json", response)
        write_x_json(ai, "r001.json", response)
        result = events(source_bindings(crypto=crypto, ai=ai))

        rows = observations(result, "x")
        document_id = "x/123456789"
        self.assertEqual({item["document_id"] for item in rows}, {document_id})
        self.assertEqual(len(rows), 2)  # distinct container observations, one native identity
        self.assertEqual({item["record"]["author_id"] for item in rows}, {"9001"})
        self.assertEqual({item["record"]["canonical_url"] for item in rows}, {"https://x.com/i/status/123456789"})
        self.assertEqual(
            {(item["document_id"], item["topic"]) for item in memberships(result, "x")},
            {(document_id, "crypto"), (document_id, "ai")},
        )
        self.assertEqual(coverage(result, "x", "crypto")["status"], "ok")
        self.assertEqual(coverage(result, "x", "ai")["status"], "ok")
        self.assertEqual(rows[0]["normalized_sha256"], rows[1]["normalized_sha256"])

    def test_one_x_response_container_preserves_multiple_posts_and_raw_query_results(self) -> None:
        crypto = self.root / "crypto"
        response_file = write_x_json(
            crypto,
            "r007.json",
            x_response([x_post("2001"), x_post("2002", "Second post")]),
        )
        before = response_file.read_bytes()
        foryou = crypto / "2026-10-18_Dx" / "foryou"
        foryou.mkdir(parents=True)
        (foryou / "q1.txt").write_text(
            "raw output: " + json.dumps(x_response([x_post("2003", "Beyond-follow raw post")], wrapper=True))
            + "\nX reads left: 100",
            encoding="utf-8",
        )
        # Summary text is not a primary response container and must not be parsed.
        (crypto / "summary.txt").write_text('{"data":[{"id":"9999"}]}', encoding="utf-8")
        result = events(source_bindings(crypto=crypto))

        self.assertEqual(
            {item["document_id"] for item in observations(result, "x")},
            {"x/2001", "x/2002", "x/2003"},
        )
        self.assertEqual(coverage(result, "x", "crypto")["records"], 3)
        self.assertNotIn("x/9999", {item["document_id"] for item in observations(result, "x")})
        self.assertEqual(response_file.read_bytes(), before)

    def test_primary_content_changes_with_preserved_mtime_change_snapshot_and_record_hash(self) -> None:
        crypto = self.root / "crypto"
        path = write_x_json(crypto, "r000.json", x_response([x_post("3001", "Original text")]))
        sources = source_bindings(crypto=crypto)
        first = events(sources)
        old_stat = path.stat()
        first_hash = observations(first, "x")[0]["normalized_sha256"]
        first_section_hash = observations(first, "x")[0]["source_ref"]["section_sha256"]
        first_snapshot = coverage(first, "x", "crypto")["snapshot_sha256"]

        path.write_text(
            json.dumps(x_response([x_post("3001", "Changed text")]), separators=(",", ":")),
            encoding="utf-8",
        )
        os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        second = events(sources, OBSERVED_2)
        second_hash = observations(second, "x")[0]["normalized_sha256"]
        second_section_hash = observations(second, "x")[0]["source_ref"]["section_sha256"]
        second_snapshot = coverage(second, "x", "crypto")["snapshot_sha256"]

        self.assertEqual(path.stat().st_mtime_ns, old_stat.st_mtime_ns)
        self.assertNotEqual(first_hash, second_hash)
        self.assertNotEqual(first_section_hash, second_section_hash)
        self.assertNotEqual(first_snapshot, second_snapshot)

    def test_normalized_hash_is_independent_of_observation_time_and_membership(self) -> None:
        crypto = self.root / "crypto"
        ai = self.root / "ai"
        response = x_response([x_post("4001", "Stable post", public_metrics={"like_count": 1})])
        write_x_json(crypto, "r000.json", response)
        write_x_json(ai, "r000.json", response)
        one_topic = events(source_bindings(crypto=crypto), OBSERVED_1)
        two_topics = events(source_bindings(crypto=crypto, ai=ai), OBSERVED_2)

        first = observations(one_topic, "x")[0]
        later = observations(two_topics, "x")[0]
        self.assertEqual(first["normalized_sha256"], later["normalized_sha256"])
        self.assertNotEqual(first["source_ref"]["observed_at"], later["source_ref"]["observed_at"])
        self.assertEqual(
            {item["topic"] for item in memberships(two_topics, "x")}, {"crypto", "ai"}
        )

    def test_conflicting_observations_do_not_choose_a_first_file_winner(self) -> None:
        crypto = self.root / "crypto"
        write_x_json(crypto, "r001.json", x_response([x_post("4100", "First observation")]))
        write_x_json(crypto, "r002.json", x_response([x_post("4100", "Conflicting observation")]))
        result = events(source_bindings(crypto=crypto))

        rows = [item for item in observations(result, "x") if item["document_id"] == "x/4100"]
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]["normalized_sha256"], rows[1]["normalized_sha256"])
        self.assertEqual(coverage(result, "x", "crypto")["status"], "failed")
        self.assertEqual(coverage(result, "x", "crypto")["code"], "incompatible_native_observations")
        self.assertEqual(memberships(result, "x"), [])

    def test_telegram_hash_excludes_observation_counters_and_membership(self) -> None:
        db_path = self.root / "tg.db"
        create_replica(db_path, [{"msg_id": 12, "views": 4, "forwards": 1, "reactions": '{"👍":1}'}])
        first_binding = telegram_binding(db_path, memberships={f"telegram/{CHAT_ID}/12": ["crypto"]})
        first = events(source_bindings(telegram=first_binding), OBSERVED_1)
        original_hash = observations(first, "telegram")[0]["normalized_sha256"]

        # Rebuild the container with only snapshot-time counters changed.
        db_path.unlink()
        create_replica(db_path, [{"msg_id": 12, "views": 90, "forwards": 7, "reactions": '{"👍":5}'}])
        second_binding = telegram_binding(db_path, memberships={f"telegram/{CHAT_ID}/12": ["ai"]})
        second = events(source_bindings(telegram=second_binding), OBSERVED_2)
        self.assertEqual(
            observations(second, "telegram")[0]["normalized_sha256"], original_hash
        )
        self.assertNotEqual(
            observations(first, "telegram")[0]["source_payload"]["views"],
            observations(second, "telegram")[0]["source_payload"]["views"],
        )

    def test_author_metadata_changes_normalized_hash_but_not_text_section_hash(self) -> None:
        crypto = self.root / "crypto"
        ai = self.root / "ai"
        write_x_json(crypto, "r000.json", x_response([x_post("4200", "Same text", author_id="9001")]))
        write_x_json(ai, "r000.json", x_response([x_post("4200", "Same text", author_id="9002")]))
        first = observations(events(source_bindings(crypto=crypto)), "x")[0]
        second = observations(events(source_bindings(ai=ai)), "x")[0]

        self.assertEqual(first["source_ref"]["section_sha256"], second["source_ref"]["section_sha256"])
        self.assertNotEqual(first["normalized_sha256"], second["normalized_sha256"])

    def test_stale_or_incomplete_telegram_membership_snapshot_fails_coverage(self) -> None:
        db_path = self.root / "tg.db"
        create_replica(db_path, [{"msg_id": 20}])
        binding = telegram_binding(db_path, memberships={})
        incomplete = events(source_bindings(telegram=binding))
        self.assertEqual(coverage(incomplete, "telegram")["status"], "failed")
        self.assertEqual(coverage(incomplete, "telegram")["code"], "membership_evidence_incomplete")

        binding["membership_snapshot"]["replica_db_sha256"] = "0" * 64
        stale = events(source_bindings(telegram=binding))
        self.assertEqual(coverage(stale, "telegram")["status"], "failed")
        self.assertEqual(coverage(stale, "telegram")["code"], "membership_snapshot_stale")

    def test_malformed_x_response_and_unknown_format_fail_without_echoing_source(self) -> None:
        crypto = self.root / "crypto"
        crypto.mkdir()
        secret = "private-body https://example.invalid/signed?token=do-not-echo"
        (crypto / "r000.json").write_text('{"data": [' + secret, encoding="utf-8")
        result = events(source_bindings(crypto=crypto))
        report = coverage(result, "x", "crypto")
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["code"], "invalid_primary_json")
        self.assertNotIn(secret, repr(result))
        self.assertNotIn("do-not-echo", repr(result))

        (crypto / "r000.json").write_text('{"summary":"not an X API response"}', encoding="utf-8")
        unknown = events(source_bindings(crypto=crypto))
        self.assertEqual(coverage(unknown, "x", "crypto")["status"], "failed")
        self.assertEqual(coverage(unknown, "x", "crypto")["code"], "unknown_x_response_format")

    def test_malformed_sqlite_schema_fails_with_coverage_not_empty_success(self) -> None:
        import sqlite3

        db_path = self.root / "broken.db"
        db = sqlite3.connect(db_path)
        db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, text TEXT)")
        db.commit()
        db.close()
        binding = {
            "replica_db": str(db_path.resolve()),
            "duksua_db": None,
            "duksua_chat_id": SPREAD_CHAT_ID,
            "membership_snapshot": {
                "replica_db_sha256": sha(db_path.read_bytes()),
                "duksua_db_sha256": None,
                "by_document_id": {},
            },
        }
        result = events(source_bindings(telegram=binding))
        self.assertEqual(coverage(result, "telegram")["status"], "failed")
        self.assertEqual(coverage(result, "telegram")["code"], "sqlite_schema_invalid")

    def test_missing_and_deleted_sources_report_failures(self) -> None:
        missing_dir = self.root / "missing"
        missing = events(source_bindings(crypto=missing_dir))
        self.assertEqual(coverage(missing, "x", "crypto")["status"], "failed")
        self.assertEqual(coverage(missing, "x", "crypto")["code"], "source_missing")

        crypto = self.root / "crypto"
        response = write_x_json(crypto, "r000.json", x_response([x_post("5001")]))
        response.unlink()
        deleted = events(source_bindings(crypto=crypto))
        self.assertEqual(coverage(deleted, "x", "crypto")["status"], "failed")
        self.assertEqual(coverage(deleted, "x", "crypto")["code"], "no_primary_response_files")

        db_path = self.root / "deleted.db"
        create_replica(db_path, [{"msg_id": 21}])
        binding = telegram_binding(db_path, memberships={f"telegram/{CHAT_ID}/21": []})
        db_path.unlink()
        deleted_db = events(source_bindings(telegram=binding))
        self.assertEqual(coverage(deleted_db, "telegram")["status"], "failed")
        self.assertEqual(coverage(deleted_db, "telegram")["code"], "source_missing")

    def test_unsafe_sqlite_wal_sidecar_is_rejected_without_writing_sources(self) -> None:
        db_path = self.root / "tg.db"
        create_replica(db_path, [{"msg_id": 30}])
        binding = telegram_binding(db_path, memberships={f"telegram/{CHAT_ID}/30": []})
        original_db = db_path.read_bytes()
        wal = Path(str(db_path) + "-wal")
        wal.write_bytes(b"fixture hot WAL state")
        original_wal = wal.read_bytes()
        result = events(source_bindings(telegram=binding))

        self.assertEqual(coverage(result, "telegram")["status"], "failed")
        self.assertEqual(coverage(result, "telegram")["code"], "unsafe_sqlite_sidecar")
        self.assertEqual(db_path.read_bytes(), original_db)
        self.assertEqual(wal.read_bytes(), original_wal)

    def test_wal_header_is_rejected_without_creating_source_sidecars(self) -> None:
        import sqlite3

        db_path = self.root / "tg.db"
        create_replica(db_path, [{"msg_id": 31}])
        connection = sqlite3.connect(db_path)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.close()
        before = (db_path.read_bytes(), db_path.stat().st_mtime_ns)
        names = sorted(path.name for path in self.root.iterdir())
        binding = telegram_binding(db_path, memberships={f"telegram/{CHAT_ID}/31": []})

        result = events(source_bindings(telegram=binding))

        self.assertEqual(coverage(result, "telegram")["code"], "unsafe_sqlite_wal")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), names)
        self.assertEqual((db_path.read_bytes(), db_path.stat().st_mtime_ns), before)

    def test_media_only_empty_and_unknown_media_are_reported_separately(self) -> None:
        crypto = self.root / "crypto"
        response = x_response([
            x_post("6001", "Text post"),
            x_post("6002", "", attachments={"media_keys": ["3_1"]}),
            x_post("6003", "", attachments={"media_keys": []}),
            x_post("6004", ""),
        ])
        write_x_json(crypto, "r000.json", response)
        result = events(source_bindings(crypto=crypto))
        report = coverage(result, "x", "crypto")
        self.assertEqual(report["text_records"], 1)
        self.assertEqual(report["media_only_records"], 1)
        self.assertEqual(report["empty_text_records"], 1)
        self.assertEqual(report["unclassified_empty_records"], 1)
        by_id = {item["document_id"]: item["record"]["content_coverage"] for item in observations(result, "x")}
        self.assertEqual(by_id["x/6002"], "media-only")
        self.assertEqual(by_id["x/6003"], "empty-text")
        self.assertEqual(by_id["x/6004"], "empty-text-unclassified")

    def test_explicit_null_sources_are_unavailable_not_fake_empty_success(self) -> None:
        result = events({"telegram": None, "x": {"crypto": None, "ai": None}})
        self.assertEqual(coverage(result, "telegram")["status"], "unavailable")
        self.assertEqual(coverage(result, "x", "crypto")["status"], "unavailable")
        self.assertEqual(coverage(result, "x", "ai")["status"], "unavailable")
        self.assertEqual(observations(result), [])


if __name__ == "__main__":
    unittest.main()
