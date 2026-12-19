import hashlib
import json
import os
import shutil
import subprocess

import pytest

from ops import release_verify

SOURCE_COMMIT = "a" * 40
PLATFORM = "linux-arm64"


def isolated_env(home):
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "LC_ALL": "C",
        "LANG": "C",
    }


def ssh_keygen():
    executable = shutil.which("ssh-keygen")
    if executable is None:
        pytest.skip("OpenSSH ssh-keygen is required")
    return executable


def generate_key(home, name):
    private_key = home / name
    subprocess.run(
        [
            ssh_keygen(),
            "-q",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            "synthetic-test-only",
            "-f",
            str(private_key),
        ],
        check=True,
        env=isolated_env(home),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return private_key


def sign_manifest(case, content, *, private_key=None, namespace="seoyu-release"):
    case["manifest"].write_bytes(content)
    case["signature"].unlink(missing_ok=True)
    subprocess.run(
        [
            ssh_keygen(),
            "-Y",
            "sign",
            "-f",
            str(private_key or case["private_key"]),
            "-n",
            namespace,
            str(case["manifest"]),
        ],
        check=True,
        env=isolated_env(case["root"]),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert case["signature"].is_file()


def manifest_for(case):
    return {
        "schema": release_verify.SCHEMA,
        "sourceCommit": SOURCE_COMMIT,
        "platform": PLATFORM,
        "artifacts": {
            name: hashlib.sha256((case["artifacts"] / name).read_bytes()).hexdigest()
            for name in release_verify.ARTIFACT_NAMES
        },
    }


def signed_json(case, document):
    sign_manifest(
        case,
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        + b"\n",
    )


@pytest.fixture
def release_case(tmp_path):
    key = generate_key(tmp_path, "synthetic-release-key")
    artifacts = tmp_path / "synthetic-artifacts"
    artifacts.mkdir()
    for name in release_verify.ARTIFACT_NAMES:
        (artifacts / name).write_bytes(b"synthetic test artifact: " + name.encode())
    case = {
        "root": tmp_path,
        "private_key": key,
        "public_key": key.with_suffix(".pub"),
        "artifacts": artifacts,
        "manifest": tmp_path / "release-manifest.json",
        "signature": tmp_path / "release-manifest.json.sig",
    }
    signed_json(case, manifest_for(case))
    return case


def verify(case, *, source_commit=SOURCE_COMMIT, platform=PLATFORM):
    return release_verify.verify_release(
        case["manifest"],
        case["signature"],
        case["artifacts"],
        case["public_key"],
        expected_source_commit=source_commit,
        expected_platform=platform,
    )


def test_verifies_signature_identity_source_platform_and_exact_artifact_set(
    release_case,
):
    result = verify(release_case)

    assert result == release_verify.ReleaseVerification(
        source_commit=SOURCE_COMMIT,
        platform=PLATFORM,
        artifact_count=7,
    )


@pytest.mark.parametrize(
    ("source_commit", "platform", "message"),
    [
        ("b" * 40, PLATFORM, "source commit mismatch"),
        (SOURCE_COMMIT, "linux-x64", "release platform mismatch"),
        ("A" * 40, PLATFORM, "invalid expected source commit"),
        (SOURCE_COMMIT, "freebsd-x64", "unsupported expected platform"),
    ],
)
def test_rejects_wrong_expected_identity(
    release_case, source_commit, platform, message
):
    with pytest.raises(release_verify.ReleaseVerificationError, match=message):
        verify(release_case, source_commit=source_commit, platform=platform)


@pytest.mark.parametrize(
    "change", ["extra", "missing", "bad_digest", "bad_platform", "extra_field"]
)
def test_rejects_manifest_substitution_and_malformed_fields(release_case, change):
    document = manifest_for(release_case)
    if change == "extra":
        document["artifacts"]["seoyu-untrusted"] = "0" * 64
    elif change == "missing":
        del document["artifacts"]["seoyu-admin"]
    elif change == "bad_digest":
        document["artifacts"]["seoyu"] = "not-a-sha256"
    elif change == "bad_platform":
        document["platform"] = "linux-x86"
    else:
        document["comment"] = "unsigned extension fields are not accepted"
    signed_json(release_case, document)

    with pytest.raises(release_verify.ReleaseVerificationError):
        verify(release_case)


def test_rejects_duplicate_manifest_keys(release_case):
    raw = (
        b'{"schema":"seoyu-release/1","schema":"seoyu-release/1",'
        b'"sourceCommit":"'
        + SOURCE_COMMIT.encode()
        + b'","platform":"'
        + PLATFORM.encode()
        + b'","artifacts":{}}'
    )
    sign_manifest(release_case, raw)

    with pytest.raises(
        release_verify.ReleaseVerificationError, match="malformed release manifest"
    ):
        verify(release_case)


def test_rejects_manifest_tampering_and_bad_signature(release_case):
    release_case["manifest"].write_bytes(release_case["manifest"].read_bytes() + b" ")
    with pytest.raises(
        release_verify.ReleaseVerificationError, match="signature verification failed"
    ):
        verify(release_case)

    signed_json(release_case, manifest_for(release_case))
    release_case["signature"].write_bytes(b"not an OpenSSH signature")
    with pytest.raises(
        release_verify.ReleaseVerificationError, match="signature verification failed"
    ):
        verify(release_case)


def test_rejects_signature_from_unpinned_key_and_wrong_namespace(release_case):
    other_key = generate_key(release_case["root"], "other-synthetic-key")
    sign_manifest(
        release_case, release_case["manifest"].read_bytes(), private_key=other_key
    )
    with pytest.raises(
        release_verify.ReleaseVerificationError, match="signature verification failed"
    ):
        verify(release_case)

    signed_json(release_case, manifest_for(release_case))
    sign_manifest(
        release_case,
        release_case["manifest"].read_bytes(),
        namespace="not-seoyu-release",
    )
    with pytest.raises(
        release_verify.ReleaseVerificationError, match="signature verification failed"
    ):
        verify(release_case)


def test_rejects_non_ed25519_trusted_key(release_case):
    release_case["public_key"].write_text(
        "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ== synthetic\n"
    )

    with pytest.raises(
        release_verify.ReleaseVerificationError, match="invalid trusted Ed25519"
    ):
        verify(release_case)


@pytest.mark.parametrize("input_name", ["manifest", "signature", "public_key"])
def test_rejects_symlinked_manifest_signature_or_trusted_key(release_case, input_name):
    path = release_case[input_name]
    original = path.with_name(path.name + ".original")
    path.rename(original)
    path.symlink_to(original)

    with pytest.raises(release_verify.ReleaseVerificationError, match="unsafe"):
        verify(release_case)


def test_rejects_symlinked_artifact_and_artifact_directory(release_case, tmp_path):
    binary = release_case["artifacts"] / "seoyu"
    binary.unlink()
    binary.symlink_to(release_case["artifacts"] / "source.tar")
    with pytest.raises(release_verify.ReleaseVerificationError, match="unsafe"):
        verify(release_case)

    binary.unlink()
    binary.write_bytes(b"synthetic test artifact: seoyu")
    real_directory = release_case["artifacts"]
    link_directory = tmp_path / "artifact-directory-link"
    real_directory.rename(tmp_path / "actual-artifacts")
    link_directory.symlink_to(tmp_path / "actual-artifacts", target_is_directory=True)
    release_case["artifacts"] = link_directory
    with pytest.raises(
        release_verify.ReleaseVerificationError, match="unsafe artifact directory"
    ):
        verify(release_case)


def test_rejects_artifact_content_substitution(release_case):
    (release_case["artifacts"] / "seoyu-slack").write_bytes(
        b"substituted synthetic binary"
    )

    with pytest.raises(
        release_verify.ReleaseVerificationError, match="digest mismatch"
    ):
        verify(release_case)


def test_rejects_unlisted_release_artifacts(release_case):
    (release_case["artifacts"] / "unlisted-synthetic-binary").write_bytes(b"unlisted")

    with pytest.raises(
        release_verify.ReleaseVerificationError, match="artifact set mismatch"
    ):
        verify(release_case)


def test_cli_reports_verified_identity_without_artifact_contents(release_case, capsys):
    result = release_verify.main(
        [
            "--manifest",
            str(release_case["manifest"]),
            "--signature",
            str(release_case["signature"]),
            "--artifacts-dir",
            str(release_case["artifacts"]),
            "--trusted-public-key",
            str(release_case["public_key"]),
            "--source-commit",
            SOURCE_COMMIT,
            "--platform",
            PLATFORM,
        ]
    )

    assert result == 0
    assert json.loads(capsys.readouterr().out) == {
        "artifact_count": 7,
        "platform": PLATFORM,
        "source_commit": SOURCE_COMMIT,
        "status": "verified",
    }
