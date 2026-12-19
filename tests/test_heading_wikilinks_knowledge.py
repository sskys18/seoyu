"""Regression: wikilinks inside headings must not hide the heading's sections (projected-section-unavailable).

Adopted from the writer-side fix of 2026-10-23 10:28 KST.
"""
import importlib.util, os, sys, unittest

_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "oci-gajaeway", "knowledge", "vault-pipeline", "vault.py")
_spec = importlib.util.spec_from_file_location("knowledge_vault_under_test", _PATH)
core = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = core
_spec.loader.exec_module(core)

NOTE = "Wiki/Test/Note.md"
OTHER = "Wiki/Test/Other.md"


def doc(heading_line):
    return (
        "---\ntype: note\ntitle: Note\n---\n# Note\n\nIntro text.\n\n"
        f"{heading_line}\n\nBody of the linked heading.\n\n### Child\n\nChild body.\n\n## After\n\nTail.\n"
    )


def targets():
    return {
        NOTE: {"names": ["Note"], "visible_anchors": []},
        OTHER: {"names": ["Other"], "visible_anchors": ["[[HIP-4]]: Outcome Trading"]},
    }


def projected(text):
    result = core.project_document(NOTE, text, targets())
    return result, {tuple(row["locator"]["headings"]): row for row in result["sections"]}


class HeadingWikilinkTests(unittest.TestCase):
    def assert_visible(self, heading_line, heading):
        text = doc(heading_line)
        result, rows = projected(text)
        reasons = {item["reason"] for item in result["omitted"]}
        self.assertNotIn("denied-heading-identity", reasons)
        for path in (("Note", heading), ("Note", heading, "Child")):
            self.assertIn(path, rows, path)
            self.assertNotEqual(rows[path]["projection_status"], "failed")
        # identities are the Core sections() identities, original heading text preserved
        expected = {tuple(r["locator"]["headings"]) for r in core.sections(NOTE, text)}
        self.assertEqual(set(rows), expected)
        return rows

    def test_dangling_wikilink_heading_is_projected(self):
        rows = self.assert_visible("## [[HIP-4]]: Outcome Trading", "[[HIP-4]]: Outcome Trading")
        self.assertIn("(reference omitted): Outcome Trading", rows[("Note", "[[HIP-4]]: Outcome Trading")]["text"])

    def test_dangling_aliased_wikilink_heading_is_projected(self):
        self.assert_visible("## [[WireGuard|WG]] 기반 메시 네트워킹", "[[WireGuard|WG]] 기반 메시 네트워킹")

    def test_resolved_wikilink_heading_is_complete(self):
        rows = self.assert_visible("## [[Other]] notes", "[[Other]] notes")
        self.assertEqual(rows[("Note", "[[Other]] notes")]["projection_status"], "complete")

    def test_hard_denied_heading_link_still_hides(self):
        result, rows = projected(doc("## [[_workspace/private]] plan"))
        self.assertIn("denied-heading-identity", {item["reason"] for item in result["omitted"]})
        self.assertNotIn(("Note", "[[_workspace/private]] plan"), rows)

    def test_anchor_key_normalizes_wikilinks(self):
        self.assertEqual(core._anchor_key("[[HIP-4]]: Outcome Trading"), "hip-4: outcome trading")
        self.assertEqual(core._anchor_key("[[WireGuard|WG]] Mesh"), "wg mesh")
        self.assertEqual(core._anchor_key("Plain"), "plain")

    def test_anchor_link_matches_wikilink_heading(self):
        ok, path, anchor = core._projection_destination(NOTE, "Other#HIP-4: Outcome Trading", targets())
        self.assertTrue(ok)
        self.assertEqual(path, OTHER)
        ok, _p, _a = core._projection_destination(NOTE, "Other#Missing heading", targets())
        self.assertFalse(ok)

    def test_callout_wikilink_keeps_section_complete(self):
        text = (
            "---\ntype: note\ntitle: Note\n---\n# Note\n\n> [!abstract]\n> Summary line.\n> Key concepts: [[Other]]\n\n"
            "Intro text.\n\n## After\n\nTail.\n"
        )
        result, rows = projected(text)
        self.assertEqual(rows[("Note",)]["projection_status"], "complete")
        self.assertIn("Key concepts: [[Other]]", rows[("Note",)]["text"])
        self.assertTrue(any(edge["target"] == OTHER for edge in result["links"]))
        denied = text.replace("[[Other]]", "[[Missing note]]")
        _result, rows = projected(denied)
        self.assertEqual(rows[("Note",)]["projection_status"], "partial")
        self.assertIn("(reference omitted)", rows[("Note",)]["text"])

    def test_destination_wrapper_shape(self):
        self.assertEqual(core._projection_destination(NOTE, "Nope", targets()), (False, None, None))
        self.assertEqual(core._projection_destination_detail(NOTE, "Nope", targets())[3], "unresolved")
        self.assertEqual(core._projection_destination_detail(NOTE, "_workspace/x", targets())[3], "path-denied")


if __name__ == "__main__":
    unittest.main()
