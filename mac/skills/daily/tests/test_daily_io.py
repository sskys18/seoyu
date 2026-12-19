"""Daily IO contracts with project-owned private evidence fixtures."""
import contextlib
import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = Path(__file__).resolve().parents[4] / ".gjc/evidence/knowledge/daily-io-tests"
SPEC = importlib.util.spec_from_file_location("daily_slack_io", ROOT / "scripts" / "slack_collect.py")
SLACK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SLACK)
DATE = "261014"
START = int(datetime.datetime(2026, 10, 14, tzinfo=SLACK.KST).timestamp())
PROFILE = {"slack_team": "example-team", "slack_user_id": "UFAKE", "slack_bridge_channel_id": "CBRIDGE"}


def search_page(messages, page=1, pages=1):
    return {"ok": True, "messages": {"matches": messages, "paging": {"page": page, "pages": pages}}}


def cursor_page(messages, cursor=""):
    return {"ok": True, "messages": messages, "has_more": bool(cursor),
            "response_metadata": {"next_cursor": cursor}}


def message(index, cid="CWORK", name="work", **extra):
    return {"ts": f"{START + index}.000001", "channel": {"id": cid, "name": name},
            "user": "UFAKE", "text": f"message {index}", **extra}


def argument(args, name, default=None):
    return next((value.split("=", 1)[1] for value in args if value.startswith(name + "=")), default)


