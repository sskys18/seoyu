"""General-topic contracts using only synthetic repository evidence fixtures."""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

import test_knowledge_cli as cli_fixtures
import test_primary_sources_knowledge as primary_fixtures


fixtures = cli_fixtures.fixtures
core = fixtures.core
index = fixtures.index
primary = fixtures.primary


class GeneralSourcesKnowledgeTests(unittest.TestCase):
    def workspace(self, sources=None, *, installed=False):
        workspace = fixtures.IndexWorkspace(sources)
        self.addCleanup(workspace.close)
        if installed:
            cli_fixtures._install_sources(workspace)
        return workspace

    def invoke(self, workspace, arguments):
        output, error = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            code = cli_fixtures.launcher.main(
                arguments, runtime=str(workspace.runtime)
            )
        return code, output.getvalue(), error.getvalue()

    def test_general_admission_indexes_without_schema_or_membership_changes(self):
        workspace = self.workspace(installed=True)
        document_id, _ = cli_fixtures._bind_primary_sources(
            workspace, telegram_text="Waypoint passport itinerary research"
        )
        admissions_path = (
            workspace.project_root
            / ".gjc/knowledge/receipts/telegram-admissions.json"
        )

        code, output, error = self.invoke(workspace, ["refresh", "--json"])
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["status"], "refreshed")
        schema_before = workspace.connection.execute(
            "SELECT value FROM metadata WHERE key='schema'"
        ).fetchone()[0]
        membership_sql_before = workspace.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='memberships'"
        ).fetchone()[0]
        self.assertEqual(schema_before, "knowledge-index/1")
        self.assertIn("CHECK(topic IN ('crypto','ai'))", membership_sql_before)

        code, output, error = self.invoke(
            workspace,
            [
                "primary", "telegram", "--ids", document_id,
                "--source-topic", "general", "--json",
            ],
        )
        self.assertEqual((code, error), (0, ""))
        admitted = json.loads(output)
        observation, = [
            event for event in admitted["events"] if event["kind"] == "observation"
        ]
        self.assertEqual(admitted["source_topic"], "general")
        self.assertEqual(observation["document_id"], document_id)
        self.assertEqual(observation["memberships"], ["general"])
        admitted_ref = observation["source_ref"]
        self.assertTrue(core._valid_source_ref(admitted_ref))
        self.assertEqual(admitted_ref["document_id"], document_id)
        self.assertIn(observation["canonical_url"], admitted_ref["urls"])
        self.assertEqual(
            json.loads(admissions_path.read_text())["by_document_id"],
            {document_id: ["general"]},
        )

        restarted = cli_fixtures._invoke_in_new_process(
            workspace,
            [
                "search", "evidence", "Waypoint passport itinerary", "--json",
            ],
        )
        self.assertEqual((restarted.returncode, restarted.stderr), (0, ""))
        result, = json.loads(restarted.stdout)["results"]
        self.assertEqual(result["id"], document_id)
        self.assertEqual(result["source_topics"], [])
        self.assertEqual(result["source_ref"]["document_id"], document_id)
        self.assertEqual(
            result["source_ref"]["section_sha256"],
            admitted_ref["section_sha256"],
        )
        self.assertTrue(core._valid_source_ref(result["source_ref"]))

        for topic in ("crypto", "ai"):
            with self.subTest(excluded_topic=topic):
                code, output, error = self.invoke(
                    workspace,
                    [
                        "search", "evidence", "Waypoint passport itinerary",
                        "--source-topic", topic, "--json",
                    ],
                )
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(json.loads(output)["results"], [])

        for topic in ("general", "travel"):
            with self.subTest(rejected_search_topic=topic):
                code, output, error = self.invoke(
                    workspace,
                    [
                        "search", "evidence", "Waypoint passport itinerary",
                        "--source-topic", topic, "--json",
                    ],
                )
                self.assertEqual(code, 2)
                self.assertEqual(output, "")
                self.assertIn("source_topics_invalid", error)

        self.assertEqual(
            workspace.connection.execute(
                "SELECT topic FROM memberships WHERE document_id=?", (document_id,)
            ).fetchall(),
            [],
        )
        self.assertEqual(
            workspace.connection.execute(
                "SELECT value FROM metadata WHERE key='schema'"
            ).fetchone()[0],
            schema_before,
        )
        self.assertEqual(
            workspace.connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='memberships'"
            ).fetchone()[0],
            membership_sql_before,
        )
        with workspace.lease() as lease:
            receipt = index.read_corpus_receipt(
                workspace.connection, lease=lease, core=core, primary=primary
            )
            coverage = json.loads(
                workspace.connection.execute(
                    "SELECT details_json FROM coverage "
                    "WHERE scope='telegram' AND key='source'"
                ).fetchone()[0]
            )
        self.assertEqual(coverage["memberships"], 1)
        self.assertEqual(
            coverage["membership_snapshot_sha256"],
            receipt["membership_snapshot_sha256"],
        )
        self.assertRegex(receipt["membership_snapshot_sha256"], r"^[0-9a-f]{64}$")

        code, output, error = self.invoke(workspace, ["refresh", "--json"])
        self.assertEqual((code, error), (0, ""))
        with workspace.lease() as lease:
            refreshed_receipt = index.read_corpus_receipt(
                workspace.connection, lease=lease, core=core, primary=primary
            )
        self.assertEqual(refreshed_receipt, receipt)
        self.assertEqual(
            workspace.connection.execute(
                "SELECT value FROM metadata WHERE key='schema'"
            ).fetchone()[0],
            "knowledge-index/1",
        )

    def test_unknown_native_membership_topic_is_rejected(self):
        workspace = self.workspace()
        replica = workspace.base / "telegram.db"
        primary_fixtures.create_replica(
            replica, [{"msg_id": 7, "text": "Waypoint passport itinerary research"}]
        )
        document_id = f"telegram/{primary_fixtures.CHAT_ID}/7"
        sources = primary_fixtures.source_bindings(
            telegram=primary_fixtures.telegram_binding(
                replica, memberships={document_id: ["crypto"]}
            )
        )
        events = list(primary.iter_primary_sources(sources, observed_at=fixtures.OBSERVED))
        membership = next(event for event in events if event["kind"] == "membership")
        membership["topic"] = "travel"
        with mock.patch.object(primary, "iter_primary_sources", return_value=events):
            with self.assertRaises(index.IndexFailure) as rejected:
                index._prepare_native(
                    primary, core, sources, fixtures.OBSERVED, "0" * 64
                )
        self.assertEqual(rejected.exception.code, "native_membership_invalid")

    def test_x_bindings_and_primary_x_cli_remain_crypto_ai_only(self):
        workspace = self.workspace()
        directory = workspace.base / "x"
        primary_fixtures.write_x_json(
            directory, "r001.json",
            primary_fixtures.x_response([primary_fixtures.x_post("123456789")]),
        )
        sources = primary_fixtures.source_bindings(crypto=directory, ai=directory)
        events = list(primary.iter_primary_sources(sources, observed_at=fixtures.OBSERVED))
        self.assertEqual(
            {(event["topic"], event["document_id"]) for event in events
             if event["kind"] == "membership"},
            {("crypto", "x/123456789"), ("ai", "x/123456789")},
        )
        sources["x"]["general"] = str(directory.resolve())
        events = list(primary.iter_primary_sources(sources, observed_at=fixtures.OBSERVED))
        self.assertEqual(primary_fixtures.observations(events, "x"), [])
        self.assertEqual(primary_fixtures.memberships(events, "x"), [])
        self.assertEqual(
            {(event["topic"], event["status"], event["code"]) for event in events
             if event["kind"] == "coverage" and event["source"] == "x"},
            {("crypto", "failed", "x_binding_invalid"),
             ("ai", "failed", "x_binding_invalid")},
        )

        workspace = self.workspace(installed=True)
        _, x_file = cli_fixtures._bind_primary_sources(workspace)
        code, output, error = self.invoke(workspace, ["primary", "x", "--help"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("--source-topic {ai,crypto}", output)
        self.assertNotIn("general", output)
        code, output, error = self.invoke(
            workspace,
            ["primary", "x", "--files", x_file, "--source-topic", "general", "--json"],
        )
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("invalid_arguments", error)
        code, output, error = self.invoke(
            workspace,
            ["primary", "x", "--files", x_file, "--source-topic", "crypto", "--json"],
        )
        self.assertEqual((code, error), (0, ""))
        observation, = [event for event in json.loads(output)["events"]
                        if event["kind"] == "observation"]
        self.assertEqual(observation["document_id"], "x/123456789")
        self.assertEqual(observation["memberships"], ["crypto"])


if __name__ == "__main__":
    unittest.main()
