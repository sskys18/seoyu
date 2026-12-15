"""Validate private release bindings without reading credentials or activating services."""

import argparse
import csv
import hashlib
import io
import json
import os
import stat
import subprocess
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from ops.due_slots import Workflow

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "config/profile.schema.json").read_bytes())
HOST_KINDS = {
    "mac": {
        "ci-usage",
        "four-pillars",
        "backup",
        "monitoring",
        "blog",
        "knowledge",
        "dispatch",
        "maintenance",
        "inventory",
        "status",
        "sessions",
        "usage",
        "search",
        "collaboration",
        "youtube",
    },
    "oci": {
        "gateway",
        "telegram",
        "spread",
        "digest",
        "knowledge",
        "blog",
        "youtube",
        "calendar",
        "mail",
        "research",
        "monitoring",
        "dispatch",
        "maintenance",
        "inventory",
        "status",
        "sessions",
        "usage",
        "search",
        "collaboration",
        "control",
        "broker",
        "admin",
        "discord",
        "slack",
        "triage",
        "stars",
        "study",
        "tutor",
        "jobs",
        "security",
        "memory",
        "health",
        "brief",
        "images",
        "four-pillars",
    },
}


def private_file(root, name):
    path = root / name
    for folder in (root, path.parent):
        info = folder.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("unsafe private directory")
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o177
            or info.st_nlink != 1
        ):
            raise ValueError("unsafe private file")
        return stream.read()


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def validate(raw, target=False):
    obj = json.loads(raw, object_pairs_hook=unique_object)
    validator = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
    if target:
        validator = validator.evolve(schema=SCHEMA["$defs"]["target"])
    if not validator.is_valid(obj):
        raise ValueError("invalid profile schema")
    return obj


def project(root: Path, host: str, release: str):
    if (
        not root.is_absolute()
        or root.resolve(strict=True) != root
        or root.is_relative_to(ROOT)
    ):
        raise ValueError("private root must be canonical and outside the checkout")
    if any((ancestor / ".git").exists() for ancestor in (root, *root.parents)):
        raise ValueError("profile cannot be stored in a repository")
    return validate_projection(root, host, release)


