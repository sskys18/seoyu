import csv
import hashlib
import io
import json
from pathlib import Path

import pytest

from ops import baseline, profile_check, upstreams
from ops.baseline import produce_baseline
from ops.parity import INVENTORY_COLUMNS, ParityError
from ops.profile_check import project

RELEASE_SHA = "a" * 40
UPSTREAM_PINS = json.loads(upstreams.PINS.read_text(encoding="utf-8"))
AUTHORITY = {
    "owner": "synthetic-owner",
    "verified": True,
    "observedSchema": 45,
    "brokerAuthoritySha256": "b" * 64,
    "ddlSha256": "c" * 64,
    "gatewayVersion": UPSTREAM_PINS["gajae-way"]["version"],
    "gatewayCommit": UPSTREAM_PINS["gajae-way"]["commit"],
    "engineVersion": UPSTREAM_PINS["gajae-code"]["version"],
    "engineIntegrity": UPSTREAM_PINS["gajae-code"]["integrity"],
    "engineExecutableSha256": "d" * 64,
}
SCHEMA = "seoyu-profile/1"


@pytest.fixture(autouse=True)
def isolate_synthetic_root(tmp_path, monkeypatch):
    monkeypatch.setattr(profile_check, "ROOT", tmp_path / "checkout")
    outside = {parent / ".git" for parent in tmp_path.parents}
    exists = Path.exists
    monkeypatch.setattr(
        Path, "exists", lambda path: path not in outside and exists(path)
    )


