"""Build local publication output from a locally verified knowledge sync."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

from workspace.knowledge.verify import verify_sync
from workspace.publishing.project import build_projection

_SHA256_LENGTH = 64
_NOTES_PREFIX = "Atlas/Notes/"


def _approved_notes(approved: dict[str, str]) -> dict[str, str]:
    if not isinstance(approved, dict):
        raise TypeError("approved must map relative note paths to sha256 digests")

    result: dict[str, str] = {}
    for relative, digest in approved.items():
        if not isinstance(relative, str) or not isinstance(digest, str):
            raise TypeError("approved paths and digests must be strings")
        try:
            relative.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise ValueError("approved paths must be valid UTF-8") from None
        path = PurePosixPath(relative)
        if (
            not relative
            or relative.startswith("/")
            or "\\" in relative
            or "\x00" in relative
            or path.is_absolute()
            or path.as_posix() != relative
            or any(
                part in {"", ".", ".."} or part.startswith(".")
                for part in relative.split("/")
            )
            or path.suffix != ".md"
        ):
            raise ValueError("approved paths must be visible relative Markdown paths")
        if len(digest) != _SHA256_LENGTH or any(
            char not in "0123456789abcdef" for char in digest
        ):
            raise ValueError("approved digests must be lowercase sha256 hex")
        result[relative] = digest
    return result


def _canonical_hold_pair(hold_sentinels: tuple[Path, Path]) -> tuple[Path, Path]:
    if not isinstance(hold_sentinels, tuple) or len(hold_sentinels) != 2:
        raise TypeError("hold_sentinels must be an explicit pair of paths")
    canonical: list[Path] = []
    for sentinel in hold_sentinels:
        if not isinstance(sentinel, Path):
            raise TypeError("hold sentinel paths must be pathlib.Path values")
        try:
            # Resolve parents, not the sentinel itself, so a dangling or live
            # symlink at the sentinel path is still observed as a hold.
            canonical.append(sentinel.parent.resolve(strict=False) / sentinel.name)
        except (OSError, RuntimeError):
            raise ValueError("could not safely resolve hold sentinel path") from None
    if canonical[0] == canonical[1]:
        raise ValueError("hold sentinel paths must be distinct")
    return canonical[0], canonical[1]


def _check_hold(hold_sentinels: tuple[Path, Path]) -> None:
    for sentinel in hold_sentinels:
        try:
            sentinel.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise ValueError("could not inspect hold sentinel; publication is held") from None
        raise ValueError("publication is held by a hold sentinel")


def _git(vault: Path, *args: str) -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update({"GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"})
    try:
        result = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "--no-replace-objects",
                "-c",
                "core.fsmonitor=false",
                *args,
            ],
            cwd=vault,
            env=env,
            capture_output=True,
            check=False,
        )
    except OSError:
        raise ValueError("could not read the verified local Git commit") from None
    if result.returncode:
        raise ValueError("could not read the verified local Git commit")
    return result.stdout


def _approved_blob_ids(
    vault: Path, commit: str, approved: dict[str, str]
) -> dict[str, str]:
    found: dict[str, str] = {}
    for relative in approved:
        requested_path = _NOTES_PREFIX + relative
        try:
            tree = _git(
                vault,
                "--literal-pathspecs",
                "ls-tree",
                "-r",
                "-z",
                "--full-tree",
                commit,
                "--",
                requested_path,
            )
        except ValueError:
            raise ValueError("verified commit tree is unavailable locally") from None
        entries = [entry for entry in tree.split(b"\0") if entry]
        if len(entries) != 1:
            raise ValueError("an approved note is missing from the verified commit")
        try:
            metadata, path = entries[0].split(b"\t", 1)
            mode, kind, object_id = metadata.split(b" ")
        except ValueError:
            raise ValueError("verified commit tree has malformed entries") from None
        if path != requested_path.encode("utf-8"):
            raise ValueError("verified commit tree returned an unexpected path")
        if mode not in {b"100644", b"100755"} or kind != b"blob":
            raise ValueError("approved note is not a regular file in the verified commit")
        try:
            found[relative] = object_id.decode("ascii")
        except UnicodeDecodeError:
            raise ValueError("verified commit tree has an invalid blob id") from None

    return found


def _read_approved_blobs(
    vault: Path, blob_ids: dict[str, str], approved: dict[str, str]
) -> dict[str, bytes]:
    blobs: dict[str, bytes] = {}
    for relative, object_id in blob_ids.items():
        blob = _git(vault, "cat-file", "blob", object_id)
        if hashlib.sha256(blob).hexdigest() != approved[relative]:
            raise ValueError("approved note digest does not match the verified commit blob")
        blobs[relative] = blob
    return blobs


def _write_source(root: Path, blobs: dict[str, bytes]) -> None:
    for relative, blob in blobs.items():
        path = root.joinpath(*PurePosixPath(relative).parts)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(blob)


def build_verified_projection(
    vault: Path,
    receipt: dict,
    expected_run: str,
    destination: Path,
    approved: dict[str, str],
    hold_sentinels: tuple[Path, Path],
) -> str:
    """Atomically build a fresh local projection from exactly the verified commit.

    ``approved`` keys are visible Markdown paths relative to ``Atlas/Notes``.
    Both explicit hold paths must be absent before verification and immediately
    before and after publication. Git operations are read-only and use local
    objects only; no fetch or other network operation is performed.

    Return the exact verified commit object id.
    """
    approved_notes = _approved_notes(approved)
    hold_pair = _canonical_hold_pair(hold_sentinels)
    vault_path = Path(vault)
    destination_path = Path(destination)

    _check_hold(hold_pair)
    commit = verify_sync(vault_path, receipt, expected_run)
    blob_ids = _approved_blob_ids(vault_path, commit, approved_notes)
    blobs = _read_approved_blobs(vault_path, blob_ids, approved_notes)

    try:
        vault_root = vault_path.resolve(strict=True)
        output_parent = destination_path.parent.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError("vault and destination parent must be accessible") from None
    if not output_parent.is_dir():
        raise ValueError("destination parent must be an existing directory")
    output = output_parent / destination_path.name
    if output.name in {"", ".", ".."} or os.path.lexists(output):
        raise ValueError("destination must be a fresh directory")
    if output == vault_root or output in vault_root.parents or vault_root in output.parents:
        raise ValueError("vault and release directory must not overlap")

    staging = Path(
        tempfile.mkdtemp(prefix=f".{output.name}.verified-", dir=output_parent)
    )
    try:
        source = staging / "source"
        source.mkdir(mode=0o700)
        _write_source(source, blobs)
        staged_release = staging / "release"
        build_projection(source, staged_release, approved_notes)

        if verify_sync(vault_path, receipt, expected_run) != commit:
            raise ValueError("verified sync changed during publication")
        _check_hold(hold_pair)
        if os.path.lexists(output):
            raise ValueError("destination must be a fresh directory")
        published = staged_release.lstat()
        os.rename(staged_release, output)

        try:
            if verify_sync(vault_path, receipt, expected_run) != commit:
                raise ValueError("verified sync changed during publication")
            _check_hold(hold_pair)
        except BaseException:
            try:
                current = output.lstat()
            except FileNotFoundError:
                current = None
            if current is not None and (current.st_dev, current.st_ino) == (
                published.st_dev,
                published.st_ino,
            ):
                shutil.rmtree(output)
            raise
        return commit
    finally:
        shutil.rmtree(staging, ignore_errors=True)
