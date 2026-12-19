"""Synthetic tests for the guarded incremental section index.

All scratch data is confined to the .gjc evidence root.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import uuid
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence/test-evidence/knowledge/01a14d38-3828-738a-b68f-68b33aebb93f"
SCRATCH = EVIDENCE / "index-tests"
OBSERVED = "2026-10-18T12:00:00Z"
CORE_PATH = ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py"
PRIMARY_PATH = ROOT / "oci-gajaeway/knowledge/research-index/primary_sources.py"
INDEX_PATH = ROOT / "oci-gajaeway/knowledge/research-index/index.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_MODULE_NAMESPACE = uuid.uuid4().hex
core = load_module(f"knowledge_vault_{_MODULE_NAMESPACE}", CORE_PATH)
primary = load_module(f"knowledge_primary_sources_{_MODULE_NAMESPACE}", PRIMARY_PATH)
index = load_module(f"knowledge_index_contract_{_MODULE_NAMESPACE}", INDEX_PATH)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_digest(value) -> str:
    return sha(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    )


def x_response(posts: list[dict]) -> dict:
    return {
        "data": posts,
        "includes": {"users": []},
        "meta": {"result_count": len(posts)},
    }


def x_post(post_id: str, text: str) -> dict:
    return {
        "id": post_id,
        "author_id": "9001",
        "created_at": "2026-10-18T01:02:03Z",
        "text": text,
        "entities": {"urls": []},
    }


class IndexWorkspace:
    def __init__(self, sources: dict | None = None) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="index-", dir=SCRATCH)
        self.base = Path(self.temporary.name)
        self.project_root = self.base / "project"
        self.source_root = self.project_root / "oci-gajaeway/knowledge"
        self.runtime = self.project_root / "var/knowledge/runtime"
        self.vault = self.base / "vault"
        self.db_path = self.runtime / "data/index.db"
        for path in (
            self.source_root,
            self.runtime / "state",
            self.db_path.parent,
            self.vault,
        ):
            path.mkdir(parents=True, exist_ok=True)

        source_files = {
            "vault-pipeline/vault.py": (
                ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py"
            ).read_bytes(),
            "vault-pipeline/crosswalk.py": (
                ROOT / "oci-gajaeway/knowledge/vault-pipeline/crosswalk.py"
            ).read_bytes(),
            "research-index/primary_sources.py": (
                ROOT / "oci-gajaeway/knowledge/research-index/primary_sources.py"
            ).read_bytes(),
        }
        installed_hashes = {}
        for relative, data in source_files.items():
            target = self.source_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            installed_hashes[relative] = sha(data)

        install = {
            "schema": core.SCHEMA,
            "release": "index-fixture-release",
            "project_root": str(self.project_root.resolve()),
            "source_root": str(self.source_root.resolve()),
            "vault": str(self.vault.resolve()),
            "db": str(self.db_path.resolve()),
            "python": sys.executable,
            "files": installed_hashes,
            "sources": sources,
        }
        (self.runtime / "install.json").write_text(
            json.dumps(install, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        release = {
            "schema": core.SCHEMA,
            "release": install["release"],
            "epoch": 1,
            "phase": "active",
            "manifest_sha256": canonical_digest(install),
        }
        (self.runtime / "state/release.json").write_text(
            json.dumps(release, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        self.connection = sqlite3.connect(self.db_path)
        self.connection.row_factory = sqlite3.Row

    def close(self) -> None:
        self.connection.close()
        self.temporary.cleanup()

    @contextmanager
    def lease(self):
        with core.write_lease(self.runtime, "sync") as current:
            yield current

    def refresh(self, lease, observed_at: str = OBSERVED):
        return index.refresh(
            self.connection,
            lease=lease,
            observed_at=observed_at,
            core=core,
            primary=primary,
        )

    def note(self, relative: str, text: str) -> Path:
        path = self.vault / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def watch_cache_updates(self) -> list[str]:
        rewrites = []
        self.connection.create_function(
            "fixture_record_write", 1, lambda table: rewrites.append(table)
        )
        for table in ("documents", "chunks"):
            self.connection.execute(
                f"CREATE TRIGGER fixture_{table}_update AFTER UPDATE ON {table} "
                f"BEGIN SELECT fixture_record_write('{table}'); END"
            )
        self.connection.commit()
        return rewrites


class IndexKnowledgeTests(unittest.TestCase):
    def workspace(self, sources: dict | None = None) -> IndexWorkspace:
        value = IndexWorkspace(sources)
        self.addCleanup(value.close)
        return value

    def test_reloading_fixture_preserves_existing_module_bindings(self) -> None:
        other = load_module(f"index_fixture_{uuid.uuid4().hex}", Path(__file__))
        for original, reloaded in ((core, other.core), (primary, other.primary), (index, other.index)):
            self.assertIsNot(original, reloaded)
            self.assertIs(sys.modules[original.__name__], original)
            self.assertIs(sys.modules[reloaded.__name__], reloaded)

    def test_telegram_membership_snapshot_fingerprint_is_pinned_in_receipt(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="fingerprint-", dir=SCRATCH)
        self.addCleanup(temporary.cleanup)
        replica = Path(temporary.name) / "replica.db"
        connection = sqlite3.connect(replica)
        connection.execute(
            "CREATE TABLE messages("
            "chat_id TEXT,msg_id INTEGER,username TEXT,title TEXT,chat_type TEXT,date INTEGER,"
            "edit_date INTEGER,text TEXT,views INTEGER,forwards INTEGER,reactions TEXT,fwd_from TEXT,"
            "links TEXT,first_seen INTEGER,updated INTEGER,is_core INTEGER,sender_id TEXT,reply_to INTEGER,"
            "media_type TEXT,grouped_id TEXT,top_id INTEGER,PRIMARY KEY(chat_id,msg_id))"
        )
        connection.commit()
        connection.close()
        snapshot = {
            "replica_db_sha256": sha(replica.read_bytes()),
            "duksua_db_sha256": None,
            "by_document_id": {},
        }
        sources = {
            "telegram": {
                "replica_db": str(replica.resolve()),
                "duksua_db": None,
                "duksua_chat_id": "-1000000000101",
                "membership_snapshot": snapshot,
            },
            "x": {"crypto": None, "ai": None},
        }
        workspace = self.workspace(sources)
        original_iter = primary.iter_primary_sources
        current_fingerprint = "a" * 64

        def with_fingerprint(sources, *, observed_at):
            for event in original_iter(sources, observed_at=observed_at):
                if event.get("kind") == "coverage" and event.get("source") == "telegram":
                    event = dict(event)
                    event["membership_snapshot_sha256"] = current_fingerprint
                yield event

        with mock.patch.object(primary, "iter_primary_sources", side_effect=with_fingerprint):
            with workspace.lease() as lease:
                first = workspace.refresh(lease)["corpus_receipt"]
                same = workspace.refresh(lease)["corpus_receipt"]
                self.assertEqual(first, same)
                self.assertEqual(first["membership_snapshot_sha256"], current_fingerprint)
                details = json.loads(
                    workspace.connection.execute(
                        "SELECT details_json FROM coverage WHERE scope='telegram' AND key='source'"
                    ).fetchone()[0]
                )
                self.assertEqual(
                    details["membership_snapshot_sha256"], current_fingerprint
                )

                current_fingerprint = "b" * 64
                changed = workspace.refresh(lease)["corpus_receipt"]
                self.assertNotEqual(first["corpus_sha256"], changed["corpus_sha256"])
                self.assertEqual(
                    changed["membership_snapshot_sha256"], current_fingerprint
                )

    def set_x_binding(
        self, workspace: IndexWorkspace, posts: list[dict], topics=("crypto",)
    ) -> dict:
        roots: dict[str, Path] = {}
        for topic in topics:
            directory = workspace.base / "native" / "x" / topic
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "r001.json").write_text(
                json.dumps(
                    x_response(posts), ensure_ascii=False, separators=(",", ":")
                ),
                encoding="utf-8",
            )
            roots[topic] = directory
        return {
            "telegram": None,
            "x": {
                "crypto": str(roots["crypto"].resolve()) if "crypto" in roots else None,
                "ai": str(roots["ai"].resolve()) if "ai" in roots else None,
            },
        }

    def test_native_coverage_only_change_is_published(self) -> None:
        workspace = self.workspace()
        binding = self.set_x_binding(
            workspace, [x_post("990000000000000001", "Stable native text")]
        )
        install_path = workspace.runtime / "install.json"
        install = json.loads(install_path.read_text(encoding="utf-8"))
        install["sources"] = binding
        install_path.write_text(
            json.dumps(install, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        state_path = workspace.runtime / "state/release.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["manifest_sha256"] = canonical_digest(install)
        state_path.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )

        original_iter = primary.iter_primary_sources

        def changed_coverage(sources, *, observed_at):
            for event in original_iter(sources, observed_at=observed_at):
                if event.get("kind") != "coverage":
                    yield event
                    continue
                event = dict(event)
                if event.get("source") == "x" and event.get("topic") == "crypto":
                    event["snapshot_sha256"] = "c" * 64
                    event["observations"] += 1
                    event["text_records"] += 1
                elif event.get("source") == "telegram":
                    event["duksua_db_bound"] = False
                yield event

        with workspace.lease() as lease:
            first = workspace.refresh(lease)
            document_ids = [
                row[0]
                for row in workspace.connection.execute(
                    "SELECT document_id FROM documents ORDER BY document_id"
                )
            ]
            before_changes = workspace.connection.total_changes
            with mock.patch.object(
                primary, "iter_primary_sources", side_effect=changed_coverage
            ):
                changed = workspace.refresh(lease)

            self.assertNotEqual(
                first["corpus_receipt"]["corpus_sha256"],
                changed["corpus_receipt"]["corpus_sha256"],
            )
            self.assertGreater(workspace.connection.total_changes, before_changes)
            self.assertEqual(
                [
                    row[0]
                    for row in workspace.connection.execute(
                        "SELECT document_id FROM documents ORDER BY document_id"
                    )
                ],
                document_ids,
            )
            x_details = json.loads(
                workspace.connection.execute(
                    "SELECT details_json FROM coverage "
                    "WHERE scope='x:crypto' AND key='source'"
                ).fetchone()[0]
            )
            self.assertEqual(x_details["snapshot_sha256"], "c" * 64)
            self.assertEqual(x_details["observations"], 2)
            self.assertEqual(x_details["text_records"], 2)
            container = workspace.connection.execute(
                "SELECT status,reason FROM coverage "
                "WHERE scope='telegram' AND key='container:duksua_db'"
            ).fetchone()
            self.assertEqual(tuple(container), ("unavailable", "source_unavailable"))

    def test_inventory_recomputes_cross_path_markdown_exclusion(self) -> None:
        workspace = self.workspace()
        markdown = workspace.note(
            "Project/Render.md",
            "---\ntype: moc\ntitle: Render\ndate: 2026-10-01\naliases: []\ntags: []\n---\n"
            "# Render\nA real Markdown source.\n",
        )
        pdf = workspace.vault / "Project/Render.pdf"
        pdf.write_bytes(b"PDF fixture")
        original_coverage = core._media_coverage

        def catalogued_pdf(path, raw, text=None):
            if path.endswith(".pdf"):
                return (
                    "catalogued-only",
                    {
                        "pages": 0,
                        "text_pages": [],
                        "failed_pages": [],
                        "creation_date": None,
                    },
                    None,
                )
            return original_coverage(path, raw, text)

        with mock.patch.object(
            core, "_media_coverage", side_effect=catalogued_pdf
        ):
            with workspace.lease() as lease:
                workspace.refresh(lease)
                self.assertIsNone(
                    workspace.connection.execute(
                        "SELECT 1 FROM documents WHERE document_id='vault:Project/Render.pdf'"
                    ).fetchone()
                )
                markdown.unlink()
                workspace.refresh(lease)
                self.assertIsNotNone(
                    workspace.connection.execute(
                        "SELECT 1 FROM documents WHERE document_id='vault:Project/Render.pdf'"
                    ).fetchone()
                )
                coverage = workspace.connection.execute(
                    "SELECT status,reason FROM coverage "
                    "WHERE scope='vault' AND key='Project/Render.pdf'"
                ).fetchone()
                self.assertEqual(tuple(coverage), ("catalogued-only", None))

    def test_inventory_retries_failed_and_partial_media_extractions(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="media-cache-", dir=SCRATCH)
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        outcomes = {
            "failed.pdf": ("failed", {"error": "pdf-extraction:ValueError"}, None),
            "partial.pdf": (
                "text-indexed",
                {
                    "pages": 2,
                    "text_pages": [1],
                    "failed_pages": [2],
                    "creation_date": None,
                },
                "page one",
            ),
            "partial.docx": (
                "text-indexed",
                {
                    "paragraphs": 1,
                    "tables": 0,
                    "unsupported_elements": 1,
                    "created": None,
                },
                "paragraph",
            ),
        }
        for name in outcomes:
            (root / name).write_bytes(b"media fixture")
        calls: list[str] = []

        def extract(path, raw, text=None):
            name = Path(path).name
            calls.append(name)
            return outcomes[name]

        with mock.patch.object(
            core,
            "_media_extractor_identity",
            side_effect=lambda media: f"{media}/fixture-1",
        ), mock.patch.object(core, "_media_coverage", side_effect=extract):
            first = core.inventory(root)
            core.inventory(root, previous=first)

        for name in outcomes:
            self.assertEqual(calls.count(name), 2, name)

    def test_failed_media_coverage_keeps_safe_reasons_and_unit_locators(self) -> None:
        workspace = self.workspace()
        canary = "KB_FAKE_MEDIA_PARSER_MESSAGE"
        outcomes = {
            "Unreadable.pdf": (
                "failed",
                {"error": "pdf-extraction:PdfReadError", "message": canary},
                None,
            ),
            "Encrypted.pdf": ("failed", {"error": "encrypted-pdf"}, None),
            "Page-errors.pdf": (
                "failed",
                {"pages": 2, "text_pages": [], "failed_pages": [1, 2]},
                None,
            ),
            "Broken.docx": (
                "failed",
                {"error": "docx-extraction:BadZipFile", "message": canary},
                None,
            ),
            "Invalid.txt": (
                "failed",
                {"error": "utf8-decode:17", "message": canary},
                None,
            ),
            "Readable.pdf": (
                "text-indexed",
                {"pages": 2, "text_pages": [1], "failed_pages": [2]},
                "readable first page",
            ),
        }
        for name in outcomes:
            path = workspace.vault / "Resource/Fixtures" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"synthetic media fixture")

        def extract(path, _raw, text=None):
            return outcomes[Path(path).name]

        def resolve_unit(_core, _root, _path, locator, _observed_at):
            return {"section_sha256": sha(b"synthetic unit")}, f"page {locator['page']}"

        with mock.patch.object(core, "_media_coverage", side_effect=extract), mock.patch.object(
            index, "_attachment_unit", side_effect=resolve_unit
        ):
            with workspace.lease() as lease:
                workspace.refresh(lease)

        expected = {
            "Unreadable.pdf": "pdf-unreadable",
            "Encrypted.pdf": "pdf-encrypted",
            "Page-errors.pdf": "page-extraction-failed",
            "Broken.docx": "docx-unreadable",
            "Invalid.txt": "txt-not-utf8",
        }
        for name, reason in expected.items():
            path = f"Resource/Fixtures/{name}"
            row = workspace.connection.execute(
                "SELECT status,reason,details_json FROM coverage "
                "WHERE scope='vault' AND key=?",
                (path,),
            ).fetchone()
            self.assertEqual(row[0], "failed", path)
            self.assertEqual(row[1], reason, path)
            self.assertNotIn("error", json.loads(row[2]), path)
            self.assertNotIn(canary, row[2], path)

        page_one = 'Resource/Fixtures/Readable.pdf#{"kind":"pdf-page","page":1}'
        page_two = 'Resource/Fixtures/Readable.pdf#{"kind":"pdf-page","page":2}'
        units = {
            row["key"]: (row["status"], row["reason"])
            for row in workspace.connection.execute(
                "SELECT key,status,reason FROM coverage WHERE scope='vault-unit' "
                "AND key LIKE 'Resource/Fixtures/Readable.pdf#%'"
            )
        }
        self.assertEqual(units[page_one], ("text-indexed", None))
        self.assertEqual(units[page_two], ("failed", "page-extraction-failed"))

    def test_no_change_refresh_uses_one_hashing_inventory_and_stat_recheck(self) -> None:
        workspace = self.workspace()
        workspace.note(
            "Project/Stable.md",
            "---\ntype: project\ntitle: Stable\ndate: 2026-10-01\naliases: []\ntags: []\n---\n"
            "# Stable\nKeep the fast path verified.\n",
        )
        with workspace.lease() as lease:
            first = workspace.refresh(lease)
            with mock.patch.object(core, "inventory", wraps=core.inventory) as inventory:
                same = workspace.refresh(lease)
            self.assertEqual(inventory.call_count, 1)
            self.assertTrue(inventory.call_args.kwargs["include_stability"])
            self.assertEqual(same["corpus_receipt"], first["corpus_receipt"])

    def test_stability_recheck_rejects_same_mtime_concurrent_edit(self) -> None:
        workspace = self.workspace()
        source = workspace.note(
            "Project/Concurrent.md",
            "---\ntype: project\ntitle: Concurrent\ndate: 2026-10-01\naliases: []\ntags: []\n---\n"
            "# Concurrent\nUse stable hashes for this source.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            original_stable = core.inventory_stable

            def edit_during_recheck(root, inventory):
                old_stat = source.stat()
                source.write_bytes(
                    source.read_bytes().replace(b"stable hashes", b"fresh hashes")
                )
                os.utime(source, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
                return original_stable(root, inventory)

            with mock.patch.object(
                core, "inventory_stable", side_effect=edit_during_recheck
            ):
                with self.assertRaises(index.IndexFailure) as changed:
                    workspace.refresh(lease)
        self.assertEqual(changed.exception.code, "vault_source_changed_during_read")

    def test_stability_recheck_ignores_writes_inside_a_protected_directory(self) -> None:
        workspace = self.workspace()
        workspace.note(
            "Project/Steady.md",
            "---\ntype: project\ntitle: Steady\ndate: 2026-10-01\naliases: []\ntags: []\n---\n"
            "# Steady\nUse stable hashes for this source.\n",
        )
        git_dir = Path(workspace.vault) / ".git"
        git_dir.mkdir(exist_ok=True)
        with workspace.lease() as lease:
            workspace.refresh(lease)
            original_stable = core.inventory_stable

            def git_writes_during_recheck(root, inventory):
                (git_dir / "FETCH_HEAD").write_text("fetched\n", encoding="utf-8")
                return original_stable(root, inventory)

            with mock.patch.object(
                core, "inventory_stable", side_effect=git_writes_during_recheck
            ):
                workspace.refresh(lease, "2026-10-18T13:00:00Z")

    def test_media_cache_invalidates_on_extractor_capability_change(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="extractor-cache-", dir=SCRATCH)
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "stable.pdf").write_bytes(b"stable media fixture")
        successful = (
            "text-indexed",
            {
                "pages": 1,
                "text_pages": [1],
                "failed_pages": [],
                "creation_date": None,
            },
            "stable extracted text",
        )

        with mock.patch.object(
            core, "_media_extractor_identity", return_value="pypdf/fixture-1"
        ), mock.patch.object(core, "_media_coverage", return_value=successful) as extract:
            first = core.inventory(root)
            unchanged = core.inventory(root, previous=first)
            self.assertEqual(extract.call_count, 1)

        with mock.patch.object(
            core, "_media_extractor_identity", return_value="pypdf/fixture-2"
        ), mock.patch.object(core, "_media_coverage", return_value=successful) as extract:
            changed = core.inventory(root, previous=unchanged)
            self.assertEqual(extract.call_count, 1)
        self.assertEqual(changed["files"][0]["extractor"], "pypdf/fixture-2")

    def test_refresh_requires_live_sync_lease_and_core_projection_contract(
        self,
    ) -> None:
        workspace = self.workspace()
        with self.assertRaises(index.IndexFailure) as no_lease:
            workspace.refresh(None)
        self.assertEqual(no_lease.exception.code, "active_writer_lease_required")

        if not callable(getattr(core, "project_document", None)):
            with workspace.lease() as lease:
                with self.assertRaises(index.IndexFailure) as missing_projection:
                    workspace.refresh(lease)
            self.assertEqual(
                missing_projection.exception.code, "core_project_document_required"
            )
            self.assertFalse(workspace.connection.in_transaction)
        else:
            self.assertTrue(callable(getattr(core, "content_eligibility", None)))

    def test_markdown_admission_is_delegated_to_core(self) -> None:
        workspace = self.workspace()
        path = "Project/CoreDenied.md"
        workspace.note(
            path,
            "---\ntype: project\ntitle: Core denied\ndate: 2026-10-01\naliases: []\ntags: []\n---\n"
            "# Core denied\nSafe authored prose.\n",
        )
        original_admission = core.markdown_admission

        def deny_from_core(relative: str, text: str) -> tuple[bool, str]:
            if relative == path:
                return False, "sensitive-content"
            return original_admission(relative, text)

        with mock.patch.object(
            core, "markdown_admission", side_effect=deny_from_core
        ):
            with workspace.lease() as lease:
                workspace.refresh(lease)
        self.assertEqual(
            workspace.connection.execute(
                "SELECT count(*) FROM documents WHERE document_id=?",
                (f"vault:{path}",),
            ).fetchone()[0],
            0,
        )
        coverage = workspace.connection.execute(
            "SELECT status,reason FROM coverage WHERE scope='vault' AND key=?",
            (index._coverage_path(path, eligible=False),),
        ).fetchone()
        self.assertEqual(tuple(coverage), ("excluded", "sensitive-content"))

    def test_sections_external_fts_and_noop_preserve_chunk_row_ids(self) -> None:
        workspace = self.workspace()
        source = workspace.note(
            "Project/Aurora.md",
            "---\ntype: project\ntitle: Aurora\ndate: 2026-10-01\naliases: [aurora-fixture]\ntags: [synthetic]\n---\n"
            "# Aurora\n\n## Goal\nKeep two approvals before release.\n\n## Decision\nRequire a named owner.\n",
        )
        with workspace.lease() as lease:
            first = workspace.refresh(lease)
            cached_inventory = workspace.connection.execute(
                "SELECT value FROM metadata WHERE key='vault_inventory_cache'"
            ).fetchone()[0]
            self.assertNotIn("Project/Aurora.md", cached_inventory)
            before = workspace.connection.execute(
                "SELECT id,locator_json,section_sha256 FROM chunks WHERE document_id='vault:Project/Aurora.md' ORDER BY id"
            ).fetchall()
            ids_before = [tuple(row) for row in before]
            rewrites = workspace.watch_cache_updates()
            changes_before = workspace.connection.total_changes
            with mock.patch.object(
                core, "project_document", side_effect=AssertionError("reprojected")
            ), mock.patch.object(
                core, "_media_coverage", side_effect=AssertionError("re-extracted")
            ):
                same = workspace.refresh(lease, "2026-10-18T13:00:00Z")
            after = workspace.connection.execute(
                "SELECT id,locator_json,section_sha256 FROM chunks WHERE document_id='vault:Project/Aurora.md' ORDER BY id"
            ).fetchall()
            self.assertEqual([tuple(row) for row in after], ids_before)
            self.assertEqual(rewrites, [])
            self.assertEqual(workspace.connection.total_changes, changes_before)
            self.assertEqual(same["corpus_receipt"], first["corpus_receipt"])
            self.assertEqual(
                workspace.connection.execute(
                    "SELECT normalized FROM aliases WHERE document_id='vault:Project/Aurora.md'"
                ).fetchall()[0][0],
                "aurora-fixture",
            )
            hit = workspace.connection.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?",
                ('"approvals" AND "release"',),
            ).fetchall()
            self.assertTrue(hit)
        self.assertTrue(source.is_file())

    def test_metadata_only_change_updates_fts_for_navigation_without_source_refs(
        self,
    ) -> None:
        workspace = self.workspace()
        source = workspace.note(
            "MOC/Routes.md",
            "---\ntype: moc\ntitle: Original map\ndate: 2026-10-01\naliases: [old-route]\ntags: []\n---\n# Routes\nStable navigation prose.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            before = [
                tuple(row)
                for row in workspace.connection.execute(
                    "SELECT id,text,source_ref_json FROM chunks ORDER BY id"
                )
            ]
            self.assertTrue(before)
            self.assertTrue(all(row[2] is None for row in before))
            source.write_text(
                source.read_text()
                .replace("Original map", "Revised map")
                .replace("old-route", "new-route"),
                encoding="utf-8",
            )
            workspace.refresh(lease)
            after = [
                tuple(row)
                for row in workspace.connection.execute(
                    "SELECT id,text,source_ref_json FROM chunks ORDER BY id"
                )
            ]
            self.assertEqual(after, before)
            for text in ('"Revised map"', '"new-route"'):
                self.assertEqual(
                    workspace.connection.execute(
                        "SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH ?",
                        (text,),
                    ).fetchone()[0],
                    len(before),
                )
            self.assertEqual(
                workspace.connection.execute(
                    "SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH ?",
                    ('"old-route"',),
                ).fetchone()[0],
                0,
            )

    def test_same_mtime_content_change_reindexes_without_changing_stable_locator_ids(
        self,
    ) -> None:
        workspace = self.workspace()
        source = workspace.note(
            "Area/Release.md",
            "---\ntype: area\ntitle: Release operations\ndate: 2026-10-01\naliases: []\ntags: []\n---\n"
            "# Release\n\n## Procedure\nUse two approvers before production.\n",
        )
        old_stat = source.stat()
        locator = json.dumps(
            {
                "kind": "authored-section",
                "headings": ["Release", "Procedure"],
                "occurrence": 1,
                "part": 1,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            old = workspace.connection.execute(
                "SELECT id,locator_json,section_sha256 FROM chunks WHERE document_id=? AND locator_json=?",
                ("vault:Area/Release.md", locator),
            ).fetchone()
            source.write_text(
                source.read_text(encoding="utf-8").replace(
                    "two approvers", "new approvers"
                ),
                encoding="utf-8",
            )
            os.utime(source, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            workspace.refresh(lease)
            new = workspace.connection.execute(
                "SELECT id,locator_json,section_sha256,text FROM chunks WHERE document_id=? AND locator_json=?",
                ("vault:Area/Release.md", locator),
            ).fetchone()
        self.assertEqual(source.stat().st_mtime_ns, old_stat.st_mtime_ns)
        self.assertEqual(source.stat().st_size, old_stat.st_size)
        self.assertEqual(new["id"], old["id"])
        self.assertEqual(new["locator_json"], old["locator_json"])
        self.assertNotEqual(new["section_sha256"], old["section_sha256"])
        self.assertIn("new approvers", new["text"])

    def test_delete_and_move_remove_old_identity_and_add_new_path(self) -> None:
        workspace = self.workspace()
        old = workspace.note(
            "Project/Queue.md",
            "---\ntype: project\ntitle: Queue\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Queue\n\n## Goal\nKeep reviews ordered.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            moved = workspace.vault / "Area/Queue.md"
            moved.parent.mkdir(parents=True)
            old.rename(moved)
            workspace.refresh(lease)
            self.assertIsNone(
                workspace.connection.execute(
                    "SELECT 1 FROM documents WHERE document_id='vault:Project/Queue.md'"
                ).fetchone()
            )
            self.assertIsNotNone(
                workspace.connection.execute(
                    "SELECT 1 FROM documents WHERE document_id='vault:Area/Queue.md'"
                ).fetchone()
            )
            moved.unlink()
            workspace.refresh(lease)
            self.assertIsNone(
                workspace.connection.execute(
                    "SELECT 1 FROM documents WHERE document_id='vault:Area/Queue.md'"
                ).fetchone()
            )

    def test_controlled_canonical_ownership_survives_a_missing_project(self) -> None:
        workspace = self.workspace()
        workspace.note(
            "Efforts/On/Aurora/_index.md",
            "---\ntype: project\ntitle: Aurora\ndate: 2026-10-01\naliases: []\ntags: []\nproject: Aurora\n---\n# Aurora\nKeep the release auditable.\n",
        )
        alias_file = workspace.note(
            "Efforts/_aliases.yaml", "Aurora:\n  aliases: []\nQueue:\n  aliases: []\n"
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            previous = workspace.connection.execute(
                "SELECT count(*) FROM documents"
            ).fetchone()[0]
            alias_file.write_text(
                "Aurora:\n  aliases: [Queue]\nQueue:\n  aliases: []\n", encoding="utf-8"
            )
            with self.assertRaises(index.IndexFailure) as rejected:
                workspace.refresh(lease)
            self.assertEqual(rejected.exception.code, "alias_identity_ambiguous")
            self.assertEqual(
                workspace.connection.execute(
                    "SELECT count(*) FROM documents"
                ).fetchone()[0],
                previous,
            )
            self.assertFalse(workspace.connection.in_transaction)

    def test_controlled_alias_writer_and_index_share_unicode_and_space_ownership(
        self,
    ) -> None:
        from test_vault_knowledge import manifest_for, patch_entry

        workspace = self.workspace()
        for name in ("Aurora", "Queue"):
            workspace.note(
                f"Efforts/On/{name}/_index.md",
                f"---\ntype: project\ntitle: {name}\ndate: 2026-10-01\naliases: []\ntags: []\nproject: {name}\n---\n# {name}\nOrdinary project evidence.\n",
            )
        before = "# Preserve authored spelling\nAurora:\n  aliases: [Café, 'Build   Route']\nQueue:\n  aliases: []\n"
        alias_file = workspace.note("Efforts/_aliases.yaml", before)
        with core.write_lease(workspace.runtime, "daily-project") as lease:
            for value in ("Café", "build route"):
                with self.subTest(alias=value):
                    alias_file.write_text(before, encoding="utf-8")
                    after = before.replace(
                        "Queue:\n  aliases: []", f"Queue:\n  aliases: ['{value}']"
                    )
                    entry = patch_entry(
                        "Efforts/_aliases.yaml",
                        before,
                        after,
                        "daily-project",
                        ["daily:aliases:Queue"],
                    )
                    with self.assertRaises(core.KnowledgeError):
                        core.apply_manifest(
                            workspace.vault,
                            manifest_for(workspace.vault, lease, "daily-project", [entry]),
                            ".gjc/evidence/alias-collision-journal.json",
                            ".gjc/evidence/alias-collision-receipt.json",
                            lease,
                        )
                    self.assertEqual(alias_file.read_text(), before)
            alias_file.write_text(before, encoding="utf-8")
            after = before.replace(
                "Queue:\n  aliases: []", "Queue:\n  aliases: ['New owner']"
            )
            entry = patch_entry(
                "Efforts/_aliases.yaml", before, after, "daily-project", ["daily:aliases:Queue"]
            )
            receipt = core.apply_manifest(
                workspace.vault,
                manifest_for(workspace.vault, lease, "daily-project", [entry]),
                ".gjc/evidence/alias-addition-journal.json",
                ".gjc/evidence/alias-addition-receipt.json",
                lease,
            )
            self.assertEqual(receipt["write_state"], "applied")
        with workspace.lease() as lease:
            workspace.refresh(lease)
            owner = workspace.connection.execute(
                "SELECT document_id FROM aliases WHERE normalized='new owner'"
            ).fetchone()[0]
            self.assertEqual(owner, "vault:Efforts/On/Queue/_index.md")
            self.assertEqual(alias_file.read_text(), after)

    def test_project_alias_yaml_is_identity_only_literal_and_collision_blocks_batch(
        self,
    ) -> None:
        workspace = self.workspace()
        workspace.note(
            "Efforts/On/Aurora/_index.md",
            "---\ntype: project\ntitle: Aurora\ndate: 2026-10-01\naliases: [literal-name]\ntags: []\nproject: Aurora\n---\n# Aurora\n\n## Goal\nKeep the release auditable.\n",
        )
        workspace.note(
            "Efforts/On/Aurora/Context.md",
            "---\ntype: project\ntitle: Aurora\ndate: 2026-10-01\naliases: []\ntags: []\nproject: Aurora\n---\n# Aurora context\nPreserve this distinct authored document.\n",
        )
        alias_file = workspace.note(
            "Efforts/_aliases.yaml",
            "Aurora:\n  aliases: [aurora-cli, Aurora-CLI]\n  tier: 1\n_tooling:\n  aliases: [local-helper]\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            rows = workspace.connection.execute(
                "SELECT alias,normalized,kind FROM aliases WHERE document_id='vault:Efforts/On/Aurora/_index.md' ORDER BY normalized,kind"
            ).fetchall()
            self.assertIn(
                ("literal-name", "literal-name", "literal"),
                [tuple(row) for row in rows],
            )
            self.assertIn(
                ("aurora-cli", "aurora-cli", "project-alias"),
                [tuple(row) for row in rows],
            )
            self.assertFalse(any(row[0] == "local-helper" for row in rows))
            self.assertIsNone(
                workspace.connection.execute(
                    "SELECT 1 FROM documents WHERE path='Efforts/_aliases.yaml'"
                ).fetchone()
            )
            self.assertTrue(
                workspace.connection.execute(
                    "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?",
                    ('"aurora-cli"',),
                ).fetchall()
            )
            alias_file.write_text(
                "Aurora:\n  aliases: [launch-route]\n  tier: 1\n_tooling:\n  aliases: [local-helper]\n",
                encoding="utf-8",
            )
            workspace.refresh(lease, "2026-10-18T13:00:00Z")
            self.assertTrue(
                workspace.connection.execute(
                    "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?",
                    ('"launch-route"',),
                ).fetchall()
            )
            self.assertEqual(
                workspace.connection.execute(
                    "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?",
                    ('"aurora-cli"',),
                ).fetchall(),
                [],
            )

            previous_count = workspace.connection.execute(
                "SELECT count(*) FROM documents"
            ).fetchone()[0]
            alias_file.write_text(
                "Aurora:\n  aliases: [shared]\nQueue:\n  aliases: [shared]\n",
                encoding="utf-8",
            )
            workspace.note(
                "Efforts/On/Queue/_index.md",
                "---\ntype: project\ntitle: Queue\ndate: 2026-10-01\naliases: []\ntags: []\nproject: Queue\n---\n# Queue\n\n## Goal\nKeep work ordered.\n",
            )
            with self.assertRaises(index.IndexFailure) as conflict:
                workspace.refresh(lease)
            self.assertEqual(conflict.exception.code, "alias_identity_ambiguous")
            self.assertEqual(
                workspace.connection.execute(
                    "SELECT count(*) FROM documents"
                ).fetchone()[0],
                previous_count,
            )

    def test_denied_internal_link_label_and_credential_metadata_never_enter_index(
        self,
    ) -> None:
        workspace = self.workspace()
        workspace.note(
            "Project/Change.md",
            "---\ntype: project\ntitle: Change control\ndate: 2026-10-01\naliases: []\ntags: []\n---\n"
            "# Change control\n\n## Decision\nKeep the ordinary review visible.\n"
            "[[.gjc/private/DENY_SECRET_TITLE_7Q4.md|DENY_SECRET_LABEL_7Q4]]\n",
        )
        workspace.note(
            ".gjc/private/DENY_SECRET_TITLE_7Q4.md",
            "---\ntype: meta\ntitle: DENY_SECRET_TITLE_7Q4\ndate: 2026-10-01\naliases: [DENY_SECRET_ALIAS_7Q4]\ntags: []\n---\n"
            "INVENTED_CANARY_SECRET_7Q4\n",
        )
        workspace.note(
            "Project/Denied.md",
            "---\ntype: project\ntitle: Denied\ndate: 2026-10-01\naliases: [DENY_METADATA_ALIAS_7Q4]\ntags: []\n---\n"
            "# Denied\n\n## Note\napi_key: invented_fixture_value_987654321\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            rows = workspace.connection.execute(
                "SELECT text FROM chunks UNION ALL SELECT title FROM documents "
                "UNION ALL SELECT alias FROM aliases UNION ALL SELECT url FROM urls "
                "UNION ALL SELECT source_ref_json FROM chunks WHERE source_ref_json IS NOT NULL "
                "UNION ALL SELECT metadata_json FROM documents"
            ).fetchall()
            indexed = "\n".join(str(row[0]) for row in rows)
            for denied in (
                "DENY_SECRET_LABEL_7Q4",
                "DENY_SECRET_TITLE_7Q4",
                "DENY_SECRET_ALIAS_7Q4",
                "INVENTED_CANARY_SECRET_7Q4",
                "DENY_METADATA_ALIAS_7Q4",
                "invented_fixture_value_987654321",
            ):
                self.assertNotIn(denied, indexed)
            self.assertIsNotNone(
                workspace.connection.execute(
                    "SELECT 1 FROM documents WHERE document_id='vault:Project/Change.md'"
                ).fetchone()
            )
            self.assertIsNone(
                workspace.connection.execute(
                    "SELECT 1 FROM documents WHERE document_id='vault:Project/Denied.md'"
                ).fetchone()
            )

    def test_projected_paragraph_keeps_allowed_sentence_and_resolves_full_document_references(
        self,
    ) -> None:
        workspace = self.workspace()
        workspace.note(
            "Efforts/On/Allowed.md",
            "---\ntype: project\ntitle: Allowed\ndate: 2026-10-01\naliases: []\ntags: []\n---\n"
            "# Allowed\n\n## Public\nThis target section is public.\n",
        )
        workspace.note(
            "Efforts/On/Anchor.md",
            "---\ntype: project\ntitle: Anchor\ndate: 2026-10-01\naliases: []\ntags: []\n---\n"
            "# Anchor\n\n## Public\nAllowed anchor.\n\n## Tracking\nDENY_TRACKING_CONTENT_4M2\n",
        )
        workspace.note(
            "Efforts/On/AP08.md",
            "---\ntype: area\ntitle: AP08\ndate: 2026-10-01\naliases: []\ntags: []\n---\n"
            "# AP08\n\n## Requirement\n"
            "AP08 requires the approval rationale to remain visible. "
            "[[.gjc/private/hidden.md|DENY_INLINE_LABEL_4M2]] and "
            "[DENY_REFERENCE_LABEL_4M2][tracking], plus [Allowed reference][public], stay in this paragraph.\n"
            "\n## Reference definitions\n"
            '[tracking]: Efforts/On/Anchor.md#Tracking "DENY_REFERENCE_TITLE_4M2"\n'
            "[public]: Efforts/On/Allowed.md#Public\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            rows = workspace.connection.execute(
                "SELECT text FROM chunks UNION ALL SELECT destination FROM links "
                "UNION ALL SELECT source_locator_json FROM links "
                "UNION ALL SELECT details_json FROM coverage"
            ).fetchall()
            indexed = "\n".join(str(row[0]) for row in rows)
            self.assertIn(
                "AP08 requires the approval rationale to remain visible", indexed
            )
            self.assertIn("Allowed reference", indexed)
            for denied in (
                "DENY_INLINE_LABEL_4M2",
                "DENY_REFERENCE_LABEL_4M2",
                "DENY_REFERENCE_TITLE_4M2",
                "DENY_TRACKING_CONTENT_4M2",
            ):
                self.assertNotIn(denied, indexed)
            edges = workspace.connection.execute(
                "SELECT target_document_id,destination,anchor,kind FROM links "
                "WHERE source_document_id='vault:Efforts/On/AP08.md'"
            ).fetchall()
            self.assertIn(
                ("vault:Efforts/On/Allowed.md", "Efforts/On/Allowed.md", "Public", "link"),
                [tuple(row) for row in edges],
            )
            self.assertFalse(
                any(
                    row[0] == "vault:Efforts/On/Anchor.md" or row[2] == "Tracking"
                    for row in edges
                )
            )
            omitted = workspace.connection.execute(
                "SELECT count(*) FROM coverage WHERE scope='vault-omitted'"
            ).fetchone()[0]
            self.assertGreater(omitted, 0)
            partial = workspace.connection.execute(
                "SELECT count(*) FROM coverage WHERE scope='vault-unit' "
                "AND key LIKE 'Efforts/On/AP08.md#%' AND details_json LIKE '%\"projection_status\":\"partial\"%'"
            ).fetchone()[0]
            self.assertGreater(partial, 0)

    def test_image_is_catalogued_without_pixel_or_ocr_processing(self) -> None:
        workspace = self.workspace()
        image = workspace.vault / "Resource/Development/Synthetic/fixture.png"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"synthetic image bytes, not decoded")
        with workspace.lease() as lease:
            workspace.refresh(lease)
            document = workspace.connection.execute(
                "SELECT kind,title FROM documents WHERE path='Resource/Development/Synthetic/fixture.png'"
            ).fetchone()
            self.assertEqual(tuple(document), ("vault", "fixture"))
            coverage = workspace.connection.execute(
                "SELECT status,details_json FROM coverage WHERE scope='vault' AND key=?",
                ("Resource/Development/Synthetic/fixture.png",),
            ).fetchone()
            self.assertEqual(coverage["status"], "catalogued-only")
            self.assertIn('"ocr":false', coverage["details_json"])

    def test_native_identity_memberships_lineage_and_immutable_revision_snapshot(
        self,
    ) -> None:
        post = x_post("990000000000000001", "Original release source text")
        workspace = self.workspace()
        binding = self.set_x_binding(workspace, [post], ("crypto", "ai"))
        install_path = workspace.runtime / "install.json"
        install = json.loads(install_path.read_text(encoding="utf-8"))
        install["sources"] = binding
        install_path.write_text(
            json.dumps(install, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        state_path = workspace.runtime / "state/release.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["manifest_sha256"] = canonical_digest(install)
        state_path.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )

        preview = list(primary.iter_primary_sources(binding, observed_at=OBSERVED))
        native = next(row for row in preview if row["kind"] == "observation")
        ref = native["source_ref"]
        ref_yaml = json.dumps([ref], ensure_ascii=False, separators=(",", ":"))
        workspace.note(
            "Resource/AI/Synthetic/2026-10-18_fixture-capture.md",
            "---\ntype: capture\ntitle: Fixture capture\ndate: 2026-10-18\naliases: []\ntags: [synthetic]\n"
            "source: https://example.invalid/source\norigin: x/fixture\nkind: note\nimportance: normal\n"
            "tickers: []\nlinks: []\ntopics: []\nsource_refs: " + ref_yaml + "\n---\n"
            "# Fixture capture\n\n## Summary\nA capture bound to an original post.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            document_id = "x/990000000000000001"
            rewrites = workspace.watch_cache_updates()
            workspace.refresh(lease, "2026-10-18T13:00:00Z")
            self.assertEqual(rewrites, [])
            self.assertEqual(
                workspace.connection.execute(
                    "SELECT count(*) FROM documents WHERE document_id=?", (document_id,)
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                {
                    row[0]
                    for row in workspace.connection.execute(
                        "SELECT topic FROM memberships WHERE document_id=?",
                        (document_id,),
                    )
                },
                {"crypto", "ai"},
            )
            self.assertEqual(
                workspace.connection.execute(
                    "SELECT source_document_id FROM lineage WHERE document_id='vault:Resource/AI/Synthetic/2026-10-18_fixture-capture.md'"
                ).fetchone()[0],
                document_id,
            )
            snapshot = index.source_snapshot(
                workspace.connection,
                lease=lease,
                refs=[ref],
                context={"purpose": "fixture"},
                core=core,
            )
            self.assertEqual(
                set(snapshot), {"input_digest", "source_refs", "context", "consumed"}
            )
            self.assertEqual(
                snapshot["consumed"], {document_id: native["normalized_sha256"]}
            )
            repeated = index.source_snapshot(
                workspace.connection,
                lease=lease,
                refs=[ref],
                context={"purpose": "fixture"},
                core=core,
            )
            self.assertEqual(repeated, snapshot)
            capture_ref_json = workspace.connection.execute(
                "SELECT source_ref_json FROM chunks "
                "WHERE document_id='vault:Resource/AI/Synthetic/2026-10-18_fixture-capture.md' "
                "AND source_ref_json IS NOT NULL ORDER BY id LIMIT 1"
            ).fetchone()[0]
            capture_ref = json.loads(capture_ref_json)
            capture_snapshot = index.source_snapshot(
                workspace.connection,
                lease=lease,
                refs=[capture_ref],
                context={"purpose": "capture-root-fixture"},
                core=core,
            )
            self.assertEqual(
                capture_snapshot["source_refs"], [capture_ref]
            )
            self.assertEqual(
                {
                    item["document_id"]
                    for item in capture_snapshot["context"]["source_closure"]
                },
                {capture_ref["document_id"], document_id},
            )
            self.assertEqual(
                capture_snapshot["consumed"], {document_id: native["normalized_sha256"]}
            )
            capture_compiled = {
                "compiled_from": [capture_ref],
                "input_digest": capture_snapshot["input_digest"],
                "date_compiled": "2026-10-18",
            }
            self.assertEqual(
                index.compilation_state(workspace.connection, capture_compiled, core),
                ("fresh", "compiled-inputs-current"),
            )
            self.assertNotIn(
                "purpose",
                " ".join(
                    row[0]
                    for row in workspace.connection.execute(
                        "SELECT metadata_json FROM documents"
                    )
                ),
            )

            metadata_post = x_post("990000000000000001", "Original release source text")
            metadata_post["author_id"] = "9002"
            for topic in ("crypto", "ai"):
                (Path(binding["x"][topic]) / "r001.json").write_text(
                    json.dumps(x_response([metadata_post])), encoding="utf-8"
                )
            workspace.refresh(lease)
            current_hash = workspace.connection.execute(
                "SELECT current_native_sha256 FROM documents WHERE document_id=?",
                (document_id,),
            ).fetchone()[0]
            self.assertNotEqual(current_hash, native["normalized_sha256"])
            self.assertEqual(
                index.compilation_state(workspace.connection, capture_compiled, core),
                ("stale", "source-metadata-changed"),
            )
            metadata_snapshot = index.source_snapshot(
                workspace.connection,
                lease=lease,
                refs=[ref],
                context={"purpose": "fixture"},
                core=core,
            )
            self.assertEqual(metadata_snapshot["consumed"], {document_id: current_hash})
            self.assertNotEqual(
                metadata_snapshot["input_digest"], snapshot["input_digest"]
            )

            crypto_file = Path(binding["x"]["crypto"]) / "r001.json"
            crypto_file.write_text(
                json.dumps(
                    x_response(
                        [x_post("990000000000000001", "Changed later source text")]
                    )
                ),
                encoding="utf-8",
            )
            ai_file = Path(binding["x"]["ai"]) / "r001.json"
            ai_file.write_text(
                json.dumps(
                    x_response(
                        [x_post("990000000000000001", "Changed later source text")]
                    )
                ),
                encoding="utf-8",
            )
            workspace.refresh(lease)
            resolved = index.resolve_snapshot(
                workspace.connection,
                vault=str(workspace.vault.resolve()),
                snapshot_id=snapshot["input_digest"],
                core=core,
            )
            self.assertEqual(resolved["results"][0]["resolution"], "resolved")
            self.assertEqual(
                resolved["results"][0]["text"], "Original release source text"
            )
            resolved_capture = index.resolve_snapshot(
                workspace.connection,
                vault=str(workspace.vault.resolve()),
                snapshot_id=capture_snapshot["input_digest"],
                core=core,
            )
            self.assertEqual(
                [row["resolution"] for row in resolved_capture["results"]],
                ["resolved", "resolved"],
            )
            self.assertNotEqual(
                workspace.connection.execute(
                    "SELECT current_native_sha256 FROM documents WHERE document_id=?",
                    (document_id,),
                ).fetchone()[0],
                native["normalized_sha256"],
            )
            # a reference written before the post was edited still snapshots: it resolves to a stored revision
            # carrying the section it names, not to the current revision
            edited_hash = workspace.connection.execute(
                "SELECT current_native_sha256 FROM documents WHERE document_id=?",
                (document_id,),
            ).fetchone()[0]
            late_snapshot = index.source_snapshot(
                workspace.connection,
                lease=lease,
                refs=[ref],
                context={"purpose": "after-edit"},
                core=core,
            )
            self.assertNotEqual(late_snapshot["consumed"][document_id], edited_hash)
            late_resolved = index.resolve_snapshot(
                workspace.connection,
                vault=str(workspace.vault.resolve()),
                snapshot_id=late_snapshot["input_digest"],
                core=core,
            )
            self.assertEqual(
                late_resolved["results"][0]["text"], "Original release source text"
            )

        install["sources"] = {"telegram": None, "x": {"crypto": None, "ai": None}}
        install_path.write_text(
            json.dumps(install, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        state["manifest_sha256"] = canonical_digest(install)
        state_path.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            self.assertEqual(
                workspace.connection.execute(
                    "SELECT count(*) FROM documents WHERE document_id=?", (document_id,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                workspace.connection.execute(
                    "SELECT count(*) FROM native_revisions WHERE document_id=?",
                    (document_id,),
                ).fetchone()[0],
                3,
            )
            with self.assertRaises(index.IndexFailure):
                index.source_snapshot(
                    workspace.connection, lease=lease, refs=[ref], context={}, core=core
                )
        historical = index.resolve_snapshot(
            workspace.connection,
            vault=str(workspace.vault.resolve()),
            snapshot_id=snapshot["input_digest"],
            core=core,
        )
        self.assertEqual(
            historical["results"][0]["text"], "Original release source text"
        )

    def test_native_conflict_rolls_back_the_entire_refresh(self) -> None:
        workspace = self.workspace()
        root = workspace.base / "native/x/crypto"
        root.mkdir(parents=True)
        (root / "r001.json").write_text(
            json.dumps(x_response([x_post("7001", "Original text")])), encoding="utf-8"
        )
        binding = {"telegram": None, "x": {"crypto": str(root.resolve()), "ai": None}}
        install_path = workspace.runtime / "install.json"
        install = json.loads(install_path.read_text(encoding="utf-8"))
        install["sources"] = binding
        install_path.write_text(
            json.dumps(install, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        state_path = workspace.runtime / "state/release.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["manifest_sha256"] = canonical_digest(install)
        state_path.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        workspace.note(
            "Area/Stable.md",
            "---\ntype: area\ntitle: Stable\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Stable\n\n## Fact\nKeep prior index on failure.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            prior = workspace.connection.execute(
                "SELECT document_id,path,file_sha256 FROM documents ORDER BY document_id"
            ).fetchall()
            (root / "r002.json").write_text(
                json.dumps(x_response([x_post("7001", "Different conflicting text")])),
                encoding="utf-8",
            )
            with self.assertRaises(index.IndexFailure) as failed:
                workspace.refresh(lease)
            self.assertIn(
                failed.exception.code,
                {"native_bound_source_failed", "native_observation_conflict"},
            )
            current = workspace.connection.execute(
                "SELECT document_id,path,file_sha256 FROM documents ORDER BY document_id"
            ).fetchall()
            self.assertEqual(
                [tuple(row) for row in current], [tuple(row) for row in prior]
            )
            self.assertFalse(workspace.connection.in_transaction)

    def test_policy_source_fingerprint_change_reindexes_without_losing_archive_rows(
        self,
    ) -> None:
        workspace = self.workspace()
        workspace.note(
            "Area/Policy.md",
            "---\ntype: area\ntitle: Policy\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Policy\n\n## Fact\nA stable policy fixture.\n",
        )
        fingerprint_file = workspace.base / "policy-revision.py"
        fingerprint_file.write_text("first policy fingerprint", encoding="utf-8")
        with workspace.lease() as lease:
            with mock.patch.object(core, "__file__", str(fingerprint_file)):
                first = workspace.refresh(lease)
                first_id = workspace.connection.execute(
                    "SELECT id FROM chunks"
                ).fetchone()[0]
                fingerprint_file.write_text(
                    "second policy fingerprint", encoding="utf-8"
                )
                second = workspace.refresh(lease)
                second_id = workspace.connection.execute(
                    "SELECT id FROM chunks"
                ).fetchone()[0]
            self.assertNotEqual(first["policy_sha256"], second["policy_sha256"])
            self.assertEqual(first_id, second_id)

    def test_obsolete_body_only_fts_schema_never_publishes_cached_success(self) -> None:
        workspace = self.workspace()
        workspace.note(
            "Project/Stable.md",
            "---\ntype: project\ntitle: Stable\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Stable\nStable evidence.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            workspace.connection.execute("DROP TABLE chunks_fts")
            workspace.connection.execute(
                "CREATE VIRTUAL TABLE chunks_fts USING fts5(text,content='chunks',content_rowid='id',tokenize='trigram')"
            )
            workspace.connection.commit()
            with self.assertRaises(index.IndexFailure) as rejected:
                workspace.refresh(lease)
        self.assertEqual(rejected.exception.code, "index_schema_invalid")
        self.assertFalse(workspace.connection.in_transaction)

    def test_schema_contains_only_the_single_index_contract(self) -> None:
        workspace = self.workspace()
        workspace.note(
            "Project/Schema.md",
            "---\ntype: project\ntitle: Schema\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Schema\n\n## Fact\nA schema fixture.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
        tables = {
            row[0]
            for row in workspace.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        required = {
            "documents",
            "chunks",
            "aliases",
            "urls",
            "links",
            "memberships",
            "lineage",
            "native_revisions",
            "source_snapshots",
            "coverage",
            "metadata",
            "chunks_fts",
        }
        self.assertTrue(required <= tables)
        self.assertFalse({"docs", "uidmap", "files", "tg_state"} & tables)
        self.assertEqual(
            workspace.connection.execute(
                "SELECT value FROM metadata WHERE key='schema'"
            ).fetchone()[0],
            index.INDEX_SCHEMA,
        )
        self.assertEqual(
            tuple(
                row[1]
                for row in workspace.connection.execute("PRAGMA table_info(links)")
            ),
            (
                "id",
                "source_document_id",
                "source_locator_json",
                "target_document_id",
                "destination",
                "anchor",
                "kind",
            ),
        )
        foreign_keys = workspace.connection.execute(
            "PRAGMA foreign_key_list(links)"
        ).fetchall()
        self.assertTrue(
            any(
                row[2] == "documents"
                and row[3] == "source_document_id"
                and row[6].upper() == "CASCADE"
                for row in foreign_keys
            )
        )
        workspace.connection.execute(
            "INSERT INTO links(source_document_id,source_locator_json,target_document_id,destination,anchor,kind) "
            "VALUES('vault:Project/Schema.md','{}',NULL,'https://example.invalid/edge',NULL,'link')"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            workspace.connection.execute(
                "INSERT INTO links(source_document_id,source_locator_json,target_document_id,destination,anchor,kind) "
                "VALUES('vault:Project/Schema.md','{}',NULL,'https://example.invalid/edge',NULL,'link')"
            )
        workspace.connection.execute(
            "DELETE FROM documents WHERE document_id='vault:Project/Schema.md'"
        )
        self.assertEqual(
            workspace.connection.execute("SELECT count(*) FROM links").fetchone()[0], 0
        )

    def test_connection_must_belong_to_the_authenticated_install(self) -> None:
        first, second = self.workspace(), self.workspace()
        for workspace, name in ((first, "First"), (second, "Second")):
            workspace.note(
                f"Project/{name}.md",
                f"---\ntype: project\ntitle: {name}\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# {name}\nAuthored evidence.\n",
            )
        with second.lease() as lease:
            second.refresh(lease)
        before = [
            tuple(row)
            for row in second.connection.execute(
                "SELECT document_id,text FROM chunks ORDER BY id"
            )
        ]
        with first.lease() as lease:
            with self.assertRaises(index.IndexFailure) as rejected:
                index.refresh(
                    second.connection,
                    lease=lease,
                    observed_at=OBSERVED,
                    core=core,
                    primary=primary,
                )
            source = first.vault / "Project/First.md"
            ref = core.make_source_ref(
                first.vault,
                "Project/First.md",
                core.sections("Project/First.md", source.read_text())[0]["locator"],
            )
            with self.assertRaises(index.IndexFailure) as snapshot_rejected:
                index.source_snapshot(
                    second.connection, lease=lease, refs=[ref], context={}, core=core
                )
        self.assertEqual(rejected.exception.code, "database_binding_mismatch")
        self.assertEqual(snapshot_rejected.exception.code, "database_binding_mismatch")
        self.assertEqual(
            before,
            [
                tuple(row)
                for row in second.connection.execute(
                    "SELECT document_id,text FROM chunks ORDER BY id"
                )
            ],
        )

    def test_target_anchor_change_reconciles_unchanged_source_chunks(self) -> None:
        workspace = self.workspace()
        prefix = "---\ntype: project\ntitle: Target\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Target\n\n"
        target = workspace.note(
            "Project/Target.md", prefix + "## Public\nTarget facts.\n"
        )
        workspace.note(
            "Project/Source.md",
            "---\ntype: project\ntitle: Source\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Source\nKept prose [[Project/Target.md#Public|PRIVATE_LATER]] end.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            self.assertIn(
                "PRIVATE_LATER",
                "".join(
                    row[0]
                    for row in workspace.connection.execute(
                        "SELECT text FROM chunks WHERE document_id='vault:Project/Source.md'"
                    )
                ),
            )
            target.write_text(
                prefix
                + "<!-- knowledge:sealed:start -->\n## Public\nTarget facts.\n<!-- knowledge:sealed:end -->\n",
                encoding="utf-8",
            )
            workspace.refresh(lease)
        body = "".join(
            row[0]
            for row in workspace.connection.execute(
                "SELECT text FROM chunks WHERE document_id='vault:Project/Source.md'"
            )
        )
        self.assertNotIn("PRIVATE_LATER", body)
        self.assertIn("Kept prose", body)
        self.assertEqual(
            workspace.connection.execute(
                "SELECT count(*) FROM links WHERE source_document_id='vault:Project/Source.md'"
            ).fetchone()[0],
            0,
        )

    def test_invalid_vault_policy_aborts_without_publishing_cached_success(
        self,
    ) -> None:
        for invalid in (
            '---\ntitle: "unclosed\n---\n# Invalid\n',
            "# Invalid\n<!-- knowledge:sealed:start -->\nPrivate region.\n",
        ):
            with self.subTest(kind="yaml" if invalid.startswith("---") else "seal"):
                workspace = self.workspace()
                path = workspace.note(
                    "Project/Policy.md",
                    "---\ntype: project\ntitle: Policy\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Policy\nVisible facts.\n",
                )
                with workspace.lease() as lease:
                    workspace.refresh(lease)
                    before = [
                        tuple(row)
                        for row in workspace.connection.execute(
                            "SELECT document_id,text FROM chunks ORDER BY id"
                        )
                    ]
                    path.write_text(invalid, encoding="utf-8")
                    with self.assertRaises(index.IndexFailure):
                        workspace.refresh(lease)
                self.assertEqual(
                    before,
                    [
                        tuple(row)
                        for row in workspace.connection.execute(
                            "SELECT document_id,text FROM chunks ORDER BY id"
                        )
                    ],
                )
                self.assertFalse(workspace.connection.in_transaction)

    def test_repeated_reference_keeps_prose_and_one_graph_relation(self) -> None:
        workspace = self.workspace()
        workspace.note(
            "Project/Allowed.md",
            "---\ntype: project\ntitle: Allowed\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Allowed\nEvidence.\n",
        )
        workspace.note(
            "Project/Source.md",
            "---\ntype: project\ntitle: Source\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Source\n[[Project/Allowed.md]] and [[Project/Allowed.md]].\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
        self.assertEqual(
            workspace.connection.execute(
                "SELECT count(*) FROM links WHERE source_document_id='vault:Project/Source.md'"
            ).fetchone()[0],
            1,
        )
        text = "".join(
            row[0]
            for row in workspace.connection.execute(
                "SELECT text FROM chunks WHERE document_id='vault:Project/Source.md'"
            )
        )
        self.assertEqual(text.count("[[Project/Allowed.md]]"), 2)

    def test_policy_fingerprint_tracks_the_index_implementation(self) -> None:
        workspace = self.workspace()
        source = workspace.base / "index-version.py"
        source.write_bytes(b"# first implementation\n")
        with mock.patch.object(index, "__file__", str(source)):
            before = index._policy_sha256(core, primary)
            source.write_bytes(b"# changed implementation\n")
            after = index._policy_sha256(core, primary)
        self.assertNotEqual(before, after)

    def test_metadata_references_use_the_canonical_projection_boundary(self) -> None:
        workspace = self.workspace()
        workspace.note(
            "Project/Allowed.md",
            "---\ntype: project\ntitle: Allowed\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Allowed\nEvidence.\n",
        )
        workspace.note(
            "Project/Control.md",
            "---\ntype: project\ntitle: Control\ndate: 2026-10-01\naliases: [literal]\ntags: []\nlinks: ['[[.gjc/private/DENY.md|CANARY_META]]', 'Project/Allowed.md']\nextra:\n  urls: ['file:///.gjc/CANARY_URI.md', 'https://example.invalid/public']\n---\n# Control\nUseful authored prose.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
        metadata = workspace.connection.execute(
            "SELECT metadata_json FROM documents WHERE document_id='vault:Project/Control.md'"
        ).fetchone()[0]
        self.assertNotIn("CANARY_", metadata)
        parsed = json.loads(metadata)
        self.assertEqual(parsed["links"], ["Project/Allowed.md"])
        self.assertEqual(parsed["extra"]["urls"], ["https://example.invalid/public"])
        self.assertEqual(parsed["aliases"], ["literal"])

    def test_partial_projection_cannot_become_compilation_snapshot_context(
        self,
    ) -> None:
        workspace = self.workspace()
        workspace.note(
            "Project/Source.md",
            "---\ntype: project\ntitle: Source\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Source\nKept [[.gjc/private.md|CANARY_SNAPSHOT]] prose.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            ref = json.loads(
                workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks WHERE document_id='vault:Project/Source.md'"
                ).fetchone()[0]
            )
            with self.assertRaises(index.IndexFailure) as blocked:
                index.source_snapshot(
                    workspace.connection, lease=lease, refs=[ref], context={}, core=core
                )
            self.assertNotIn("CANARY_", str(blocked.exception))
        self.assertEqual(
            workspace.connection.execute(
                "SELECT count(*) FROM source_snapshots"
            ).fetchone()[0],
            0,
        )

    def test_snapshot_views_are_projected_once_until_the_vault_changes(self) -> None:
        workspace = self.workspace()
        prefix = "---\ntype: project\ntitle: {0}\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# {0}\n"
        workspace.note("Project/First.md", prefix.format("First") + "Evidence one.\n")
        second = workspace.note("Project/Second.md", prefix.format("Second") + "Evidence two.\n")
        index._SNAPSHOT_VIEWS_CACHE.clear()
        self.addCleanup(index._SNAPSHOT_VIEWS_CACHE.clear)
        with workspace.lease() as lease:
            workspace.refresh(lease)
            refs = {
                name: json.loads(
                    workspace.connection.execute(
                        f"SELECT source_ref_json FROM chunks WHERE document_id='vault:Project/{name}.md'"
                    ).fetchone()[0]
                )
                for name in ("First", "Second")
            }
            original = index._prepare_vault
            with mock.patch.object(index, "_prepare_vault", side_effect=original) as prepare:
                first = index.source_snapshot(workspace.connection, lease=lease, refs=[refs["First"]], context={}, core=core)
                index.source_snapshot(workspace.connection, lease=lease, refs=[refs["Second"]], context={}, core=core)
                self.assertEqual(prepare.call_count, 1, "one projection serves every snapshot of an unchanged vault")
                second.write_text(prefix.format("Second") + "Evidence two, edited.\n", encoding="utf-8")
                again = index.source_snapshot(workspace.connection, lease=lease, refs=[refs["First"]], context={}, core=core)
                self.assertEqual(prepare.call_count, 2, "a vault change invalidates the cached projection")
            self.assertEqual(again, first)
            later = dict(refs["First"], observed_at="2026-10-26T04:00:00Z")
            self.assertNotEqual(later, refs["First"])
            reobserved = index.source_snapshot(workspace.connection, lease=lease, refs=[later], context={}, core=core)
            self.assertEqual(reobserved, first, "a later observation of unchanged inputs reuses the stored snapshot")

    def test_snapshot_resolution_enforces_current_target_policy_without_cached_chunks(
        self,
    ) -> None:
        workspace = self.workspace()
        prefix = "---\ntype: project\ntitle: Target\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Target\n\n"
        target = workspace.note("Project/Target.md", prefix + "## Public\nEvidence.\n")
        workspace.note(
            "Project/Source.md",
            "---\ntype: project\ntitle: Source\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Source\nKept [[Project/Target.md#Public|CANARY_LATER]] prose.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            ref = json.loads(
                workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks WHERE document_id='vault:Project/Source.md'"
                ).fetchone()[0]
            )
            snapshot = index.source_snapshot(
                workspace.connection, lease=lease, refs=[ref], context={}, core=core
            )
        target.write_text(
            prefix
            + "<!-- knowledge:sealed:start -->\n## Public\nEvidence.\n<!-- knowledge:sealed:end -->\n",
            encoding="utf-8",
        )
        with self.assertRaises(index.IndexFailure) as blocked:
            index.resolve_snapshot(
                workspace.connection,
                vault=str(workspace.vault.resolve()),
                snapshot_id=snapshot["input_digest"],
                core=core,
            )
        self.assertEqual(blocked.exception.code, "snapshot_policy_blocked")
        self.assertNotIn("CANARY_", str(blocked.exception))

    def test_missing_recorded_document_context_never_uses_current_reference_definitions(
        self,
    ) -> None:
        workspace = self.workspace()
        for name in ("First", "Second"):
            workspace.note(
                f"Project/{name}.md",
                f"---\ntype: project\ntitle: {name}\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# {name}\nEvidence.\n",
            )
        source = workspace.note(
            "Project/Source.md",
            "---\ntype: project\ntitle: Source\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Source\n\n## Fact\nA [public reference][ref].\n\n## References\n[ref]: Project/First.md\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            rows = workspace.connection.execute(
                "SELECT source_ref_json FROM chunks WHERE document_id='vault:Project/Source.md'"
            ).fetchall()
            ref = next(
                json.loads(row[0])
                for row in rows
                if json.loads(row[0])["locator"]["headings"] == ["Source", "Fact"]
            )
            snapshot = index.source_snapshot(
                workspace.connection, lease=lease, refs=[ref], context={}, core=core
            )
        source.write_text(
            source.read_text().replace(
                "[ref]: Project/First.md", "[ref]: Project/Second.md"
            ),
            encoding="utf-8",
        )
        self.assertEqual(
            core.resolve_source_ref(workspace.vault, ref)["resolution"], "resolved"
        )
        resolved = index.resolve_snapshot(
            workspace.connection,
            vault=str(workspace.vault.resolve()),
            snapshot_id=snapshot["input_digest"],
            core=core,
        )
        self.assertEqual(resolved["results"][0]["resolution"], "revision-unavailable")
        self.assertIsNone(resolved["results"][0]["text"])

    def test_same_recorded_source_slice_survives_unrelated_document_changes(
        self,
    ) -> None:
        workspace = self.workspace()
        source = workspace.note(
            "Project/Source.md",
            "---\ntype: project\ntitle: Source\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Source\n\n## Fact\nVersioned source lasts 37 minutes.\n\n## Other\nUnrelated old prose.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            refs = [
                json.loads(row[0])
                for row in workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks"
                )
            ]
            ref = next(
                item
                for item in refs
                if item["locator"]["headings"] == ["Source", "Fact"]
            )
            snapshot = index.source_snapshot(
                workspace.connection, lease=lease, refs=[ref], context={}, core=core
            )
        source.write_text(
            source.read_text().replace("Unrelated old prose.", "Unrelated new prose."),
            encoding="utf-8",
        )
        resolved = index.resolve_snapshot(
            workspace.connection,
            vault=str(workspace.vault.resolve()),
            snapshot_id=snapshot["input_digest"],
            core=core,
        )
        self.assertEqual(resolved["results"][0]["resolution"], "resolved")
        self.assertIn("37 minutes", resolved["results"][0]["text"])
        self.assertEqual(resolved["results"][0]["source_ref"], ref)
        self.assertNotEqual(
            hashlib.sha256(source.read_bytes()).hexdigest(), ref["file_sha256"]
        )

    def test_snapshot_creation_never_returns_corrupted_cached_context(self) -> None:
        workspace = self.workspace()
        workspace.note(
            "Project/Stable.md",
            "---\ntype: project\ntitle: Stable\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Stable\nEvidence.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            ref = json.loads(
                workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks"
                ).fetchone()[0]
            )
            snapshot = index.source_snapshot(
                workspace.connection, lease=lease, refs=[ref], context={}, core=core
            )
            corrupted = json.loads(json.dumps(snapshot))
            corrupted["context"]["provided"] = {"evidence": "CANARY_CACHED_CONTEXT"}
            workspace.connection.execute(
                "UPDATE source_snapshots SET payload_json=? WHERE input_digest=?",
                (json.dumps(corrupted), snapshot["input_digest"]),
            )
            workspace.connection.commit()
            with self.assertRaises(index.IndexFailure) as rejected:
                index.source_snapshot(
                    workspace.connection, lease=lease, refs=[ref], context={}, core=core
                )
        self.assertEqual(rejected.exception.code, "source_snapshot_corrupt")
        self.assertNotIn("CANARY_", str(rejected.exception))

    def test_snapshot_reader_rejects_invalid_transitive_closure(self) -> None:
        workspace = self.workspace()
        workspace.note(
            "Project/Stable.md",
            "---\ntype: project\ntitle: Stable\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Stable\nEvidence.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            ref = json.loads(
                workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks"
                ).fetchone()[0]
            )
            snapshot = index.source_snapshot(
                workspace.connection, lease=lease, refs=[ref], context={}, core=core
            )
        corrupted = json.loads(json.dumps(snapshot))
        corrupted["context"]["source_closure"] = ["not-a-source-ref"]
        corrupted_id = core.input_digest(
            corrupted["source_refs"], corrupted["context"]
        )
        corrupted["input_digest"] = corrupted_id
        workspace.connection.execute(
            "UPDATE source_snapshots SET input_digest=?,payload_json=? WHERE input_digest=?",
            (
                corrupted_id,
                json.dumps(corrupted, ensure_ascii=False, sort_keys=True),
                snapshot["input_digest"],
            ),
        )
        workspace.connection.commit()
        with self.assertRaises(index.IndexFailure) as rejected:
            index.read_source_snapshot(
                workspace.connection, snapshot_id=corrupted_id, core=core
            )
        self.assertEqual(rejected.exception.code, "source_snapshot_corrupt")

    def test_database_install_drift_revokes_the_existing_lease(self) -> None:
        workspace = self.workspace()
        with workspace.lease() as lease:
            workspace.refresh(lease)
            install_path = workspace.runtime / "install.json"
            install = json.loads(install_path.read_text())
            install["db"] = str(workspace.base / "other.db")
            install_path.write_text(json.dumps(install), encoding="utf-8")
            with self.assertRaises(index.IndexFailure) as rejected:
                workspace.refresh(lease)
        self.assertEqual(rejected.exception.code, "active_writer_lease_required")
        self.assertFalse(workspace.connection.in_transaction)

    def test_refresh_epoch_change_rolls_back_the_pending_projection(self) -> None:
        workspace = self.workspace()
        source = workspace.note(
            "Project/Stable.md",
            "---\ntype: project\ntitle: Stable\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Stable\nOld evidence.\n",
        )
        original = index._native_sources_stable

        def revoke_after_final_source_check(*args, **kwargs):
            result = original(*args, **kwargs)
            state_path = workspace.runtime / "state/release.json"
            state = json.loads(state_path.read_text())
            state["epoch"] = int(state["epoch"]) + 1
            state_path.write_text(json.dumps(state), encoding="utf-8")
            return result

        with workspace.lease() as lease:
            workspace.refresh(lease)
            before = [
                tuple(row)
                for row in workspace.connection.execute(
                    "SELECT id,text,source_ref_json FROM chunks ORDER BY id"
                )
            ]
            source.write_text(
                source.read_text().replace("Old evidence.", "New evidence."),
                encoding="utf-8",
            )
            with mock.patch.object(
                index,
                "_native_sources_stable",
                side_effect=revoke_after_final_source_check,
            ):
                with self.assertRaises(index.IndexFailure):
                    workspace.refresh(lease)
            after = [
                tuple(row)
                for row in workspace.connection.execute(
                    "SELECT id,text,source_ref_json FROM chunks ORDER BY id"
                )
            ]
        self.assertEqual(after, before)
        self.assertFalse(workspace.connection.in_transaction)

    def test_snapshot_epoch_change_rolls_back_the_pending_write(self) -> None:
        workspace = self.workspace()
        workspace.note(
            "Project/Stable.md",
            "---\ntype: project\ntitle: Stable\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Stable\nEvidence.\n",
        )
        original = index._resolve_for_snapshot
        changed = False

        def revoke_after_resolution(*args, **kwargs):
            nonlocal changed
            result = original(*args, **kwargs)
            if not changed:
                state_path = workspace.runtime / "state/release.json"
                state = json.loads(state_path.read_text())
                state["epoch"] = int(state["epoch"]) + 1
                state_path.write_text(json.dumps(state), encoding="utf-8")
                changed = True
            return result

        with workspace.lease() as lease:
            workspace.refresh(lease)
            ref = json.loads(
                workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks"
                ).fetchone()[0]
            )
            with mock.patch.object(
                index, "_resolve_for_snapshot", side_effect=revoke_after_resolution
            ):
                with self.assertRaises(index.IndexFailure):
                    index.source_snapshot(
                        workspace.connection,
                        lease=lease,
                        refs=[ref],
                        context={},
                        core=core,
                    )
        self.assertEqual(
            workspace.connection.execute(
                "SELECT count(*) FROM source_snapshots"
            ).fetchone()[0],
            0,
        )
        self.assertFalse(workspace.connection.in_transaction)


if __name__ == "__main__":
    unittest.main()
