"""Prepare explicitly approved Markdown for a local static site build."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import unicodedata
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:")
_PRIVATE_METADATA_RE = re.compile(
    r"^\s*(?:private|internal|confidential|secret|draft|owner|email|"
    r"author_email|contact|contact_email|visibility|publish(?:ed|ing)?|"
    r"publication_status|do_not_publish)\s*(?::|=)",
    re.IGNORECASE | re.MULTILINE,
)
_HTML_MARKUP_RE = re.compile(r"<(?:/?[A-Za-z][^>]*|![^>]*)>", re.IGNORECASE)
_UNSAFE_SCHEME_RE = re.compile(r"\b(?:javascript|vbscript|data)\s*:", re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*$")
_DIRECTORY_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def approved_paths(paths: Sequence[str]) -> tuple[str, ...]:
    """Validate a non-empty, explicit list of visible relative Markdown paths."""
    if isinstance(paths, (str, bytes)) or not isinstance(paths, (list, tuple)):
        raise TypeError("approved paths must be an explicit list")
    if not paths:
        raise ValueError("at least one approved path is required")

    result: list[str] = []
    for path in paths:
        if not isinstance(path, str):
            raise TypeError("approved paths must be strings")
        pure = PurePosixPath(path)
        if (
            not path
            or path.startswith("/")
            or "\\" in path
            or "\x00" in path
            or _DRIVE_PATH_RE.match(path)
            or pure.is_absolute()
            or pure.as_posix() != path
            or pure.suffix != ".md"
            or any(
                not part or part in {".", ".."} or part.startswith(".")
                for part in path.split("/")
            )
            or any(unicodedata.category(char) in {"Cc", "Cf"} for char in path)
        ):
            raise ValueError("approved paths must be visible relative .md paths")
        result.append(path)

    if len(set(result)) != len(result):
        raise ValueError("approved paths must be unique")
    approved = set(result)
    for path in result:
        parts = path.split("/")
        if any("/".join(parts[:index]) in approved for index in range(1, len(parts))):
            raise ValueError("approved paths must not overlap files and directories")
    return tuple(result)


def _absolute_path(value: str | os.PathLike[str], name: str) -> Path:
    try:
        raw = os.fspath(value)
        if type(raw) is not str or not raw or "\x00" in raw:
            raise ValueError
        path = Path(raw)
        if ".." in path.parts:
            raise ValueError
        if not path.is_absolute():
            path = Path.cwd() / path
        return path
    except (OSError, RuntimeError, TypeError, ValueError):
        raise ValueError(f"{name} path is not safe") from None


def _open_absolute_directory(path: Path) -> int:
    """Open every canonical directory component without following symlinks."""
    descriptor = -1
    try:
        descriptor = os.open(path.anchor, _DIRECTORY_FLAGS)
        for part in path.parts[1:]:
            next_descriptor = os.open(part, _DIRECTORY_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
            if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
                raise OSError("not a directory")
        return descriptor
    except OSError:
        if descriptor >= 0:
            os.close(descriptor)
        raise ValueError("directory path is not safe") from None


def safe_directory(
    value: str | os.PathLike[str], *, allow_leaf_symlink: bool = False
) -> Path:
    """Return a canonical directory after checking its resolved components."""
    path = _absolute_path(value, "directory")
    try:
        info = path.lstat()
        if not allow_leaf_symlink and stat.S_ISLNK(info.st_mode):
            raise ValueError
        if not allow_leaf_symlink and not stat.S_ISDIR(info.st_mode):
            raise ValueError
        canonical = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise ValueError("directory path is not safe") from None
    descriptor = _open_absolute_directory(canonical)
    try:
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise ValueError("directory path is not safe")
    finally:
        os.close(descriptor)
    return canonical


def new_destination(
    value: str | os.PathLike[str],
    *,
    source: Path | None = None,
) -> Path:
    """Validate a fresh output path whose parent already exists."""
    path = _absolute_path(value, "destination")
    if path.name in {"", ".", ".."}:
        raise ValueError("destination must name a new directory")
    parent = safe_directory(path.parent, allow_leaf_symlink=True)
    destination = parent / path.name
    if os.path.lexists(destination):
        raise ValueError("destination must not already exist")
    if source is not None and _paths_overlap(source, destination):
        raise ValueError("source and destination must not overlap")
    return destination


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _open_child_directory(parent_fd: int, name: str) -> int:
    try:
        descriptor = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
    except OSError:
        raise ValueError("source path contains a symlink or non-directory") from None
    if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ValueError("source path contains a symlink or non-directory")
    return descriptor


def _read_approved_file(root_fd: int, relative: str) -> bytes:
    parts = relative.split("/")
    directory_fd = os.dup(root_fd)
    file_fd = -1
    try:
        for part in parts[:-1]:
            next_fd = _open_child_directory(directory_fd, part)
            os.close(directory_fd)
            directory_fd = next_fd

        name = parts[-1]
        try:
            before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except OSError:
            raise ValueError("an approved source file is unavailable") from None
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("approved source files must be regular files")
        try:
            file_fd = os.open(
                name,
                os.O_RDONLY | _NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                dir_fd=directory_fd,
            )
        except OSError:
            raise ValueError("approved source file is not safely readable") from None
        opened = os.fstat(file_fd)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
            before.st_dev,
            before.st_ino,
        ):
            raise ValueError("approved source file changed while opening")

        chunks: list[bytes] = []
        while True:
            chunk = os.read(file_fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(file_fd)
        if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise ValueError("approved source file changed while reading")
        return b"".join(chunks)
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        os.close(directory_fd)


def _strip_frontmatter(text: str) -> str:
    lines = text.splitlines(keepends=True)
    if not lines:
        return text
    delimiter = lines[0].strip()
    if delimiter not in {"---", "+++"}:
        return text
    for index in range(1, len(lines)):
        if lines[index].strip() == delimiter:
            if _PRIVATE_METADATA_RE.search("".join(lines[1:index])):
                raise ValueError(
                    "front matter contains private or publication metadata"
                )
            return "".join(lines[index + 1 :])
    raise ValueError("front matter is incomplete")


def _strip_comments(text: str) -> str:
    output: list[str] = []
    in_comment = False
    fence_char: str | None = None
    fence_length = 0

    for line in text.splitlines(keepends=True):
        line_body = line.removesuffix("\n")
        newline = "\n" if line.endswith("\n") else ""

        if fence_char is not None:
            closing = _FENCE_CLOSE_RE.match(line_body)
            if (
                closing
                and closing.group(1)[0] == fence_char
                and len(closing.group(1)) >= fence_length
            ):
                fence_char = None
            output.append(line_body + newline)
            continue

        opening = _FENCE_OPEN_RE.match(line_body)
        if opening:
            fence = opening.group(1)
            fence_char = fence[0]
            fence_length = len(fence)
            output.append(line_body + newline)
            continue

        visible: list[str] = []
        position = 0
        while position < len(line_body):
            marker = line_body.find("%%", position)
            if in_comment:
                if marker < 0:
                    position = len(line_body)
                    break
                in_comment = False
                position = marker + 2
                continue
            if marker < 0:
                visible.append(line_body[position:])
                position = len(line_body)
                break
            visible.append(line_body[position:marker])
            in_comment = True
            position = marker + 2
        output.append("".join(visible) + newline)

    if in_comment:
        raise ValueError("Markdown contains an incomplete private comment")
    return "".join(output)


def _sanitize_markdown(data: bytes) -> bytes:
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise ValueError("approved Markdown must be valid UTF-8") from None
    if text.startswith("\ufeff"):
        raise ValueError("approved Markdown must not contain a byte-order mark")

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _strip_frontmatter(text)
    text = _strip_comments(text)
    for char in text:
        if unicodedata.category(char) in {"Cc", "Cf"} and char not in "\n\t":
            raise ValueError("approved Markdown contains a forbidden control character")
    if _PRIVATE_METADATA_RE.search(text):
        raise ValueError("approved Markdown contains private metadata")
    if _HTML_MARKUP_RE.search(text):
        raise ValueError("approved Markdown contains raw HTML")
    if _UNSAFE_SCHEME_RE.search(text):
        raise ValueError("approved Markdown contains an unsafe URL scheme")
    return text.encode("utf-8")


def _write_prepared_file(root_fd: int, relative: str, content: bytes) -> None:
    parts = relative.split("/")
    directory_fd = os.dup(root_fd)
    file_fd = -1
    try:
        for part in parts[:-1]:
            try:
                os.mkdir(part, 0o700, dir_fd=directory_fd)
            except FileExistsError:
                pass
            next_fd = _open_child_directory(directory_fd, part)
            os.close(directory_fd)
            directory_fd = next_fd
        file_fd = os.open(
            parts[-1],
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | _NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=directory_fd,
        )
        view = memoryview(content)
        while view:
            written = os.write(file_fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
        os.fsync(file_fd)
    except OSError:
        raise ValueError("prepared content could not be written safely") from None
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        os.close(directory_fd)


def _remove_directory_at(parent_fd: int, name: str, expected: os.stat_result) -> None:
    """Remove only the output directory created by this call, without following links."""
    try:
        root_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        opened = os.fstat(root_fd)
        if (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino):
            os.close(root_fd)
            return

        def clear(directory_fd: int) -> None:
            for child in os.listdir(directory_fd):
                info = os.stat(child, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    child_fd = os.open(child, _DIRECTORY_FLAGS, dir_fd=directory_fd)
                    try:
                        actual = os.fstat(child_fd)
                        if (actual.st_dev, actual.st_ino) == (info.st_dev, info.st_ino):
                            clear(child_fd)
                            os.rmdir(child, dir_fd=directory_fd)
                    finally:
                        os.close(child_fd)
                else:
                    os.unlink(child, dir_fd=directory_fd)

        try:
            clear(root_fd)
        finally:
            os.close(root_fd)
        os.rmdir(name, dir_fd=parent_fd)
    except OSError:
        pass


def prepare_content(
    source: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    paths: Sequence[str],
) -> dict[str, str]:
    """Write only approved, sanitized Markdown into a new local source snapshot.

    All front matter and Obsidian comments are removed. Unsafe body metadata,
    raw HTML, control characters, and active URL schemes are rejected. Returned
    digests are for the exact sanitized bytes consumed by the static publisher.
    """
    approved = approved_paths(paths)
    source_root = safe_directory(source)
    destination_root = new_destination(destination, source=source_root)

    source_fd = _open_absolute_directory(source_root)
    try:
        prepared = {
            relative: _sanitize_markdown(_read_approved_file(source_fd, relative))
            for relative in approved
        }
    finally:
        os.close(source_fd)

    parent_fd = _open_absolute_directory(destination_root.parent)
    created: os.stat_result | None = None
    try:
        try:
            os.mkdir(destination_root.name, 0o700, dir_fd=parent_fd)
        except OSError:
            raise ValueError("destination must be a new writable directory") from None
        created = os.stat(
            destination_root.name, dir_fd=parent_fd, follow_symlinks=False
        )
        root_fd = os.open(destination_root.name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        try:
            if (os.fstat(root_fd).st_dev, os.fstat(root_fd).st_ino) != (
                created.st_dev,
                created.st_ino,
            ):
                raise ValueError("destination changed while opening")
            digests: dict[str, str] = {}
            for relative in approved:
                content = prepared[relative]
                _write_prepared_file(root_fd, relative, content)
                digests[relative] = hashlib.sha256(content).hexdigest()
            os.fsync(root_fd)
            return digests
        finally:
            os.close(root_fd)
    except BaseException:
        if created is not None:
            _remove_directory_at(parent_fd, destination_root.name, created)
        raise
    finally:
        os.close(parent_fd)
