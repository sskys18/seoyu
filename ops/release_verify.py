"""Verify a local ``seoyu-release/1`` manifest and its seven release artifacts.

The manifest has exactly ``schema``, ``sourceCommit``, ``platform``, and
``artifacts`` fields. ``artifacts`` maps the six fixed Seoyu executable names
and ``source.tar`` to lowercase SHA-256 digests. Verification needs an external
Ed25519 public key and OpenSSH ``ssh-keygen -Y verify``; it never extracts or
executes an artifact. Supported platforms are ``linux-x64``, ``linux-arm64``,
and ``darwin-arm64``.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SCHEMA = "seoyu-release/1"
NAMESPACE = "seoyu-release"
SIGNER_IDENTITY = "seoyu-release"
SUPPORTED_PLATFORMS = frozenset({"linux-x64", "linux-arm64", "darwin-arm64"})
BINARY_NAMES = (
    "seoyu",
    "seoyu-gateway",
    "seoyu-discord",
    "seoyu-telegram",
    "seoyu-slack",
    "seoyu-admin",
)
SOURCE_ARCHIVE = "source.tar"
ARTIFACT_NAMES = (*BINARY_NAMES, SOURCE_ARCHIVE)
MANIFEST_MAX_BYTES = 64 * 1024
SIGNATURE_MAX_BYTES = 64 * 1024
PUBLIC_KEY_MAX_BYTES = 4 * 1024
_COMMIT_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


class ReleaseVerificationError(ValueError):
    """Local release evidence is malformed, unsafe, or inconsistent."""


@dataclass(frozen=True)
class ReleaseVerification:
    source_commit: str
    platform: str
    artifact_count: int


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ReleaseVerificationError("malformed release manifest")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ReleaseVerificationError("malformed release manifest")


def _parse_manifest(raw: bytes) -> tuple[str, str, dict[str, str]]:
    try:
        manifest = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
        raise ReleaseVerificationError("malformed release manifest") from None

    if type(manifest) is not dict or set(manifest) != {
        "schema",
        "sourceCommit",
        "platform",
        "artifacts",
    }:
        raise ReleaseVerificationError("malformed release manifest")
    if manifest["schema"] != SCHEMA:
        raise ReleaseVerificationError("unsupported release manifest schema")

    source_commit = manifest["sourceCommit"]
    platform = manifest["platform"]
    artifacts = manifest["artifacts"]
    if (
        not isinstance(source_commit, str)
        or _COMMIT_RE.fullmatch(source_commit) is None
    ):
        raise ReleaseVerificationError("invalid source commit")
    if not isinstance(platform, str) or platform not in SUPPORTED_PLATFORMS:
        raise ReleaseVerificationError("unsupported release platform")
    if type(artifacts) is not dict or set(artifacts) != set(ARTIFACT_NAMES):
        raise ReleaseVerificationError("release artifact set mismatch")
    if any(
        not isinstance(artifacts[name], str)
        or _SHA256_RE.fullmatch(artifacts[name]) is None
        for name in ARTIFACT_NAMES
    ):
        raise ReleaseVerificationError("invalid artifact SHA-256")
    return source_commit, platform, artifacts


def _read_regular_file(
    path: str | os.PathLike[str], *, label: str, maximum: int
) -> bytes:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow == 0:
        raise ReleaseVerificationError("no-follow file access is unavailable")
    flags = (
        os.O_RDONLY
        | nofollow
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(os.fspath(path), flags)
    except (OSError, TypeError, ValueError):
        raise ReleaseVerificationError(f"unsafe {label}") from None
    try:
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ReleaseVerificationError(f"unsafe {label}")
            content = stream.read(maximum + 1)
    except OSError:
        raise ReleaseVerificationError(f"unreadable {label}") from None
    if len(content) > maximum:
        raise ReleaseVerificationError(f"oversized {label}")
    return content


def _ssh_ed25519_key(raw: bytes) -> tuple[bytes, bytes]:
    try:
        lines = raw.decode("ascii").splitlines()
        if len(lines) != 1:
            raise ValueError
        parts = lines[0].split()
        if len(parts) < 2 or parts[0] != "ssh-ed25519":
            raise ValueError
        encoded_key = parts[1].encode("ascii")
        blob = base64.b64decode(encoded_key, validate=True)
        if base64.b64encode(blob) != encoded_key:
            raise ValueError
        key_type, offset = _ssh_string(blob, 0)
        public_key, offset = _ssh_string(blob, offset)
        if key_type != b"ssh-ed25519" or len(public_key) != 32 or offset != len(blob):
            raise ValueError
    except (UnicodeDecodeError, ValueError, binascii.Error):
        raise ReleaseVerificationError("invalid trusted Ed25519 public key") from None
    return b"ssh-ed25519", encoded_key


def _ssh_string(blob: bytes, offset: int) -> tuple[bytes, int]:
    if offset + 4 > len(blob):
        raise ValueError
    length = int.from_bytes(blob[offset : offset + 4], "big")
    start = offset + 4
    end = start + length
    if end > len(blob):
        raise ValueError
    return blob[start:end], end


def _write_private_file(path: Path, content: bytes) -> None:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow == 0:
        raise ReleaseVerificationError("no-follow file access is unavailable")
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
    except OSError:
        raise ReleaseVerificationError(
            "could not prepare signature verification"
        ) from None


def _verify_signature(manifest: bytes, signature: bytes, key: bytes) -> None:
    ssh_keygen = shutil.which("ssh-keygen")
    if ssh_keygen is None:
        raise ReleaseVerificationError("ssh-keygen is unavailable")
    key_type, encoded_key = _ssh_ed25519_key(key)
    allowed_signer = (
        SIGNER_IDENTITY.encode("ascii") + b" " + key_type + b" " + encoded_key + b"\n"
    )
    try:
        with tempfile.TemporaryDirectory(prefix="seoyu-release-verify-") as directory:
            allowed_path = Path(directory) / "allowed_signers"
            signature_path = Path(directory) / "manifest.sig"
            _write_private_file(allowed_path, allowed_signer)
            _write_private_file(signature_path, signature)
            result = subprocess.run(
                [
                    ssh_keygen,
                    "-Y",
                    "verify",
                    "-f",
                    str(allowed_path),
                    "-I",
                    SIGNER_IDENTITY,
                    "-n",
                    NAMESPACE,
                    "-s",
                    str(signature_path),
                ],
                input=manifest,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": directory,
                    "LC_ALL": "C",
                    "LANG": "C",
                },
                timeout=10,
                check=False,
            )
    except (OSError, subprocess.SubprocessError):
        raise ReleaseVerificationError("signature verification failed") from None
    if result.returncode != 0:
        raise ReleaseVerificationError("signature verification failed")


def _open_artifact_directory(path: str | os.PathLike[str]) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    if nofollow == 0 or directory == 0:
        raise ReleaseVerificationError("no-follow directory access is unavailable")
    try:
        fd = os.open(
            os.fspath(path),
            os.O_RDONLY | directory | nofollow | getattr(os, "O_CLOEXEC", 0),
        )
    except (OSError, TypeError, ValueError):
        raise ReleaseVerificationError("unsafe artifact directory") from None
    try:
        is_directory = stat.S_ISDIR(os.fstat(fd).st_mode)
    except OSError:
        os.close(fd)
        raise ReleaseVerificationError("unsafe artifact directory") from None
    if not is_directory:
        os.close(fd)
        raise ReleaseVerificationError("unsafe artifact directory")
    return fd


def _require_exact_artifact_directory(directory_fd: int) -> None:
    try:
        names = set(os.listdir(directory_fd))
    except OSError:
        raise ReleaseVerificationError("unreadable artifact directory") from None
    if names != set(ARTIFACT_NAMES):
        raise ReleaseVerificationError("release artifact set mismatch")


def _artifact_sha256(directory_fd: int, name: str) -> str:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags = (
        os.O_RDONLY
        | nofollow
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(name, flags, dir_fd=directory_fd)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ReleaseVerificationError("unsafe release artifact")
            digest = hashlib.sha256()
            size = 0
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
            after = os.fstat(stream.fileno())
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except ReleaseVerificationError:
        raise
    except OSError:
        raise ReleaseVerificationError("missing or unsafe release artifact") from None

    if (
        not stat.S_ISREG(current.st_mode)
        or (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino)
        or size != before.st_size
        or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        or (current.st_size, current.st_mtime_ns, current.st_ctime_ns)
        != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
    ):
        raise ReleaseVerificationError("release artifact changed during verification")
    return digest.hexdigest()


def verify_release(
    manifest_path: str | os.PathLike[str],
    signature_path: str | os.PathLike[str],
    artifacts_dir: str | os.PathLike[str],
    trusted_public_key_path: str | os.PathLike[str],
    *,
    expected_source_commit: str,
    expected_platform: str,
) -> ReleaseVerification:
    """Verify a signed exact manifest and all seven named artifacts.

    The trusted Ed25519 public key is supplied out of band. The manifest and
    signature are each limited to 64 KiB, the key to 4 KiB, and signature
    verification requires OpenSSH ``ssh-keygen``. Artifacts are streamed and
    are not size-limited or extracted. Verification creates private temporary
    OpenSSH inputs but does not modify the supplied evidence files.
    """
    if (
        not isinstance(expected_source_commit, str)
        or _COMMIT_RE.fullmatch(expected_source_commit) is None
    ):
        raise ReleaseVerificationError("invalid expected source commit")
    if (
        not isinstance(expected_platform, str)
        or expected_platform not in SUPPORTED_PLATFORMS
    ):
        raise ReleaseVerificationError("unsupported expected platform")

    manifest = _read_regular_file(
        manifest_path, label="release manifest", maximum=MANIFEST_MAX_BYTES
    )
    signature = _read_regular_file(
        signature_path, label="release signature", maximum=SIGNATURE_MAX_BYTES
    )
    public_key = _read_regular_file(
        trusted_public_key_path,
        label="trusted public key",
        maximum=PUBLIC_KEY_MAX_BYTES,
    )
    _verify_signature(manifest, signature, public_key)
    source_commit, platform, expected_digests = _parse_manifest(manifest)
    if not hmac.compare_digest(source_commit, expected_source_commit):
        raise ReleaseVerificationError("source commit mismatch")
    if platform != expected_platform:
        raise ReleaseVerificationError("release platform mismatch")

    directory_fd = _open_artifact_directory(artifacts_dir)
    try:
        _require_exact_artifact_directory(directory_fd)
        for name in ARTIFACT_NAMES:
            actual = _artifact_sha256(directory_fd, name)
            if not hmac.compare_digest(actual, expected_digests[name]):
                raise ReleaseVerificationError("release artifact digest mismatch")
        _require_exact_artifact_directory(directory_fd)
    finally:
        os.close(directory_fd)
    return ReleaseVerification(
        source_commit=source_commit,
        platform=platform,
        artifact_count=len(ARTIFACT_NAMES),
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, metavar="PATH")
    parser.add_argument("--signature", type=Path, required=True, metavar="PATH")
    parser.add_argument("--artifacts-dir", type=Path, required=True, metavar="DIR")
    parser.add_argument(
        "--trusted-public-key", type=Path, required=True, metavar="PATH"
    )
    parser.add_argument("--source-commit", required=True, metavar="SHA")
    parser.add_argument("--platform", required=True, metavar="PLATFORM")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        result = verify_release(
            arguments.manifest,
            arguments.signature,
            arguments.artifacts_dir,
            arguments.trusted_public_key,
            expected_source_commit=arguments.source_commit,
            expected_platform=arguments.platform,
        )
    except ReleaseVerificationError:
        print(
            json.dumps({"status": "reject", "error": "release_verification_failed"}),
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"status": "verified", **asdict(result)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
