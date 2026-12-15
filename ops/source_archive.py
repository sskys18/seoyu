"""Verify a local Git source archive against a trusted clean commit."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
from dataclasses import asdict, dataclass
from typing import BinaryIO

ARCHIVE_ROOT = b"seoyu"
PREFIX = ARCHIVE_ROOT + b"/"
PRIVATE_EVIDENCE_ROOTS = frozenset({b".gjc", b"evidence"})
_COMMIT_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_DIRECTORY_MODE = 0o775
_CHUNK_SIZE = 1024 * 1024


class SourceArchiveError(ValueError):
    """The source archive or its trusted Git checkout is unsafe or inconsistent."""


@dataclass(frozen=True)
class SourceArchiveVerification:
    source_commit: str
    file_count: int
    directory_count: int


def _git(repository: str | os.PathLike[str], *args: str, error: str) -> bytes:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                os.fspath(repository),
                "-c",
                "core.fsmonitor=false",
                *args,
            ],
            check=False,
            env=env,
            capture_output=True,
        )
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        raise SourceArchiveError(error) from None
    if result.returncode != 0:
        raise SourceArchiveError(error)
    return result.stdout


def _commit_for_verification(
    repository: str | os.PathLike[str], expected_commit: str
) -> str:
    if (
        not isinstance(expected_commit, str)
        or _COMMIT_RE.fullmatch(expected_commit) is None
    ):
        raise SourceArchiveError("invalid expected commit ID")

    try:
        resolved = (
            _git(
                repository,
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{expected_commit}^{{commit}}",
                error="expected commit is unavailable",
            )
            .decode("ascii", "strict")
            .strip()
        )
    except UnicodeDecodeError:
        raise SourceArchiveError("expected commit is unavailable") from None
    if resolved != expected_commit:
        raise SourceArchiveError("expected commit ID is not canonical")

    try:
        head = (
            _git(
                repository,
                "rev-parse",
                "--verify",
                "HEAD^{commit}",
                error="repository HEAD is unavailable",
            )
            .decode("ascii", "strict")
            .strip()
        )
    except UnicodeDecodeError:
        raise SourceArchiveError("repository HEAD is unavailable") from None
    if head != expected_commit:
        raise SourceArchiveError("repository HEAD does not match expected commit")

    status = _git(
        repository,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--ignore-submodules=none",
        error="repository status is unavailable",
    )
    if status:
        raise SourceArchiveError("repository is not clean")
    return expected_commit


def _safe_git_path(path: bytes) -> None:
    if (
        not path
        or b"\\" in path
        or any(part in (b"", b".", b"..") for part in path.split(b"/"))
    ):
        raise SourceArchiveError("unsafe source tree path")


def _source_tree(
    repository: str | os.PathLike[str], commit: str
) -> tuple[dict[bytes, tuple[int, bytes]], set[bytes]]:
    raw = _git(
        repository,
        "ls-tree",
        "-r",
        "-z",
        "--full-tree",
        commit,
        error="source commit tree is unavailable",
    )
    files: dict[bytes, tuple[int, bytes]] = {}
    directories: set[bytes] = set()
    for record in raw.split(b"\0"):
        if not record:
            continue
        try:
            metadata, path = record.split(b"\t", 1)
            mode_text, object_type, object_id = metadata.split(b" ")
            mode = int(mode_text, 8)
            object_id_text = object_id.decode("ascii")
        except (ValueError, UnicodeDecodeError):
            raise SourceArchiveError("malformed source commit tree") from None

        _safe_git_path(path)
        if path.split(b"/", 1)[0] in PRIVATE_EVIDENCE_ROOTS:
            raise SourceArchiveError("private evidence is present in source tree")
        if (
            object_type != b"blob"
            or mode not in (0o100644, 0o100755)
            or len(object_id_text) != len(commit)
            or re.fullmatch(r"[0-9a-f]+", object_id_text) is None
        ):
            raise SourceArchiveError("source tree contains a link or unsupported entry")
        if path in files:
            raise SourceArchiveError("duplicate source tree path")
        files[path] = (mode, object_id)
        parts = path.split(b"/")
        for index in range(1, len(parts)):
            directories.add(b"/".join(parts[:index]))
    return files, directories


def _open_archive(path: str | os.PathLike[str]) -> BinaryIO:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow == 0:
        raise SourceArchiveError("no-follow archive access is unavailable")
    flags = os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except (OSError, TypeError, ValueError):
        raise SourceArchiveError("unsafe source archive file") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SourceArchiveError("unsafe source archive file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _member_name(member: tarfile.TarInfo) -> bytes:
    try:
        name = member.name.encode("utf-8", "surrogateescape")
    except (AttributeError, UnicodeEncodeError):
        raise SourceArchiveError("unsafe source archive path") from None
    if (
        not name
        or name.startswith(b"/")
        or b"\\" in name
        or any(part in (b"", b".", b"..") for part in name.split(b"/"))
    ):
        raise SourceArchiveError("unsafe source archive path")
    return name


def _expected_members(
    files: dict[bytes, tuple[int, bytes]], directories: set[bytes]
) -> dict[bytes, tuple[str, int, bytes | None]]:
    expected: dict[bytes, tuple[str, int, bytes | None]] = {
        ARCHIVE_ROOT: ("directory", _DIRECTORY_MODE, None)
    }
    for path in directories:
        expected[PREFIX + path] = ("directory", _DIRECTORY_MODE, None)
    for path, (mode, object_id) in files.items():
        expected[PREFIX + path] = (
            "file",
            0o775 if mode == 0o100755 else 0o664,
            object_id,
        )
    return expected


def _verify_blob(
    archive: tarfile.TarFile, member: tarfile.TarInfo, object_id: bytes
) -> None:
    algorithm = "sha1" if len(object_id) == 40 else "sha256"
    digest = hashlib.new(algorithm)
    digest.update(b"blob " + str(member.size).encode("ascii") + b"\0")
    content = archive.extractfile(member)
    if content is None:
        raise SourceArchiveError("source archive content is unreadable")
    try:
        while True:
            chunk = content.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    except (OSError, EOFError, tarfile.TarError):
        raise SourceArchiveError("source archive content is unreadable") from None
    finally:
        content.close()
    if digest.hexdigest().encode("ascii") != object_id:
        raise SourceArchiveError("source archive content does not match Git blob")


def _verify_tar_terminator(
    stream: BinaryIO, members: list[tarfile.TarInfo], archive_size: int
) -> None:
    end = max(
        (member.offset_data + ((member.size + 511) // 512) * 512 for member in members),
        default=0,
    )
    trailing_size = archive_size - end
    if trailing_size < 1024 or trailing_size > 10240 or trailing_size % 512:
        raise SourceArchiveError("malformed source archive terminator")
    stream.seek(end)
    remaining = trailing_size
    while remaining:
        chunk = stream.read(min(_CHUNK_SIZE, remaining))
        if not chunk or any(chunk):
            raise SourceArchiveError("unexpected data after source archive members")
        remaining -= len(chunk)


def _verify_archive_file(
    path: str | os.PathLike[str],
    commit: str,
    files: dict[bytes, tuple[int, bytes]],
    directories: set[bytes],
) -> tuple[int, int]:
    expected = _expected_members(files, directories)
    with _open_archive(path) as stream:
        archive_size = os.fstat(stream.fileno()).st_size
        try:
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                members: list[tarfile.TarInfo] = []
                seen: set[bytes] = set()
                for member in archive:
                    name = _member_name(member)
                    if name in seen:
                        raise SourceArchiveError("duplicate source archive member")
                    seen.add(name)
                    if member.pax_headers.get("comment") != commit:
                        raise SourceArchiveError("source archive commit ID mismatch")
                    if name != ARCHIVE_ROOT and not name.startswith(PREFIX):
                        raise SourceArchiveError("source archive prefix mismatch")
                    if name != ARCHIVE_ROOT:
                        relative = name[len(PREFIX) :]
                        if relative.split(b"/", 1)[0] in PRIVATE_EVIDENCE_ROOTS:
                            raise SourceArchiveError(
                                "private evidence is present in source archive"
                            )
                    expected_entry = expected.get(name)
                    if expected_entry is None:
                        raise SourceArchiveError("source archive member set mismatch")
                    kind, expected_mode, _object_id = expected_entry
                    if kind == "directory":
                        if (
                            member.type != tarfile.DIRTYPE
                            or member.mode != expected_mode
                            or member.size != 0
                        ):
                            raise SourceArchiveError(
                                "source archive directory mode or type mismatch"
                            )
                    elif (
                        member.type != tarfile.REGTYPE
                        or member.mode != expected_mode
                        or member.linkname
                    ):
                        raise SourceArchiveError(
                            "source archive contains a link or mode mismatch"
                        )
                    members.append(member)

                if seen != set(expected):
                    raise SourceArchiveError("source archive member set mismatch")
                for member in members:
                    name = _member_name(member)
                    entry = expected[name]
                    if entry[0] == "file":
                        object_id = entry[2]
                        if object_id is None:
                            raise SourceArchiveError("malformed expected source tree")
                        _verify_blob(archive, member, object_id)
                _verify_tar_terminator(stream, members, archive_size)
        except SourceArchiveError:
            raise
        except (OSError, EOFError, tarfile.TarError, ValueError):
            raise SourceArchiveError("malformed source archive") from None
    return len(files), len(directories) + 1


def verify_source_archive(
    archive: str | os.PathLike[str],
    repository: str | os.PathLike[str],
    expected_commit: str,
) -> SourceArchiveVerification:
    """Verify source.tar against the exact tree of an independently pinned commit.

    The repository must be checked out at ``expected_commit`` with no tracked or
    untracked changes. The archive is inspected without extracting its contents.
    """
    commit = _commit_for_verification(repository, expected_commit)
    files, directories = _source_tree(repository, commit)
    file_count, directory_count = _verify_archive_file(
        archive, commit, files, directories
    )
    return SourceArchiveVerification(commit, file_count, directory_count)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--source-commit", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        result = verify_source_archive(
            arguments.archive, arguments.repository, arguments.source_commit
        )
    except SourceArchiveError as error:
        print(f"source archive verification failed: {error}", file=sys.stderr)
        return 2
    print(json.dumps(asdict(result), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
