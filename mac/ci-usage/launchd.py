"""Pure launchd plist renderer. It does not read host state or install jobs."""

from __future__ import annotations

import plistlib
import re
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,127}$")
SCHEDULE_RANGES = {
    "Minute": (0, 59),
    "Hour": (0, 23),
    "Day": (1, 31),
    "Month": (1, 12),
    "Weekday": (0, 7),
}
MAX_PLIST_INTEGER = (1 << 63) - 1


def _calendar_interval(value: Any) -> dict[str, int] | list[dict[str, int]]:
    schedules = value if isinstance(value, list) else [value]
    if not schedules:
        raise ValueError("start_calendar_interval must not be empty")

    intervals: list[dict[str, int]] = []
    for schedule in schedules:
        if not isinstance(schedule, Mapping) or not schedule:
            raise ValueError("start_calendar_interval must contain non-empty mappings")
        if set(schedule) - SCHEDULE_RANGES.keys():
            raise ValueError("start_calendar_interval contains an unsupported field")

        interval: dict[str, int] = {}
        for key, item in schedule.items():
            minimum, maximum = SCHEDULE_RANGES[key]
            if (
                isinstance(item, bool)
                or not isinstance(item, int)
                or not minimum <= item <= maximum
            ):
                raise ValueError(f"start_calendar_interval {key} is out of range")
            interval[key] = item
        intervals.append(interval)

    return intervals if isinstance(value, list) else intervals[0]


def render_launch_agent(data: Mapping[str, Any]) -> str:
    """Return an XML plist from explicit input data without filesystem/process access."""
    if not isinstance(data, Mapping):
        raise TypeError("launchd input must be a mapping")
    required = {"label", "program_arguments"}
    activation_keys = {
        "start_calendar_interval",
        "start_interval",
        "watch_paths",
    }
    allowed = required | activation_keys | {"run_at_load"}
    keys = set(data)
    if not required <= keys:
        raise ValueError("launchd input requires label and program_arguments")
    if keys - allowed:
        raise ValueError("launchd input contains an unsupported field")

    label = data["label"]
    arguments = data["program_arguments"]
    if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
        raise ValueError("launchd label is invalid")
    if (
        not isinstance(arguments, list)
        or not arguments
        or any(
            not isinstance(value, str) or not value or "\0" in value
            for value in arguments
        )
    ):
        raise ValueError("program_arguments must be a non-empty list of strings")

    triggers = keys & activation_keys
    if len(triggers) > 1:
        raise ValueError("launchd activation triggers are contradictory")

    run_at_load = data.get("run_at_load", False)
    if run_at_load is not True and run_at_load is not False:
        raise ValueError("run_at_load must be a boolean")
    if not triggers and not run_at_load:
        raise ValueError("launchd input requires an activation trigger or run_at_load")

    payload = {
        "Label": label,
        "ProgramArguments": list(arguments),
        "RunAtLoad": run_at_load,
        "KeepAlive": False,
    }
    if "start_calendar_interval" in triggers:
        payload["StartCalendarInterval"] = _calendar_interval(
            data["start_calendar_interval"]
        )
    elif "start_interval" in triggers:
        interval = data["start_interval"]
        if (
            isinstance(interval, bool)
            or not isinstance(interval, int)
            or not 1 <= interval <= MAX_PLIST_INTEGER
        ):
            raise ValueError("start_interval must be a positive plist integer")
        payload["StartInterval"] = interval
    elif "watch_paths" in triggers:
        paths = data["watch_paths"]
        if not isinstance(paths, list) or not paths:
            raise ValueError("watch_paths must be a non-empty list of absolute paths")
        if any(
            not isinstance(path, str)
            or "\0" in path
            or not PurePosixPath(path).is_absolute()
            or ".." in PurePosixPath(path).parts
            for path in paths
        ):
            raise ValueError("watch_paths must contain absolute paths without traversal")
        payload["WatchPaths"] = list(paths)

    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")
