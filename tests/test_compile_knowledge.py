"""Contract tests for the Core-backed MOC-first topic compiler."""

from __future__ import annotations

import hashlib
import io
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence/test-evidence/knowledge/01a14d38-3828-738a-b68f-68b33aebb93f"
SCRATCH = EVIDENCE / "compile-tests"
COMPILE_PATH = ROOT / "oci-gajaeway/knowledge/vault-pipeline/compile.py"
FIXTURE_PATH = ROOT / "tests/fixtures/compile_knowledge.json"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


compiler = load_module("knowledge_compile_contract", COMPILE_PATH)
core = compiler._load_core()
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class CompileWorkspace:
    def __init__(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="compile-", dir=SCRATCH)
        self.base = Path(self.temporary.name)
        self.project = self.base / "project"
        self.source_root = self.project / "oci-gajaeway/knowledge"
        self.runtime = self.project / "var/knowledge/runtime"
        self.vault = self.base / "vault"
        self.source_root.mkdir(parents=True)
        (self.runtime / "state").mkdir(parents=True)
        self.vault.mkdir(parents=True)

        pinned = self.source_root / "pinned-source.txt"
        pinned.write_text("compiler fixture source\n", encoding="utf-8")
        install = {
            "schema": core.SCHEMA,
            "release": "compile-fixture-release",
            "project_root": str(self.project.resolve()),
            "source_root": str(self.source_root.resolve()),
            "vault": str(self.vault.resolve()),
            "db": str((self.runtime / "data/index.db").resolve()),
            "python": sys.executable,
            "files": {"pinned-source.txt": sha(pinned.read_bytes())},
            "sources": None,
        }
        (self.runtime / "install.json").write_text(
            json.dumps(install, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        release = {
            "schema": core.SCHEMA,
            "release": install["release"],
            "epoch": 1,
            "phase": "active",
            "manifest_sha256": core.install_manifest_sha256(install),
        }
        (self.runtime / "state/release.json").write_text(
            json.dumps(release, sort_keys=True), encoding="utf-8"
        )
        self.run_number = 0
        self.add_pair(FIXTURE["topic_path"], FIXTURE["source_path"], "Bridge")

    def add_pair(self, topic_path: str, source_path: str, title: str) -> None:
        topic_text = FIXTURE["topic_note"].replace("Bridge", title).replace(
            "a" * 64, core.input_digest([])
        )
        source_text = FIXTURE["source_note"].replace(FIXTURE["topic_path"], topic_path)
        source_text = source_text.replace("Bridge", title)
        topic_file = self.vault / topic_path
        source_file = self.vault / source_path
        topic_file.parent.mkdir(parents=True, exist_ok=True)
        source_file.parent.mkdir(parents=True, exist_ok=True)
        topic_file.write_text(topic_text, encoding="utf-8")
        source_file.write_text(source_text, encoding="utf-8")

    def lease(self):
        return core.write_lease(self.runtime, "compiler")

    def close(self) -> None:
        self.temporary.cleanup()

    def paths(self, name: str) -> tuple[str, str]:
        self.run_number += 1
        base = f".gjc/evidence/knowledge/compile-tests/{name}-{self.run_number}"
        return base + ".journal.json", base + ".receipt.json"

    def note(self, relative: str) -> Path:
        return self.vault / relative


class CompileKnowledgeTests(unittest.TestCase):
    def workspace(self) -> CompileWorkspace:
        value = CompileWorkspace()
        self.addCleanup(value.close)
        return value

    def answers(self, prepared: dict, summaries: dict[str, str] | None = None) -> dict:
        summaries = summaries or {}
        targets = []
        for target in prepared["targets"]:
            citation = target["source_refs"][0]
            current = summaries.get(target["path"], "The supported window is 37 minutes.")
            targets.append(
                {
                    "path": target["path"],
                    "current_markdown": f"{current} [C0001]\n",
                    "citations": [{"id": "C0001", "ref": citation}],
                }
            )
        return {
            "schema": core.SCHEMA,
            "prepared_sha256": compiler.prepared_sha256(prepared),
            "targets": targets,
        }

    def apply_answers(self, workspace: CompileWorkspace, lease, prepared, answers, name: str, skip=frozenset()):
        journal, receipt = workspace.paths(name)
        return compiler.apply(
            workspace.vault,
            lease,
            core,
            prepared,
            answers,
            journal,
            receipt,
            skip=skip,
        )

    def test_skipped_target_stays_unchanged_while_the_rest_apply(self) -> None:
        workspace = self.workspace()
        second_path = "Wiki/AI/Queue.md"
        second_source = "Resource/AI/26-10/261018_queue.md"
        workspace.add_pair(second_path, second_source, "Queue")
        workspace.note(second_source).write_text(
            workspace.note(second_source).read_text(encoding="utf-8").replace(
                "Wiki/Crypto/Bridge.md", second_path
            ),
            encoding="utf-8",
        )
        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
            answers = self.answers(prepared)
            skipped_before = workspace.note(second_path).read_bytes()
            result = self.apply_answers(
                workspace, lease, prepared, answers, "skip", skip={second_path}
            )
            stray = self.apply_answers(
                workspace, lease, prepared, answers, "stray", skip={"Wiki/AI/Missing.md"}
            )

        self.assertEqual(result["write_state"], "applied")
        self.assertEqual([entry["path"] for entry in result["files"]], [FIXTURE["topic_path"]])
        self.assertEqual(workspace.note(second_path).read_bytes(), skipped_before)
        self.assertEqual(stray["write_state"], "blocked")

    def test_first_compile_uses_only_managed_regions_and_no_history(self) -> None:
        workspace = self.workspace()
        target_path = FIXTURE["topic_path"]
        owner_text = workspace.note(target_path).read_text(encoding="utf-8")
        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
            self.assertEqual(set(prepared), {"schema", "release", "manifest_sha256", "targets"})
            target = prepared["targets"][0]
            self.assertEqual(set(target), {
                "path", "before_sha256", "owned_hash", "source_refs", "input_digest",
                "context_chunks", "omitted_refs",
            })
            self.assertEqual(compiler.freshness(workspace.vault, target_path, core), "uncompiled")
            answer = self.answers(prepared)
            result = self.apply_answers(workspace, lease, prepared, answer, "first")

        self.assertEqual(result["write_state"], "applied")
        updated = workspace.note(target_path).read_text(encoding="utf-8")
        self.assertIn("## Scope\nThis topic covers guarded bridge maintenance windows.\n", updated)
        self.assertIn("[C0001]", core.managed_blocks(updated)["current"]["content"])
        self.assertEqual(core.managed_blocks(updated)["history"]["content"], "")
        metadata, _body = core.parse_note(updated)
        self.assertEqual(metadata["type"], "topic")
        self.assertEqual(metadata["title"], "Bridge")
        self.assertEqual(metadata["compiled_from"], prepared["targets"][0]["source_refs"])
        self.assertNotEqual(updated, owner_text)

    def test_applied_receipt_is_named_after_its_run_id(self) -> None:
        workspace = self.workspace()
        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
            journal, receipt = workspace.paths("named")
            receipt = receipt.replace(".receipt.json", ".json")
            result = compiler.apply(workspace.vault, lease, core, prepared, self.answers(prepared), journal, receipt)
        self.assertEqual(result["write_state"], "applied")
        self.assertEqual(result["run_id"] + ".json", Path(receipt).name, "sync requires <run_id>.json")
        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
            journal, _receipt = workspace.paths("bad")
            blocked = compiler.apply(
                workspace.vault, lease, core, prepared, self.answers(prepared), journal,
                ".gjc/evidence/knowledge/compile-tests/not a run id.json",
            )
        self.assertEqual(blocked["write_state"], "blocked")

    def test_prepared_context_uses_core_projection_and_keeps_source_identity(self) -> None:
        workspace = self.workspace()
        source_path = FIXTURE["source_path"]
        source_file = workspace.note(source_path)
        source_text = source_file.read_text(encoding="utf-8").replace(
            "The maintenance window lasts 37 minutes.",
            "The maintenance window lasts 37 minutes. "
            "[[Efforts/On/Example/records/private-canary.md|PRIVATE_CANARY_LINK]]",
        ).replace(
            "source: https://example.invalid/bridge-maintenance",
            'source: "[[Efforts/On/Example/records/private-canary.md|PRIVATE_CANARY_METADATA]]"',
        )
        source_file.write_text(source_text, encoding="utf-8")
        private_path = workspace.note("Efforts/On/Example/records/private-canary.md")
        private_path.parent.mkdir(parents=True, exist_ok=True)
        private_path.write_text(
            "---\ntype: project\ntitle: Private canary\n---\n"
            "# Private canary\nPRIVATE_CANARY_BODY\n",
            encoding="utf-8",
        )
        evidence = next(
            section
            for section in core.sections(source_path, source_text)
            if section["role"] in {"authored", "source"}
            and "PRIVATE_CANARY_LINK" in section["text"]
        )
        original_ref = core.make_source_ref(
            workspace.vault, source_path, evidence["locator"]
        )

        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)

        target = next(
            item for item in prepared["targets"] if item["path"] == FIXTURE["topic_path"]
        )
        encoded = json.dumps(prepared, ensure_ascii=False)
        self.assertNotIn("PRIVATE_CANARY", encoded)
        self.assertNotIn("Efforts/On/Example/records/private-canary.md", encoded)
        ref = next(ref for ref in target["source_refs"] if ref["path"] == source_path)
        chunk = next(
            chunk
            for chunk in target["context_chunks"]
            if chunk.get("ref", {}).get("path") == source_path
        )
        self.assertEqual(compiler._identity(ref), compiler._identity(original_ref))
        self.assertEqual(ref["file_sha256"], original_ref["file_sha256"])
        self.assertEqual(chunk["ref"], ref)
        self.assertIn("The maintenance window lasts 37 minutes.", chunk["text"])
        self.assertIn("(reference omitted)", chunk["text"])

    def test_source_excluded_current_is_omitted_and_remains_regenerable(self) -> None:
        workspace = self.workspace()
        topic_path = FIXTURE["topic_path"]
        source_path = FIXTURE["source_path"]
        old_summary = "PRIVATE_OLD_CURRENT_SUMMARY [C0001]\n"
        new_summary = "Regenerated from remaining admitted topic evidence."

        with workspace.lease() as lease:
            initial = compiler.prepare(workspace.vault, lease, core)
            first = self.apply_answers(
                workspace,
                lease,
                initial,
                self.answers(initial, {topic_path: old_summary}),
                "initial-current",
            )
            self.assertEqual(first["write_state"], "applied")
            original_bytes = workspace.note(topic_path).read_bytes()
            original_text = original_bytes.decode("utf-8")
            original_metadata, _body = core.parse_note(original_text)
            original_blocks = core.managed_blocks(original_text)

            workspace.note(source_path).unlink()
            prepared = compiler.prepare(workspace.vault, lease, core)
            target = next(
                item for item in prepared["targets"] if item["path"] == topic_path
            )
            previous = next(
                chunk
                for chunk in target["context_chunks"]
                if chunk.get("kind") == "previous-current"
            )
            self.assertEqual(previous["text"], "")
            self.assertNotIn(old_summary, json.dumps(prepared, ensure_ascii=False))
            self.assertEqual(target["before_sha256"], sha(original_bytes))
            self.assertEqual(
                target["owned_hash"],
                compiler._owned_hash(original_metadata, original_blocks),
            )
            self.assertTrue(target["source_refs"])
            self.assertTrue(
                all(ref["path"] == topic_path for ref in target["source_refs"])
            )

            result = self.apply_answers(
                workspace,
                lease,
                prepared,
                self.answers(prepared, {topic_path: new_summary}),
                "regenerate-excluded-current",
            )
            updated = workspace.note(topic_path).read_text(encoding="utf-8")

        self.assertEqual(result["write_state"], "applied")
        self.assertIn(new_summary, core.managed_blocks(updated)["current"]["content"])
        self.assertNotIn(old_summary, core.managed_blocks(updated)["current"]["content"])

    def test_unchanged_replay_is_a_noop(self) -> None:
        workspace = self.workspace()
        target_path = FIXTURE["topic_path"]
        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
            first = self.apply_answers(
                workspace, lease, prepared, self.answers(prepared), "first"
            )
            self.assertEqual(first["write_state"], "applied")
            before = workspace.note(target_path).read_bytes()
            replay = compiler.prepare(workspace.vault, lease, core)
            self.assertEqual(compiler.freshness(workspace.vault, target_path, core), "current-inputs")
            result = self.apply_answers(
                workspace, lease, replay, self.answers(replay), "replay"
            )
            after = workspace.note(target_path).read_bytes()

        self.assertEqual(result["write_state"], "applied")
        self.assertEqual(result["files"], [])
        self.assertEqual(after, before)

    def test_edited_cited_section_stales_only_its_dependent_topic(self) -> None:
        workspace = self.workspace()
        second_path = "Wiki/AI/Queue.md"
        second_source = "Resource/AI/26-10/261018_queue.md"
        workspace.add_pair(second_path, second_source, "Queue")
        workspace.note(second_source).write_text(
            workspace.note(second_source).read_text(encoding="utf-8").replace(
                "Wiki/Crypto/Bridge.md", second_path
            ),
            encoding="utf-8",
        )
        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
            initial = self.apply_answers(
                workspace, lease, prepared, self.answers(prepared), "both"
            )
            self.assertEqual(initial["write_state"], "applied")
            workspace.note(FIXTURE["source_path"]).write_text(
                workspace.note(FIXTURE["source_path"])
                .read_text(encoding="utf-8")
                .replace("37 minutes", "42 minutes"),
                encoding="utf-8",
            )
            self.assertEqual(compiler.freshness(workspace.vault, FIXTURE["topic_path"], core), "stale")
            self.assertEqual(compiler.freshness(workspace.vault, second_path, core), "current-inputs")

    def test_regeneration_appends_exact_previous_summary_as_r000001(self) -> None:
        workspace = self.workspace()
        target_path = FIXTURE["topic_path"]
        with workspace.lease() as lease:
            first_prepared = compiler.prepare(workspace.vault, lease, core)
            first_answer = self.answers(
                first_prepared,
                {target_path: "The original maintenance window is 37 minutes."},
            )
            first = self.apply_answers(
                workspace, lease, first_prepared, first_answer, "first"
            )
            self.assertEqual(first["write_state"], "applied")
            before = workspace.note(target_path).read_text(encoding="utf-8")
            old_current = core.managed_blocks(before)["current"]["content"]
            old_metadata, _body = core.parse_note(before)

            source_path = FIXTURE["source_path"]
            workspace.note(source_path).write_text(
                workspace.note(source_path)
                .read_text(encoding="utf-8")
                .replace("37 minutes", "42 minutes"),
                encoding="utf-8",
            )
            prepared = compiler.prepare(workspace.vault, lease, core)
            answer = self.answers(
                prepared,
                {target_path: "The revised maintenance window is 42 minutes."},
            )
            result = self.apply_answers(workspace, lease, prepared, answer, "revise")
            self.assertEqual(result["write_state"], "applied")
            after = workspace.note(target_path).read_text(encoding="utf-8")

        history = core.managed_blocks(after)["history"]["content"]
        revisions = core._revision_entries(history)
        self.assertEqual(len(revisions), 1)
        self.assertEqual(revisions[0]["id"], "r000001")
        self.assertEqual(revisions[0]["summary"], old_current)
        self.assertEqual(
            revisions[0]["metadata"]["date_compiled"],
            compiler._json_value(old_metadata["date_compiled"]),
        )
        self.assertEqual(revisions[0]["metadata"]["input_digest"], old_metadata["input_digest"])
        self.assertEqual(revisions[0]["metadata"]["summary_hash"], sha(old_current.encode("utf-8")))
        self.assertEqual(revisions[0]["metadata"]["compiled_from"], old_metadata["compiled_from"])

    def test_omitted_refs_block_the_target(self) -> None:
        workspace = self.workspace()
        source_path = FIXTURE["source_path"]
        original_resolver = core.resolve_source_ref

        def omit_source(root, ref):
            if ref["path"] == source_path:
                return {"resolution": "revision-unavailable", "text": None, "section_sha256": ref["section_sha256"]}
            return original_resolver(root, ref)

        with workspace.lease() as lease:
            with mock.patch.object(core, "resolve_source_ref", side_effect=omit_source):
                prepared = compiler.prepare(workspace.vault, lease, core)
                self.assertTrue(prepared["targets"][0]["omitted_refs"])
                self.assertEqual(
                    compiler.freshness(workspace.vault, FIXTURE["topic_path"], core),
                    "blocked",
                )
                before = workspace.note(FIXTURE["topic_path"]).read_bytes()
                result = self.apply_answers(
                    workspace, lease, prepared, self.answers(prepared), "omitted"
                )
                after = workspace.note(FIXTURE["topic_path"]).read_bytes()

        self.assertEqual(result["write_state"], "blocked")
        self.assertEqual(after, before)

    def test_citation_id_missing_from_markdown_blocks(self) -> None:
        workspace = self.workspace()
        target_path = FIXTURE["topic_path"]
        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
            answer = self.answers(prepared)
            answer["targets"][0]["current_markdown"] = "A summary without the citation.\n"
            before = workspace.note(target_path).read_bytes()
            result = self.apply_answers(workspace, lease, prepared, answer, "missing-id")
            after = workspace.note(target_path).read_bytes()

        self.assertEqual(result["write_state"], "blocked")
        self.assertEqual(after, before)

    def test_wrong_prepared_sha256_blocks(self) -> None:
        workspace = self.workspace()
        target_path = FIXTURE["topic_path"]
        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
            answer = self.answers(prepared)
            answer["prepared_sha256"] = "0" * 64
            before = workspace.note(target_path).read_bytes()
            result = self.apply_answers(workspace, lease, prepared, answer, "wrong-sha")
            after = workspace.note(target_path).read_bytes()

        self.assertEqual(result["write_state"], "blocked")
        self.assertEqual(after, before)

    def test_citation_ref_must_match_its_prepared_id(self) -> None:
        workspace = self.workspace()
        target_path = FIXTURE["topic_path"]
        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
            answer = self.answers(prepared)
            answer["targets"][0]["citations"][0]["ref"]["section_sha256"] = "0" * 64
            before = workspace.note(target_path).read_bytes()
            result = self.apply_answers(workspace, lease, prepared, answer, "wrong-citation")
            after = workspace.note(target_path).read_bytes()

        self.assertEqual(result["write_state"], "blocked")
        self.assertEqual(after, before)

    def test_source_edit_after_prepare_blocks_all_target_writes(self) -> None:
        workspace = self.workspace()
        target_path = FIXTURE["topic_path"]
        source_path = FIXTURE["source_path"]
        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
            answers = self.answers(prepared)
            before = workspace.note(target_path).read_bytes()
            workspace.note(source_path).write_text(
                workspace.note(source_path)
                .read_text(encoding="utf-8")
                .replace("37 minutes", "42 minutes"),
                encoding="utf-8",
            )
            result = self.apply_answers(workspace, lease, prepared, answers, "source-edit")
            after = workspace.note(target_path).read_bytes()

        self.assertEqual(result["write_state"], "blocked")
        self.assertEqual(after, before)

    def test_concurrent_target_edit_blocks_the_entire_batch(self) -> None:
        workspace = self.workspace()
        second_path = "Wiki/AI/Queue.md"
        second_source = "Resource/AI/26-10/261018_queue.md"
        workspace.add_pair(second_path, second_source, "Queue")
        workspace.note(second_source).write_text(
            workspace.note(second_source).read_text(encoding="utf-8").replace(
                "Wiki/Crypto/Bridge.md", second_path
            ),
            encoding="utf-8",
        )
        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
            answers = self.answers(prepared)
            paths = [target["path"] for target in prepared["targets"]]
            concurrent_path = workspace.note(paths[0])
            untouched_path = workspace.note(paths[1])
            untouched_before = untouched_path.read_bytes()
            concurrent_path.write_text(
                concurrent_path.read_text(encoding="utf-8") + "\nOwner edit during preparation.\n",
                encoding="utf-8",
            )
            concurrent_after = concurrent_path.read_bytes()
            result = self.apply_answers(workspace, lease, prepared, answers, "concurrent")

        self.assertEqual(result["write_state"], "blocked")
        self.assertEqual(concurrent_path.read_bytes(), concurrent_after)
        self.assertEqual(untouched_path.read_bytes(), untouched_before)

    def test_generated_history_is_never_primary_evidence(self) -> None:
        workspace = self.workspace()
        old_path = "Wiki/Development/Old.md"
        old_summary = "Generated history text must not become primary evidence.\n"
        old_note = (
            "---\ntype: topic\ntitle: Old\ndate: 2026-10-18\naliases: []\ntags: []\n"
            "mocs: []\nprojects: []\ndate_compiled: 2026-10-18\ncompiled_from: []\n"
            f"summary_hash: {sha(old_summary.encode('utf-8'))}\ninput_digest: {'c' * 64}\n"
            "topics:\n  - Wiki/Crypto/Bridge.md\n---\n# Old\n\n"
            "## Evidence\nAn authored bridge inspection reports a 37-minute window.\n\n"
            "<!-- knowledge:current:start -->\n"
            + old_summary
            + "<!-- knowledge:current:end -->\n"
            "<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n"
        )
        old_file = workspace.note(old_path)
        old_file.parent.mkdir(parents=True, exist_ok=True)
        old_file.write_text(old_note, encoding="utf-8")

        with workspace.lease() as lease:
            prepared = compiler.prepare(workspace.vault, lease, core)
        target = next(item for item in prepared["targets"] if item["path"] == FIXTURE["topic_path"])
        serialized = json.dumps(target, ensure_ascii=False)
        self.assertNotIn("Generated history text must not become primary evidence.", serialized)
        self.assertTrue(
            all(ref["locator"]["kind"] != "history" for ref in target["source_refs"])
        )
        self.assertTrue(
            all("history" not in chunk.get("kind", "") for chunk in target["context_chunks"])
        )

    def test_cli_refuses_to_run_without_a_runtime_lease(self) -> None:
        workspace = self.workspace()
        output = workspace.base / "prepared.json"
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {"KNOWLEDGE_RUNTIME": ""}):
            with redirect_stderr(stderr):
                status = compiler.main(["prepare", "--out", str(output)])

        self.assertEqual(status, 2)
        self.assertFalse(output.exists())
        self.assertIn("runtime path is required", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
