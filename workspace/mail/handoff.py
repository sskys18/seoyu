"""Queue references from the local mail readers for private triage.

These adapters read only the existing local SQLite reference stores. They do
not connect to providers, read message bodies, or access credentials. Every
handoff requires an explicit account reference and owner-private route.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Literal

from workspace.mail.history import MailReference, read_inbox
from workspace.mail.imap_history import ImapReference, read_imap_inbox
from workspace.mail.slack_history import SlackReference, read_references
from workspace.mail.triage import TriageItem, ingest

_Source = Literal["gmail", "imap", "slack"]


def _validated_offset(offset: int) -> int:
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    return offset


def _handoff(
    triage_database_path: str | Path,
    *,
    source: _Source,
    account_ref: str,
    owner_private_route: str,
    references: Iterable[MailReference],
) -> tuple[TriageItem, ...]:
    return tuple(
        ingest(
            triage_database_path,
            source=source,
            account_ref=account_ref,
            reference=reference,
            owner_private_route=owner_private_route,
        )
        for reference in references
    )


def _slack_mail_reference(reference: SlackReference) -> MailReference:
    return MailReference(
        message_id=reference.message_ts,
        thread_id=reference.channel_id,
        history_id=reference.message_ts,
    )


def _imap_mail_reference(reference: ImapReference) -> MailReference:
    return MailReference(
        message_id=f"{reference.uidvalidity}:{reference.uid}",
        thread_id=reference.mailbox,
        history_id=str(reference.uid),
    )


def handoff_gmail(
    inbox_database_path: str | Path,
    triage_database_path: str | Path,
    *,
    account_ref: str,
    owner_private_route: str,
    limit: int = 100,
    offset: int = 0,
) -> tuple[TriageItem, ...]:
    """Queue local Gmail references for one explicit private account route."""
    offset = _validated_offset(offset)
    return _handoff(
        triage_database_path,
        source="gmail",
        account_ref=account_ref,
        owner_private_route=owner_private_route,
        references=read_inbox(inbox_database_path, limit=limit, offset=offset),
    )


def handoff_slack(
    references_database_path: str | Path,
    triage_database_path: str | Path,
    *,
    account_ref: str,
    owner_private_route: str,
    limit: int = 100,
    offset: int = 0,
) -> tuple[TriageItem, ...]:
    """Queue local Slack references, using channel IDs as thread scope."""
    offset = _validated_offset(offset)
    references = (
        _slack_mail_reference(reference)
        for reference in read_references(
            references_database_path, limit=limit, offset=offset
        )
    )
    return _handoff(
        triage_database_path,
        source="slack",
        account_ref=account_ref,
        owner_private_route=owner_private_route,
        references=references,
    )


def handoff_imap(
    inbox_database_path: str | Path,
    triage_database_path: str | Path,
    *,
    account_ref: str,
    owner_private_route: str,
    mailbox: str = "INBOX",
    limit: int = 100,
    offset: int = 0,
) -> tuple[TriageItem, ...]:
    """Queue local IMAP references for the explicitly bound account/mailbox.

    ``account_ref`` must be the same account ID used by the IMAP reference
    reader. UIDVALIDITY is part of the message reference so a folder
    incarnation cannot collide with references from a different incarnation.
    """
    offset = _validated_offset(offset)
    references = (
        _imap_mail_reference(reference)
        for reference in read_imap_inbox(
            inbox_database_path,
            account_id=account_ref,
            mailbox=mailbox,
            limit=limit,
            offset=offset,
        )
    )
    return _handoff(
        triage_database_path,
        source="imap",
        account_ref=account_ref,
        owner_private_route=owner_private_route,
        references=references,
    )
