#!/usr/bin/env python3
"""Report estimated macOS GitHub Actions runner time for one explicit scope."""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

RUN_CREATION_BUFFER = timedelta(hours=24)
PROFILE_KEYS = {
    "hourly_threshold_minutes",
    "daily_threshold_minutes",
    "hourly_lookback",
    "daily_lookback",
    "visibility",
    "notify_on_failure",
    "required_repositories",
}
SCOPE_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")


class MonitorError(Exception):
    """A safe-to-display failure without subprocess or API response contents."""


@dataclass(frozen=True)
class Scope:
    kind: str
    name: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or self.kind not in {"owner", "org"}:
            raise MonitorError("scope must be an owner or organization")
        if not isinstance(self.name, str) or not SCOPE_NAME_RE.fullmatch(self.name):
            raise MonitorError("scope name is invalid")


@dataclass(frozen=True)
class MonitorConfig:
    hourly_threshold_minutes: float | None = None
    daily_threshold_minutes: float | None = None
    hourly_lookback: int = 24
    daily_lookback: int = 7
    visibility: str = "all"
    notify_on_failure: bool = True
    required_repositories: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_threshold(self.hourly_threshold_minutes, "hourly_threshold_minutes")
        _validate_threshold(self.daily_threshold_minutes, "daily_threshold_minutes")
        if (
            isinstance(self.hourly_lookback, bool)
            or not isinstance(self.hourly_lookback, int)
            or not 1 <= self.hourly_lookback <= 168
        ):
            raise MonitorError("hourly_lookback must be between 1 and 168")
        if (
            isinstance(self.daily_lookback, bool)
            or not isinstance(self.daily_lookback, int)
            or not 1 <= self.daily_lookback <= 90
        ):
            raise MonitorError("daily_lookback must be between 1 and 90")
        if not isinstance(self.visibility, str) or self.visibility not in {
            "all",
            "private",
            "public",
        }:
            raise MonitorError("visibility must be all, private, or public")
        if not isinstance(self.notify_on_failure, bool):
            raise MonitorError("notify_on_failure must be a boolean")
        if not isinstance(self.required_repositories, tuple):
            raise MonitorError("invalid required repositories")
        for repository in self.required_repositories:
            _repo_path(repository)
        if len({name.casefold() for name in self.required_repositories}) != len(
            self.required_repositories
        ):
            raise MonitorError("duplicate required repository")


