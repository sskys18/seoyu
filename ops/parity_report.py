"""Produce a seoyu-parity/2 manifest from supplied offline test evidence.

The private ``--results`` JSON uses ``seoyu-parity-results/1`` and requires
``capturedAt`` plus one exact inventory row per record. Each row supplies
``positive`` and ``negative`` objects with ``status``, ``testVersion`` and a
proof path relative to ``--evidence-root``, as well as an explicit
``sideEffects`` list. Proof files must already exist; they are hashed, never
copied or replaced.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ops import parity
from ops.parity import ParityError, ParityReport, validate_parity

RESULTS_SCHEMA = "seoyu-parity-results/1"
RESULTS_MAXIMUM = 8 * 1024 * 1024


def _evidence_directory(private_root: Path, evidence_root: Path) -> tuple[Path, Path]:
    private = parity._canonical_directory(private_root)
    evidence = parity._canonical_directory(evidence_root)
    evidence_base = private / "evidence"
    parity._require(
        evidence != evidence_base and evidence.is_relative_to(evidence_base),
        "evidence directory must be below the private root",
    )
    current = evidence_base
    parity._private_directory(current)
    for part in evidence.relative_to(evidence_base).parts:
        current = current / part
        parity._private_directory(current)
    return private, evidence


def _proof_record(
    evidence_root: Path,
    source_path: Path,
    result: Any,
    *,
    direction: str,
    test_version: str | None,
    used_paths: set[str],
) -> tuple[dict[str, str], str, str]:
    parity._require(
        isinstance(result, dict) and set(result) == {"status", "testVersion", "proof"},
        "invalid independent test result",
    )
    status = parity._string(result["status"])
    parity._require(status == "pass", f"{direction} test did not pass")
    version = parity._string(result["testVersion"])
    parity._require(bool(version), "missing test version")
    if test_version is not None:
        parity._require(version == test_version, "test versions differ")

    relative = parity._string(result["proof"])
    parity._require(relative not in used_paths, "reused proof path")
    used_paths.add(relative)
    path = parity._private_relative_file(evidence_root, relative)
    proof_bytes = parity._private_file(path)
    parity._require(
        not os.path.samefile(path, source_path),
        "test results cannot be used as proof",
    )
    digest = hashlib.sha256(proof_bytes).hexdigest()
    return {"path": relative, "sha256": digest}, status, version


def _build_manifest(
    private_root: Path,
    evidence_root: Path,
    results_path: Path,
) -> dict[str, Any]:
    private_root, evidence_root = _evidence_directory(private_root, evidence_root)
    inventory_raw, inventory = parity._read_inventory(private_root)
    baseline = parity._load_baseline(evidence_root)
    parity._require(
        hashlib.sha256(inventory_raw).hexdigest() == baseline["inventorySha256"],
        "G0 inventory digest mismatch",
    )

    result = parity._parse_json(
        parity._private_file(results_path, maximum=RESULTS_MAXIMUM)
    )
    bindings = {"releaseSha", "profileDigest", "inventorySha256"}
    required = {"schema", "capturedAt", "rows"} | bindings
    parity._require(
        isinstance(result, dict) and set(result) == required,
        "invalid independent test results",
    )
    parity._require(result["schema"] == RESULTS_SCHEMA, "unsupported results schema")
    parity._require(
        all(result[key] == baseline[key] for key in bindings),
        "independent results do not match G0",
    )
    captured_at = parity._validate_timestamp(result["capturedAt"])
    result_rows = result["rows"]
    parity._require(isinstance(result_rows, list), "invalid independent test rows")

    supplied: dict[str, dict[str, Any]] = {}
    used_paths: set[str] = set()
    test_version: str | None = None
    source_path = Path(results_path)
    for record in result_rows:
        row_fields = {"id", "positive", "negative", "sideEffects"}
        parity._require(
            isinstance(record, dict) and set(record) == row_fields,
            "invalid independent test row",
        )
        row_id = parity._string(record["id"])
        parity._require(row_id not in supplied, "duplicate independent test row")
        parity._require(row_id in inventory, "G0 and test result row sets differ")
        positive_proof, positive_status, version = _proof_record(
            evidence_root,
            source_path,
            record["positive"],
            direction="positive",
            test_version=test_version,
            used_paths=used_paths,
        )
        if test_version is None:
            test_version = version
        negative_proof, negative_status, version = _proof_record(
            evidence_root,
            source_path,
            record["negative"],
            direction="negative",
            test_version=test_version,
            used_paths=used_paths,
        )
        effects = record["sideEffects"]
        parity._require(isinstance(effects, list), "invalid side-effect evidence")
        side_effects = [parity._string(effect) for effect in effects]
        supplied[row_id] = {
            "positive": {"proof": positive_proof, "status": positive_status},
            "negative": {"proof": negative_proof, "status": negative_status},
            "sideEffects": side_effects,
        }

    parity._require(bool(test_version), "missing test results")
    parity._require(
        set(supplied) == set(inventory), "G0 and test result row sets differ"
    )

    rows = []
    for row_id, source in inventory.items():
        evidence = supplied[row_id]
        rows.append(
            {
                "id": row_id,
                "enabled": source["enabled"] == "true",
                "trigger": source["trigger"],
                "timezone": source["timezone"],
                "phase": source["phase"],
                "test": source["test"],
                "positive": {
                    "status": evidence["positive"]["status"],
                    "testVersion": test_version,
                    "proof": evidence["positive"]["proof"],
                },
                "negative": {
                    "status": evidence["negative"]["status"],
                    "testVersion": test_version,
                    "proof": evidence["negative"]["proof"],
                },
                "sideEffects": evidence["sideEffects"],
            }
        )

    return {
        "schema": "seoyu-parity/2",
        "releaseSha": baseline["releaseSha"],
        "profileDigest": baseline["profileDigest"],
        "capturedAt": captured_at,
        "testVersion": test_version,
        "rows": rows,
    }


def _discard_if_same(path: Path, identity: tuple[int, int]) -> None:
    try:
        info = path.lstat()
    except OSError:
        return
    if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == identity:
        path.unlink()


def _publish_new(path: Path, content: bytes) -> tuple[int, int]:
    fd, temporary_name = tempfile.mkstemp(prefix=".parity-report-", dir=path.parent)
    temporary = Path(temporary_name)
    identity: tuple[int, int] | None = None
    try:
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError as exc:
            raise ParityError("G2 parity manifest already exists") from exc
        temporary.unlink()
        return identity
    except BaseException:
        if identity is not None:
            _discard_if_same(path, identity)
        raise
    finally:
        temporary.unlink(missing_ok=True)


def produce_parity(
    private_root: Path,
    evidence_root: Path,
    results_path: Path,
) -> ParityReport:
    """Write and validate one new parity manifest without replacing evidence."""
    evidence = parity._canonical_directory(evidence_root)
    manifest = _build_manifest(private_root, evidence, results_path)
    content = (
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode("utf-8")
    manifest_path = evidence / parity.PARITY_NAME
    identity = _publish_new(manifest_path, content)
    try:
        return validate_parity(private_root, evidence)
    except BaseException:
        _discard_if_same(manifest_path, identity)
        raise


class _RedactedParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, "parity report failed\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _RedactedParser(description=__doc__)
    parser.add_argument("--private-root", type=Path, required=True)
    parser.add_argument("--evidence-root", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = produce_parity(args.private_root, args.evidence_root, args.results)
    except (ValueError, OSError, ParityError):
        print("parity report failed", file=sys.stderr)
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
