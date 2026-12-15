import hashlib
import json
from pathlib import Path

import pytest

from ops.parity import INVENTORY_COLUMNS, ParityError, validate_parity
from ops.parity_report import produce_parity

RELEASE_SHA = "a" * 40
PROFILE_DIGEST = "b" * 64
TEST_VERSION = "synthetic-parity-tests/1"
CAPTURED_AT = "2026-12-15T04:30:00Z"


@pytest.fixture(autouse=True)
def isolated_synthetic_root(tmp_path, monkeypatch):
    existing = Path.exists
    outside = {parent / ".git" for parent in tmp_path.parents}
    monkeypatch.setattr(
        Path, "exists", lambda path: path not in outside and existing(path)
    )


def write_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    path.write_bytes(data)
    path.chmod(0o600)
    return hashlib.sha256(data).hexdigest()


def inventory_row(row_id, *, enabled=True, **changes):
    row = {
        "id": row_id,
        "host": "oci",
        "feature": "digest",
        "source": "systemd-user",
        "old_entry": "legacy.service",
        "new_entry": "seoyu-digest.service",
        "trigger": "08:01",
        "timezone": "Asia/Seoul",
        "enabled": "true" if enabled else "false",
        "route_ref": "oci:route-digest",
        "dependency": "none",
        "state_path": "state/digest.db",
        "schema": "42",
        "watermark": "cursor-17",
        "owner_lock": "locks/digest.lock",
        "grant": "oci:owner",
        "phase": "A",
        "test": "digest-parity-v1",
        "inverse": "disable-new-unit",
        "evidence": "E/G2-parity.json",
        "exception_expiry": "none",
    }
    return row | changes


def prepare(tmp_path, rows=None):
    private_root = tmp_path / "private"
    evidence_root = private_root / "evidence" / "release" / "window"
    rows = rows or [
        inventory_row("oci:digest"),
        inventory_row("oci:paused", enabled=False),
    ]

    inventory_dir = private_root / "inventory"
    evidence_root.mkdir(parents=True, mode=0o700)
    for directory in (
        private_root,
        inventory_dir,
        private_root / "evidence",
        private_root / "evidence" / "release",
    ):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
    evidence_root.chmod(0o700)

    inventory_text = ",".join(INVENTORY_COLUMNS) + "\n"
    for row in rows:
        inventory_text += ",".join(row[column] for column in INVENTORY_COLUMNS) + "\n"
    inventory_raw = inventory_text.encode("utf-8")
    write_private(inventory_dir / "rows.csv", inventory_raw)
    write_private(
        evidence_root / "G0-baseline.json",
        json.dumps(
            {
                "schema": "seoyu-profile/1",
                "authority": {"owner": "synthetic-owner"},
                "releaseSha": RELEASE_SHA,
                "profileDigest": PROFILE_DIGEST,
                "inventorySha256": hashlib.sha256(inventory_raw).hexdigest(),
            }
        ).encode("utf-8"),
    )

    result_rows = []
    proof_digests = {}
    for row in rows:
        proofs = {}
        for direction in ("positive", "negative"):
            path = f"proofs/{row['id'].replace(':', '-')}-{direction}.json"
            proof_content = json.dumps(
                {"row": row["id"], "direction": direction, "synthetic": True}
            ).encode("utf-8")
            proof_digests[path] = write_private(evidence_root / path, proof_content)
            proofs[direction] = {
                "status": "pass",
                "testVersion": TEST_VERSION,
                "proof": path,
            }
        result_rows.append(
            {
                "id": row["id"],
                "positive": proofs["positive"],
                "negative": proofs["negative"],
                "sideEffects": [],
            }
        )

    results_path = tmp_path / "independent-results.json"
    write_private(
        results_path,
        json.dumps(
            {
                "schema": "seoyu-parity-results/1",
                "releaseSha": RELEASE_SHA,
                "profileDigest": PROFILE_DIGEST,
                "inventorySha256": hashlib.sha256(inventory_raw).hexdigest(),
                "capturedAt": CAPTURED_AT,
                "rows": result_rows,
            }
        ).encode("utf-8"),
    )
    return private_root, evidence_root, results_path, result_rows, proof_digests


def rewrite_results(path, rows):
    value = json.loads(path.read_text())
    value["rows"] = rows
    write_private(path, json.dumps(value).encode("utf-8"))