def _validate_threshold(value: float | None, field: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MonitorError(f"{field} must be a non-negative number")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite or value < 0:
        raise MonitorError(f"{field} must be a non-negative number")


def load_config(
    profile_path: str | None, overrides: Mapping[str, Any]
) -> MonitorConfig:
    """Load a JSON profile and apply explicit command-line overrides."""
    values: dict[str, Any] = {}
    if profile_path:
        try:
            raw_profile = Path(profile_path).read_text(encoding="utf-8")
        except OSError as exc:
            raise MonitorError("could not read profile") from exc
        try:
            profile = json.loads(raw_profile)
        except (TypeError, json.JSONDecodeError) as exc:
            raise MonitorError("profile is not valid JSON") from exc
        if not isinstance(profile, dict):
            raise MonitorError("profile must be a JSON object")
        unknown = set(profile) - PROFILE_KEYS
        if unknown:
            raise MonitorError("profile contains an unsupported setting")
        if "required_repositories" in profile:
            required = profile["required_repositories"]
            if not isinstance(required, list) or not required:
                raise MonitorError("required repositories must be a non-empty list")
            profile["required_repositories"] = tuple(required)
        values.update(profile)

    values.update({key: value for key, value in overrides.items() if value is not None})
    try:
        return MonitorConfig(**values)
    except TypeError as exc:
        raise MonitorError("profile settings are invalid") from exc


class GhApiClient:
    """Use gh's existing authenticated session, never accepting or printing tokens."""

    def __init__(
        self,
        runner: Callable[..., Any] = subprocess.run,
        timeout_seconds: int = 60,
    ) -> None:
        self._runner = runner
        self._timeout_seconds = timeout_seconds

    def pages(self, endpoint: str) -> list[Any]:
        command = ["gh", "api", "--paginate", "--slurp", endpoint]
        try:
            result = self._runner(
                command,
                capture_output=True,
                check=False,
                stdin=subprocess.DEVNULL,
                text=True,
                timeout=self._timeout_seconds,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise MonitorError("could not run gh api") from exc
        if result.returncode != 0:
            # gh stderr is deliberately discarded: it is not part of the monitor's output.
            raise MonitorError("gh api request failed")
        try:
            decoded = json.loads(result.stdout)
        except (TypeError, json.JSONDecodeError) as exc:
            raise MonitorError("gh api returned invalid JSON") from exc
        if not isinstance(decoded, list):
            raise MonitorError("gh api returned an unexpected page format")
        return decoded


def _collection(pages: Iterable[Any], key: str | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for page in pages:
        values = (
            page if key is None else page.get(key) if isinstance(page, dict) else None
        )
        if not isinstance(values, list) or any(
            not isinstance(item, dict) for item in values
        ):
            raise MonitorError("gh api returned an unexpected collection")
        items.extend(values)
    return items


def _query_endpoint(path: str, params: Mapping[str, str]) -> str:
    return f"{path}?{urlencode(params)}"


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _is_macos_job(job: Mapping[str, Any]) -> bool:
    labels = job.get("labels")
    if not isinstance(labels, list):
        return False
    for label in labels:
        if not isinstance(label, str):
            continue
        normalized = label.casefold()
        if normalized == "macos" or normalized.startswith(("macos-", "mac-")):
            return True
    return False


def _bucket_start(now: datetime, period: str) -> datetime:
    if period == "hourly":
        return now.replace(minute=0, second=0, microsecond=0)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _build_buckets(period: str, now: datetime, count: int) -> list[dict[str, Any]]:
    step = timedelta(hours=1) if period == "hourly" else timedelta(days=1)
    current_start = _bucket_start(now, period)
    return [
        {
            "start": current_start - step * (count - index - 1),
            "end": min(current_start - step * (count - index - 1) + step, now),
            "seconds": 0.0,
        }
        for index in range(count)
    ]


def _add_interval(
    buckets: Sequence[dict[str, Any]],
    job_start: datetime,
    job_end: datetime,
) -> float:
    added = 0.0
    for bucket in buckets:
        overlap_start = max(job_start, bucket["start"])
        overlap_end = min(job_end, bucket["end"])
        seconds = max(0.0, (overlap_end - overlap_start).total_seconds())
        bucket["seconds"] += seconds
        added += seconds
    return added


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _repo_path(full_name: Any) -> tuple[str, str]:
    if not isinstance(full_name, str) or full_name.count("/") != 1:
        raise MonitorError("gh api returned an invalid repository")
    owner, repository = full_name.split("/", 1)
    if (
        not SCOPE_NAME_RE.fullmatch(owner)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", repository)
        or repository in {".", ".."}
    ):
        raise MonitorError("gh api returned an invalid repository")
    return quote(owner, safe=""), quote(repository, safe="")


def _repo_endpoint(scope: Scope) -> str:
    encoded_name = quote(scope.name, safe="")
    if scope.kind == "owner":
        return _query_endpoint(
            "user/repos",
            {
                "affiliation": "owner",
                "sort": "full_name",
                "direction": "asc",
                "per_page": "100",
            },
        )
    return _query_endpoint(
        f"orgs/{encoded_name}/repos",
        {"type": "all", "sort": "full_name", "direction": "asc", "per_page": "100"},
    )


def collect_report(
    scope: Scope,
    config: MonitorConfig,
    period: str,
    *,
    now: datetime | None = None,
    gh: GhApiClient | None = None,
    report_mode: str = "private",
) -> dict[str, Any]:
    if period not in {"hourly", "daily"}:
        raise MonitorError("period must be hourly or daily")
    if report_mode not in {"private", "aggregate", "detailed"}:
        raise MonitorError("report mode must be private, aggregate, or detailed")
    timestamp = now or datetime.now(UTC)
    if timestamp.tzinfo is None:
        raise MonitorError("report time must include a timezone")
    timestamp = timestamp.astimezone(UTC)
    client = gh or GhApiClient()
    count = config.hourly_lookback if period == "hourly" else config.daily_lookback
    buckets = _build_buckets(period, timestamp, count)
    start = buckets[0]["start"]
    visibility = "private" if report_mode == "private" else config.visibility

    repos = _collection(client.pages(_repo_endpoint(scope)), None)
    selected_repos: list[dict[str, Any]] = []
    seen = set()
    for repo in repos:
        if not isinstance(repo.get("full_name"), str) or not isinstance(
            repo.get("private"), bool
        ):
            raise MonitorError("gh api returned an invalid repository")
        owner, name = _repo_path(repo["full_name"])
        if owner.casefold() != scope.name.casefold():
            raise MonitorError("repository owner differs from requested scope")
        if name.casefold() in seen:
            raise MonitorError("duplicate repository in paginated results")
        seen.add(name.casefold())
        if visibility == "private" and not repo["private"]:
            continue
        if visibility == "public" and repo["private"]:
            continue
        selected_repos.append(repo)

    included = {repo["full_name"].casefold() for repo in selected_repos}
    if any(name.casefold() not in included for name in config.required_repositories):
        raise MonitorError("required repository missing from visible reporting scope")

    repo_seconds: dict[str, float] = {}
    run_created_after = _format_time(start - RUN_CREATION_BUFFER)
    for repo in selected_repos:
        owner_part, repo_part = _repo_path(repo["full_name"])
        run_endpoint = _query_endpoint(
            f"repos/{owner_part}/{repo_part}/actions/runs",
            {"per_page": "100", "created": f">={run_created_after}"},
        )
        runs = _collection(client.pages(run_endpoint), "workflow_runs")
        for run in runs:
            run_id = run.get("id")
            if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 0:
                raise MonitorError("gh api returned an invalid workflow run")
            jobs_endpoint = _query_endpoint(
                f"repos/{owner_part}/{repo_part}/actions/runs/{run_id}/jobs",
                {"per_page": "100"},
            )
            jobs = _collection(client.pages(jobs_endpoint), "jobs")
            for job in jobs:
                if not _is_macos_job(job):
                    continue
                job_start = _parse_time(job.get("started_at"))
                if job_start is None or job_start >= timestamp:
                    continue
                job_end = _parse_time(job.get("completed_at")) or timestamp
                job_end = min(job_end, timestamp)
                if job_end <= job_start:
                    continue
                elapsed = _add_interval(buckets, job_start, job_end)
                if elapsed:
                    full_name = repo["full_name"]
                    repo_seconds[full_name] = repo_seconds.get(full_name, 0.0) + elapsed

    bucket_rows = [
        {
            "start": _format_time(bucket["start"]),
            "end": _format_time(bucket["end"]),
            "runner_minutes": round(bucket["seconds"] / 60, 2),
        }
        for bucket in buckets
    ]
    threshold = (
        config.hourly_threshold_minutes
        if period == "hourly"
        else config.daily_threshold_minutes
    )
    exceeded = threshold is not None and any(
        bucket["seconds"] / 60 > threshold for bucket in buckets
    )
    report: dict[str, Any] = {
        "period": period,
        "report_mode": report_mode,
        "visibility": visibility,
        "scope": {
            "type": scope.kind,
            "name": "<redacted>" if report_mode == "private" else scope.name,
        },
        "window_start": _format_time(start),
        "window_end": _format_time(timestamp),
        "runner_minutes": round(sum(row["runner_minutes"] for row in bucket_rows), 2),
        "threshold_minutes_per_bucket": threshold,
        "threshold_exceeded": exceeded,
        "repositories_checked": len(selected_repos),
        "buckets": bucket_rows,
        "method": "macOS-labeled workflow job elapsed time overlapping UTC buckets; not billed minutes",
        "limitations": [
            "Runs created more than 24 hours before the report window are not queried.",
            "GitHub job elapsed time is an estimate, not billing usage or runner allocation time.",
            "Usage in the current bucket is partial through the report time.",
        ],
    }
    if report_mode == "detailed":
        report["repository_usage"] = [
            {"repository": name, "runner_minutes": round(seconds / 60, 2)}
            for name, seconds in sorted(repo_seconds.items())
        ]
    return report


def render_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"GitHub Actions {report['period']} usage (UTC)",
        f"Scope: {report['scope']['type']} {report['scope']['name']}",
        f"Visibility: {report['visibility']}",
        f"Window: {report['window_start']} to {report['window_end']}",
        f"macOS runner minutes: {report['runner_minutes']:.2f}",
        f"Repositories checked: {report['repositories_checked']}",
    ]
    threshold = report["threshold_minutes_per_bucket"]
    if threshold is not None:
        lines.append(f"Threshold per bucket: {threshold:g} minutes")
        lines.append(
            "Threshold exceeded" if report["threshold_exceeded"] else "Within threshold"
        )
    lines.extend(
        f"{bucket['start']}: {bucket['runner_minutes']:.2f} minutes"
        for bucket in report["buckets"]
    )
    for entry in report.get("repository_usage", []):
        lines.append(f"{entry['repository']}: {entry['runner_minutes']:.2f} minutes")
    lines.append(f"Method: {report['method']}")
    lines.append("Limitations:")
    lines.extend(f"- {limitation}" for limitation in report["limitations"])
    return "\n".join(lines)


def notify_failure() -> None:
    """Send a fixed, local-only macOS notification; never include report data."""
    if sys.platform != "darwin":
        return
    script = 'display notification "GitHub Actions usage monitor failed." with title "Usage monitor"'
    try:
        subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            check=False,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument(
        "--owner", help="GitHub user whose owned repositories to inspect"
    )
    scope.add_argument(
        "--org", help="GitHub organization whose repositories to inspect"
    )
    parser.add_argument("--period", choices=("hourly", "daily"), default="hourly")
    parser.add_argument(
        "--profile", help="JSON profile containing thresholds and report defaults"
    )
    parser.add_argument("--hourly-threshold-minutes", type=float)
    parser.add_argument("--daily-threshold-minutes", type=float)
    parser.add_argument("--hourly-lookback", type=int)
    parser.add_argument("--daily-lookback", type=int)
    parser.add_argument("--visibility", choices=("all", "private", "public"))
    parser.add_argument(
        "--notify-failures", dest="notify_on_failure", action="store_true", default=None
    )
    parser.add_argument(
        "--no-notify-failures",
        dest="notify_on_failure",
        action="store_false",
        default=None,
    )
    parser.add_argument(
        "--report-mode", choices=("private", "aggregate", "detailed"), default="private"
    )
    parser.add_argument("--format", choices=("text", "json"), default="text")
    return parser


def main(argv: Sequence[str] | None = None, *, gh: GhApiClient | None = None) -> int:
    args = build_parser().parse_args(argv)
    overrides = {
        "hourly_threshold_minutes": args.hourly_threshold_minutes,
        "daily_threshold_minutes": args.daily_threshold_minutes,
        "hourly_lookback": args.hourly_lookback,
        "daily_lookback": args.daily_lookback,
        "visibility": args.visibility,
        "notify_on_failure": args.notify_on_failure,
    }
    notify = True
    try:
        scope = (
            Scope("owner", args.owner)
            if args.owner is not None
            else Scope("org", args.org)
        )
        config = load_config(args.profile, overrides)
        notify = config.notify_on_failure
        report = collect_report(
            scope,
            config,
            args.period,
            gh=gh,
            report_mode=args.report_mode,
        )
        output = (
            json.dumps(report, indent=2, sort_keys=True)
            if args.format == "json"
            else render_text(report)
        )
        print(output)
        if report["threshold_exceeded"]:
            if notify:
                notify_failure()
            return 2
        return 0
    except MonitorError as exc:
        print(f"usage monitor failed: {exc}", file=sys.stderr)
        if notify:
            notify_failure()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
