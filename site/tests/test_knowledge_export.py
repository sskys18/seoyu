from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "knowledge_export.json"
EXPORTER = ROOT / "site" / "vault_export.py"
PREPROCESSOR = ROOT / "site" / "prep_content.py"
CORE = ROOT / "oci-gajaeway" / "knowledge" / "vault-pipeline" / "vault.py"
SCRATCH = (
    ROOT
    / ".gjc"
    / "evidence"
    / "knowledge"
    / "01a14d38-3828-738a-b68f-68b33aebb93f"
    / "site-export-tests"
)


class KnowledgeExportTests(unittest.TestCase):
    @contextmanager
    def fixture_tree(self) -> Iterator[tuple[Path, Path, Path, dict[str, object]]]:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="export-", dir=SCRATCH) as temporary:
            root = Path(temporary)
            vault = root / "vault"
            output = root / "content"
            cwd = root / "cwd"
            cwd.mkdir()
            fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
            for entry in fixture["files"]:
                path = vault.joinpath(*Path(entry["path"]).parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                payload = entry.get("text", entry.get("bytes", ""))
                path.write_bytes(payload.encode("utf-8"))
            yield root, vault, output, fixture

    def run_export(self, vault: Path, output: Path, cwd: Path) -> str:
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(EXPORTER),
                "--vault",
                str(vault),
                "--core",
                str(CORE),
                "--output",
                str(output),
            ],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        diagnostics = result.stderr
        result = subprocess.run(
            [sys.executable, "-B", str(PREPROCESSOR), str(output)],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return diagnostics

    def test_excludes_denied_paths_labels_and_sealed_regions(self) -> None:
        with self.fixture_tree() as (_root, vault, output, fixture):
            diagnostics = self.run_export(vault, output, output.parent / "cwd")
            self.assertIn("attachment-content-unadmitted", diagnostics)
            self.assertIn("attachment-not-embedded", diagnostics)
            exported = sorted(path for path in output.rglob("*") if path.is_file())
            payloads = [
                (path.relative_to(output).as_posix(), path.read_bytes())
                for path in exported
            ]
            self.assertTrue(payloads)
            for canary in fixture["canaries"]:
                encoded = canary.encode("utf-8")
                for relative, payload in payloads:
                    self.assertNotIn(
                        encoded, relative.encode("utf-8") + b"\n" + payload
                    )

            self.assertFalse((output / "Atlas/Maps/Home.md").exists())
            self.assertTrue((output / "index.md").is_file())
            self.assertFalse((output / "Atlas/Notes/Leaky.md").exists())
            self.assertFalse((output / "Efforts/On/Example/records").exists())
            self.assertFalse((output / "Calendar/Logs").exists())
            self.assertFalse((output / ".gjc").exists())
            self.assertFalse((output / ".git").exists())
            self.assertFalse((output / ".trash").exists())
            self.assertFalse((output / "templates").exists())
            self.assertFalse((output / "_workspace").exists())
            self.assertFalse((output / "Atlas/Sources/notes.txt").exists())
            self.assertFalse((output / "Atlas/Sources/orphan.png").exists())

    def test_admitted_attachments_publish_only_when_an_exported_note_references_them(self) -> None:
        from docx import Document

        with self.fixture_tree() as (_root, vault, output, _fixture):
            (vault / "Atlas/Sources/brief.txt").write_text("Plain brief text\n", encoding="utf-8")
            (vault / "Atlas/Sources/unlinked.txt").write_text("Nobody links this\n", encoding="utf-8")
            document = Document()
            document.add_paragraph("Strategy outline")
            document.save(str(vault / "Atlas/Sources/plan.docx"))
            (vault / "Atlas/Sources/Attachments.md").write_text(
                "---\ntype: resource\ntitle: Attachments\ndate: 2026-10-21\naliases: []\ntags: []\n---\n"
                "# Attachments\n\nSee [[Atlas/Sources/brief.txt]] and ![[Atlas/Sources/plan.docx]] and [[Atlas/Sources/notes.txt]].\n",
                encoding="utf-8",
            )
            diagnostics = self.run_export(vault, output, output.parent / "cwd")
            self.assertEqual((output / "Atlas/Sources/brief.txt").read_text(encoding="utf-8"), "Plain brief text\n")
            self.assertTrue((output / "Atlas/Sources/plan.docx").is_file())
            self.assertFalse((output / "Atlas/Sources/unlinked.txt").exists())
            self.assertFalse((output / "Atlas/Sources/notes.txt").exists(), "a link never authorizes a refused attachment")
            self.assertIn("Atlas/Sources/notes.txt: attachment-content-unadmitted", diagnostics)
            self.assertIn("Atlas/Sources/unlinked.txt: attachment-not-embedded", diagnostics)

    def test_linked_image_publishes_and_unreferenced_image_does_not(self) -> None:
        with self.fixture_tree() as (_root, vault, output, _fixture):
            (vault / "Atlas/Sources/linked.png").write_bytes(b"LINKED_IMAGE_BYTES")
            (vault / "Atlas/Sources/Gallery.md").write_text(
                "---\ntype: resource\ntitle: Gallery\ndate: 2026-10-21\naliases: []\ntags: []\n---\n"
                "# Gallery\n\nOpen [[Atlas/Sources/linked.png]].\n",
                encoding="utf-8",
            )
            self.run_export(vault, output, output.parent / "cwd")
            self.assertEqual((output / "Atlas/Sources/linked.png").read_bytes(), b"LINKED_IMAGE_BYTES")
            self.assertFalse((output / "Atlas/Sources/orphan.png").exists())

    def test_note_without_frontmatter_exports_valid_frontmatter(self) -> None:
        with self.fixture_tree() as (_root, vault, output, _fixture):
            (vault / "Atlas/Notes/plain.md").write_text("# Plain Note\n\nBody text.\n", encoding="utf-8")
            self.run_export(vault, output, output.parent / "cwd")
            exported = (output / "Atlas/Notes/plain.md").read_text(encoding="utf-8")
            self.assertTrue(exported.startswith("---\n"))
            frontmatter = exported.split("---\n", 2)[1]
            self.assertNotIn("{}", frontmatter)
            import yaml

            self.assertEqual(yaml.safe_load(frontmatter), {"title": "Plain Note"})

    def test_credential_note_is_absent_from_export_and_home_index(self) -> None:
        canaries = (
            "STACK_CANARY_API_SECRET_89ab",
            "STACK_CANARY_SECRET_TITLE",
            "STACK_CANARY_SECRET_ALIAS",
            "STACK_CANARY_SECRET_TAG",
            "STACK_CANARY_DENIED_LINK",
        )
        with self.fixture_tree() as (_root, vault, output, _fixture):
            leaky = vault / "Atlas/Notes/Leaky.md"
            leaky.write_text(
                "---\ntype: topic\ntitle: STACK_CANARY_SECRET_TITLE\n"
                "aliases: [STACK_CANARY_SECRET_ALIAS]\n"
                "tags: [STACK_CANARY_SECRET_TAG]\n---\n"
                'api_key: "STACK_CANARY_API_SECRET_89ab"\n',
                encoding="utf-8",
            )
            self.run_export(vault, output, output.parent / "cwd")

            exported = sorted(path for path in output.rglob("*") if path.is_file())
            listing = "\n".join(path.relative_to(output).as_posix() for path in exported)
            payload = b"\n".join(path.read_bytes() for path in exported).decode(
                "utf-8", errors="replace"
            )
            self.assertNotIn("Atlas/Notes/Leaky.md", listing)
            self.assertFalse((output / "Atlas/Notes/Leaky.md").exists())
            home_index = (output / "index.md").read_text(encoding="utf-8")
            self.assertNotIn("Atlas/Notes/Leaky", home_index)
            for canary in canaries:
                self.assertNotIn(canary, listing)
                self.assertNotIn(canary, payload)

    def test_transition_notes_and_their_links_are_published(self) -> None:
        with self.fixture_tree() as (_root, vault, output, _fixture):
            draft = vault / "Efforts/Ongoing/Career/Toss/draft.md"
            draft.parent.mkdir(parents=True)
            draft.write_text("---\ntype: note\ntitle: Toss draft\n---\nRESUME_BODY\n", encoding="utf-8")
            capture = vault / "Atlas/Sources/career/Posting.md"
            capture.parent.mkdir(parents=True)
            capture.write_text(
                "---\ntype: note\ntitle: Toss posting\n---\nPOSTING_BODY\n\n"
                "## 지원 자료\n\n- Toss: [[Efforts/Ongoing/Career/Toss/draft|draft]]\n",
                encoding="utf-8",
            )
            self.run_export(vault, output, output.parent / "cwd")
            self.assertIn("RESUME_BODY", (output / "Efforts/Ongoing/Career/Toss/draft.md").read_text(encoding="utf-8"))
            posting = (output / "Atlas/Sources/career/Posting.md").read_text(encoding="utf-8")
            self.assertIn("[[Efforts/Ongoing/Career/Toss/draft|draft]]", posting)

    def test_home_mocs_work_attachments_and_preprocessing(self) -> None:
        with self.fixture_tree() as (_root, vault, output, _fixture):
            stale = output / "Efforts/On/Example/records/stale.md"
            stale.parent.mkdir(parents=True)
            stale.write_text("stale private content", encoding="utf-8")
            (output / "Atlas/Maps").mkdir(parents=True)
            (output / "Atlas/Maps/Unexpected.md").write_text(
                "stale", encoding="utf-8"
            )

            self.run_export(vault, output, output.parent / "cwd")
            self.assertFalse(stale.exists())
            self.assertFalse((output / "Atlas/Maps/Unexpected.md").exists())

            home = (output / "index.md").read_text(encoding="utf-8")
            self.assertIn("title: Knowledge Home", home)
            self.assertIn("# Home", home)
            self.assertIn("[[Atlas/Maps/크립토]]", home)
            self.assertIn("[[Atlas/Maps/회사_블록웨이브]]", home)
            self.assertIn("[[Atlas/Maps/크립토#전략|Crypto strategy]]", home)
            self.assertIn("[[Atlas/Maps/AI]]", home)
            self.assertIn("[[Atlas/Maps/학습]]", home)
            self.assertFalse((output / "Atlas/Maps/매크로.md").exists())

            for name in (
                "회사_블록웨이브",
                "프로젝트_인덱스",
                "크립토_전략",
                "크립토",
                "커리어",
                "생활",
                "개발_참고",
                "AI",
                "학습",
            ):
                self.assertTrue((output / "Atlas/Maps" / f"{name}.md").is_file())

            work = (output / "Efforts/On/Current Work.md").read_text(
                encoding="utf-8"
            )
            career = (output / "Efforts/Ongoing/Career/Promotion.md").read_text(
                encoding="utf-8"
            )
            self.assertIn("Ordinary work content remains eligible.", work)
            self.assertIn("A separate authored decision remains visible.", work)
            self.assertIn("# Promotion Draft", career)
            self.assertIn("Career notes remain eligible.", career)

            markets = (output / "Atlas/Notes/Markets.md").read_text(encoding="utf-8")
            self.assertIn(r"\$BTC", markets)
            self.assertIn("$$x^2$$", markets)
            self.assertIn(
                b"ALLOWED_IMAGE_BYTES",
                (output / "Atlas/Sources/chart.png").read_bytes(),
            )
            self.assertFalse((output / "Efforts/On/Example/records/private.png").exists())
            self.assertFalse((output / "Atlas/Sources/secret-token.png").exists())
            month_index = (output / "Calendar/Daily/26-10/index.md").read_text(
                encoding="utf-8"
            )
            self.assertIn('title: "2026.10"', month_index)

    def test_corpus_projection_is_reused_for_same_inputs_and_redone_when_a_note_changes(self) -> None:
        import importlib.util

        def load(name: str, path: Path):
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            return module

        core = load("knowledge_vault_memo_test", CORE)
        exporter = load("gen_home_memo_test", EXPORTER)
        with self.fixture_tree() as (_root, vault, _output, _fixture):
            calls = []
            original = core.project_document
            core.project_document = lambda *args: calls.append(args[0]) or original(*args)
            notes, images, _excluded = exporter._read_vault(core, vault)
            first = exporter._project_notes(core, notes, images)
            projected = len(calls)
            self.assertGreater(projected, 0)

            notes, images, _excluded = exporter._read_vault(core, vault)
            self.assertIs(exporter._project_notes(core, notes, images), first)
            self.assertEqual(len(calls), projected)

            home = vault / "Atlas/Maps/Home.md"
            home.write_text(home.read_text(encoding="utf-8") + "\nAdded line.\n", encoding="utf-8")
            notes, images, _excluded = exporter._read_vault(core, vault)
            changed = exporter._project_notes(core, notes, images)
            self.assertGreater(len(calls), projected)
            self.assertIn("Added line.", "".join(row["text"] for row in changed[0]["Atlas/Maps/Home.md"]["sections"]))


if __name__ == "__main__":
    unittest.main()
