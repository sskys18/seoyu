import hashlib
import json
from pathlib import Path

import pytest

from ops.parity import INVENTORY_COLUMNS, ParityError, main, validate_parity

RELEASE_SHA = "a" * 40
PROFILE_DIGEST = "b" * 64


@pytest.fixture(autouse=True)
def isolated_synthetic_root(tmp_path, monkeypatch):
    # Scratch is inside the checkout. Only hide Git ancestors above this fixture.
    existing = Path.exists
    outside = {parent / ".git" for parent in tmp_path.parents}
    monkeypatch.setattr(
        Path, "exists", lambda path: path not in outside and existing(path)
    )


def test_rejects_nested_repository(tmp_path):
    private, evidence, *_ = prepare(tmp_path)
    (private / ".git").mkdir()
    with pytest.raises(ParityError, match="repository"):
        validate_parity(private, evidence)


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
    for directory in (
        private_root,
        private_root / "inventory",
        private_root / "evidence",
        private_root / "evidence" / "release",
        evidence_root,
    ):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)

    rows = rows or [
        inventory_row("oci:digest"),
        inventory_row("oci:paused", enabled=False),
    ]
    inventory_text = ",".join(INVENTORY_COLUMNS) + "\n"
    for row in rows:
        inventory_text += ",".join(row[column] for column in INVENTORY_COLUMNS) + "\n"
    inventory_raw = inventory_text.encode("utf-8")
    write_private(private_root / "inventory" / "rows.csv", inventory_raw)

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
    manifest_rows = []
    for row in rows:
        proofs = {}
        for kind in ("positive", "negative"):
            path = f"proofs/{row['id'].replace(':', '-')}-{kind}.json"
            content = json.dumps(
                {"row": row["id"], "direction": kind, "synthetic": True}
            ).encode("utf-8")
            digest = write_private(evidence_root / path, content)
            proofs[kind] = {
                "status": "pass",
                "testVersion": "parity-tests/1",
                "proof": {"path": path, "sha256": digest},
            }
        manifest_rows.append(
            {
                "id": row["id"],
                "enabled": row["enabled"] == "true",
                "trigger": row["trigger"],
                "timezone": row["timezone"],
                "phase": row["phase"],
                "test": row["test"],
                "positive": proofs["positive"],
                "negative": proofs["negative"],
                "sideEffects": [],
            }
        )
    manifest = {
        "schema": "seoyu-parity/2",
        "releaseSha": RELEASE_SHA,
        "profileDigest": PROFILE_DIGEST,
        "capturedAt": "2026-12-15T04:30:00Z",
        "testVersion": "parity-tests/1",
        "rows": manifest_rows,
    }
    write_private(
        evidence_root / "G2-parity.json", json.dumps(manifest).encode("utf-8")
    )
    return private_root, evidence_root, manifest, rows


def rewrite_json(path, value):
    write_private(path, json.dumps(value).encode("utf-8"))


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"reviewBy": "2026-12-10T00:00:00Z"},
        {"phaseBAt": "2026-12-14T00:00:00Z"},
        {"reviewedAt": None},
        {"startsAt": "2026-11-30T00:00:00Z"},
    ],
)
def test_bounded_path_exception(tmp_path, change):
    row = inventory_row("oci:digest", exception_expiry="2026-12-31T00:00:00Z")
    private, evidence, *_ = prepare(tmp_path, [row])
    path = evidence / "G0-baseline.json"
    baseline = json.loads(path.read_text())
    baseline["pathException"] = {
        "owner": "operator",
        "startsAt": "2026-12-01T00:00:00Z",
        "reviewBy": "2026-12-08T00:00:00Z",
        "reviewedAt": "2026-12-07T00:00:00Z",
    } | change
    rewrite_json(path, baseline)
    if change:
        with pytest.raises(ParityError):
            validate_parity(private, evidence)
    else:
        assert validate_parity(private, evidence).rows == 1


def test_validates_exact_inventory_coverage_and_reports_only_counts(tmp_path):
    private_root, evidence_root, _manifest, _rows = prepare(tmp_path)

    result = validate_parity(private_root, evidence_root)

    assert (result.rows, result.enabled, result.disabled) == (2, 1, 1)


