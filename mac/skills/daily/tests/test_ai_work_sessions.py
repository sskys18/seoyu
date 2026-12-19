"""Unified collector provider/day accounting and the push record contract."""
import importlib.util
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[3] / "ai-work/sessions.py"
_PROFILE = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
json.dump({"private_work_roots": ["/work/private-org"]}, _PROFILE)
_PROFILE.close()
os.environ["SEOYU_PROFILE"] = _PROFILE.name
spec = importlib.util.spec_from_file_location("ai_work_sessions_test", SCRIPT)
sessions = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sessions)
SCRATCH = Path(__file__).resolve().parents[4] / ".gjc"
PUSH_KEYS = {"tool", "id", "project", "title", "ask", "start", "end", "requests", "tools", "subagents",
             "browser", "skills", "models", "tokens", "active", "days", "company", "day_usage"}


class ProviderUsageTests(unittest.TestCase):
    def test_daily_cli_uses_one_gjc_collection_for_week_and_patterns(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            for name in ("gjc", "codex", "claude"):
                (root / name).mkdir()
            output = io.StringIO()
            with patch.object(sessions.session_days, "extract_sessions", return_value=[]) as extract, contextlib.redirect_stdout(output):
                sessions.daily_main(["--date", "261014", "--week", "--full", "--patterns",
                                     "--gjc-dir", str(root / "gjc"), "--codex-dir", str(root / "codex"),
                                     "--claude-dir", str(root / "claude")])
            extract.assert_called_once_with(str(root / "gjc"), "261014", True, True, True)
            self.assertEqual(json.loads(output.getvalue())["rows"], [])

    def test_daily_cli_refuses_week_all(self):
        with self.assertRaisesRegex(ValueError, "--week requires"):
            sessions.daily_main(["--date", "all", "--week"])

    def test_daily_collector_marks_missing_providers_and_redacts_company_text(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            gjc = root / "gjc" / "work"
            gjc.mkdir(parents=True)
            rows = [{"type": "session", "id": "s", "timestamp": "2026-10-12T15:00:00Z", "cwd": str(sessions.PRIVATE_ROOTS[0] / "repo"), "title": "private title"},
                    {"type": "message", "id": "u", "timestamp": "2026-10-12T15:01:00Z", "message": {"role": "user", "content": "private request"}}]
            (gjc / "session.jsonl").write_text("\n".join(json.dumps(row) for row in rows) + "\n")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(sessions.daily_main(["--date", "261013", "--full", "--gjc-dir", str(root / "gjc"),
                                                       "--codex-dir", str(root / "missing-codex"),
                                                       "--claude-dir", str(root / "missing-claude")]), 0)
            value = json.loads(output.getvalue())
            self.assertEqual(value["status"], "partial")
            self.assertEqual(value["coverage"]["codex"]["status"], "error")
            self.assertEqual(value["rows"][0]["title"], "")
            self.assertEqual(value["rows"][0]["exchanges"], [])
            self.assertNotIn("private request", output.getvalue())

    def source(self, rows):
        temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "session.jsonl"
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        return path

    def test_gjc_tracks_native_usage_on_correct_kst_day(self):
        path = self.source([
            {"type": "session", "id": "s", "timestamp": "2026-10-12T14:00:00Z", "cwd": "/work/repo"},
            {"type": "message", "id": "u", "timestamp": "2026-10-12T14:59:59Z", "message": {"role": "user", "content": "test"}},
            {"type": "message", "id": "a", "timestamp": "2026-10-12T15:00:00Z", "message": {"role": "assistant", "model": "m", "content": [], "usage": {"input": 3, "output": 4, "totalTokens": 7, "cost": {"total": 0.2}}}},
            {"type": "message", "id": "e", "timestamp": "2026-10-12T15:00:01Z", "message": {"role": "toolResult", "isError": True, "content": []}},
        ])
        result = sessions.gjc(path)
        self.assertEqual(set(result), PUSH_KEYS)
        self.assertIsNone(result["day_usage"]["2026-10-12"]["tokens"])
        self.assertEqual(result["day_usage"]["2026-10-13"], {"tokens": 7, "cost": 0.2, "errors": 1, "models": ["m"], "components": {}})

    def test_codex_cumulative_tokens_are_differenced_per_day_and_cost_unknown(self):
        path = self.source([
            {"type": "session_meta", "timestamp": "2026-10-12T14:00:00Z", "payload": {"id": "s", "cwd": "/work/repo"}},
            {"type": "response_item", "timestamp": "2026-10-12T14:01:00Z", "payload": {"type": "message", "role": "user", "content": "work"}},
            {"type": "turn_context", "timestamp": "2026-10-12T14:02:00Z", "payload": {"model": "codex-m"}},
            {"type": "event_msg", "timestamp": "2026-10-12T14:30:00Z", "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 10}}}},
            {"type": "event_msg", "timestamp": "2026-10-12T15:00:00Z", "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 18}}}},
        ])
        result = sessions.codex(path)
        self.assertEqual(set(result), PUSH_KEYS)
        self.assertEqual(result["day_usage"]["2026-10-12"]["tokens"], 10)
        self.assertEqual(result["day_usage"]["2026-10-13"]["tokens"], 8)
        self.assertIsNone(result["day_usage"]["2026-10-13"]["cost"])
        self.assertIsNone(result["day_usage"]["2026-10-13"]["errors"])

    def test_claude_missing_usage_is_unknown_not_zero(self):
        path = self.source([
            {"type": "user", "sessionId": "c", "cwd": "/work/repo", "timestamp": "2026-10-12T15:00:00Z", "message": {"role": "user", "content": "work"}},
            {"type": "assistant", "timestamp": "2026-10-12T15:01:00Z", "message": {"model": "m", "usage": {"input_tokens": 3}, "content": []}},
        ])
        result = sessions.claude(path)
        self.assertEqual(set(result), PUSH_KEYS)
        self.assertIsNone(result["day_usage"]["2026-10-13"]["tokens"])
        self.assertIsNone(result["day_usage"]["2026-10-13"]["cost"])
        self.assertIsNone(result["day_usage"]["2026-10-13"]["errors"])
