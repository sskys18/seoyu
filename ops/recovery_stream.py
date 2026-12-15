"""Encrypt an already-open binary recovery stream with age."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

_AGE_RECIPIENT = re.compile(r"age1[0-9a-z]+\Z")
_CHUNK_SIZE = 1024 * 1024


class RecoveryStreamError(ValueError):
    """An age encryption operation failed without exposing input details."""


@dataclass(frozen=True)
class EncryptionReceipt:
    """Ciphertext metadata, without source content or key material."""

    sha256: str
    size: int


def _destination(path: str | os.PathLike[str]) -> tuple[Path, str]:
    try:
        raw_path = os.fspath(path)
        if not isinstance(raw_path, str) or not raw_path or "\0" in raw_path:
            raise ValueError
        absolute = Path(os.path.abspath(raw_path))
        if not absolute.name:
            raise ValueError
        parent = absolute.parent.resolve(strict=True)
        if not parent.is_dir():
            raise ValueError
        return parent, absolute.name
    except (OSError, TypeError, ValueError):
        raise RecoveryStreamError("output location is unavailable") from None


def _open_directory(path: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = -1
    try:
        descriptor = os.open(path, flags)
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError
        return descriptor
    except OSError:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
        raise RecoveryStreamError("output location is unavailable") from None


def _existing_at(directory_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        raise RecoveryStreamError("output location is unavailable") from None


def _new_temporary(directory_fd: int) -> tuple[int, str]:
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    for _ in range(10):
        name = f".age-stream-{secrets.token_hex(16)}.tmp"
        try:
            descriptor = os.open(name, flags, 0o600, dir_fd=directory_fd)
        except FileExistsError:
            continue
        except OSError:
            raise RecoveryStreamError("could not create private output") from None
        try:
            os.fchmod(descriptor, 0o600)
        except OSError:
            try:
                os.close(descriptor)
            except OSError:
                pass
            try:
                os.unlink(name, dir_fd=directory_fd)
            except OSError:
                pass
            raise RecoveryStreamError("could not create private output") from None
        return descriptor, name
    raise RecoveryStreamError("could not create private output")


def _same_file(directory_fd: int, name: str, identity: tuple[int, int]) -> bool:
    try:
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == identity


def _unlink_if_same(
    directory_fd: int, name: str | None, identity: tuple[int, int] | None
) -> None:
    if name is None or identity is None or not _same_file(directory_fd, name, identity):
        return
    try:
        os.unlink(name, dir_fd=directory_fd)
    except OSError:
        pass


def _stop_process(process: subprocess.Popen[bytes] | None) -> None:
    if process is None:
        return
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait()
    except OSError:
        pass
    if process.stdin is not None and not process.stdin.closed:
        try:
            process.stdin.close()
        except OSError:
            pass


def _stream_to_age(source: BinaryIO, process: subprocess.Popen[bytes]) -> None:
    pipe = process.stdin
    if pipe is None:
        raise RecoveryStreamError("age encryption failed")
    while True:
        try:
            block = source.read(_CHUNK_SIZE)
        except Exception as error:
            if isinstance(error, (MemoryError, RecursionError)):
                raise
            raise RecoveryStreamError("age encryption failed") from None
        if not isinstance(block, bytes):
            raise RecoveryStreamError("input must be a binary stream")
        if not block:
            break
        view = memoryview(block)
        while view:
            written = pipe.write(view)
            if written is None or written <= 0:
                raise RecoveryStreamError("age encryption failed")
            view = view[written:]
    pipe.close()


def _ciphertext_receipt(descriptor: int) -> EncryptionReceipt:
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode):
        raise RecoveryStreamError("age encryption failed")
    os.lseek(descriptor, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    size = 0
    while block := os.read(descriptor, _CHUNK_SIZE):
        digest.update(block)
        size += len(block)
    if size != info.st_size:
        raise RecoveryStreamError("age encryption failed")
    return EncryptionReceipt(digest.hexdigest(), size)


def encrypt_stream(
    source: BinaryIO,
    destination: str | os.PathLike[str],
    *,
    recipient: str,
    age_binary: str = "age",
) -> EncryptionReceipt:
    """Encrypt a caller-supplied sealed binary stream into a new private file.

    The function does not open or discover source files, collect live state, or
    accept an identity. It streams source bytes to age on stdin, writes only
    ciphertext to a private temporary file, and atomically installs that file
    without replacing an existing destination.
    """
    if not callable(getattr(source, "read", None)):
        raise RecoveryStreamError("input must be an already-open binary stream")
    if not isinstance(recipient, str) or _AGE_RECIPIENT.fullmatch(recipient) is None:
        raise RecoveryStreamError("invalid age recipient")
    if not isinstance(age_binary, str) or not age_binary or "\0" in age_binary:
        raise RecoveryStreamError("age encryption failed")

    parent, output_name = _destination(destination)
    directory_fd = _open_directory(parent)
    output_fd = -1
    temporary_name: str | None = None
    temporary_identity: tuple[int, int] | None = None
    output_identity: tuple[int, int] | None = None
    process: subprocess.Popen[bytes] | None = None
    published = False
    succeeded = False
    try:
        if _existing_at(directory_fd, output_name):
            raise RecoveryStreamError("output already exists")
        output_fd, temporary_name = _new_temporary(directory_fd)
        info = os.fstat(output_fd)
        temporary_identity = (info.st_dev, info.st_ino)
        process = subprocess.Popen(
            [age_binary, "-r", recipient],
            stdin=subprocess.PIPE,
            stdout=output_fd,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        _stream_to_age(source, process)
        if process.wait() != 0:
            raise RecoveryStreamError("age encryption failed")

        os.fsync(output_fd)
        receipt = _ciphertext_receipt(output_fd)
        descriptor = output_fd
        output_fd = -1
        os.close(descriptor)
        try:
            os.link(
                temporary_name,
                output_name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except FileExistsError:
            raise RecoveryStreamError("output already exists") from None
        published = True
        output_identity = temporary_identity
        os.unlink(temporary_name, dir_fd=directory_fd)
        temporary_name = None
        os.fsync(directory_fd)
        succeeded = True
        return receipt
    except RecoveryStreamError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RecoveryStreamError("age encryption failed") from None
    finally:
        _stop_process(process)
        if not succeeded and published:
            _unlink_if_same(directory_fd, output_name, output_identity)
        _unlink_if_same(directory_fd, temporary_name, temporary_identity)
        if output_fd >= 0:
            try:
                os.close(output_fd)
            except OSError:
                pass
        try:
            os.close(directory_fd)
        except OSError:
            pass
