"""Render a verified private host projection into a fresh generation."""

from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ops.profile_check import HOST_KINDS, private_file, project

ROOT = Path(__file__).resolve().parents[1]
_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
_GENERATION_FILE = "manifest.json"
_LOCK_FILE = ".render.lock"


@dataclass(frozen=True)
class _Snapshot:
    release: str
    projection: dict
    source_digests: tuple[str, str, str]


def _git(*args: str) -> bytes:
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        {
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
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
            cwd=ROOT,
            env=env,
            capture_output=True,
            check=False,
        )
    except OSError:
        raise ValueError("could not verify clean release HEAD") from None
    if result.returncode:
        raise ValueError("could not verify clean release HEAD")
    return result.stdout


def _clean_head() -> str:
    if _git("status", "--porcelain=v1", "--untracked-files=all"):
        raise ValueError("release checkout is not clean")
    try:
        release = _git("rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    except UnicodeDecodeError:
        raise ValueError("could not verify clean release HEAD") from None
    if not _COMMIT.fullmatch(release):
        raise ValueError("could not verify clean release HEAD")
    return release


def _source_digests(root: Path, host: str) -> tuple[str, str, str]:
    names = ("profile.json", f"targets/{host}.json", "inventory/rows.csv")
    return tuple(hashlib.sha256(private_file(root, name)).hexdigest() for name in names)


def _snapshot(root: Path, host: str) -> _Snapshot:
    release_before = _clean_head()
    first_projection = project(root, host, release_before)
    digests_before = _source_digests(root, host)
    projection = project(root, host, release_before)
    digests_after = _source_digests(root, host)
    release_after = _clean_head()
    if (
        release_before != release_after
        or first_projection != projection
        or digests_before != digests_after
        or projection["profileDigest"] != digests_before[0]
        or projection["targetDigest"] != digests_before[1]
    ):
        raise ValueError("profile changed during rendering")
    return _Snapshot(release_before, projection, digests_before)


def _same_snapshot(first: _Snapshot, second: _Snapshot) -> bool:
    return (
        first.release == second.release
        and first.projection == second.projection
        and first.source_digests == second.source_digests
    )


def _private_directory(path: Path, *, create: bool = False) -> os.stat_result:
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    try:
        info = path.lstat()
    except OSError:
        raise ValueError("unsafe private generations directory") from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or info.st_mode & 0o700 != 0o700
        or info.st_mode & 0o7000
    ):
        raise ValueError("unsafe private generations directory")
    return info


def _same_inode(first: os.stat_result, second: os.stat_result) -> bool:
    return first.st_dev == second.st_dev and first.st_ino == second.st_ino


def _private_lock_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and info.st_nlink == 1
        and info.st_mode & 0o600 == 0o600
        and not info.st_mode & 0o177
        and not info.st_mode & 0o7000
    )


