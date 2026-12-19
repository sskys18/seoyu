#!/usr/bin/env python3
"""Publish gajae-way and Telegram health signals for node_exporter's textfile collector."""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import pwd
import sqlite3
import subprocess
import time

DATA = pathlib.Path("/workspace/tg/data")
GATEWAY_DB = pathlib.Path("/home/ubuntu/.gajaeway/gateway.db")
TG_DB = DATA / "tg.db"
LISTING_FEED_DATA = pathlib.Path("/home/ubuntu/.gajaeway/workspace/data")
OUTPUT = pathlib.Path("/var/lib/node_exporter/textfile_collector/gajaeway-health.prom")
USER_SERVICES = (
    "gajaeway-broker",
    "gajaeway-gateway",
    "gajaeway-adapter-telegram",
    "youtube-sync",
)
PROCESSES = {
    "collector": b"node /workspace/tg/collector.js",
    "alertd": b"node /workspace/tg/alert/alertd.js",
}
LOGS = ("collector.log", "alert.log")


def user_service_active(service: str) -> bool:
    uid = pwd.getpwnam("ubuntu").pw_uid
    runtime_dir = f"/run/user/{uid}"
    result = subprocess.run(
        [
            "runuser",
            "-u",
            "ubuntu",
            "--",
            "env",
            f"XDG_RUNTIME_DIR={runtime_dir}",
            f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime_dir}/bus",
            "/usr/bin/systemctl",
            "--user",
            "is-active",
            service,
        ],
        capture_output=True,
        check=False,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "active"


def process_up(command_prefix: bytes) -> bool:
    for entry in pathlib.Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").strip()
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if command.startswith(command_prefix):
            return True
    return False


def log_mtime(name: str) -> float:
    try:
        return (DATA / name).stat().st_mtime
    except FileNotFoundError:
        return 0.0


def listing_feed_state() -> tuple[int, float, int]:
    feed = LISTING_FEED_DATA / "listing-feed.json"
    try:
        mtime = feed.stat().st_mtime
    except OSError:
        return 0, 0.0, 0

    log = LISTING_FEED_DATA / "listing-feed.log"
    try:
        with log.open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            if end:
                stream.seek(end - 1)
                if stream.read(1) == b"\n":
                    end -= 1
            error_line = 0
            needle = b" error: "
            overlap = b""
            while end:
                start = max(0, end - 4096)
                stream.seek(start)
                chunk = stream.read(end - start)
                newline = chunk.rfind(b"\n")
                segment = chunk[newline + 1 :] if newline >= 0 else chunk
                if needle in segment + overlap:
                    error_line = 1
                    break
                if newline >= 0 or start == 0:
                    break
                overlap = chunk[: len(needle) - 1]
                end = start
    except OSError:
        return 1, mtime, 0
    return 1, mtime, error_line


def release_state() -> tuple[int, float]:
    path = DATA / "trending-release.json"
    try:
        mtime = path.stat().st_mtime
        held = int(json.loads(path.read_text(encoding="utf-8")).get("phase") == "held")
        return held, mtime
    except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return 0, 0.0


def tg_webhook_failures(now: int) -> int:
    with sqlite3.connect(f"file:{TG_DB}?mode=ro", uri=True, timeout=5) as db:
        row = db.execute(
            "SELECT count(*) FROM webhook_log WHERE ok=0 AND ts>?",
            (now - 3600,),
        ).fetchone()
    return int(row[0])


