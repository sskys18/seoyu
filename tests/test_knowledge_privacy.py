"""Privacy regressions across retrieval, compilation, and Quartz export."""

from __future__ import annotations

import contextlib
import io
import json
import unittest

import test_knowledge_stack as stack


COMPILE_FIXTURE = stack.COMPILE_FIXTURE
CANARIES = (
    "PRIVACY_CANARY_API_SECRET_VALUE_7841",
    "PRIVACY_CANARY_SECRET_TITLE",
    "PRIVACY_CANARY_SECRET_ALIAS",
    "PRIVACY_CANARY_SECRET_TAG",
    "PRIVACY_CANARY_RAW_RUNTIME",
    "PRIVACY_CANARY_SEALED_REGION",
    "PRIVACY_CANARY_DENIED_PATH",
    "PRIVACY_CANARY_DENIED_TITLE",
    "PRIVACY_CANARY_DENIED_ALIAS",
    "PRIVACY_CANARY_DENIED_TAG",
    "PRIVACY_CANARY_DENIED_LINK_LABEL",
)


class KnowledgePrivacyTests(unittest.TestCase):
    def workspace(self):
        workspace = stack.fixtures.IndexWorkspace()
        self.addCleanup(workspace.close)
        stack._install_sources(workspace)
        return workspace

    def add_canary_corpus(self, workspace) -> None:
        topic_path = COMPILE_FIXTURE["topic_path"]
        topic_text = COMPILE_FIXTURE["topic_note"].replace(
            "a" * 64, stack.fixtures.core.input_digest([])
        )
        topic_text = topic_text.replace(
            "## Scope\nThis topic covers guarded bridge maintenance windows.\n",
            "## Scope\nThis topic covers guarded bridge maintenance windows.\n\n"
            "## Tracking\n"
            "<!-- knowledge:sealed:start -->\n"
            "PRIVACY_CANARY_SEALED_REGION\n"
            "<!-- knowledge:sealed:end -->\n",
        )
        workspace.note(topic_path, topic_text)
        workspace.note(
            "Atlas/Maps/Home.md",
            "---\ntype: index\ntitle: Home\naliases: []\ntags: []\n---\n"
            "# Home\n\n[[Atlas/Maps/크립토]]\n[[Atlas/Notes/Crypto/Bridge]]\n"
            "[[Atlas/Sources/crypto/26-10/261018_secrets|"
            "PRIVACY_CANARY_DENIED_LINK_LABEL]]\n"
            "[[Efforts/On/Work/records/PRIVACY_CANARY_DENIED_PATH|"
            "PRIVACY_CANARY_DENIED_LINK_LABEL]]\n",
        )
        workspace.note(
            "Atlas/Maps/크립토.md",
            "---\ntype: moc\ntitle: Crypto\naliases: []\ntags: []\n---\n"
            "# Crypto\n\n[[Atlas/Notes/Crypto/Bridge]]\n",
        )
        workspace.note(
            "Atlas/Sources/crypto/26-10/261018_privacy.md",
            "---\n"
            "type: capture\n"
            "title: Privacy fixture source\n"
            "date: 2026-10-18\n"
            "aliases: []\n"
            "tags: []\n"
            "topics:\n  - Atlas/Notes/Crypto/Bridge.md\n"
            "source: https://example.invalid/privacy-fixture\n"
            "origin: fixture/privacy\n"
            "kind: article\n"
            "tickers: []\n"
            "links: []\n"
            "importance: normal\n"
            "---\n"
            "# Privacy fixture source\n\n"
            "## Evidence\nA visible corroborator is safe to include.\n\n"
            "<!-- knowledge:sealed:start -->\n"
            "PRIVACY_CANARY_SEALED_REGION\n"
            "<!-- knowledge:sealed:end -->\n",
        )
        workspace.note(
            "Atlas/Sources/crypto/26-10/261018_secrets.md",
            "---\n"
            "type: capture\n"
            "title: PRIVACY_CANARY_SECRET_TITLE\n"
            "date: 2026-10-18\n"
            "aliases: [PRIVACY_CANARY_SECRET_ALIAS]\n"
            "tags: [PRIVACY_CANARY_SECRET_TAG]\n"
            "topics:\n  - Atlas/Notes/Crypto/Bridge.md\n"
            "source: https://example.invalid/private\n"
            "origin: fixture/privacy\n"
            "kind: article\n"
            "tickers: []\n"
            "links: []\n"
            "importance: normal\n"
            "---\n"
            "# Private source\n\n"
            'api_key: "PRIVACY_CANARY_API_SECRET_VALUE_7841"\n',
        )
        workspace.note(
            ".gjc/evidence/PRIVACY_CANARY_RAW_RUNTIME.md",
            "PRIVACY_CANARY_RAW_RUNTIME\n",
        )
        workspace.note(
            "Efforts/On/Work/records/PRIVACY_CANARY_DENIED_PATH.md",
            "---\n"
            "type: project\n"
            "title: PRIVACY_CANARY_DENIED_TITLE\n"
            "aliases: [PRIVACY_CANARY_DENIED_ALIAS]\n"
            "tags: [PRIVACY_CANARY_DENIED_TAG]\n"
            "---\n"
            "PRIVACY_CANARY_DENIED_PATH\n",
        )
        workspace.note(
            "Efforts/On/Work/_index.md",
            "---\ntype: project\ntitle: Work\naliases: []\ntags: []\n---\n"
            "# Work\n\nOrdinary work context remains eligible.\n\n"
            "## Tracking\n"
            "<!-- knowledge:sealed:start -->\n"
            "PRIVACY_CANARY_SEALED_REGION\n"
            "<!-- knowledge:sealed:end -->\n",
        )
        workspace.note(
            "Calendar/Logs/PRIVACY_CANARY_RAW_RUNTIME.md",
            "PRIVACY_CANARY_RAW_RUNTIME\n",
        )

    def test_canaries_stay_out_of_all_public_knowledge_surfaces(self) -> None:
        workspace = self.workspace()
        self.add_canary_corpus(workspace)

        code, output, error = stack._invoke(
            workspace, ["search", "evidence", "PRIVACY_CANARY", "--json"]
        )
        self.assertEqual((code, error), (0, ""))
        search_result = json.loads(output)
        self.assertEqual(search_result["results"], [])
        for canary in CANARIES:
            self.assertNotIn(canary, output)

        code, output, error = stack._invoke(workspace, ["coverage", "--json"])
        self.assertEqual((code, error), (0, ""))
        for canary in CANARIES:
            self.assertNotIn(canary, output)

        prepared_path = stack._evidence_path(workspace, "privacy-prepared.json")
        code, output, error = stack._invoke(
            workspace, ["prepare", "--out", str(prepared_path)]
        )
        self.assertEqual((code, error), (0, ""))
        prepared = json.loads(output)
        prepared_payload = json.dumps(
            prepared, ensure_ascii=False, sort_keys=True
        ).encode("utf-8")
        context_payload = json.dumps(
            [
                chunk
                for target in prepared["targets"]
                for chunk in target["context_chunks"]
            ],
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
        for canary in CANARIES:
            self.assertNotIn(canary.encode("utf-8"), prepared_payload)
            self.assertNotIn(canary.encode("utf-8"), context_payload)

        diagnostics = io.StringIO()
        with contextlib.redirect_stderr(diagnostics):
            output_root = stack._export_site(workspace, "privacy-site-content")
        exported = stack._export_payload(output_root)
        for canary in CANARIES:
            self.assertNotIn(canary.encode("utf-8"), exported)
            self.assertNotIn(canary, diagnostics.getvalue())
        self.assertTrue((output_root / "index.md").is_file())
        self.assertTrue((output_root / "Atlas/Maps/크립토.md").is_file())
        self.assertTrue((output_root / COMPILE_FIXTURE["topic_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
