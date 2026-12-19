"""Produce an exclusive private G0 baseline from reviewed release evidence.

The reviewed evidence file is private JSON with exactly these fields:

    {
      "status": "reviewed",
      "schema": "seoyu-profile/1",
      "authority": {"owner": "...", "verified": true, "observedSchema": 45,
                    "brokerAuthoritySha256": "...", "ddlSha256": "..."},
      "controls": {
        "schema": {"value": "...", "proof": {"path": "...", "sha256": "..."}},
        ...
      }
    }

The required control names are ``schema``, ``authority``, ``releaseSha``,
``profileDigest``, ``inventorySha256``, ``targetDigests.mac`` and
``targetDigests.oci``. Each proof path names a distinct private JSON file
containing exactly ``{"control": <name>, "value": <value>}``; the supplied
SHA-256 must match its exact bytes. If inventory rows have a bounded path
exception, ``pathException`` is also required both at the top level and as a
proved control. Each proof is copied into the resulting G0 baseline so later
offline consumers retain its named private reference. The reviewed-evidence
argument is either its relative path from the evidence root or its exact
absolute path below that root.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from ops.parity import (
    BASELINE_NAME,
    RELEASE_SHA_RE,
    SHA256_RE,
    ParityError,
    _canonical_directory,
    _parse_json,
    _private_directory,
    _private_file,
    _private_relative_file,
    _read_inventory,
    _require,
    _string,
    _validate_timestamp,
)
from ops.profile_check import project
from ops.schema_gate import TARGET_SCHEMA_VERSION

ROOT = Path(__file__).resolve().parents[1]
ENGINE_LOCK = ROOT / "packages/cli/src/gjc.lock.txt"
MAX_REVIEW_BYTES = 2 * 1024 * 1024
BASE_CONTROLS = frozenset(
    {
        "schema",
        "authority",
        "releaseSha",
        "profileDigest",
        "inventorySha256",
        "targetDigests.mac",
        "targetDigests.oci",
    }
)


def _private_evidence_root(
    private_root: Path, evidence_root: Path
) -> tuple[Path, Path]:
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
    return private_root, evidence_root


def _relative_evidence_path(evidence_root: Path, path: str | os.PathLike[str]) -> str:
    _require(isinstance(path, (str, os.PathLike)), "invalid reviewed evidence path")
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(evidence_root)
        except ValueError as exc:
            raise ParityError("reviewed evidence must be private") from exc
    relative = PurePosixPath(candidate.as_posix())
    _require(
        relative.parts
        and not relative.is_absolute()
        and relative.as_posix() == candidate.as_posix()
        and all(part not in ("", ".", "..") for part in relative.parts)
        and "\\" not in candidate.as_posix(),
        "invalid reviewed evidence path",
    )
    return relative.as_posix()


def _current_release() -> str:
    try:
        release = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
        status = subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=ROOT,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        raise ParityError("unable to verify clean source HEAD") from None
    _require(RELEASE_SHA_RE.fullmatch(release) is not None, "invalid source HEAD")
    _require(not status, "source HEAD is not clean")
    return release


def engine_pin() -> tuple[str, str]:
    """Return the engine version and package integrity from the embedded CLI lock."""
    lock = ENGINE_LOCK.read_text(encoding="utf-8")
    match = re.search(
        r'"gajae-code": \["gajae-code@(\d+\.\d+\.\d+)",.*"(sha512-[A-Za-z0-9+/]{86}==)"\]',
        lock,
    )
    _require(match is not None, "engine lock missing gajae-code pin")
    return match.group(1), match.group(2)


def _authority(value: Any) -> dict[str, Any]:
    _require(
        isinstance(value, dict)
        and set(value)
        == {
            "owner",
            "verified",
            "observedSchema",
            "brokerAuthoritySha256",
            "ddlSha256",
            "engineVersion",
            "engineIntegrity",
            "engineExecutableSha256",
        },
        "invalid verified authority",
    )
    version, integrity = engine_pin()
    _require(
        value["engineVersion"] == version and value["engineIntegrity"] == integrity,
        "engine authority mismatch",
    )
    _string(value["owner"])
    _require(
        type(value["observedSchema"]) is int
        and value["observedSchema"] == TARGET_SCHEMA_VERSION,
        "gateway schema mismatch",
    )
    for key in ("brokerAuthoritySha256", "ddlSha256"):
        _require(
            SHA256_RE.fullmatch(_string(value[key])) is not None,
            "invalid authority fingerprint",
        )
    _require(
        SHA256_RE.fullmatch(_string(value["engineExecutableSha256"])) is not None,
        "invalid engine executable digest",
    )
    _require(
        type(value["verified"]) is bool and value["verified"],
        "unverified authority",
    )
    return value


def _timestamp(value: Any) -> datetime:
    timestamp = _validate_timestamp(value)
    try:
        return datetime.fromisoformat(
            timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp
        )
    except ValueError as exc:
        raise ParityError("invalid path exception timestamp") from exc


def _path_exception(
    review: dict[str, Any], inventory: dict[str, dict[str, str]]
) -> Any:
    exception_rows = [
        row
        for row in inventory.values()
        if row["exception_expiry"] not in ("none", "N/A")
    ]
    if not exception_rows:
        _require("pathException" not in review, "stale path exception")
        return None

    policy = review.get("pathException")
    _require(isinstance(policy, dict), "missing path exception")
    required = {"owner", "startsAt", "reviewBy"}
    allowed = required | {"reviewedAt", "phaseBAt"}
    _require(
        required.issubset(policy) and set(policy).issubset(allowed),
        "invalid path exception",
    )
    _require(policy["owner"] == "operator", "missing exception owner")
    start = _timestamp(policy["startsAt"])
    review_by = _timestamp(policy["reviewBy"])
    _require(
        timedelta(0) < review_by - start <= timedelta(days=7),
        "invalid review deadline",
    )
    if "reviewedAt" in policy:
        reviewed_at = _timestamp(policy["reviewedAt"])
        _require(start <= reviewed_at <= review_by, "invalid path exception review")
    if "phaseBAt" in policy:
        _timestamp(policy["phaseBAt"])

    for row in exception_rows:
        _require(row["phase"] == "A", "path exception outside phase A")
        deadline = _timestamp(row["exception_expiry"])
        _require(
            review_by <= deadline and deadline - start <= timedelta(days=30),
            "invalid exception deadline",
        )
    return policy


def _reviewed_controls(
    evidence_root: Path,
    reviewed_relative: str,
    review: Any,
    expected: dict[str, Any],
) -> dict[str, dict[str, str]]:
    _require(isinstance(review, dict), "invalid reviewed evidence")
    required_fields = {"status", "schema", "authority", "controls"}
    allowed_fields = required_fields | {"pathException"}
    _require(
        required_fields.issubset(review) and set(review).issubset(allowed_fields),
        "invalid reviewed evidence fields",
    )
    _require(review["status"] == "reviewed", "evidence was not reviewed")
    _require(review["schema"] == expected["schema"], "review schema mismatch")
    authority = _authority(review["authority"])
    _require(authority == expected["authority"], "review authority mismatch")

    expected_names = set(expected)
    _require(BASE_CONTROLS.issubset(expected_names), "incomplete baseline controls")
    controls = review["controls"]
    _require(
        isinstance(controls, dict) and set(controls) == expected_names,
        "incomplete or unknown baseline controls",
    )
    used_paths = {reviewed_relative}
    used_digests: set[str] = set()
    references: dict[str, dict[str, str]] = {}
    for name, expected_value in expected.items():
        control = controls[name]
        _require(
            isinstance(control, dict) and set(control) == {"value", "proof"},
            "invalid reviewed control",
        )
        _require(control["value"] == expected_value, "reviewed control mismatch")
        proof = control["proof"]
        _require(
            isinstance(proof, dict) and set(proof) == {"path", "sha256"},
            "invalid control proof",
        )
        relative = _string(proof["path"])
        digest = _string(proof["sha256"])
        _require(
            SHA256_RE.fullmatch(digest) is not None,
            "invalid control proof digest",
        )
        _require(relative not in used_paths, "duplicate control proof path")
        used_paths.add(relative)
        _require(digest not in used_digests, "duplicate control proof")
        used_digests.add(digest)
        path = _private_relative_file(evidence_root, relative)
        proof_raw = _private_file(path, maximum=MAX_REVIEW_BYTES)
        _require(
            hashlib.sha256(proof_raw).hexdigest() == digest,
            "control proof digest mismatch",
        )
        proof_value = _parse_json(proof_raw)
        _require(
            isinstance(proof_value, dict)
            and set(proof_value) == {"control", "value"}
            and proof_value["control"] == name
            and proof_value["value"] == expected_value,
            "stale or mismatched control proof",
        )
        references[name] = {"path": relative, "sha256": digest}
    return references


def _verify_source_snapshot(
    private_root: Path,
    inventory_raw: bytes,
    profile_digest: str,
    target_digests: dict[str, str],
) -> None:
    current_inventory, _rows = _read_inventory(private_root)
    _require(current_inventory == inventory_raw, "inventory drift during baseline")
    current_profile = _private_file(private_root / "profile.json")
    _require(
        hashlib.sha256(current_profile).hexdigest() == profile_digest,
        "profile drift during baseline",
    )
    for host, digest in target_digests.items():
        current_target = _private_file(private_root / "targets" / f"{host}.json")
        _require(
            hashlib.sha256(current_target).hexdigest() == digest,
            "target drift during baseline",
        )


def _verify_evidence_snapshot(
    evidence_root: Path,
    reviewed_relative: str,
    review_raw: bytes,
    references: dict[str, dict[str, str]],
) -> None:
    current_review = _private_file(
        _private_relative_file(evidence_root, reviewed_relative),
        maximum=MAX_REVIEW_BYTES,
    )
    _require(current_review == review_raw, "reviewed evidence drift during baseline")
    for reference in references.values():
        path = _private_relative_file(evidence_root, reference["path"])
        current_proof = _private_file(path, maximum=MAX_REVIEW_BYTES)
        _require(
            hashlib.sha256(current_proof).hexdigest() == reference["sha256"],
            "control proof drift during baseline",
        )


def _write_exclusive(path: Path, baseline: dict[str, Any]) -> None:
    raw = (
        json.dumps(baseline, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode("utf-8")
    try:
        fd = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
    except FileExistsError:
        raise ParityError("G0 baseline already exists") from None
    except OSError:
        raise ParityError("unable to create private G0 baseline") from None
    try:
        os.fchmod(fd, 0o600)
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode), "unsafe G0 baseline output")
        _require(info.st_uid == os.getuid(), "unsafe G0 baseline output")
        _require(
            stat.S_IMODE(info.st_mode) & ~0o600 == 0
            and stat.S_IMODE(info.st_mode) & 0o400 != 0,
            "unsafe G0 baseline output",
        )
        _require(info.st_nlink == 1, "unsafe G0 baseline output")
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(fd)
    except (OSError, ParityError):
        try:
            path.unlink()
        except OSError:
            pass
        raise ParityError("unable to write private G0 baseline") from None
    finally:
        os.close(fd)


def produce_baseline(
    private_root: Path,
    evidence_root: Path,
    reviewed_evidence_path: str | os.PathLike[str],
) -> dict[str, Any]:
    """Validate private release inputs and exclusively create G0-baseline.json."""
    private_root = Path(private_root)
    evidence_root = Path(evidence_root)
    private_root, evidence_root = _private_evidence_root(private_root, evidence_root)

    inventory_raw, inventory = _read_inventory(private_root)
    release_sha = _current_release()
    projections = {
        host: project(private_root, host, release_sha) for host in ("mac", "oci")
    }
    mac_projection, oci_projection = projections["mac"], projections["oci"]
    _require(
        isinstance(mac_projection, dict) and isinstance(oci_projection, dict),
        "invalid host projection",
    )
    schema = mac_projection.get("schema")
    profile_digest = mac_projection.get("profileDigest")
    _require(isinstance(schema, str) and bool(schema), "missing profile schema")
    _require(
        isinstance(profile_digest, str)
        and SHA256_RE.fullmatch(profile_digest) is not None,
        "invalid profile digest",
    )
    target_digests: dict[str, str] = {}
    for host, projection in projections.items():
        _require(projection.get("schema") == schema, "host profile schema mismatch")
        _require(projection.get("release") == release_sha, "host release mismatch")
        _require(
            projection.get("profileDigest") == profile_digest,
            "host profile digest mismatch",
        )
        digest = projection.get("targetDigest")
        _require(
            isinstance(digest, str) and SHA256_RE.fullmatch(digest) is not None,
            "invalid target digest",
        )
        target_digests[host] = digest

    reviewed_relative = _relative_evidence_path(evidence_root, reviewed_evidence_path)
    reviewed_path = _private_relative_file(evidence_root, reviewed_relative)
    review_raw = _private_file(reviewed_path, maximum=MAX_REVIEW_BYTES)
    review = _parse_json(review_raw)
    _require(isinstance(review, dict), "invalid reviewed evidence")
    path_exception = _path_exception(review, inventory)

    authority = _authority(review.get("authority"))
    expected = {
        "schema": schema,
        "authority": authority,
        "releaseSha": release_sha,
        "profileDigest": profile_digest,
        "inventorySha256": hashlib.sha256(inventory_raw).hexdigest(),
        "targetDigests.mac": target_digests["mac"],
        "targetDigests.oci": target_digests["oci"],
    }
    if path_exception is not None:
        expected["pathException"] = path_exception
    references = _reviewed_controls(evidence_root, reviewed_relative, review, expected)
    baseline: dict[str, Any] = {
        "schema": schema,
        "authority": authority,
        "releaseSha": release_sha,
        "profileDigest": profile_digest,
        "inventorySha256": expected["inventorySha256"],
        "targetDigests": target_digests,
        "reviewedEvidence": {
            "path": reviewed_relative,
            "sha256": hashlib.sha256(review_raw).hexdigest(),
        },
        "proofs": references,
    }
    if path_exception is not None:
        baseline["pathException"] = path_exception
    _verify_source_snapshot(private_root, inventory_raw, profile_digest, target_digests)
    _verify_evidence_snapshot(evidence_root, reviewed_relative, review_raw, references)
    _require(_current_release() == release_sha, "source HEAD changed during baseline")
    _write_exclusive(evidence_root / BASELINE_NAME, baseline)
    return baseline