def gateway_webhook_failures(now: float, db_path: pathlib.Path = GATEWAY_DB) -> dict[str, int]:
    """Count unrecovered gajae-way webhook events that failed during the last hour."""
    cutoff = datetime.datetime.fromtimestamp(now - 3600, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as db:
        rows = db.execute(
            """
            SELECT m.name,
                   count(DISTINCT CASE WHEN e.stage='failed_no_retry'
                                        AND EXISTS (SELECT 1 FROM monitor_failures AS f
                                                    WHERE f.event_id=e.event_id AND f.failed_at>=?)
                                       THEN e.event_id END)
            FROM monitors AS m
            LEFT JOIN monitor_events AS e ON e.monitor_id=m.monitor_id
            WHERE json_extract(m.trigger_json, '$.kind')='webhook'
              AND m.name<>'ops-alert'
            GROUP BY m.name
            """,
            (cutoff,),
        ).fetchall()
    return {name: int(count) for name, count in rows}


def monitor_stages(now: float, db_path: pathlib.Path = GATEWAY_DB) -> tuple[dict[tuple[str, str], int], dict[str, float]]:
    """Count enabled gajae-way monitor events by stage over 24 hours and return latest successful events."""
    cutoff = datetime.datetime.fromtimestamp(now - 86400, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as db:
        stages = db.execute(
            "SELECT m.name, e.stage, count(*) FROM monitor_events AS e JOIN monitors AS m ON m.monitor_id=e.monitor_id "
            "WHERE m.enabled=1 AND e.fired_at>=? GROUP BY m.name, e.stage",
            (cutoff,),
        ).fetchall()
        last = db.execute(
            "SELECT m.name, max(e.fired_at) FROM monitors AS m LEFT JOIN monitor_events AS e "
            "ON e.monitor_id=m.monitor_id AND e.stage IN ('delivered','authored_no_delivery') "
            "WHERE m.enabled=1 GROUP BY m.name"
        ).fetchall()
    counts = {(name, stage): int(n) for name, stage, n in stages}
    last_ok = {
        name: datetime.datetime.fromisoformat(fired.replace("Z", "+00:00")).timestamp() if fired else 0.0
        for name, fired in last
    }
    return counts, last_ok


def render() -> str:
    now = time.time()
    lines = [
        "# HELP gajaeway_health_user_service_active Whether a gajae-way user service is active.",
        "# TYPE gajaeway_health_user_service_active gauge",
    ]
    for service in USER_SERVICES:
        value = int(user_service_active(service))
        lines.append(f'gajaeway_health_user_service_active{{service="{service}"}} {value}')

    lines.extend(
        (
            "# HELP gajaeway_health_process_up Whether a Telegram process is running.",
            "# TYPE gajaeway_health_process_up gauge",
        )
    )
    for process, command in PROCESSES.items():
        lines.append(f'gajaeway_health_process_up{{process="{process}"}} {int(process_up(command))}')

    lines.extend(
        (
            "# HELP gajaeway_health_log_mtime_seconds Modification time of a monitored log.",
            "# TYPE gajaeway_health_log_mtime_seconds gauge",
        )
    )
    for name in LOGS:
        lines.append(f'gajaeway_health_log_mtime_seconds{{file="{name}"}} {log_mtime(name):.3f}')

    listing_present, listing_mtime, listing_error = listing_feed_state()
    lines.extend(
        (
            "# HELP gajaeway_health_listing_feed_present Whether sources-listing feed state exists.",
            "# TYPE gajaeway_health_listing_feed_present gauge",
            f"gajaeway_health_listing_feed_present {listing_present}",
            "# HELP gajaeway_health_listing_feed_mtime_seconds Modification time of listing-feed.json.",
            "# TYPE gajaeway_health_listing_feed_mtime_seconds gauge",
            f"gajaeway_health_listing_feed_mtime_seconds {listing_mtime:.3f}",
            "# HELP gajaeway_health_listing_feed_error Whether the last listing-feed log line is an error.",
            "# TYPE gajaeway_health_listing_feed_error gauge",
            f"gajaeway_health_listing_feed_error {listing_error}",
        )
    )

    held, release_mtime = release_state()
    stages, last_ok = monitor_stages(now)
    lines.extend(
        (
            "# HELP gajaeway_health_release_held Whether the trending release is held.",
            "# TYPE gajaeway_health_release_held gauge",
            f"gajaeway_health_release_held {held}",
            "# HELP gajaeway_health_release_mtime_seconds Modification time of trending-release.json.",
            "# TYPE gajaeway_health_release_mtime_seconds gauge",
            f"gajaeway_health_release_mtime_seconds {release_mtime:.3f}",
            "# HELP gajaeway_health_tg_webhook_failures_last_hour Failed alertd webhook posts in the last hour.",
            "# TYPE gajaeway_health_tg_webhook_failures_last_hour gauge",
            f"gajaeway_health_tg_webhook_failures_last_hour {tg_webhook_failures(int(now))}",
            "# HELP gajaeway_health_gateway_webhook_failures_last_hour Unrecovered gajae-way webhook monitor events in the last hour.",
            "# TYPE gajaeway_health_gateway_webhook_failures_last_hour gauge",
            *(
                f'gajaeway_health_gateway_webhook_failures_last_hour{{monitor="{name}"}} {count}'
                for name, count in sorted(gateway_webhook_failures(now).items())
            ),
            "# HELP gajaeway_health_monitor_events_24h gajae-way monitor events by stage in the last 24 hours.",
            "# TYPE gajaeway_health_monitor_events_24h gauge",
            *(
                f'gajaeway_health_monitor_events_24h{{monitor="{name}",stage="{stage}"}} {count}'
                for (name, stage), count in sorted(stages.items())
            ),
            "# HELP gajaeway_health_monitor_last_ok_seconds Newest delivered or authored event per enabled monitor (unix time).",
            "# TYPE gajaeway_health_monitor_last_ok_seconds gauge",
            *(
                f'gajaeway_health_monitor_last_ok_seconds{{monitor="{name}"}} {last:.0f}'
                for name, last in sorted(last_ok.items())
            ),
            "# HELP gajaeway_health_oci_reboot_required Whether OCI has a pending reboot requirement.",
            "# TYPE gajaeway_health_oci_reboot_required gauge",
            f"gajaeway_health_oci_reboot_required {int(pathlib.Path('/var/run/reboot-required').exists())}",
            "# HELP gajaeway_health_metrics_success Whether this exporter completed successfully.",
            "# TYPE gajaeway_health_metrics_success gauge",
            "gajaeway_health_metrics_success 1",
        )
    )
    return "\n".join(lines) + "\n"


def main() -> None:
    content = render()
    pending = OUTPUT.with_name(OUTPUT.name + ".new")
    pending.write_text(content, encoding="utf-8")
    pending.chmod(0o644)
    os.replace(pending, OUTPUT)


if __name__ == "__main__":
    main()
