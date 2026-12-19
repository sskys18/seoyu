"""Explicit, byte-preserving migration and attachment inventory contracts."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "vault_knowledge_migration_test",
    ROOT / "oci-gajaeway" / "knowledge" / "vault-pipeline" / "vault.py",
)
assert SPEC is not None and SPEC.loader is not None
vault = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = vault
SPEC.loader.exec_module(vault)


@contextmanager
def temporary_workspace():
    scratch = ROOT / "evidence" / "test-scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as temporary:
        workspace = Path(temporary)
        subprocess.run(["git", "-C", str(workspace), "init", "--quiet"], check=True)
        subprocess.run(
            ["git", "-C", str(workspace), "-c", "user.name=Knowledge fixture", "-c",
             "user.email=fixture@example.invalid", "-c", "core.hooksPath=/dev/null",
             "commit", "--quiet", "--allow-empty", "-m", "Fixture baseline"],
            check=True,
        )
        yield workspace


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def runtime_fixture(base: Path, phase: str) -> tuple[Path, Path, Path]:
    project_root = base / "project"
    source_root = project_root / "oci-gajaeway" / "knowledge"
    vault_root = base / "vault"
    runtime = project_root / "var" / "knowledge" / "runtime"
    for path in (source_root, vault_root, runtime / "state"):
        path.mkdir(parents=True, exist_ok=True)
    installed_source = source_root / "pinned-source.txt"
    installed_source.write_text("immutable migration fixture source\n", encoding="utf-8")
    install = {
        "schema": vault.SCHEMA,
        "release": "release-migration-test",
        "project_root": str(project_root.resolve()),
        "source_root": str(source_root.resolve()),
        "vault": str(vault_root.resolve()),
        "db": str((runtime / "data" / "index.db").resolve()),
        "python": sys.executable,
        "files": {"pinned-source.txt": sha(installed_source.read_bytes())},
        "sources": None,
    }
    state = {
        "schema": vault.SCHEMA,
        "release": "release-migration-test",
        "epoch": 9,
        "phase": phase,
        "manifest_sha256": vault.install_manifest_sha256(install),
    }
    (runtime / "install.json").write_text(json.dumps(install), encoding="utf-8")
    (runtime / "state" / "release.json").write_text(json.dumps(state), encoding="utf-8")
    return project_root, vault_root, runtime


class KnowledgeMigrationTests(unittest.TestCase):
    def test_inventory_accounts_for_ordinary_media_exclusions_and_date_basis(self) -> None:
        with temporary_workspace() as root:
            (root / "Career").mkdir()
            authored = (
                "---\ntype: area\ntitle: Career\ndate: 2026-10-18\naliases: []\ntags: [career]\n---\n"
                "# Career\nOrdinary work history.\n"
            )
            (root / "Career" / "Profile.md").write_text(authored, encoding="utf-8")
            (root / "resume.txt").write_text("Authored text resume\n", encoding="utf-8")
            (root / "scan.jpg").write_bytes(b"not-decoded-pixels")
            (root / "broken.pdf").write_bytes(b"not a PDF")
            (root / "broken.docx").write_bytes(b"not a DOCX")
            (root / "Efforts" / "On" / "records").mkdir(parents=True)
            (root / "Efforts" / "On" / "records" / "sealed.md").write_text("private record\n", encoding="utf-8")
            (root / ".gjc" / "evidence").mkdir(parents=True)
            (root / ".gjc" / "evidence" / "private.txt").write_text("runtime evidence\n", encoding="utf-8")

            report = vault.inventory(root)
            rows = {row["path"]: row for row in report["files"]}
            self.assertEqual(rows["Career/Profile.md"]["coverage"], "text-indexed")
            self.assertEqual(rows["Career/Profile.md"]["date_basis"], {"basis": "frontmatter.date", "value": "2026-10-18"})
            self.assertEqual(rows["resume.txt"]["coverage"], "text-indexed")
            self.assertEqual(rows["scan.jpg"]["coverage"], "catalogued-only")
            self.assertEqual(rows["scan.jpg"]["detail"]["ocr"], False)
            self.assertEqual(rows["broken.pdf"]["coverage"], "failed")
            self.assertEqual(rows["broken.docx"]["coverage"], "failed")
            self.assertFalse(rows["Efforts/On/records/sealed.md"]["eligibility"])
            self.assertIn(".gjc", rows)
            self.assertEqual(rows[".gjc"]["coverage"], "excluded")
            self.assertEqual(report["schema"], "knowledge/1")

    def test_docx_inventory_indexes_supported_paragraph_and_table_text(self) -> None:
        from docx import Document

        with temporary_workspace() as root:
            document = Document()
            document.add_paragraph("A supported authored paragraph.")
            table = document.add_table(rows=1, cols=2)
            table.rows[0].cells[0].text = "Left cell"
            table.rows[0].cells[1].text = "Right cell"
            document.save(root / "career.docx")

            row = next(item for item in vault.inventory(root)["files"] if item["path"] == "career.docx")
            self.assertEqual(row["coverage"], "text-indexed")
            self.assertEqual(row["detail"]["paragraphs"], 1)
            self.assertEqual(row["detail"]["tables"], 1)
            ref = vault.make_source_ref(root, "career.docx", {"kind": "docx-block", "index": 2})
            self.assertEqual(ref["parser"], "python-docx/1.2.0")
            resolved = vault.resolve_source_ref(root, ref)
            self.assertEqual(resolved["resolution"], "resolved")
            self.assertEqual(resolved["text"], "Left cell | Right cell")

    def test_topic_initialization_changes_only_semantic_metadata(self) -> None:
        with temporary_workspace() as temporary:
            root = temporary / "workspace" / "vault"
            root.mkdir(parents=True)
            (root / "Wiki").mkdir()
            original = (
                "---\n"
                "# authored header comment\n"
                "type: topic # explicit migration only\n"
                "title: 'Original title'\n"
                "date: 2024-03-05\n"
                "tags: [career]\n"
                "owner_field: {keep: true}\n"
                "---\n"
                "# Authored heading\n\n"
                "Preserve this prose and the comment marker <!-- untouched -->.\n"
            )
            path = root / "Wiki" / "Concept.md"
            path.write_text(original, encoding="utf-8")
            inventory = vault.inventory(root)
            inventory["release"] = "release-migration-test"
            manifest = vault.plan_migration(root, inventory)
            self.assertEqual(len(manifest["files"]), 1)
            item = manifest["files"][0]
            self.assertEqual(item["path"], "Wiki/Concept.md")
            self.assertEqual(item["regions"], ["metadata:semantic"])
            self.assertEqual(item["before_sha256"], sha(original.encode("utf-8")))
            self.assertEqual(item["after_sha256"], sha(item["content"].encode("utf-8")))
            metadata, body = vault.parse_note(item["content"])
            self.assertEqual(metadata["type"], "topic")
            self.assertEqual(metadata["title"], "Original title")
            self.assertEqual(metadata["owner_field"], {"keep": True})
            authored = original[original.index("---\n", 4) + 4:]
            # The whole authored body stays owner prose; empty compiler regions follow it.
            self.assertEqual(body, authored + vault.TOPIC_INIT_SUFFIX)
            self.assertEqual((metadata["compiled_from"], metadata["date_compiled"], metadata["mocs"], metadata["projects"]), ([], None, [], []))
            self.assertEqual(metadata["summary_hash"], vault.hash_bytes(b""))
            self.assertIn("# authored header comment\n", item["content"])
            self.assertIn("type: topic # explicit migration only\n", item["content"])
            self.assertIn("Preserve this prose", item["content"])

            project_root, _vault_root, runtime = runtime_fixture(root.parent, "blocked")
            self.assertEqual(project_root, root.parent / "project")
            with vault.write_lease(runtime, "migration", maintenance=True) as lease:
                receipt = vault.apply_manifest(
                    root,
                    manifest,
                    ".gjc/evidence/wiki-journal.json",
                    ".gjc/evidence/wiki-receipt.json",
                    lease,
                )
            self.assertEqual(receipt["write_state"], "applied")
            actual = path.read_text(encoding="utf-8")
            actual_meta, actual_body = vault.parse_note(actual)
            self.assertEqual(actual_meta["type"], "topic")
            self.assertEqual(actual_body, body)
            # a later legacy note keeps its basename provenance verbatim and is never given fabricated SourceRefs
            legacy = original.replace("tags: [career]\n", "tags: [career]\ncompiled_from:\n  - 260101_capture.md\n")
            (root / "Wiki" / "Legacy.md").write_text(legacy, encoding="utf-8")
            plan = vault.plan_migration(root, {**vault.inventory(root), "release": "release-migration-test"})
            item = next(f for f in plan["files"] if f["path"] == "Wiki/Legacy.md")
            meta, _ = vault.parse_note(item["content"])
            self.assertEqual((meta["legacy_compiled_from"], meta["compiled_from"]), (["260101_capture.md"], []))
            bad = item["content"].replace("legacy_compiled_from:\n- 260101_capture.md", "legacy_compiled_from:\n- other.md")
            with self.assertRaises(vault.KnowledgeError):
                vault._validate_migration("Wiki/Legacy.md", legacy, bad if bad != item["content"] else item["content"] + "x")

    def test_schema_normalization_adds_only_evidenced_fields_and_reports_review_conflicts(self) -> None:
        with temporary_workspace() as temporary:
            root = temporary / "workspace" / "vault"
            notes = {
                "Project/Alpha/Plan.md": "---\ntype: project\ndate: 2026-01-02\naliases:\n---\n# Alpha launch plan\nBody stays.\n",
                "Archive/Daily/260101.md": "---\ntype: daily\ntitle: Old day\ndate: 2026-01-01\naliases: []\ntags: []\n---\n# Old day\n",
                "Project/Untyped.md": "---\ntitle: Untyped\ndate: 2026-01-03\n---\nNo type.\n",
                "Notes/Bare.md": "No frontmatter at all.\n",
                ".claude/skills/tool/SKILL.md": "---\nname: tool\n---\nTooling.\n",
            }
            for relative, text in notes.items():
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                (root / relative).write_text(text, encoding="utf-8")
            inventory = vault.inventory(root)
            by_path = {entry["path"]: entry for entry in inventory["files"]}
            self.assertEqual(by_path[".claude/skills/tool/SKILL.md"]["coverage"], "excluded")
            inventory["release"] = "release-migration-test"
            manifest = vault.plan_migration(root, inventory)
            reasons = {(c["path"], c["reason"]) for c in manifest["conflicts"]}
            self.assertIn(("Project/Untyped.md", "semantic-type-needs-review"), reasons)
            self.assertIn(("Notes/Bare.md", "no-frontmatter-needs-review"), reasons)
            patched = {item["path"]: vault.parse_note(item["content"]) for item in manifest["files"]}
            meta, body = patched["Project/Alpha/Plan.md"]
            self.assertEqual((meta["title"], meta["aliases"], meta["tags"]), ("Alpha launch plan", [], []))
            self.assertEqual(body, "# Alpha launch plan\nBody stays.\n")
            meta, _ = patched["Archive/Daily/260101.md"]
            self.assertEqual(meta["daily_schema"], 3)
            self.assertEqual(meta["stats"], {"github": None, "slack": None, "sessions": None})
            reviewed = {**manifest, "files": [f for f in manifest["files"] if f["path"] in patched], "conflicts": []}
            reviewed["files"] = [f for f in reviewed["files"] if f["path"] not in {p for p, _ in reasons}]
            _project, _vault, runtime = runtime_fixture(root.parent, "blocked")
            with vault.write_lease(runtime, "migration", maintenance=True) as lease:
                receipt = vault.apply_manifest(root, reviewed, ".gjc/evidence/n-journal.json", ".gjc/evidence/n-receipt.json", lease)
            self.assertEqual(receipt["write_state"], "applied")
            self.assertEqual((root / "Notes/Bare.md").read_text(encoding="utf-8"), notes["Notes/Bare.md"])
            # invented values are refused: changing an existing title, or non-null Daily statistics
            text = (root / "Archive/Daily/260101.md").read_text(encoding="utf-8")
            for updates, message in (({"title": "Renamed"}, "preserve existing source titles"),
                                     ({"stats": {"github": 3, "slack": None, "sessions": None}}, "unapproved")):
                with self.subTest(updates=updates), self.assertRaises(vault.KnowledgeError):
                    vault._validate_migration("Archive/Daily/260101.md", text, vault.patch_frontmatter(text, updates))

    def test_wiki_type_does_not_change_without_explicit_migration_manifest(self) -> None:
        with temporary_workspace() as root:
            (root / "Wiki").mkdir()
            path = root / "Wiki" / "Old.md"
            original = "---\ntype: wiki\ntitle: Old\ndate: 2020-01-01\naliases: []\ntags: []\n---\n# Old\n"
            path.write_text(original, encoding="utf-8")
            eligible, reason = vault.eligibility("Wiki/Old.md", original)
            self.assertTrue(eligible, reason)
            self.assertEqual(vault.parse_note(original)[0]["type"], "wiki")
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_daily_migration_moves_or_deduplicates_only_matching_files_and_blocks_divergence(self) -> None:
        with temporary_workspace() as root:
            identical = "---\ntype: daily\ntitle: Day\ndate: 2026-04-18\naliases: []\ntags: []\n---\n# Day\nTODO\n"
            (root / "260418.md").write_text(identical, encoding="utf-8")
            canonical = root / "Calendar" / "Daily" / "26-04" / "260418.md"
            canonical.parent.mkdir(parents=True)
            canonical.write_text(identical, encoding="utf-8")
            next_day = identical.replace("2026-04-18", "2026-04-19").replace("Day", "Next day")
            (root / "260419.md").write_text(next_day, encoding="utf-8")
            report = vault.inventory(root)
            report["release"] = "release-migration-test"
            manifest = vault.plan_migration(root, report)
            removals = [item for item in manifest["files"] if item["operation"] == "remove"]
            moves = manifest["moves"]
            self.assertEqual([item["path"] for item in removals], ["260418.md"])
            self.assertEqual(removals[0]["regions"], ["migration:duplicate-daily:Calendar/Daily/26-04/260418.md"])
            self.assertFalse(removals[0]["reviewed"])
            self.assertEqual(moves, [{"from": "260419.md", "to": "Calendar/Daily/26-04/260419.md", "before_sha256": sha((root / "260419.md").read_bytes()), "reviewed": False}])

            canonical.write_text(identical.replace("TODO", "different authored TODO"), encoding="utf-8")
            divergent = vault.plan_migration(root, vault.inventory(root))
            self.assertIn(
                {"path": "260418.md", "target": "Calendar/Daily/26-04/260418.md", "reason": "daily-collision-divergent"},
                divergent["conflicts"],
            )
            self.assertFalse(any(item.get("path") == "260418.md" for item in divergent["files"]))

    def test_root_daily_recovery_requires_review_and_daily_runtime_denies_duplicates(self) -> None:
        with temporary_workspace() as base:
            project_root, root, runtime = runtime_fixture(base, "active")
            original = "---\ntype: daily\ntitle: Day\ndate: 2026-04-18\naliases: []\ntags: []\n---\n# Day\n"
            root_path = root / "260418.md"
            root_path.write_text(original, encoding="utf-8")
            with vault.write_lease(runtime, "daily") as lease:
                with self.assertRaisesRegex(vault.KnowledgeError, "root-level Daily note requires migration"):
                    vault._validated_manifest(
                        str(root),
                        {
                            "schema": vault.SCHEMA,
                            "release": lease.release,
                            "run_id": "daily-test",
                            "root": str(root.resolve()),
                            "baseline": vault._git_head(root),
                            "writer": "daily",
                            "files": [],
                            "moves": [],
                            "conflicts": [],
                        },
                        lease,
                    )
            self.assertTrue(root_path.exists())
            self.assertTrue((project_root / "var" / "knowledge" / "runtime" / "install.json").exists())

    def test_daily_tracking_bytes_are_never_part_of_general_migration_or_cleanup_scope(self) -> None:
        text = (
            "---\ntype: project\ntitle: Project\ndate: 2026-10-18\naliases: []\ntags: []\n---\n"
            "# Project\n\n## Goals\nAuthored goals.\n\n## Project Tracking\nSealed runner details.\n"
        )
        original = text
        migrated = vault.patch_frontmatter(text, {"type": "project"})
        self.assertEqual(migrated, original)
        rows = vault.sections("Efforts/On/Project/_index.md", text)
        self.assertNotIn("Sealed runner details.", "".join(row["text"] for row in rows))
        self.assertIn("Authored goals.", "".join(row["text"] for row in rows))


if __name__ == "__main__":
    unittest.main()
