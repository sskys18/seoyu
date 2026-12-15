import hashlib
import json

import pytest

from ops.profile_check import project, validate_projection

SHA = "a" * 40


def test_monitor_identity_and_schedule_bound_to_inventory(tmp_path):
    identifier = "ee6da772-7de7-4798-97f2-7cf808653190"
    binding = "monitor:" + hashlib.sha256(identifier.encode()).hexdigest()
    digest = module(
        "feed",
        1,
        kind="digest",
        inventory=binding,
        monitor=identifier,
        trigger="cron",
        schedule="1 8 * * *",
        timezone="Asia/Seoul",
        route="oci:feed",
        acl="oci:owner",
    )
    prepare(tmp_path, [digest])
    rows = f"host,id,enabled,trigger,timezone\noci,{binding},true,cron 1 8 * * *,Asia/Seoul\n"
    write(tmp_path, "inventory/rows.csv", rows.encode())
    assert validate_projection(tmp_path, "oci", SHA)["modules"] == [digest]
    for drift in (rows.replace("Asia/Seoul", "UTC"), rows.replace("1 8", "1 9")):
        write(tmp_path, "inventory/rows.csv", drift.encode())
        with pytest.raises(ValueError, match="schedule drift"):
            validate_projection(tmp_path, "oci", SHA)
    prepare(tmp_path, [digest | {"monitor": "5f803a84-0ad2-4a87-a4c3-76ba70de7522"}])
    with pytest.raises(ValueError, match="monitor identity"):
        validate_projection(tmp_path, "oci", SHA)


def write(root, name, data):
    file = root / name
    file.parent.mkdir(exist_ok=True, mode=0o700)
    file.write_bytes(data)
    file.chmod(0o600)
    return hashlib.sha256(data).hexdigest()


def module(name, index, **kwargs):
    return {
        "id": "oci:" + name,
        "kind": "gateway",
        "enabled": True,
        "requires": [],
        "inventory": f"service:{index:064x}",
        **(
            {}
            if "monitor" in kwargs
            else {
                "trigger": "systemd",
                "activationDigest": hashlib.sha256(b"systemd service\0N/A").hexdigest(),
            }
        ),
        "state": name,
    } | kwargs


def prepare(root, modules):
    target = {"host": "oci", "release": SHA, "modules": modules}
    target_hash = write(root, "targets/oci.json", json.dumps(target).encode())
    write(
        root,
        "profile.json",
        json.dumps(
            {
                "schema": "seoyu-profile/1",
                "release": SHA,
                "targets": {"oci": target_hash, "mac": "f" * 64},
            }
        ).encode(),
    )
    inventory = "host,id,enabled,trigger,timezone\n" + "".join(
        f"oci,{m['inventory']},{str(m['enabled']).lower()},systemd service,N/A\n"
        for m in modules
    )
    write(root, "inventory/rows.csv", inventory.encode())


def test_timer_activation_is_pinned_and_required(tmp_path):
    trigger = "systemd timer; OnBootSec=30s;OnUnitActiveSec=1m"
    timer = module(
        "timer",
        1,
        trigger="timer",
        activationDigest=hashlib.sha256(f"{trigger}\0N/A".encode()).hexdigest(),
    )
    service = module("worker", 2, activatedBy="oci:timer", requires=["oci:timer"])
    prepare(tmp_path, [timer, service])
    f = tmp_path / "inventory/rows.csv"
    f.write_text(f.read_text().replace("systemd service", trigger, 1))
    result = validate_projection(tmp_path, "oci", SHA)
    assert result["modules"] == [timer, service]
    assert result["memory"]["seedDefaultMonitors"] is False
    f.write_text(f.read_text().replace("30s", "31s"))
    with pytest.raises(ValueError, match="activation drift"):
        validate_projection(tmp_path, "oci", SHA)
    prepare(tmp_path, [service])
    with pytest.raises(ValueError, match="timer dependency"):
        validate_projection(tmp_path, "oci", SHA)


def test_external_service_is_never_an_activation(tmp_path):
    external = module("metrics", 1, kind="monitoring", management="external")
    prepare(tmp_path, [external])
    with pytest.raises(ValueError, match="management drift"):
        validate_projection(tmp_path, "oci", SHA)
    path = tmp_path / "inventory/rows.csv"
    path.write_text(
        path.read_text()
        .replace("timezone\n", "timezone,new_entry\n")
        .replace("N/A\n", "N/A,observe-only\n")
    )
    result = validate_projection(tmp_path, "oci", SHA)
    assert result["modules"] == []
    assert result["observations"] == [external]
    prepare(tmp_path, [external | {"credential": "oci:secret"}])
    with pytest.raises(ValueError, match="observation-only"):
        validate_projection(tmp_path, "oci", SHA)


def test_isolated_target_and_order(tmp_path):
    base = module("base", 1)
    child = module("child", 2, requires=["oci:base"])
    prepare(tmp_path, [child, base, module("off", 3, kind="youtube", enabled=False)])
    assert validate_projection(tmp_path, "oci", SHA)["modules"] == [base, child]
    with pytest.raises(ValueError, match="release mismatch"):
        validate_projection(tmp_path, "oci", "b" * 40)
    (tmp_path / "targets/oci.json").write_text("{}")
    with pytest.raises(ValueError, match="drift"):
        validate_projection(tmp_path, "oci", SHA)


@pytest.mark.parametrize(
    "change",
    [
        {"route": "mac:wrong", "acl": "oci:team"},
        {"state": "../escape"},
        {"state": "/etc"},
        {"requires": ["oci:bad"]},
        {"requires": ["oci:missing"]},
        {"kind": "ci-usage"},
        {"kind": "telegram"},
        {"kind": "youtube"},
        {"command": "untrusted"},
        {"enabled": 1},
        {"kind": "digest", "route": "oci:feed", "acl": "oci:owner"},
        {"credential": "mac:private"},
    ],
)
def test_invalid_modules(tmp_path, change):
    prepare(tmp_path, [module("bad", 1, **change)])
    with pytest.raises(ValueError):
        validate_projection(tmp_path, "oci", SHA)


def test_profile_permissions_and_coverage(tmp_path):
    prepare(tmp_path, [])
    assert not validate_projection(tmp_path, "oci", SHA)["modules"]
    (tmp_path / "profile.json").chmod(0o644)
    with pytest.raises(ValueError, match="unsafe private file"):
        validate_projection(tmp_path, "oci", SHA)
    prepare(tmp_path, [module("app", 1)])
    write(tmp_path, "inventory/rows.csv", b"host,id,enabled\n")
    with pytest.raises(ValueError, match="coverage"):
        validate_projection(tmp_path, "oci", SHA)
    (tmp_path / ".git").mkdir()
    with pytest.raises(ValueError):
        project(tmp_path, "oci", SHA)


def test_overlap_and_disabled_dependency(tmp_path):
    prepare(tmp_path, [module("a", 1), module("b", 2, state="a/sub")])
    with pytest.raises(ValueError, match="overlapping"):
        validate_projection(tmp_path, "oci", SHA)
    prepare(
        tmp_path, [module("a", 1, enabled=False), module("b", 2, requires=["oci:a"])]
    )
    with pytest.raises(ValueError, match="dependency"):
        validate_projection(tmp_path, "oci", SHA)
