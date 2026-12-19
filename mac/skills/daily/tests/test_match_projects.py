"""Pre-matching activity units to the owner's project list."""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("match_projects_test", SCRIPTS / "match_projects.py")
match = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(match)

INDEX = {"examplecorp": "ExampleCorp", "example-org": "ExampleCorp",
         "workflow": "Workflow", "seoyu": "Workflow", "행정": "Company-Ops", "trading-module": "Quant"}


class MatchProjectsTests(unittest.TestCase):
    def test_ambiguous_aliases_and_conflicting_names_remain_unclassified(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[4] / ".gjc") as directory:
            aliases = Path(directory) / "aliases.yaml"
            aliases.write_text("First:\n  aliases: [shared, alpha]\nSecond:\n  aliases: [shared, beta]\n")
            index, _ = match.load_index(aliases)
        self.assertIsNone(match.resolve("parent/shared", index))
        sessions = [{"date": "261021", "session_id": "1", "source": "gjc", "cwd": "shared", "project": "alpha"},
                    {"date": "261021", "session_id": "2", "source": "gjc", "cwd": "alpha", "project": "beta"}]
        with patch.object(match, "earlier_days", return_value=[]):
            result = match.match({}, sessions, {}, ["261021"], index)["261021"]
        self.assertEqual(result["project_of"], {})
        self.assertEqual(result["unclassified"], ["session gjc/1", "session gjc/2"])

    def test_worktrees_paths_repos_and_channels_resolve_to_canonical_projects(self):
        for name, expected in (("/Users/example/ExampleCorp/.worktrees/w5-int", "ExampleCorp"),
                               ("example-org/ExampleCorp", "ExampleCorp"), ("Mine/seoyu", "Workflow"),
                               ("#행정", "Company-Ops"), ("trading-module2", "Quant"),
                               ("/Users/example", None), ("/private/tmp", None)):
            with self.subTest(name=name):
                self.assertEqual(match.resolve(name, INDEX), expected)

    def test_units_of_each_date_are_matched_or_left_for_the_summary_agent(self):
        github = {"days": {"2026-10-21": {"commits": [{"repo": "ExampleUser/seoyu"}],
                                          "local_commits": [{"repo": "Mine/trading-module"}],
                                          "pull_requests": [{"repo": "ExampleCorp/example-org"}]}}}
        sessions = [{"date": "261021", "session_id": "01a15d99aaaa", "source": "gjc", "cwd": "/Users/example", "project": "home"},
                    {"date": "261020", "session_id": "01a10000bbbb", "source": "gjc", "cwd": "/Users/example/Mine/trading-module"}]
        slack = {"261021": {"my_messages": [{"channel": "#행정"}]}}
        with patch.object(match, "earlier_days", return_value=[]):
            day = match.match(github, sessions, slack, ["261021"], INDEX)["261021"]
        self.assertEqual(day["project_of"], {"ExampleUser/seoyu": "Workflow", "Mine/trading-module": "Quant",
                                             "ExampleCorp/example-org": "ExampleCorp",
                                             "slack #행정": "Company-Ops"})
        self.assertEqual(day["unclassified"], ["session gjc/01a15d99aaaa"])


if __name__ == "__main__":
    unittest.main()