def test_produces_manifest_bound_to_g0_and_validates_exact_inventory(tmp_path):
    private_root, evidence_root, results_path, result_rows, proof_digests = prepare(
        tmp_path
    )

    report = produce_parity(private_root, evidence_root, results_path)

    manifest = json.loads((evidence_root / "G2-parity.json").read_text())
    assert (report.rows, report.enabled, report.disabled) == (2, 1, 1)
    assert (manifest["releaseSha"], manifest["profileDigest"]) == (
        RELEASE_SHA,
        PROFILE_DIGEST,
    )
    assert manifest["capturedAt"] == CAPTURED_AT
    assert manifest["testVersion"] == TEST_VERSION
    assert [row["id"] for row in manifest["rows"]] == [row["id"] for row in result_rows]
    for row in manifest["rows"]:
        for direction in ("positive", "negative"):
            proof = row[direction]["proof"]
            assert proof["sha256"] == proof_digests[proof["path"]]
    assert validate_parity(private_root, evidence_root) == report


def test_requires_complete_exact_inventory_coverage(tmp_path):
    private_root, evidence_root, results_path, result_rows, _proof_digests = prepare(
        tmp_path
    )
    rewrite_results(results_path, result_rows[:-1])

    with pytest.raises(ParityError, match="row sets differ"):
        produce_parity(private_root, evidence_root, results_path)

    assert not (evidence_root / "G2-parity.json").exists()


@pytest.mark.parametrize("field", ["releaseSha", "profileDigest", "inventorySha256"])
def test_rejects_stale_results(tmp_path, field):
    private, evidence, path, _, _ = prepare(tmp_path)
    data = json.loads(path.read_text())
    data[field] = "0" * len(data[field])
    write_private(path, json.dumps(data).encode())
    with pytest.raises(ParityError, match="do not match G0"):
        produce_parity(private, evidence, path)
    assert not (evidence / "G2-parity.json").exists()


def test_rejects_unreported_inventory_ids_before_publication(tmp_path):
    private_root, evidence_root, results_path, result_rows, _proof_digests = prepare(
        tmp_path
    )
    extra = json.loads(json.dumps(result_rows[0]))
    extra["id"] = "oci:not-in-g0"
    rewrite_results(results_path, result_rows + [extra])

    with pytest.raises(ParityError, match="row sets differ"):
        produce_parity(private_root, evidence_root, results_path)

    assert not (evidence_root / "G2-parity.json").exists()


def test_rejects_failed_direction_without_inventing_a_pass(tmp_path):
    private_root, evidence_root, results_path, result_rows, _proof_digests = prepare(
        tmp_path
    )
    changed = json.loads(json.dumps(result_rows))
    changed[0]["negative"]["status"] = "fail"
    rewrite_results(results_path, changed)

    with pytest.raises(ParityError, match="did not pass"):
        produce_parity(private_root, evidence_root, results_path)

    assert not (evidence_root / "G2-parity.json").exists()


def test_removes_manifest_if_parity_validation_rejects_side_effects(tmp_path):
    private_root, evidence_root, results_path, result_rows, _proof_digests = prepare(
        tmp_path
    )
    changed = json.loads(json.dumps(result_rows))
    changed[1]["sideEffects"] = ["synthetic-disabled-side-effect"]
    rewrite_results(results_path, changed)

    with pytest.raises(ParityError, match="side effects"):
        produce_parity(private_root, evidence_root, results_path)

    assert not (evidence_root / "G2-parity.json").exists()


def test_refuses_existing_manifest_and_preserves_it(tmp_path):
    private_root, evidence_root, results_path, _rows, _proof_digests = prepare(tmp_path)
    target = evidence_root / "G2-parity.json"
    original = b"existing synthetic manifest\n"
    write_private(target, original)

    with pytest.raises(ParityError, match="already exists"):
        produce_parity(private_root, evidence_root, results_path)

    assert target.read_bytes() == original
    assert not list(evidence_root.glob(".parity-report-*"))


def test_rejects_mixed_test_versions_without_publication(tmp_path):
    private_root, evidence_root, results_path, result_rows, _proof_digests = prepare(
        tmp_path
    )
    changed = json.loads(json.dumps(result_rows))
    changed[0]["negative"]["testVersion"] = "different-synthetic-version"
    rewrite_results(results_path, changed)

    with pytest.raises(ParityError, match="test versions differ"):
        produce_parity(private_root, evidence_root, results_path)

    assert not (evidence_root / "G2-parity.json").exists()


def test_rejects_reused_proof_files_without_publication(tmp_path):
    private_root, evidence_root, results_path, result_rows, _proof_digests = prepare(
        tmp_path
    )
    changed = json.loads(json.dumps(result_rows))
    changed[0]["negative"]["proof"] = changed[0]["positive"]["proof"]
    rewrite_results(results_path, changed)

    with pytest.raises(ParityError, match="reused proof path"):
        produce_parity(private_root, evidence_root, results_path)

    assert not (evidence_root / "G2-parity.json").exists()
