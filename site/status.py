"""Render aggregate-only status HTML into a private, inert staging directory."""

from __future__ import annotations

import math
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_OUTPUT_NAME = "index.html"
_MAX_SAFE_INTEGER = (1 << 53) - 1
_USAGE_FIELDS = frozenset({"runner_minutes", "repositories_checked", "workflow_runs"})
_HEALTH_FIELDS = frozenset({"healthy", "degraded", "unavailable"})
_SOURCE_ROOT = Path(__file__).resolve().parents[1]


class StatusInputError(ValueError):
    """The supplied metrics do not match the approved aggregate schema."""


class StatusStagingError(ValueError):
    """The output location is not an acceptable private staging directory."""


def _exact_object(value: object, expected: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise StatusInputError("invalid status metrics")
    try:
        if set(value.keys()) != expected:
            raise StatusInputError("invalid status metrics")
    except (TypeError, ValueError):
        raise StatusInputError("invalid status metrics") from None
    return value


def _count(value: object) -> int:
    if type(value) is not int or value < 0 or value > _MAX_SAFE_INTEGER:
        raise StatusInputError("invalid status metrics")
    return value


def _minutes(value: object) -> int | float:
    if type(value) is int:
        if value < 0 or value > _MAX_SAFE_INTEGER:
            raise StatusInputError("invalid status metrics")
        return value
    if (
        type(value) is float
        and math.isfinite(value)
        and 0 <= value <= _MAX_SAFE_INTEGER
        and math.copysign(1.0, value) > 0
    ):
        return value
    raise StatusInputError("invalid status metrics")


def validate_metrics(data: object) -> dict[str, dict[str, int | float]]:
    """Validate and copy the two fixed, numeric-only aggregate sections."""
    root = _exact_object(data, frozenset({"usage", "health"}))
    usage = _exact_object(root["usage"], _USAGE_FIELDS)
    health = _exact_object(root["health"], _HEALTH_FIELDS)
    normalized = {
        "usage": {
            "runner_minutes": _minutes(usage["runner_minutes"]),
            "repositories_checked": _count(usage["repositories_checked"]),
            "workflow_runs": _count(usage["workflow_runs"]),
        },
        "health": {
            "healthy": _count(health["healthy"]),
            "degraded": _count(health["degraded"]),
            "unavailable": _count(health["unavailable"]),
        },
    }
    if sum(normalized["health"].values()) > _MAX_SAFE_INTEGER:
        raise StatusInputError("invalid status metrics")
    return normalized


def _render_validated(metrics: dict[str, dict[str, int | float]]) -> str:
    usage = metrics["usage"]
    health = metrics["health"]
    total_services = sum(health.values())
    if total_services == 0:
        overall_state = "No service data"
    elif health["unavailable"]:
        overall_state = "Unavailable"
    elif health["degraded"]:
        overall_state = "Degraded"
    else:
        overall_state = "Healthy"

    runner_minutes = f"{float(usage['runner_minutes']):,.2f}"
    repositories_checked = f"{usage['repositories_checked']:,d}"
    workflow_runs = f"{usage['workflow_runs']:,d}"
    healthy = f"{health['healthy']:,d}"
    degraded = f"{health['degraded']:,d}"
    unavailable = f"{health['unavailable']:,d}"
    services_total = f"{total_services:,d}"

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
  <title>Service status</title>
  <style>
    :root {{ color-scheme: light dark; font-family: system-ui, sans-serif; }}
    body {{ margin: 2rem auto; max-width: 52rem; padding: 0 1rem; line-height: 1.5; }}
    h1 {{ margin-bottom: 0.25rem; }}
    .note {{ color: #666; }}
    .state {{ font-weight: 700; }}
    dl {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(13rem, 1fr)); gap: 0.75rem; }}
    dl div {{ border: 1px solid #8888; border-radius: 0.5rem; padding: 0.8rem; }}
    dt {{ font-size: 0.9rem; }}
    dd {{ font-size: 1.35rem; font-weight: 650; margin: 0.25rem 0 0; }}
  </style>
</head>
<body>
  <main>
    <h1>Service status</h1>
    <p class="note">Aggregated usage estimates and service counts only. This static page is not a live monitor.</p>
    <section aria-labelledby="usage-heading">
      <h2 id="usage-heading">Usage</h2>
      <dl>
        <div><dt>Estimated runner minutes</dt><dd>{runner_minutes}</dd></div>
        <div><dt>Repositories checked</dt><dd>{repositories_checked}</dd></div>
        <div><dt>Workflow runs observed</dt><dd>{workflow_runs}</dd></div>
      </dl>
    </section>
    <section aria-labelledby="health-heading">
      <h2 id="health-heading">Service health</h2>
      <p>Overall state: <span class="state">{overall_state}</span></p>
      <dl>
        <div><dt>Total services</dt><dd>{services_total}</dd></div>
        <div><dt>Healthy</dt><dd>{healthy}</dd></div>
        <div><dt>Degraded</dt><dd>{degraded}</dd></div>
        <div><dt>Unavailable</dt><dd>{unavailable}</dd></div>
      </dl>
    </section>
  </main>
</body>
</html>
"""


def render_status(data: object) -> str:
    """Return self-contained static HTML for approved aggregate metrics."""
    return _render_validated(validate_metrics(data))


def _path_argument(value: str | os.PathLike[str]) -> Path:
    try:
        raw = os.fspath(value)
        if type(raw) is not str or not raw:
            raise StatusStagingError("staging location rejected")
        path = Path(raw)
        if ".." in path.parts:
            raise StatusStagingError("staging location rejected")
        if not path.is_absolute():
            path = Path.cwd() / path
        return path
    except (OSError, RuntimeError, TypeError, ValueError):
        raise StatusStagingError("staging location rejected") from None


def _inside(parent: Path, child: Path) -> bool:
    return child == parent or parent in child.parents


def _staging_directory(
    staging_dir: str | os.PathLike[str], live_root: str | os.PathLike[str]
) -> Path:
    stage_path = _path_argument(staging_dir)
    live_path = _path_argument(live_root)
    try:
        stage_info = stage_path.lstat()
        if not stat.S_ISDIR(stage_info.st_mode):
            raise StatusStagingError("staging location rejected")
        stage = stage_path.resolve(strict=True)
        live = live_path.resolve(strict=True)
        if not live.is_dir():
            raise StatusStagingError("staging location rejected")
        if (
            _inside(stage, live)
            or _inside(live, stage)
            or _inside(_SOURCE_ROOT, stage)
            or _inside(stage, _SOURCE_ROOT)
        ):
            raise StatusStagingError("staging location rejected")
        mode = stat.S_IMODE(stage_info.st_mode)
        if (
            stage_info.st_uid != os.geteuid()
            or mode & 0o077
            or mode & 0o700 != 0o700
            or mode & 0o7000
        ):
            raise StatusStagingError("staging location rejected")
        return stage
    except (OSError, RuntimeError, TypeError, ValueError):
        raise StatusStagingError("staging location rejected") from None


def _remove_partial(directory_fd: int, expected: os.stat_result) -> None:
    try:
        current = os.stat(_OUTPUT_NAME, dir_fd=directory_fd, follow_symlinks=False)
        if (
            stat.S_ISREG(current.st_mode)
            and current.st_dev == expected.st_dev
            and current.st_ino == expected.st_ino
        ):
            os.unlink(_OUTPUT_NAME, dir_fd=directory_fd)
    except OSError:
        pass


def stage_status(
    data: object,
    staging_dir: str | os.PathLike[str],
    live_root: str | os.PathLike[str],
) -> Path:
    """Create a new private ``index.html`` outside source and live roots.

    The staging directory must already exist, be owned by the current user,
    and have owner-only read/write/execute permissions. Existing output is
    never overwritten. This function does not publish or activate the page.
    """
    html = _render_validated(validate_metrics(data)).encode("utf-8")
    directory = _staging_directory(staging_dir, live_root)
    directory_fd = -1
    output_fd = -1
    created_info: os.stat_result | None = None
    try:
        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        directory_flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        directory_fd = os.open(directory, directory_flags)
        directory_info = os.fstat(directory_fd)
        if (
            not stat.S_ISDIR(directory_info.st_mode)
            or directory_info.st_uid != os.geteuid()
            or stat.S_IMODE(directory_info.st_mode) & 0o077
            or stat.S_IMODE(directory_info.st_mode) & 0o700 != 0o700
            or stat.S_IMODE(directory_info.st_mode) & 0o7000
        ):
            raise StatusStagingError("staging location rejected")
        output_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        output_flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        output_fd = os.open(_OUTPUT_NAME, output_flags, 0o600, dir_fd=directory_fd)
        created_info = os.fstat(output_fd)
        view = memoryview(html)
        while view:
            written = os.write(output_fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
        os.fsync(output_fd)
        os.close(output_fd)
        output_fd = -1
    except StatusStagingError:
        if created_info is not None and directory_fd >= 0:
            _remove_partial(directory_fd, created_info)
        raise
    except OSError:
        if output_fd >= 0:
            try:
                os.close(output_fd)
            except OSError:
                pass
        if created_info is not None and directory_fd >= 0:
            _remove_partial(directory_fd, created_info)
        raise StatusStagingError("status staging failed") from None
    finally:
        if directory_fd >= 0:
            os.close(directory_fd)
    return directory / _OUTPUT_NAME
