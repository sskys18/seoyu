"""Queue one bounded page of local mail references for private triage.

This command reads only existing local Gmail, Slack, and IMAP reference stores.
It has no provider clients, network access, or message-body output. Its JSON
result contains aggregate counts only.
"""

from __future__ import annotations

import argparse
import json
import stat
import sys
from collections.abc import Sequence
from pathlib import Path

from workspace.mail.handoff import handoff_gmail, handoff_imap, handoff_slack
from workspace.mail.history import MailHistoryError
from workspace.mail.imap_history import ImapHistoryError
from workspace.mail.slack_history import SlackHistoryError
from workspace.mail.triage import TriageError, TriageItem

_SOURCES = {"gmail": handoff_gmail, "slack": handoff_slack, "imap": handoff_imap}
_STATUSES = ("queued", "claimed", "settled", "quarantined")
_MAX_LIMIT = 1000
_MAX_OFFSET = 1_000_000


class _QueueParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, "mail queue failed\n")


def _parser() -> argparse.ArgumentParser:
    parser = _QueueParser(description=__doc__)
    for source in _SOURCES:
        parser.add_argument(f"--{source}-db", type=Path, metavar="PATH")
    parser.add_argument("--triage-db", type=Path, required=True, metavar="PATH")
    parser.add_argument("--account-ref", required=True, metavar="ACCOUNT")
    parser.add_argument("--owner-private-route", required=True, metavar="ROUTE")
    parser.add_argument("--imap-mailbox", default="INBOX", metavar="MAILBOX")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--offset", type=int, default=0)
    return parser


def _validate_page(limit: int, offset: int) -> None:
    if not 1 <= limit <= _MAX_LIMIT:
        raise ValueError
    if not 0 <= offset <= _MAX_OFFSET:
        raise ValueError


def _require_history_file(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except OSError:
        raise ValueError from None
    if not stat.S_ISREG(mode):
        raise ValueError


def _counts(items_by_source: dict[str, tuple[TriageItem, ...]]) -> dict[str, object]:
    all_items = tuple(item for items in items_by_source.values() for item in items)
    return {
        "by_source": {source: len(items) for source, items in items_by_source.items()},
        "by_status": {
            status: sum(item.status == status for item in all_items)
            for status in _STATUSES
        },
        "total": len(all_items),
    }


def _queue(args: argparse.Namespace) -> dict[str, object]:
    _validate_page(args.limit, args.offset)
    selected = {
        key: path
        for key in _SOURCES
        if (path := getattr(args, f"{key}_db")) is not None
    }
    if not selected:
        raise ValueError("at least one history is required")
    for path in selected.values():
        _require_history_file(path)
        if path.resolve() == args.triage_db.resolve():
            raise ValueError("triage must not overwrite history")

    common = {
        "account_ref": args.account_ref,
        "owner_private_route": args.owner_private_route,
        "limit": args.limit,
        "offset": args.offset,
    }
    items_by_source = {}
    for key, path in selected.items():
        extra = {"mailbox": args.imap_mailbox} if key == "imap" else {}
        items_by_source[key] = _SOURCES[key](path, args.triage_db, **common, **extra)
    return _counts(items_by_source)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = _queue(args)
    except (
        MailHistoryError,
        SlackHistoryError,
        ImapHistoryError,
        TriageError,
        OSError,
        ValueError,
    ):
        print("mail queue failed", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