def write_private(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    path.write_bytes(data)
    path.chmod(0o600)
    return hashlib.sha256(data).hexdigest()


def private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def inventory_row(host: str, inventory_id: str, trigger: str, *, expiry="none"):
    return {
        "id": inventory_id,
        "host": host,
        "feature": "synthetic-fixture",
        "source": "launchd" if host == "mac" else "systemd-user",
        "old_entry": f"legacy-{host}-fixture",
        "new_entry": f"fixture-{host}-unit",
        "trigger": trigger,
        "timezone": "Asia/Seoul",
        "enabled": "true",
        "route_ref": "synthetic-route",
        "dependency": "none",
        "state_path": f"state/{host}-fixture.db",
        "schema": "42",
        "watermark": "synthetic-cursor-1",
        "owner_lock": f"locks/{host}-fixture.lock",
        "grant": "synthetic-owner",
        "phase": "A",
        "test": "synthetic-parity-v1",
        "inverse": "disable-synthetic-unit",
        "evidence": "E/G2-parity.json",
        "exception_expiry": expiry,
    }


def write_inventory(private_root: Path, rows: list[dict[str, str]]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.DictWriter(
        output,
        fieldnames=INVENTORY_COLUMNS,
        lineterminator="\n",
    )
    writer.writeheader()
    writer.writerows(rows)
    raw = output.getvalue().encode("utf-8")
    write_private(private_root / "inventory" / "rows.csv", raw)
    return raw


def prepare(tmp_path, monkeypatch, *, path_exception=False):
    private_root = tmp_path / "private"
    evidence_root = private_root / "evidence" / "synthetic-release" / "window-1"
    for directory in (
        private_root,
        private_root / "inventory",
        private_root / "targets",
        private_root / "evidence",
        private_root / "evidence" / "synthetic-release",
        evidence_root,
        evidence_root / "proofs",
    ):
        private_directory(directory)

    rows = []
    targets = {}
    target_digests = {}
    for host in ("mac", "oci"):
        inventory_id = ("mac:" if host == "mac" else "service:") + hashlib.sha256(
            f"synthetic-{host}".encode("ascii")
        ).hexdigest()
        row_trigger = "launchd service" if host == "mac" else "systemd service"
        trigger = "launchd" if host == "mac" else "systemd"
        row = inventory_row(
            host,
            inventory_id,
            row_trigger,
            expiry=(
                "2026-12-31T00:00:00Z" if path_exception and host == "oci" else "none"
            ),
        )
        rows.append(row)
        module = {
            "id": f"{host}:fixture",
            "kind": "ci-usage" if host == "mac" else "gateway",
            "inventory": inventory_id,
            "enabled": True,
            "state": f"state/{host}-fixture",
            "requires": [],
            "trigger": trigger,
            "activationDigest": hashlib.sha256(
                f"{row_trigger}\0Asia/Seoul".encode()
            ).hexdigest(),
        }
        if host == "mac":
            module["credential"] = "mac:fixture-credential"
        target_raw = json.dumps(
            {"host": host, "release": RELEASE_SHA, "modules": [module]},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        target_digests[host] = write_private(
            private_root / "targets" / f"{host}.json", target_raw
        )
        targets[host] = target_digests[host]

    inventory_raw = write_inventory(private_root, rows)
    profile_raw = json.dumps(
        {"schema": SCHEMA, "release": RELEASE_SHA, "targets": targets},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    write_private(private_root / "profile.json", profile_raw)

    original_check_output = baseline.subprocess.check_output

    def fake_check_output(command, *, cwd, text):
        if command == ["git", "rev-parse", "HEAD"]:
            return RELEASE_SHA + "\n"
        if command == ["git", "status", "--porcelain", "--untracked-files=all"]:
            return ""
        return original_check_output(command, cwd=cwd, text=text)

    monkeypatch.setattr(baseline.subprocess, "check_output", fake_check_output)

    expected = {
        "schema": SCHEMA,
        "authority": AUTHORITY,
        "releaseSha": RELEASE_SHA,
        "profileDigest": hashlib.sha256(profile_raw).hexdigest(),
        "inventorySha256": hashlib.sha256(inventory_raw).hexdigest(),
        "targetDigests.mac": target_digests["mac"],
        "targetDigests.oci": target_digests["oci"],
    }
    review = {
        "status": "reviewed",
        "schema": SCHEMA,
        "authority": AUTHORITY,
    }
    if path_exception:
        review["pathException"] = {
            "owner": "operator",
            "startsAt": "2026-12-01T00:00:00Z",
            "reviewBy": "2026-12-08T00:00:00Z",
            "reviewedAt": "2026-12-07T00:00:00Z",
        }
        expected["pathException"] = review["pathException"]

    controls = {}
    for name, value in expected.items():
        proof_path = f"proofs/{name.replace('.', '-')}.json"
        proof_raw = json.dumps(
            {"control": name, "value": value},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        proof_digest = write_private(evidence_root / proof_path, proof_raw)
        controls[name] = {
            "value": value,
            "proof": {"path": proof_path, "sha256": proof_digest},
        }
    review["controls"] = controls
    review_path = evidence_root / "reviewed.json"
    write_private(
        review_path,
        json.dumps(review, sort_keys=True, separators=(",", ":")).encode("utf-8"),
    )
    return {
        "private": private_root,
        "evidence": evidence_root,
        "review": review_path,
        "rows": rows,
        "review_data": review,
        "target_digests": target_digests,
    }


def rewrite_review(data, review):
    write_private(
        data["review"],
        json.dumps(review, sort_keys=True, separators=(",", ":")).encode("utf-8"),
    )


def test_produces_private_g0_with_both_validated_target_digests(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    calls = []
    real_project = project

    def record_project(root, host, release):
        calls.append((host, release))
        return real_project(root, host, release)

    monkeypatch.setattr(baseline, "project", record_project)

    result = produce_baseline(data["private"], data["evidence"], data["review"])

    assert calls == [("mac", RELEASE_SHA), ("oci", RELEASE_SHA)]
    assert result["targetDigests"] == data["target_digests"]
    assert result["proofs"].keys() == data["review_data"]["controls"].keys()
    output = data["evidence"] / "G0-baseline.json"
    assert json.loads(output.read_text()) == result
    assert output.stat().st_mode & 0o777 == 0o600


def test_preserves_reviewed_bounded_path_exception(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch, path_exception=True)

    result = produce_baseline(data["private"], data["evidence"], data["review"])

    assert result["pathException"] == data["review_data"]["pathException"]
    assert "pathException" in result["proofs"]


def test_rejects_incomplete_21_column_inventory(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    path = data["private"] / "inventory" / "rows.csv"
    path.write_text("id,host,enabled\nsynthetic,oci,true\n")
    path.chmod(0o600)

    with pytest.raises(ParityError, match="inventory header"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_rejects_inventory_with_unknown_values(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    data["rows"][0]["source"] = "unknown"
    write_inventory(data["private"], data["rows"])

    with pytest.raises(ParityError, match="unknown"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_rejects_inventory_not_covered_by_both_host_projections(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    write_inventory(data["private"], data["rows"][:1])

    with pytest.raises(ValueError, match="coverage"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_rejects_untyped_private_profile(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    profile_path = data["private"] / "profile.json"
    profile = json.loads(profile_path.read_bytes())
    profile["schema"] = 7
    write_private(
        profile_path,
        json.dumps(profile, sort_keys=True, separators=(",", ":")).encode("utf-8"),
    )

    with pytest.raises(ValueError, match="profile schema"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_rejects_profile_target_drift(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    target = data["private"] / "targets" / "mac.json"
    target.write_bytes(target.read_bytes() + b" ")
    target.chmod(0o600)

    with pytest.raises(ValueError, match="target drift"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_rejects_dirty_source_head(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    original_check_output = baseline.subprocess.check_output

    def dirty_check_output(command, *, cwd, text):
        if command == ["git", "status", "--porcelain", "--untracked-files=all"]:
            return " M synthetic-source.py\n"
        return original_check_output(command, cwd=cwd, text=text)

    monkeypatch.setattr(baseline.subprocess, "check_output", dirty_check_output)

    with pytest.raises(ParityError, match="not clean"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_rejects_unverified_authority_and_schema_mismatch(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    review = data["review_data"]
    review["authority"] = AUTHORITY | {"verified": False}
    rewrite_review(data, review)

    with pytest.raises(ParityError, match="unverified authority"):
        produce_baseline(data["private"], data["evidence"], data["review"])

    data = prepare(tmp_path / "schema", monkeypatch)
    review = data["review_data"]
    review["schema"] = "seoyu-profile/unknown"
    rewrite_review(data, review)

    with pytest.raises(ParityError, match="schema mismatch"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_rejects_pre_upgrade_schema(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    review = data["review_data"]
    review["authority"] = AUTHORITY | {"observedSchema": 43}
    rewrite_review(data, review)
    with pytest.raises(ParityError, match="gateway schema mismatch"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_rejects_newer_engine_authority(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    review = data["review_data"]
    major, minor, patch = map(int, AUTHORITY["engineVersion"].split("."))
    review["authority"] = AUTHORITY | {"engineVersion": f"{major}.{minor}.{patch + 1}"}
    rewrite_review(data, review)

    with pytest.raises(ParityError, match="upstream authority mismatch"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_rejects_wrong_gateway_revision(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    review = data["review_data"]
    wrong_commit = ("0" if AUTHORITY["gatewayCommit"][0] != "0" else "1") + AUTHORITY[
        "gatewayCommit"
    ][1:]
    review["authority"] = AUTHORITY | {"gatewayCommit": wrong_commit}
    rewrite_review(data, review)

    with pytest.raises(ParityError, match="upstream authority mismatch"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_requires_engine_executable_digest(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    review = data["review_data"]
    review["authority"] = AUTHORITY.copy()
    del review["authority"]["engineExecutableSha256"]
    rewrite_review(data, review)

    with pytest.raises(ParityError, match="invalid verified authority"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_requires_a_named_proof_for_every_control(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    review = data["review_data"]
    del review["controls"]["targetDigests.oci"]
    rewrite_review(data, review)

    with pytest.raises(ParityError, match="controls"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_rejects_duplicate_or_stale_control_proofs(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    review = data["review_data"]
    review["controls"]["targetDigests.oci"]["proof"] = dict(
        review["controls"]["targetDigests.mac"]["proof"]
    )
    rewrite_review(data, review)

    with pytest.raises(ParityError, match="duplicate"):
        produce_baseline(data["private"], data["evidence"], data["review"])

    data = prepare(tmp_path / "stale", monkeypatch)
    review = data["review_data"]
    proof_path = data["evidence"] / review["controls"]["schema"]["proof"]["path"]
    write_private(proof_path, b'{"control":"schema","value":"stale"}')

    with pytest.raises(ParityError, match="digest mismatch"):
        produce_baseline(data["private"], data["evidence"], data["review"])

    data = prepare(tmp_path / "stale-value", monkeypatch)
    review = data["review_data"]
    proof = review["controls"]["schema"]["proof"]
    proof_path = data["evidence"] / proof["path"]
    stale_raw = json.dumps(
        {"control": "schema", "value": "seoyu-profile/old"},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    proof["sha256"] = write_private(proof_path, stale_raw)
    rewrite_review(data, review)

    with pytest.raises(ParityError, match="stale or mismatched"):
        produce_baseline(data["private"], data["evidence"], data["review"])


def test_refuses_to_overwrite_existing_g0(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)
    output = data["evidence"] / "G0-baseline.json"
    prior = b"synthetic-existing-baseline\n"
    write_private(output, prior)

    with pytest.raises(ParityError, match="already exists"):
        produce_baseline(data["private"], data["evidence"], data["review"])

    assert output.read_bytes() == prior


def test_rejects_review_and_proofs_outside_private_evidence(tmp_path, monkeypatch):
    data = prepare(tmp_path, monkeypatch)

    with pytest.raises(ParityError, match="private"):
        produce_baseline(
            data["private"], data["evidence"], tmp_path / "outside-review.json"
        )

    review = data["review_data"]
    review["controls"]["schema"]["proof"]["path"] = "../outside.json"
    rewrite_review(data, review)
    with pytest.raises(ParityError, match="proof path"):
        produce_baseline(data["private"], data["evidence"], data["review"])
