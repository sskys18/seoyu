import csv
import hashlib
import json
from datetime import datetime
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from mac.dispatch import DispatchStore, Receipt
from ops import profile_check
from workspace.control import ControlError, evaluate_control, main

RELEASE = "a" * 40
SEOUL = ZoneInfo("Asia/Seoul")
SCHEDULE = "1 8 * * *"


@pytest.fixture(autouse=True)
def isolate_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(profile_check, "ROOT", tmp_path / "checkout")
    outside = {parent / ".git" for parent in tmp_path.parents}
    exists = Path.exists
    monkeypatch.setattr(
        Path, "exists", lambda path: path not in outside and exists(path)
    )


def _module(host, name, *, inventory_prefix, enabled=True, requires=(), **fields):
    inventory = inventory_prefix + ":" + hashlib.sha256(name.encode()).hexdigest()
    module = {
        "id": f"{host}:{name}",
        "kind": "maintenance",
        "inventory": inventory,
        "enabled": enabled,
        "state": f"jobs/{name}",
        "requires": list(requires),
    }
    if fields.get("trigger") == "cron":
        module.update(
            trigger="cron",
            schedule=fields.get("schedule", SCHEDULE),
            timezone=fields.get("timezone", "Asia/Seoul"),
        )
    else:
        trigger = fields.get("trigger", "systemd")
        inventory_trigger = fields.get("inventory_trigger", trigger + " service")
        timezone = fields.get("inventory_timezone", "N/A")
        module.update(
            trigger=trigger,
            activationDigest=hashlib.sha256(
                f"{inventory_trigger}\0{timezone}".encode()
            ).hexdigest(),
        )
    module.update(
        {
            key: value
            for key, value in fields.items()
            if key not in {"inventory_trigger", "inventory_timezone"}
        }
    )
    return module


def _write_private(root: Path, relative: str, raw: bytes) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    path.write_bytes(raw)
    path.chmod(0o600)


def _prepare(root: Path, host: str, modules: list[dict], *, external_ids=()):
    targets = {"mac": "f" * 64, "oci": "e" * 64}
    target = {"host": host, "release": RELEASE, "modules": modules}
    target_raw = json.dumps(target, sort_keys=True, separators=(",", ":")).encode()
    targets[host] = hashlib.sha256(target_raw).hexdigest()
    _write_private(root, f"targets/{host}.json", target_raw)
    profile = {
        "schema": "seoyu-profile/1",
        "release": RELEASE,
        "targets": targets,
    }
    _write_private(
        root,
        "profile.json",
        json.dumps(profile, sort_keys=True, separators=(",", ":")).encode(),
    )

    header = ["host", "id", "enabled", "trigger", "timezone", "new_entry"]
    rows = []
    for module in modules:
        trigger = module["trigger"]
        timezone = module.get("timezone", "N/A")
        if trigger == "cron":
            trigger = module["schedule"]
        elif trigger == "systemd":
            trigger = "systemd service"
        elif trigger == "timer":
            trigger = "systemd timer; OnBootSec=30s;OnUnitActiveSec=1m"
        row = {
            "host": host,
            "id": module["inventory"],
            "enabled": str(module["enabled"]).lower(),
            "trigger": trigger,
            "timezone": timezone,
            "new_entry": (
                "observe-only" if module["inventory"] in external_ids else "fixture"
            ),
        }
        rows.append(row)
    buffer = StringIO()
    writer = csv.DictWriter(buffer, fieldnames=header, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    _write_private(root, "inventory/rows.csv", buffer.getvalue().encode())


def _cron_module(name="daily", *, enabled=True, requires=(), **fields):
    return _module(
        "oci",
        name,
        inventory_prefix="cron",
        enabled=enabled,
        requires=requires,
        trigger="cron",
        **fields,
    )


def test_dry_evaluation_uses_validated_profile_and_never_calls_callback(tmp_path):
    job = _cron_module()
    _prepare(tmp_path, "oci", [job])
    calls = []
    now = datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL)

    result = evaluate_control(
        tmp_path.resolve(),
        "oci",
        RELEASE,
        grants={job["inventory"]},
        now=now,
        callbacks={job["id"]: lambda: calls.append("ran") or Receipt("r1", "success")},
    )

    assert len(result) == 1
    assert result[0].due is True
    assert result[0].reason == "cron"
    assert result[0].slot == now
    assert result[0].dispatch is None
    assert calls == []


