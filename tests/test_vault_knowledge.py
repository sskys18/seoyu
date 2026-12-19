"""Substantive contract tests for the canonical knowledge/1 vault module."""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import importlib.util
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import traceback
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "vault_knowledge_contract_test",
    ROOT / "oci-gajaeway" / "knowledge" / "vault-pipeline" / "vault.py",
)
assert SPEC is not None and SPEC.loader is not None
vault = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = vault
SPEC.loader.exec_module(vault)


@contextmanager
def temporary_workspace():
    scratch = ROOT / "evidence" / "test-evidence" / "test-scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as temporary:
        workspace = Path(temporary)
        subprocess.run(["git", "-C", str(workspace), "init", "--quiet"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(workspace),
                "-c",
                "user.name=Knowledge fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "core.hooksPath=/dev/null",
                "commit",
                "--quiet",
                "--allow-empty",
                "-m",
                "Fixture baseline",
            ],
            check=True,
        )
        yield workspace


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def native_ref(document_id: str) -> dict:
    return {
        "document_id": document_id,
        "path": None,
        "locator": {"kind": "native"},
        "file_sha256": None,
        "section_sha256": sha(b"Evidence.\n"),
        "parser": None,
        "urls": [f"https://example.invalid/{document_id}"],
        "published_at": "2026-10-18T00:00:00Z",
        "observed_at": "2026-10-18T01:00:00Z",
    }


def daily_note(date_value: dt.date, body: str) -> str:
    return (
        "---\n"
        "type: daily\n"
        f'title: "{date_value.isoformat()}"\n'
        f"date: {date_value.isoformat()}\n"
        "aliases: []\n"
        "tags: []\n"
        "daily_schema: 3\n"
        "stats: {}\n"
        "stat_coverage: {}\n"
        "---\n" + body + "".join(
            f"<!-- daily:{name}:start -->\n## {name.title()}\n<!-- daily:{name}:end -->\n"
            for name in ("focus", "efforts", "atlas", "operations", "next")
        )
    )


def runtime_fixture(
    base: Path, phase: str = "active", layout: str = "mac"
) -> tuple[Path, Path, Path, Path]:
    project_root = base / "project"
    if layout == "mac":
        source_root = project_root / "oci-gajaeway" / "knowledge"
        runtime = project_root / "var" / "knowledge" / "runtime"
    elif layout == "oci":
        source_root = project_root / ".knowledge" / "code"
        runtime = project_root / ".knowledge"
    else:
        raise ValueError(f"unknown fixture layout: {layout}")
    vault_root = base / "vault"
    for path in (source_root, vault_root, runtime / "state"):
        path.mkdir(parents=True, exist_ok=True)
    installed_source = source_root / "pinned-source.txt"
    installed_source.write_text("immutable fixture source\n", encoding="utf-8")
    install = {
        "schema": vault.SCHEMA,
        "release": "release-test",
        "project_root": str(project_root.resolve()),
        "source_root": str(source_root.resolve()),
        "vault": str(vault_root.resolve()),
        "db": str((runtime / "data" / "index.db").resolve()),
        "python": sys.executable,
        "files": {"pinned-source.txt": sha(installed_source.read_bytes())},
        "sources": None,
    }
    release = {
        "schema": vault.SCHEMA,
        "release": "release-test",
        "epoch": 7,
        "phase": phase,
        "manifest_sha256": vault.install_manifest_sha256(install),
    }
    (runtime / "install.json").write_text(json.dumps(install), encoding="utf-8")
    (runtime / "state" / "release.json").write_text(
        json.dumps(release), encoding="utf-8"
    )
    return project_root, source_root, vault_root, runtime


def manifest_for(
    root: Path,
    lease: object,
    writer: str,
    entries: list[dict],
    moves: list[dict] | None = None,
) -> dict:
    return {
        "schema": vault.SCHEMA,
        "release": lease.release,
        "run_id": f"test-{writer}",
        "root": str(root.resolve()),
        "baseline": vault._git_head(root),
        "writer": writer,
        "files": entries,
        "moves": moves or [],
        "conflicts": [],
    }


def create_entry(path: str, content: str, regions: list[str]) -> dict:
    return {
        "path": path,
        "operation": "create",
        "regions": regions,
        "before_sha256": None,
        "after_sha256": sha(content.encode("utf-8")),
        "protected_sha256": None,
        "content": content,
    }


def patch_entry(
    path: str, before: str, after: str, writer: str, regions: list[str]
) -> dict:
    return {
        "path": path,
        "operation": "patch",
        "regions": regions,
        "before_sha256": sha(before.encode("utf-8")),
        "after_sha256": sha(after.encode("utf-8")),
        "protected_sha256": vault.protected_digest(path, before, writer),
        "content": after,
    }