@contextmanager
def _writer_lock(generations: Path) -> Iterator[None]:
    path = generations / _LOCK_FILE
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        raise ValueError("could not open private render lock") from None
    try:
        opened = os.fstat(fd)
        try:
            named = path.lstat()
        except OSError:
            raise ValueError("unsafe private render lock") from None
        if not _private_lock_file(opened) or not _same_inode(opened, named):
            raise ValueError("unsafe private render lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("concurrent render in progress") from None
        except OSError:
            raise ValueError("could not acquire private render lock") from None
        try:
            named = path.lstat()
        except OSError:
            raise ValueError("unsafe private render lock") from None
        if not _same_inode(opened, named):
            raise ValueError("unsafe private render lock")
        yield
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("incomplete render write")
        view = view[written:]


def _unlink_if_same(path: Path, identity: os.stat_result | None) -> None:
    if identity is None:
        return
    try:
        current = path.lstat()
    except OSError:
        return
    if _same_inode(identity, current) and stat.S_ISREG(current.st_mode):
        try:
            path.unlink()
        except OSError:
            pass


def _write_manifest(directory: Path, data: bytes) -> os.stat_result:
    path = directory / _GENERATION_FILE
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        raise ValueError("could not create generation manifest") from None
    identity: os.stat_result | None = None
    open_fd = True
    try:
        identity = os.fstat(fd)
        if not _private_lock_file(identity):
            raise ValueError("unsafe generation manifest")
        _write_all(fd, data)
        os.fsync(fd)
        try:
            named = path.lstat()
        except OSError:
            raise ValueError("unsafe generation manifest") from None
        if not _same_inode(identity, named):
            raise ValueError("generation changed during rendering")
        return identity
    except BaseException:
        open_fd = False
        try:
            os.close(fd)
        except OSError:
            pass
        _unlink_if_same(path, identity)
        raise
    finally:
        if open_fd:
            os.close(fd)


def _discard_generation(
    path: Path,
    identity: os.stat_result,
    manifest_identity: os.stat_result | None,
) -> None:
    try:
        current = path.lstat()
    except OSError:
        return
    if not stat.S_ISDIR(current.st_mode) or not _same_inode(identity, current):
        return
    _unlink_if_same(path / _GENERATION_FILE, manifest_identity)
    try:
        manifest = (path / _GENERATION_FILE).lstat()
    except FileNotFoundError:
        manifest = None
    except OSError:
        return
    if manifest is not None:
        return
    try:
        path.rmdir()
    except OSError:
        pass


def _manifest_bytes(projection: dict) -> bytes:
    return (
        json.dumps(
            projection, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        + "\n"
    ).encode("utf-8")


def render(profile_root: Path, host: str) -> Path:
    """Write the validated selected-host projection to a fresh private generation."""
    if host not in HOST_KINDS:
        raise ValueError("unknown host")
    root = Path(profile_root)
    initial = _snapshot(root, host)
    generations = root / "generations"
    generations_identity = _private_directory(generations, create=True)

    with _writer_lock(generations):
        if not _same_inode(generations_identity, _private_directory(generations)):
            raise ValueError("generations directory changed during rendering")
        current = _snapshot(root, host)
        if not _same_snapshot(initial, current):
            raise ValueError("profile changed before rendering")

        try:
            generation = Path(tempfile.mkdtemp(prefix=f"gen-{host}-", dir=generations))
        except OSError:
            raise ValueError("could not create a fresh private generation") from None
        generation_identity = generation.lstat()
        manifest_identity: os.stat_result | None = None
        try:
            _private_directory(generation)
            payload = _manifest_bytes(current.projection)
            manifest_identity = _write_manifest(generation, payload)
            try:
                final = _snapshot(root, host)
            except (
                OSError,
                ValueError,
                csv.Error,
                subprocess.CalledProcessError,
            ):
                raise ValueError("profile changed during rendering") from None
            if not _same_snapshot(current, final):
                raise ValueError("profile changed during rendering")
            if not _same_inode(
                generations_identity, _private_directory(generations)
            ) or not _same_inode(generation_identity, _private_directory(generation)):
                raise ValueError("generation changed during rendering")
            try:
                written = private_file(generation, _GENERATION_FILE)
            except (OSError, ValueError):
                raise ValueError("generation changed during rendering") from None
            if written != payload or not _same_inode(
                manifest_identity,
                (generation / _GENERATION_FILE).lstat(),
            ):
                raise ValueError("generation changed during rendering")
            return generation
        except BaseException:
            _discard_generation(generation, generation_identity, manifest_identity)
            raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-root", type=Path, required=True)
    parser.add_argument("--host", choices=sorted(HOST_KINDS), required=True)
    args = parser.parse_args()
    try:
        generation = render(args.profile_root, args.host)
    except (
        ValueError,
        OSError,
        csv.Error,
        subprocess.CalledProcessError,
    ):
        parser.error("private profile rendering failed; no generation was activated")
    print(generation)


if __name__ == "__main__":
    main()
