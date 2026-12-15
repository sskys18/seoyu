import json
import plistlib
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from unittest.mock import patch

import launchd
import monitor


class FakeGh:
    def __init__(self):
        self.endpoints = []

    def pages(self, endpoint):
        self.endpoints.append(endpoint)
        if endpoint.startswith("user/repos?") and "affiliation=owner" in endpoint:
            return [
                [
                    {"full_name": "owner-name/private-one", "private": True},
                    {"full_name": "owner-name/public-one", "private": False},
                ],
                [{"full_name": "owner-name/private-two", "private": True}],
            ]
        if endpoint.startswith("orgs/org-name/repos?"):
            return [[{"full_name": "org-name/private-one", "private": True}]]
        if "/actions/runs?" in endpoint:
            if "private-one" in endpoint:
                return [{"workflow_runs": [{"id": 12}]}]
            return [{"workflow_runs": []}]
        if endpoint.endswith("/runs/12/jobs?per_page=100"):
            return [
                {
                    "jobs": [
                        {
                            "labels": ["macos-14"],
                            "started_at": "2025-01-02T12:30:00Z",
                            "completed_at": "2025-01-02T13:15:00Z",
                        },
                        {
                            "labels": ["ubuntu-latest"],
                            "started_at": "2025-01-02T12:30:00Z",
                            "completed_at": "2025-01-02T13:15:00Z",
                        },
                    ]
                }
            ]
        raise AssertionError(f"unexpected fake endpoint: {endpoint}")


