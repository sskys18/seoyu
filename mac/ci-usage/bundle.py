"""Install a verified CI-usage source bundle into an offline test fixture.

This module exposes a Python API only. It never activates launchd, reads host
credentials, or writes outside the explicitly supplied temporary fixture root.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path, PurePosixPath

_FILES = ("monitor.py", "launchd.py", "bundle.py")
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_RUNTIME_NAME = ".ci-usage-bundle"
_LOCK_NAME = ".ci-usage-bundle.lock"
_MARKER_NAME = ".managed"
_MARKER = b"seoyu-ci-usage-bundle/1\n"
_MANIFEST_NAME = ".generation.json"
_SCHEMA = "seoyu-ci-usage-bundle/1"


class BundleError(ValueError):
    """A safe-to-display error while verifying or publishing a fixture bundle."""


def _expected_hashes(value: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(value, Mapping) or set(value) != set(_FILES):
        raise BundleError("expected_sha256 must contain exactly the three bundle files")
    result: dict[str, str] = {}
    for relative in _FILES:
        digest = value[relative]
        if not isinstance(digest, str) or not _HASH_RE.fullmatch(digest):
            raise BundleError(
                "expected_sha256 values must be lowercase SHA-256 digests"
            )
        result[relative] = digest
    return result


def _git(checkout: Path, *arguments: str) -> bytes:
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    try:
        result = subprocess.run(
            [
                "git",
                f"--git-dir={checkout / '.git'}",
                f"--work-tree={checkout}",
                "--no-optional-locks",
                "--no-replace-objects",
                "-c",
                "core.fsmonitor=false",
                *arguments,
            ],
            cwd=checkout,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise BundleError("could not verify the local release checkout") from None
    if result.returncode:
        raise BundleError("could not verify the local release checkout")
    return result.stdout


def _git_text(checkout: Path, *arguments: str) -> str:
    try:
        return _git(checkout, *arguments).decode("ascii").strip()
    except UnicodeDecodeError:
        raise BundleError("local release metadata is invalid") from None


def _check_checkout_root(checkout_root: Path, fixture_root: Path) -> Path:
    try:
        checkout_input = Path(checkout_root)
        fixture = Path(fixture_root).resolve(strict=True)
        original_stat = checkout_input.lstat()
        if stat.S_ISLNK(original_stat.st_mode):
            raise BundleError("checkout root must be a real directory")
        checkout = checkout_input.resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError):
        raise BundleError(
            "checkout and fixture roots must be accessible directories"
        ) from None
    if not stat.S_ISDIR(original_stat.st_mode):
        raise BundleError("checkout root must be a real directory")
    if not stat.S_ISDIR(checkout.stat().st_mode):
        raise BundleError("checkout root must be a real directory")
    if checkout == fixture or fixture not in checkout.parents:
        raise BundleError("checkout must be inside the explicit fixture root")
    return checkout


def _check_fixture_root(fixture_root: Path) -> Path:
    try:
        fixture_input = Path(fixture_root)
        fixture_stat = fixture_input.lstat()
        if stat.S_ISLNK(fixture_stat.st_mode):
            raise BundleError("fixture root must be an existing temporary directory")
        fixture = fixture_input.resolve(strict=True)
        temporary_root = Path(tempfile.gettempdir()).resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError):
        raise BundleError(
            "fixture root must be an existing temporary directory"
        ) from None
    if not stat.S_ISDIR(fixture_stat.st_mode):
        raise BundleError("fixture root must be an existing temporary directory")
    if fixture == temporary_root or temporary_root not in fixture.parents:
        raise BundleError("fixture root must be below the system temporary directory")
    return fixture


def _source_path(checkout: Path, relative: str) -> Path:
    path = checkout
    for part in PurePosixPath("mac/ci-usage", relative).parts:
        path = path / part
        try:
            information = path.lstat()
        except OSError:
            raise BundleError("a required release file is missing") from None
        if stat.S_ISLNK(information.st_mode):
            raise BundleError(
                "release files and their parent directories must not be symlinks"
            )
        if path.name != relative and not stat.S_ISDIR(information.st_mode):
            raise BundleError("release file parent is not a directory")
        if path.name == relative and not stat.S_ISREG(information.st_mode):
            raise BundleError("release files must be regular files")
    return path


def _check_git_storage(checkout: Path) -> None:
    git_directory = checkout / ".git"
    try:
        information = git_directory.lstat()
        if stat.S_ISLNK(information.st_mode) or not stat.S_ISDIR(information.st_mode):
            raise BundleError("checkout must have an in-fixture Git metadata directory")
        pending = [git_directory]
        while pending:
            directory = pending.pop()
            for entry in directory.iterdir():
                child = entry.lstat()
                if stat.S_ISLNK(child.st_mode):
                    raise BundleError("Git metadata must not contain symlinks")
                if stat.S_ISDIR(child.st_mode):
                    pending.append(entry)
                elif not stat.S_ISREG(child.st_mode):
                    raise BundleError(
                        "Git metadata must contain only regular files and directories"
                    )
    except BundleError:
        raise
    except OSError:
        raise BundleError("checkout Git metadata is inaccessible") from None

    for relative in (
        "commondir",
        "objects/info/alternates",
        "objects/info/http-alternates",
    ):
        if os.path.lexists(git_directory / relative):
            raise BundleError("checkout must not use external Git object storage")

    configuration = _git(
        checkout,
        "config",
        "--file",
        str(git_directory / "config"),
        "--no-includes",
        "--null",
        "--list",
    )
    for entry in (item for item in configuration.split(b"\0") if item):
        key = entry.partition(b"\n")[0].lower()
        if key.startswith((b"include.", b"includeif.", b"filter.")) or key in {
            b"core.attributesfile",
            b"core.excludesfile",
            b"core.worktree",
        }:
            raise BundleError(
                "checkout Git configuration can access external files or commands"
            )


def _read_regular_file(path: Path, *, private: bool = False) -> bytes:
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise BundleError("managed bundle files must be regular files")
        if private and stat.S_IMODE(before.st_mode) & 0o077:
            raise BundleError("managed bundle files must have private permissions")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
    except BundleError:
        raise
    except OSError:
        raise BundleError("could not safely read a bundle file") from None

    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
            before.st_dev,
            before.st_ino,
        ):
            raise BundleError("bundle file changed while it was being read")
        if private and stat.S_IMODE(opened.st_mode) & 0o077:
            raise BundleError("managed bundle files must have private permissions")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            return stream.read()
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _tree_blob(checkout: Path, commit: str, relative: str) -> bytes:
    entry = _git(
        checkout,
        "--literal-pathspecs",
        "ls-tree",
        "-z",
        "--full-tree",
        commit,
        "--",
        f"mac/ci-usage/{relative}",
    )
    rows = [row for row in entry.split(b"\0") if row]
    if len(rows) != 1:
        raise BundleError("trusted release tree is missing a required file")
    try:
        metadata, encoded_path = rows[0].split(b"\t", 1)
        mode, kind, object_id = metadata.split(b" ")
        path = encoded_path.decode("ascii")
        object_name = object_id.decode("ascii")
    except (ValueError, UnicodeDecodeError):
        raise BundleError("trusted release tree is malformed") from None
    if path != f"mac/ci-usage/{relative}":
        raise BundleError("trusted release tree returned an unexpected path")
    if mode not in {b"100644", b"100755"} or kind != b"blob":
        raise BundleError("trusted release files must be regular Git blobs")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", object_name):
        raise BundleError("trusted release tree has an invalid blob id")
    return _git(checkout, "cat-file", "blob", object_name)


def _verify_checkout(
    checkout: Path, trusted_commit: str, expected: dict[str, str]
) -> dict[str, bytes]:
    if not isinstance(trusted_commit, str) or not _COMMIT_RE.fullmatch(trusted_commit):
        raise BundleError("trusted_commit must be an exact full Git commit SHA")

    _check_git_storage(checkout)
    head = _git_text(checkout, "rev-parse", "--verify", "HEAD^{commit}")
    if head != trusted_commit:
        raise BundleError("checkout HEAD does not equal trusted_commit")

    current_paths = {relative: _source_path(checkout, relative) for relative in _FILES}
    status = _git(checkout, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if status:
        raise BundleError("release checkout is not clean")

    verified: dict[str, bytes] = {}
    for relative in _FILES:
        blob = _tree_blob(checkout, trusted_commit, relative)
        if hashlib.sha256(blob).hexdigest() != expected[relative]:
            raise BundleError("expected SHA-256 does not match a trusted release blob")
        current = _read_regular_file(current_paths[relative])
        if current != blob:
            raise BundleError("current release file does not match its trusted blob")
        verified[relative] = blob

    if _git_text(checkout, "rev-parse", "--verify", "HEAD^{commit}") != trusted_commit:
        raise BundleError("checkout revision changed during verification")
    if _git(checkout, "status", "--porcelain=v1", "-z", "--untracked-files=all"):
        raise BundleError("release checkout changed during verification")
    return verified


@contextlib.contextmanager
def _writer_lock(fixture: Path) -> Iterator[None]:
    lock_path = fixture / _LOCK_NAME
    created = False
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        try:
            descriptor = os.open(lock_path, flags | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
        except FileExistsError:
            descriptor = os.open(lock_path, flags)
        information = os.fstat(descriptor)
        if not stat.S_ISREG(information.st_mode) or information.st_nlink != 1:
            raise BundleError("writer lock must be a private regular file")
        if created:
            os.fchmod(descriptor, 0o600)
        elif stat.S_IMODE(information.st_mode) & 0o077:
            raise BundleError("writer lock must have private permissions")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise BundleError("another bundle writer holds the fixture lock") from None
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    except BundleError:
        raise
    except OSError:
        raise BundleError("could not acquire the fixture writer lock") from None
    finally:
        if "descriptor" in locals():
            os.close(descriptor)


def _write_private(path: Path, contents: bytes) -> None:
    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _manifest(commit: str, hashes: Mapping[str, str]) -> bytes:
    value = {"schema": _SCHEMA, "commit": commit, "sha256": dict(hashes)}
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode(
        "ascii"
    )


def _verify_generation(path: Path, commit: str) -> dict[str, str]:
    try:
        directory = path.lstat()
        if (
            not stat.S_ISDIR(directory.st_mode)
            or stat.S_IMODE(directory.st_mode) & 0o077
        ):
            raise BundleError("managed generation is not a private directory")
        names = {entry.name for entry in path.iterdir()}
    except BundleError:
        raise
    except OSError:
        raise BundleError("managed generation is inaccessible") from None
    if names != {*_FILES, _MANIFEST_NAME}:
        raise BundleError("managed generation contents are corrupt")

    try:
        manifest_bytes = _read_regular_file(path / _MANIFEST_NAME, private=True)
        manifest = json.loads(manifest_bytes)
    except (BundleError, UnicodeDecodeError, json.JSONDecodeError):
        raise BundleError("managed generation manifest is corrupt") from None
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"schema", "commit", "sha256"}
        or manifest["schema"] != _SCHEMA
        or manifest["commit"] != commit
        or not isinstance(manifest["sha256"], dict)
        or set(manifest["sha256"]) != set(_FILES)
    ):
        raise BundleError("managed generation manifest is corrupt")
    hashes = manifest["sha256"]
    if any(
        not isinstance(hashes[name], str) or not _HASH_RE.fullmatch(hashes[name])
        for name in _FILES
    ):
        raise BundleError("managed generation manifest is corrupt")
    if manifest_bytes != _manifest(commit, hashes):
        raise BundleError("managed generation manifest is corrupt")
    for relative in _FILES:
        content = _read_regular_file(path / relative, private=True)
        if hashlib.sha256(content).hexdigest() != hashes[relative]:
            raise BundleError("managed generation files are corrupt")
    return dict(hashes)


def _check_private_directory(path: Path, label: str) -> None:
    try:
        information = path.lstat()
    except OSError:
        raise BundleError(f"{label} is missing") from None
    if (
        not stat.S_ISDIR(information.st_mode)
        or stat.S_IMODE(information.st_mode) & 0o077
    ):
        raise BundleError(f"{label} must be a private directory")


def _ensure_runtime(fixture: Path) -> tuple[Path, Path]:
    runtime = fixture / _RUNTIME_NAME
    try:
        information = runtime.lstat()
    except FileNotFoundError:
        information = None
    except OSError:
        raise BundleError("managed runtime cannot be inspected") from None

    if information is None:
        try:
            runtime.mkdir(mode=0o700)
            _write_private(runtime / _MARKER_NAME, _MARKER)
            versions = runtime / "versions"
            versions.mkdir(mode=0o700)
        except (BundleError, OSError):
            shutil.rmtree(runtime, ignore_errors=True)
            raise BundleError(
                "could not initialize the private managed runtime"
            ) from None
    else:
        _check_private_directory(runtime, "managed runtime")
        try:
            marker = _read_regular_file(runtime / _MARKER_NAME, private=True)
        except BundleError:
            raise BundleError(
                "runtime exists but is not managed by this bundle API"
            ) from None
        if marker != _MARKER:
            raise BundleError("runtime exists but is not managed by this bundle API")
        versions = runtime / "versions"
        _check_private_directory(versions, "managed versions directory")

    try:
        entries = {entry.name for entry in runtime.iterdir()}
    except OSError:
        raise BundleError("managed runtime is inaccessible") from None
    allowed = {_MARKER_NAME, "versions"}
    current = runtime / "current"
    if os.path.lexists(current):
        try:
            current_info = current.lstat()
            if not stat.S_ISLNK(current_info.st_mode):
                raise BundleError("managed current target is not a symlink")
            target = os.readlink(current)
        except BundleError:
            raise
        except OSError:
            raise BundleError("managed current target is corrupt") from None
        match = re.fullmatch(r"versions/([0-9a-f]{40}|[0-9a-f]{64})", target)
        if not match:
            raise BundleError("managed current target is outside the version store")
        _verify_generation(versions / match.group(1), match.group(1))
        allowed.add("current")

    if entries != allowed:
        raise BundleError("managed runtime contains unexpected entries")

    try:
        version_entries = list(versions.iterdir())
    except OSError:
        raise BundleError("managed versions directory is inaccessible") from None
    for generation in version_entries:
        if not _COMMIT_RE.fullmatch(generation.name):
            raise BundleError("managed versions directory contains an unexpected entry")
        _verify_generation(generation, generation.name)
    return runtime, versions


def _current_identity(runtime: Path) -> tuple[int, int, str] | None:
    current = runtime / "current"
    try:
        information = current.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise BundleError("managed current target changed during install") from None
    if not stat.S_ISLNK(information.st_mode):
        raise BundleError("managed current target changed during install")
    try:
        return information.st_dev, information.st_ino, os.readlink(current)
    except OSError:
        raise BundleError("managed current target changed during install") from None


def _safe_replace_link(runtime: Path, previous: tuple[int, int, str] | None) -> None:
    if _current_identity(runtime) != previous:
        raise BundleError("managed runtime changed during install")


def _publish_generation(
    runtime: Path,
    versions: Path,
    commit: str,
    files: Mapping[str, bytes],
    expected: Mapping[str, str],
    previous: tuple[int, int, str] | None,
) -> Path:
    destination = versions / commit
    if os.path.lexists(destination):
        _verify_generation(destination, commit)
        raise BundleError("release generation is already installed")

    staging = versions / f".stage-{commit}-{os.getpid()}-{os.urandom(8).hex()}"
    target_identity: tuple[int, int] | None = None
    link_path: Path | None = None
    switched = False
    try:
        staging.mkdir(mode=0o700)
        for relative in _FILES:
            _write_private(staging / relative, files[relative])
        _write_private(staging / _MANIFEST_NAME, _manifest(commit, expected))
        _verify_generation(staging, commit)
        os.rename(staging, destination)
        staging = None
        installed = destination.lstat()
        target_identity = installed.st_dev, installed.st_ino

        link_path = runtime / f".current-{os.getpid()}-{os.urandom(8).hex()}"
        os.symlink(f"versions/{commit}", link_path)
        _safe_replace_link(runtime, previous)
        os.replace(link_path, runtime / "current")
        link_path = None
        switched = True
        return destination
    except BundleError:
        raise
    except OSError:
        raise BundleError("could not publish the verified release generation") from None
    finally:
        if link_path is not None:
            try:
                link_path.unlink()
            except OSError:
                pass
        if staging is not None and os.path.lexists(staging):
            shutil.rmtree(staging, ignore_errors=True)
        if not switched and target_identity is not None:
            try:
                installed = destination.lstat()
                if (installed.st_dev, installed.st_ino) == target_identity:
                    shutil.rmtree(destination, ignore_errors=True)
            except OSError:
                pass


def install_bundle(
    checkout_root: Path,
    fixture_root: Path,
    *,
    trusted_commit: str,
    expected_sha256: Mapping[str, str],
) -> Path:
    """Install exact trusted blobs into a private versioned offline fixture.

    ``checkout_root`` must be a clean synthetic checkout below ``fixture_root``.
    ``fixture_root`` must already exist below the system temporary directory.
    The exact full ``trusted_commit`` and SHA-256 digests for all three files
    must be supplied by the caller. Git is used only for local read operations.
    The return value is the selected version directory. Nothing is activated.
    """
    expected = _expected_hashes(expected_sha256)
    fixture = _check_fixture_root(fixture_root)
    checkout = _check_checkout_root(checkout_root, fixture)
    files = _verify_checkout(checkout, trusted_commit, expected)

    with _writer_lock(fixture):
        runtime, versions = _ensure_runtime(fixture)
        previous = _current_identity(runtime)
        return _publish_generation(
            runtime, versions, trusted_commit, files, expected, previous
        )