def test_scheduled_callback_is_durably_idempotent(tmp_path):
    job = _cron_module()
    _prepare(tmp_path / "profile", "oci", [job])
    store = DispatchStore(tmp_path / "dispatch-state")
    calls = []

    def callback():
        calls.append("ran")
        return Receipt("daily-run", "success")

    arguments = {
        "profile_root": (tmp_path / "profile").resolve(),
        "host": "oci",
        "release": RELEASE,
        "grants": {job["inventory"]},
        "now": datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL),
        "callbacks": {job["id"]: callback},
        "store": store,
        "execute": True,
    }
    first = evaluate_control(**arguments)[0]
    second = evaluate_control(**arguments)[0]

    assert first.dispatch is not None and first.dispatch.status == "success"
    assert second.dispatch == first.dispatch
    assert calls == ["ran"]


def test_missing_or_mismatched_grants_are_rejected(tmp_path):
    job = _cron_module()
    _prepare(tmp_path, "oci", [job])
    common = (tmp_path.resolve(), "oci", RELEASE)
    with pytest.raises(ControlError, match="requires an explicit grant"):
        evaluate_control(
            *common,
            grants=(),
            now=datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL),
        )
    with pytest.raises(ControlError, match="does not match"):
        evaluate_control(
            *common,
            grants={"cron:" + "0" * 64},
            now=datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL),
        )


def test_disabled_profile_row_cannot_be_granted_or_dispatched(tmp_path):
    job = _cron_module(enabled=False)
    _prepare(tmp_path, "oci", [job])

    with pytest.raises(ControlError, match="does not match"):
        evaluate_control(
            tmp_path.resolve(),
            "oci",
            RELEASE,
            grants={job["inventory"]},
            now=datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL),
        )


def test_inventory_schedule_mismatch_is_rejected_by_projection(tmp_path):
    job = _cron_module()
    _prepare(tmp_path, "oci", [job])
    inventory = tmp_path / "inventory/rows.csv"
    inventory.write_text(inventory.read_text().replace(SCHEDULE, "2 8 * * *"))

    with pytest.raises(ValueError, match="schedule drift"):
        evaluate_control(
            tmp_path.resolve(),
            "oci",
            RELEASE,
            grants={job["inventory"]},
            now=datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL),
        )


def test_external_observation_rows_cannot_be_granted_or_dispatched(tmp_path):
    external = _module(
        "oci",
        "external-watch",
        inventory_prefix="service",
        kind="monitoring",
        management="external",
    )
    _prepare(
        tmp_path,
        "oci",
        [external],
        external_ids={external["inventory"]},
    )

    with pytest.raises(ControlError, match="external-only"):
        evaluate_control(
            tmp_path.resolve(),
            "oci",
            RELEASE,
            grants={external["inventory"]},
            callbacks={external["id"]: lambda: Receipt("unexpected", "success")},
        )


def test_manager_bound_mac_rows_are_not_dispatchable(tmp_path):
    manager = _module(
        "mac",
        "launch-agent",
        inventory_prefix="mac",
        trigger="launchd",
        inventory_trigger="launchd",
    )
    manager["kind"] = "dispatch"
    _prepare(tmp_path, "mac", [manager])

    with pytest.raises(ControlError, match="manager-bound"):
        evaluate_control(
            tmp_path.resolve(),
            "mac",
            RELEASE,
            grants={manager["inventory"]},
            callbacks={manager["id"]: lambda: Receipt("unexpected", "success")},
        )


def test_dependencies_must_be_explicitly_ready(tmp_path):
    dependency = _module(
        "oci",
        "base",
        inventory_prefix="service",
        trigger="systemd",
    )
    job = _cron_module(requires=(dependency["id"],))
    _prepare(tmp_path, "oci", [job, dependency])
    now = datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL)
    arguments = {
        "profile_root": tmp_path.resolve(),
        "host": "oci",
        "release": RELEASE,
        "grants": {job["inventory"]},
        "now": now,
    }

    waiting = evaluate_control(**arguments)[0]
    ready = evaluate_control(
        **arguments,
        available_dependencies={dependency["id"]},
    )[0]

    assert waiting.due is False
    assert waiting.reason == "missing_dependencies"
    assert ready.due is True


def test_command_strings_are_not_accepted_as_callbacks(tmp_path):
    job = _cron_module()
    _prepare(tmp_path, "oci", [job])

    with pytest.raises(ControlError, match="commands are not"):
        evaluate_control(
            tmp_path.resolve(),
            "oci",
            RELEASE,
            grants={job["inventory"]},
            callbacks={job["id"]: "touch /tmp/control-must-not-run"},
        )


def test_cli_is_dry_evaluation_only(tmp_path, capsys):
    job = _cron_module()
    _prepare(tmp_path, "oci", [job])
    exit_code = main(
        [
            "--profile-root",
            str(tmp_path.resolve()),
            "--host",
            "oci",
            "--release",
            RELEASE,
            "--grant",
            job["inventory"],
            "--now",
            "2026-02-02T08:01:00+09:00",
        ]
    )

    output = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert output["mode"] == "dry-evaluation"
    assert output["jobs"][0]["due"] is True
    assert "dispatch" not in output["jobs"][0]
