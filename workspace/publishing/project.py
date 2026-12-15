"""Build an inert local HTML projection from explicitly approved Markdown."""

from __future__ import annotations

import hashlib
import html
import os
import re
import shutil
import stat
import tempfile
import unicodedata
from pathlib import Path, PurePosixPath
from urllib.parse import quote

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:")
_HTML_MARKUP_RE = re.compile(r"<(?:/?[A-Za-z][^>]*|![^>]*)>", re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*$")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_LIST_ITEM_RE = re.compile(r"^ {0,3}(?:([-+*])|(\d+)[.)])\s+(.+)$")
_UNSAFE_SCHEME_RE = re.compile(r"\b(?:javascript|vbscript|data)\s*:", re.IGNORECASE)
_CSP = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; connect-src 'none'; "
    "img-src 'none'; media-src 'none'; object-src 'none'; script-src 'none'; "
    "style-src 'none'; font-src 'none'; frame-src 'none'"
)
_PRIVATE_METADATA_RE = re.compile(
    r"^\s*(?:private|internal|confidential|secret|draft|owner|email|"
    r"author_email|contact|contact_email|visibility|publish(?:ed|ing)?|"
    r"publication_status|do_not_publish)\s*:",
    re.IGNORECASE | re.MULTILINE,
)


def _approved_paths(approved: dict[str, str]) -> dict[str, str]:
    if not isinstance(approved, dict):
        raise TypeError("approved must be a path-to-sha256 dictionary")

    result: dict[str, str] = {}
    for path, digest in approved.items():
        if not isinstance(path, str) or not isinstance(digest, str):
            raise TypeError("approved paths and digests must be strings")
        parts = path.split("/")
        if (
            not path
            or path.startswith("/")
            or "\\" in path
            or "\x00" in path
            or _DRIVE_PATH_RE.match(path)
            or any(
                not part or part in (".", "..") or part.startswith(".")
                for part in parts
            )
            or PurePosixPath(path).as_posix() != path
            or PurePosixPath(path).suffix != ".md"
        ):
            raise ValueError("approved paths must be visible relative .md paths")
        if not _SHA256_RE.fullmatch(digest):
            raise ValueError("approved digests must be lowercase sha256 hex")
        result[path] = digest
    return result


