"""Build an inert static site locally from an explicit Markdown allowlist."""

from __future__ import annotations

import argparse
import html
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote

_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
_SITE_ROOT = Path(__file__).resolve().parent
for _root in (_SITE_ROOT, _REPOSITORY_ROOT):
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from prepare import approved_paths, new_destination, prepare_content, safe_directory

from workspace.publishing.project import build_projection

_CSP = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; connect-src 'none'; "
    "img-src 'none'; media-src 'none'; object-src 'none'; script-src 'none'; "
    "style-src 'none'; font-src 'none'; frame-src 'none'"
)


def _home_html(paths: tuple[str, ...]) -> str:
    items: list[str] = []
    for relative in sorted(paths):
        document = PurePosixPath(relative).with_suffix(".html")
        href = quote((PurePosixPath("documents") / document).as_posix(), safe="/")
        label = PurePosixPath(relative).stem.replace("_", " ").replace("-", " ")
        items.append(
            f'<li><a href="{html.escape(href, quote=True)}">'
            f"{html.escape(label, quote=False)}</a></li>"
        )
    return (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>Seoyu</title></head><body>\n"
        "<main><h1>Seoyu</h1>\n"
        "<p>Locally generated static document index.</p>\n"
        "<ul>\n" + "\n".join(items) + "\n</ul></main>\n</body></html>\n"
    )


def _replace_homepage(static_root: Path, document: str) -> None:
    directory = safe_directory(static_root)
    directory_fd = -1
    file_fd = -1
    try:
        directory_fd = os.open(
            directory,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
        before = os.stat("index.html", dir_fd=directory_fd, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("static homepage is not a regular file")
        file_fd = os.open(
            "index.html",
            os.O_WRONLY
            | os.O_TRUNC
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
            dir_fd=directory_fd,
        )
        opened = os.fstat(file_fd)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError("static homepage changed while opening")
        view = memoryview(document.encode("utf-8"))
        while view:
            written = os.write(file_fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
        os.fsync(file_fd)
    except OSError:
        raise ValueError("static homepage could not be written safely") from None
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        if directory_fd >= 0:
            os.close(directory_fd)


def build_site(
    source: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    paths: list[str] | tuple[str, ...],
) -> Path:
    """Build a fresh static directory locally; this function never deploys it."""
    selected = approved_paths(paths)
    source_root = safe_directory(source)
    output_root = new_destination(destination, source=source_root)
    scratch = Path(
        tempfile.mkdtemp(prefix=".seoyu-site-build-", dir=output_root.parent)
    )
    try:
        prepared_root = scratch / "prepared"
        digests = prepare_content(source_root, prepared_root, selected)
        static_root = scratch / "static"
        build_projection(prepared_root, static_root, digests)
        _replace_homepage(static_root, _home_html(selected))
        if os.path.lexists(output_root):
            raise ValueError("destination must not already exist")
        os.rename(static_root, output_root)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return output_root


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, metavar="DIR")
    parser.add_argument("--output", type=Path, required=True, metavar="DIR")
    parser.add_argument(
        "--approved",
        action="append",
        required=True,
        metavar="RELATIVE.md",
        help="explicit source Markdown path; repeat for each approved file",
    )
    arguments = parser.parse_args(argv)
    try:
        build_site(arguments.source, arguments.output, arguments.approved)
    except (OSError, TypeError, ValueError):
        print("static site build failed; no deployment was attempted", file=sys.stderr)
        return 1
    print("static site built locally; no deployment was attempted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
