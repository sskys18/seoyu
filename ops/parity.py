"""Validate private, offline G2 parity evidence against a G0 inventory."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[1]
INVENTORY_COLUMNS = (
    "id",
    "host",
    "feature",
    "source",
    "old_entry",
    "new_entry",
    "trigger",
    "timezone",
    "enabled",
    "route_ref",
    "dependency",
    "state_path",
    "schema",
    "watermark",
    "owner_lock",
    "grant",
    "phase",
    "test",
    "inverse",
    "evidence",
    "exception_expiry",
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
RELEASE_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
UNKNOWN_VALUES = frozenset(
    {
        "",
        "n/a",
        "?",
        "??",
        "???",
        "unknown",
        "unk",
        "tbd",
        "tbc",
        "to be determined",
        "not known",
        "not specified",
        "unspecified",
        "undetermined",
        "unverified",
        "pending",
    }
)
BASELINE_NAME = "G0-baseline.json"
PARITY_NAME = "G2-parity.json"
ZONELESS_TRIGGERS = frozenset({"webhook", "watcher", "@reboot"})
VERIFIED_PHASES = frozenset({"A", "M", "B"})


class ParityError(ValueError):
    """Private parity evidence is incomplete, unsafe, or inconsistent."""


@dataclass(frozen=True)
class ParityReport:
    rows: int
    enabled: int
    disabled: int


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ParityError(message)


def _is_unknown(value: str) -> bool:
    normalized = " ".join(value.casefold().split())
    return normalized in UNKNOWN_VALUES or any(
        marker in normalized.split()
        for marker in ("unknown", "unk", "tbd", "tbc", "unverified", "pending")
    )


def _known(
    value: Any,
    *,
    field: str | None = None,
    parent: dict[str, Any] | None = None,
) -> None:
    """Reject absent and explicit unknown values throughout JSON evidence."""
    if value is None:
        raise ParityError("unknown value")
    if isinstance(value, str):
        if value == "N/A":
            _require(
                field == "timezone"
                and parent is not None
                and isinstance(parent.get("trigger"), str)
                and parent.get("trigger") in ZONELESS_TRIGGERS,
                "not-applicable value is invalid here",
            )
        elif _is_unknown(value):
            raise ParityError("unknown value")
    elif isinstance(value, dict):
        for key, item in value.items():
            _require(isinstance(key, str), "invalid JSON key")
            _require(not _is_unknown(key), "unknown field")
            _known(item, field=key, parent=value)
    elif isinstance(value, list):
        for item in value:
            _known(item)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        _require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ParityError("invalid JSON number")


def _parse_json(raw: bytes) -> Any:
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParityError("invalid JSON evidence") from exc
    _known(value)
    return value


def _canonical_directory(path: Path) -> Path:
    try:
        raw = Path(os.path.abspath(os.fspath(path.expanduser())))
        resolved = raw.resolve(strict=True)
        info = resolved.lstat()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ParityError("invalid private directory") from exc
    _require(raw == resolved, "non-canonical private directory")
    _require(stat.S_ISDIR(info.st_mode), "invalid private directory")
    _require(info.st_uid == os.getuid(), "unsafe private directory")
    mode = stat.S_IMODE(info.st_mode)
    _require(
        mode & 0o077 == 0
        and mode & 0o500 == 0o500
        and info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX) == 0,
        "unsafe private directory",
    )
    _require(
        not any(
            (ancestor / ".git").exists() for ancestor in (resolved, *resolved.parents)
        ),
        "private data cannot be inside a repository",
    )
    return resolved


def _private_directory(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ParityError("missing private directory") from exc
    _require(stat.S_ISDIR(info.st_mode), "unsafe private directory")
    _require(info.st_uid == os.getuid(), "unsafe private directory")
    mode = stat.S_IMODE(info.st_mode)
    _require(
        mode & 0o077 == 0
        and mode & 0o500 == 0o500
        and info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX) == 0,
        "unsafe private directory",
    )


def _private_file(path: Path, *, maximum: int | None = None) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ParityError("missing or unsafe private file") from exc
    try:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode), "unsafe private file")
        _require(info.st_uid == os.getuid(), "unsafe private file")
        mode = stat.S_IMODE(info.st_mode)
        _require(mode & ~0o600 == 0 and mode & 0o400 != 0, "unsafe private file")
        _require(info.st_nlink == 1, "unsafe private file")
        if maximum is not None:
            _require(info.st_size <= maximum, "private file is too large")
        chunks: list[bytes] = []
        total = 0
        with os.fdopen(fd, "rb", closefd=False) as stream:
            while chunk := stream.read(1024 * 1024):
                total += len(chunk)
                if maximum is not None:
                    _require(total <= maximum, "private file is too large")
                chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _private_relative_file(root: Path, relative: str) -> Path:
    _require(isinstance(relative, str), "invalid proof path")
    candidate = PurePosixPath(relative)
    _require(
        relative
        and candidate.parts
        and not candidate.is_absolute()
        and candidate.as_posix() == relative
        and all(part not in ("", ".", "..") for part in candidate.parts)
        and "\\" not in relative,
        "invalid proof path",
    )
    current = root
    for part in candidate.parts[:-1]:
        current = current / part
        _private_directory(current)
    path = current / candidate.parts[-1]
    _require(
        path != root / BASELINE_NAME and path != root / PARITY_NAME,
        "invalid proof path",
    )
    return path


def _string(value: Any, *, allow_not_applicable: bool = False) -> str:
    _require(isinstance(value, str), "invalid evidence value")
    _require(value == value.strip() and value.isprintable(), "invalid evidence value")
    _require(
        (allow_not_applicable and value == "N/A") or not _is_unknown(value),
        "unknown evidence value",
    )
    return value


def _validate_timezone(trigger: str, value: Any, *, source: str) -> None:
    timezone = _string(value, allow_not_applicable=True)
    if timezone == "N/A":
        _require(trigger in ZONELESS_TRIGGERS, f"invalid {source} timezone")
        return
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ParityError(f"invalid {source} timezone") from exc


def _validate_phase(value: Any, *, source: str) -> str:
    phase = _string(value)
    _require(phase in VERIFIED_PHASES, f"unverified {source} phase")
    return phase


def _read_inventory(private_root: Path) -> tuple[bytes, dict[str, dict[str, str]]]:
    inventory_dir = private_root / "inventory"
    _private_directory(inventory_dir)
    raw = _private_file(inventory_dir / "rows.csv", maximum=16 * 1024 * 1024)
    try:
        text = raw.decode("utf-8")
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        _require(
            tuple(reader.fieldnames or ()) == INVENTORY_COLUMNS,
            "invalid G0 inventory header",
        )
        rows: dict[str, dict[str, str]] = {}
        for row in reader:
            _require(
                None not in row and all(value is not None for value in row.values()),
                "invalid G0 inventory row",
            )
            trigger = _string(row["trigger"])
            normalized = {}
            for key, value in row.items():
                if value == "N/A":
                    _require(
                        key == "exception_expiry"
                        or (key == "timezone" and trigger in ZONELESS_TRIGGERS),
                        "not-applicable value is invalid here",
                    )
                    normalized[key] = value
                else:
                    normalized[key] = _string(value)
            row_id = normalized["id"]
            _require(row_id not in rows, "duplicate G0 inventory id")
            _require(
                normalized["enabled"] in ("true", "false"), "invalid G0 enablement"
            )
            _validate_timezone(trigger, normalized["timezone"], source="G0")
            _validate_phase(normalized["phase"], source="G0")
            rows[row_id] = normalized
    except (UnicodeDecodeError, csv.Error) as exc:
        raise ParityError("invalid G0 inventory") from exc
    _require(bool(rows), "empty G0 inventory")
    return raw, rows


def _load_baseline(evidence_root: Path) -> dict[str, Any]:
    baseline = _parse_json(
        _private_file(evidence_root / BASELINE_NAME, maximum=2 * 1024 * 1024)
    )
    _require(isinstance(baseline, dict), "invalid G0 baseline")
    required = {"schema", "authority", "releaseSha", "profileDigest", "inventorySha256"}
    _require(required.issubset(baseline), "incomplete G0 baseline")
    for key in ("schema", "releaseSha", "profileDigest", "inventorySha256"):
        _string(baseline[key])
    _require(bool(baseline["schema"]), "invalid G0 schema")
    _require(
        RELEASE_SHA_RE.fullmatch(baseline["releaseSha"]) is not None,
        "invalid G0 release SHA",
    )
    _require(
        SHA256_RE.fullmatch(baseline["profileDigest"]) is not None,
        "invalid G0 profile digest",
    )
    _require(
        SHA256_RE.fullmatch(baseline["inventorySha256"]) is not None,
        "invalid G0 inventory digest",
    )
    return baseline


def _proof_digest(
    evidence_root: Path,
    proof: Any,
    used_paths: set[str],
) -> str:
    _require(
        isinstance(proof, dict) and set(proof) == {"path", "sha256"},
        "invalid proof record",
    )
    relative = _string(proof["path"])
    digest = _string(proof["sha256"])
    _require(SHA256_RE.fullmatch(digest) is not None, "invalid proof digest")
    _require(relative not in used_paths, "reused proof path")
    used_paths.add(relative)
    path = _private_relative_file(evidence_root, relative)
    actual = hashlib.sha256(_private_file(path)).hexdigest()
    _require(actual == digest, "proof digest mismatch")
    return digest


def _validate_proof_pair(
    evidence_root: Path,
    value: Any,
    test_version: str,
    used_paths: set[str],
    row_digests: set[str],
) -> None:
    _require(
        isinstance(value, dict) and set(value) == {"status", "testVersion", "proof"},
        "invalid test proof",
    )
    _require(value["status"] == "pass", "test proof did not pass")
    _require(_string(value["testVersion"]) == test_version, "test version mismatch")
    digest = _proof_digest(evidence_root, value["proof"], used_paths)
    _require(digest not in row_digests, "positive and negative proofs must differ")
    row_digests.add(digest)


def _validate_timestamp(value: Any) -> str:
    timestamp = _string(value)
    try:
        parsed = datetime.fromisoformat(
            timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp
        )
    except ValueError as exc:
        raise ParityError("invalid capture timestamp") from exc
    _require(
        parsed.tzinfo is not None and parsed.utcoffset() is not None,
        "capture timestamp must include a timezone",
    )
    return timestamp


def _check_path_exception(row, baseline, captured):
    expiry = row["exception_expiry"]
    if expiry in ("none", "N/A"):
        return
    policy = baseline.get("pathException")
    _require(isinstance(policy, dict), "missing path exception")
    _require(row["phase"] == "A", "path exception outside phase A")
    _require(policy.get("owner") == "operator", "missing exception owner")
    start = datetime.fromisoformat(_validate_timestamp(policy.get("startsAt")))
    deadline = datetime.fromisoformat(_validate_timestamp(expiry))
    review = datetime.fromisoformat(_validate_timestamp(policy.get("reviewBy")))
    _require(
        timedelta(0) < review - start <= timedelta(days=7), "invalid review deadline"
    )
    _require(
        review <= deadline and deadline - start <= timedelta(days=30),
        "invalid exception deadline",
    )
    _require(captured < deadline, "expired path exception")
    if captured >= review:
        reviewed = datetime.fromisoformat(_validate_timestamp(policy.get("reviewedAt")))
        _require(start <= reviewed <= review, "missing timely review")
    if policy.get("phaseBAt") is not None:
        phase_b = datetime.fromisoformat(_validate_timestamp(policy["phaseBAt"]))
        _require(captured < phase_b, "path exception closed by B")


def _validate_manifest(
    evidence_root: Path,
    manifest: Any,
    baseline: dict[str, Any],
    inventory: dict[str, dict[str, str]],
) -> ParityReport:
    required = {
        "schema",
        "releaseSha",
        "profileDigest",
        "capturedAt",
        "testVersion",
        "rows",
    }
    _require(
        isinstance(manifest, dict) and set(manifest) == required,
        "invalid G2 manifest fields",
    )
    _require(manifest["schema"] == "seoyu-parity/2", "unsupported G2 schema")
    release_sha = _string(manifest["releaseSha"])
    profile_digest = _string(manifest["profileDigest"])
    _require(
        RELEASE_SHA_RE.fullmatch(release_sha) is not None, "invalid G2 release SHA"
    )
    _require(
        SHA256_RE.fullmatch(profile_digest) is not None, "invalid G2 profile digest"
    )
    _require(release_sha == baseline["releaseSha"], "release SHA pair mismatch")
    _require(
        profile_digest == baseline["profileDigest"], "profile digest pair mismatch"
    )
    captured = datetime.fromisoformat(_validate_timestamp(manifest["capturedAt"]))
    for entry in inventory.values():
        _check_path_exception(entry, baseline, captured)
    test_version = _string(manifest["testVersion"])
    _require(bool(test_version), "missing test version")
    evidence_rows = manifest["rows"]
    _require(isinstance(evidence_rows, list), "invalid G2 rows")
    found: dict[str, dict[str, Any]] = {}
    for row in evidence_rows:
        row_fields = {
            "id",
            "enabled",
            "trigger",
            "timezone",
            "phase",
            "test",
            "positive",
            "negative",
            "sideEffects",
        }
        _require(
            isinstance(row, dict) and set(row) == row_fields, "invalid G2 row fields"
        )
        row_id = _string(row["id"])
        _require(row_id not in found, "duplicate G2 row id")
        found[row_id] = row
    _require(set(found) == set(inventory), "G0 and G2 row sets differ")

    used_paths: set[str] = set()
    enabled_count = 0
    for row_id, row in found.items():
        source = inventory[row_id]
        enabled = row["enabled"]
        _require(type(enabled) is bool, "invalid G2 enablement")
        _require(
            enabled == (source["enabled"] == "true"), "G0 and G2 enablement differ"
        )
        trigger = _string(row["trigger"])
        timezone = _string(row["timezone"], allow_not_applicable=True)
        _validate_timezone(trigger, timezone, source="G2")
        _require(trigger == source["trigger"], "G0 and G2 trigger differ")
        _require(timezone == source["timezone"], "G0 and G2 timezone differ")
        _require(
            _validate_phase(row["phase"], source="G2") == source["phase"],
            "G0 and G2 phase differ",
        )
        _require(_string(row["test"]) == source["test"], "G0 and G2 test differ")
        _validate_proof_pair(
            evidence_root, row["positive"], test_version, used_paths, set()
        )
        # The two directions must be backed by distinct, independently hashed files.
        positive = row["positive"]["proof"]["sha256"]
        _validate_proof_pair(
            evidence_root,
            row["negative"],
            test_version,
            used_paths,
            {positive},
        )
        side_effects = row["sideEffects"]
        _require(isinstance(side_effects, list), "invalid side-effect evidence")
        for effect in side_effects:
            _string(effect)
        if enabled:
            enabled_count += 1
        else:
            _require(not side_effects, "disabled row has side effects")
    return ParityReport(
        rows=len(inventory),
        enabled=enabled_count,
        disabled=len(inventory) - enabled_count,
    )


def validate_parity(private_root: Path, evidence_root: Path) -> ParityReport:
    """Validate G2 evidence under E against P/inventory/rows.csv, without activation."""
    private_root = _canonical_directory(Path(private_root))
    evidence_root = _canonical_directory(Path(evidence_root))
    evidence_base = private_root / "evidence"
    _require(
        evidence_root != evidence_base and evidence_root.is_relative_to(evidence_base),
        "evidence directory must be below the private root",
    )
    current = evidence_base
    _private_directory(current)
    for part in evidence_root.relative_to(evidence_base).parts:
        current = current / part
        _private_directory(current)

    inventory_raw, inventory = _read_inventory(private_root)
    baseline = _load_baseline(evidence_root)
    _require(
        hashlib.sha256(inventory_raw).hexdigest() == baseline["inventorySha256"],
        "G0 inventory digest mismatch",
    )
    manifest = _parse_json(
        _private_file(evidence_root / PARITY_NAME, maximum=8 * 1024 * 1024)
    )
    return _validate_manifest(evidence_root, manifest, baseline, inventory)


class _RedactedParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, "parity check failed\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _RedactedParser(description=__doc__)
    parser.add_argument("--private-root", type=Path, required=True)
    parser.add_argument("--evidence-root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = validate_parity(args.private_root, args.evidence_root)
    except (ValueError, OSError, ParityError, csv.Error):
        print("parity check failed", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "ok": True,
                "rows": report.rows,
                "enabled": report.enabled,
                "disabled": report.disabled,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
