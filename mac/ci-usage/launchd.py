"""Pure launchd plist renderer. It does not read host state or install jobs."""

from __future__ import annotations

import plistlib
import re
from collections.abc import Mapping
from typing import Any

LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,127}$")
SCHEDULE_RANGES = {
    "Minute": (0, 59),
    "Hour": (0, 23),
    "Day": (1, 31),
    "Month": (1, 12),
    "Weekday": (0, 7),
}


def render_launch_agent(data: Mapping[str, Any]) -> str:
    """Return an XML plist from explicit input data without filesystem/process access."""
    if not isinstance(data, Mapping):
        raise TypeError("launchd input must be a mapping")
    if set(data) != {"label", "program_arguments", "start_calendar_interval"}:
        raise ValueError(
            "launchd input requires label, program_arguments, and start_calendar_interval"
        )

    label = data["label"]
    arguments = data["program_arguments"]
    schedule = data["start_calendar_interval"]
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
    if not isinstance(schedule, Mapping) or not schedule:
        raise ValueError("start_calendar_interval must be a non-empty mapping")
    if set(schedule) - SCHEDULE_RANGES.keys():
        raise ValueError("start_calendar_interval contains an unsupported field")

    interval: dict[str, int] = {}
    for key, value in schedule.items():
        minimum, maximum = SCHEDULE_RANGES[key]
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not minimum <= value <= maximum
        ):
            raise ValueError(f"start_calendar_interval {key} is out of range")
        interval[key] = value

    payload = {
        "Label": label,
        "ProgramArguments": list(arguments),
        "StartCalendarInterval": interval,
        "RunAtLoad": False,
        "KeepAlive": False,
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")
