"""Check that system documentation covers every explicit source path."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import stat
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
COVER_RE = re.compile(r"^\s*Covers:\s*(.*?)\s*$")
SOURCE_SUFFIXES = frozenset(
    {
        ".bash",
        ".bat",
        ".c",
        ".cc",
        ".cfg",
        ".cjs",
        ".clj",
        ".cljs",
        ".cljc",
        ".cmd",
        ".conf",
        ".cs",
        ".cpp",
        ".cxx",
        ".css",
        ".cts",
        ".dart",
        ".ejs",
        ".erb",
        ".ex",
        ".exs",
        ".fish",
        ".go",
        ".graphql",
        ".gql",
        ".gradle",
        ".h",
        ".handlebars",
        ".hbs",
        ".hcl",
        ".hpp",
        ".htm",
        ".html",
        ".ini",
        ".java",
        ".j2",
        ".js",
        ".json",
        ".jsonc",
        ".jinja",
        ".jinja2",
        ".jsx",
        ".kt",
        ".kts",
        ".less",
        ".liquid",
        ".lua",
        ".m",
        ".md",
        ".mdx",
        ".mm",
        ".mustache",
        ".mts",
        ".mjs",
        ".php",
        ".pl",
        ".plist",
        ".pm",
        ".ps1",
        ".psm1",
        ".properties",
        ".proto",
        ".py",
        ".pyi",
        ".pyx",
        ".r",
        ".rb",
        ".rs",
        ".sass",
        ".scss",
        ".scala",
        ".sh",
        ".socket",
        ".sql",
        ".svg",
        ".swift",
        ".svelte",
        ".tcl",
        ".target",
        ".template",
        ".timer",
        ".toml",
        ".tpl",
        ".ts",
        ".tsx",
        ".txt",
        ".vue",
        ".xml",
        ".yaml",
        ".yml",
        ".zsh",
        ".erl",
        ".f",
        ".f90",
        ".gotmpl",
        ".tf",
        ".tmpl",
        ".service",
        ".path",
        ".hrl",
    }
)
SOURCE_NAMES = frozenset(
    {
        "Brewfile",
        "Containerfile",
        "Dockerfile",
        "Gemfile",
        "GNUmakefile",
        "Justfile",
        "Makefile",
        "Procfile",
        "Rakefile",
        "Vagrantfile",
    }
)
IGNORED_DIRS = frozenset(
    {
        ".cache",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
        "node_modules",
    }
)


class CatalogError(ValueError):
    """The catalog or one of its filesystem inputs is invalid."""


@dataclass(frozen=True)
class CatalogReport:
    source_paths: int
    documents: int
    patterns: int


def _relative_path(value: str | Path, kind: str) -> str:
    raw = str(value)
    if (
        not raw
        or "\\" in raw
        or any(ord(char) < 32 or ord(char) == 127 for char in raw)
    ):
        raise CatalogError(f"invalid {kind} path")
    path = PurePosixPath(raw)
    if path.is_absolute() or any(part in ("", ".", "..") for part in raw.split("/")):
        raise CatalogError(
            f"{kind} path must be normalized and repository-relative: {raw}"
        )
    return path.as_posix()


def _ensure_no_symlink_path(root: Path, relative: str, kind: str) -> Path:
    current = root
    for part in PurePosixPath(relative).parts:
        current = current / part
        try:
            info = current.lstat()
        except OSError as exc:
            raise CatalogError(f"missing {kind} path: {relative}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise CatalogError(f"symlink is not allowed in {kind} path: {relative}")
    return current


def _source_roots(root: Path, source_roots: Sequence[str | Path]) -> list[str]:
    if not source_roots:
        raise CatalogError("at least one explicit source root is required")
    roots = [_relative_path(item, "source root") for item in source_roots]
    if len(set(roots)) != len(roots):
        raise CatalogError("duplicate source root")
    for index, left in enumerate(roots):
        for right in roots[index + 1 :]:
            if left.startswith(right + "/") or right.startswith(left + "/"):
                raise CatalogError("overlapping source roots")
    for relative in roots:
        if any(char in relative for char in "*?[]"):
            raise CatalogError(f"source root must be an explicit directory: {relative}")
        path = _ensure_no_symlink_path(root, relative, "source root")
        if not path.is_dir():
            raise CatalogError(f"source root is not a directory: {relative}")
    return sorted(roots)


def _is_source_path(relative: str) -> bool:
    path = PurePosixPath(relative)
    return path.name in SOURCE_NAMES or path.suffix.lower() in SOURCE_SUFFIXES


def _walk(root: Path, relative: str, *, markdown_only: bool = False) -> list[str]:
    """Walk without following symlinks and return matching repository paths."""
    kind = "documentation" if markdown_only else "source"
    start = _ensure_no_symlink_path(root, relative, kind)
    found: list[str] = []

    def visit(directory: Path, prefix: str) -> None:
        try:
            with os.scandir(directory) as scanner:
                entries = sorted(scanner, key=lambda entry: entry.name)
        except OSError as exc:
            raise CatalogError(f"cannot read catalog directory: {prefix}") from exc
        for entry in entries:
            path = Path(entry.path)
            item = f"{prefix}/{entry.name}" if prefix else entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise CatalogError(f"cannot inspect catalog path: {item}") from exc
            if stat.S_ISLNK(info.st_mode):
                raise CatalogError(f"symlink is not allowed in catalog path: {item}")
            if stat.S_ISDIR(info.st_mode):
                if not markdown_only and entry.name in IGNORED_DIRS:
                    continue
                visit(path, item)
            elif stat.S_ISREG(info.st_mode):
                if markdown_only:
                    if path.suffix.lower() == ".md":
                        found.append(item)
                elif _is_source_path(item):
                    found.append(item)
            else:
                raise CatalogError(f"non-regular catalog path: {item}")

    if not start.is_dir():
        raise CatalogError(f"catalog root is not a directory: {relative}")
    visit(start, relative)
    return found


def _validate_pattern(pattern: str, roots: Sequence[str], document: str) -> str:
    if (
        not pattern
        or "\\" in pattern
        or any(ord(char) < 32 or ord(char) == 127 for char in pattern)
    ):
        raise CatalogError(f"empty or invalid Covers pattern in {document}")
    parts = pattern.split("/")
    if pattern.startswith("/") or any(part in ("", ".", "..") for part in parts):
        raise CatalogError(
            f"Covers pattern escapes or is not normalized in {document}: {pattern}"
        )
    if any("**" in part and part != "**" for part in parts):
        raise CatalogError(f"invalid recursive glob in {document}: {pattern}")
    if not any(
        parts[: len(root_parts)] == root_parts
        for root_parts in (root.split("/") for root in roots)
        if len(parts) >= len(root_parts)
    ):
        raise CatalogError(
            f"Covers pattern is outside explicit source roots in {document}: {pattern}"
        )
    return pattern


def _matches(pattern: str, path: str) -> bool:
    pattern_parts = tuple(pattern.split("/"))
    path_parts = tuple(path.split("/"))

    @cache
    def match(pattern_index: int, path_index: int) -> bool:
        if pattern_index == len(pattern_parts):
            return path_index == len(path_parts)
        part = pattern_parts[pattern_index]
        if part == "**":
            return match(pattern_index + 1, path_index) or (
                path_index < len(path_parts) and match(pattern_index, path_index + 1)
            )
        return (
            path_index < len(path_parts)
            and fnmatch.fnmatchcase(path_parts[path_index], part)
            and match(pattern_index + 1, path_index + 1)
        )

    return match(0, 0)


def _read_documents(root: Path, docs_dir: str, roots: Sequence[str]):
    _ensure_no_symlink_path(root, docs_dir, "documentation")
    documents = _walk(root, docs_dir, markdown_only=True)
    if not documents:
        raise CatalogError(f"no Markdown documents found under {docs_dir}")
    patterns: list[tuple[str, str]] = []
    seen_patterns: set[str] = set()
    for document in documents:
        try:
            lines = (root / document).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            raise CatalogError(f"cannot read system document: {document}") from exc
        for line in lines:
            match = COVER_RE.match(line)
            if not match:
                continue
            pattern = _validate_pattern(match.group(1), roots, document)
            if pattern in seen_patterns:
                raise CatalogError(
                    f"duplicate Covers pattern in system documents: {pattern}"
                )
            seen_patterns.add(pattern)
            patterns.append((document, pattern))
    if not patterns:
        raise CatalogError(f"no Covers patterns found under {docs_dir}")
    return documents, patterns


def _check_catalog(
    root: Path,
    source_roots: Sequence[str | Path],
    docs_dir: str | Path,
    changed_paths: Iterable[str | Path] | None,
) -> CatalogReport:
    try:
        canonical_root = root.resolve(strict=True)
    except OSError as exc:
        raise CatalogError("repository root does not exist") from exc
    if not canonical_root.is_dir():
        raise CatalogError("repository root is not a directory")
    root = canonical_root

    roots = _source_roots(root, source_roots)
    docs = _relative_path(docs_dir, "documentation directory")
    if _roots_overlap_docs(roots, docs):
        raise CatalogError("documentation directory overlaps a source root")
    source_paths: list[str] = []
    for source_root in roots:
        source_paths.extend(_walk(root, source_root))
    if len(source_paths) != len(set(source_paths)):
        raise CatalogError("duplicate source path from overlapping roots")
    source_paths.sort()

    documents, patterns = _read_documents(root, docs, roots)
    coverage: dict[str, list[str]] = {path: [] for path in source_paths}
    for document, pattern in patterns:
        matched = [path for path in source_paths if _matches(pattern, path)]
        if not matched:
            raise CatalogError(f"orphan Covers pattern in {document}: {pattern}")
        for path in matched:
            coverage[path].append(document)

    missing = [path for path, owners in coverage.items() if not owners]
    if missing:
        raise CatalogError(f"uncovered source paths: {', '.join(missing)}")
    duplicates = [path for path, owners in coverage.items() if len(owners) > 1]
    if duplicates:
        raise CatalogError(
            f"source paths covered more than once: {', '.join(duplicates)}"
        )

    if changed_paths is not None:
        changed: set[str] = set()
        for raw_path in changed_paths:
            path = _relative_path(raw_path, "changed")
            if path in changed:
                raise CatalogError(f"duplicate changed path: {path}")
            changed.add(path)
        affected_docs = {
            document
            for path in changed
            if _is_source_path(path)
            and any(
                path == source_root or path.startswith(source_root + "/")
                for source_root in roots
            )
            for document, pattern in patterns
            if _matches(pattern, path)
        }
        missing_docs = sorted(affected_docs - changed)
        if missing_docs:
            raise CatalogError(
                "affected system documents must change with their source paths: "
                + ", ".join(missing_docs)
            )

    return CatalogReport(
        source_paths=len(source_paths), documents=len(documents), patterns=len(patterns)
    )


def _roots_overlap_docs(roots: Sequence[str], docs: str) -> bool:
    return any(
        docs == source_root
        or docs.startswith(source_root + "/")
        or source_root.startswith(docs + "/")
        for source_root in roots
    )


def check_catalog(
    root: str | Path,
    source_roots: Sequence[str | Path],
    docs_dir: str | Path = "docs/system",
    changed_paths: Iterable[str | Path] | None = None,
    *,
    private: bool = False,
) -> CatalogReport:
    """Validate catalog coverage; private failures contain no path or content."""
    try:
        return _check_catalog(Path(root), source_roots, docs_dir, changed_paths)
    except Exception:
        if private:
            raise CatalogError("private system catalog validation failed") from None
        raise


class _CatalogParser(argparse.ArgumentParser):
    def __init__(self, *args, private_mode: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.private_mode = private_mode

    def error(self, message: str) -> None:
        if self.private_mode:
            self.exit(2, "private system catalog invocation failed\n")
        super().error(message)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = _CatalogParser(description=__doc__, private_mode="--private" in arguments)
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--source-root", action="append", required=True)
    parser.add_argument("--docs-dir", default="docs/system")
    parser.add_argument("--changed-path", action="append")
    parser.add_argument("--private", action="store_true")
    args = parser.parse_args(arguments)
    try:
        report = check_catalog(
            args.repo_root,
            args.source_root,
            args.docs_dir,
            args.changed_path,
            private=args.private,
        )
    except (CatalogError, OSError, ValueError) as exc:
        if args.private:
            print("private system catalog check failed", file=sys.stderr)
        else:
            print(f"system catalog check failed: {exc}", file=sys.stderr)
        return 1
    if args.private:
        print("private system catalog check passed")
    else:
        print(
            json.dumps(
                {
                    "documents": report.documents,
                    "patterns": report.patterns,
                    "source_paths": report.source_paths,
                },
                sort_keys=True,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
