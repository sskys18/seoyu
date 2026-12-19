"""End-to-end local regression for the guarded knowledge stack."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import unittest

import test_index_knowledge as fixtures


ROOT = Path(__file__).resolve().parents[1]
COMPILE_FIXTURE = json.loads(
    (ROOT / "tests/fixtures/compile_knowledge.json").read_text(encoding="utf-8")
)
COMPILE_FIXTURE["topic_path"] = "Atlas/Notes/Crypto/Bridge.md"
COMPILE_FIXTURE["source_path"] = "Atlas/Sources/crypto/26-10/261018_bridge.md"
COMPILE_FIXTURE["topic_note"] = COMPILE_FIXTURE["topic_note"].replace(
    "MOC/크립토.md", "Atlas/Maps/크립토.md"
)
_SOURCE_COPIES = {
    "knowledge.py": ROOT / "oci-gajaeway/knowledge/knowledge.py",
    "vault-pipeline/compile.py": ROOT / "oci-gajaeway/knowledge/vault-pipeline/compile.py",
    "research-index/index.py": ROOT / "oci-gajaeway/knowledge/research-index/index.py",
    "research-index/search.py": ROOT / "oci-gajaeway/knowledge/research-index/search.py",
}


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


launcher = _load_module("_knowledge_stack_launcher", ROOT / "oci-gajaeway/knowledge/knowledge.py")
site_exporter = _load_module("_knowledge_stack_site_exporter", ROOT / "site/vault_export.py")


def _install_sources(workspace) -> None:
    install_path = workspace.runtime / "install.json"
    install = json.loads(install_path.read_text(encoding="utf-8"))
    for relative, source in _SOURCE_COPIES.items():
        target = workspace.source_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        data = source.read_bytes()
        target.write_bytes(data)
        install["files"][relative] = hashlib.sha256(data).hexdigest()
    install_path.write_text(
        json.dumps(install, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    release_path = workspace.runtime / "state/release.json"
    release = json.loads(release_path.read_text(encoding="utf-8"))
    release["manifest_sha256"] = fixtures.canonical_digest(install)
    release_path.write_text(
        json.dumps(release, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )


def _invoke(workspace, argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = launcher.main(argv, runtime=str(workspace.runtime))
    return code, stdout.getvalue(), stderr.getvalue()


def _evidence_path(workspace, name: str) -> Path:
    path = workspace.project_root / ".gjc/evidence/knowledge/stack" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _capture_manifest(workspace) -> tuple[dict, str]:
    relative = COMPILE_FIXTURE["source_path"]
    topic_path = COMPILE_FIXTURE["topic_path"]
    content = (
        "---\n"
        "type: capture\n"
        "title: Bridge maintenance\n"
        "date: 2026-10-18\n"
        "aliases: []\n"
        "tags: [crypto/bridge]\n"
        f"topics:\n  - {topic_path}\n"
        "source: https://example.invalid/bridge-maintenance\n"
        "origin: fixture/knowledge-stack\n"
        "kind: article\n"
        "tickers: []\n"
        "links: []\n"
        "importance: normal\n"
        "---\n"
        "# Bridge maintenance\n\n"
        "## Evidence\n"
        "The maintenance window lasts 37 minutes.\n"
    )
    install = json.loads(
        (workspace.runtime / "install.json").read_text(encoding="utf-8")
    )
    manifest = {
        "schema": fixtures.core.SCHEMA,
        "release": install["release"],
        "run_id": "knowledge-stack-capture",
        "root": str(workspace.vault.resolve()),
        "baseline": fixtures.core._git_head(workspace.vault),
        "writer": "capture",
        "files": [
            {
                "path": relative,
                "operation": "create",
                "regions": ["capture:create"],
                "before_sha256": None,
                "after_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "protected_sha256": None,
                "content": content,
            }
        ],
        "moves": [],
        "conflicts": [],
    }
    return manifest, relative


def _navigation_notes(workspace) -> None:
    workspace.note(
        "Atlas/Maps/Home.md",
        "---\ntype: index\ntitle: Home\naliases: []\ntags: []\n---\n"
        "# Home\n\n"
        "Start with [[Atlas/Maps/크립토]] and [[Atlas/Notes/Crypto/Bridge]].\n\n"
        "[[Atlas/Notes/Leaky|STACK_CANARY_DENIED_LINK]]\n"
        "[[Efforts/On/Work/records/Decision|STACK_CANARY_DENIED_PATH]]\n",
    )
    workspace.note(
        "Atlas/Maps/크립토.md",
        "---\ntype: moc\ntitle: Crypto\naliases: []\ntags: []\n---\n"
        "# Crypto\n\n[[Atlas/Notes/Crypto/Bridge]]\n",
    )


def _add_denied_canaries(workspace) -> tuple[str, ...]:
    canaries = (
        "STACK_CANARY_API_SECRET_89ab",
        "STACK_CANARY_SECRET_TITLE",
        "STACK_CANARY_SECRET_ALIAS",
        "STACK_CANARY_SECRET_TAG",
        "STACK_CANARY_DENIED_LINK",
        "STACK_CANARY_DENIED_PATH",
        "STACK_CANARY_RUNTIME_EVIDENCE",
        "STACK_CANARY_SEALED_TRACKING",
    )
    workspace.note(
        "Atlas/Notes/Leaky.md",
        "---\ntype: topic\ntitle: STACK_CANARY_SECRET_TITLE\n"
        "aliases: [STACK_CANARY_SECRET_ALIAS]\n"
        "tags: [STACK_CANARY_SECRET_TAG]\n---\n"
        'api_key: "STACK_CANARY_API_SECRET_89ab"\n',
    )
    workspace.note(".gjc/evidence/runtime.md", "STACK_CANARY_RUNTIME_EVIDENCE\n")
    workspace.note(
        "Efforts/On/Work/records/Decision.md",
        "---\ntype: project\ntitle: Private decision\n---\n"
        "STACK_CANARY_DENIED_PATH\n",
    )
    workspace.note(
        "Efforts/On/Work/_index.md",
        "---\ntype: project\ntitle: Work\naliases: []\ntags: []\n---\n"
        "# Work\n\nOrdinary work context.\n\n"
        "## Tracking\n"
        "<!-- knowledge:sealed:start -->\n"
        "STACK_CANARY_SEALED_TRACKING\n"
        "<!-- knowledge:sealed:end -->\n",
    )
    return canaries


def _export_site(workspace, output_name: str = "site-content") -> Path:
    output = workspace.base / output_name
    site_exporter.export(
        workspace.vault.resolve(),
        (ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py").resolve(),
        output.resolve(),
    )
    return output


def _export_payload(output: Path) -> bytes:
    payload = bytearray()
    for path in sorted(item for item in output.rglob("*") if item.is_file()):
        payload.extend(path.relative_to(output).as_posix().encode("utf-8"))
        payload.extend(b"\n")
        payload.extend(path.read_bytes())
        payload.extend(b"\n")
    return bytes(payload)


class KnowledgeStackTests(unittest.TestCase):
    def workspace(self):
        workspace = fixtures.IndexWorkspace()
        self.addCleanup(workspace.close)
        _install_sources(workspace)
        return workspace

    def test_capture_compile_search_and_site_export_share_one_policy(self) -> None:
        workspace = self.workspace()
        topic_text = COMPILE_FIXTURE["topic_note"].replace(
            "a" * 64, fixtures.core.input_digest([])
        )
        workspace.note(COMPILE_FIXTURE["topic_path"], topic_text)
        _navigation_notes(workspace)
        canaries = _add_denied_canaries(workspace)

        manifest, capture_path = _capture_manifest(workspace)
        manifest_path = _evidence_path(workspace, "capture-manifest.json")
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        code, output, error = _invoke(
            workspace,
            [
                "apply",
                "--writer",
                "capture",
                "--manifest",
                str(manifest_path),
                "--journal",
                ".gjc/evidence/knowledge/stack/capture.journal.json",
                "--receipt",
                ".gjc/evidence/knowledge/stack/capture.receipt.json",
            ],
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["write_state"], "applied")

        code, output, error = _invoke(workspace, ["refresh", "--json"])
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["status"], "refreshed")

        code, output, error = _invoke(
            workspace,
            [
                "search",
                "evidence",
                "maintenance window lasts 37 minutes",
                "--json",
            ],
        )
        self.assertEqual((code, error), (0, ""))
        captured = next(
            row for row in json.loads(output)["results"] if row["path"] == capture_path
        )
        self.assertEqual(captured["type"], "capture")
        source_ref = captured["source_ref"]
        self.assertTrue(fixtures.core._valid_source_ref(source_ref))
        self.assertEqual(source_ref["document_id"], f"vault:{capture_path}")
        self.assertEqual(source_ref["path"], capture_path)
        self.assertEqual(source_ref["locator"]["kind"], "authored-section")

        prepared_path = _evidence_path(workspace, "prepared.json")
        code, output, error = _invoke(
            workspace, ["prepare", "--out", str(prepared_path)]
        )
        self.assertEqual((code, error), (0, ""))
        prepared = json.loads(output)
        self.assertEqual(
            [target["path"] for target in prepared["targets"]],
            [COMPILE_FIXTURE["topic_path"]],
        )
        target = prepared["targets"][0]
        citation = next(
            ref for ref in target["source_refs"] if ref["path"] == capture_path
        )
        citation_id = f"C{target['source_refs'].index(citation) + 1:04d}"
        self.assertTrue(fixtures.core._valid_source_ref(citation))

        _runtime_path, modules = launcher._load_checked_modules(str(workspace.runtime))
        answers = {
            "schema": prepared["schema"],
            "prepared_sha256": modules["compile"].prepared_sha256(prepared),
            "targets": [
                {
                    "path": target["path"],
                    "current_markdown": (
                        f"Bridge maintenance requires a 37-minute window. [{citation_id}]\n"
                    ),
                    "citations": [{"id": citation_id, "ref": citation}],
                }
            ],
        }
        answers_path = _evidence_path(workspace, "answers.json")
        answers_path.write_text(
            json.dumps(answers, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        code, output, error = _invoke(
            workspace,
            [
                "compile-apply",
                "--prepared",
                str(prepared_path),
                "--answers",
                str(answers_path),
                "--receipt",
                ".gjc/evidence/knowledge/stack/compile.receipt.json",
            ],
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["write_state"], "applied")

        code, output, error = _invoke(
            workspace,
            [
                "search",
                "overview",
                "Bridge maintenance requires a 37-minute window",
                "--json",
            ],
        )
        self.assertEqual((code, error), (0, ""))
        topic = next(
            row
            for row in json.loads(output)["results"]
            if row["path"] == COMPILE_FIXTURE["topic_path"]
        )
        self.assertEqual(topic["type"], "topic")
        self.assertEqual(topic["role"], "summary")
        # retrieval reports fresh once the recorded snapshot of the compiled inputs still matches the corpus
        self.assertEqual(topic["freshness"], "fresh")
        self.assertIn(f"vault:{capture_path}", topic["corroboration_ids"])

        output_root = _export_site(workspace)
        self.assertTrue((output_root / "index.md").is_file())
        self.assertIn(
            "# Home", (output_root / "index.md").read_text(encoding="utf-8")
        )
        self.assertTrue((output_root / "Atlas/Maps/크립토.md").is_file())
        self.assertIn(
            "[[Atlas/Notes/Crypto/Bridge]]",
            (output_root / "Atlas/Maps/크립토.md").read_text(encoding="utf-8"),
        )
        self.assertTrue(
            (output_root / COMPILE_FIXTURE["topic_path"]).is_file()
        )
        payload = _export_payload(output_root)
        for canary in canaries:
            self.assertNotIn(canary.encode("utf-8"), payload)


if __name__ == "__main__":
    unittest.main()