class SlackTests(unittest.TestCase):
    def collect(self, api, exclusions=()):
        config = {"slack": {"channels_exclude": list(exclusions)}}
        with patch.object(Path, "open", return_value=io.StringIO(json.dumps(config))), \
                patch.object(SLACK, "profile", return_value=PROFILE), \
                patch.object(SLACK, "slk_api", side_effect=api):
            return SLACK.collect(DATE)

    def test_all_three_endpoints_exhaust_more_than_500_and_deduplicate(self):
        calls = {"search.messages": 0, "conversations.replies": 0, "conversations.history": 0}

        def api(method, *args):
            calls[method] += 1
            if method == "search.messages":
                self.assertIn("query=from:<@UFAKE> on:2026-10-14", args)
                page = int(argument(args, "page"))
                batch = [message(index, thread_ts=f"{START}.000000")
                         for index in range((page - 1) * 100, page * 100)]
                batch.append(message(0, thread_ts=f"{START}.000000"))
                return search_page(batch, page, 6)
            page = int(argument(args, "cursor", "0"))
            batch = [{"ts": f"{START + index}.000000", "user": "UFAKE" if index < 2 else "UOTHER",
                      "text": "*[release]* Alice: approved"}
                     for index in range(page * 100, (page + 1) * 100)]
            batch.append({"ts": f"{START}.000000", "user": "UFAKE", "text": "*[release]* Alice: approved"})
            return cursor_page(batch, str(page + 1) if page < 5 else "")

        result = self.collect(api)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["messages_sent"], 600)
        self.assertFalse(result["approximate"])
        self.assertEqual(result["threads"][0]["total_msgs"], 600)
        self.assertEqual(result["threads"][0]["my_msgs"], 2)
        self.assertEqual(result["telegram_bridge"]["tags"]["release"]["count"], 600)
        self.assertEqual(calls, {method: 6 for method in calls})

    def test_more_than_ten_distinct_threads_and_root_reply_count(self):
        seen = []

        def api(method, *args):
            if method == "search.messages":
                return search_page([message(index, reply_count=2) for index in range(12)])
            if method == "conversations.replies":
                seen.append(argument(args, "ts"))
                return cursor_page([{"ts": str(index), "user": "UFAKE" if index < 2 else "UOTHER"}
                                    for index in range(3)])
            return cursor_page([])

        result = self.collect(api)
        self.assertEqual(result["status"], "done")
        self.assertEqual(len(result["threads"]), 12)
        self.assertEqual(len(set(seen)), 12)

    def test_exclusions_by_id_name_and_bridge_id(self):
        def api(method, *args):
            self.assertEqual(method, "search.messages")
            return search_page([message(0), message(1, "CSKIP", "private", reply_count=3),
                                message(2, "CNAME", "secret", reply_count=3)])

        result = self.collect(api, ["CSKIP", "#secret", PROFILE["slack_bridge_channel_id"]])
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["messages_sent"], 1)
        self.assertEqual(result["channels"], {"#work": 1})
        self.assertEqual([m["text"] for m in result["my_messages"]], ["message 0"])
        self.assertEqual(result["my_messages"][0]["channel"], "#work")
        self.assertRegex(result["my_messages"][0]["time"], r"^\d\d:\d\d$")
        self.assertEqual(result["telegram_bridge"], {"status": "done", "tags": {}})

    def test_bridge_name_exclusion(self):
        methods = []

        def api(method, *args):
            methods.append(method)
            if method == "search.messages":
                return search_page([])
            self.assertEqual(method, "conversations.info")
            return {"ok": True, "channel": {"id": PROFILE["slack_bridge_channel_id"], "name": "bridge"}}

        result = self.collect(api, ["#bridge"])
        self.assertEqual(result["status"], "done")
        self.assertEqual(methods, ["search.messages", "conversations.info"])

    def test_no_activity_is_success_only_after_complete_search_and_history(self):
        methods = []

        def api(method, *args):
            methods.append(method)
            return search_page([], pages=0) if method == "search.messages" else cursor_page([])

        result = self.collect(api)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["messages_sent"], 0)
        self.assertFalse(result["approximate"])
        self.assertEqual(result["telegram_bridge"]["tags"], {})
        self.assertEqual(methods, ["search.messages", "conversations.history"])

    def test_thread_and_bridge_errors_are_top_level_failures(self):
        for failed in ("conversations.replies", "conversations.history", "conversations.info"):
            with self.subTest(endpoint=failed):
                def api(method, *args):
                    if method == "search.messages":
                        return search_page([message(0, thread_ts="1.000000")]
                                           if failed == "conversations.replies" else [])
                    return {"ok": False, "error": "missing_scope"}

                result = self.collect(api, ["other"] if failed == "conversations.info" else [])
                self.assertEqual(result["status"], "error")
                self.assertIn(failed, result["error"])
                self.assertEqual(result["telegram_bridge"]["status"], "error")

    def test_incomplete_and_repeating_pagination_fail(self):
        for response in ({"ok": True, "messages": [], "has_more": True},
                         cursor_page([], "same")):
            with self.subTest(response=response):
                def api(method, *args):
                    return search_page([]) if method == "search.messages" else response

                result = self.collect(api)
                self.assertEqual(result["status"], "error")
                self.assertTrue(result["approximate"])
                self.assertIn("pagination", result["error"])
        result = self.collect(lambda *args: {"ok": True, "messages": {"matches": []}})
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["approximate"])

    def test_search_total_mismatch_and_empty_known_thread_fail(self):
        response = search_page([message(0)])
        response["messages"]["total"] = 2
        result = self.collect(lambda *args: response)
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["approximate"])
        self.assertIn("pagination total", result["error"])

        def api(method, *args):
            return search_page([message(0, thread_ts="1.000000")]) if method == "search.messages" else cursor_page([])

        result = self.collect(api)
        self.assertEqual(result["status"], "error")
        self.assertIn("empty response for a known thread", result["error"])

    def test_invalid_config_and_date_fail_before_api(self):
        for config in ({}, {"slack": {"channels_exclude": "invalid"}},
                       {"slack": {"channels_exclude": [None]}}):
            with self.subTest(config=config), \
                    patch.object(Path, "open", return_value=io.StringIO(json.dumps(config))), \
                    patch.object(SLACK, "slk_api") as api:
                result = SLACK.collect(DATE)
                self.assertEqual(result["status"], "error")
                api.assert_not_called()
        for date in ("26132", "261032", "not-a-date"):
            with self.subTest(date=date), patch.object(SLACK, "slk_api") as api:
                result = SLACK.collect(date)
                self.assertEqual(result["status"], "error")
                api.assert_not_called()

    def test_api_auth_transport_and_invalid_json_fail_explicitly(self):
        cases = [subprocess.CompletedProcess([], 0, '{"ok": false, "error": "invalid_auth"}', ""),
                 subprocess.CompletedProcess([], 1, "", "network failure"),
                 subprocess.CompletedProcess([], 0, "not json", "")]
        for response in cases:
            with self.subTest(response=response), patch.object(SLACK.subprocess, "run", return_value=response), \
                    patch.object(SLACK, "profile", return_value=PROFILE):
                with self.assertRaisesRegex(RuntimeError, "search.messages"):
                    SLACK.slk_api("search.messages")
        for error in (subprocess.TimeoutExpired("slack", 60), FileNotFoundError("slack")):
            with self.subTest(error=error), patch.object(SLACK.subprocess, "run", side_effect=error), \
                    patch.object(SLACK, "profile", return_value=PROFILE):
                with self.assertRaisesRegex(RuntimeError, "search.messages"):
                    SLACK.slk_api("search.messages")
        result = self.collect(lambda *args: {"ok": False, "error": "invalid_auth"})
        self.assertEqual(result["status"], "error")
        self.assertIn("invalid_auth", result["error"])

    def test_api_calls_go_through_the_slack_cli_as_one_json_argument(self):
        done = subprocess.CompletedProcess([], 0, '{"ok": true}', "")
        with patch.object(SLACK.subprocess, "run", return_value=done) as run, \
                patch.object(SLACK, "profile", return_value=PROFILE):
            SLACK.slk_api("search.messages", "--data-urlencode", "query=from:<@U1> on:2026-10-14",
                          "-d", "sort=timestamp", "-d", "page=2")
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["slack", "api", "example-team", "search.messages"])
        self.assertEqual(json.loads(command[4]),
                         {"query": "from:<@U1> on:2026-10-14", "sort": "timestamp", "page": "2"})
        self.assertEqual(len(command), 5)

    def test_bridge_kst_bounds_and_midnight_exclusion(self):
        def api(method, *args):
            if method == "search.messages":
                return search_page([])
            self.assertEqual(argument(args, "oldest"), str(START))
            self.assertEqual(argument(args, "latest"), str(START + 86400))
            return cursor_page([{"ts": str(START - 1), "text": "before"},
                                {"ts": str(START), "text": "today"},
                                {"ts": str(START + 86400), "text": "tomorrow"}])

        result = self.collect(api)
        self.assertEqual(result["telegram_bridge"]["tags"]["_untagged"]["count"], 1)
        self.assertEqual(result["telegram_bridge"]["tags"]["_untagged"]["topics"], ["today"])

    def test_cli_json_stdout_single_multiple_and_error_without_files(self):
        for dates in ([DATE], [DATE, "261013"]):
            with self.subTest(dates=dates):
                stdout = io.StringIO()
                with patch.object(SLACK, "collect", side_effect=lambda date: {"status": "done", "date": date}), \
                        patch("builtins.open", side_effect=AssertionError("Unexpected file output")), \
                        patch.object(Path, "open", side_effect=AssertionError("Unexpected file output")), \
                        patch.object(os, "open", side_effect=AssertionError("Unexpected file output")), \
                        contextlib.redirect_stdout(stdout):
                    code = SLACK.main(dates)
                self.assertEqual(code, 0)
                output = json.loads(stdout.getvalue())
                expected = {"status": "done", "date": DATE} if len(dates) == 1 else {
                    date: {"status": "done", "date": date} for date in dates}
                self.assertEqual(output, expected)
        stdout = io.StringIO()
        with patch.object(SLACK, "collect", return_value={"status": "error", "error": "auth"}), \
                contextlib.redirect_stdout(stdout):
            self.assertEqual(SLACK.main([DATE]), 1)
        self.assertEqual(json.loads(stdout.getvalue())["status"], "error")



# morning_routine.sh is now a launcher bound to the pinned knowledge runtime; its create/no-op/collision
# behaviour is covered by R/tests/test_daily_init_knowledge.py against a rehearsal runtime.

if __name__ == "__main__":
    unittest.main()