def test_accepts_mixed_verified_phases_bound_per_row(tmp_path):
    rows = [
        inventory_row("oci:phase-a", phase="A"),
        inventory_row("oci:phase-m", phase="M"),
        inventory_row("oci:phase-b", phase="B"),
    ]
    private_root, evidence_root, _manifest, _rows = prepare(tmp_path, rows)

    result = validate_parity(private_root, evidence_root)

    assert (result.rows, result.enabled, result.disabled) == (3, 3, 0)


def test_g2_phase_must_match_its_inventory_row(tmp_path):
    rows = [
        inventory_row("oci:phase-a", phase="A"),
        inventory_row("oci:phase-m", phase="M"),
    ]
    private_root, evidence_root, manifest, _rows = prepare(tmp_path, rows)
    manifest["rows"][1]["phase"] = "A"
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError, match="phase differ"):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize("phase", ["NOT_RUN", "offline-only", "UNKNOWN", "C"])
def test_rejects_unverified_or_unrecognized_inventory_phases(tmp_path, phase):
    private_root, evidence_root, _manifest, _rows = prepare(
        tmp_path, [inventory_row("oci:digest", phase=phase)]
    )

    with pytest.raises(ParityError):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize("phase", ["NOT_RUN", "offline-only", "C"])
def test_rejects_unverified_or_unrecognized_g2_phases(tmp_path, phase):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    manifest["rows"][0]["phase"] = phase
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError):
        validate_parity(private_root, evidence_root)


def test_rejects_legacy_global_phase_manifest(tmp_path):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    manifest["schema"] = "seoyu-parity/1"
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError, match="unsupported G2 schema"):
        validate_parity(private_root, evidence_root)

    manifest["schema"] = "seoyu-parity/2"
    manifest["phase"] = "A"
    rewrite_json(evidence_root / "G2-parity.json", manifest)
    with pytest.raises(ParityError, match="manifest fields"):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize(
    "header",
    [
        INVENTORY_COLUMNS[:-1],
        (*INVENTORY_COLUMNS[:-1], "unexpected"),
        (*INVENTORY_COLUMNS[1:], INVENTORY_COLUMNS[0]),
    ],
)
def test_requires_exact_ordered_g0_columns(tmp_path, header):
    private_root, evidence_root, _manifest, rows = prepare(tmp_path)
    inventory = ",".join(header) + "\n"
    inventory += ",".join(rows[0][name] for name in header if name in rows[0]) + "\n"
    write_private(private_root / "inventory" / "rows.csv", inventory.encode())

    with pytest.raises(ParityError):
        validate_parity(private_root, evidence_root)


def test_inventory_hash_is_bound_to_g0_baseline(tmp_path):
    private_root, evidence_root, _manifest, _rows = prepare(tmp_path)
    inventory_path = private_root / "inventory" / "rows.csv"
    inventory_path.write_bytes(inventory_path.read_bytes() + b"\n")
    inventory_path.chmod(0o600)

    with pytest.raises(ParityError, match="digest"):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize("key", ["releaseSha", "profileDigest"])
def test_requires_matching_release_sha_and_profile_digest_pair(tmp_path, key):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    manifest[key] = "c" * (40 if key == "releaseSha" else 64)
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError, match="pair mismatch"):
        validate_parity(private_root, evidence_root)


def test_rejects_missing_extra_or_duplicate_g2_rows(tmp_path):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    manifest["rows"].pop()
    rewrite_json(evidence_root / "G2-parity.json", manifest)
    with pytest.raises(ParityError, match="sets differ"):
        validate_parity(private_root, evidence_root)

    manifest["rows"].append(manifest["rows"][0])
    rewrite_json(evidence_root / "G2-parity.json", manifest)
    with pytest.raises(ParityError, match="duplicate"):
        validate_parity(private_root, evidence_root)

    manifest["rows"].pop()
    manifest["rows"][0]["id"] = "unexpected-row"
    rewrite_json(evidence_root / "G2-parity.json", manifest)
    with pytest.raises(ParityError, match="sets differ"):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize("direction", ["positive", "negative"])