class KnowledgePolicyTests(unittest.TestCase):
    def test_cleanup_appends_existing_wiki_topics_to_captures_only(self) -> None:
        with temporary_workspace() as root:
            (root / "Atlas/Notes/Crypto").mkdir(parents=True)
            (root / "Atlas/Notes/Crypto/Hyperliquid.md").write_text("---\ntype: topic\n---\n# Hyperliquid\n", encoding="utf-8")
            (root / "Atlas/Notes/Crypto/DeFi.md").write_text("---\ntype: topic\n---\n# DeFi\n", encoding="utf-8")
            path = "Resource/Crypto/26-10/261030_x.md"
            before = "---\ntype: capture\ntitle: X\ntopics: []\ntags: [crypto]\n---\n# X\nBody.\n"
            add = lambda topics: vault.patch_frontmatter(before, {"topics": topics})
            ok = add(["Atlas/Notes/Crypto/Hyperliquid.md"])
            self.assertEqual(vault._validate_patch(path, "cleanup", before, ok, "patch", root), ["metadata:topics"])
            self.assertTrue(vault._protected_bytes_match(path, before, ok, "cleanup"))
            rejected = {
                "missing topic": (path, before, add(["Atlas/Notes/Crypto/Nope.md"])),
                "not a Wiki topic": (path, before, add(["MOC/크립토.md"])),
                "more than three": (path, before, add(["Atlas/Notes/Crypto/Hyperliquid.md", "Atlas/Notes/Crypto/DeFi.md", "Atlas/Notes/Crypto/DeFi.md"])),
                "body edit": (path, before, ok.replace("Body.", "Changed.")),
                "tags and topics together": (path, before, vault.patch_frontmatter(before, {"topics": ["Atlas/Notes/Crypto/DeFi.md"], "tags": ["ai"]})),
                "not a capture": ("Wiki/Crypto/Other.md", before.replace("type: capture", "type: topic"),
                                  vault.patch_frontmatter(before.replace("type: capture", "type: topic"), {"topics": ["Atlas/Notes/Crypto/DeFi.md"]})),
            }
            for name, (rel, old, new) in rejected.items():
                with self.subTest(name), self.assertRaises(vault.KnowledgeError):
                    vault._validate_patch(rel, "cleanup", old, new, "patch", root)
            existing = add(["Atlas/Notes/Crypto/Hyperliquid.md"])
            with self.subTest("existing topics cannot be removed"), self.assertRaises(vault.KnowledgeError):
                vault._validate_patch(path, "cleanup", existing, vault.patch_frontmatter(existing, {"topics": ["Atlas/Notes/Crypto/DeFi.md"]}), "patch", root)

    def test_home_is_explicit_index_and_ordinary_career_work_lints(self) -> None:
        with temporary_workspace() as root:
            (root / "Atlas/Maps").mkdir(parents=True)
            (root / "Atlas/Maps/Home.md").write_text(
                "---\ntype: index\ntitle: Home\ndate: 2026-10-18\naliases: []\ntags: []\n---\n# Home\n",
                encoding="utf-8",
            )
            (root / "Career.md").write_text(
                "---\ntype: area\ntitle: Career\ndate: 2026-10-18\naliases: []\ntags: [career]\n---\n# Career\nAuthored career notes remain eligible.\n",
                encoding="utf-8",
            )
            output = __import__("io").StringIO()
            with contextlib.redirect_stdout(output):
                result = vault.lint(root)
            self.assertEqual(result, 0, output.getvalue())
            self.assertTrue(vault.eligibility("Career.md")[0])
            self.assertTrue(vault.eligibility("Atlas/Maps/Home.md")[0])

    def test_lint_reports_safe_codes_without_echoing_rejected_metadata_values(
        self,
    ) -> None:
        with temporary_workspace() as root:
            (root / "Leak.md").write_text(
                "---\ntype: api_key=PRIVATE_CANARY_123456\ntitle: Leak\n"
                "date: 2026-10-18\naliases: []\ntags: []\n---\n# Leak\n",
                encoding="utf-8",
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = vault.lint(root)
            self.assertEqual(result, 1)
            self.assertIn("type:invalid", output.getvalue())
            self.assertNotIn("PRIVATE_CANARY_123456", output.getvalue())

    def test_attachment_admission_checks_path_kind_and_every_unit(self) -> None:
        from docx import Document

        with temporary_workspace() as root:
            (root / "Resource").mkdir()
            (root / "Resource/clean.txt").write_text("Funding rate notes\n", encoding="utf-8")
            (root / "Resource/leak.txt").write_text('api_key: "PRIVATE_CANARY_123456"\n', encoding="utf-8")
            (root / "Resource/latin1.txt").write_bytes("caf\xe9".encode("latin-1"))
            (root / "Resource/data.csv").write_text("a,b\n", encoding="utf-8")
            (root / "Resource/chart.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            for name, lines in (("clean.docx", ["Plan", "Second paragraph"]), ("leak.docx", ["Plan", 'api_key: "PRIVATE_CANARY_123456"'])):
                document = Document()
                for line in lines:
                    document.add_paragraph(line)
                document.save(str(root / "Resource" / name))
            (root / "Resource/broken.docx").write_bytes(b"not a zip")
            (root / "Efforts/On/Work/records").mkdir(parents=True)
            (root / "Efforts/On/Work/records/clean.txt").write_text("sealed record\n", encoding="utf-8")
            outside = root.parent / f"{root.name}-outside.txt"
            outside.write_text("outside\n", encoding="utf-8")
            self.addCleanup(outside.unlink)
            (root / "Resource/link.txt").symlink_to(outside)
            expected = {
                "Resource/clean.txt": (True, "admitted"),
                "Resource/clean.docx": (True, "admitted"),
                "Resource/leak.txt": (False, "sensitive-content"),
                "Resource/leak.docx": (False, "sensitive-content"),
                "Resource/latin1.txt": (False, "attachment-extraction-failed"),
                "Resource/broken.docx": (False, "attachment-extraction-failed"),
                "Resource/data.csv": (False, "unsupported-media"),
                "Resource/chart.png": (False, "attachment-kind-unsupported"),
                "Resource/missing.txt": (False, "attachment-missing"),
                "Resource/link.txt": (False, "attachment-unreadable"),
            }
            for relative, outcome in expected.items():
                self.assertEqual(vault.attachment_admission(root, relative), outcome, relative)
            allowed, reason = vault.attachment_admission(root, "Efforts/On/Work/records/clean.txt")
            self.assertFalse(allowed)
            self.assertNotEqual(reason, "admitted")

    def test_attachment_admission_inspects_every_published_part(self) -> None:
        import zipfile

        from docx import Document
        from pypdf import PdfWriter
        from pypdf.generic import ArrayObject, DictionaryObject, NameObject

        secret = 'api_key: "PRIVATE_CANARY_123456"'
        with temporary_workspace() as root:
            folder = root / "Resource"
            folder.mkdir()
            (folder / "sealed.txt").write_text(
                "intro\n<!-- knowledge:sealed:start -->\nprivate\n<!-- knowledge:sealed:end -->\n", encoding="utf-8"
            )
            header = Document()
            header.add_paragraph("clean body")
            header.sections[0].header.paragraphs[0].text = secret
            header.save(str(folder / "header.docx"))
            props = Document()
            props.add_paragraph("clean body")
            props.core_properties.comments = secret
            props.save(str(folder / "props.docx"))
            embedded = Document()
            embedded.add_paragraph("clean body")
            embedded.save(str(folder / "embedded.docx"))
            with zipfile.ZipFile(folder / "embedded.docx", "a") as package:
                package.writestr("word/embeddings/oleObject1.bin", b"opaque")

            def pdf(name, *, metadata=None, encrypt=False, annotate=False, pages=1):
                writer = PdfWriter()
                for _ in range(pages):
                    writer.add_blank_page(100, 100)
                if metadata:
                    writer.add_metadata(metadata)
                if annotate:
                    writer.pages[0][NameObject("/Annots")] = ArrayObject([DictionaryObject()])
                if encrypt:
                    writer.encrypt("owner-password")
                with open(folder / name, "wb") as stream:
                    writer.write(stream)

            split = Document()
            paragraph = split.add_paragraph()
            paragraph.add_run("api_")
            paragraph.add_run('key: "PRIVATE_CANARY_123456"')
            split.save(str(folder / "split.docx"))
            marker = Document()
            marker.add_paragraph("<!-- knowledge:sealed:start -->")
            marker.save(str(folder / "marker.docx"))
            for name, comment in (("comment.docx", '<!-- api_key: "PRIVATE_CANARY_123456" -->'), ("comment-marker.docx", "<!-- knowledge:sealed:start -->")):
                commented = Document()
                commented.add_paragraph("clean body")
                commented.save(str(folder / name))
                with zipfile.ZipFile(folder / name) as package:
                    members = {item.filename: package.read(item) for item in package.infolist()}
                members["word/document.xml"] = members["word/document.xml"].replace(b"<w:body>", b"<w:body>" + comment.encode(), 1)
                with zipfile.ZipFile(folder / name, "w") as package:
                    for member, data in members.items():
                        package.writestr(member, data)

            from pypdf.generic import DecodedStreamObject, NameObject as Name

            def text_pdf(name, page_texts, *, xmp=None):
                writer = PdfWriter()
                for value in page_texts:
                    page = writer.add_blank_page(300, 100)
                    font = DictionaryObject({Name("/Type"): Name("/Font"), Name("/Subtype"): Name("/Type1"), Name("/BaseFont"): Name("/Helvetica")})
                    page[Name("/Resources")] = DictionaryObject({Name("/Font"): DictionaryObject({Name("/F1"): writer._add_object(font)})})
                    stream = DecodedStreamObject()
                    stream.set_data(f"BT /F1 10 Tf 10 50 Td ({value}) Tj ET".encode("latin-1"))
                    page[Name("/Contents")] = writer._add_object(stream)
                if xmp is not None:
                    metadata = DecodedStreamObject()
                    metadata.set_data(xmp.encode("utf-8"))
                    metadata[Name("/Type")] = Name("/Metadata")
                    metadata[Name("/Subtype")] = Name("/XML")
                    writer._root_object[Name("/Metadata")] = writer._add_object(metadata)
                with open(folder / name, "wb") as stream_file:
                    writer.write(stream_file)

            text_pdf("later.pdf", ["clean first page", "api_key: PRIVATE_CANARY_123456"])
            text_pdf("pages.pdf", ["clean first page", "clean second page"])
            text_pdf(
                "xmp.pdf",
                ["clean"],
                xmp='<x:xmpmeta xmlns:x="adobe:ns:meta/"><d>api_key: "PRIVATE_CANARY_123456"</d></x:xmpmeta>',
            )
            pdf("clean.pdf", metadata={"/Title": "Clean"}, pages=2)
            pdf("meta.pdf", metadata={"/Subject": secret})
            pdf("locked.pdf", encrypt=True)
            pdf("annotated.pdf", annotate=True)
            expected = {
                "Resource/sealed.txt": (False, "attachment-policy-markers"),
                "Resource/header.docx": (False, "sensitive-content"),
                "Resource/props.docx": (False, "sensitive-content"),
                "Resource/embedded.docx": (False, "attachment-part-uninspectable"),
                "Resource/clean.pdf": (True, "admitted"),
                "Resource/meta.pdf": (False, "sensitive-content"),
                "Resource/locked.pdf": (False, "attachment-part-uninspectable"),
                "Resource/annotated.pdf": (False, "attachment-part-uninspectable"),
                "Resource/split.docx": (False, "sensitive-content"),
                "Resource/comment.docx": (False, "sensitive-content"),
                "Resource/comment-marker.docx": (False, "attachment-policy-markers"),
                "Resource/marker.docx": (False, "attachment-policy-markers"),
                "Resource/later.pdf": (False, "sensitive-content"),
                "Resource/pages.pdf": (True, "admitted"),
                "Resource/xmp.pdf": (False, "sensitive-content"),
            }
            for relative, outcome in expected.items():
                self.assertEqual(vault.attachment_admission(root, relative), outcome, relative)

    def test_lint_paths_check_only_the_named_notes(self) -> None:
        with temporary_workspace() as root:
            (root / "Good.md").write_text(
                "---\ntype: area\ntitle: Good\ndate: 2026-10-18\naliases: []\ntags: []\n---\n# Good\n",
                encoding="utf-8",
            )
            (root / "Bad.md").write_text(
                "---\ntype: area\ntitle: Bad\ndate: 2026-10-18\naliases: nope\ntags: []\n---\n# Bad\n",
                encoding="utf-8",
            )
            (root / "data.txt").write_text("not a note", encoding="utf-8")
            for paths, code, shown in (
                (["Good.md", "data.txt"], 0, "lint: 0 errors in 1 files"),
                (["Bad.md"], 1, "ERROR Bad.md: aliases:invalid-string-list"),
                (["Missing.md"], 1, "ERROR Missing.md: read:failed"),
            ):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    result = vault.lint(root, paths=paths)
                self.assertEqual(result, code, output.getvalue())
                self.assertIn(shown, output.getvalue())
            with self.assertRaises(vault.KnowledgeError):
                vault.lint(root, paths=["../outside.md"])
            outside = root.parent / f"{root.name}-outside"
            outside.mkdir()
            self.addCleanup(lambda: __import__("shutil").rmtree(outside))
            (outside / "Away.md").write_text((root / "Good.md").read_text(encoding="utf-8"), encoding="utf-8")
            (root / "Linked").symlink_to(outside, target_is_directory=True)
            (root / "Escape.md").symlink_to(outside / "Away.md")
            for linked in ("Linked/Away.md", "Escape.md"):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(vault.lint(root, paths=[linked]), 1)
                self.assertIn(f"ERROR {linked}: symlink:refused", output.getvalue())
            for argv in (["lint", str(root), "--warn", "Good.md"], ["lint", "--warn", str(root), "Good.md"], ["lint", str(root), "Good.md", "--warn"]):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(vault._main(argv), 0, (argv, output.getvalue()))
                self.assertIn("lint: 0 errors in 1 files", output.getvalue())
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(vault._main(["lint", str(root), "Bad.md"]), 1)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(vault.lint(root), 1)
            self.assertIn("Bad.md", output.getvalue())

    def test_denials_are_path_scoped_and_tracking_does_not_hide_project_note(
        self,
    ) -> None:
        self.assertFalse(vault.eligibility(".gjc/evidence/private.md")[0])
        self.assertFalse(vault.eligibility(".editor/plugins/state.md")[0])
        self.assertFalse(vault.eligibility("Efforts/On/Work/records/decision.md")[0])
        self.assertFalse(vault.eligibility("Calendar/Logs/2026-10-18.md")[0])
        self.assertFalse(vault.eligibility("Resource/secret-token.md")[0])
        # a Wiki topic about crypto tokens is knowledge; credential-like names stay denied everywhere
        self.assertTrue(vault.eligibility("Wiki/Crypto/AI_Tokens.md")[0])
        # [[AI_Tokens]] is tried as bare AI_Tokens and AI_Tokens.md candidates before name lookup
        self.assertTrue(vault.eligibility("AI_Tokens.md")[0])
        self.assertNotEqual(vault._path_denial("Resource/Crypto/AI_Tokens"), "sensitive-name")
        for denied in (
            "Wiki/Crypto/api_token.md",
            "Wiki/Crypto/api_tokens.md",
            "Wiki/Crypto/access_tokens.md",
            "Wiki/Crypto/session_tokens.md",
            "Wiki/Crypto/tokens.md",
            "Wiki/Crypto/Tokens/secret.md",
            "Resource/token.md",
            "Resource/AI_Tokens.json",
        ):
            self.assertFalse(vault.eligibility(denied)[0], denied)
        self.assertTrue(vault.eligibility("Project/Current Work.md")[0])

        text = (
            "---\ntype: project\ntitle: Work\ndate: 2026-10-18\naliases: []\ntags: [project/work]\n---\n"
            "# Work\n\n## Goals\nAuthored goal stays searchable.\n\n"
            "## Tracking\nsealed run payload\nsealed identifiers\n\n"
            "## Decisions\nAuthored decision stays searchable.\n"
        )
        rows = vault.sections("Efforts/On/Work/_index.md", text)
        joined = "\n".join(row["text"] for row in rows)
        self.assertIn("Authored goal stays searchable.", joined)
        self.assertIn("Authored decision stays searchable.", joined)
        self.assertNotIn("sealed run payload", joined)
        self.assertNotIn("sealed identifiers", joined)

    def test_frontmatter_patch_preserves_unrelated_yaml_comments_and_body_bytes(
        self,
    ) -> None:
        body = "\n# 제목\n\nAuthored prose with `code` and a wikilink.\n"
        source = (
            "---\n"
            "# owner note stays byte-identical\n"
            "type: wiki # semantic migration\n"
            "title: '원문 제목'\n"
            "date: 2025-02-03\n"
            "tags: [career, work] # tag comment\n"
            "custom: |\n"
            "  first line\n"
            "  second line\n"
            "---\n" + body
        )
        changed = vault.patch_frontmatter(source, {"type": "topic"})
        metadata, changed_body = vault.parse_note(changed)
        self.assertEqual(metadata["type"], "topic")
        self.assertEqual(changed_body, body)
        self.assertIn("# owner note stays byte-identical\n", changed)
        self.assertIn("type: topic # semantic migration\n", changed)
        self.assertIn("title: '원문 제목'\n", changed)
        self.assertIn("tags: [career, work] # tag comment\n", changed)
        self.assertIn("custom: |\n  first line\n  second line\n", changed)
        with self.assertRaises(vault.KnowledgeError):
            vault.patch_frontmatter(source, {"owner_only": "not authorized"})

        scalar_update = vault.patch_frontmatter(source, {"type": "topic"})
        self.assertNotIn("\n...\n", scalar_update)
        self.assertEqual(vault.parse_note(scalar_update)[0]["type"], "topic")
        self.assertIn("type: topic # semantic migration\n", scalar_update)
        self.assertEqual(
            vault.patch_frontmatter(scalar_update, {"type": "topic"}), scalar_update
        )

    def test_block_list_value_is_replaced_after_its_key(self) -> None:
        source = (
            "---\ntype: project\nrepos_active:\n- Notes (37/37)\n- old (1/1)\n"
            "sessions_30d: 3\n---\n# Hub\n"
        )
        changed = vault.patch_frontmatter(
            source, {"repos_active": ["Notes (40/40)", "Vault (2/2)"], "sessions_30d": 4}
        )
        metadata, body = vault.parse_note(changed)
        self.assertEqual(metadata["repos_active"], ["Notes (40/40)", "Vault (2/2)"])
        self.assertEqual(metadata["sessions_30d"], 4)
        self.assertEqual(body, "# Hub\n")
        self.assertIn("repos_active: [Notes (40/40), Vault (2/2)]\nsessions_30d: 4\n", changed)
        self.assertEqual(
            vault._validate_patch("Efforts/On/Hub/_index.md", "daily-project", source, changed, "patch"),
            ["daily:project-metadata:repos_active", "daily:project-metadata:sessions_30d"],
        )

    def test_missing_daily_fields_preserve_existing_yaml_and_todo_bytes(self) -> None:
        source = (
            "---\ntype: daily\ntitle: '261018'\ndate: 2026-10-18\n"
            "aliases: []\ntags: []\ndaily_schema: 2\n# owner comment\n---\n"
            "# Daily\n\n## TODO\n- [ ] Keep authored checkbox\n"
        )
        stats = {"github": None, "slack": None, "sessions": None}
        changed = vault.patch_frontmatter(source, {"stats": stats, "stat_coverage": {}})
        metadata, body = vault.parse_note(changed)
        self.assertEqual(metadata["stats"], stats)
        self.assertEqual(metadata["stat_coverage"], {})
        self.assertEqual(body, vault.parse_note(source)[1])
        self.assertTrue(changed.startswith(source[: source.rfind("---\n")]))
        self.assertEqual(
            vault.patch_frontmatter(changed, {"stats": stats, "stat_coverage": {}}),
            changed,
        )

    def test_yaml_errors_never_echo_values_in_messages_or_tracebacks(self) -> None:
        canary = "KB_FAKE_DIAGNOSTIC_CANARY"
        malformed = f'credential: "{canary}\n'
        for parser, payload in (
            (vault.parse_note, "---\n" + malformed + "---\n# Note\n"),
            (vault._yaml_tree, malformed),
        ):
            with self.subTest(parser=parser.__name__):
                with self.assertRaises(vault.KnowledgeError) as caught:
                    parser(payload)
                self.assertNotIn(canary, str(caught.exception))
                self.assertNotIn(
                    canary, "".join(traceback.format_exception(caught.exception))
                )
                self.assertRegex(str(caught.exception), r"ScannerError.*line")

    def test_source_observation_is_nullable_without_accepting_invalid_values(
        self,
    ) -> None:
        reference = {
            "document_id": "x/990000000000000001",
            "path": None,
            "locator": {"kind": "native"},
            "file_sha256": None,
            "section_sha256": sha(b"synthetic primary bytes"),
            "parser": None,
            "urls": [],
            "published_at": None,
            "observed_at": None,
        }
        self.assertTrue(vault._valid_source_ref(reference))
        reference["observed_at"] = "2026-10-18T00:00:00Z"
        self.assertTrue(vault._valid_source_ref(reference))
        for invalid in (1, False, {}, "not-an-ISO-timestamp"):
            with self.subTest(observed_at=invalid):
                reference["observed_at"] = invalid
                self.assertFalse(vault._valid_source_ref(reference))

    def test_controlled_metadata_fields_report_the_requested_value(self) -> None:
        text = "Alpha:\n  aliases: [alpha]\n  slack_channels: [alerts]\n  tier: 2\n"
        _data, alias_fields = vault._yaml_project_fields(text, "aliases")
        _data, channel_fields = vault._yaml_project_fields(text, "slack_channels")
        self.assertEqual(alias_fields["Alpha"]["value"], ["alpha"])
        self.assertEqual(channel_fields["Alpha"]["value"], ["alerts"])

    def test_controlled_metadata_flow_mapping_cannot_hide_unrelated_bytes(self) -> None:
        before = "Alpha: {aliases: [alpha], tier: 2}\n"
        after = "Alpha: {aliases: [alpha, fresh], tier: 0x2}\n"
        with self.assertRaises(vault.KnowledgeError):
            vault._validate_daily_aliases(
                "Project/_aliases.yaml", before, after, "patch"
            )

    def test_rendered_copy_of_a_markdown_note_is_not_a_second_source(self) -> None:
        with temporary_workspace() as root:
            (root / "Area").mkdir(parents=True)
            (root / "Area" / "Resume.md").write_text(
                "---\ntype: area\ntitle: Resume\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Resume\n", encoding="utf-8")
            (root / "Area" / "Resume.pdf").write_bytes(b"%PDF-1.4 rendered copy")
            (root / "Area" / "Standalone.pdf").write_bytes(b"%PDF-1.4 standalone")
            entries = {entry["path"]: entry for entry in vault.inventory(root)["files"]}
            self.assertEqual((entries["Area/Resume.pdf"]["coverage"], entries["Area/Resume.pdf"]["reason"]),
                             ("excluded", "markdown-duplicate"))
            self.assertFalse(entries["Area/Resume.pdf"]["eligibility"])
            self.assertNotEqual(entries["Area/Standalone.pdf"]["reason"], "markdown-duplicate")

    def test_staged_validation_lease_reads_but_never_writes_and_blocks_ordinary_writers(self) -> None:
        with temporary_workspace() as temporary:
            _project_root, _source_root, root, runtime = runtime_fixture(temporary, "staged")
            for writer in ("daily", "capture", "sync"):
                with self.subTest(writer=writer), self.assertRaisesRegex(vault.KnowledgeError, "active release"):
                    with vault.write_lease(runtime, writer):
                        self.fail("an ordinary writer ran while the release was staged")
            (root / "Area").mkdir(parents=True, exist_ok=True)
            note = root / "Area" / "Probe.md"
            note.write_text("---\ntype: area\ntitle: Probe\ndate: 2026-10-01\naliases: []\ntags: []\n---\n# Probe\n", encoding="utf-8")
            with vault.write_lease(runtime, "sync", maintenance=True) as lease:
                vault.require_lease(lease, root, "sync")
                manifest = {"schema": vault.SCHEMA, "release": lease.release, "run_id": "probe", "root": str(root),
                            "baseline": None, "writer": "sync", "files": [], "moves": [], "conflicts": []}
                with self.assertRaisesRegex(vault.KnowledgeError, "cannot write vault files"):
                    vault.apply_manifest(root, manifest, ".gjc/evidence/p-journal.json", ".gjc/evidence/p-receipt.json", lease)
                for action in ("resume", "rollback"):
                    with self.subTest(action=action), self.assertRaisesRegex(vault.KnowledgeError, "cannot write vault files"):
                        vault.recover(root, ".gjc/evidence/p-journal.json", action, lease)
            state_path = runtime / "state" / "release.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["phase"] = "active"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            with self.assertRaisesRegex(vault.KnowledgeError, "requires a staged release"):
                with vault.write_lease(runtime, "sync", maintenance=True):
                    self.fail("validation lease outside a staged release")
            with self.assertRaisesRegex(vault.KnowledgeError, "reserved"):
                with vault.write_lease(runtime, "daily", maintenance=True):
                    self.fail("maintenance daily lease")

    def test_runtime_leases_accept_only_the_local_source_bindings(self) -> None:
        for layout in ("mac", "oci"):
            with self.subTest(layout=layout), temporary_workspace() as temporary:
                project_root, source_root, root, runtime = runtime_fixture(
                    temporary, layout=layout
                )
                with vault.write_lease(runtime, "daily") as lease:
                    vault.require_lease(lease, root, "daily")
                install_path = runtime / "install.json"
                install = json.loads(install_path.read_text(encoding="utf-8"))
                invalid_source = project_root / "unapproved-source"
                invalid_source.mkdir(parents=True)
                invalid_file = invalid_source / "pinned-source.txt"
                invalid_file.write_text("immutable fixture source\n", encoding="utf-8")
                install["source_root"] = str(invalid_source.resolve())
                install["files"] = {"pinned-source.txt": sha(invalid_file.read_bytes())}
                install_path.write_text(json.dumps(install), encoding="utf-8")
                with self.assertRaisesRegex(
                    vault.KnowledgeError, "does not match the release manifest"
                ):
                    with vault.write_lease(runtime, "daily"):
                        self.fail("a changed install document reused the old release")
                state_path = runtime / "state" / "release.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state["manifest_sha256"] = vault.install_manifest_sha256(install)
                state_path.write_text(json.dumps(state), encoding="utf-8")
                with self.assertRaisesRegex(
                    vault.KnowledgeError, "approved project layout"
                ):
                    with vault.write_lease(runtime, "daily"):
                        self.fail("unapproved project layout yielded a lease")

    def test_markdown_token_sections_handle_fences_setext_duplicates_callouts_and_unicode_offsets(
        self,
    ) -> None:
        text = (
            "---\ntype: topic\ntitle: Parsing\ndate: 2026-10-18\naliases: []\ntags: []\n---\n"
            "# 제목\n\n## Repeat\n본문 한글 and café.\n\n"
            "```markdown\n## not a heading\n<!-- knowledge:current:start -->\n```\n\n"
            "> [!note]\n> quoted evidence stays in this block.\n\n"
            "Setext heading\n--------------\n\n## Repeat\nSecond occurrence.\n"
        )
        rows = vault.sections("Wiki/Parsing.md", text)
        repeats = [row for row in rows if row["heading"] == "Repeat"]
        self.assertEqual([row["locator"]["occurrence"] for row in repeats], [1, 2])
        self.assertFalse(any("not a heading" in row["heading"] for row in rows))
        self.assertTrue(any(row["heading"] == "Setext heading" for row in rows))
        self.assertTrue(any("quoted evidence stays" in row["text"] for row in rows))
        raw = text.encode("utf-8")
        for row in rows:
            self.assertEqual(
                raw[row["start_byte"] : row["end_byte"]].decode("utf-8"), row["text"]
            )
            self.assertEqual(row["section_sha256"], sha(row["text"].encode("utf-8")))

    def test_source_ref_uses_section_identity_not_current_file_hash(self) -> None:
        with temporary_workspace() as root:
            path = root / "Project" / "Work.md"
            path.parent.mkdir()
            original = (
                "---\ntype: project\ntitle: Work\ndate: 2026-10-18\naliases: []\ntags: []\n---\n"
                "# Work\n\n## Goal\nKeep this authored fact.\n\n## Other\nOld context.\n"
            )
            path.write_text(original, encoding="utf-8")
            section = next(
                row
                for row in vault.sections("Project/Work.md", original)
                if row["heading"] == "Goal"
            )
            ref = vault.make_source_ref(root, "Project/Work.md", section["locator"])
            self.assertEqual(ref["file_sha256"], sha(original.encode("utf-8")))

            revised_file = original.replace("Old context.", "Revised context.")
            path.write_text(revised_file, encoding="utf-8")
            result = vault.resolve_source_ref(root, ref)
            self.assertEqual(result["resolution"], "resolved")
            self.assertIn("Keep this authored fact.", result["text"])
            self.assertNotEqual(ref["file_sha256"], sha(revised_file.encode("utf-8")))

            path.write_text(
                revised_file.replace("Keep this authored fact.", "Changed evidence."),
                encoding="utf-8",
            )
            result = vault.resolve_source_ref(root, ref)
            self.assertEqual(result["resolution"], "revision-unavailable")
            self.assertIsNone(result["text"])

    def test_input_digest_excludes_observation_generated_fields_and_wall_clock(
        self,
    ) -> None:
        ref = {
            "document_id": "vault:Career.md",
            "path": "Career.md",
            "locator": {
                "kind": "authored-section",
                "headings": ["Career"],
                "occurrence": 1,
                "part": 1,
            },
            "file_sha256": "1" * 64,
            "section_sha256": "2" * 64,
            "parser": "markdown-it-py/4.2.0",
            "urls": [],
            "published_at": "2026-10-18",
            "observed_at": "2026-10-18T01:00:00Z",
            "date_compiled": "2026-10-17",
            "summary_hash": "3" * 64,
            "input_digest": "4" * 64,
            "reviewed_at": "2026-10-17T00:00:00Z",
        }
        first = vault.input_digest(
            [ref], {"authored_context": "same", "updated_at": "then"}
        )
        later = dict(
            ref,
            file_sha256="5" * 64,
            observed_at="2026-10-19T01:00:00Z",
            reviewed_at="later",
        )
        second = vault.input_digest(
            [later], {"authored_context": "same", "updated_at": "now"}
        )
        self.assertEqual(first, second)
        self.assertNotEqual(
            first, vault.input_digest([later], {"authored_context": "changed"})
        )

    def test_managed_blocks_have_frozen_shape_and_tampered_history_is_rejected(
        self,
    ) -> None:
        current = "Current summary\n"
        summary_hash = sha(current.encode("utf-8"))
        metadata = (
            "---\ntype: topic\ntitle: Topic\ndate: 2026-10-18\naliases: []\ntags: []\n"
            f"summary_hash: {summary_hash}\ninput_digest: {'a' * 64}\ncompiled_from: []\n---\n"
        )
        text = (
            metadata
            + "# Topic\n"
            + "<!-- knowledge:current:start -->\n"
            + current
            + "<!-- knowledge:current:end -->\n"
            + "<!-- knowledge:history:start -->\n\n<!-- knowledge:history:end -->\n"
        )
        blocks = vault.managed_blocks(text)
        self.assertEqual(set(blocks), {"current", "history"})
        self.assertEqual(set(blocks["current"]), {"start", "end", "content"})
        self.assertEqual(blocks["current"]["content"], current)
        replaced = vault.replace_managed(text, "current", "Updated summary\n")
        self.assertIn("Updated summary", replaced)
        with self.assertRaises(vault.KnowledgeError):
            vault.managed_blocks(
                text.replace("knowledge:current:end", "knowledge:history:end")
            )

        prior = {
            "date_compiled": "2026-10-17",
            "input_digest": "b" * 64,
            "summary_hash": summary_hash,
            "compiled_from": [],
        }
        history = (
            "\n<!-- knowledge:revision:r000001:start -->\n"
            f"<!-- knowledge:revision-meta {json.dumps(prior, separators=(',', ':'))} -->\n"
            + current
            + "<!-- knowledge:revision:r000001:end -->\n"
        )
        with_history = vault.replace_managed(text, "history", history)
        self.assertEqual(len(vault.managed_blocks(with_history)), 2)
        tampered = with_history.replace("Current summary", "Tampered summary")
        with self.assertRaises(vault.KnowledgeError):
            vault.managed_blocks(tampered)

    def test_native_capture_requires_typed_lineage_without_inventing_web_ids(
        self,
    ) -> None:
        template = (
            "---\ntype: capture\ntitle: Capture\ndate: 2026-10-18\naliases: []\ntags: []\n"
            "source: https://example.invalid/post\norigin: manual\nkind: post\ntickers: []\nlinks: []\n"
            "importance: normal\ntopics: []\n---\n# Capture\nEvidence.\n"
        )
        path = "Atlas/Sources/ai/26-10/261018_capture.md"
        self.assertEqual(vault.capture_source_refs(vault.parse_note(template)[0]), [])
        with self.assertRaises(vault.KnowledgeError):
            vault.capture_source_refs({"origin": " x/fixture"})
        for origin, document_id in (
            ("x/fixture", "x/71001"),
            ("Telegram/fixture", "telegram/-1009900000001/71001"),
        ):
            with self.subTest(origin=origin):
                missing = vault.patch_frontmatter(template, {"origin": origin})
                with self.assertRaisesRegex(vault.KnowledgeError, "source_refs"):
                    vault._validate_capture(path, None, missing, "create")
                with self.assertRaisesRegex(vault.KnowledgeError, "source_refs"):
                    vault._validate_capture(
                        path, missing, missing + "Additional evidence.\n", "patch"
                    )
                ref = native_ref(document_id)
                valid = vault.patch_frontmatter(missing, {"source_refs": [ref]})
                self.assertEqual(
                    vault._validate_capture(path, None, valid, "create"),
                    ["capture:create"],
                )
                self.assertEqual(
                    vault._validate_capture(
                        path, valid, valid + "Additional evidence.\n", "patch"
                    ),
                    ["capture:append"],
                )
                self.assertEqual(
                    vault.capture_source_refs(vault.parse_note(valid)[0]), [ref]
                )
                self.assertEqual(vault._lint_one(path, valid)[0], [])
                invalid_lists = (
                    None,
                    [dict(ref, normalized_sha256=sha(b"not a SourceRef field"))],
                    [
                        native_ref(
                            "telegram/-1009900000001/71002"
                            if document_id.startswith("x/")
                            else "x/71002"
                        )
                    ],
                    [ref, dict(ref)],
                )
                for refs in invalid_lists:
                    invalid = vault.patch_frontmatter(missing, {"source_refs": refs})
                    with self.assertRaises(vault.KnowledgeError):
                        vault._validate_capture(path, None, invalid, "create")
                    self.assertTrue(vault._lint_one(path, invalid)[0])

    def test_first_compile_has_no_empty_revision_but_later_compiles_need_history(
        self,
    ) -> None:
        with temporary_workspace() as temporary:
            _project, _source, root, runtime = runtime_fixture(temporary)
            relative = "Wiki/Development/Topic.md"
            path = root / relative
            path.parent.mkdir(parents=True)
            before = (
                "---\ntype: topic\ntitle: Topic\ndate: 2026-10-18\naliases: []\ntags: []\n"
                "mocs: []\nprojects: []\ncompiled_from: []\ndate_compiled: null\n"
                f"summary_hash: {sha(b'')}\ninput_digest: {vault.input_digest([])}\n---\n"
                "# Topic\n\n## Window\nMaintenance window lasts 37 minutes.\n\n"
                "<!-- knowledge:current:start -->\n<!-- knowledge:current:end -->\n"
                "<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n"
            )
            path.write_text(before, encoding="utf-8")
            locator = next(
                row["locator"]
                for row in vault.sections(relative, before)
                if row["heading"] == "Window"
            )
            ref = vault.make_source_ref(root, relative, locator)
            summary = "Maintenance window lasts 37 minutes.\n"
            after = vault.patch_frontmatter(
                vault.replace_managed(before, "current", summary),
                {
                    "date_compiled": "2026-10-18",
                    "compiled_from": [ref],
                    "input_digest": vault.input_digest([ref]),
                    "summary_hash": sha(summary.encode()),
                },
            )
            regions = ["managed:current", "metadata:compiled"]
            with vault.write_lease(runtime, "compiler") as lease:
                manifest = manifest_for(
                    root,
                    lease,
                    "compiler",
                    [patch_entry(relative, before, after, "compiler", regions)],
                )
                receipt = vault.apply_manifest(
                    root,
                    manifest,
                    ".gjc/evidence/first-journal.json",
                    ".gjc/evidence/first-receipt.json",
                    lease,
                )
            self.assertEqual(receipt["write_state"], "applied")
            self.assertEqual(path.read_text(), after)
            self.assertEqual(
                vault._revision_entries(
                    vault.managed_blocks(after)["history"]["content"]
                ),
                [],
            )
            second_summary = "A revised overview of the same maintenance window.\n"
            without_history = vault.patch_frontmatter(
                vault.replace_managed(after, "current", second_summary),
                {
                    "summary_hash": sha(second_summary.encode()),
                },
            )
            with self.assertRaisesRegex(vault.KnowledgeError, "append a revision"):
                vault._validate_compiler_diff(relative, after, without_history)
            fabricated = (
                "<!-- knowledge:revision:r000001:start -->\n"
                + "<!-- knowledge:revision-meta "
                + json.dumps(
                    {
                        "date_compiled": "2026-10-17",
                        "input_digest": vault.input_digest([]),
                        "summary_hash": sha(b"Fabricated previous summary\n"),
                        "compiled_from": [],
                    },
                    separators=(",", ":"),
                )
                + " -->\nFabricated previous summary\n"
                + "<!-- knowledge:revision:r000001:end -->\n"
            )
            with self.assertRaisesRegex(vault.KnowledgeError, "history revision bindings"):
                vault._validate_compiler_diff(
                    relative,
                    before,
                    vault.replace_managed(after, "history", fabricated),
                )
            fabricated_note = vault.replace_managed(after, "history", fabricated)
            history = vault.managed_blocks(fabricated_note)["history"]["content"]
            revision = vault._revision_entries(history)[0]
            binding = {
                "revision_sha256": sha(history[revision["start"]:revision["end"]].encode()),
                "status": "unavailable",
                "refs": [],
                "reason": "fixture history unavailable",
                "context": "unavailable",
                "relocated_snapshot_id": None,
                "closure_pins": None,
                "verifier_version": "history-binding/1",
            }
            fabricated_note = vault.patch_frontmatter(
                fabricated_note, {"history_bindings": {revision["id"]: binding}}
            )
            with self.assertRaisesRegex(vault.KnowledgeError, "first compilation"):
                vault._validate_compiler_diff(relative, before, fabricated_note)

    def test_projection_keeps_required_prose_but_removes_private_inline_and_reference_labels(
        self,
    ) -> None:
        path = "Project/Control/_index.md"
        text = (
            "---\ntype: project\ntitle: Control\nprivate_info: CANARY_FRONTMATTER\n---\n"
            "# Control\nAttachment-boundary sentence remains useful.\n"
            "[[.gjc/secret-notes.md|CANARY_WIKI]]\n"
            "![[.gjc/assets/private.png|CANARY_ASSET]]\n"
            "[CANARY_REFERENCE][private]\n[Allowed wording][public]\n"
            "\n## Reference definitions\n"
            '[private]: .gjc/private/file.md "CANARY_DEFINITION_TITLE"\n'
            "[public]: Project/Allowed.md\n"
        )
        targets = {
            path: {
                "names": ["Control"],
                "visible_anchors": ["Control", "Reference definitions"],
            },
            "Project/Allowed.md": {"names": ["Allowed"], "visible_anchors": ["Public"]},
        }
        original = {
            json.dumps(row["locator"], sort_keys=True): row
            for row in vault.sections(path, text)
        }
        projected = vault.project_document(path, text, targets)
        encoded = json.dumps(projected, ensure_ascii=False)
        self.assertNotIn("CANARY_", encoded)
        combined = "".join(row["text"] for row in projected["sections"])
        self.assertIn("Attachment-boundary sentence remains useful.", combined)
        self.assertIn("[Allowed wording][public]", combined)
        rendered_tokens = vault._MARKDOWN.parse(combined)
        self.assertTrue(
            any(
                child.type == "link_open"
                and child.attrGet("href") == "Project/Allowed.md"
                for token in rendered_tokens
                for child in token.children or []
            )
        )
        self.assertTrue(projected["omitted"])
        self.assertFalse(projected["assets"])
        self.assertTrue(
            any(edge["target"] == "Project/Allowed.md" for edge in projected["links"])
        )
        for row in projected["sections"]:
            before = original[json.dumps(row["locator"], sort_keys=True)]
            for field in ("section_sha256", "start_byte", "end_byte", "role"):
                self.assertEqual(row[field], before[field])

    def test_projection_never_recovers_denied_paths_or_sealed_anchors_through_aliases(
        self,
    ) -> None:
        path = "Project/Control/_index.md"
        text = (
            "---\ntype: project\ntitle: Control\n---\n# Control\n"
            "Useful surrounding prose [[.gjc/private.md|CANARY_PATH]] remains.\n"
            "[[Project/Allowed.md#Tracking|CANARY_TRACKING]]\n"
            "[[Allowed#Public|Public navigation]]\n"
        )
        targets = {
            path: {"names": ["Control"], "visible_anchors": ["Control"]},
            "Project/Allowed.md": {
                "names": ["Allowed", ".gjc/private.md"],
                "visible_anchors": ["Public"],
            },
        }
        projected = vault.project_document(path, text, targets)
        self.assertNotIn("CANARY_", json.dumps(projected, ensure_ascii=False))
        self.assertIn(
            "Useful surrounding prose",
            "".join(row["text"] for row in projected["sections"]),
        )
        self.assertIn("remains.", "".join(row["text"] for row in projected["sections"]))
        self.assertTrue(
            any(
                edge["target"] == "Project/Allowed.md" and edge["anchor"] == "Public"
                for edge in projected["links"]
            )
        )

    def test_projection_never_emits_private_labels_in_heading_locators(self) -> None:
        path = "Project/Control/_index.md"
        text = (
            "---\ntype: project\ntitle: Control\n---\n# Control\nPublic overview.\n"
            "\n## [[.gjc/private.md|CANARY_HEADING]]\nSome text.\n\n### Child\nChild text.\n"
        )
        targets = {
            path: {"names": ["Control"], "visible_anchors": ["Control", "Child"]}
        }
        result = vault.project_document(path, text, targets)
        self.assertNotIn("CANARY_", json.dumps(result))
        self.assertIn(
            "Public overview.", "".join(row["text"] for row in result["sections"])
        )

    def test_projection_denies_protected_sources_before_parsing(self) -> None:
        malformed = '---\ncredential: "CANARY_UNCLOSED\n---\nPrivate body.\n'
        result = vault.project_document(".gjc/private.md", malformed, {})
        self.assertEqual(result["sections"], [])
        self.assertEqual(result["omitted"][0]["reason"], "protected-path")
        self.assertNotIn("CANARY_", json.dumps(result))

    def test_projection_revalidates_targets_mutated_between_calls(self) -> None:
        path = "Wiki/Topic.md"
        other = "Wiki/Other.md"
        # [[Alias]] resolves only through target names, [[Other#Part]] through the path and its anchors
        text = "---\ntype: note\ntitle: Topic\n---\n# Topic\n\nSee [[Alias]] and [[Other#Part]].\n"
        targets = {
            path: {"names": ["Topic"], "visible_anchors": ["Topic"]},
            other: {"names": ["Alias"], "visible_anchors": ["Other"]},
        }
        linked = lambda: [link["target"] for link in vault.project_document(path, text, targets)["links"]]
        self.assertEqual(linked(), [other])
        # the same mapping object, changed in place: name and anchor resolution must see the change
        targets[other]["visible_anchors"].append("Part")
        self.assertEqual(linked(), [other, other])
        targets[other]["names"] = ["Renamed"]
        self.assertEqual(linked(), [other])
        targets[other]["names"] = ["Alias"]
        self.assertEqual(linked(), [other, other])
        del targets[other]
        self.assertEqual(linked(), [])

    def test_projection_retains_utf8_crlf_and_generated_source_roles(self) -> None:
        path = "Wiki/Topic.md"
        text = (
            "---\ntype: topic\ntitle: Topic\n---\n# Topic\n\n## Public\n한글 authored evidence.\n\n"
            "<!-- knowledge:current:start -->\n현재 overview.\n<!-- knowledge:current:end -->\n\n"
            "<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n\n"
            "<!-- knowledge:topics:start -->\nUnderstanding remains bounded.\n<!-- knowledge:topics:end -->\n"
        ).replace("\n", "\r\n")
        targets = {path: {"names": ["Topic"], "visible_anchors": ["Topic", "Public"]}}
        result = vault.project_document(path, text, targets)
        before = vault.sections(path, text)
        self.assertEqual(
            [(row["role"], row["section_sha256"]) for row in result["sections"]],
            [(row["role"], row["section_sha256"]) for row in before],
        )
        self.assertEqual(
            [row["text"] for row in result["sections"]], [row["text"] for row in before]
        )
        self.assertFalse(result["omitted"])

    def test_projection_hides_generated_topic_regions_with_excluded_provenance(
        self,
    ) -> None:
        source_path = "Resource/Article.md"
        topic_path = "Wiki/Topic.md"
        ref = {
            "document_id": f"vault:{source_path}",
            "path": source_path,
            "locator": {
                "kind": "authored-section",
                "headings": ["Sealed"],
                "occurrence": 1,
                "part": 1,
            },
            "file_sha256": "1" * 64,
            "section_sha256": "2" * 64,
            "parser": "markdown-it/3.0.0",
            "urls": [],
            "published_at": None,
            "observed_at": "2026-10-18T01:00:00Z",
        }
        current = "PRIVATE_CURRENT_CANARY\n"
        previous = "PRIVATE_HISTORY_CANARY\n"
        revision = {
            "date_compiled": "2026-10-17",
            "input_digest": "3" * 64,
            "summary_hash": sha(previous.encode("utf-8")),
            "compiled_from": [ref],
        }
        topic = (
            "---\ntype: topic\ntitle: Topic\ndate: 2026-10-18\naliases: []\ntags: []\n"
            "mocs: []\nprojects: []\ndate_compiled: 2026-10-18\n"
            f"compiled_from: {json.dumps([ref], separators=(',', ':'))}\n"
            f"summary_hash: {sha(current.encode('utf-8'))}\ninput_digest: {'4' * 64}\n---\n"
            "# Topic\n\n<!-- knowledge:current:start -->\n"
            + current
            + "<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n"
            + "<!-- knowledge:revision:r000001:start -->\n"
            + "<!-- knowledge:revision-meta "
            + json.dumps(revision, separators=(",", ":"))
            + " -->\n"
            + previous
            + "<!-- knowledge:revision:r000001:end -->\n"
            + "<!-- knowledge:history:end -->\n"
        )
        targets = {
            topic_path: {"names": ["Topic"], "visible_anchors": ["Topic"]},
            source_path: {"names": ["Article"], "visible_anchors": ["Public"]},
        }
        projected = vault.project_document(topic_path, topic, targets)
        encoded = json.dumps(projected, ensure_ascii=False)
        self.assertNotIn("PRIVATE_CURRENT_CANARY", encoded)
        self.assertNotIn("PRIVATE_HISTORY_CANARY", encoded)
        self.assertEqual(
            [item["reason"] for item in projected["omitted"]],
            ["source-excluded", "source-excluded"],
        )

    def test_projection_bounds_unsupported_html_without_losing_other_prose(
        self,
    ) -> None:
        path = "Project/Control/_index.md"
        text = (
            "---\ntype: project\ntitle: Control\n---\n# Control\n\nUseful before.\n\n"
            '<a href=".gjc/private.md">CANARY_HTML</a>\n\nUseful after.\n'
        )
        targets = {path: {"names": ["Control"], "visible_anchors": ["Control"]}}
        result = vault.project_document(path, text, targets)
        self.assertNotIn("CANARY_", json.dumps(result))
        combined = "".join(row["text"] for row in result["sections"])
        self.assertIn("Useful before.", combined)
        self.assertIn("Useful after.", combined)
        self.assertTrue(
            any(
                item["reason"] == "unsupported-active-html"
                for item in result["omitted"]
            )
        )
        self.assertTrue(
            any(row["projection_status"] == "partial" for row in result["sections"])
        )

    def test_projection_classifies_forbidden_uri_markup_before_retaining_heading_identity(
        self,
    ) -> None:
        path = "Project/Control/_index.md"
        text = (
            "---\ntype: project\ntitle: Control\n---\n# Control\nPublic overview.\n\n"
            "## [CANARY_HEADING](file:///.gjc/private.md)\nSome text.\n"
        )
        targets = {path: {"names": ["Control"], "visible_anchors": ["Control"]}}
        result = vault.project_document(path, text, targets)
        self.assertNotIn("CANARY_", json.dumps(result))
        self.assertIn(
            "Public overview.", "".join(row["text"] for row in result["sections"])
        )

    def test_projection_removes_an_image_whose_alt_descendant_is_private(self) -> None:
        path = "Project/Control/_index.md"
        text = (
            "---\ntype: project\ntitle: Control\n---\n# Control\nUseful before "
            "![see [CANARY_ALT](.gjc/private.md)](Resource/Public.png) and after.\n"
        )
        targets = {
            path: {"names": ["Control"], "visible_anchors": ["Control"]},
            "Resource/Public.png": {"names": ["Public"], "visible_anchors": []},
        }
        result = vault.project_document(path, text, targets)
        self.assertNotIn("CANARY_", json.dumps(result))
        self.assertFalse(result["assets"])
        self.assertFalse(result["links"])
        combined = "".join(row["text"] for row in result["sections"])
        self.assertIn("Useful before", combined)
        self.assertIn("and after.", combined)

    def test_projection_repeated_reference_has_one_graph_relation(self) -> None:
        path = "Project/Control.md"
        text = "# Control\nUse [[Project/Allowed]] and [[Project/Allowed]] twice.\n"
        targets = {
            path: {"names": ["Control"], "visible_anchors": ["Control"]},
            "Project/Allowed.md": {
                "names": ["Allowed"],
                "visible_anchors": ["Allowed"],
            },
        }
        result = vault.project_document(path, text, targets)
        self.assertEqual(len(result["links"]), 1)
        self.assertEqual(
            "".join(row["text"] for row in result["sections"]).count(
                "[[Project/Allowed]]"
            ),
            2,
        )
        self.assertTrue(
            all(
                len(row["reference_context_sha256"]) == 64 for row in result["sections"]
            )
        )

    def test_metadata_projection_preserves_literal_identity_and_original_source_refs(
        self,
    ) -> None:
        path = "Project/Control.md"
        targets = {path: {"names": ["Control"], "visible_anchors": ["Control"]}}
        ref = native_ref("x/71001")
        private_ref = native_ref("x/71002")
        private_ref["urls"] = ["file:///.gjc/CANARY_REF.md"]
        metadata = {
            "title": "Control",
            "aliases": ["literal"],
            "source_refs": [ref, private_ref],
            "links": ["[[.gjc/private.md|CANARY_LINK]]"],
            "note": "Keep **authored wording**.",
        }
        before = json.dumps(metadata, sort_keys=True)
        projected = vault.project_metadata(path, metadata, targets)
        self.assertNotIn("CANARY_", json.dumps(projected))
        self.assertEqual(projected["source_refs"], [ref])
        self.assertEqual(projected["aliases"], ["literal"])
        self.assertEqual(projected["note"], metadata["note"])
        self.assertEqual(json.dumps(metadata, sort_keys=True), before)

    def test_metadata_projection_blocks_unsafe_identity_without_echoing_it(
        self,
    ) -> None:
        path = "Project/Control.md"
        metadata = {"aliases": ["[[.gjc/private.md|CANARY_IDENTITY]]"]}
        with self.assertRaises(vault.KnowledgeError) as rejected:
            vault.project_metadata(path, metadata, {})
        self.assertNotIn("CANARY_", str(rejected.exception))
        self.assertNotIn(
            "CANARY_", "".join(traceback.format_exception(rejected.exception))
        )

    def test_content_eligibility_denies_explicit_credentials_without_echoing_values(
        self,
    ) -> None:
        synthetic = [
            "-----BEGIN PRIVATE KEY-----\nFAKE_TEST_MATERIAL\n-----END PRIVATE KEY-----",
            "sk-" + "FAKE" * 8,
            "sk&#45;" + "FAKE" * 8,
            "ghp_" + "FAKE" * 8,
            "github_pat_" + "FAKE" * 8,
            "AKIA" + "0" * 16,
            'api_key: "FAKE_TEST_CREDENTIAL_VALUE"',
            '{"client_secret":"FAKE_TEST_CREDENTIAL_VALUE"}',
            "Authorization: Bearer FAKE_TEST_CREDENTIAL_VALUE",
            "https://example.invalid/?access_token=FAKE_TEST_CREDENTIAL_VALUE",
            "postgresql://fixture:FAKE_TEST_CREDENTIAL_VALUE@example.invalid/db",
        ]
        for text in synthetic:
            with self.subTest(kind=synthetic.index(text)):
                self.assertEqual(
                    vault.content_eligibility(text), (False, "sensitive-content")
                )
        for text in (
            "Ordinary work and career notes discuss API keys and private keys without storing them.",
            "api_key: ${EXAMPLE_KEY}",
            "api_key: YOUR_API_KEY",
            "password: REDACTED",
        ):
            self.assertEqual(
                vault.content_eligibility(text), (True, "eligible-content")
            )
        with self.assertRaises(vault.KnowledgeError):
            vault.content_eligibility(None)

    def test_attachment_failures_never_echo_parser_values_in_tracebacks(self) -> None:
        canary = "KB_FAKE_ATTACHMENT_DIAGNOSTIC_CANARY"
        for dependency, path, locator in (
            ("pypdf.PdfReader", "Source.pdf", {"kind": "pdf-page", "page": 1}),
            ("docx.Document", "Source.docx", {"kind": "docx-block", "index": 1}),
        ):
            with (
                self.subTest(dependency=dependency),
                mock.patch(dependency, side_effect=ValueError(canary)),
            ):
                try:
                    vault._attachment_evidence(path, b"synthetic input", locator)
                except vault.KnowledgeError as error:
                    self.assertNotIn(canary, str(error))
                    self.assertNotIn(canary, "".join(traceback.format_exception(error)))
                    self.assertIn("ValueError", str(error))
                else:
                    self.fail("attachment parser failure must fail closed")

    def test_invalid_pdf_does_not_log_or_chain_source_header_bytes(self) -> None:
        canary = "KBPDF"
        raw = canary.encode() + b" synthetic invalid PDF\n"
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        logger = logging.getLogger("pypdf")
        previous_level, previous_propagation = logger.level, logger.propagate
        logger.addHandler(handler)
        logger.setLevel(logging.WARNING)
        logger.propagate = False
        try:
            status, details, text = vault._media_coverage("Source.pdf", raw)
            self.assertEqual(status, "failed")
            self.assertNotIn(canary, output.getvalue())
            self.assertEqual(details["error"], "pdf-extraction:PdfReadError")
            self.assertIsNone(text)
            try:
                vault._attachment_evidence(
                    "Source.pdf", raw, {"kind": "pdf-page", "page": 1}
                )
            except vault.KnowledgeError as error:
                self.assertNotIn(canary, "".join(traceback.format_exception(error)))
            else:
                self.fail("invalid PDF must fail closed")
            self.assertNotIn(canary, output.getvalue())
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous_level)
            logger.propagate = previous_propagation

    def test_lease_is_required_and_bound_to_writer_vault_process_and_project_root(
        self,
    ) -> None:
        with temporary_workspace() as temporary:
            project_root, source_root, root, runtime = runtime_fixture(temporary)
            with self.assertRaises(vault.KnowledgeError):
                vault.require_lease(None, root, "daily")
            missing_lease_manifest = {
                "schema": vault.SCHEMA,
                "release": "release-test",
                "run_id": "missing-lease",
                "root": str(root.resolve()),
                "baseline": vault._git_head(root),
                "writer": "daily",
                "files": [],
                "moves": [],
                "conflicts": [],
            }
            with self.assertRaises(vault.KnowledgeError):
                vault.apply_manifest(
                    root,
                    missing_lease_manifest,
                    ".gjc/evidence/no-lease-journal.json",
                    ".gjc/evidence/no-lease-receipt.json",
                )
            with vault.write_lease(runtime, "daily") as lease:
                vault.require_lease(lease, root, "daily")
                with self.assertRaises(vault.KnowledgeError):
                    vault.require_lease(lease, root, "capture")
                with self.assertRaises(vault.KnowledgeError):
                    vault.require_lease(lease, source_root, "daily")
                self.assertEqual(
                    vault._scratch_path(lease, ".gjc/evidence/journal.json"),
                    str(project_root / ".gjc" / "evidence" / "journal.json"),
                )
                self.assertEqual(
                    vault._scratch_path(
                        lease, root / ".gjc" / "evidence" / "receipt.json"
                    ),
                    str(root / ".gjc" / "evidence" / "receipt.json"),
                )
                with self.assertRaises(vault.KnowledgeError):
                    vault._scratch_path(lease, source_root / ".gjc" / "journal.json")
                with self.assertRaises(vault.KnowledgeError):
                    vault._scratch_path(
                        lease, project_root / "outside" / "journal.json"
                    )
                link = project_root / ".gjc" / "evidence" / "escape"
                link.parent.mkdir(parents=True, exist_ok=True)
                outside = Path(temporary) / "outside"
                outside.mkdir()
                link.symlink_to(outside, target_is_directory=True)
                with self.assertRaises(vault.KnowledgeError):
                    vault._scratch_path(lease, link / "journal.json")

    def test_daily_init_sections_metadata_aliases_and_root_fallback_are_guarded(
        self,
    ) -> None:
        with temporary_workspace() as temporary:
            project_root, _source_root, root, runtime = runtime_fixture(temporary)
            date_value = dt.date.today()
            canonical = f"Calendar/Daily/{date_value:%y-%m}/{date_value:%y%m%d}.md"
            log_path = f"Calendar/Logs/{date_value:%y%m%d}.md"
            log_content = f"<!-- daily:log:{date_value:%y%m%d} -->\n# Detail\n"

            def paired(entries):
                paths = {entry["path"] for entry in entries}
                for path in (canonical, log_path):
                    if path not in paths:
                        content = (root / path).read_text(encoding="utf-8")
                        entries.append(patch_entry(path, content, content, "daily", []))
                return entries

            body = (
                "# Daily\n\n## TODO\nOwner TODO survives.\n\n"
                "## Notes\nOwner notes.\n"
            )
            initial = daily_note(date_value, body).replace(
                "## Focus\n", "## Focus\nOld report.\n"
            ).replace("## Operations\n", "## Operations\nOld sessions.\n")
            with vault.write_lease(runtime, "daily") as lease:
                receipt = vault.apply_manifest(
                    root,
                    manifest_for(
                        root,
                        lease,
                        "daily",
                        [create_entry(canonical, initial, ["daily:init"]),
                         create_entry(log_path, log_content, ["daily:log"])],
                    ),
                    ".gjc/evidence/daily-journal.json",
                    ".gjc/evidence/daily-receipt.json",
                    lease,
                )
                self.assertEqual(receipt["write_state"], "applied")
                original = (root / canonical).read_text(encoding="utf-8")
                changed_body = original.replace(
                    "Old report.", "Refreshed report."
                ).replace("Old sessions.", "Refreshed sessions.")
                changed_body = changed_body.replace(
                    "Owner TODO survives.", "Modified TODO is forbidden."
                )
                with self.assertRaises(vault.KnowledgeError):
                    vault._validate_patch(
                        canonical, "daily", original, changed_body, "patch"
                    )

                changed_body = original.replace(
                    "Old report.", "Refreshed report."
                ).replace("Old sessions.", "Refreshed sessions.")
                _changed_meta, rendered_body = vault.parse_note(changed_body)
                after = vault.patch_frontmatter(original, {"stats": {"github": 2}})
                span = vault._frontmatter_span(after)
                after = after[: span[2]] + rendered_body
                # The renderer-owned H2 regions may change, while TODO and Notes remain byte-identical.
                expected_regions = [
                    "daily:metadata:stats",
                    "daily:section:focus:1",
                    "daily:section:operations:1",
                ]
                entry = patch_entry(
                    canonical, original, after, "daily", expected_regions
                )
                receipt = vault.apply_manifest(
                    root,
                    manifest_for(root, lease, "daily", paired([entry])),
                    ".gjc/evidence/daily-update.json",
                    ".gjc/evidence/daily-update-receipt.json",
                    lease,
                )
                self.assertEqual(receipt["write_state"], "applied")
                self.assertIn(
                    "Owner TODO survives.",
                    (root / canonical).read_text(encoding="utf-8"),
                )

                aliases_path = root / "Efforts" / "_aliases.yaml"
                aliases_path.parent.mkdir(parents=True)
                aliases_before = "# preserved file comment\nAlpha:\n  aliases: [A] # preserve alias comment\nBeta:\n  aliases: []\n"
                aliases_after = "# preserved file comment\nAlpha:\n  aliases: [A] # preserve alias comment\n  slack_channels:\n    - '#design'\nBeta:\n  aliases: []\n"
                aliases_path.write_text(aliases_before, encoding="utf-8")
                alias_entry = patch_entry(
                    "Efforts/_aliases.yaml",
                    aliases_before,
                    aliases_after,
                    "daily",
                    ["daily:slack_channels:Alpha"],
                )
                alias_manifest = manifest_for(root, lease, "daily", paired([alias_entry]))
                receipt = vault.apply_manifest(
                    root,
                    alias_manifest,
                    ".gjc/evidence/aliases-journal.json",
                    ".gjc/evidence/aliases-receipt.json",
                    lease,
                )
                self.assertEqual(receipt["write_state"], "applied")
                self.assertTrue(
                    (root / "Efforts" / "_aliases.yaml")
                    .read_text(encoding="utf-8")
                    .startswith("# preserved file comment\n")
                )
                self.assertFalse(vault.eligibility("Efforts/_aliases.yaml")[0])

                alias_after = aliases_after.replace(
                    "aliases: [A] # preserve alias comment",
                    "aliases: [A, 'A New'] # preserve alias comment",
                    1,
                )
                alias_entry = patch_entry(
                    "Efforts/_aliases.yaml",
                    aliases_after,
                    alias_after,
                    "daily",
                    ["daily:aliases:Alpha"],
                )
                receipt = vault.apply_manifest(
                    root,
                    manifest_for(root, lease, "daily", paired([alias_entry])),
                    ".gjc/evidence/project-alias-journal.json",
                    ".gjc/evidence/project-alias-receipt.json",
                    lease,
                )
                self.assertEqual(receipt["write_state"], "applied")
                self.assertIn(
                    "aliases: [A, 'A New'] # preserve alias comment",
                    (root / "Efforts" / "_aliases.yaml").read_text(encoding="utf-8"),
                )

                denied_alias_maps = (
                    alias_after.replace(
                        "aliases: [A, 'A New']", "aliases: [A, 'A New', Beta]", 1
                    ),
                    alias_after.replace(
                        "Beta:\n  aliases: []", "Beta:\n  aliases: [A]", 1
                    ),
                    alias_after.replace(
                        "aliases: [A, 'A New']", "aliases: ['A Renamed']", 1
                    ),
                    alias_after + "Gamma:\n  aliases: []\n",
                    alias_after
                    + "Gamma: &shared\n  aliases: []\nDelta:\n  <<: *shared\n",
                )
                for denied in denied_alias_maps:
                    with self.subTest(alias_map=denied):
                        with self.assertRaises(vault.KnowledgeError):
                            vault._validate_patch(
                                "Efforts/_aliases.yaml",
                                "daily",
                                alias_after,
                                denied,
                                "patch",
                            )

                legacy = root / f"{date_value:%y%m%d}.md"
                legacy.write_text(initial, encoding="utf-8")
                next_date = date_value + dt.timedelta(days=1)
                next_path = f"Calendar/Daily/{next_date:%y-%m}/{next_date:%y%m%d}.md"
                next_content = daily_note(next_date, "# Next\n")
                with self.assertRaisesRegex(
                    vault.KnowledgeError, "root-level Daily note requires migration"
                ):
                    vault.apply_manifest(
                        root,
                        manifest_for(
                            root,
                            lease,
                            "daily",
                            [create_entry(next_path, next_content, ["daily:init"])],
                        ),
                        ".gjc/evidence/blocked-journal.json",
                        ".gjc/evidence/blocked-receipt.json",
                        lease,
                    )

    def test_daily_rejects_moving_owned_regions_across_authored_text_but_allows_updates(
        self,
    ) -> None:
        date_value = dt.date.today()
        path = f"Calendar/Daily/{date_value:%y-%m}/{date_value:%y%m%d}.md"
        before = daily_note(
            date_value,
            "# Daily\n\n## TODO\nOwner TODO.\n\n"
            "## Personal\nOwner prose.\n\n## Notes\nOwner notes.\n",
        )
        marker = "<!-- daily:focus:start -->\n## Focus\n<!-- daily:focus:end -->\n"
        moved = before.replace(marker, "").replace(
            "## Personal\n", marker + "## Personal\n"
        )
        with self.assertRaises(vault.KnowledgeError):
            vault._validate_patch(path, "daily", before, moved, "patch")

        inserted_section = before.replace("## Focus\n", "## Focus\nGenerated report.\n")
        self.assertEqual(
            vault._validate_patch(
                path, "daily", before, inserted_section, "patch"
            ),
            ["daily:section:focus:1"],
        )

    def test_daily_only_rewrites_marked_sections_not_legacy_headings(self) -> None:
        date_value = dt.date(2026, 5, 4)
        path = f"Calendar/Daily/{date_value:%y-%m}/{date_value:%y%m%d}.md"
        before = daily_note(
            date_value,
            "# Daily\n\n## TODO\nOwner TODO.\n\n"
            "## GitHub \u2014 3 commits\nOld report.\n\n"
            "## Claude Sessions \u2014 2\nOld sessions.\n\n"
            "## Slack \u2014 No activity\n\n## Notes\nOwner notes.\n",
        )
        after = before.replace("## Operations\n", "## Operations\nNew report.\n")
        self.assertEqual(
            vault._validate_patch(path, "daily", before, after, "patch"),
            ["daily:section:operations:1"],
        )
        for heading in ("GitHub", "Claude Sessions", "Slack"):
            with self.subTest(heading=heading), self.assertRaises(vault.KnowledgeError):
                vault._validate_patch(
                    path, "daily", before,
                    before.replace(f"## {heading} \u2014", f"## {heading} -"), "patch",
                )

    def test_capture_boundary_and_batch_preflight_race_write_nothing(self) -> None:
        with temporary_workspace() as temporary:
            project_root, _source_root, root, runtime = runtime_fixture(temporary)
            capture = (
                "---\ntype: capture\ntitle: Market note\ndate: 2026-10-18\naliases: []\ntags: [crypto]\n"
                "source: https://example.test/post\norigin: x/account\nkind: post\ntickers: []\nlinks: []\n"
                "importance: normal\ntopics: []\n---\n# Market note\nEvidence.\n"
            )
            capture = vault.patch_frontmatter(
                capture, {"source_refs": [native_ref("x/71001")]}
            )
            with vault.write_lease(runtime, "capture") as lease:
                invalid = manifest_for(
                    root,
                    lease,
                    "capture",
                    [
                        create_entry(
                            "Daily/26-10/261018.md", capture, ["capture:create"]
                        )
                    ],
                )
                with self.assertRaises(vault.KnowledgeError):
                    vault.apply_manifest(
                        root,
                        invalid,
                        ".gjc/evidence/bad.json",
                        ".gjc/evidence/bad-receipt.json",
                        lease,
                    )

                paths = [
                    "Atlas/Sources/crypto/26-10/261018_market_one.md",
                    "Atlas/Sources/ai/26-10/261018_market_two.md",
                ]
                contents = [capture, capture.replace("Market note", "Second note")]
                entries = [
                    create_entry(path, content, ["capture:create"])
                    for path, content in zip(paths, contents)
                ]
                manifest = manifest_for(root, lease, "capture", entries)
                original_preflight = vault._verify_plan_state

                def race_after_prevalidation(
                    vault_root: str, files: list[dict], moves: list[dict]
                ) -> None:
                    (root / paths[1]).parent.mkdir(parents=True, exist_ok=True)
                    (root / paths[1]).write_text(
                        "unapproved concurrent file", encoding="utf-8"
                    )
                    original_preflight(vault_root, files, moves)

                with mock.patch.object(
                    vault, "_verify_plan_state", side_effect=race_after_prevalidation
                ):
                    with self.assertRaises(vault.KnowledgeError):
                        vault.apply_manifest(
                            root,
                            manifest,
                            ".gjc/evidence/race.json",
                            ".gjc/evidence/race-receipt.json",
                            lease,
                        )
                self.assertFalse((root / paths[0]).exists())
                self.assertEqual(
                    (root / paths[1]).read_text(encoding="utf-8"),
                    "unapproved concurrent file",
                )

    def test_recover_revalidates_the_recorded_manifest_under_its_writer(self) -> None:
        with temporary_workspace() as temporary:
            project_root, _source_root, root, runtime = runtime_fixture(temporary)
            owner_path = "Project/Owner.md"
            owner = root / owner_path
            owner.parent.mkdir(parents=True)
            before = "# Project Owner\nAuthored prose must remain unchanged.\n"
            after = "# Project Owner\nCapture overwrite must be rejected.\n"
            owner.write_text(before, encoding="utf-8")
            with vault.write_lease(runtime, "capture") as lease:
                manifest = manifest_for(
                    root,
                    lease,
                    "capture",
                    [
                        patch_entry(
                            owner_path,
                            before,
                            after,
                            "capture",
                            ["capture:append"],
                        )
                    ],
                )
                manifest_hash = sha(
                    json.dumps(
                        manifest,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                )
                journal_entry = vault._journal_entry(
                    {
                        "operation": "patch",
                        "path": owner_path,
                        "before_sha256": sha(before.encode("utf-8")),
                        "after_sha256": sha(after.encode("utf-8")),
                        "before_content": before.encode("utf-8"),
                        "content": after.encode("utf-8"),
                    },
                    str(root),
                )
                journal_path = vault._scratch_path(
                    lease, ".gjc/evidence/forged-capture-journal.json"
                )
                vault._write_json_atomic(
                    journal_path,
                    {
                        "schema": vault.SCHEMA,
                        "release": lease.release,
                        "epoch": lease.epoch,
                        "writer": "capture",
                        "root": str(root.resolve()),
                        "project_root": str(project_root.resolve()),
                        "run_id": manifest["run_id"],
                        "manifest_sha256": manifest_hash,
                        "manifest": manifest,
                        "phase": "partial",
                        "entries": [journal_entry],
                    },
                )
                with self.assertRaises(vault.KnowledgeError):
                    vault.recover(
                        root,
                        ".gjc/evidence/forged-capture-journal.json",
                        "resume",
                        lease,
                    )
            self.assertEqual(owner.read_text(encoding="utf-8"), before)

    def test_recovery_rollback_cannot_touch_paths_outside_the_manifest(self) -> None:
        with temporary_workspace() as temporary:
            project_root, _source_root, root, runtime = runtime_fixture(temporary)
            owner_path = "Project/Owner.md"
            owner = root / owner_path
            owner.parent.mkdir(parents=True)
            attack = "# Project Owner\nUnrecorded journal bytes.\n"
            owner.write_text(attack, encoding="utf-8")
            capture = (
                "---\ntype: capture\ntitle: Market note\ndate: 2026-10-18\naliases: []\ntags: [crypto]\n"
                "source: https://example.test/post\norigin: x/account\nkind: post\ntickers: []\nlinks: []\n"
                "importance: normal\ntopics: []\n---\n# Market note\nEvidence.\n"
            )
            capture = vault.patch_frontmatter(
                capture, {"source_refs": [native_ref("x/71001")]}
            )
            manifest_path = "Resource/Crypto/26-10/261018_market_note.md"
            with vault.write_lease(runtime, "capture") as lease:
                manifest = manifest_for(
                    root,
                    lease,
                    "capture",
                    [create_entry(manifest_path, capture, ["capture:create"])],
                )
                manifest_hash = sha(
                    json.dumps(
                        manifest,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                )
                forged_entry = {
                    "operation": "create",
                    "path": owner_path,
                    "before_sha256": None,
                    "after_sha256": sha(attack.encode("utf-8")),
                    "before_b64": None,
                    "content_b64": base64.b64encode(attack.encode("utf-8")).decode(
                        "ascii"
                    ),
                    "state": "applied",
                }
                vault._write_json_atomic(
                    vault._scratch_path(
                        lease, ".gjc/evidence/forged-rollback-journal.json"
                    ),
                    {
                        "schema": vault.SCHEMA,
                        "release": lease.release,
                        "epoch": lease.epoch,
                        "writer": "capture",
                        "root": str(root.resolve()),
                        "project_root": str(project_root.resolve()),
                        "run_id": manifest["run_id"],
                        "manifest_sha256": manifest_hash,
                        "manifest": manifest,
                        "phase": "partial",
                        "entries": [forged_entry],
                    },
                )
                with self.assertRaises(vault.KnowledgeError):
                    vault.recover(
                        root,
                        ".gjc/evidence/forged-rollback-journal.json",
                        "rollback",
                        lease,
                    )
            self.assertEqual(owner.read_text(encoding="utf-8"), attack)

    def test_interruption_resumes_from_known_states_and_third_hash_blocks(self) -> None:
        with temporary_workspace() as temporary:
            project_root, _source_root, root, runtime = runtime_fixture(temporary)
            with vault.write_lease(runtime, "capture") as lease:
                paths = [
                    "Atlas/Sources/crypto/26-10/261018_first.md",
                    "Atlas/Sources/crypto/26-10/261018_second.md",
                ]
                template = (
                    "---\ntype: capture\ntitle: First\ndate: 2026-10-18\naliases: []\ntags: []\n"
                    "source: manual\norigin: manual\nkind: note\ntickers: []\nlinks: []\nimportance: normal\ntopics: []\n---\n# First\n"
                )
                entries = [
                    create_entry(paths[0], template, ["capture:create"]),
                    create_entry(
                        paths[1],
                        template.replace("First", "Second"),
                        ["capture:create"],
                    ),
                ]
                manifest = manifest_for(root, lease, "capture", entries)
                original_apply = vault._apply_journal_entry
                calls = 0

                def interrupt_after_first(vault_root: str, entry: dict) -> None:
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        raise OSError("simulated process interruption")
                    original_apply(vault_root, entry)

                with mock.patch.object(
                    vault, "_apply_journal_entry", side_effect=interrupt_after_first
                ):
                    partial = vault.apply_manifest(
                        root,
                        manifest,
                        ".gjc/evidence/interrupt-journal.json",
                        ".gjc/evidence/interrupt-receipt.json",
                        lease,
                    )
                self.assertEqual(partial["write_state"], "partial")
                self.assertTrue((root / paths[0]).exists())
                self.assertFalse((root / paths[1]).exists())
                resumed = vault.recover(
                    root, ".gjc/evidence/interrupt-journal.json", "resume", lease
                )
                self.assertEqual(resumed["write_state"], "applied")
                self.assertTrue((root / paths[1]).exists())

                paths2 = [
                    "Atlas/Sources/crypto/26-10/261018_third.md",
                    "Atlas/Sources/crypto/26-10/261018_fourth.md",
                ]
                entries2 = [
                    create_entry(paths2[0], template, ["capture:create"]),
                    create_entry(
                        paths2[1],
                        template.replace("First", "Fourth"),
                        ["capture:create"],
                    ),
                ]
                manifest2 = manifest_for(root, lease, "capture", entries2)
                calls = 0
                with mock.patch.object(
                    vault, "_apply_journal_entry", side_effect=interrupt_after_first
                ):
                    partial2 = vault.apply_manifest(
                        root,
                        manifest2,
                        ".gjc/evidence/third-journal.json",
                        ".gjc/evidence/third-receipt.json",
                        lease,
                    )
                self.assertEqual(partial2["write_state"], "partial")
                (root / paths2[0]).write_text("user concurrent edit", encoding="utf-8")
                blocked = vault.recover(
                    root, ".gjc/evidence/third-journal.json", "resume", lease
                )
                self.assertEqual(blocked["write_state"], "blocked")
                self.assertEqual(
                    (root / paths2[0]).read_text(encoding="utf-8"),
                    "user concurrent edit",
                )

    def test_txt_source_ref_resolves_by_lines_when_an_unreferenced_line_changes(
        self,
    ) -> None:
        with temporary_workspace() as root:
            path = root / "article.txt"
            path.write_text("first evidence\nsecond context\n", encoding="utf-8")
            ref = vault.make_source_ref(
                root, "article.txt", {"kind": "text-lines", "start": 1, "end": 1}
            )
            path.write_text("first evidence\nchanged context\n", encoding="utf-8")
            result = vault.resolve_source_ref(root, ref)
            self.assertEqual(result["resolution"], "resolved")
            self.assertEqual(result["text"], "first evidence\n")

    def test_daily_project_targets_validate_owned_regions_and_classes(self) -> None:
        def note(title: str) -> str:
            return (
                "---\n"
                "type: project\n"
                f"title: {title}\n"
                "date: 2026-10-23\n"
                f"project: {title}\n"
                "tags: []\n"
                "aliases: []\n"
                "---\n"
                f"# {title}\n"
            )

        nonstandard = note("Dashboard").replace("aliases: []\n", "")
        with self.assertRaisesRegex(vault.KnowledgeError, "fails lint: aliases"):
            vault._validate_patch("Efforts/_dashboard.md", "daily-project", None, nonstandard, "create")

        hub_before = (
            "---\n"
            "type: project\n"
            "title: Herdr\n"
            "date: 2026-10-23\n"
            "mention_30d: 1\n"
            "status: active\n"
            "owner_note: owner\n"
            "---\n"
            "# Herdr\n"
            "<!-- project-tracking:start -->\n"
            "tracking old\n"
            "<!-- project-tracking:end -->\n"
            "\n## Weekly Log\nweekly old\n"
            "\n## Notes\nOwner prose.\n"
        )
        hub_after = vault.patch_frontmatter(
            hub_before,
            {
                "mention_30d": 2,
                "status": "maintained",
                "last_active": "2026-10-22",
            },
        ).replace("tracking old", "tracking new").replace(
            "weekly old", "weekly new"
        )
        self.assertEqual(
            vault._validate_patch(
                "Efforts/On/Herdr/_index.md", "daily-project", hub_before, hub_after, "patch"
            ),
            [
                "daily:project-metadata:last_active",
                "daily:project-metadata:mention_30d",
                "daily:project-metadata:status",
                "daily:project-tracking",
                "daily:project-weekly-log",
            ],
        )

        invalid_hubs = {
            "metadata outside K": hub_before.replace(
                "owner_note: owner", "owner_note: changed"
            ),
            "removed key": hub_before.replace("status: active\n", ""),
            "body outside regions": hub_before.replace("Owner prose.", "Edited prose."),
        }
        for reason, changed in invalid_hubs.items():
            with self.subTest(reason=reason), self.assertRaises(vault.KnowledgeError):
                vault._validate_patch(
                    "Efforts/On/Herdr/_index.md", "daily-project", hub_before, changed, "patch"
                )

        other_hub = hub_before.replace("Herdr", "Alpha")
        changed_tracking = other_hub.replace("tracking old", "tracking new")
        with self.assertRaises(vault.KnowledgeError):
            vault._validate_patch(
                "Efforts/On/Alpha/_index.md", "daily-project", other_hub, changed_tracking, "patch"
            )

        state = json.dumps(
            {"cost_scope": "native", "status": {}, "costs": {}, "last_run": None}
        )
        classes = [
            ("Efforts/_dashboard.md", note("Dashboard"), "daily:project-dashboard"),
            ("Efforts/_pending_changes.md", note("Pending"), "daily:project-pending"),
            (
                "Efforts/.scripts/_state.json",
                state,
                "daily:project-notify-state",
            ),
            (
                "Efforts/On/Alpha/activity/26-W43.md",
                note("Activity"),
                "daily:project-activity",
            ),
            (
                "Efforts/On/Alpha/decisions.md",
                note("Decisions"),
                "daily:project-decisions",
            ),
            (
                "Calendar/Logs/Projects/Herdr/records/session-log/sessions-2026-10-23.md",
                note("Session Record"),
                "daily:project-record",
            ),
        ]
        for path, content, label in classes:
            with self.subTest(path=path):
                self.assertEqual(
                    vault._validate_patch(path, "daily-project", None, content, "create"),
                    [label],
                )
                if label != "daily:project-record":
                    changed = (
                        content.replace('"last_run": null', '"last_run": "today"')
                        if path.endswith(".json")
                        else content + "Updated output.\n"
                    )
                    self.assertEqual(
                        vault._validate_patch(
                            path, "daily-project", content, changed, "patch"
                        ),
                        [label],
                    )
                    self.assertEqual(
                        vault.protected_digest(path, content, "daily-project"), sha(b"")
                    )
                    self.assertTrue(
                        vault._protected_bytes_match(path, content, changed, "daily-project")
                    )

        record_path, record_content, _record_label = classes[-1]
        with self.assertRaises(vault.KnowledgeError):
            vault._validate_patch(
                record_path,
                "daily-project",
                record_content,
                record_content,
                "patch",
            )
        with self.assertRaises(vault.KnowledgeError):
            vault._validate_patch(
                "Efforts/.scripts/helper.py", "daily-project", None, "source", "create"
            )
        self.assertEqual(
            vault.eligibility(record_path), (False, "sealed-daily-logs")
        )
        self.assertEqual(
            vault.eligibility("Efforts/.scripts/_state.json"),
            (False, "protected-path"),
        )

    def test_daily_project_manifest_requires_hubs_and_applies_multiple_classes(
        self,
    ) -> None:
        def note(title: str) -> str:
            return (
                "---\n"
                "type: project\n"
                f"title: {title}\n"
                "date: 2026-10-23\n"
                f"project: {title}\n"
                "tags: []\n"
                "aliases: []\n"
                "---\n"
                f"# {title}\n"
            )

        with temporary_workspace() as temporary:
            _project_root, _source_root, root, runtime = runtime_fixture(temporary)
            activity_path = "Efforts/On/NoHub/activity/26-W43.md"
            with vault.write_lease(runtime, "daily-project") as lease:
                missing_hub = manifest_for(
                    root,
                    lease,
                    "daily-project",
                    [
                        create_entry(
                            activity_path, note("Activity"), ["daily:project-activity"]
                        )
                    ],
                )
                with self.assertRaisesRegex(
                    vault.KnowledgeError, "existing project hub"
                ):
                    vault.apply_manifest(
                        root,
                        missing_hub,
                        ".gjc/evidence/daily-missing-hub-journal.json",
                        ".gjc/evidence/daily-missing-hub-receipt.json",
                        lease,
                    )

            hub_path = "Efforts/On/Herdr/_index.md"
            hub_before = (
                "---\n"
                "type: project\n"
                "title: Herdr\n"
                "date: 2026-10-23\n"
                "mention_30d: 1\n"
                "status: active\n"
                "---\n"
                "# Herdr\n"
                "<!-- project-tracking:start -->\n"
                "tracking old\n"
                "<!-- project-tracking:end -->\n"
                "\n## Weekly Log\nweekly old\n"
                "\n## Notes\nOwner prose.\n"
            )
            hub_after = vault.patch_frontmatter(
                hub_before,
                {"mention_30d": 2, "status": "maintained"},
            ).replace("tracking old", "tracking new").replace(
                "weekly old", "weekly new"
            )
            (root / hub_path).parent.mkdir(parents=True, exist_ok=True)
            (root / hub_path).write_text(hub_before, encoding="utf-8")
            state = json.dumps(
                {"cost_scope": "native", "status": {}, "costs": {}, "last_run": None}
            )
            project_entries = [
                patch_entry(
                    hub_path,
                    hub_before,
                    hub_after,
                    "daily-project",
                    [
                        "daily:project-metadata:mention_30d",
                        "daily:project-metadata:status",
                        "daily:project-tracking",
                        "daily:project-weekly-log",
                    ],
                ),
                create_entry(
                    "Efforts/_dashboard.md",
                    note("Dashboard"),
                    ["daily:project-dashboard"],
                ),
                create_entry(
                    "Efforts/_pending_changes.md",
                    note("Pending"),
                    ["daily:project-pending"],
                ),
                create_entry(
                    "Efforts/.scripts/_state.json",
                    state,
                    ["daily:project-notify-state"],
                ),
                create_entry(
                    "Efforts/On/Herdr/activity/26-W43.md",
                    note("Activity"),
                    ["daily:project-activity"],
                ),
                create_entry(
                    "Efforts/On/Herdr/decisions.md",
                    note("Decisions"),
                    ["daily:project-decisions"],
                ),
                create_entry(
                    "Calendar/Logs/Projects/Herdr/records/session-log/sessions-2026-10-23.md",
                    note("Session Record"),
                    ["daily:project-record"],
                ),
            ]
            with vault.write_lease(runtime, "daily-project") as lease:
                receipt = vault.apply_manifest(
                    root,
                    manifest_for(root, lease, "daily-project", project_entries),
                    ".gjc/evidence/daily-project-journal.json",
                    ".gjc/evidence/daily-project-receipt.json",
                    lease,
                )
            self.assertEqual(receipt["write_state"], "applied")
            for entry in project_entries:
                self.assertTrue((root / entry["path"]).is_file(), entry["path"])


if __name__ == "__main__":
    unittest.main()
