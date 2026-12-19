"""Regression tests for Daily and cleanup knowledge boundaries."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
import unittest


ROOT = Path(__file__).resolve().parents[4]
DAILY = ROOT / "mac" / "skills" / "daily"
CLEANUP = ROOT / "mac" / "skills" / "vault-cleanup"


def parse_markdown(path: Path) -> Dict[str, Any]:
    """Collect headings, section text, and fenced commands without dependencies."""
    text = path.read_text(encoding="utf-8")
    sections: Dict[str, List[str]] = {}
    headings: List[str] = []
    code_blocks: List[str] = []
    current = ""
    fence: Optional[str] = None
    code_lines: List[str] = []

    for line in text.splitlines():
        marker = re.match(r"^\s*(```+|~~~+)", line)
        if marker:
            token = marker.group(1)[0]
            if fence is None:
                fence = token
                code_lines = []
            elif token == fence:
                code_blocks.append("\n".join(code_lines))
                fence = None
                code_lines = []
            elif fence is not None:
                code_lines.append(line)
            continue
        if fence is not None:
            code_lines.append(line)
            continue

        heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if heading:
            current = heading.group(2)
            headings.append(current)
            sections.setdefault(current, [])
        elif current:
            sections[current].append(line)

    if fence is not None:
        raise AssertionError(f"Unclosed Markdown code fence in {path}")

    return {
        "text": text,
        "headings": headings,
        "sections": {name: "\n".join(lines) for name, lines in sections.items()},
        "code_blocks": code_blocks,
    }


def text(path: Path) -> str:
    return str(parse_markdown(path)["text"])


class KnowledgeBoundaryTests(unittest.TestCase):
    def test_cleanup_references_current_ace_paths_and_private_boundaries(self):
        structure = text(CLEANUP / "references" / "vault-structure.md")
        classification = text(CLEANUP / "references" / "classification-guide.md")
        skill = text(CLEANUP / "SKILL.md")
        self.assertIn("Atlas/Maps/Home.md", structure)
        self.assertIn("Calendar/Daily/YY-MM/YYMMDD.md", structure)
        self.assertIn("Atlas/Sources/<domain>/YY-MM/", classification)
        for path in ("Calendar/Daily/runs/", "Calendar/Logs/", "Efforts/**/records/"):
            self.assertIn(path, structure)
            self.assertIn(path, skill)

    def test_daily_renderer_sections_snapshot_and_writer(self):
        doc = parse_markdown(DAILY / "references" / "note-sections.md")
        source = str(doc["text"])
        for region, heading in (("focus", "Focus"), ("efforts", "Efforts"),
                                ("atlas", "Atlas"), ("operations", "Operations"), ("next", "Next")):
            self.assertIn(f"<!-- daily:{region}:start -->\n## {heading}\n<!-- daily:{region}:end -->", source)
        for phrase in (
            "one frozen guarded manifest and one applied receipt",
            "every after-hash verify",
            "correction_dates",
            "partial application cannot publish a pointer",
            "source failure is converted into zero",
            "unknown resolution from recovered events",
            "daily_schema: 3",
            "TODO",
            "Calendar/Daily/YY-MM/YYMMDD.md",
            "Calendar/Logs/YYMMDD.md",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, source)

    def test_interactive_daily_is_no_send_and_wrapper_owns_automated_delivery(self):
        skill = text(DAILY / "SKILL.md")
        note_sections = text(DAILY / "references" / "note-sections.md")
        project_sync = text(DAILY / "references" / "project-sync.md")
        execution = text(DAILY / "references" / "execution-tracking.md")

        self.assertIn("Interactive runs report only in the current session", skill)
        self.assertIn("Never send Telegram or call external notification APIs from the skill", skill)
        self.assertIn("Only `auto_daily.sh` delivers that summary", skill)
        self.assertIn("never zero-filled", project_sync)
        self.assertIn("or send external messages", project_sync)
        self.assertIn("only the existing `auto_daily.sh` wrapper delivers", execution)
        self.assertIn("same-date log", note_sections)

    def test_alias_and_session_context_use_installed_search_before_snapshot_freeze(self):
        config = json.loads((DAILY / "config.json").read_text(encoding="utf-8"))
        search = config["knowledge"]["search"]
        self.assertEqual(
            search,
            "$SEOYU_ROOT/var/knowledge/runtime/bin/knowledge",
        )
        self.assertNotIn("users", config["github"])
        self.assertIn('profile["github_users"]', text(DAILY / "scripts" / "extract_github.py"))

        skill = text(DAILY / "SKILL.md")
        alias = text(DAILY / "agents" / "alias-resolver.md")
        insights = text(DAILY / "agents" / "session-insights.md")
        self.assertIn("installed read-only knowledge search", skill)
        self.assertIn("Do not search excluded private evidence or re-collect inputs after freezing", skill)
        self.assertIn("knowledge search operational", alias)
        self.assertIn("installed knowledge search", insights)
        self.assertIn("Do not search again", insights)
        self.assertIn("Do not reread transcripts", insights)
        self.assertIn("knowledge_links", insights)
        self.assertIn("Do not scan unrelated home/workspace trees", alias)
        self.assertIn("today's actual TODOs", insights)
        self.assertIn("at most three repeated, evidenced workflow patterns", insights)
        self.assertIn("Do not invent time savings, ROI, causes or task outcomes", insights)

    def test_daily_paths_and_root_archive_actions_require_migration_review(self):
        file_organization = text(DAILY / "references" / "file-organization.md")
        note_sections = text(DAILY / "references" / "note-sections.md")
        maintenance = text(CLEANUP / "vault-maintenance.md")
        self.assertIn("Calendar/Daily/YY-MM/YYMMDD.md", file_organization)
        self.assertIn("exact reviewed move manifest", file_organization)
        self.assertIn("An unmarked or differently dated log is a collision", note_sections)
        self.assertIn("Root and Archive notes otherwise stay where they are", file_organization)
        self.assertIn("No routine may merge, remove, move, or archive them", file_organization)
        self.assertIn("this skill never moves, merges, or removes them", maintenance)

    def test_cleanup_is_proposal_first_tag_only_and_uses_cleanup_writer(self):
        maintenance = parse_markdown(CLEANUP / "vault-maintenance.md")
        structural = parse_markdown(CLEANUP / "agents" / "structural-cleanup.md")
        inbox = parse_markdown(CLEANUP / "agents" / "inbox-triage.md")
        documents = (maintenance, structural, inbox)

        for doc in documents:
            source = str(doc["text"])
            self.assertIn("apply --writer cleanup", source)
            self.assertRegex(source.lower(), r"tag-only")
            self.assertRegex(source.lower(), r"proposal|blocker")
            self.assertRegex(
                source.lower(),
                r"(?:do not|does not|never)[^\n]{0,120}(?:move|merge|archive|delete)",
            )
            for block in doc["code_blocks"]:
                self.assertNotRegex(block, r"(?m)^\s*(?:sudo\s+)?(?:mv|rm)\s")
                self.assertNotRegex(block, r"(?m)^\s*git\s+mv\s")

        maintenance_text = str(maintenance["text"])
        structural_text = str(structural["text"])
        inbox_text = str(inbox["text"])
        self.assertIn("--manifest M --journal J --receipt O", maintenance_text)
        self.assertIn("matching cleanup writer lease", maintenance_text)
        self.assertIn("Never scan home directories", maintenance_text)
        self.assertIn("Do not derive relocation or archive policy", maintenance_text)
        self.assertIn("does not apply move, merge, rename, archive, link-repair, or delete operations", maintenance_text)
        self.assertIn("Do not infer relocation/archive policy from folders or impose PARA moves", structural_text)
        self.assertIn("Never derive a move or archive action from a folder or PARA category", inbox_text)

    def test_inbox_triage_keeps_its_existing_canonical_reference_dependency(self):
        inbox = text(CLEANUP / "agents" / "inbox-triage.md")
        self.assertIn("~/.gjc/skills/vault-cleanup/references/vault-structure.md", inbox)
        self.assertIn("~/.gjc/skills/vault-cleanup/references/classification-guide.md", inbox)
        self.assertIn("$SEOYU_ROOT/var/knowledge/runtime/bin/knowledge", inbox)

    def test_execution_report_stays_in_private_evidence(self):
        execution = text(DAILY / "references" / "execution-tracking.md")
        self.assertIn("<vault>/.gjc/evidence/daily-runs/<id>.md", execution)
        self.assertIn("it is never written under `Daily/Runs/`", execution)
        self.assertIn("never staged or committed", execution)
        self.assertIn("Interactive tracking never sends messages", execution)


if __name__ == "__main__":
    unittest.main()
