"""Tests for the pinned-source installed knowledge command."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SITE_FIXTURE = ROOT / "site/tests/fixtures/knowledge_export.json"
_FIXTURE_PATH = Path(__file__).with_name("test_index_knowledge.py")
_FIXTURE_SPEC = importlib.util.spec_from_file_location(
    "_knowledge_cli_index_fixtures", _FIXTURE_PATH
)
assert _FIXTURE_SPEC is not None and _FIXTURE_SPEC.loader is not None
fixtures = importlib.util.module_from_spec(_FIXTURE_SPEC)
sys.modules[_FIXTURE_SPEC.name] = fixtures
_FIXTURE_SPEC.loader.exec_module(fixtures)

_LAUNCHER_SPEC = importlib.util.spec_from_file_location(
    "_knowledge_cli_launcher", ROOT / "oci-gajaeway/knowledge/knowledge.py"
)
assert _LAUNCHER_SPEC is not None and _LAUNCHER_SPEC.loader is not None
launcher = importlib.util.module_from_spec(_LAUNCHER_SPEC)
sys.modules[_LAUNCHER_SPEC.name] = launcher
_LAUNCHER_SPEC.loader.exec_module(launcher)

_SOURCE_COPIES = {
    "knowledge.py": ROOT / "oci-gajaeway/knowledge/knowledge.py",
    "vault-pipeline/compile.py": ROOT / "oci-gajaeway/knowledge/vault-pipeline/compile.py",
    "research-index/index.py": ROOT / "oci-gajaeway/knowledge/research-index/index.py",
    "research-index/search.py": ROOT / "oci-gajaeway/knowledge/research-index/search.py",
    "site/vault_export.py": ROOT / "site/vault_export.py",
    "site/prep_content.py": ROOT / "site/prep_content.py",
}
_NOTE = (
    "---\ntype: project\ntitle: Launcher fixture\ndate: 2026-10-01\n"
    "aliases: []\ntags: [fixture]\n---\n"
    "# Launcher fixture\n\n## Evidence\n"
    "Nebula retrieval marker supports the guarded evidence review.\n"
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _install_sources(workspace) -> None:
    install_path = workspace.runtime / "install.json"
    install = json.loads(install_path.read_text(encoding="utf-8"))
    for relative, source in _SOURCE_COPIES.items():
        target = workspace.source_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        data = source.read_bytes()
        target.write_bytes(data)
        install["files"][relative] = _sha(data)
    _write_install(workspace, install)


def _write_install(workspace, install: dict) -> None:
    install_path = workspace.runtime / "install.json"
    install_path.write_text(
        json.dumps(install, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    release_path = workspace.runtime / "state/release.json"
    release = json.loads(release_path.read_text(encoding="utf-8"))
    release["manifest_sha256"] = fixtures.canonical_digest(install)
    release_path.write_text(
        json.dumps(release, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )


def _source_snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _vault_snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _private_path(workspace, name: str) -> Path:
    path = workspace.project_root / ".gjc/evidence/knowledge/cli" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _capture_manifest(workspace) -> dict:
    relative = "Atlas/Sources/crypto/26-10/261018_cli_capture.md"
    content = (
        "---\n"
        "type: capture\n"
        "title: CLI capture\n"
        "date: 2026-10-18\n"
        "aliases: []\n"
        "tags: []\n"
        "topics: []\n"
        "source: https://example.invalid/cli\n"
        "origin: fixture/knowledge-cli\n"
        "kind: article\n"
        "tickers: []\n"
        "links: []\n"
        "importance: normal\n"
        "---\n"
        "# CLI capture\n\n## Evidence\nThe guarded capture fixture is accepted.\n"
    )
    install = json.loads((workspace.runtime / "install.json").read_text(encoding="utf-8"))
    return {
        "schema": fixtures.core.SCHEMA,
        "release": install["release"],
        "run_id": "knowledge-cli-fixture",
        "root": str(workspace.vault.resolve()),
        "baseline": fixtures.core._git_head(workspace.vault),
        "writer": "capture",
        "files": [
            {
                "path": relative,
                "operation": "create",
                "regions": ["capture:create"],
                "before_sha256": None,
                "after_sha256": _sha(content.encode("utf-8")),
                "protected_sha256": None,
                "content": content,
            }
        ],
        "moves": [],
        "conflicts": [],
    }


def _bind_primary_sources(
    workspace,
    *,
    telegram_text: str = "Telegram primary fixture",
) -> tuple[str, str]:
    import sqlite3

    telegram_db = workspace.base / "native/telegram.db"
    telegram_db.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(telegram_db)
    connection.execute(
        "CREATE TABLE messages("
        "chat_id TEXT,msg_id INTEGER,username TEXT,title TEXT,chat_type TEXT,date INTEGER,"
        "edit_date INTEGER,text TEXT,views INTEGER,forwards INTEGER,reactions TEXT,fwd_from TEXT,"
        "links TEXT,first_seen INTEGER,updated INTEGER,is_core INTEGER,sender_id TEXT,reply_to INTEGER,"
        "media_type TEXT,grouped_id TEXT,top_id INTEGER,PRIMARY KEY(chat_id,msg_id))"
    )
    chat_id, message_id = "-1001234567890", 7
    connection.execute(
        "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            chat_id,
            message_id,
            "fixture_channel",
            "Fixture channel",
            "channel",
            1792300000,
            None,
            telegram_text,
            None,
            None,
            None,
            None,
            "[]",
            1792300100,
            1792300100,
            0,
            "12345",
            None,
            None,
            None,
            None,
        ),
    )
    connection.commit()
    connection.close()

    x_root = workspace.base / "native/x/crypto"
    x_root.mkdir(parents=True)
    x_file = x_root / "r001.json"
    x_file.write_text(
        json.dumps(
            {
                "data": [
                    {
                        "id": "123456789",
                        "author_id": "9001",
                        "created_at": "2026-10-18T01:02:03Z",
                        "text": "X primary fixture",
                        "entities": {"urls": []},
                    }
                ],
                "includes": {"users": []},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )

    install_path = workspace.runtime / "install.json"
    install = json.loads(install_path.read_text(encoding="utf-8"))
    document_id = f"telegram/{chat_id}/{message_id}"
    admissions_file = (
        workspace.project_root
        / ".gjc/knowledge/receipts/telegram-admissions.json"
    )
    admissions_file.parent.mkdir(parents=True, exist_ok=True)
    admissions_file.write_text(
        json.dumps(
            {"schema": "knowledge/1", "by_document_id": {}},
            ensure_ascii=False,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    admissions_file.chmod(0o600)
    install["sources"] = {
        "telegram": {
            "replica_db": str(telegram_db.resolve()),
            "duksua_db": None,
            "duksua_chat_id": "-1000000000101",
            "admissions_file": str(admissions_file.resolve()),
        },
        "x": {"crypto": str(x_root.resolve()), "ai": None},
    }
    _write_install(workspace, install)
    return document_id, str(x_file)


def _populate_site_vault(workspace) -> None:
    fixture = json.loads(SITE_FIXTURE.read_text(encoding="utf-8"))
    for entry in fixture["files"]:
        target = workspace.vault.joinpath(*Path(entry["path"]).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = entry.get("text", entry.get("bytes", ""))
        target.write_bytes(payload.encode("utf-8"))


def _remove_open_index_database(workspace) -> None:
    workspace.connection.close()
    workspace.connection = sqlite3.connect(":memory:")
    workspace.connection.row_factory = sqlite3.Row
    workspace.db_path.unlink()


def _invoke_in_new_process(workspace, argv: list[str]) -> subprocess.CompletedProcess[str]:
    profile = workspace.base / "profile.json"
    profile.write_text(json.dumps({"spread_chat_id": "-1000000000101"}), encoding="utf-8")
    script = (
        "import importlib.util,sys; "
        "path=sys.argv[1]; runtime=sys.argv[-1]; args=sys.argv[2:-1]; "
        "spec=importlib.util.spec_from_file_location('_launcher_process',path); "
        "module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
        "raise SystemExit(module.main(args,runtime=runtime))"
    )
    return subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(ROOT / "oci-gajaeway/knowledge/knowledge.py"),
            *argv,
            str(workspace.runtime),
        ],
        cwd=ROOT,
        env=dict(os.environ, SEOYU_PROFILE=str(profile)),
        capture_output=True,
        text=True,
        check=False,
    )


class KnowledgeCliTests(unittest.TestCase):
    def workspace(self):
        workspace = fixtures.IndexWorkspace()
        self.addCleanup(workspace.close)
        _install_sources(workspace)
        return workspace

    def invoke(self, workspace, argv: list[str]) -> tuple[int, str, str]:
        profile = workspace.base / "profile.json"
        profile.write_text(json.dumps({"spread_chat_id": "-1000000000101"}), encoding="utf-8")
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"SEOYU_PROFILE": str(profile)}), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = launcher.main(argv, runtime=str(workspace.runtime))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_search_and_coverage_use_pinned_source_package(self) -> None:
        workspace = self.workspace()
        workspace.note("Project/Launcher.md", _NOTE)
        sources_before = _source_snapshot(workspace.source_root)

        code, output, error = self.invoke(
            workspace, ["search", "evidence", "nebula retrieval marker", "--json"]
        )
        self.assertEqual((code, error), (0, ""))
        result = json.loads(output)
        self.assertEqual(result["schema"], "knowledge/1")
        self.assertTrue(
            any(row["path"] == "Project/Launcher.md" for row in result["results"])
        )

        code, output, error = self.invoke(workspace, ["coverage", "--json"])
        self.assertEqual((code, error), (0, ""))
        coverage = json.loads(output)
        self.assertEqual(coverage["schema"], "knowledge/1")
        self.assertGreaterEqual(coverage["coverage"]["indexed"], 1)

        code, human, error = self.invoke(workspace, ["search", "evidence", "nebula"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("Launcher fixture", human)
        self.assertFalse(human.lstrip().startswith("{"))
        self.assertEqual(_source_snapshot(workspace.source_root), sources_before)

    def test_inventory_plan_and_refresh_use_guarded_runtime(self) -> None:
        workspace = self.workspace()
        workspace.note("Project/Launcher.md", _NOTE)
        source_before = _source_snapshot(workspace.source_root)
        vault_before = _vault_snapshot(workspace.vault)

        code, output, error = self.invoke(workspace, ["inventory", "--json"])
        self.assertEqual((code, error), (0, ""))
        inventory = json.loads(output)
        self.assertEqual(inventory["schema"], "knowledge/1")
        self.assertEqual(
            inventory["release"],
            json.loads((workspace.runtime / "state/release.json").read_text())[
                "release"
            ],
        )
        self.assertEqual(inventory["root"], str(workspace.vault.resolve()))
        self.assertIn(
            "Project/Launcher.md", {entry["path"] for entry in inventory["files"]}
        )

        inventory_path = _private_path(workspace, "inventory.json")
        inventory_path.write_text(
            json.dumps(inventory, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        stale_inventory = dict(inventory)
        stale_inventory["release"] = "retired-release"
        stale_path = _private_path(workspace, "stale-inventory.json")
        stale_path.write_text(
            json.dumps(stale_inventory, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        code, output, error = self.invoke(
            workspace, ["plan", "--inventory", str(stale_path), "--json"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("inventory_release_mismatch", error)
        code, output, error = self.invoke(
            workspace, ["plan", "--inventory", str(inventory_path), "--json"]
        )
        self.assertEqual((code, error), (0, ""))
        self.assertIsInstance(json.loads(output), dict)

        code, output, error = self.invoke(workspace, ["refresh", "--json"])
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["status"], "refreshed")
        self.assertEqual(_source_snapshot(workspace.source_root), source_before)
        self.assertEqual(_vault_snapshot(workspace.vault), vault_before)

    def test_apply_writer_dry_run_and_recovery_are_lease_guarded(self) -> None:
        workspace = self.workspace()
        manifest_path = _private_path(workspace, "capture-manifest.json")
        manifest_path.write_text(
            json.dumps(_capture_manifest(workspace), ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        note_path = workspace.vault / "Atlas/Sources/crypto/26-10/261018_cli_capture.md"
        vault_before = _vault_snapshot(workspace.vault)

        code, output, error = self.invoke(
            workspace,
            [
                "apply",
                "--writer",
                "capture",
                "--manifest",
                str(manifest_path),
                "--journal",
                ".gjc/evidence/knowledge/cli/dry-run.journal.json",
                "--receipt",
                ".gjc/evidence/knowledge/cli/dry-run.receipt.json",
                "--dry-run",
            ],
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["write_state"], "blocked")
        self.assertFalse(note_path.exists())
        self.assertEqual(_vault_snapshot(workspace.vault), vault_before)

        code, output, error = self.invoke(
            workspace,
            [
                "apply",
                "--writer",
                "sync",
                "--manifest",
                str(manifest_path),
                "--journal",
                ".gjc/evidence/knowledge/cli/wrong-writer.journal.json",
                "--receipt",
                ".gjc/evidence/knowledge/cli/wrong-writer.receipt.json",
            ],
        )
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertTrue(error.startswith("knowledge: error: "))
        self.assertFalse(note_path.exists())

        code, output, error = self.invoke(
            workspace,
            [
                "apply",
                "--writer",
                "capture",
                "--manifest",
                str(manifest_path),
                "--journal",
                ".gjc/evidence/knowledge/cli/apply.journal.json",
                "--receipt",
                ".gjc/evidence/knowledge/cli/apply.receipt.json",
            ],
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["write_state"], "applied")
        self.assertTrue(note_path.is_file())

        code, output, error = self.invoke(
            workspace,
            [
                "recover",
                "--journal",
                ".gjc/evidence/knowledge/cli/apply.journal.json",
                "--action",
                "rollback",
            ],
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["write_state"], "rolled-back")
        self.assertFalse(note_path.exists())

    def test_prepare_and_compile_apply_round_trip_through_launcher(self) -> None:
        workspace = self.workspace()
        compile_fixture = json.loads(
            (ROOT / "tests/fixtures/compile_knowledge.json").read_text(
                encoding="utf-8"
            )
        )
        topic = compile_fixture["topic_note"].replace(
            "a" * 64, fixtures.core.input_digest([])
        )
        workspace.note(compile_fixture["topic_path"], topic)
        workspace.note(compile_fixture["source_path"], compile_fixture["source_note"])
        prepared_path = _private_path(workspace, "prepared.json")

        code, output, error = self.invoke(
            workspace, ["prepare", "--out", str(prepared_path)]
        )
        self.assertEqual((code, error), (0, ""))
        prepared = json.loads(output)
        self.assertEqual(json.loads(prepared_path.read_text(encoding="utf-8")), prepared)
        self.assertEqual(len(prepared["targets"]), 1)
        _remove_open_index_database(workspace)

        _runtime_path, modules = launcher._load_checked_modules(str(workspace.runtime))
        target = prepared["targets"][0]
        citation = target["source_refs"][0]
        answers = {
            "schema": prepared["schema"],
            "prepared_sha256": modules["compile"].prepared_sha256(prepared),
            "targets": [
                {
                    "path": target["path"],
                    "current_markdown": "The supported window is 37 minutes. [C0001]\n",
                    "citations": [{"id": "C0001", "ref": citation}],
                }
            ],
        }
        answers_path = _private_path(workspace, "answers.json")
        answers_path.write_text(
            json.dumps(answers, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        receipt_path = _private_path(workspace, "compile-receipt.json")
        compile_arguments = [
            "compile-apply",
            "--prepared",
            str(prepared_path),
            "--answers",
            str(answers_path),
            "--receipt",
            str(receipt_path),
        ]
        compiled_topic = workspace.vault / compile_fixture["topic_path"]
        topic_before = compiled_topic.read_bytes()

        code, output, error = self.invoke(workspace, compile_arguments)
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("index_database_missing", error)
        self.assertFalse(workspace.db_path.exists())
        self.assertFalse(receipt_path.exists())
        self.assertEqual(compiled_topic.read_bytes(), topic_before)

        workspace.db_path.touch()
        code, output, error = self.invoke(workspace, compile_arguments)
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("index_failed", error)
        self.assertEqual(workspace.db_path.read_bytes(), b"")
        self.assertFalse(receipt_path.exists())
        self.assertEqual(compiled_topic.read_bytes(), topic_before)
        workspace.db_path.unlink()

        code, output, error = self.invoke(workspace, ["refresh", "--json"])
        self.assertEqual((code, error), (0, ""))
        self.assertTrue(workspace.db_path.is_file())

        code, output, error = self.invoke(workspace, compile_arguments)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["write_state"], "applied")
        self.assertTrue(workspace.db_path.is_file())
        self.assertTrue(receipt_path.is_file())
        self.assertIn("The supported window is 37 minutes.", compiled_topic.read_text(encoding="utf-8"))

    def test_primary_commands_filter_only_installed_source_bindings(self) -> None:
        workspace = self.workspace()
        telegram_id, x_file = _bind_primary_sources(workspace)

        code, output, error = self.invoke(
            workspace,
            [
                "primary",
                "telegram",
                "--ids",
                telegram_id,
                "--source-topic",
                "crypto",
                "--json",
            ],
        )
        self.assertEqual((code, error), (0, ""))
        telegram = json.loads(output)
        self.assertEqual(telegram["source"], "telegram")
        self.assertEqual(
            [event["document_id"] for event in telegram["events"] if event["kind"] == "observation"],
            [telegram_id],
        )
        telegram_observation = next(
            event for event in telegram["events"] if event["kind"] == "observation"
        )
        self.assertEqual(telegram_observation["memberships"], ["crypto"])
        self.assertEqual(
            set(telegram_observation),
            {
                "kind",
                "document_id",
                "canonical_url",
                "published_at",
                "memberships",
                "source_ref",
                "text",
            },
        )
        self.assertNotIn("source_payload", telegram_observation)
        self.assertNotIn("record", telegram_observation)

        code, output, error = self.invoke(
            workspace,
            [
                "primary",
                "x",
                "--files",
                x_file,
                "--source-topic",
                "crypto",
                "--json",
            ],
        )
        self.assertEqual((code, error), (0, ""))
        x_result = json.loads(output)
        self.assertEqual(x_result["source"], "x")
        self.assertEqual(
            [event["document_id"] for event in x_result["events"] if event["kind"] == "observation"],
            ["x/123456789"],
        )
        x_observation = next(
            event for event in x_result["events"] if event["kind"] == "observation"
        )
        self.assertEqual(x_observation["canonical_url"], "https://x.com/i/status/123456789")
        self.assertNotIn("source_payload", x_observation)
        self.assertNotIn("container", x_observation)

    def test_primary_omits_core_rejected_content_without_echoing_it(self) -> None:
        workspace = self.workspace()
        telegram_id, _x_file = _bind_primary_sources(
            workspace,
            telegram_text="Authorization: Bearer CANARY_PRIMARY_SECRET_VALUE",
        )

        code, output, error = self.invoke(
            workspace,
            [
                "primary",
                "telegram",
                "--ids",
                telegram_id,
                "--source-topic",
                "crypto",
                "--json",
            ],
        )

        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("primary_content_excluded", error)
        self.assertNotIn("CANARY_PRIMARY_SECRET_VALUE", error)

    def test_telegram_admissions_survive_process_restart_and_union_topics(self) -> None:
        workspace = self.workspace()
        telegram_id, _x_file = _bind_primary_sources(workspace)
        install_path = workspace.runtime / "install.json"
        release_path = workspace.runtime / "state/release.json"
        install_before = install_path.read_bytes()
        release_before = release_path.read_bytes()

        with fixtures.core.write_lease(workspace.runtime, "sync") as lease:
            pinned_sources = lease.sources_json
            pinned_release = lease.release
            pinned_epoch = lease.epoch

        code, output, error = self.invoke(
            workspace,
            [
                "primary",
                "telegram",
                "--ids",
                telegram_id,
                "--source-topic",
                "crypto",
                "--json",
            ],
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(
            json.loads(
                (workspace.project_root / ".gjc/knowledge/receipts/telegram-admissions.json").read_text()
            )["by_document_id"],
            {telegram_id: ["crypto"]},
        )

        restarted = _invoke_in_new_process(
            workspace,
            [
                "primary",
                "telegram",
                "--ids",
                telegram_id,
                "--source-topic",
                "ai",
                "--json",
            ],
        )
        self.assertEqual((restarted.returncode, restarted.stderr), (0, ""))
        self.assertEqual(
            json.loads(
                (workspace.project_root / ".gjc/knowledge/receipts/telegram-admissions.json").read_text()
            )["by_document_id"],
            {telegram_id: ["ai", "crypto"]},
        )
        self.assertEqual(install_path.read_bytes(), install_before)
        self.assertEqual(release_path.read_bytes(), release_before)
        with fixtures.core.write_lease(workspace.runtime, "sync") as lease:
            self.assertEqual(lease.sources_json, pinned_sources)
            self.assertEqual(lease.release, pinned_release)
            self.assertEqual(lease.epoch, pinned_epoch)
        self.assertEqual(
            [
                tuple(row)
                for row in workspace.connection.execute(
                    "SELECT topic FROM memberships WHERE document_id=? ORDER BY topic",
                    (telegram_id,),
                )
            ],
            [("ai",), ("crypto",)],
        )
        self.assertEqual(list((workspace.runtime / "cache/primary").iterdir()), [])

    def test_replica_append_between_operations_is_not_stale_or_auto_admitted(self) -> None:
        workspace = self.workspace()
        telegram_id, _x_file = _bind_primary_sources(workspace)
        code, _output, error = self.invoke(
            workspace,
            [
                "primary",
                "telegram",
                "--ids",
                telegram_id,
                "--source-topic",
                "crypto",
                "--json",
            ],
        )
        self.assertEqual((code, error), (0, ""))

        replica = workspace.base / "native/telegram.db"
        connection = sqlite3.connect(replica)
        connection.execute(
            "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "-1001234567890", 8, "fixture_channel", "Fixture channel", "channel",
                1792300000, None, "A newly appended unadmitted post", None, None,
                None, None, "[]", 1792300100, 1792300100, 0, "12345", None,
                None, None, None,
            ),
        )
        connection.commit()
        connection.close()
        code, output, error = self.invoke(workspace, ["refresh", "--json"])
        self.assertEqual((code, error), (0, ""))
        self.assertNotIn("membership_snapshot_stale", error)
        self.assertIsNone(
            workspace.connection.execute(
                "SELECT 1 FROM memberships WHERE document_id=?",
                ("telegram/-1001234567890/8",),
            ).fetchone()
        )
        details = json.loads(
            workspace.connection.execute(
                "SELECT details_json FROM coverage WHERE scope='telegram' AND key='source'"
            ).fetchone()[0]
        )
        self.assertEqual(details["records"], 2)
        self.assertEqual(len(details["membership_snapshot_sha256"]), 64)
        legacy = workspace.connection.execute(
            "SELECT status, reason, details_json FROM coverage WHERE scope='telegram' AND key='container:duksua_db'"
        ).fetchone()
        self.assertEqual((legacy[0], legacy[1], json.loads(legacy[2])), ("unavailable", "source_unavailable", {"records": None}))

    def test_missing_telegram_id_is_not_recorded_and_backup_failure_cleans_cache(self) -> None:
        workspace = self.workspace()
        telegram_id, _x_file = _bind_primary_sources(workspace)
        absent_id = "telegram/-1001234567890/99"
        code, output, error = self.invoke(
            workspace,
            [
                "primary",
                "telegram",
                "--ids",
                absent_id,
                "--source-topic",
                "crypto",
                "--json",
            ],
        )
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("primary_id_not_bound", error)
        admissions_path = (
            workspace.project_root
            / ".gjc/knowledge/receipts/telegram-admissions.json"
        )
        self.assertEqual(
            json.loads(admissions_path.read_text())["by_document_id"], {}
        )

        loader = launcher._load_checked_modules

        def fail_backup(runtime, **kwargs):
            runtime_path, modules = loader(runtime, **kwargs)

            def reject(*_args, **_kwargs):
                raise modules["primary"].PrimarySourceError("sqlite_read_failed")

            modules["primary"]._backup_sqlite_readonly = reject
            return runtime_path, modules

        with mock.patch.object(
            launcher, "_load_checked_modules", side_effect=fail_backup
        ):
            code, output, error = self.invoke(
                workspace,
                [
                    "primary",
                    "telegram",
                    "--ids",
                    telegram_id,
                    "--source-topic",
                    "crypto",
                    "--json",
                ],
            )
        self.assertEqual((code, output), (2, ""))
        self.assertIn("sqlite_read_failed", error)
        self.assertEqual(list((workspace.runtime / "cache/primary").iterdir()), [])
        self.assertEqual(
            json.loads(admissions_path.read_text())["by_document_id"], {}
        )

    def test_null_telegram_binding_stays_unbound_without_snapshot_cache(self) -> None:
        workspace = self.workspace()
        code, output, error = self.invoke(
            workspace,
            [
                "primary",
                "telegram",
                "--ids",
                "telegram/-1001234567890/7",
                "--source-topic",
                "crypto",
                "--json",
            ],
        )
        self.assertEqual((code, output), (2, ""))
        self.assertIn("primary_source_unbound", error)
        self.assertFalse((workspace.runtime / "cache/primary").exists())

    def test_site_export_and_prep_validate_receipts(self) -> None:
        workspace = self.workspace()
        _populate_site_vault(workspace)
        content = workspace.project_root / "content"

        code, output, error = self.invoke(
            workspace, ["site-export", "--out", str(content)]
        )
        self.assertEqual((code, error), (0, ""))
        export_result = json.loads(output)
        export_receipt = json.loads((content / ".export.json").read_text())
        expected_diagnostics = [
            "excluded attachment Atlas/Sources/notes.txt: attachment-content-unadmitted",
            "excluded attachment Atlas/Sources/orphan.png: attachment-not-embedded",
        ]
        self.assertEqual(export_result["diagnostics"], expected_diagnostics)
        self.assertEqual(
            export_receipt["diagnostics"],
            [
                {
                    "kind": "excluded_attachment",
                    "reason": "attachment-content-unadmitted",
                },
                {"kind": "excluded_attachment", "reason": "attachment-not-embedded"},
            ],
        )
        self.assertNotIn("Atlas/Sources/notes.txt", json.dumps(export_receipt))
        self.assertNotIn("Atlas/Sources/orphan.png", json.dumps(export_receipt))
        self.assertEqual(export_receipt["release"], "index-fixture-release")
        self.assertEqual(export_receipt["epoch"], 1)
        self.assertEqual(len(export_receipt["policy_sha256"]), 64)

        code, output, error = self.invoke(
            workspace, ["site-prep", "--content", str(content)]
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(
            json.loads((content / ".export.json").read_text())["export_files"],
            json.loads(output)["export_files"],
        )
        exported_index = content / "index.md"
        exported_index_before = exported_index.read_bytes()
        exported_index.write_bytes(exported_index_before + b"tampered\n")
        code, output, error = self.invoke(
            workspace, ["site-prep", "--content", str(content)]
        )
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("site_export_stale", error)
        exported_index.write_bytes(exported_index_before)

        receipt_path = content / ".export.json"
        receipt_before = receipt_path.read_bytes()
        stale_policy = json.loads(receipt_before)
        stale_policy["policy_sha256"] = "0" * 64
        receipt_path.write_text(json.dumps(stale_policy), encoding="utf-8")
        code, output, error = self.invoke(workspace, ["site-prep", "--content", str(content)])
        self.assertEqual((code, output), (2, ""))
        self.assertIn("site_export_stale", error)
        receipt_path.write_bytes(receipt_before)

        release_path = workspace.runtime / "state/release.json"
        release_before = release_path.read_bytes()
        release = json.loads(release_before)
        release["epoch"] += 1
        release_path.write_text(json.dumps(release), encoding="utf-8")
        code, output, error = self.invoke(workspace, ["site-prep", "--content", str(content)])
        self.assertEqual((code, output), (2, ""))
        self.assertIn("site_export_stale", error)
        release_path.write_bytes(release_before)

        _bind_primary_sources(workspace)
        code, output, error = self.invoke(
            workspace,
            [
                "primary",
                "telegram",
                "--ids",
                "telegram/-1001234567890/99",
                "--source-topic",
                "crypto",
                "--json",
            ],
        )
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("primary_id_not_bound", error)

        code, output, error = self.invoke(
            workspace,
            [
                "primary",
                "x",
                "--files",
                "r001.json",
                "--source-topic",
                "ai",
                "--json",
            ],
        )
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("primary_source_unbound", error)

        code, output, error = self.invoke(
            workspace,
            [
                "primary",
                "x",
                "--files",
                "/foreign/r001.json",
                "--source-topic",
                "crypto",
                "--json",
            ],
        )
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("primary_file_outside_binding", error)

    def test_changed_exported_attachment_makes_prep_stale(self) -> None:
        workspace = self.workspace()
        _populate_site_vault(workspace)
        attachment = workspace.vault / "Atlas/Sources/brief.txt"
        attachment.write_text("Plain brief\n", encoding="utf-8")
        (workspace.vault / "Atlas/Sources/Briefs.md").write_text(
            "---\ntype: resource\ntitle: Briefs\ndate: 2026-10-21\naliases: []\ntags: []\n---\n"
            "# Briefs\n\nRead [[Atlas/Sources/brief.txt]].\n",
            encoding="utf-8",
        )
        content = workspace.project_root / "content"
        code, _output, error = self.invoke(workspace, ["site-export", "--out", str(content)])
        self.assertEqual((code, error), (0, ""))
        self.assertEqual((content / "Atlas/Sources/brief.txt").read_text(encoding="utf-8"), "Plain brief\n")
        attachment.write_text("Edited after export\n", encoding="utf-8")
        code, output, error = self.invoke(workspace, ["site-prep", "--content", str(content)])
        self.assertEqual((code, output), (2, ""))
        self.assertIn("site_export_stale", error)

    def test_retired_site_commands_are_rejected(self) -> None:
        workspace = self.workspace()
        for command in ("site-build", "site-publish", "site-rollback"):
            with self.subTest(command=command):
                code, output, error = self.invoke(workspace, [command])
                self.assertEqual((code, output), (2, ""))
                self.assertIn("invalid_arguments", error)

    def test_site_export_and_prep_refuse_release_hold(self) -> None:
        workspace = self.workspace()
        content = workspace.project_root / "content"
        hold = workspace.runtime / "release-hold.json"
        hold.write_text(json.dumps({
            "schema": "knowledge-release-hold/1", "release_id": "release-1",
            "held_at": "2026-12-05T00:00:00Z", "allow": ["site-release"],
        }), encoding="utf-8")
        hold.chmod(0o400)
        with mock.patch.dict("os.environ", {"KNOWLEDGE_SITE_RELEASE_ID": "release-1"}):
            for argv in (["site-export", "--out", str(content)],
                         ["site-prep", "--content", str(content)]):
                with self.subTest(command=argv[0]):
                    code, output, error = self.invoke(workspace, argv)
                    self.assertEqual((code, output), (2, ""))
                    self.assertIn("release_held", error)
                    self.assertFalse(content.exists())

    def test_site_commands_require_release_pinned_exporter_and_preprocessor(self) -> None:
        with self.subTest("missing site source hashes"):
            workspace = self.workspace()
            install_path = workspace.runtime / "install.json"
            install = json.loads(install_path.read_text(encoding="utf-8"))
            del install["files"]["site/vault_export.py"]
            del install["files"]["site/prep_content.py"]
            _write_install(workspace, install)
            content = workspace.project_root / "content"
            code, output, error = self.invoke(
                workspace, ["site-export", "--out", str(content)]
            )
            self.assertEqual(code, 2)
            self.assertEqual(output, "")
            self.assertIn("site_sources_not_installed", error)

        with self.subTest("changed exporter bytes"):
            workspace = self.workspace()
            path = workspace.source_root / "site/vault_export.py"
            path.write_bytes(path.read_bytes() + b"\n# modified\n")
            code, output, error = self.invoke(
                workspace,
                ["site-export", "--out", str(workspace.project_root / "content")],
            )
            self.assertEqual(code, 2)
            self.assertEqual(output, "")
            self.assertIn("source_hash_mismatch", error)

        with self.subTest("changed preprocessor bytes"):
            workspace = self.workspace()
            path = workspace.source_root / "site/prep_content.py"
            path.write_bytes(path.read_bytes() + b"\n# modified\n")
            code, output, error = self.invoke(
                workspace,
                ["site-prep", "--content", str(workspace.project_root / "content")],
            )
            self.assertEqual(code, 2)
            self.assertEqual(output, "")
            self.assertIn("source_hash_mismatch", error)

    def test_unknown_arguments_and_any_checked_module_hash_mismatch_fail_closed(self) -> None:
        workspace = self.workspace()
        for argv in (
            ["inventory", "--json", "--unknown"],
            ["prepare", "--out", str(_private_path(workspace, "unused.json")), "extra"],
            ["primary", "unknown"],
        ):
            with self.subTest(argv=argv):
                code, output, error = self.invoke(workspace, argv)
                self.assertEqual(code, 2)
                self.assertEqual(output, "")
                self.assertIn("invalid_arguments", error)

        compile_source = workspace.source_root / "vault-pipeline/compile.py"
        compile_source.write_bytes(compile_source.read_bytes() + b"\n# drift\n")
        with mock.patch.object(launcher, "_execute_checked") as execute_checked:
            code, output, error = self.invoke(workspace, ["coverage", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("source_hash_mismatch", error)
        execute_checked.assert_not_called()

    def test_direct_invocation_requires_installed_command(self) -> None:
        result = subprocess.run(
            [sys.executable, str(ROOT / "oci-gajaeway/knowledge/knowledge.py")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("Use the installed `knowledge` command", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_refresh_failure_never_falls_back_to_cached_search(self) -> None:
        workspace = self.workspace()
        workspace.note("Project/Launcher.md", _NOTE)
        code, _output, error = self.invoke(
            workspace, ["search", "evidence", "nebula retrieval marker", "--json"]
        )
        self.assertEqual((code, error), (0, ""))

        loader = launcher._load_checked_modules
        search_calls = []

        def fail_refresh(runtime, **kwargs):
            runtime_path, modules = loader(runtime, **kwargs)

            def refresh(*_args, **_kwargs):
                raise modules["index"].IndexFailure("fixture_refresh_failed")

            modules["index"].refresh = refresh
            original_search = modules["search"].search

            def record_search(*args, **kwargs):
                search_calls.append(True)
                return original_search(*args, **kwargs)

            modules["search"].search = record_search
            return runtime_path, modules

        with mock.patch.object(
            launcher, "_load_checked_modules", side_effect=fail_refresh
        ):
            code, output, error = self.invoke(
                workspace,
                ["search", "evidence", "nebula retrieval marker", "--json"],
            )
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("index_failed", error)
        self.assertEqual(search_calls, [])
        self.assertNotIn("nebula retrieval marker", error)

    def test_interpreter_hash_missing_source_and_foreign_root_are_denied(self) -> None:
        with self.subTest("interpreter"):
            workspace = self.workspace()
            install_path = workspace.runtime / "install.json"
            install = json.loads(install_path.read_text(encoding="utf-8"))
            install["python"] = "/foreign/python"
            _write_install(workspace, install)
            code, _output, error = self.invoke(workspace, ["coverage", "--json"])
            self.assertEqual(code, 2)
            self.assertIn("interpreter_mismatch", error)

        with self.subTest("source hash"):
            workspace = self.workspace()
            path = workspace.source_root / "research-index/search.py"
            path.write_bytes(path.read_bytes() + b"\n# changed\n")
            code, _output, error = self.invoke(workspace, ["coverage", "--json"])
            self.assertEqual(code, 2)
            self.assertIn("source_hash_mismatch", error)

        with self.subTest("missing source file"):
            workspace = self.workspace()
            (workspace.source_root / "research-index/search.py").unlink()
            code, _output, error = self.invoke(workspace, ["coverage", "--json"])
            self.assertEqual(code, 2)
            self.assertIn("source_file_missing", error)

        with self.subTest("missing source entry"):
            workspace = self.workspace()
            install_path = workspace.runtime / "install.json"
            install = json.loads(install_path.read_text(encoding="utf-8"))
            del install["files"]["research-index/search.py"]
            _write_install(workspace, install)
            code, _output, error = self.invoke(workspace, ["coverage", "--json"])
            self.assertEqual(code, 2)
            self.assertIn("source_manifest_incomplete", error)

        with self.subTest("foreign source root"):
            workspace = self.workspace()
            install_path = workspace.runtime / "install.json"
            install = json.loads(install_path.read_text(encoding="utf-8"))
            foreign_root = workspace.base / "foreign-source"
            shutil.copytree(workspace.source_root, foreign_root)
            install["source_root"] = str(foreign_root.resolve())
            _write_install(workspace, install)
            code, _output, error = self.invoke(workspace, ["coverage", "--json"])
            self.assertEqual(code, 2)
            self.assertIn("knowledge_command_failed", error)

    def test_a_different_interpreter_path_cannot_borrow_the_same_base_binary(
        self,
    ) -> None:
        workspace = self.workspace()
        foreign_python = workspace.base / "unapproved-venv/bin/python"
        foreign_python.parent.mkdir(parents=True)
        foreign_python.symlink_to(Path(sys.executable).resolve())
        install_path = workspace.runtime / "install.json"
        install = json.loads(install_path.read_text(encoding="utf-8"))
        install["python"] = str(foreign_python)
        _write_install(workspace, install)
        code, output, error = self.invoke(workspace, ["coverage", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("interpreter_mismatch", error)

    def test_database_open_never_creates_foreign_db_or_changes_sources(self) -> None:
        workspace = self.workspace()
        install_path = workspace.runtime / "install.json"
        install = json.loads(install_path.read_text(encoding="utf-8"))
        external_db = workspace.base / "outside.db"
        install["db"] = str(external_db.resolve())
        _write_install(workspace, install)
        before = _source_snapshot(workspace.source_root)

        code, output, error = self.invoke(workspace, ["coverage", "--json"])

        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertTrue(error.startswith("knowledge: error:"))
        self.assertFalse(external_db.exists())
        self.assertEqual(_source_snapshot(workspace.source_root), before)

    def test_refresh_creates_only_the_bound_index_database(self) -> None:
        workspace = self.workspace()
        _remove_open_index_database(workspace)

        code, output, error = self.invoke(workspace, ["refresh", "--json"])

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["status"], "refreshed")
        self.assertTrue(workspace.db_path.is_file())
        self.assertFalse((workspace.base / "index.db").exists())

    def test_coverage_does_not_initialize_a_missing_index(self) -> None:
        workspace = self.workspace()
        _remove_open_index_database(workspace)

        code, output, error = self.invoke(workspace, ["coverage", "--json"])

        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("index_database_missing", error)
        self.assertFalse(workspace.db_path.exists())


if __name__ == "__main__":
    unittest.main()
