"""Search an existing private knowledge index without exposing full bodies.

Run ``python -m workspace.knowledge.search --help`` for the command-line
interface.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
from collections.abc import Sequence
from pathlib import Path

from workspace.knowledge.index import (
    DEFAULT_RESULT_LIMIT,
    MAX_RESULT_LIMIT,
    KnowledgeIndex,
)


class _SearchParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, "knowledge search failed\n")


def _private_database(path: Path) -> Path:
    """Return a canonical, existing, owner-only index path."""
    try:
        raw = Path(os.path.abspath(os.fspath(path.expanduser())))
        parent = raw.parent.resolve(strict=True)
        database = parent / raw.name
        parent_info = parent.lstat()
        database_info = database.lstat()
    except (OSError, RuntimeError, ValueError):
        raise ValueError("missing or unsafe private knowledge index") from None

    parent_mode = stat.S_IMODE(parent_info.st_mode)
    if (
        not stat.S_ISDIR(parent_info.st_mode)
        or parent_info.st_uid != os.getuid()
        or parent_mode & 0o022
        or parent_info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
    ):
        raise ValueError("unsafe private knowledge index directory")

    database_mode = stat.S_IMODE(database_info.st_mode)
    if (
        not stat.S_ISREG(database_info.st_mode)
        or database_info.st_uid != os.getuid()
        or database_mode & ~0o600
        or database_mode & stat.S_IRUSR == 0
        or database_info.st_nlink != 1
    ):
        raise ValueError("unsafe private knowledge index")
    return database


def _parser() -> argparse.ArgumentParser:
    parser = _SearchParser(
        description=(
            "Search an existing private knowledge index. Results contain bounded "
            "snippets, not full document bodies."
        )
    )
    parser.add_argument(
        "--database",
        type=Path,
        required=True,
        metavar="PATH",
        help="existing private SQLite index",
    )
    parser.add_argument(
        "--principal",
        required=True,
        metavar="IDENTITY",
        help="exact granted principal",
    )
    parser.add_argument(
        "--query",
        required=True,
        metavar="TEXT",
        help="FTS5 search query",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_RESULT_LIMIT,
        metavar="N",
        help=(
            f"maximum results (default: {DEFAULT_RESULT_LIMIT}, "
            f"hard cap: {MAX_RESULT_LIMIT})"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        database = _private_database(arguments.database)
        with KnowledgeIndex(database, read_only=True) as index:
            results = index.search(
                arguments.query,
                arguments.principal,
                limit=arguments.limit,
            )
    except (OSError, TypeError, ValueError, sqlite3.Error):
        print(
            "knowledge search failed; index content was not logged",
            file=sys.stderr,
        )
        return 2

    output = {
        "results": [
            {
                "document_id": result.document_id,
                "revision": result.revision,
                "snippet": result.snippet,
            }
            for result in results
        ]
    }
    print(json.dumps(output, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
