"""Focused session-day contracts. Execute only after explicit approval."""

import copy
import importlib.util
import json

from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

SPEC = importlib.util.spec_from_file_location(
    "extract_sessions", Path(__file__).resolve().parents[3] / "ai-work" / "session_days.py")
sessions = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sessions)
EVIDENCE = Path(__file__).resolve().parents[4] / ".gjc/evidence/knowledge/session-tests"


def header(session_id="native-id"):
    return {"type": "session", "id": session_id,
            "timestamp": "2026-10-11T14:00:00Z", "cwd": "/Users/example/example",
            "title": "Meaningful native title"}


def event(event_id, timestamp, role="assistant", tokens=10, text="Request"):
    message = {"role": role, "content": []}
    if role == "assistant":
        message.update(usage={"input": tokens, "output": 2, "cost": {"total": 0.125}},
                       content=[{"type": "toolCall", "name": "read",
                                 "arguments": {"path": "src/example.py"}}])
    elif role == "user":
        message["content"] = [{"type": "text", "text": text}]
    elif role == "toolResult":
        message["isError"] = True
    return {"type": "message", "id": event_id, "timestamp": timestamp, "message": message}


class SessionDaysTests(unittest.TestCase):
    def setUp(self):
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="session-fixtures-", dir=EVIDENCE)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def source(self, events, project="project", name="filename-not-native.jsonl", native_header=None):
        directory = self.root / project
        directory.mkdir(exist_ok=True)
        path = directory / name
        path.write_text("\n".join(json.dumps(obj) for obj in [native_header or header(), *events]) + "\n")
        return path

    def rows(self, date="all", **kwargs):
        return sessions.extract_sessions(str(self.root), date=date, **kwargs)

    def test_missing_native_usage_is_unknown_not_zero(self):
        item = event("assistant", "2026-10-11T15:00:00Z")
        item["message"].pop("usage")
        self.source([item])
        result, = self.rows("261012")
        self.assertIsNone(result["total_tokens"])
        self.assertIsNone(result["cost_estimate"])

    def test_proven_compacted_copies_union_only_with_identical_accounting(self):
        complete = event("same", "2026-10-11T15:00:00Z")
        compacted = copy.deepcopy(complete)
        compacted["evictedContent"] = True
        compacted["message"]["content"][0]["arguments"] = {"__gjcColdSpillArguments": True}
        self.source([compacted], "copy-a")
        self.source([complete], "copy-b")
        row, = self.rows("261012", full=True)
        self.assertEqual(row["total_tokens"], 12)
        self.assertEqual(row["total_tools"], 1)
        self.assertEqual(row["files_touched"], ["example.py"])
        compacted["message"]["usage"]["input"] = 999
        self.source([compacted], "copy-a")
        with self.assertRaisesRegex(sessions.SourceError, "conflicting native event ID"):
            self.rows("261012")

    def test_pruned_tool_result_copy_unions_with_the_full_copy(self):
        full = event("result", "2026-10-11T15:00:00Z")
        full["message"] = {"role": "toolResult", "toolCallId": "call-1", "toolName": "bash",
                           "content": [{"type": "text", "text": "long output"}], "isError": False}
        pruned = copy.deepcopy(full)
        pruned["message"].update(prunedAt=1784529978527, content=[{"type": "text", "text": "[pruned]"}])
        self.source([pruned], "copy-a")
        self.source([full], "copy-b")
        self.assertEqual(len(self.rows("261012")), 1)
        pruned["message"]["isError"] = True
        self.source([pruned], "copy-a")
        with self.assertRaisesRegex(sessions.SourceError, "conflicting native event ID"):
            self.rows("261012")

    def test_provider_thinking_signatures_do_not_change_native_usage_identity(self):
        first = event("same", "2026-10-11T15:00:00Z")
        first["message"]["content"].append({"type": "thinking", "thinking": "same reasoning", "thinkingSignature": "first"})
        second = copy.deepcopy(first)
        second["message"]["content"][-1]["thinkingSignature"] = "reserialized"
        self.source([first], "copy-a")
        self.source([second], "copy-b")
        row, = self.rows("261012")
        self.assertEqual(row["total_tokens"], 12)
        self.assertEqual(row["total_tools"], 1)

    def test_copy_transport_payload_does_not_duplicate_logical_usage(self):
        first = event("same", "2026-10-11T15:00:00Z")
        second = copy.deepcopy(first)
        first["message"]["providerPayload"] = {"wire": "original"}
        second["message"]["providerPayload"] = {"wire": "reserialized"}
        self.source([first], "copy-a")
        self.source([second], "copy-b")
        row, = self.rows("261012")
        self.assertEqual(row["total_tokens"], 12)
        self.assertEqual(row["total_tools"], 1)
        self.assertEqual(len(row["source_files"]), 2)

    def test_header_patches_are_metadata_not_accounting_messages(self):
        self.source([{"type": "header_patch", "patch": {"title": "Updated title"}},
                     {"type": "compaction", "summary": "metadata"},
                     event("a", "2026-10-11T15:00:00Z")])
        row, = self.rows("261012")
        self.assertEqual(row["title"], "Updated title")
        self.assertEqual(row["total_tokens"], 12)
        self.assertEqual(row["total_tools"], 1)

    def test_hidden_audit_files_are_not_native_session_sources(self):
        self.source([event("a", "2026-10-11T15:00:00Z")])
        (self.root / "project" / ".computer-audit.jsonl").write_text("not a transcript")
        hidden = self.root / ".internal"
        hidden.mkdir()
        (hidden / "audit.jsonl").write_text("not a transcript")
        self.assertEqual(len(self.rows("261012")), 1)

    def test_exchanges_pair_each_prompt_with_the_turns_final_report(self):
        reply = lambda event_id, ts, text: {"type": "message", "id": event_id, "timestamp": ts,
                                             "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}
        self.source([
            reply("carry", "2026-10-11T15:00:00Z", "Finished yesterday's   deploy."),
            event("u1", "2026-10-11T15:05:00Z", "user", text="Fix the login bug"),
            reply("a1", "2026-10-11T15:06:00Z", "Looking at auth.py"),
            event("t1", "2026-10-11T15:07:00Z"),
            reply("a2", "2026-10-11T15:09:00Z", "Fixed: token refresh used the wrong clock. " + "x" * 900),
            event("u2", "2026-10-11T15:20:00Z", "user", text="ship it"),
        ])
        row, = self.rows("261012", full=True)
        self.assertEqual(row["exchanges"][0], {"at": "00:00", "prompt": None, "result": "Finished yesterday's deploy."})
        self.assertEqual(row["exchanges"][1]["prompt"], "Fix the login bug")
        self.assertTrue(row["exchanges"][1]["result"].startswith("Fixed: token refresh"))
        self.assertEqual(len(row["exchanges"][1]["result"]), 800)
        self.assertEqual(row["exchanges"][2], {"at": "00:20", "prompt": "ship it", "result": ""})
        self.assertNotIn("exchanges", self.rows("261012")[0])

    def test_cross_midnight_usage_exact_half_open_boundaries(self):
        self.source([
            event("before", "2026-10-11T14:59:59.999999Z", tokens=3),
            event("lower", "2026-10-11T15:00:00Z", tokens=7),
            event("upper-minus", "2026-10-12T14:59:59.999999Z", "toolResult"),
            event("upper", "2026-10-12T15:00:00Z", tokens=11),
        ])
        row, = self.rows("261012", full=True, patterns=True)
        self.assertEqual(row["input_tokens"], 7)
        self.assertEqual(row["output_tokens"], 2)
        self.assertEqual(row["cost_estimate"], 0.125)
        self.assertEqual(row["total_tools"], 1)
        self.assertEqual(row["error_count"], 1)
        self.assertEqual(row["start_time"], "00:00")
        self.assertEqual(row["started_at"], "2026-10-11T23:00:00+09:00")
        self.assertEqual(row["usage_scope"], "kst_day")
        self.assertEqual(row["duration_scope"], "elapsed_event_window_not_work_time")
        self.assertEqual(row["tool_sequence"], ["read"])
        self.assertEqual(row["files_touched"], ["example.py"])
        self.assertEqual([r["date"] for r in self.rows()], ["261011", "261012", "261013"])
        self.assertEqual(len({r["session_id"] for r in self.rows()}), 1)

    def test_offsets_and_assistant_only_activity(self):
        self.source([event("a", "2026-10-12T00:01:00+09:00"),
                     event("b", "2026-10-11T11:02:00-04:00")])
        row, = self.rows("261012")
        self.assertEqual(row["total_tokens"], 24)
        self.assertEqual(row["duration_min"], 1)
        self.assertEqual(row["turns"], 0)

    def test_native_id_union_deduplicates_same_file_and_copies(self):
        a = event("a", "2026-10-11T15:00:00Z")
        b = event("b", "2026-10-11T16:00:00Z", tokens=20)
        c = event("c", "2026-10-11T17:00:00Z", tokens=30)
        first = self.source([a, a, b], "copy-a", "wrong-id-a.jsonl")
        second = self.source([a, c], "copy-b", "wrong-id-b.jsonl")
        row, = self.rows("261012")
        self.assertEqual(row["session_id"], "native-id")
        self.assertEqual(row["source_files"], sorted([str(first), str(second)]))
        self.assertEqual(row["input_tokens"], 60)
        self.assertEqual(row["total_tools"], 3)

    def test_known_copy_shape_228_shared_300_unique(self):
        shared = [event(f"shared-{i}", "2026-10-11T15:00:00Z") for i in range(228)]
        left = [event(f"left-{i}", "2026-10-11T16:00:00Z") for i in range(36)]
        right = [event(f"right-{i}", "2026-10-11T17:00:00Z") for i in range(36)]
        native = header("01a12a7d-af46-751e-89b1-0e74865ee20d")
        self.source(shared + left, "copy-a", native_header=native)
        self.source(shared + right, "copy-b", native_header=native)
        row, = self.rows("261012")
        self.assertEqual(row["total_tools"], 300)
        self.assertEqual(row["total_tokens"], 3600)
        self.assertEqual(len(row["source_files"]), 2)

    def test_duplicate_timestamp_or_message_conflicts_fail(self):
        for mutation in ("timestamp", "message"):
            with self.subTest(mutation=mutation):
                original = event("same", "2026-10-11T15:00:00Z")
                different = copy.deepcopy(original)
                if mutation == "timestamp":
                    different["timestamp"] = "2026-10-11T15:00:01Z"
                else:
                    different["message"]["usage"]["input"] = 99
                path = self.source([original, different])
                with self.assertRaisesRegex(sessions.SourceError, "conflicting native event ID same"):
                    self.rows()
                path.unlink()

    def test_same_filename_with_distinct_native_ids_remains_two_sessions(self):
        self.source([event("a", "2026-10-11T15:00:00Z")], "project-a", native_header=header("one"))
        self.source([event("a", "2026-10-11T15:00:00Z")], "project-b", native_header=header("two"))
        rows = self.rows("261012")
        self.assertEqual({row["session_id"] for row in rows}, {"one", "two"})
        self.assertEqual(sum(row["input_tokens"] for row in rows), 20)

    def test_conflicting_copies_fail(self):
        self.source([event("same", "2026-10-11T15:00:00Z")], "copy-a")
        self.source([event("same", "2026-10-11T15:00:01Z")], "copy-b")
        with self.assertRaisesRegex(sessions.SourceError, "conflicting native event ID"):
            self.rows()

    def test_plain_and_xml_start_requests_survive_long_context(self):
        text = "<system-reminder>" + "context " * 100 + "</system-reminder>\nFix request after context"
        self.source([event("a", "2026-10-11T15:00:00Z", "user", text=text),
                     event("b", "2026-10-11T15:01:00Z", "user", text="Plain request"),
                     event("c", "2026-10-11T15:02:00Z", "user", text="<task>Keep XML request</task>")])
        row, = self.rows("261012", full=True, patterns=True)
        self.assertEqual(row["first_msg"], "Fix request after context")
        self.assertEqual(row["user_prompts"], ["Fix request after context", "Plain request", "<task>Keep XML request</task>"])
        self.assertEqual(row["title"], "Meaningful native title")

    def test_actual_inactive_day_and_header_only_have_no_rows(self):
        self.source([event("a", "2026-10-11T15:00:00Z")])
        self.source([], "inactive", native_header=header("header-only"))
        self.assertEqual(self.rows("261013"), [])
        self.assertEqual(len(self.rows()), 1)

    def test_missing_root_or_source_is_explicit(self):
        with self.assertRaises(FileNotFoundError):
            sessions.extract_sessions(str(self.root / "missing"))
        with self.assertRaises(FileNotFoundError):
            sessions.extract_gjc_session(str(self.root / "missing.jsonl"))

    def test_unreadable_source_or_project_is_explicit(self):
        self.source([event("a", "2026-10-11T15:00:00Z")])
        with patch("builtins.open", side_effect=PermissionError("unreadable source")):
            with self.assertRaises(PermissionError):
                self.rows()
        real_scandir = sessions.os.scandir
        def scandir(path):
            if Path(path) == self.root / "project":
                raise PermissionError("unreadable project")
            return real_scandir(path)
        with patch.object(sessions.os, "scandir", side_effect=scandir):
            with self.assertRaises(PermissionError):
                self.rows()

    def test_zero_byte_session_file_is_skipped(self):
        self.source([event("a", "2026-10-11T15:00:00Z")])
        (self.root / "project" / "never-started.jsonl").write_text("")
        self.assertEqual(len(self.rows("261012")), 1)

    def test_corrupt_lines_blank_files_and_static_truncated_tail_fail(self):
        for content in ("\n", "{}\n", "[]\n", "not-json\n", json.dumps(header()) + '\n{"type":"message"'):
            with self.subTest(content=content):
                path = self.root / "project" / "broken.jsonl"
                path.parent.mkdir(exist_ok=True)
                path.write_text(content)
                with self.assertRaises(sessions.SourceError):
                    self.rows()
                path.unlink()

    def test_valid_json_with_corrupt_native_message_fails(self):
        self.source([{"type": "message", "id": "corrupt", "timestamp": "2026-10-11T15:00:00Z", "message": {}}])
        with self.assertRaisesRegex(sessions.SourceError, "invalid message"):
            self.rows("261013")

    def test_only_demonstrably_in_flight_tail_is_tolerated(self):
        completed = json.dumps(event("tail", "2026-10-11T15:00:00Z")).encode()
        stream = MagicMock()
        stream.__enter__.return_value = stream
        stream.readline.side_effect = [json.dumps(header()).encode() + b"\n",
                                           completed[:25], completed[25:] + b"\n", b""]
        with patch("builtins.open", return_value=stream):
            native, events = sessions._read_source("live.jsonl")
        self.assertEqual(native["id"], "native-id")
        self.assertEqual(events, {})

    def test_malformed_or_naive_required_timestamps_fail_even_outside_day(self):
        for timestamp in (None, "broken", "2026-10-11T15:00:00"):
            with self.subTest(timestamp=timestamp):
                path = self.source([event("a", timestamp)])
                with self.assertRaisesRegex(sessions.SourceError, "invalid timestamp"):
                    self.rows("261013")
                path.unlink()
                native = header()
                native["timestamp"] = timestamp
                path = self.source([], native_header=native)
                with self.assertRaisesRegex(sessions.SourceError, "invalid header timestamp"):
                    self.rows()
                path.unlink()

    def test_missing_native_ids_are_not_filename_fallbacks(self):
        native = header()
        del native["id"]
        path = self.source([], native_header=native)
        with self.assertRaisesRegex(sessions.SourceError, "native session ID"):
            self.rows()
        path.unlink()
        message = event("a", "2026-10-11T15:00:00Z")
        del message["id"]
        self.source([message])
        with self.assertRaisesRegex(sessions.SourceError, "native event ID"):
            self.rows()

    def test_streaming_retains_only_selected_events_before_union(self):
        class StreamingSource:
            def __enter__(self):
                self.lines = iter(self.records())
                return self

            def __exit__(self, *args):
                return False

            def read(self, *args):
                raise AssertionError("Whole-file reads are forbidden")

            def readline(self):
                return next(self.lines, b"")

            def records(self):
                yield (json.dumps(header()) + "\n").encode()
                for i in range(2000):
                    yield (json.dumps(event(f"outside-{i}", "2026-10-07T15:00:00Z",
                                           "user", text="large context " * 100)) + "\n").encode()
                yield (json.dumps(event("selected", "2026-10-13T15:00:00Z")) + "\n").encode()

        window = sessions._date_window("261014")
        with patch("builtins.open", return_value=StreamingSource()), \
                patch.object(sessions, "_add_event", wraps=sessions._add_event) as add:
            loaded = sessions._load_sessions(["synthetic.jsonl"], window)
        self.assertEqual(list(loaded["native-id"]["events"]), ["selected"])
        self.assertEqual(add.call_count, 2)  # Source retention and native union only.
        self.assertEqual([call.args[1]["id"] for call in add.call_args_list],
                         ["selected", "selected"])

    def test_conflicts_apply_only_to_selected_events(self):
        self.source([event("same", "2026-10-11T15:00:00Z"),
                     event("same", "2026-10-12T15:00:00Z", tokens=99)])
        row, = self.rows("261012")
        self.assertEqual(row["input_tokens"], 10)
        with self.assertRaisesRegex(sessions.SourceError, "conflicting native event ID same"):
            self.rows("261013", week=True)
        with self.assertRaisesRegex(sessions.SourceError, "conflicting native event ID same"):
            self.rows()

    def test_outside_copy_does_not_contribute_header_or_sources(self):
        outside = header()
        outside["cwd"] = "/other/project"
        self.source([event("same", "2026-10-10T15:00:00Z")], "copy-a", native_header=outside)
        selected = self.source([event("same", "2026-10-11T15:00:00Z")], "copy-b")
        row, = self.rows("261012", full=True)
        self.assertEqual(row["source_files"], [str(selected)])
        self.assertEqual(row["cwd"], header()["cwd"])
        with self.assertRaisesRegex(sessions.SourceError, "conflicting session header"):
            self.rows()

    def test_selected_event_conflict_across_copies_fails(self):
        self.source([event("same", "2026-10-11T15:00:00Z")], "copy-a")
        self.source([event("same", "2026-10-11T15:00:01Z")], "copy-b")
        with self.assertRaisesRegex(sessions.SourceError, "conflicting native event ID same"):
            self.rows("261014", week=True)

    def test_empty_and_outside_week_sessions_emit_no_rows(self):
        self.source([], "header-only", native_header=header("empty"))
        self.source([event("outside", "2026-10-07T14:59:59Z")], "outside")
        self.assertEqual(self.rows("261014", full=True, patterns=True, week=True), [])
        self.assertEqual(len(self.rows()), 1)

    def test_leading_blank_lines_do_not_hide_invalid_headers(self):
        path = self.source([event("a", "2026-10-11T15:00:00Z")])
        path.write_text("\n  \n" + path.read_text())
        self.assertEqual(len(self.rows("261012")), 1)
        path.write_text("\n[]\n" + json.dumps(header()) + "\n")
        with self.assertRaisesRegex(sessions.SourceError, "expected object"):
            self.rows("261012")

    def test_selected_header_conflict_fails(self):
        different = header()
        different["timestamp"] = "2026-10-11T14:01:00Z"
        self.source([event("a", "2026-10-11T15:00:00Z")], "copy-a")
        self.source([event("b", "2026-10-11T16:00:00Z")], "copy-b", native_header=different)
        with self.assertRaisesRegex(sessions.SourceError, "conflicting session header"):
            self.rows("261012")

    def test_conflicting_native_cwd_cannot_supply_alias_identity(self):
        different = header()
        different["cwd"] = "/other/canonical-project"
        self.source([event("a", "2026-10-11T15:00:00Z")], "copy-a")
        self.source([event("b", "2026-10-11T16:00:00Z")], "copy-b", native_header=different)
        with self.assertRaisesRegex(sessions.SourceError, "conflicting session header"):
            self.rows("261012", full=True)

    def test_week_window_edges_and_same_call_full_patterns(self):
        self.source([
            event("before", "2026-10-07T14:59:59.999999Z", "user", text="Outside lower"),
            event("lower", "2026-10-07T15:00:00Z", "user", text="Week starts"),
            event("middle", "2026-10-11T15:00:00Z"),
            event("last", "2026-10-14T14:59:59.999999Z", "user", text="Week ends"),
            event("upper", "2026-10-14T15:00:00Z", "user", text="Outside upper"),
        ])
        rows = self.rows("261014", full=True, patterns=True, week=True)
        self.assertEqual([row["date"] for row in rows], ["261008", "261012", "261014"])
        self.assertEqual({row["cwd"] for row in rows}, {header()["cwd"]})
        self.assertEqual(rows[0]["first_msg"], "Week starts")
        self.assertEqual(rows[0]["user_prompts"], ["Week starts"])
        self.assertEqual(rows[-1]["user_prompts"], ["Week ends"])
        self.assertEqual(rows[1]["files_touched"], ["example.py"])
        self.assertEqual(rows[1]["tool_sequence"], ["read"])
        self.assertEqual(len(self.rows("261014", week=False)), 1)
        self.assertEqual(len(self.rows()), 5)

    def test_week_crosses_month_year_and_leap_day(self):
        for date, lower, upper in (
                ("261001", "2026-09-25", "2026-10-02"),
                ("270103", "2026-12-28", "2027-01-04"),
                ("240302", "2024-02-25", "2024-03-03")):
            with self.subTest(date=date):
                window = sessions._date_window(date, week=True)
                self.assertEqual(window[0].isoformat(), lower + "T00:00:00+09:00")
                self.assertEqual(window[1].isoformat(), upper + "T00:00:00+09:00")

    def test_invalid_window_fails_before_source_read(self):
        for date, week in (("all", True), ("bad", False), ("261032", True)):
            with self.subTest(date=date), patch.object(sessions, "_source_paths") as paths:
                with self.assertRaises(ValueError):
                    self.rows(date, week=week)
                paths.assert_not_called()

    def test_existing_positional_callers_and_single_source(self):
        path = self.source([event("a", "2026-10-11T15:00:00Z"),
                            event("b", "2026-10-12T15:00:00Z")])
        expected = self.rows("261012", full=True, patterns=True)
        self.assertEqual(sessions.extract_sessions(str(self.root), "261012", True, True), expected)
        self.assertEqual(sessions.extract_gjc_session(str(path), True, True, "261012"), expected)
        self.assertEqual(len(sessions.extract_gjc_session(str(path))), 2)


    def test_outside_corruption_and_multiple_headers_are_not_skipped(self):
        for obj in (event("outside", "2026-10-07T15:00:00Z", "user"), header("other")):
            if obj["type"] == "message":
                obj["message"]["content"] = 123
            path = self.source([obj])
            with self.assertRaises(sessions.SourceError):
                self.rows("261014", week=True)
            path.unlink()

    def test_recovered_tail_is_still_validated(self):
        completed = json.dumps(event("tail", "bad")).encode()
        stream = MagicMock()
        stream.__enter__.return_value = stream
        stream.readline.side_effect = [json.dumps(header()).encode() + b"\n",
                                       completed[:25], completed[25:] + b"\n", b""]
        with patch("builtins.open", return_value=stream):
            with self.assertRaisesRegex(sessions.SourceError, "invalid timestamp"):
                sessions._read_source("live.jsonl", sessions._date_window("261014"))


if __name__ == "__main__":
    unittest.main()