class MonitorTests(unittest.TestCase):
    @staticmethod
    def _launchd_input(**activation):
        return {
            "label": "example.usage-monitor",
            "program_arguments": ["/usr/bin/python3", "/opt/monitor.py"],
            **activation,
        }

    def test_partial_listing_cannot_produce_a_successful_usage_report(self):
        for name in ("owner-name/absent", "owner-name/public-one"):
            fake = FakeGh()
            with self.assertRaisesRegex(
                monitor.MonitorError, "required repository missing"
            ):
                monitor.collect_report(
                    monitor.Scope("owner", "owner-name"),
                    monitor.MonitorConfig(required_repositories=(name,)),
                    "daily",
                    gh=fake,
                )
            self.assertEqual(len(fake.endpoints), 1)

    def test_rejects_wrong_login_and_duplicate_pages_before_reading_jobs(self):
        for names in (["other/one"], ["owner/one", "owner/ONE"], ["owner/.."]):
            with (
                self.subTest(names=names),
                patch.object(
                    FakeGh,
                    "pages",
                    return_value=[
                        [{"full_name": name, "private": True} for name in names]
                    ],
                ) as pages,
            ):
                with self.assertRaises(monitor.MonitorError):
                    monitor.collect_report(
                        monitor.Scope("owner", "owner"),
                        monitor.MonitorConfig(),
                        "daily",
                        gh=FakeGh(),
                    )
                pages.assert_called_once()

    def test_gh_api_uses_paginated_cli_and_does_not_put_credentials_in_arguments(self):
        class Result:
            returncode = 0
            stdout = json.dumps([[{"id": 1}], [{"id": 2}]])
            stderr = ""

        calls = []

        def runner(command, **kwargs):
            calls.append((command, kwargs))
            return Result()

        pages = monitor.GhApiClient(runner=runner).pages(
            "orgs/example/repos?per_page=100"
        )
        self.assertEqual(pages, [[{"id": 1}], [{"id": 2}]])
        self.assertEqual(
            calls[0][0],
            ["gh", "api", "--paginate", "--slurp", "orgs/example/repos?per_page=100"],
        )
        self.assertTrue(calls[0][1]["capture_output"])
        self.assertEqual(calls[0][1]["stdin"], subprocess.DEVNULL)
        self.assertNotIn("GH_TOKEN", " ".join(calls[0][0]))

    def test_gh_api_failure_hides_stderr_and_credentials(self):
        class Result:
            returncode = 1
            stdout = ""
            stderr = "request failed for secret-token-value"

        client = monitor.GhApiClient(runner=lambda *args, **kwargs: Result())
        with self.assertRaises(monitor.MonitorError) as caught:
            client.pages("orgs/example/repos")
        self.assertNotIn("secret-token-value", str(caught.exception))

    def test_private_mode_paginates_repositories_and_reports_only_macos_time(self):
        now = datetime(2025, 1, 2, 13, 30, tzinfo=UTC)
        config = monitor.MonitorConfig(hourly_lookback=2, daily_lookback=2)
        fake = FakeGh()
        report = monitor.collect_report(
            monitor.Scope("owner", "owner-name"),
            config,
            "hourly",
            now=now,
            gh=fake,
            report_mode="private",
        )

        self.assertEqual(report["visibility"], "private")
        self.assertEqual(report["scope"]["name"], "<redacted>")
        self.assertEqual(report["repositories_checked"], 2)
        self.assertEqual(report["runner_minutes"], 45.0)
        self.assertEqual(
            [row["runner_minutes"] for row in report["buckets"]], [30.0, 15.0]
        )
        self.assertNotIn("repository_usage", report)
        self.assertFalse(any("public-one" in endpoint for endpoint in fake.endpoints))
        self.assertTrue(
            any("created=%3E%3D" in endpoint for endpoint in fake.endpoints)
        )
        rendered = monitor.render_text(report)
        self.assertIn("Limitations:", rendered)
        self.assertIn("not billing usage", rendered)
        self.assertNotIn("owner-name", rendered)
        self.assertNotIn("private-one", rendered)

    def test_detailed_mode_is_explicit_and_includes_repository_usage(self):
        report = monitor.collect_report(
            monitor.Scope("owner", "owner-name"),
            monitor.MonitorConfig(hourly_lookback=2),
            "hourly",
            now=datetime(2025, 1, 2, 13, 30, tzinfo=UTC),
            gh=FakeGh(),
            report_mode="detailed",
        )
        self.assertEqual(report["scope"]["name"], "owner-name")
        self.assertEqual(
            report["repository_usage"],
            [{"repository": "owner-name/private-one", "runner_minutes": 45.0}],
        )

    def test_organization_scope_uses_organization_endpoint(self):
        fake = FakeGh()
        report = monitor.collect_report(
            monitor.Scope("org", "org-name"),
            monitor.MonitorConfig(hourly_lookback=1),
            "hourly",
            now=datetime(2025, 1, 2, 13, 30, tzinfo=UTC),
            gh=fake,
        )
        self.assertTrue(fake.endpoints[0].startswith("orgs/org-name/repos?"))
        self.assertEqual(report["scope"]["type"], "org")

    def test_job_minutes_split_across_hour_boundaries(self):
        now = datetime(2025, 1, 2, 13, 30, tzinfo=UTC)
        buckets = monitor._build_buckets("hourly", now, 2)
        added = monitor._add_interval(
            buckets,
            datetime(2025, 1, 2, 12, 45, tzinfo=UTC),
            datetime(2025, 1, 2, 13, 15, tzinfo=UTC),
        )
        self.assertEqual(added, 1800.0)
        self.assertEqual([bucket["seconds"] for bucket in buckets], [900.0, 900.0])

    def test_profile_thresholds_are_overridable_and_validated(self):
        profile = {
            "hourly_threshold_minutes": 30,
            "daily_threshold_minutes": 400,
            "visibility": "private",
            "notify_on_failure": False,
        }
        with patch("pathlib.Path.read_text", return_value=json.dumps(profile)):
            config = monitor.load_config(
                "unused-profile.json",
                {"hourly_threshold_minutes": 20, "daily_lookback": None},
            )
        self.assertEqual(config.hourly_threshold_minutes, 20)
        self.assertEqual(config.daily_threshold_minutes, 400)
        self.assertEqual(config.visibility, "private")
        self.assertFalse(config.notify_on_failure)
        with self.assertRaises(monitor.MonitorError):
            monitor.MonitorConfig(hourly_threshold_minutes=float("nan"))
        self.assertIsNone(
            monitor.build_parser()
            .parse_args(["--owner", "owner-name"])
            .notify_on_failure
        )

    def test_cli_notifies_for_failures_only(self):
        report = {
            "method": "synthetic workflow job duration",
            "limitations": [],
            "threshold_exceeded": False,
            "period": "hourly",
            "scope": {"type": "owner", "name": "<redacted>"},
            "visibility": "private",
            "window_start": "2025-01-01T00:00:00Z",
            "window_end": "2025-01-01T01:00:00Z",
            "runner_minutes": 0.0,
            "repositories_checked": 0,
            "threshold_minutes_per_bucket": None,
            "buckets": [],
        }
        with (
            patch("monitor.collect_report", return_value=report),
            patch("monitor.notify_failure") as notify,
            patch("sys.stdout"),
        ):
            self.assertEqual(monitor.main(["--owner", "owner-name"]), 0)
            notify.assert_not_called()

        failed_report = dict(report, threshold_exceeded=True)
        with (
            patch("monitor.collect_report", return_value=failed_report),
            patch("monitor.notify_failure") as notify,
            patch("sys.stdout"),
        ):
            self.assertEqual(monitor.main(["--owner", "owner-name"]), 2)
            notify.assert_called_once_with()

    def test_launchd_renderer_is_data_only_and_never_runs_or_installs_a_job(self):
        rendered = launchd.render_launch_agent(
            {
                "label": "example.usage-monitor",
                "program_arguments": [
                    "/usr/bin/python3",
                    "/opt/monitor.py",
                    "--owner",
                    "example",
                ],
                "start_calendar_interval": {"Hour": 8, "Minute": 5},
            }
        )
        plist = plistlib.loads(rendered.encode("utf-8"))
        self.assertEqual(plist["Label"], "example.usage-monitor")
        self.assertEqual(plist["ProgramArguments"][-2:], ["--owner", "example"])
        self.assertEqual(plist["StartCalendarInterval"], {"Hour": 8, "Minute": 5})
        self.assertFalse(plist["RunAtLoad"])
        self.assertFalse(plist["KeepAlive"])
        with self.assertRaises(ValueError):
            launchd.render_launch_agent(
                {
                    "label": "bad",
                    "program_arguments": ["/usr/bin/python3"],
                    "start_calendar_interval": {"Hour": 24},
                }
            )

    def test_launchd_renderer_supports_interval_watch_paths_and_calendar_arrays(self):
        interval = plistlib.loads(
            launchd.render_launch_agent(
                self._launchd_input(start_interval=300)
            ).encode("utf-8")
        )
        self.assertEqual(interval["StartInterval"], 300)
        self.assertFalse(interval["RunAtLoad"])

        watch_paths = ["/Users/example/.config/usage", "/tmp/usage-trigger"]
        watched = plistlib.loads(
            launchd.render_launch_agent(
                self._launchd_input(watch_paths=watch_paths)
            ).encode("utf-8")
        )
        self.assertEqual(watched["WatchPaths"], watch_paths)

        schedules = [{"Hour": 8, "Minute": 5}, {"Weekday": 1, "Hour": 9}]
        calendar = plistlib.loads(
            launchd.render_launch_agent(
                self._launchd_input(
                    start_calendar_interval=schedules,
                    run_at_load=True,
                )
            ).encode("utf-8")
        )
        self.assertEqual(calendar["StartCalendarInterval"], schedules)
        self.assertTrue(calendar["RunAtLoad"])

        run_at_load = plistlib.loads(
            launchd.render_launch_agent(
                self._launchd_input(run_at_load=True)
            ).encode("utf-8")
        )
        self.assertTrue(run_at_load["RunAtLoad"])
        self.assertNotIn("StartCalendarInterval", run_at_load)
        self.assertNotIn("StartInterval", run_at_load)
        self.assertNotIn("WatchPaths", run_at_load)

    def test_launchd_renderer_rejects_contradictory_or_missing_activation(self):
        activations = (
            {"start_calendar_interval": {"Hour": 8}, "start_interval": 300},
            {"start_calendar_interval": {"Hour": 8}, "watch_paths": ["/tmp/a"]},
            {"start_interval": 300, "watch_paths": ["/tmp/a"]},
        )
        for activation in activations:
            with self.subTest(activation=activation), self.assertRaises(ValueError):
                launchd.render_launch_agent(self._launchd_input(**activation))

        for activation in ({}, {"run_at_load": False}):
            with self.subTest(activation=activation), self.assertRaises(ValueError):
                launchd.render_launch_agent(self._launchd_input(**activation))

    def test_launchd_renderer_validates_calendar_intervals_and_start_interval(self):
        invalid_schedules = (
            [],
            [{}],
            [{"Minute": True}],
            [{"Hour": 24}],
            [{"Day": 0}],
            [{"Month": 13}],
            [{"Weekday": 8}],
            [{"Second": 0}],
        )
        for schedule in invalid_schedules:
            with self.subTest(schedule=schedule), self.assertRaises(ValueError):
                launchd.render_launch_agent(
                    self._launchd_input(start_calendar_interval=schedule)
                )

        for value in (True, False, 0, -1, 1.5, "300", 1 << 63):
            with self.subTest(start_interval=value), self.assertRaises(ValueError):
                launchd.render_launch_agent(
                    self._launchd_input(start_interval=value)
                )
        for value in (300, 3600):
            with self.subTest(start_interval=value):
                result = plistlib.loads(
                    launchd.render_launch_agent(
                        self._launchd_input(start_interval=value)
                    ).encode("utf-8")
                )
                self.assertEqual(result["StartInterval"], value)

    def test_launchd_renderer_requires_absolute_watch_paths_without_traversal(self):
        for paths in (
            [],
            ["relative/path"],
            ["/var/../tmp/file"],
            ["/var/log/.."],
            ["/tmp/with\0nul"],
            ["/tmp/valid", True],
        ):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                launchd.render_launch_agent(self._launchd_input(watch_paths=paths))

    def test_launchd_renderer_requires_boolean_run_at_load(self):
        for value in (0, 1, "true", None):
            with self.subTest(run_at_load=value), self.assertRaises(ValueError):
                launchd.render_launch_agent(
                    self._launchd_input(start_interval=300, run_at_load=value)
                )

    def test_launchd_renderer_output_passes_darwin_plutil_lint(self):
        if sys.platform != "darwin":
            self.skipTest("plutil lint is required only on Darwin")
        rendered = launchd.render_launch_agent(
            self._launchd_input(
                start_calendar_interval=[{"Hour": 8}, {"Weekday": 1, "Minute": 30}]
            )
        )
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".plist", encoding="utf-8"
        ) as plist_file:
            plist_file.write(rendered)
            plist_file.flush()
            result = subprocess.run(
                ["plutil", "-lint", plist_file.name],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


if __name__ == "__main__":
    unittest.main()