def test_requires_both_proof_directions(tmp_path, direction):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    del manifest["rows"][0][direction]
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError, match="row fields"):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize("direction", ["positive", "negative"])
def test_proof_hash_must_match_private_artifact(tmp_path, direction):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    proof = manifest["rows"][0][direction]["proof"]
    proof["sha256"] = "0" * 64
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError, match="digest"):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize(
    "field,value", [("enabled", False), ("trigger", "09:00"), ("timezone", "UTC")]
)
def test_g2_rows_must_match_inventory_control_fields(tmp_path, field, value):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    manifest["rows"][0][field] = value
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError, match="differ"):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize("trigger", ["webhook", "watcher", "@reboot"])
def test_allows_not_applicable_timezone_for_zoneless_triggers(tmp_path, trigger):
    row = inventory_row(
        f"oci:{trigger}",
        trigger=trigger,
        timezone="N/A",
        exception_expiry="N/A",
    )
    private_root, evidence_root, _manifest, _rows = prepare(tmp_path, [row])

    result = validate_parity(private_root, evidence_root)

    assert (result.rows, result.enabled) == (1, 1)


def test_rejects_not_applicable_timezone_for_zoned_trigger(tmp_path):
    row = inventory_row("oci:digest", timezone="N/A")
    private_root, evidence_root, _manifest, _rows = prepare(tmp_path, [row])

    with pytest.raises(ParityError, match="not-applicable|timezone"):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize("field", ["source", "phase"])
def test_rejects_not_applicable_in_applicable_inventory_fields(tmp_path, field):
    private_root, evidence_root, _manifest, _rows = prepare(
        tmp_path, [inventory_row("oci:digest", **{field: "N/A"})]
    )

    with pytest.raises(ParityError):
        validate_parity(private_root, evidence_root)


def test_allows_not_applicable_expiry_for_non_exception(tmp_path):
    private_root, evidence_root, _manifest, _rows = prepare(
        tmp_path,
        [inventory_row("oci:digest", exception_expiry="N/A")],
    )

    result = validate_parity(private_root, evidence_root)

    assert (result.rows, result.enabled) == (1, 1)


@pytest.mark.parametrize("field", ["phase", "test"])
def test_rejects_not_applicable_in_applicable_g2_fields(tmp_path, field):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    manifest["rows"][0][field] = "N/A"
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize("status", ["NOT_RUN", "offline-only"])
@pytest.mark.parametrize("direction", ["positive", "negative"])
def test_rejects_unrun_positive_or_negative_proof(tmp_path, status, direction):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    manifest["rows"][0][direction]["status"] = status
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError, match="test proof"):
        validate_parity(private_root, evidence_root)


def test_disabled_rows_must_have_no_side_effects(tmp_path):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    manifest["rows"][1]["sideEffects"] = ["synthetic-send"]
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError, match="side effects"):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize("value", ["", "unknown", "TBD", "?"])
def test_rejects_unknown_inventory_values(tmp_path, value):
    private_root, evidence_root, _manifest, rows = prepare(
        tmp_path, [inventory_row("oci:digest", source=value)]
    )
    del rows

    with pytest.raises(ParityError, match="unknown"):
        validate_parity(private_root, evidence_root)


@pytest.mark.parametrize(
    "path", [".", "../outside.json", "/tmp/proof.json", "proofs\\file.json"]
)
def test_rejects_escaping_or_non_posix_proof_paths(tmp_path, path):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    manifest["rows"][0]["positive"]["proof"]["path"] = path
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError, match="proof path"):
        validate_parity(private_root, evidence_root)


def test_rejects_symlinked_proof_artifact(tmp_path):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    proof = manifest["rows"][0]["positive"]["proof"]
    path = evidence_root / proof["path"]
    target = evidence_root / "proofs" / "outside.json"
    target.write_bytes(path.read_bytes())
    target.chmod(0o600)
    path.unlink()
    path.symlink_to(target)
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    with pytest.raises(ParityError):
        validate_parity(private_root, evidence_root)


def test_cli_redacts_private_paths_and_contents(tmp_path, capsys):
    private_root, evidence_root, manifest, _rows = prepare(tmp_path)
    secret = "synthetic-private-path-canary"
    manifest["private-note"] = secret
    rewrite_json(evidence_root / "G2-parity.json", manifest)

    status = main(
        ["--private-root", str(private_root), "--evidence-root", str(evidence_root)]
    )
    captured = capsys.readouterr()

    assert status == 1
    assert secret not in captured.out + captured.err
    assert str(private_root) not in captured.out + captured.err


def test_rejects_duplicate_json_keys(tmp_path):
    private_root, evidence_root, _manifest, _rows = prepare(tmp_path)
    baseline = b'{"schema":"x","schema":"y"}'
    write_private(evidence_root / "G0-baseline.json", baseline)

    with pytest.raises(ParityError, match="duplicate"):
        validate_parity(private_root, evidence_root)