def validate_projection(root: Path, host: str, release: str):
    if host not in HOST_KINDS:
        raise ValueError("unknown host")
    raw = private_file(root, "profile.json")
    profile = validate(raw)
    if profile["release"] != release:
        raise ValueError("profile release mismatch")
    target_raw = private_file(root, f"targets/{host}.json")
    digest = hashlib.sha256(target_raw).hexdigest()
    if digest != profile["targets"][host]:
        raise ValueError("target drift")
    target = validate(target_raw, target=True)
    if target["host"] != host or target["release"] != release:
        raise ValueError("target identity mismatch")
    modules = {}
    states = set()
    monitors = set()
    schedules = {}
    activations = {}
    for module in target["modules"]:
        key = module["id"]
        prefix = module["inventory"].split(":")[0]
        if (prefix == "mac") != (host == "mac"):
            raise ValueError("inventory host mismatch")
        trigger = module.get("trigger")
        if (prefix == "monitor") != ("monitor" in module):
            raise ValueError("monitor inventory binding missing or unexpected")
        if prefix in ("monitor", "cron"):
            if "activationDigest" in module or "activatedBy" in module:
                raise ValueError("unexpected service binding")
            allowed = (
                {"cron", "webhook", "watcher"}
                if prefix == "monitor"
                else {"cron", "@reboot"}
            )
            if trigger not in allowed:
                raise ValueError("invalid activation trigger")
            schedule = module.get("schedule")
            zone = module.get("timezone")
            Workflow(
                "cron" if trigger == "cron" else "event",
                schedule=schedule,
                timezone=zone,
            )
            expression = schedule if schedule else trigger
            if prefix == "monitor" and schedule:
                expression = "cron " + schedule
            schedules[module["inventory"]] = expression, zone or "N/A"
        else:
            allowed = {"launchd"} if host == "mac" else {"systemd", "timer"}
            if (
                trigger not in allowed
                or "activationDigest" not in module
                or "schedule" in module
            ):
                raise ValueError("invalid manager binding")
            activations[module["inventory"]] = module
        refs = [module[k] for k in ("id", "route", "acl", "credential") if k in module]
        if any(
            not ref.startswith(host + ":") or not ref.isprintable()
            for ref in refs + module["requires"]
        ):
            raise ValueError("cross-host reference")
        if module["kind"] not in HOST_KINDS[host]:
            raise ValueError("module not permitted on host")
        if "management" in module and (
            trigger != "systemd"
            or module["kind"] not in {"monitoring", "blog"}
            or module["requires"]
            or {"route", "acl", "credential", "activatedBy"} & module.keys()
        ):
            raise ValueError("external services are observation-only")
        state = Path(module["state"])
        if (
            not str(state).isprintable()
            or key in modules
            or any(
                state.is_relative_to(other) or other.is_relative_to(state)
                for other in states
            )
        ):
            raise ValueError("duplicate owner or overlapping state")
        if "monitor" in module:
            monitor = module["monitor"].lower()
            if (
                module["inventory"]
                != "monitor:" + hashlib.sha256(monitor.encode()).hexdigest()
            ):
                raise ValueError("monitor identity mismatch")
            if monitor in monitors:
                raise ValueError("duplicate monitor")
            monitors.add(monitor)
        if module["enabled"]:
            kind = module["kind"]
            if kind in (
                "telegram",
                "youtube",
                "mail",
                "calendar",
                "ci-usage",
            ) and not module.get("credential"):
                raise ValueError("missing credential reference")
            if kind in ("telegram", "spread", "digest") and not module.get("route"):
                raise ValueError("missing delivery permissions")
            if kind == "digest" and (
                module.get("schedule"),
                module.get("timezone"),
            ) != ("1 8 * * *", "Asia/Seoul"):
                raise ValueError("unexpected digest schedule")
        states.add(state)
        modules[key] = module
    for item in activations.values():
        if "activatedBy" not in item:
            continue
        timer = modules.get(item["activatedBy"])
        if (
            item["trigger"] != "systemd"
            or not timer
            or timer["trigger"] != "timer"
            or timer["enabled"] != item["enabled"]
            or timer["id"] not in item["requires"]
        ):
            raise ValueError("unverified timer dependency")
    enabled = {k for k, v in modules.items() if v["enabled"]}
    ordered = []
    done = set()
    while enabled:
        ready = sorted(k for k in enabled if done.issuperset(modules[k]["requires"]))
        if not ready:
            raise ValueError("unknown, disabled or cyclic dependency")
        ordered.extend(modules[k] for k in ready)
        done.update(ready)
        enabled.difference_update(ready)
    inventory = private_file(root, "inventory/rows.csv").decode()
    rows = csv.DictReader(io.StringIO(inventory))
    if not {"id", "host", "enabled"}.issubset(rows.fieldnames or []):
        raise ValueError("invalid inventory header")
    if len(set(rows.fieldnames)) != len(rows.fieldnames):
        raise ValueError("duplicate inventory header")
    found = {}
    for row in rows:
        if row["host"] not in HOST_KINDS:
            raise ValueError("unknown inventory host")
        if row["host"] != host:
            continue
        if row["id"] in found or row["enabled"] not in ("true", "false"):
            raise ValueError("invalid inventory row")
        if row["id"] in activations:
            item = activations[row["id"]]
            if ("management" in item) != (row.get("new_entry") == "observe-only"):
                raise ValueError("service management drift")
            trigger = row.get("trigger")
            zone = row.get("timezone")
            if not trigger or not zone or "UNKNOWN" in (trigger, zone):
                raise ValueError("missing activation evidence")
            if item["trigger"] == "timer" and not trigger.startswith("systemd timer;"):
                raise ValueError("expected timer")
            if item["trigger"] == "systemd" and trigger != "systemd service":
                raise ValueError("expected service")
            if (
                hashlib.sha256(f"{trigger}\0{zone}".encode()).hexdigest()
                != item["activationDigest"]
            ):
                raise ValueError("activation drift")
        if row["id"] in schedules and schedules[row["id"]] != (
            row.get("trigger"),
            row.get("timezone"),
        ):
            raise ValueError("schedule drift")
        found[row["id"]] = row["enabled"] == "true"
    bindings = {item["inventory"]: item["enabled"] for item in modules.values()}
    if len(bindings) != len(modules) or found != bindings:
        raise ValueError("inventory coverage mismatch")
    return {
        "schema": profile["schema"],
        "host": host,
        "release": release,
        "profileDigest": hashlib.sha256(raw).hexdigest(),
        "targetDigest": digest,
        "inventoryDigest": hashlib.sha256(inventory.encode()).hexdigest(),
        **({"memory": {"seedDefaultMonitors": False}} if host == "oci" else {}),
        "modules": [item for item in ordered if "management" not in item],
        "observations": [item for item in modules.values() if "management" in item],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-root", type=Path, required=True)
    parser.add_argument("--host", choices=HOST_KINDS, required=True)
    args = parser.parse_args()
    try:
        release = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
        if subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=all"], cwd=ROOT
        ):
            raise ValueError("uncommitted release")
        result = project(args.profile_root, args.host, release)
    except (ValueError, OSError, subprocess.CalledProcessError, csv.Error):
        parser.error("private profile verification failed; no changes made")
    print(json.dumps({**result, "modules": len(result["modules"])}, sort_keys=True))


if __name__ == "__main__":
    main()