def _read_file_at(directory_fd: int, name: str, expected: os.stat_result) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        file_fd = os.open(name, flags, dir_fd=directory_fd)
    except OSError:
        raise ValueError("source file changed or is not safely readable") from None

    try:
        actual = os.fstat(file_fd)
        if not stat.S_ISREG(actual.st_mode) or (actual.st_dev, actual.st_ino) != (
            expected.st_dev,
            expected.st_ino,
        ):
            raise ValueError("source file changed or is not a regular file")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(file_fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(file_fd)


def _decode_markdown(data: bytes, expected_digest: str) -> str:
    if hashlib.sha256(data).hexdigest() != expected_digest:
        raise ValueError("source digest drifted from the approved sha256")
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise ValueError("approved Markdown must be valid UTF-8") from None
    if text.startswith("\ufeff"):
        raise ValueError("approved Markdown must not contain a byte-order mark")

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for char in text:
        if unicodedata.category(char) in {"Cc", "Cf"} and char not in "\n\t":
            raise ValueError("approved Markdown contains a forbidden control character")

    first_line = text.split("\n", 1)[0].strip()
    if first_line in {"---", "+++"}:
        raise ValueError("front matter and private metadata are not publishable")
    if _PRIVATE_METADATA_RE.search(text):
        raise ValueError("private or publication metadata is not publishable")
    if _HTML_MARKUP_RE.search(text):
        raise ValueError("raw HTML is not publishable")
    if _UNSAFE_SCHEME_RE.search(text):
        raise ValueError("active or network-capable URL schemes are not publishable")
    return text


def _collect_markdown(
    directory_fd: int,
    prefix: tuple[str, ...],
    approved: dict[str, str],
    content: dict[str, str],
) -> None:
    directory_flags = (
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        entries = os.scandir(directory_fd)
    except OSError:
        raise ValueError("source directory is not safely readable") from None

    with entries:
        for entry in entries:
            name = entry.name
            if name.startswith(".") or "\x00" in name or "/" in name or "\\" in name:
                raise ValueError("source contains a hidden or unsafe path")
            try:
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError:
                raise ValueError(
                    "source changed while it was being inspected"
                ) from None

            if stat.S_ISLNK(info.st_mode):
                raise ValueError("source symlinks are not allowed")
            if stat.S_ISDIR(info.st_mode):
                try:
                    child_fd = os.open(name, directory_flags, dir_fd=directory_fd)
                except OSError:
                    raise ValueError(
                        "source directory changed or is not safely readable"
                    ) from None
                try:
                    child_info = os.fstat(child_fd)
                    if (child_info.st_dev, child_info.st_ino) != (
                        info.st_dev,
                        info.st_ino,
                    ):
                        raise ValueError(
                            "source directory changed while it was being inspected"
                        )
                    _collect_markdown(child_fd, (*prefix, name), approved, content)
                finally:
                    os.close(child_fd)
                continue

            if not stat.S_ISREG(info.st_mode):
                raise ValueError("source contains a non-regular file")
            relative = PurePosixPath(*prefix, name).as_posix()
            expected_digest = approved.get(relative)
            if expected_digest is None:
                raise ValueError("source contains an unapproved file")
            raw = _read_file_at(directory_fd, name, info)
            content[relative] = _decode_markdown(raw, expected_digest)


def _html_page(path: str, markdown: str) -> str:
    escaped_path = html.escape(path, quote=True)
    rendered_markdown = _render_markdown(markdown)
    return (
        "<!doctype html>\n"
        f"{_html_head(path)}<body>\n"
        f'<nav><a href="{"../" * len(PurePosixPath(path).parts)}index.html">Index</a></nav>\n'
        f"<h1>{escaped_path}</h1>\n"
        f"<main>{rendered_markdown}</main>\n"
        "</body></html>\n"
    )


def _render_markdown(markdown: str) -> str:
    output: list[str] = []
    paragraph: list[str] = []
    list_tag: str | None = None
    fence_char: str | None = None
    fence_length = 0
    code_lines: list[str] = []

    def flush_paragraph() -> None:
        if paragraph:
            text = " ".join(line.strip() for line in paragraph)
            output.append(f"<p>{html.escape(text, quote=False)}</p>")
            paragraph.clear()

    def close_list() -> None:
        nonlocal list_tag
        if list_tag is not None:
            output.append(f"</{list_tag}>")
            list_tag = None

    lines = markdown.splitlines()
    for line in lines:
        if fence_char is not None:
            closing = _FENCE_CLOSE_RE.match(line)
            if (
                closing
                and closing.group(1)[0] == fence_char
                and len(closing.group(1)) >= fence_length
            ):
                output.append(
                    f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>"
                )
                fence_char = None
                code_lines.clear()
            else:
                code_lines.append(line)
            continue

        opening = _FENCE_OPEN_RE.match(line)
        if opening:
            flush_paragraph()
            close_list()
            fence = opening.group(1)
            fence_char = fence[0]
            fence_length = len(fence)
            continue

        if not line.strip():
            flush_paragraph()
            close_list()
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            flush_paragraph()
            close_list()
            level = len(heading.group(1))
            output.append(
                f"<h{level}>{html.escape(heading.group(2), quote=False)}</h{level}>"
            )
            continue

        item = _LIST_ITEM_RE.match(line)
        if item:
            flush_paragraph()
            tag = "ol" if item.group(2) else "ul"
            if list_tag != tag:
                close_list()
                output.append(f"<{tag}>")
                list_tag = tag
            output.append(f"<li>{html.escape(item.group(3), quote=False)}</li>")
            continue

        close_list()
        paragraph.append(line)

    if fence_char is not None:
        output.append(
            f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>"
        )
    flush_paragraph()
    close_list()
    return "\n".join(output)


def _html_head(title: str) -> str:
    return (
        '<html lang="en"><head><meta charset="utf-8">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">\n'
        f"<title>{html.escape(title, quote=True)}</title></head>"
    )


def _write_file(path: Path, text: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    file_fd = os.open(path, flags, 0o600)
    try:
        data = text.encode("utf-8")
        view = memoryview(data)
        while view:
            written = os.write(file_fd, view)
            if written <= 0:
                raise OSError("failed to write projection file")
            view = view[written:]
        os.fsync(file_fd)
    finally:
        os.close(file_fd)


def build_projection(source: Path, destination: Path, approved: dict[str, str]) -> None:
    """Atomically publish a new local HTML directory from pinned Markdown blobs.

    The source tree must contain exactly the approved files. Headings, lists,
    paragraphs, and code fences are rendered with escaped text; raw HTML and
    active URL schemes are rejected. Generated pages have no network or script
    capabilities. The destination must not already exist.
    """
    expected = _approved_paths(approved)
    source_path = Path(source)
    destination_path = Path(destination)
    if destination_path.name in {"", ".", ".."}:
        raise ValueError("destination must name a new directory")

    try:
        source_info = source_path.lstat()
        if stat.S_ISLNK(source_info.st_mode) or not stat.S_ISDIR(source_info.st_mode):
            raise ValueError("source must be a real directory")
        source_real = source_path.resolve(strict=True)
        parent_real = destination_path.parent.resolve(strict=True)
        if not parent_real.is_dir():
            raise ValueError("destination parent must be an existing directory")
    except OSError:
        raise ValueError(
            "source and destination parent must be accessible directories"
        ) from None

    output_path = parent_real / destination_path.name
    if os.path.lexists(output_path):
        raise ValueError("destination already exists")
    if (
        output_path == source_real
        or output_path in source_real.parents
        or source_real in output_path.parents
    ):
        raise ValueError("source and destination must not overlap")

    source_flags = (
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        source_fd = os.open(source_real, source_flags)
    except OSError:
        raise ValueError("source must be a safely readable directory") from None
    opened_source = os.fstat(source_fd)
    if (opened_source.st_dev, opened_source.st_ino) != (
        source_info.st_dev,
        source_info.st_ino,
    ):
        os.close(source_fd)
        raise ValueError("source changed while it was being opened")

    content: dict[str, str] = {}
    try:
        _collect_markdown(source_fd, (), expected, content)
    finally:
        os.close(source_fd)
    if content.keys() != expected.keys():
        raise ValueError("an approved source file is missing")

    staging = Path(
        tempfile.mkdtemp(prefix=f".{destination_path.name}.tmp-", dir=parent_real)
    )
    try:
        documents = staging / "documents"
        if content:
            documents.mkdir(mode=0o700)
        index_items: list[str] = []
        for relative in sorted(content):
            relative_path = PurePosixPath(relative)
            html_relative = relative_path.with_suffix(".html")
            page_path = documents.joinpath(*html_relative.parts)
            page_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            page_text = _html_page(relative, content[relative])
            _write_file(page_path, page_text)
            href = quote(
                (PurePosixPath("documents") / html_relative).as_posix(), safe="/"
            )
            index_items.append(
                f'<li><a href="{html.escape(href, quote=True)}">'
                f"{html.escape(relative, quote=True)}</a></li>"
            )

        index = (
            "<!doctype html>\n"
            f"{_html_head('Approved Markdown projection')}<body>\n"
            "<h1>Approved Markdown projection</h1>\n<ul>\n"
            + "\n".join(index_items)
            + "\n</ul>\n</body></html>\n"
        )
        _write_file(staging / "index.html", index)
        if os.path.lexists(output_path):
            raise ValueError("destination already exists")
        os.rename(staging, output_path)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
