"""Synthetic retrieval contracts; all mutable fixtures belong to project evidence."""

from __future__ import annotations

import json
import unittest

import test_index_knowledge as index_fixtures
from test_index_knowledge import (
    ROOT,
    IndexWorkspace,
    canonical_digest,
    core,
    index,
    load_module,
    primary,
    sha,
    x_post,
)

retrieval = load_module(
    "knowledge_search_contract", ROOT / "oci-gajaeway/knowledge/research-index/search.py"
)


class SearchKnowledgeTests(unittest.TestCase):
    def workspace(self):
        value = IndexWorkspace()
        self.addCleanup(value.close)
        return value

    def note(
        self, workspace, path, title, body, aliases=(), semantic_type="area", **extra
    ):
        metadata = {
            "type": semantic_type,
            "title": title,
            "date": "2026-10-01",
            "aliases": list(aliases),
            "tags": [],
            **extra,
        }
        return workspace.note(
            path,
            "---\n"
            + core.yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False)
            + "---\n"
            + body,
        )

    def bind_x(self, workspace, posts, topics=("crypto",)):
        sources = index_fixtures.IndexKnowledgeTests.set_x_binding(
            self, workspace, posts, topics
        )
        install_path = workspace.runtime / "install.json"
        state_path = workspace.runtime / "state/release.json"
        install = json.loads(install_path.read_text())
        install["sources"] = sources
        install_path.write_text(json.dumps(install, ensure_ascii=False, sort_keys=True))
        state = json.loads(state_path.read_text())
        state["manifest_sha256"] = canonical_digest(install)
        state_path.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True))

    def query(self, workspace, lease, query, purpose="evidence", **options):
        return retrieval.search(
            workspace.connection,
            lease=lease,
            core=core,
            index=index,
            primary=primary,
            purpose=purpose,
            query=query,
            **options,
        )

    def bind_history(self, workspace, path, snapshots):
        text = path.read_text(encoding="utf-8")
        history = core.managed_blocks(text)["history"]["content"]
        bindings = {}
        for entry in core._revision_entries(history):
            snapshot = snapshots[entry["id"]]
            bindings[entry["id"]] = {
                "revision_sha256": sha(history[entry["start"]:entry["end"]].encode()),
                "status": "bound",
                "refs": entry["metadata"]["compiled_from"],
                "reason": None,
                "context": "unverified-historic",
                "relocated_snapshot_id": snapshot["input_digest"],
                "closure_pins": {name: snapshot["context"][name] for name in (
                    "source_closure", "source_roots", "consumed_native_sha256", "consumed_vault_context_sha256"
                )},
                "verifier_version": "history-binding/1",
            }
        path.write_text(core.patch_frontmatter(text, {"history_bindings": bindings}), encoding="utf-8")

    def test_short_literal_aliases_unicode_and_ambiguous_candidates_are_not_merged(
        self,
    ):
        workspace = self.workspace()
        self.note(
            workspace,
            "Area/Queue.md",
            "Queue",
            "# Queue\nAn ordinary work queue.\n",
            ("Q_", "G%", "결", "공통", "Café", "Build   Route"),
        )
        self.note(
            workspace,
            "Area/Other.md",
            "Other",
            "# Other\nA separate ordinary queue.\n",
            ("Q1", "G0", "공통"),
        )
        with workspace.lease() as lease:
            receipt = workspace.refresh(lease)["corpus_receipt"]
            changes = workspace.connection.total_changes
            underscore = self.query(workspace, lease, "Q_", purpose="operational")
            self.assertEqual(
                [row["id"] for row in underscore["results"]], ["vault:Area/Queue.md"]
            )
            self.assertEqual(underscore["results"][0]["matched_alias"], "Q_")
            self.assertEqual(
                self.query(workspace, lease, "결")["results"][0]["matched_alias"], "결"
            )
            self.assertEqual(
                self.query(workspace, lease, "CAFÉ")["results"][0]["matched_alias"],
                "Café",
            )
            self.assertEqual(
                [row["id"] for row in self.query(workspace, lease, "G%")["results"]],
                ["vault:Area/Queue.md"],
            )
            self.assertEqual(
                self.query(workspace, lease, " build route ")["results"][0][
                    "matched_alias"
                ],
                "Build   Route",
            )
            ambiguous = self.query(workspace, lease, "공통")
            self.assertEqual(len(ambiguous["results"]), 2)
            self.assertEqual(
                ambiguous["ambiguous"][0]["candidates"],
                ["vault:Area/Other.md", "vault:Area/Queue.md"],
            )
            self.assertEqual(underscore["corpus_receipt"], receipt)
            self.assertEqual(workspace.connection.total_changes, changes)
            self.assertFalse(workspace.connection.in_transaction)

    def test_unique_central_alias_inside_query_surfaces_project_identity(self):
        workspace = self.workspace()
        self.note(
            workspace,
            "Efforts/On/Quantus/_index.md",
            "Quantus",
            "# Quantus\nA canonical identity note.\n",
            semantic_type="project",
            project="Quantus",
        )
        workspace.note("Efforts/_aliases.yaml", "Quantus:\n  aliases: [quantus-app]\n")
        self.note(
            workspace,
            "Area/Guide.md",
            "Guide",
            "# Guide\nA discussion about project work and context for unrelated notes.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            results = self.query(
                workspace,
                lease,
                "quantus-app project work context",
                purpose="overview",
            )["results"]
            identity = "vault:Efforts/On/Quantus/_index.md"
            self.assertEqual(results[0]["id"], identity)
            self.assertIn(identity, [row["id"] for row in results[:3]])

    def test_title_inside_query_uses_casefolded_token_boundaries(self):
        workspace = self.workspace()
        self.note(
            workspace,
            "Area/SlackRag.md",
            "Slack RAG",
            "# Slack RAG\nA separately indexed title.\n",
        )
        self.note(
            workspace,
            "Area/Guide.md",
            "Guide",
            "# Guide\nSlack RAGGED team context is discussed here.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            results = self.query(
                workspace, lease, "SLACK RAG를 team context", purpose="overview"
            )["results"]
            self.assertEqual(results[0]["id"], "vault:Area/SlackRag.md")
            near_match = self.query(
                workspace, lease, "SLACK RAGGED team context", purpose="overview"
            )["results"]
            self.assertEqual(near_match[0]["id"], "vault:Area/Guide.md")
            longer_word = self.query(
                workspace,
                lease,
                "SLACK RAG과학 team context",
                purpose="overview",
            )["results"]
            self.assertEqual(longer_word[0]["id"], "vault:Area/Guide.md")

    def test_multiple_particle_attached_names_each_keep_a_candidate(self):
        workspace = self.workspace()
        names = ("Orion", "Lumen", "위험관리")
        paths = ("Area/Orion.md", "Area/Lumen.md", "Area/Risk.md")
        for path, name in zip(paths, names, strict=True):
            self.note(
                workspace,
                path,
                name,
                f"#{name}\nIndependent authored context, no query terms.\n",
            )
        for number in range(5):
            self.note(
                workspace,
                f"Area/Guide{number}.md",
                f"Guide {number}",
                f"# Guide {number}\nStudy materials and review overview for topic {number}.\n",
            )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            results = self.query(
                workspace,
                lease,
                "Orion과 Lumen을 위험관리를 위한 study materials overview",
                purpose="overview",
                limit=3,
            )["results"]
            self.assertEqual(
                {row["id"] for row in results},
                {"vault:Area/Orion.md", "vault:Area/Lumen.md", "vault:Area/Risk.md"},
            )

    def test_ambiguous_alias_inside_query_does_not_name_either_owner(self):
        workspace = self.workspace()
        self.note(
            workspace,
            "Area/First.md",
            "First brief",
            "# First brief\nSeparate notes about other work.\n",
            aliases=("Shared Dossier",),
        )
        self.note(
            workspace,
            "Area/Second.md",
            "Second brief",
            "# Second brief\nSeparate notes about other work.\n",
            aliases=("Shared Dossier",),
        )
        self.note(
            workspace,
            "Area/Guide.md",
            "Review guide",
            "# Review guide\nShared dossier review material is gathered here.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            results = self.query(
                workspace, lease, "shared dossier review", purpose="overview"
            )["results"]
            self.assertEqual(results[0]["id"], "vault:Area/Guide.md")

    def test_denied_alias_inside_query_never_leaks(self):
        workspace = self.workspace()
        self.note(
            workspace,
            ".gjc/private.md",
            "Private note",
            "# Private note\nPrivate body.\n",
            aliases=("DENIED_ALIAS_CANARY",),
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            result = self.query(
                workspace,
                lease,
                "DENIED_ALIAS_CANARY related project context",
                purpose="overview",
            )
            self.assertEqual(result["results"], [])
            self.assertNotIn("DENIED_ALIAS_CANARY", json.dumps(result["results"]))
            self.assertIsNone(
                workspace.connection.execute(
                    "SELECT 1 FROM aliases WHERE normalized=?",
                    ("denied_alias_canary",),
                ).fetchone()
            )

    def test_exact_whole_query_central_alias_still_ranks_first(self):
        workspace = self.workspace()
        self.note(
            workspace,
            "Efforts/On/Quantus/_index.md",
            "Quantus",
            "# Quantus\nA catalogued project identity.\n",
            semantic_type="project",
            project="Quantus",
        )
        workspace.note("Efforts/_aliases.yaml", "Quantus:\n  aliases: [quantus-app]\n")
        self.note(
            workspace,
            "Area/Guide.md",
            "Guide",
            "# Guide\nThe quantus-app migration record is kept here.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            results = self.query(
                workspace, lease, "quantus-app", purpose="overview"
            )["results"]
            self.assertEqual(results[0]["id"], "vault:Efforts/On/Quantus/_index.md")
            self.assertEqual(results[0]["matched_alias"], "quantus-app")

    def test_native_id_url_memberships_and_capture_share_one_corroborator(self):
        workspace = self.workspace()
        native_id = "x/990000000000000001"
        self.bind_x(
            workspace,
            [
                x_post(
                    native_id.split("/")[1], "Bridge gate requires two named reviewers."
                )
            ],
            ("crypto", "ai"),
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            ref = json.loads(
                workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks WHERE document_id=?",
                    (native_id,),
                ).fetchone()[0]
            )
            self.note(
                workspace,
                "Resource/AI/26-10/261018_bridge.md",
                "Bridge capture",
                "# Bridge capture\nBridge gate requires two named reviewers.\n",
                semantic_type="capture",
                origin="x",
                source=ref["urls"][0],
                source_refs=[ref],
            )
            workspace.refresh(lease)
            by_id = self.query(workspace, lease, native_id)
            self.assertEqual(by_id["results"][0]["id"], native_id)
            by_url = self.query(workspace, lease, ref["urls"][0])
            self.assertEqual(by_url["results"][0]["id"], native_id)
            matches = self.query(workspace, lease, "Bridge gate reviewers")["results"]
            self.assertEqual(len(matches), 2)
            self.assertEqual(
                {item for row in matches for item in row["corroboration_ids"]},
                {native_id},
            )
            native = next(row for row in matches if row["id"] == native_id)
            self.assertEqual(native["source_topics"], ["ai", "crypto"])
            self.assertIsNone(native["path"])
            self.assertEqual(native["source_ref"], ref)
            filtered = self.query(workspace, lease, "Bridge", source_topics=["crypto"])[
                "results"
            ]
            self.assertEqual([row["id"] for row in filtered], [native_id])
            self.assertEqual(filtered[0]["source_topics"], ["ai", "crypto"])

    def test_native_primary_evidence_precedes_a_matching_current_summary(self):
        workspace = self.workspace()
        self.bind_x(workspace, [x_post("990000000000000001", "AI")])
        self.note(
            workspace,
            "Wiki/Overview.md",
            "Overview",
            "# Overview\n<!-- knowledge:current:start -->\nAI\n"
            "<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n"
            "<!-- knowledge:history:end -->\n",
            semantic_type="topic",
            compiled_from=[],
            date_compiled=None,
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            rows = self.query(workspace, lease, "AI")["results"]
            self.assertEqual(rows[0]["id"], "x/990000000000000001")
            self.assertEqual(rows[0]["role"], "primary")

    def test_native_catalogue_exact_identity_and_url_keep_publication_precision(self):
        workspace = self.workspace()
        post = x_post("990000000000000001", "")
        post["created_at"] = "2026-10-01T12:00:00Z"
        self.bind_x(workspace, [post])
        with workspace.lease() as lease:
            workspace.refresh(lease)
            for query in (
                "x/990000000000000001",
                "https://x.com/i/web/status/990000000000000001",
            ):
                with self.subTest(query=query):
                    rows = self.query(
                        workspace,
                        lease,
                        query,
                        source_date_from_inclusive="2026-10-01T00:00:00Z",
                        source_date_until_exclusive="2026-10-02T00:00:00Z",
                    )["results"]
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["published_at"], post["created_at"])
                    self.assertIsNone(rows[0]["snippet"])
                    self.assertIsNone(rows[0]["source_ref"])

    def test_source_date_range_is_half_open_and_never_uses_observation_time(self):
        workspace = self.workspace()
        first = x_post(
            "990000000000000001", "Aurora bridge amber gate needs two reviewers."
        )
        second = x_post(
            "990000000000000002", "Aurora bridge blue gate needs three reviewers."
        )
        first["created_at"] = "2026-10-01T00:00:00Z"
        second["created_at"] = "2026-10-02T00:00:00Z"
        self.bind_x(workspace, [first, second])
        with workspace.lease() as lease:
            workspace.refresh(lease)
            result = self.query(
                workspace,
                lease,
                "Aurora bridge",
                source_topics=["crypto"],
                source_date_from_inclusive="2026-10-01T00:00:00Z",
                source_date_until_exclusive="2026-10-02T00:00:00Z",
            )
            self.assertEqual(
                [row["id"] for row in result["results"]], ["x/990000000000000001"]
            )
            self.assertEqual(
                result["results"][0]["published_at"], "2026-10-01T00:00:00Z"
            )
            self.assertNotEqual(
                result["results"][0]["observed_at"],
                result["results"][0]["published_at"],
            )

    def test_purpose_prefers_current_overview_but_original_evidence(self):
        workspace = self.workspace()
        current = "\nAurora bridge overview needs two named reviewers.\n"
        self.note(
            workspace,
            "Wiki/Aurora.md",
            "Aurora bridge",
            "# Aurora bridge\n<!-- knowledge:current:start -->"
            + current
            + "<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n",
            semantic_type="topic",
            compiled_from=[],
            date_compiled=None,
        )
        self.note(
            workspace,
            "Area/Aurora.md",
            "Aurora bridge",
            "# Aurora bridge\nAurora bridge overview needs two named reviewers.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            overview = self.query(
                workspace, lease, "Aurora bridge overview", purpose="overview"
            )["results"]
            self.assertEqual(overview[0]["id"], "vault:Wiki/Aurora.md")
            self.assertEqual(overview[0]["role"], "summary")
            evidence = self.query(workspace, lease, "Aurora bridge overview")["results"]
            self.assertEqual(evidence[0]["id"], "vault:Area/Aurora.md")
            self.assertEqual(evidence[0]["role"], "authored")
            self.assertEqual(len({row["id"] for row in overview}), len(overview))

    def test_navigation_hub_and_named_notes_rank_only_for_overview_and_operational(self):
        workspace = self.workspace()
        self.note(workspace, "Area/Prep/Cover.md", "Cover letter", "# Cover letter\nOrion application cover letter draft.\n")
        self.note(workspace, "Area/Prep/Questions.md", "Interview questions", "# Interview questions\nOrion interview questions list.\n")
        self.note(
            workspace,
            "MOC/Career.md",
            "Career map",
            "# Career map\n- [[Cover]]\n- [[Questions]]\n<!-- knowledge:topics:start -->\n<!-- knowledge:topics:end -->\n",
            semantic_type="moc",
            parents=[],
        )
        self.note(
            workspace,
            "Area/Evidence.md",
            "Orion letter",
            "# Evidence\nOrion application interview evidence: the cover letter interview questions list was reviewed.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            operational = self.query(
                workspace, lease, "Orion cover letter and interview questions", purpose="operational"
            )["results"]
            self.assertEqual(operational[0]["id"], "vault:MOC/Career.md")
            evidence = self.query(workspace, lease, "Orion application interview evidence reviewed")["results"]
            self.assertEqual(evidence[0]["id"], "vault:Area/Evidence.md")
            self.assertNotEqual(evidence[0]["role"], "navigation")
            # 'Orion letter' (a title) appears in the question, but evidence ranks by matched evidence terms
            named = self.query(workspace, lease, "Orion letter interview questions list reviewed")["results"]
            self.assertEqual(named[0]["id"], "vault:Area/Evidence.md")
            promoted = self.query(
                workspace, lease, "Orion letter interview questions list reviewed", purpose="operational"
            )["results"]
            self.assertEqual(promoted[0]["id"], "vault:MOC/Career.md")

    def test_capture_with_failed_lineage_stays_searchable_but_corroborates_nothing(self):
        workspace = self.workspace()
        self.note(
            workspace,
            "Resource/Crypto/26-10/261018_orphan.md",
            "Orphan capture",
            "# Orphan capture\nKestrel vault rotation finished overnight.\n",
            semantic_type="capture",
            origin="telegram",
            source="https://t.me/c/1/2",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            results = self.query(workspace, lease, "Kestrel vault rotation")
            capture = next(row for row in results["results"] if row["id"].endswith("261018_orphan.md"))
            self.assertEqual(capture["corroboration_ids"], [])
            failed = workspace.connection.execute(
                "SELECT status, reason FROM coverage WHERE scope='vault-lineage' AND key=?",
                ("Resource/Crypto/26-10/261018_orphan.md",),
            ).fetchone()
            self.assertEqual(tuple(failed), ("failed", "capture-lineage-invalid"))

    def test_unmigrated_note_with_basename_provenance_is_reported_not_fatal(self):
        workspace = self.workspace()
        self.note(workspace, "Wiki/Legacy.md", "Legacy", "# Legacy\nOsprey ledger reconciliation notes.\n",
                  semantic_type="wiki", compiled_from=["260101_capture.md"])
        with workspace.lease() as lease:
            workspace.refresh(lease)
            results = self.query(workspace, lease, "Osprey ledger reconciliation")["results"]
            self.assertEqual(results[0]["id"], "vault:Wiki/Legacy.md")
            failed = workspace.connection.execute(
                "SELECT status, reason FROM coverage WHERE scope='vault-lineage' AND key='Wiki/Legacy.md'"
            ).fetchone()
            self.assertEqual(tuple(failed), ("failed", "compiled-lineage-invalid"))

    def test_a_title_shared_by_many_notes_does_not_count_as_naming_one(self):
        workspace = self.workspace()
        for company in ("Acme", "Bolt", "Crane"):
            self.note(workspace, f"Area/{company}/Dossier.md", "Dossier", "# Dossier\nCompany dossier copy.\n")
        self.note(workspace, "Area/Guide.md", "Guide", "# Guide\nWhere the dossier material and its index live.\n")
        with workspace.lease() as lease:
            workspace.refresh(lease)
            results = self.query(workspace, lease, "Dossier material index guide", purpose="overview")["results"]
            self.assertEqual(results[0]["id"], "vault:Area/Guide.md")
        # a shared alias (on differently titled notes) names neither of them either
        other = self.workspace()
        self.note(other, "Area/One.md", "First brief", "# One\nBrief copy.\n", aliases=["Dossier"])
        self.note(other, "Area/Two.md", "Second brief", "# Two\nBrief copy.\n", aliases=["Dossier"])
        self.note(other, "Area/Guide.md", "Guide", "# Guide\nWhere the dossier material and its index live.\n")
        with other.lease() as lease:
            other.refresh(lease)
            results = self.query(other, lease, "Dossier material index guide", purpose="overview")["results"]
            self.assertEqual(results[0]["id"], "vault:Area/Guide.md")

    def test_hub_leaders_ignore_hidden_history_rows(self):
        workspace = self.workspace()
        self.note(workspace, "Area/Alpha.md", "Alpha", "# Alpha\nZephyr launch checklist current notes.\n")
        self.note(workspace, "Area/Beta.md", "Beta", "# Beta\nZephyr launch checklist owner notes.\n")
        self.note(
            workspace,
            "MOC/Launch.md",
            "Launch map",
            "# Launch map\n- [[Alpha]]\n- [[Beta]]\n<!-- knowledge:topics:start -->\n<!-- knowledge:topics:end -->\n",
            semantic_type="moc",
            parents=[],
        )
        for number in range(12):
            self.note(
                workspace,
                f"Wiki/Old{number}.md",
                f"Old {number}",
                f"# Old {number}\n<!-- knowledge:current:start -->\n<!-- knowledge:current:end -->\n"
                "<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n",
                semantic_type="topic",
                compiled_from=[],
                date_compiled=None,
            )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            results = self.query(workspace, lease, "Zephyr launch checklist", purpose="overview")["results"]
            self.assertEqual(results[0]["id"], "vault:MOC/Launch.md")
            self.assertTrue(all(row["role"] != "history" for row in results))

    def test_current_freshness_and_history_use_recorded_not_current_context(self):
        workspace = self.workspace()
        source = self.note(
            workspace,
            "Area/Fact.md",
            "Maintenance fact",
            "# Fact\n## Window\nMaintenance window lasts 37 minutes.\n",
        )
        old_summary = "\nMaintenance window lasts 37 minutes.\n"
        new_summary = "\nMaintenance window lasts 42 minutes.\n"
        with workspace.lease() as lease:
            workspace.refresh(lease)
            ref37 = next(
                json.loads(row[0])
                for row in workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks WHERE document_id='vault:Area/Fact.md'"
                )
                if row[0] is not None
                and json.loads(row[0])["locator"]["headings"][-1] == "Window"
            )
            snap37 = index.source_snapshot(
                workspace.connection, lease=lease, refs=[ref37], context={}, core=core
            )
            source.write_text(source.read_text().replace("37 minutes", "42 minutes"))
            workspace.refresh(lease)
            ref42 = next(
                json.loads(row[0])
                for row in workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks WHERE document_id='vault:Area/Fact.md'"
                )
                if row[0] is not None
                and json.loads(row[0])["locator"]["headings"][-1] == "Window"
            )
            snap42 = index.source_snapshot(
                workspace.connection, lease=lease, refs=[ref42], context={}, core=core
            )
            previous = {
                "date_compiled": "2026-10-03",
                "input_digest": snap37["input_digest"],
                "summary_hash": sha(old_summary.encode()),
                "compiled_from": [ref37],
            }
            body = (
                "# Maintenance topic\n<!-- knowledge:current:start -->"
                + new_summary
                + "<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n<!-- knowledge:revision:r000001:start -->\n<!-- knowledge:revision-meta "
                + json.dumps(previous, ensure_ascii=False, separators=(",", ":"))
                + " -->\n"
                + old_summary
                + "<!-- knowledge:revision:r000001:end -->\n<!-- knowledge:history:end -->\n"
            )
            topic = self.note(
                workspace,
                "Atlas/Notes/Maintenance.md",
                "Maintenance topic",
                body,
                semantic_type="topic",
                date_compiled="2026-10-04",
                input_digest=snap42["input_digest"],
                summary_hash=sha(new_summary.encode()),
                compiled_from=[ref42],
            )
            self.bind_history(workspace, topic, {"r000001": snap37})
            workspace.refresh(lease)
            current = self.query(
                workspace, lease, "Maintenance window", purpose="overview"
            )["results"][0]
            self.assertEqual(current["freshness"], "fresh")
            self.assertEqual(self.query(workspace, lease, "37")["results"], [])
            self.assertEqual(self.query(workspace, lease, "37", include_history=True)["results"], [])
            self.assertTrue(workspace.connection.execute(
                "SELECT 1 FROM coverage WHERE scope='vault-omitted' AND reason='source-excluded' "
                "AND key LIKE 'Atlas/Notes/Maintenance.md#%'"
            ).fetchone())
            source.write_text(source.read_text().replace("42 minutes", "43 minutes"))
            workspace.refresh(lease)
            stale = self.query(
                workspace, lease, "Maintenance window", purpose="overview"
            )["results"][0]
            self.assertEqual(stale["freshness"], "stale")
            self.assertEqual(stale["freshness_reason"], "source-section-changed")

    def test_authored_snapshot_does_not_import_previous_compiled_inputs(self):
        workspace = self.workspace()
        source = self.note(
            workspace,
            "Wiki/Self.md",
            "Self",
            "# Self\n## Fact\nWindow lasts 37 minutes.\n"
            "<!-- knowledge:current:start -->\n<!-- knowledge:current:end -->\n"
            "<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n",
            semantic_type="topic",
            date_compiled=None,
            compiled_from=[],
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)

            def fact_ref():
                return next(
                    json.loads(row[0])
                    for row in workspace.connection.execute(
                        "SELECT source_ref_json FROM chunks WHERE document_id='vault:Wiki/Self.md' AND source_ref_json IS NOT NULL"
                    )
                    if json.loads(row[0])["locator"]["headings"][-1] == "Fact"
                )

            original = fact_ref()
            first = index.source_snapshot(
                workspace.connection,
                lease=lease,
                refs=[original],
                context={},
                core=core,
            )
            current = "\nRecorded 37-minute window.\n"
            compiled = source.read_text().replace(
                "<!-- knowledge:current:start -->\n<!-- knowledge:current:end -->",
                "<!-- knowledge:current:start -->"
                + current
                + "<!-- knowledge:current:end -->",
            )
            compiled = core.patch_frontmatter(
                compiled,
                {
                    "compiled_from": first["source_refs"],
                    "input_digest": first["input_digest"],
                    "date_compiled": "2026-10-03",
                    "summary_hash": sha(current.encode()),
                },
            )
            source.write_text(
                compiled.replace("Window lasts 37 minutes.", "Window lasts 42 minutes.")
            )
            workspace.refresh(lease)
            revised = fact_ref()
            second = index.source_snapshot(
                workspace.connection, lease=lease, refs=[revised], context={}, core=core
            )
            self.assertEqual(second["source_refs"], [revised])
            self.assertEqual(second["context"]["source_roots"], ["vault:Wiki/Self.md"])

    def historical_sources(self, mismatched_snapshot=False):
        workspace = self.workspace()
        for name in ("Alpha", "Beta"):
            self.note(
                workspace,
                f"Area/{name}.md",
                f"{name} input",
                f"# {name}\nOriginal {name.lower()} observation.\n",
            )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            refs = {
                name: json.loads(
                    workspace.connection.execute(
                        "SELECT source_ref_json FROM chunks WHERE document_id=? AND source_ref_json IS NOT NULL",
                        (f"vault:Area/{name}.md",),
                    ).fetchone()[0]
                )
                for name in ("Alpha", "Beta")
            }
            snapshots = {
                name: index.source_snapshot(
                    workspace.connection, lease=lease, refs=[ref], context={}, core=core
                )
                for name, ref in refs.items()
            }
            old = "\nArchived alpha observation.\n"
            # recorded summary_hash must hash the region content exactly (the marker line ends at its newline)
            current = "Current beta observation.\n"
            historical = {
                "date_compiled": "2026-10-03",
                "input_digest": snapshots["Beta" if mismatched_snapshot else "Alpha"][
                    "input_digest"
                ],
                "summary_hash": sha(old.encode()),
                "compiled_from": [refs["Alpha"]],
            }
            topic = self.note(
                workspace,
                "Atlas/Notes/Provenance.md",
                "Provenance",
                "# Provenance\n<!-- knowledge:current:start -->\n"
                + current
                + "<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n"
                "<!-- knowledge:revision:r000001:start -->\n<!-- knowledge:revision-meta "
                + json.dumps(historical, ensure_ascii=False, separators=(",", ":"))
                + " -->\n"
                + old
                + "<!-- knowledge:revision:r000001:end -->\n<!-- knowledge:history:end -->\n",
                semantic_type="topic",
                date_compiled="2026-10-04",
                input_digest=snapshots["Beta"]["input_digest"],
                summary_hash=sha(current.encode()),
                compiled_from=[refs["Beta"]],
            )
            self.bind_history(workspace, topic, {"r000001": snapshots["Beta" if mismatched_snapshot else "Alpha"]})
            workspace.refresh(lease)
        return workspace

    def test_historical_corroborators_do_not_borrow_current_sources(self):
        workspace = self.historical_sources()
        with workspace.lease() as lease:
            row = self.query(workspace, lease, "Archived", include_history=True)[
                "results"
            ][0]
            self.assertEqual(row["role"], "history")
            self.assertEqual(row["corroboration_ids"], ["vault:Area/Alpha.md"])
            self.assertEqual(
                row["sections"][0]["corroboration_ids"], ["vault:Area/Alpha.md"]
            )

    def test_historical_snapshot_must_match_declared_revision_provenance(self):
        workspace = self.historical_sources(mismatched_snapshot=True)
        with workspace.lease() as lease:
            self.assertEqual(self.query(workspace, lease, "Archived", include_history=True)["results"], [])
            self.assertTrue(workspace.connection.execute(
                "SELECT 1 FROM coverage WHERE scope='vault-omitted' AND reason='source-excluded' "
                "AND key LIKE 'Atlas/Notes/Provenance.md#%'"
            ).fetchone())

    def test_capture_compilation_matches_declared_refs_and_resolves_history_closure(
        self,
    ):
        workspace = self.workspace()
        native_id = "x/990000000000000001"
        self.bind_x(
            workspace,
            [x_post(native_id.split("/")[1], "Bridge review needs a named owner.")],
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            native_ref = json.loads(
                workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks WHERE document_id=?",
                    (native_id,),
                ).fetchone()[0]
            )
            capture_path = "Resource/AI/fixture-bridge-capture.md"
            self.note(
                workspace,
                capture_path,
                "Bridge capture",
                "# Bridge capture\nA recorded view of the bridge review.\n",
                semantic_type="capture",
                origin="x",
                source=native_ref["urls"][0],
                source_refs=[native_ref],
            )
            workspace.refresh(lease)
            capture_ref = json.loads(
                workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks WHERE document_id=? "
                    "AND source_ref_json IS NOT NULL ORDER BY id LIMIT 1",
                    (f"vault:{capture_path}",),
                ).fetchone()[0]
            )
            snapshot = index.source_snapshot(
                workspace.connection,
                lease=lease,
                refs=[capture_ref],
                context={},
                core=core,
            )
            self.assertEqual(snapshot["source_refs"], [capture_ref])
            self.assertEqual(
                {
                    ref["document_id"]
                    for ref in snapshot["context"]["source_closure"]
                },
                {capture_ref["document_id"], native_id},
            )
            old = "Archived bridge decision.\n"
            current = "Current bridge decision.\n"
            historical = {
                "date_compiled": "2026-10-03",
                "input_digest": snapshot["input_digest"],
                "summary_hash": sha(old.encode()),
                "compiled_from": [capture_ref],
            }
            topic = self.note(
                workspace,
                "Atlas/Notes/Bridge.md",
                "Bridge",
                "# Bridge\n<!-- knowledge:current:start -->\n"
                + current
                + "<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n"
                "<!-- knowledge:revision:r000001:start -->\n<!-- knowledge:revision-meta "
                + json.dumps(historical, ensure_ascii=False, separators=(",", ":"))
                + " -->\n"
                + old
                + "<!-- knowledge:revision:r000001:end -->\n<!-- knowledge:history:end -->\n",
                semantic_type="topic",
                date_compiled="2026-10-04",
                input_digest=snapshot["input_digest"],
                summary_hash=sha(current.encode()),
                compiled_from=[capture_ref],
            )
            self.bind_history(workspace, topic, {"r000001": snapshot})
            workspace.refresh(lease)
            current_result = next(
                row
                for row in self.query(
                    workspace,
                    lease,
                    "Current bridge decision",
                    purpose="overview",
                )["results"]
                if row["id"] == "vault:Atlas/Notes/Bridge.md"
            )
            result = next(
                row
                for row in self.query(
                    workspace,
                    lease,
                    "Archived bridge decision",
                    purpose="overview",
                    include_history=True,
                )["results"]
                if row["id"] == "vault:Atlas/Notes/Bridge.md"
            )
        self.assertEqual(current_result["freshness"], "fresh")
        self.assertEqual(result["role"], "history")
        self.assertEqual(result["freshness"], "historical")
        historical_section = next(
            section
            for section in result["sections"]
            if section["role"] == "history"
        )
        self.assertEqual(
            historical_section["corroboration_ids"], [native_id]
        )
        self.assertEqual(
            [row["resolution"] for row in historical_section["source_resolutions"]],
            ["resolved", "resolved"],
        )

    def test_each_historical_section_keeps_its_own_corroborators(self):
        workspace = self.historical_sources()
        path = workspace.vault / "Atlas/Notes/Provenance.md"
        before = path.read_text()
        metadata, _body = core.parse_note(before)
        previous = {
            key: metadata[key]
            for key in (
                "date_compiled",
                "input_digest",
                "summary_hash",
                "compiled_from",
            )
        }
        old_current = core.managed_blocks(before)["current"]["content"]
        revision = (
            "<!-- knowledge:revision:r000002:start -->\n<!-- knowledge:revision-meta "
            + json.dumps(previous, ensure_ascii=False, separators=(",", ":"))
            + " -->\n"
            + old_current
            + "<!-- knowledge:revision:r000002:end -->\n"
        )
        current = "Newest beta observation.\n"
        after = before.replace(
            "<!-- knowledge:history:end -->",
            revision + "<!-- knowledge:history:end -->",
        )
        assert after.count("<!-- knowledge:current:start -->\n" + old_current) == 1
        after = after.replace(
            "<!-- knowledge:current:start -->\n" + old_current,
            "<!-- knowledge:current:start -->\n" + current,
        )
        path.write_text(
            core.patch_frontmatter(
                after,
                {"date_compiled": "2026-10-05", "summary_hash": sha(current.encode())},
            )
        )
        with workspace.lease() as lease:
            snapshots = {
                entry["id"]: index.read_source_snapshot(
                    workspace.connection, snapshot_id=entry["metadata"]["input_digest"], core=core
                )
                for entry in core._revision_entries(core.managed_blocks(path.read_text())["history"]["content"])
            }
            self.bind_history(workspace, path, snapshots)
            workspace.refresh(lease)
            row = next(
                row
                for row in self.query(
                    workspace, lease, "observation", include_history=True
                )["results"]
                if row["id"] == "vault:Atlas/Notes/Provenance.md"
            )
            historical = [
                section for section in row["sections"] if section["role"] == "history"
            ]
            self.assertEqual(
                sorted(section["corroboration_ids"] for section in historical),
                [["vault:Area/Alpha.md"], ["vault:Area/Beta.md"]],
            )

    def test_native_metadata_version_change_invalidates_compiled_input_freshness(self):
        workspace = self.workspace()
        post = x_post("990000000000000001", "Bridge review needs a named owner.")
        self.bind_x(workspace, [post])
        with workspace.lease() as lease:
            workspace.refresh(lease)
            ref = json.loads(
                workspace.connection.execute(
                    "SELECT source_ref_json FROM chunks WHERE document_id='x/990000000000000001'"
                ).fetchone()[0]
            )
            snapshot = index.source_snapshot(
                workspace.connection, lease=lease, refs=[ref], context={}, core=core
            )
            self.note(
                workspace,
                "Wiki/Bridge.md",
                "Bridge review",
                "# Bridge review\n<!-- knowledge:current:start -->\nBridge review needs a named owner.\n<!-- knowledge:current:end -->\n",
                semantic_type="topic",
                compiled_from=[ref],
                date_compiled="2026-10-04",
                input_digest=snapshot["input_digest"],
            )
            workspace.refresh(lease)
            self.assertEqual(
                self.query(workspace, lease, "Bridge review", purpose="overview")[
                    "results"
                ][0]["freshness"],
                "fresh",
            )
            post["author_id"] = "9002"
            self.bind_x(workspace, [post])
            workspace.refresh(lease)
            changed = self.query(workspace, lease, "Bridge review", purpose="overview")[
                "results"
            ][0]
            self.assertEqual(changed["freshness"], "stale")
            self.assertEqual(changed["freshness_reason"], "source-metadata-changed")
            historical = index.resolve_snapshot(
                workspace.connection,
                vault=str(workspace.vault),
                snapshot_id=snapshot["input_digest"],
                core=core,
            )
            self.assertEqual(historical["results"][0]["source_ref"], ref)
            self.assertEqual(historical["results"][0]["resolution"], "resolved")

    def test_catalogued_image_exposes_no_invented_semantics_dates_or_source_slice(self):
        import base64

        workspace = self.workspace()
        image = workspace.vault / "Resource/calibration-card.png"
        image.parent.mkdir(parents=True)
        image.write_bytes(
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a3ioAAAAASUVORK5CYII="
            )
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            result = self.query(
                workspace, lease, "vault:Resource/calibration-card.png"
            )["results"][0]
            self.assertEqual(result["kind"], "attachment")
            self.assertEqual(result["resolution"], "catalogued-only")
            for field in (
                "snippet",
                "locator",
                "source_ref",
                "section_sha256",
                "published_at",
                "observed_at",
            ):
                self.assertIsNone(result[field])

    def test_normalized_document_path_collision_blocks_instead_of_merging(self):
        with self.assertRaises(index.IndexFailure) as rejected:
            index._validate_alias_collisions(
                {
                    "vault:Area/Café.md": {"path": "Area/Café.md", "aliases": []},
                    "vault:Area/Café.md": {"path": "Area/Café.md", "aliases": []},
                },
                core,
            )
        self.assertEqual(rejected.exception.code, "document_path_identity_ambiguous")

    def test_invalid_options_and_foreign_database_fail_without_writes(self):
        workspace = self.workspace()
        foreign = self.workspace()
        self.note(
            workspace,
            "Area/Source.md",
            "Source",
            "# Source\nOrdinary source evidence.\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            changes = workspace.connection.total_changes
            for options, expected in [
                ({"purpose": "unsupported"}, "purpose_invalid"),
                ({"kind": "secret"}, "kind_invalid"),
                ({"source_topics": ["unknown"]}, "source_topics_invalid"),
                ({"limit": True}, "query_options_invalid"),
                (
                    {"source_date_from_inclusive": "not-a-date"},
                    "source_date_bounds_invalid",
                ),
            ]:
                with self.subTest(options=options):
                    with self.assertRaises(retrieval.SearchFailure) as rejected:
                        self.query(workspace, lease, "source", **options)
                    self.assertEqual(rejected.exception.code, expected)
            with self.assertRaises(retrieval.SearchFailure) as rejected:
                retrieval.search(
                    foreign.connection,
                    lease=lease,
                    core=core,
                    index=index,
                    primary=primary,
                    purpose="evidence",
                    query="source",
                )
            self.assertEqual(rejected.exception.code, "database_binding_mismatch")
            self.assertEqual(workspace.connection.total_changes, changes)
            self.assertFalse(workspace.connection.in_transaction)

    def test_denied_labels_never_enter_results_or_drilldown(self):
        workspace = self.workspace()
        self.note(
            workspace,
            "Area/Control.md",
            "Control",
            "# Control\nKeep ordinary review evidence. [[.gjc/private.md|DENIED_LABEL_CANARY]]\n",
        )
        self.note(
            workspace,
            ".gjc/private.md",
            "DENIED_TITLE_CANARY",
            "# Private\nDENIED_VALUE_CANARY\n",
        )
        with workspace.lease() as lease:
            workspace.refresh(lease)
            result = self.query(workspace, lease, "ordinary review")
            self.assertTrue(result["results"])
            self.assertNotIn("CANARY", json.dumps(result, ensure_ascii=False))
            self.assertEqual(
                self.query(workspace, lease, "DENIED_LABEL_CANARY")["results"], []
            )


if __name__ == "__main__":
    unittest.main()
