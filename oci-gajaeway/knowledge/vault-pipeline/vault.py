#!/usr/bin/env python3
"""Canonical knowledge/1 policy, provenance, and guarded vault writer."""

from __future__ import annotations

import argparse
import base64
import bisect
import contextlib
import copy
import csv
import datetime as dt
import fcntl
import functools
import hashlib
import html
import importlib.metadata
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unicodedata
import uuid
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Iterable, Iterator
from urllib.parse import unquote, urlsplit

import yaml
from markdown_it import MarkdownIt
from markdown_it.rules_inline.autolink import autolink as _markdown_autolink
from markdown_it.rules_inline.image import image as _markdown_image
from markdown_it.rules_inline.link import link as _markdown_link

SCHEMA = "knowledge/1"
ACE_PATHS = MappingProxyType({
    "atlas": "Atlas", "notes": "Atlas/Notes", "sources": "Atlas/Sources",
    "maps": "Atlas/Maps", "calendar": "Calendar", "daily": "Calendar/Daily",
    "weekly": "Calendar/Weekly", "logs": "Calendar/Logs", "efforts": "Efforts",
    "on": "Efforts/On", "ongoing": "Efforts/Ongoing",
    "simmering": "Efforts/Simmering", "sleeping": "Efforts/Sleeping",
    "inbox": "Inbox", "home": "Atlas/Maps/Home.md", "notes_index": "Atlas/Notes/_index.md",
    "aliases": "Efforts/_aliases.yaml", "dashboard": "Efforts/_dashboard.md",
    "pending": "Efforts/_pending_changes.md", "scripts": "Efforts/.scripts",
})
ACE_ROLE_PATHS = MappingProxyType({
    role: ACE_PATHS[role]
    for role in ("notes", "sources", "maps", "daily", "weekly", "logs", "efforts", "inbox")
})
ACE_DENY_PATHS = MappingProxyType({
    "daily_runs": ACE_PATHS["daily"] + "/runs",
    "logs": ACE_PATHS["logs"],
    "effort_records_component": "records",
})
ACE_CONTRACT_SHA256 = hashlib.sha256(
    json.dumps({"paths": dict(ACE_PATHS), "roles": dict(ACE_ROLE_PATHS), "deny": dict(ACE_DENY_PATHS)},
               sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
).hexdigest()
# Per-note parse caches hold a whole corpus pass: inventory, export and projection fixpoints revisit every note
# several times, and metadata projection parses each frontmatter string as its own small note (about 45,000 texts
# for 1,900 notes), so a cache smaller than that evicts each note before its next visit.
_NOTE_CACHE = 65536
DOMAINS = {
    "Crypto": "crypto",
    "AI": "ai",
    "Development": "dev",
    "Learning": "learning",
    "Macro": "macro",
    "Career": "career",
    "Life": "life",
}
NOTE_TYPES = frozenset(
    {
        "index",
        "moc",
        "topic",
        "capture",
        "project",
        "area",
        "daily",
        "weekly",
        "archive",
        "meta",
    }
)
MEDIA_EXTENSIONS = frozenset({".md", ".pdf", ".docx", ".jpg", ".jpeg", ".png", ".txt"})
MANAGED_NAMES = frozenset({"current", "topics", "history"})
COMPILER_FIELDS = frozenset(
    {"date_compiled", "compiled_from", "summary_hash", "input_digest", "history_bindings"}
)
DAILY_FIELDS = frozenset({"daily_schema", "stats", "stat_coverage"})
DAILY_PROJECT_METADATA_FIELDS = frozenset(
    {
        "mention_30d",
        "mention_90d",
        "last_active",
        "status",
        "commits_solo_90d",
        "commits_total_90d",
        "ownership_pct_90d",
        "repos_active",
        "sessions_30d",
        "session_count_scope",
        "sessions_cost_scope",
        "sessions_cost_30d",
        "slack_threads_30d",
        "peer_projects",
        "trend_30d",
    }
)
# One-time schema migration: semantic type/date/aliases/tags, a missing title taken from the note itself, and absent
# Daily schema fields initialised to unknown (null) statistics, never invented values.
MIGRATION_FIELDS = frozenset({"type", "date", "tags", "aliases", "title"}) | DAILY_FIELDS | frozenset(
    {"mocs", "projects", "date_compiled", "compiled_from", "summary_hash", "input_digest", "legacy_compiled_from"}
)
# A legacy Wiki note becomes an uncompiled topic: its whole body stays owner prose, empty compiler regions are appended
# after it, and its old basename provenance is kept verbatim as legacy_compiled_from (never turned into SourceRefs).
TOPIC_INIT_FIELDS = frozenset({"mocs", "projects", "date_compiled", "compiled_from", "summary_hash", "input_digest", "legacy_compiled_from"})
TOPIC_INIT_SUFFIX = (
    "<!-- knowledge:current:start -->\n<!-- knowledge:current:end -->\n"
    "<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n"
)
MIGRATION_DAILY_INIT = {
    "daily_schema": 3,
    "stats": {"github": None, "slack": None, "sessions": None},
    "stat_coverage": {},
}
DAILY_H2_PREFIXES = ("GitHub - ", "Errors - ", "Slack - ")
# Notes rendered before 2026-09 wrote these headings with an em-dash; they are the same renderer sections, so a
# re-render may replace them with the hyphen form.
DAILY_H2_LEGACY_PREFIXES = ("GitHub \u2014 ", "Errors \u2014 ", "Slack \u2014 ", "Sessions \u2014 ")
DAILY_H2_EXACT = frozenset({"Summary", "Sessions", "Proposals"})
DAILY_H2_TODAY = frozenset({"Workflow Insights"})
PATCHABLE_FIELDS = (
    frozenset(
        {
            "type",
            "title",
            "date",
            "aliases",
            "tags",
            "parents",
            "mocs",
            "projects",
            "topics",
            "source",
            "source_refs",
            "origin",
            "kind",
            "tickers",
            "links",
            "importance",
            "project",
            "area",
            "company",
            "week",
            "date_compiled",
            "compiled_from",
            "summary_hash",
            "input_digest",
            "history_bindings",
            "reviewed_at",
            "legacy_compiled_from",
        }
    )
    | DAILY_FIELDS
    | DAILY_PROJECT_METADATA_FIELDS
)
_ALLOWED_WRITERS = frozenset(
    {"capture", "compiler", "daily", "daily-project", "cleanup", "sync", "migration"}
)
_HEX_256 = re.compile(r"\A[0-9a-f]{64}\Z")
_HEX_GIT = re.compile(r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_FRONTMARKER = re.compile(r"\A---(?:\r?\n)")
_MANAGED_LINE = re.compile(
    r"(?m)^<!-- knowledge:(current|topics|history):(start|end) -->\r?$"
)
_REVISION_LINE = re.compile(
    r"(?m)^<!-- knowledge:revision:(r[0-9]{6,}):(start|end) -->\r?$"
)
_REVISION_META = re.compile(r"\A<!-- knowledge:revision-meta (\{.*\}) -->\Z")
_SEALED_LINE = re.compile(
    r"(?m)^<!-- knowledge:sealed(?::tracking)?:((?:start)|(?:end)) -->\r?$"
)
_URL_RE = re.compile(r"https?://[^\s<>\]\[()]+", re.I)
_BLOCKQUOTE_PREFIX = re.compile(r"[ \t]{0,3}(?:>[ \t]?)+")


def _projection_inline_span(rule: Any, token_type: str) -> Any:
    def instrumented(state: Any, silent: bool) -> bool:
        start, before = state.pos, len(state.tokens)
        accepted = rule(state, silent)
        if accepted and not silent and state.env.get("_knowledge_projection"):
            for token in state.tokens[before:]:
                if token.type == token_type:
                    token.meta["knowledge_span"] = [start, state.pos]
                    break
        return accepted

    return instrumented


def _projection_wiki(state: Any, silent: bool) -> bool:
    if not state.env.get("_knowledge_projection"):
        return False
    start = state.pos
    embed = state.src.startswith("![[", start)
    if not embed and not state.src.startswith("[[", start):
        return False
    opening = start + (3 if embed else 2)
    closing = state.src.find("]]", opening)
    if closing < 0:
        return False
    value = state.src[opening:closing]
    target, separator, label = value.partition("|")
    if not target.strip() or "\n" in value:
        return False
    state.pos = closing + 2
    if not silent:
        token = state.push("knowledge_wiki", "", 0)
        token.content = label if separator else target
        token.attrs = {"target": target.strip(), "kind": "embed" if embed else "link"}
        token.meta["knowledge_span"] = [start, state.pos]
    return True


_MARKDOWN = MarkdownIt("commonmark", {"html": True}).enable("table")
_MARKDOWN.inline.ruler.at("link", _projection_inline_span(_markdown_link, "link_open"))
_MARKDOWN.inline.ruler.at("image", _projection_inline_span(_markdown_image, "image"))
_MARKDOWN.inline.ruler.at(
    "autolink", _projection_inline_span(_markdown_autolink, "link_open")
)
_MARKDOWN.inline.ruler.before("link", "knowledge_wiki", _projection_wiki)
# Classification must see destinations that rendering rejects as literal text.
# Share the canonical rules; this nonrendering parser never authorizes a URL.
_PROJECTION_MARKDOWN = copy.copy(_MARKDOWN)
_PROJECTION_MARKDOWN.validateLink = lambda _url: True
_ACTIVE_LEASES: dict[str, object] = {}


class KnowledgeError(Exception):
    """A policy, parsing, provenance, or guarded-write failure."""


def normalize_alias(value: str) -> str:
    """Normalize lookup identities without changing their authored spelling."""
    if not isinstance(value, str):
        raise KnowledgeError("alias identity must be nonempty text")
    normalized = " ".join(unicodedata.normalize("NFC", value).split()).casefold()
    if not normalized:
        raise KnowledgeError("alias identity must be nonempty text")
    return normalized


def hash_bytes(data: bytes) -> str:
    if not isinstance(data, bytes):
        raise TypeError("hash_bytes requires bytes")
    return hashlib.sha256(data).hexdigest()


def _hash_text(text: str) -> str:
    return hash_bytes(text.encode("utf-8"))


def _yaml_error_details(error: yaml.YAMLError) -> str:
    """Report the parser failure and position without echoing source values."""
    mark = getattr(error, "problem_mark", None)
    location = (
        f" at YAML line {mark.line + 1}, column {mark.column + 1}"
        if mark is not None
        else ""
    )
    return f"{type(error).__name__}{location}"


def _frontmatter_span(text: str) -> tuple[int, int, int] | None:
    opening = _FRONTMARKER.match(text)
    if opening is None:
        return None
    cursor = opening.end()
    for line in text[cursor:].splitlines(keepends=True):
        line_start = cursor
        line_value = line.rstrip("\r\n")
        cursor += len(line)
        if line_value == "---":
            return opening.end(), line_start, cursor
    raise KnowledgeError("frontmatter has no closing delimiter")


def _compose_frontmatter(
    text: str,
) -> tuple[dict[str, Any], Any, tuple[int, int, int]] | None:
    span = _frontmatter_span(text)
    if span is None:
        return None
    start, end, _body_start = span
    source = text[start:end]
    try:
        node = yaml.compose(source, Loader=yaml.SafeLoader)
        data = yaml.safe_load(source)
    except yaml.YAMLError as exc:
        raise KnowledgeError(
            f"frontmatter does not parse: {_yaml_error_details(exc)}"
        ) from None
    if node is None:
        return {}, node, span
    if not isinstance(node, yaml.MappingNode) or not isinstance(data, dict):
        raise KnowledgeError("frontmatter is not a mapping")
    visited: set[int] = set()

    def validate_mapping(mapping: yaml.MappingNode) -> None:
        if id(mapping) in visited:
            return
        visited.add(id(mapping))
        seen: set[str] = set()
        for key_node, value_node in mapping.value:
            if not isinstance(key_node, yaml.ScalarNode) or not isinstance(
                key_node.value, str
            ):
                raise KnowledgeError("frontmatter keys must be strings")
            if key_node.value in seen:
                raise KnowledgeError(f"duplicate frontmatter key: {key_node.value}")
            seen.add(key_node.value)
            if isinstance(value_node, yaml.MappingNode):
                validate_mapping(value_node)
            elif isinstance(value_node, yaml.SequenceNode):
                for child in value_node.value:
                    if isinstance(child, yaml.MappingNode):
                        validate_mapping(child)

    validate_mapping(node)
    return data, node, span


def parse_note(text: str) -> tuple[dict[str, Any] | None, str]:
    """Pure in its text arguments; memoised so one note's repeated policy scans parse it once."""
    return copy.deepcopy(_parse_note_cached(text))


@functools.lru_cache(maxsize=_NOTE_CACHE)
def _parse_note_cached(text: str) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(text, str):
        raise TypeError("parse_note requires text")
    parsed = _compose_frontmatter(text)
    if parsed is None:
        return None, text
    metadata, _node, (_start, _end, body_start) = parsed
    return metadata, text[body_start:]


def _dump_yaml_value(value: Any) -> str:
    rendered = yaml.safe_dump(
        value,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=True,
        width=10000,
    )
    if rendered.endswith("...\n"):
        rendered = rendered[:-4]
        if not rendered.lstrip().startswith(("|", ">")):
            rendered = rendered.rstrip("\n")
    else:
        rendered = rendered.rstrip("\n")
    return rendered


def patch_frontmatter(text: str, updates: dict[str, Any]) -> str:
    """Patch explicit semantic fields while retaining all other YAML and body bytes."""
    if not isinstance(updates, dict):
        raise TypeError("updates must be a mapping")
    unknown = set(updates) - PATCHABLE_FIELDS
    if unknown:
        raise KnowledgeError(f"metadata key is not approved: {sorted(unknown)[0]}")
    if not updates:
        return text
    parsed = _compose_frontmatter(text)
    if parsed is None:
        body = text
        yaml_lines = [
            f"{key}: {_dump_yaml_value(value)}" for key, value in updates.items()
        ]
        return "---\n" + "\n".join(yaml_lines) + "\n---\n" + body

    data, mapping, (yaml_start, yaml_end, _body_start) = parsed
    if mapping is None:
        mapping_values: dict[str, yaml.Node] = {}
        mapping_keys: dict[str, yaml.Node] = {}
    else:
        mapping_values = {key.value: value for key, value in mapping.value}
        mapping_keys = {key.value: key for key, _value in mapping.value}

    edits: list[tuple[int, int, str]] = []
    missing: list[str] = []
    for key, value in updates.items():
        value_node = mapping_values.get(key)
        if value_node is None:
            missing.append(key)
            continue
        if type(data.get(key)) is type(value) and data.get(key) == value:
            continue
        start = yaml_start + value_node.start_mark.index
        end = yaml_start + value_node.end_mark.index
        if start > end:
            raise KnowledgeError(f"invalid YAML marks for {key}")
        replacement = _dump_yaml_value(value)
        key_end = yaml_start + mapping_keys[key].end_mark.index
        if "\n" in text[key_end:start]:
            # a block value starting on the next line: the flow replacement must follow `key:` on its own line,
            # or it would sit at the key's indentation and stop parsing
            start = text.index(":", key_end) + 1
            replacement = " " + replacement
        elif start == end and text[start - 1 : start] == ":":
            replacement = " " + replacement   # `key:` with an empty (null) value
        if text[start:end].endswith("\n") and not replacement.endswith("\n"):
            replacement += "\n"   # a block collection's marks include its final line break
        edits.append((start, end, replacement))

    if not edits and not missing:
        return text

    result = text
    for start, end, replacement in sorted(edits, reverse=True):
        result = result[:start] + replacement + result[end:]

    if missing:
        current = _compose_frontmatter(result)
        if current is None:
            raise KnowledgeError("frontmatter disappeared during patch")
        _metadata, _mapping, (_yaml_start, closing_start, _body_start) = current
        additions = "\n".join(
            f"{key}: {_dump_yaml_value(updates[key])}" for key in missing
        )
        result = result[:closing_start] + additions + "\n" + result[closing_start:]
    return result


def _safe_relative(path: str) -> str:
    if not isinstance(path, str) or not path or "\\" in path or "\0" in path:
        raise KnowledgeError("path must be a nonempty vault-relative POSIX path")
    pure = PurePosixPath(path)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        raise KnowledgeError(f"unsafe relative path: {path!r}")
    normalized = pure.as_posix()
    if normalized != path:
        raise KnowledgeError(f"noncanonical relative path: {path!r}")
    return normalized


_CREDENTIAL_MATERIAL = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----"
    r"|(?<![A-Za-z0-9_])(?:sk-(?:proj-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16})(?![A-Za-z0-9_])"
    r"|(?i:authorization\s*[:=]\s*bearer\s+[A-Za-z0-9._~+/-]{8,})"
    r"|(?i:[a-z][a-z0-9+.-]*://[^\s/:]+:[^\s/@]+@)"
    r"|(?i:[?&](?:access_token|api_key|client_secret|signature|x-amz-signature)=[^&#\s]{8,})"
)
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i:[\"']?(?:api[_-]?key|access[_-]?token|client[_-]?secret|bot[_-]?token|password)"
    r"[\"']?\s*[:=]\s*[\"']?(?P<credential>[^\s\"',;{}<>]+))"
)


def content_eligibility(text: str) -> tuple[bool, str]:
    """Admit visible text, rejecting explicit credential material without echoing it."""
    if not isinstance(text, str):
        raise KnowledgeError("content admission requires text")
    return _content_eligibility_cached(text)


@functools.lru_cache(maxsize=65536)
def _content_eligibility_cached(text: str) -> tuple[bool, str]:
    # pure in its text; projection asks it once per link target per note, so the corpus repeats it ~N^2 times
    text = html.unescape(text)
    if _CREDENTIAL_MATERIAL.search(text):
        return False, "sensitive-content"
    for match in _CREDENTIAL_ASSIGNMENT.finditer(text):
        value = match.group("credential").casefold()
        if (
            len(value) >= 8
            and value not in {"redacted", "example", "placeholder", "changeme"}
            and not value.startswith("your_")
        ):
            return False, "sensitive-content"
    return True, "eligible-content"


def _path_denial(relative: Any) -> str | None:
    if not isinstance(relative, str):
        return "unsafe-path"
    return _path_denial_cached(relative)


@functools.lru_cache(maxsize=65536)
def _path_denial_cached(relative: str) -> str | None:
    """Pure in its path; projection asks it for every link target of every note."""
    try:
        path = _safe_relative(relative)
    except KnowledgeError:
        return "unsafe-path"
    parts = path.split("/")
    lower = [part.casefold() for part in parts]
    blocked_components = {
        ".git",
        ".gjc",
        ".trash",
        "_workspace",
        "runtime",
        "runtimes",
        "_runtime",
        ".runtime",
        "secrets",
        "scripts",
        ".scripts",
        "config",
        "configs",
    }
    if any(part in blocked_components for part in lower):
        return "protected-path"
    # hidden directories (.claude, .github, editor/tool state) hold tooling and configuration, not knowledge
    if any(part.startswith(".") for part in lower[:-1]):
        return "protected-path"
    if any(part in {"template", "templates", "_template"} for part in lower):
        return "template"
    folded_path = path.casefold()
    if folded_path.startswith(ACE_DENY_PATHS["daily_runs"].casefold() + "/"):
        return "sealed-daily-runs"
    if folded_path.startswith(ACE_PATHS["efforts"].casefold() + "/") and ACE_DENY_PATHS["effort_records_component"] in lower[2:]:
        return "sealed-project-records"
    if folded_path.startswith(ACE_DENY_PATHS["logs"].casefold() + "/"):
        return "sealed-daily-logs"
    name = lower[-1]
    sensitive = re.search(
        r"(^|[._-])(secret|credential|private-key|token|session)(s)?([._-]|$)", name
    )
    # A note named for crypto tokens as a subject is knowledge, not a credential file:
    # a Markdown name whose only sensitive word is the plural "tokens" after a subject word is admitted, wherever a
    # wikilink candidate puts it ([[AI_Tokens]] is tried as AI_Tokens and AI_Tokens.md). Every other sensitive name
    # stays denied (2026-11-02: denying AI_Tokens marked its linking captures partial and blocked every compile).
    if sensitive and not (
        re.fullmatch(r"[a-z0-9]+([._-][a-z0-9]+)*_tokens(\.md)?", name)
        and not re.search(r"(^|[._-])(secret|credential|private-key|session|api|access|auth|bearer|refresh)([._-]|$)", name)
    ):
        return "sensitive-name"
    suffix = Path(path).suffix.casefold()
    if suffix not in MEDIA_EXTENSIONS:
        return "unsupported-media"
    return None


def ace_role(relative: str) -> str | None:
    """Return a location role without inferring or modifying a note's semantic type."""
    reason = _path_denial(relative)
    if reason and reason != "sealed-daily-logs":
        return None
    for role, root in ACE_ROLE_PATHS.items():
        if relative == root or relative.startswith(root + "/"):
            return role
    return None


def _sealed_ranges(text: str) -> list[tuple[int, int, str]]:
    """Pure in its text arguments; memoised so one note's repeated policy scans parse it once."""
    return list(_sealed_ranges_cached(text))


@functools.lru_cache(maxsize=_NOTE_CACHE)
def _sealed_ranges_cached(text: str) -> list[tuple[int, int, str]]:
    ranges: list[tuple[int, int, str]] = []
    active: tuple[int, str] | None = None
    marker_like = _marker_matches(
        re.compile(r"(?m)^<!-- knowledge:sealed[^>]* -->\r?$"), text
    )
    if any(
        not _SEALED_LINE.fullmatch(match.group(0).rstrip("\r")) for match in marker_like
    ):
        raise KnowledgeError("malformed sealed-region marker")
    for match in _marker_matches(_SEALED_LINE, text):
        action = match.group(1)
        if action == "start":
            if active is not None:
                raise KnowledgeError("nested or duplicate sealed-region marker")
            label = "tracking" if ":tracking:" in match.group(0) else "sealed"
            active = (match.start(), label)
        else:
            if active is None:
                raise KnowledgeError("sealed-region end without start")
            start, label = active
            end = match.end()
            if end < len(text) and text[end : end + 2] == "\r\n":
                end += 2
            elif end < len(text) and text[end] == "\n":
                end += 1
            ranges.append((start, end, label))
            active = None
    if active is not None:
        raise KnowledgeError("sealed-region start without end")
    return ranges


def eligibility(
    relative: str, text: str | None = None, metadata: dict[str, Any] | None = None
) -> tuple[bool, str]:
    reason = _path_denial(relative)
    if reason:
        return False, reason
    if text is not None:
        try:
            _sealed_ranges(text)
            parsed_metadata, body = parse_note(text)
            if parsed_metadata is not None:
                semantic_type = parsed_metadata.get("type")
                if semantic_type is not None and not isinstance(semantic_type, str):
                    return False, "invalid-semantic-type"
            _tracking = _tracking_ranges(relative, body, text)
        except KnowledgeError as exc:
            return False, f"invalid-policy-markers:{exc}"
        if _tracking or _sealed_ranges(text):
            return True, "eligible-with-sealed-regions-excluded"
    if metadata is not None:
        semantic_type = metadata.get("type")
        if semantic_type is not None and not isinstance(semantic_type, str):
            return False, "invalid-semantic-type"
        if semantic_type is not None and semantic_type not in NOTE_TYPES:
            return True, "eligible-legacy-semantic-type"
    return True, "eligible"


def markdown_admission(relative: str, text: str) -> tuple[bool, str]:
    """The one note-level admission for every knowledge surface (index, compiler, site): path/marker policy, then
    no credential material in metadata, any visible section or heading, title or aliases. A refused note is
    excluded whole; nothing of it (title, aliases, links) may be surfaced."""
    allowed, reason = eligibility(relative, text)
    if not allowed:
        return False, reason
    metadata, _body = parse_note(text)
    metadata = metadata or {}
    if not content_eligibility(json.dumps(_json_value(metadata), ensure_ascii=False, sort_keys=True, default=str))[0]:
        return False, "sensitive-content"
    for row in sections(relative, text):
        if not content_eligibility(row["text"])[0]:
            return False, "sensitive-content"
        locator = row.get("locator") or {}
        if any(heading and not content_eligibility(heading)[0] for heading in locator.get("headings") or []):
            return False, "sensitive-content"
    title = metadata.get("title") if isinstance(metadata.get("title"), str) else Path(relative).stem
    aliases = [alias for alias in metadata.get("aliases") or [] if isinstance(alias, str)]
    if not content_eligibility(title + "\n" + json.dumps(aliases, ensure_ascii=False))[0]:
        return False, "sensitive-content"
    return True, reason


ATTACHMENT_SUFFIXES = frozenset({".txt", ".pdf", ".docx"})


def attachment_admission(root: str | os.PathLike[str], relative: str) -> tuple[bool, str]:
    """The one admission for publishing a TXT/PDF/DOCX attachment. Publication copies the original file, so every
    textual part it carries is inspected, not just the body Core extracts for search: the whole UTF-8 text; every PDF
    page and the document information; every DOCX XML part (body, headers, footers, comments, properties,
    relationships). Each part must be free of credential material and of knowledge policy markers (sealed or managed
    regions are never published from an attachment). A part that cannot be read or inspected (encrypted PDF, failed
    page, annotations, forms, embedded files or objects) refuses the whole attachment."""
    relative = _safe_relative(relative)
    allowed, reason = eligibility(relative)
    if not allowed:
        return False, reason
    suffix = Path(relative).suffix.casefold()
    if suffix not in ATTACHMENT_SUFFIXES:
        return False, "attachment-kind-unsupported"
    try:
        _reject_symlink_path(root, relative)
        absolute = _safe_path(root, relative)
        if not os.path.isfile(absolute):
            return False, "attachment-missing"
        raw = Path(absolute).read_bytes()
    except (KnowledgeError, OSError):
        return False, "attachment-unreadable"
    try:
        units = _attachment_parts(suffix, raw)
    except _UninspectablePart:
        return False, "attachment-part-uninspectable"
    except Exception:
        return False, "attachment-extraction-failed"
    for unit in units:
        if "knowledge:" in unit and "<!--" in unit:
            return False, "attachment-policy-markers"
        if not content_eligibility(unit)[0]:
            return False, "sensitive-content"
    return True, "admitted"


class _UninspectablePart(Exception):
    pass


def _attachment_parts(suffix: str, raw: bytes) -> list[str]:
    if suffix == ".txt":
        return [raw.decode("utf-8")]
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(BytesIO(raw), strict=True)
        if reader.is_encrypted:
            raise _UninspectablePart
        catalog = reader.trailer["/Root"]
        names = catalog.get("/Names")
        if "/AcroForm" in catalog or (names is not None and "/EmbeddedFiles" in names.get_object()):
            raise _UninspectablePart
        parts: list[str] = []
        for page in reader.pages:
            if "/Annots" in page:
                raise _UninspectablePart
            text = page.extract_text()
            if not isinstance(text, str):
                raise ValueError("PDF page text is unavailable")
            parts.append(text)
        if reader.metadata:
            parts.append("\n".join(str(value) for value in reader.metadata.values()))
        if "/Metadata" in catalog:
            parts.extend(_xml_text_units(catalog["/Metadata"].get_object().get_data()))
        return parts
    import zipfile

    from docx import Document

    blocks, _paragraphs, _tables = _docx_blocks(Document(BytesIO(raw)))
    parts = [text for _kind, text in blocks]
    with zipfile.ZipFile(BytesIO(raw)) as package:
        for member in package.infolist():
            name = member.filename
            if member.is_dir() or name.casefold().endswith((".png", ".jpg", ".jpeg", ".gif", ".emf", ".wmf")):
                continue  # images (media, thumbnail) are published as images are, without text inspection
            if not name.endswith((".xml", ".rels")):
                raise _UninspectablePart  # embeddings, ActiveX, macros, fonts: not inspectable text
            parts.extend(_xml_text_units(package.read(member)))
    return parts


def _xml_text_units(data: bytes) -> list[str]:
    """Raw and decoded logical text of one XML part: all text joined (Word splits words across formatting runs), each
    paragraph's runs joined, and every attribute value (relationship targets, properties)."""
    import xml.etree.ElementTree as ElementTree

    tree = ElementTree.fromstring(data)
    paragraphs = [
        "".join(element.itertext()) for element in tree.iter() if str(element.tag).endswith("}p")
    ]
    attributes = [value for element in tree.iter() for value in element.attrib.values()]
    # the raw part too: the parser drops comments and processing instructions, which publish unchanged
    return [data.decode("utf-8"), "".join(tree.itertext()), "\n".join(paragraphs), "\n".join(attributes)]


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for match in re.finditer("\n", text):
        starts.append(match.end())
    return starts


def _line_end(text: str, starts: list[int], line: int) -> int:
    if line + 1 < len(starts):
        return starts[line + 1]
    return len(text)


def _char_range_for_token(
    text: str, starts: list[int], start_line: int, end_line: int
) -> tuple[int, int]:
    start = starts[start_line] if start_line < len(starts) else len(text)
    end = starts[end_line] if end_line < len(starts) else len(text)
    return start, end


def _heading_text(token: Any) -> str:
    if getattr(token, "type", None) != "inline":
        return ""
    pieces: list[str] = []
    for child in token.children or []:
        if child.type in {"text", "code_inline", "html_inline", "image"}:
            pieces.append(child.content)
    return "".join(pieces).strip()


@functools.lru_cache(maxsize=_NOTE_CACHE)
def _markdown_code_ranges(text: str) -> tuple[tuple[int, int], ...]:
    """Fenced/indented code spans of a document; memoised because every marker scan of the same text needs them."""
    starts = _line_starts(text)
    ranges: list[tuple[int, int]] = []
    for token in _MARKDOWN.parse(text):
        if token.type not in {"fence", "code_block"} or not token.map:
            continue
        start, end = _char_range_for_token(text, starts, token.map[0], token.map[1])
        ranges.append((start, end))
    return tuple(ranges)


def _marker_matches(pattern: re.Pattern[str], text: str) -> list[re.Match[str]]:
    code_ranges = _markdown_code_ranges(text)
    return [
        match
        for match in pattern.finditer(text)
        if not any(start <= match.start() < end for start, end in code_ranges)
    ]


def _tracking_ranges(
    relative: str, body: str, full_text: str
) -> list[tuple[int, int, str]]:
    del full_text
    return list(_tracking_ranges_cached(relative, body))


@functools.lru_cache(maxsize=_NOTE_CACHE)
def _tracking_ranges_cached(relative: str, body: str) -> list[tuple[int, int, str]]:
    if not relative.casefold().startswith(ACE_PATHS["efforts"].casefold() + "/"):
        return []
    tokens = _MARKDOWN.parse(body)
    starts = _line_starts(body)
    headings: list[tuple[int, int, str]] = []
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or not token.map:
            continue
        inline = tokens[index + 1] if index + 1 < len(tokens) else None
        headings.append((token.map[0], int(token.tag[1:]), _heading_text(inline)))

    ranges: list[tuple[int, int, str]] = []
    stack: list[tuple[int, str]] = []
    for index, (line, level, title) in enumerate(headings):
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        if title.casefold().strip() not in {
            "tracking",
            "project tracking",
            "tracking record",
            "project tracking record",
        }:
            continue
        end_line = len(starts)
        for next_line, next_level, _next_title in headings[index + 1 :]:
            if next_level <= level:
                end_line = next_line
                break
        start_char, end_char = _char_range_for_token(body, starts, line, end_line)
        ranges.append((start_char, end_char, "tracking"))
    return ranges


def _mask_ranges(text: str, ranges: list[tuple[int, int, str]]) -> str:
    chars = list(text)
    for start, end, _label in ranges:
        for index in range(start, end):
            if chars[index] not in "\r\n":
                chars[index] = " "
    return "".join(chars)


def _managed_pairs(text: str) -> dict[str, dict[str, Any]]:
    matches = _marker_matches(_MANAGED_LINE, text)
    blocks: dict[str, dict[str, Any]] = {}
    active: tuple[str, int, int] | None = None
    for match in matches:
        name, action = match.group(1), match.group(2)
        line_end = match.end()
        if text[line_end : line_end + 2] == "\r\n":
            line_end += 2
        elif line_end < len(text) and text[line_end] == "\n":
            line_end += 1
        if action == "start":
            if active is not None or name in blocks:
                raise KnowledgeError(f"duplicate or nested managed marker: {name}")
            active = (name, match.start(), line_end)
        else:
            if active is None or active[0] != name:
                raise KnowledgeError(f"unmatched or crossed managed marker: {name}")
            _active_name, start, content_start = active
            content_end = match.start()
            blocks[name] = {
                "start": start,
                "end": line_end,
                "content": text[content_start:content_end],
                "content_start": content_start,
                "content_end": content_end,
                "marker_start": start,
                "marker_end": line_end,
            }
            active = None
    if active is not None:
        raise KnowledgeError(f"managed marker has no end: {active[0]}")
    return blocks


def _json_value(value: Any) -> Any:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_value(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(child) for child in value]
    return value


def _revision_entries(history_content: str) -> list[dict[str, Any]]:
    matches = _marker_matches(_REVISION_LINE, history_content)
    entries: list[dict[str, Any]] = []
    active: tuple[str, int, int] | None = None
    expected = 1
    cursor = 0
    for match in matches:
        revision_id, action = match.group(1), match.group(2)
        line_end = match.end()
        if history_content[line_end : line_end + 2] == "\r\n":
            line_end += 2
        elif line_end < len(history_content) and history_content[line_end] == "\n":
            line_end += 1
        if action == "start":
            if active is not None:
                raise KnowledgeError("nested revision history markers")
            number = int(revision_id[1:])
            if number != expected:
                raise KnowledgeError(
                    "revision IDs must be contiguous and monotonic from r000001"
                )
            active = (revision_id, match.start(), line_end)
        else:
            if active is None or active[0] != revision_id:
                raise KnowledgeError("unmatched or crossed revision history marker")
            _rid, _start, content_start = active
            content_end = match.start()
            raw = history_content[content_start:content_end]
            first_line, separator, summary = raw.partition("\n")
            first_line = first_line.rstrip("\r")
            meta_match = _REVISION_META.fullmatch(first_line)
            if not separator or meta_match is None:
                raise KnowledgeError(
                    f"revision {revision_id} has invalid metadata line"
                )

            def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                result: dict[str, Any] = {}
                for key, value in pairs:
                    if key in result:
                        raise KnowledgeError(
                            f"revision {revision_id} metadata has duplicate keys"
                        )
                    result[key] = value
                return result

            try:
                metadata = json.loads(
                    meta_match.group(1), object_pairs_hook=unique_object
                )
            except json.JSONDecodeError as exc:
                raise KnowledgeError(
                    f"revision {revision_id} metadata is not JSON"
                ) from exc
            required = {
                "date_compiled",
                "input_digest",
                "summary_hash",
                "compiled_from",
            }
            if not isinstance(metadata, dict) or set(metadata) != required:
                raise KnowledgeError(
                    f"revision {revision_id} metadata fields are invalid"
                )
            if not isinstance(metadata["compiled_from"], list):
                raise KnowledgeError(
                    f"revision {revision_id} compiled_from is not a list"
                )
            if not isinstance(metadata["summary_hash"], str) or not _HEX_256.fullmatch(
                metadata["summary_hash"]
            ):
                raise KnowledgeError(f"revision {revision_id} summary_hash is invalid")
            if (
                metadata["date_compiled"] is not None
                and _date_string(metadata["date_compiled"]) is None
            ):
                raise KnowledgeError(f"revision {revision_id} date_compiled is invalid")
            if metadata["input_digest"] is not None and not _is_sha(
                metadata["input_digest"]
            ):
                raise KnowledgeError(f"revision {revision_id} input_digest is invalid")
            if _hash_text(summary) != metadata["summary_hash"]:
                raise KnowledgeError(
                    f"revision {revision_id} previous-summary hash mismatch"
                )
            entries.append(
                {
                    "id": revision_id,
                    "start": active[1],
                    "end": line_end,
                    "metadata": metadata,
                    "summary": summary,
                }
            )
            if history_content[cursor : active[1]].strip():
                raise KnowledgeError(
                    "history contains unmarked prose outside revision entries"
                )
            cursor = line_end
            expected += 1
            active = None
    if active is not None:
        raise KnowledgeError(f"revision {active[0]} has no end marker")
    if history_content[cursor:].strip():
        raise KnowledgeError("history contains unmarked prose outside revision entries")
    return entries


def _managed_regions(text: str) -> dict[str, dict[str, Any]]:
    """Pure in its text arguments; memoised so one note's repeated policy scans parse it once."""
    return copy.deepcopy(_managed_regions_cached(text))


@functools.lru_cache(maxsize=_NOTE_CACHE)
def _managed_regions_cached(text: str) -> dict[str, dict[str, Any]]:
    marker_like = _marker_matches(
        re.compile(r"(?m)^<!-- knowledge:(?:current|topics|history):[^>]* -->\r?$"),
        text,
    )
    if any(
        not _MANAGED_LINE.fullmatch(match.group(0).rstrip("\r"))
        for match in marker_like
    ):
        raise KnowledgeError("malformed managed-region marker")
    blocks = _managed_pairs(text)
    frontmatter = _frontmatter_span(text)
    body_start = frontmatter[2] if frontmatter else 0
    if any(block["start"] < body_start for block in blocks.values()):
        raise KnowledgeError("managed-region markers cannot appear in frontmatter")
    revision_marker_like = _marker_matches(
        re.compile(r"(?m)^<!-- knowledge:revision:[^>]* -->\r?$"), text
    )
    if any(
        not _REVISION_LINE.fullmatch(match.group(0).rstrip("\r"))
        for match in revision_marker_like
    ):
        raise KnowledgeError("malformed revision marker")
    revision_markers = _marker_matches(_REVISION_LINE, text)
    history = blocks.get("history")
    if revision_markers and history is None:
        raise KnowledgeError("revision markers are only valid inside a history region")
    if history is not None:
        start, end = history["content_start"], history["content_end"]
        if any(
            match.start() < start or match.end() > end for match in revision_markers
        ):
            raise KnowledgeError("revision marker is outside the history region")
    if "history" in blocks:
        _revision_entries(blocks["history"]["content"])
    return blocks


def managed_blocks(text: str) -> dict[str, dict[str, Any]]:
    return {
        name: {
            "start": block["start"],
            "end": block["end"],
            "content": block["content"],
        }
        for name, block in _managed_regions(text).items()
    }


def replace_managed(text: str, name: str, content: str) -> str:
    if name not in MANAGED_NAMES:
        raise KnowledgeError(f"unknown managed region: {name}")
    if not isinstance(content, str):
        raise TypeError("managed content must be text")
    blocks = _managed_regions(text)
    if name not in blocks:
        raise KnowledgeError(f"managed region is missing: {name}")
    block = blocks[name]
    return text[: block["content_start"]] + content + text[block["content_end"] :]


def _byte_offset(text: str, char_offset: int) -> int:
    return len(text[:char_offset].encode("utf-8"))


def _role_for(relative: str, note_type: str | None, heading_path: list[str]) -> str:
    path = relative.casefold()
    normalized = [item.casefold().strip() for item in heading_path]
    if path.startswith(ACE_PATHS["efforts"].casefold() + "/") and any(
        item
        in {
            "tracking",
            "project tracking",
            "tracking record",
            "project tracking record",
        }
        for item in normalized
    ):
        return "operational"
    if path.startswith(ACE_PATHS["daily"].casefold() + "/") and any(
        item == "sessions"
        or item == "workflow insights"
        or item.startswith(("github - ", "errors - ", "slack - "))
        for item in normalized
    ):
        return "operational"
    if path.startswith(ACE_PATHS["daily"].casefold() + "/") and any(
        item
        in {
            "workflow insights",
            "github",
            "errors",
            "sessions",
            "statistics",
            "daily run",
        }
        for item in normalized
    ):
        return "operational"
    if any(
        item
        in {
            "source",
            "original source",
            "source text",
            "transcript",
            "original article",
            "evidence",
        }
        for item in normalized
    ):
        return "source"
    if note_type in {"index", "moc"} or any(
        item in {"contents", "navigation", "related", "reading order", "see also"}
        for item in normalized
    ):
        return "navigation"
    if path.startswith(ACE_PATHS["sources"].casefold() + "/"):
        return (
            "source"
            if any(
                item in {"source", "original source", "source text", "transcript"}
                for item in normalized
            )
            else "authored"
        )
    return "authored"


def _managed_section_rows(
    text: str, blocks: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name, block in blocks.items():
        if name == "history":
            for revision in _revision_entries(block["content"]):
                start = block["content_start"] + revision["start"]
                end = block["content_start"] + revision["end"]
                raw = text[start:end]
                rows.append(
                    {
                        "locator": {"kind": "history", "revision_id": revision["id"]},
                        "text": raw,
                        "section_sha256": _hash_text(raw),
                        "start_byte": _byte_offset(text, start),
                        "end_byte": _byte_offset(text, end),
                        "role": "history",
                        "heading": "",
                    }
                )
            continue
        start = block["content_start"]
        end = block["content_end"]
        value = text[start:end]
        rows.append(
            {
                "locator": {"kind": "managed", "name": name},
                "text": value,
                "section_sha256": _hash_text(value),
                "start_byte": _byte_offset(text, start),
                "end_byte": _byte_offset(text, end),
                "role": "summary" if name == "current" else "navigation",
                "heading": "",
            }
        )
    return rows


def sections(relative: str, text: str) -> list[dict[str, Any]]:
    """Authored/owned section rows of one note. Pure in (relative, text), so repeated calls (inventory, every
    SourceRef of the same note) reuse one parse; callers receive independent copies."""
    return copy.deepcopy(_sections_cached(relative, text))


@functools.lru_cache(maxsize=_NOTE_CACHE)
def _sections_cached(relative: str, text: str) -> list[dict[str, Any]]:
    path = _safe_relative(relative)
    allowed, _reason = eligibility(path, text)
    if not allowed:
        return []
    metadata, body = parse_note(text)
    note_type = metadata.get("type") if isinstance(metadata, dict) else None
    blocks = _managed_regions(text)
    fm_span = _frontmatter_span(text)
    body_start = fm_span[2] if fm_span else 0

    excluded: list[tuple[int, int, str]] = []
    for block in blocks.values():
        excluded.append(
            (block["start"] - body_start, block["end"] - body_start, "managed")
        )
    excluded.extend(_sealed_ranges(text))
    for start, end, _label in _tracking_ranges(path, body, text):
        excluded.append((body_start + start, body_start + end, "tracking"))
    # Convert absolute sealed spans to body-relative positions where they intersect the body.
    normalized_excluded: list[tuple[int, int, str]] = []
    for start, end, label in excluded:
        if label == "managed":
            if end <= 0 or start >= len(body):
                continue
            normalized_excluded.append((max(0, start), min(len(body), end), label))
        else:
            if end <= body_start:
                continue
            normalized_excluded.append(
                (max(0, start - body_start), min(len(body), end - body_start), label)
            )

    masked = _mask_ranges(body, normalized_excluded)
    tokens = _MARKDOWN.parse(masked)
    line_starts = _line_starts(body)
    heading_tokens: list[tuple[int, int, str]] = []
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or not token.map:
            continue
        inline = tokens[index + 1] if index + 1 < len(tokens) else None
        heading_tokens.append((token.map[0], int(token.tag[1:]), _heading_text(inline)))

    segments: list[tuple[int, int, list[str], int, str]] = []
    if heading_tokens and heading_tokens[0][0] > 0:
        segments.append((0, heading_tokens[0][0], [], 1, ""))
    elif not heading_tokens and body:
        segments.append((0, len(line_starts), [], 1, ""))

    stack: list[tuple[int, str]] = []
    occurrences: dict[tuple[str, ...], int] = {}
    for index, (line, level, heading) in enumerate(heading_tokens):
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, heading))
        heading_path = [title for _depth, title in stack]
        path_key = tuple(heading_path)
        occurrence = occurrences.get(path_key, 0) + 1
        occurrences[path_key] = occurrence
        end_line = (
            heading_tokens[index + 1][0]
            if index + 1 < len(heading_tokens)
            else len(line_starts)
        )
        segments.append((line, end_line, heading_path, occurrence, heading))

    rows: list[dict[str, Any]] = []
    for start_line, end_line, heading_path, occurrence, heading in segments:
        if end_line <= start_line:
            continue
        start_char, end_char = _char_range_for_token(
            body, line_starts, start_line, end_line
        )
        pieces = [(start_char, end_char)]
        for excluded_start, excluded_end, _label in normalized_excluded:
            next_pieces: list[tuple[int, int]] = []
            for piece_start, piece_end in pieces:
                if excluded_end <= piece_start or excluded_start >= piece_end:
                    next_pieces.append((piece_start, piece_end))
                    continue
                if piece_start < excluded_start:
                    next_pieces.append((piece_start, excluded_start))
                if excluded_end < piece_end:
                    next_pieces.append((excluded_end, piece_end))
            pieces = next_pieces
        part = 0
        for piece_start, piece_end in pieces:
            raw = body[piece_start:piece_end]
            if not raw.strip():
                continue
            part += 1
            role = _role_for(path, note_type, heading_path)
            if role == "operational" and any(
                item.casefold().strip()
                in {
                    "tracking",
                    "project tracking",
                    "tracking record",
                    "project tracking record",
                }
                for item in heading_path
            ):
                continue
            rows.append(
                {
                    "locator": {
                        "kind": "authored-section",
                        "headings": heading_path,
                        "occurrence": occurrence,
                        "part": part,
                    },
                    "text": raw,
                    "section_sha256": _hash_text(raw),
                    "start_byte": _byte_offset(text, body_start + piece_start),
                    "end_byte": _byte_offset(text, body_start + piece_end),
                    "role": role,
                    "heading": heading,
                }
            )
    rows.extend(_managed_section_rows(text, blocks))
    rows.sort(key=lambda row: (row["start_byte"], row["end_byte"], row["role"]))
    return rows


_WIKILINK_IN_HEADING = re.compile(r"!?\[\[([^\[\]\n|]*)(?:\|([^\[\]\n]*))?\]\]")


def _anchor_key(value: str) -> str:
    """Matching key for heading anchors: NFC, casefolded, with wikilinks reduced to their visible
    label ([[X]] -> X, [[X|Y]] -> Y). Identity strings themselves are never rewritten; only comparisons."""
    reduced = _WIKILINK_IN_HEADING.sub(
        lambda match: match.group(2) if match.group(2) is not None else match.group(1),
        value,
    )
    return unicodedata.normalize("NFC", reduced).strip().casefold()


def _projection_destination(
    relative: str, value: str, targets: dict[str, Any]
) -> tuple[bool, str | None, str | None]:
    allowed, path, anchor, _reason = _projection_destination_detail(relative, value, targets)
    return allowed, path, anchor


def _projection_destination_detail(
    relative: str, value: str, targets: dict[str, Any]
) -> tuple[bool, str | None, str | None, str | None]:
    """_projection_destination plus a denial reason. ``unresolved`` means only that a plain, admitted-looking
    relative name matched no admitted note (a dangling link); every other denial is a hard denial."""
    decoded = unquote(html.unescape(value)).strip()
    if not content_eligibility(decoded)[0]:
        return False, None, None, "ineligible"
    try:
        parsed = urlsplit(decoded)
    except ValueError:
        return False, None, None, "unparseable"
    if parsed.scheme:
        allowed = parsed.scheme.casefold() in {"http", "https", "mailto"}
        if parsed.scheme.casefold() in {"http", "https"}:
            allowed = (
                allowed
                and bool(parsed.hostname)
                and not parsed.username
                and not parsed.password
            )
        return bool(allowed), None, None, None if allowed else "scheme"
    if parsed.netloc or parsed.query:
        return False, None, None, "netloc-or-query"
    raw = parsed.path
    anchor = parsed.fragment or None
    if anchor and anchor.startswith("^"):
        return False, None, None, "block-anchor"
    candidates: set[str] = set()
    if not raw:
        candidates.add(relative)
    else:
        variants = [raw]
        if Path(raw).suffix.casefold() not in MEDIA_EXTENSIONS:
            variants.append(raw + ".md")
        for variant in variants:
            for candidate in (
                posixpath.normpath(variant.lstrip("/")),
                posixpath.normpath(
                    posixpath.join(posixpath.dirname(relative), variant)
                ),
            ):
                denial = _path_denial(candidate)
                if denial not in {None, "unsafe-path", "unsupported-media"}:
                    return False, None, None, "path-denied"
                if denial is None and candidate in targets:
                    candidates.add(candidate)
        if not candidates and "/" not in raw and "\\" not in raw:
            key = unicodedata.normalize("NFC", raw).casefold()
            candidates.update(_target_names(targets).get(key, ()))
    if len(candidates) != 1:
        return False, None, None, "unresolved" if not candidates else "ambiguous"
    path = next(iter(candidates))
    if anchor:
        key = _anchor_key(anchor)
        if not any(
            _anchor_key(item) == key
            for item in targets[path]["visible_anchors"]
        ):
            return False, None, None, "anchor-unavailable"
    return True, path, anchor, None


def _projection_inline_safe(relative: str, token: Any, targets: dict[str, Any]) -> bool:
    if token.type == "html_inline":
        return False
    if not content_eligibility(html.unescape(token.content))[0]:
        return False
    if not content_eligibility(html.unescape(token.attrGet("title") or ""))[0]:
        return False
    if token.type in {"knowledge_wiki", "link_open", "image"}:
        attribute = (
            "target"
            if token.type == "knowledge_wiki"
            else "src"
            if token.type == "image"
            else "href"
        )
        if not _projection_destination(
            relative, token.attrGet(attribute) or "", targets
        )[0]:
            return False
    return all(
        _projection_inline_safe(relative, child, targets)
        for child in token.children or []
    )


def _projection_source_span(
    content: str, span: list[int], raw: str, start: int
) -> tuple[int, int] | None:
    normalized: list[str] = []
    positions: list[int] = []
    cursor = 0
    while cursor < len(raw):
        positions.append(cursor)
        if raw.startswith("\r\n", cursor):
            normalized.append("\n")
            cursor += 2
        else:
            normalized.append("\n" if raw[cursor] == "\r" else raw[cursor])
            cursor += 1
    positions.append(len(raw))
    source = "".join(normalized)
    offset = source.find(content)
    if offset < 0:
        # A blockquote or callout paragraph's inline content has its "> " line prefixes stripped, so map it
        # against the raw lines with those prefixes removed (2026-10-25: every compiled topic summary callout
        # with a [[link]] made its section partial and blocked the nightly compile).
        kept: list[str] = []
        kept_positions: list[int] = []
        line_start = True
        index = 0
        while index < len(source):
            if line_start:
                prefix = _BLOCKQUOTE_PREFIX.match(source, index)
                if prefix is not None and prefix.end() > index:
                    index = prefix.end()
                    line_start = False
                    continue
            kept.append(source[index])
            kept_positions.append(positions[index])
            line_start = source[index] == "\n"
            index += 1
        kept_positions.append(positions[len(source)])
        stripped = "".join(kept)
        offset = stripped.find(content)
        if offset < 0 or stripped.find(content, offset + 1) >= 0:
            return None
        first, last = span
        if not 0 <= first < last <= len(content):
            return None
        return start + kept_positions[offset + first], start + kept_positions[offset + last]
    if source.find(content, offset + 1) >= 0:
        return None
    first, last = span
    if not 0 <= first < last <= len(content):
        return None
    return start + positions[offset + first], start + positions[offset + last]


# The last validated targets (a private deep copy) and their admitted subset. A corpus projection passes the
# same corpus-wide targets for every note, so revalidating them per note made projection quadratic.
_ADMITTED_TARGETS: tuple[dict[str, Any], dict[str, Any]] | None = None


# The last targets mapping seen by name resolution and its NFC-casefolded name -> paths index. Keyed on the
# mapping object (and checked for equality), so a mutated or different mapping is reindexed.
_TARGET_NAMES: tuple[dict[str, Any], dict[str, Any], dict[str, tuple[str, ...]]] | None = None


def _target_names(targets: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    global _TARGET_NAMES
    cached = _TARGET_NAMES
    if cached is not None and cached[0] is targets and cached[1] == targets:
        return cached[2]
    names: dict[str, list[str]] = {}
    for path, target in targets.items():
        for name in dict.fromkeys(unicodedata.normalize("NFC", name).casefold() for name in target["names"]):
            names.setdefault(name, []).append(path)
    index = {name: tuple(paths) for name, paths in names.items()}
    _TARGET_NAMES = (targets, copy.deepcopy(targets), index)
    return index


def _admit_targets(targets: Any) -> dict[str, Any]:
    """Validate projection targets and keep those whose path and names are admitted. Equal targets reuse the
    previous result; callers only read it."""
    global _ADMITTED_TARGETS
    if not isinstance(targets, dict):
        raise KnowledgeError("projection targets must be a mapping")
    cached = _ADMITTED_TARGETS
    if cached is not None and cached[0] == targets:
        return cached[1]
    admitted: dict[str, Any] = {}
    for path, target in targets.items():
        if not isinstance(target, dict) or set(target) != {"names", "visible_anchors"}:
            raise KnowledgeError("invalid projection target structure")
        if any(
            not isinstance(target[key], list)
            or any(not isinstance(item, str) for item in target[key])
            for key in ("names", "visible_anchors")
        ):
            raise KnowledgeError("invalid projection target names or anchors")
        if _path_denial(path) is None and all(
            content_eligibility(name)[0] for name in target["names"]
        ):
            admitted[path] = target
    snapshot = copy.deepcopy(targets)
    admitted = {path: snapshot[path] for path in admitted}
    _ADMITTED_TARGETS = (snapshot, admitted)
    return admitted


def project_document(
    relative: str, text: str, targets: dict[str, Any], *, history_context: Any = None
) -> dict[str, Any]:
    """Project visible source spans once, retaining original evidence identities."""
    _safe_relative(relative)
    allowed, reason = eligibility(relative, text)
    if not allowed:
        return _denied_projection(reason)
    return _project_admitted(relative, text, _admit_targets(targets), history_context)


def _denied_projection(reason: str) -> dict[str, Any]:
    return {
        "sections": [],
        "links": [],
        "assets": [],
        "omitted": [{"reason": reason, "line_start": 1, "line_end": 1}],
    }


def _project_admitted(relative: str, text: str, admitted: dict[str, Any], history_context: Any = None) -> dict[str, Any]:
    """project_document's body for already validated and admitted targets."""
    metadata, _body = parse_note(text)
    offsets = [0]
    for character in text:
        offsets.append(offsets[-1] + len(character.encode("utf-8")))
    line_starts = _line_starts(text)
    rows = sections(relative, text)
    omitted: list[dict[str, Any]] = []
    if isinstance(metadata, dict) and metadata.get("type") == "topic":
        blocks = managed_blocks(text)
        history = blocks.get("history", {}).get("content", "")
        bindings = metadata.get("history_bindings", {})
        history_refs = {}
        for revision in _revision_entries(history):
            try:
                history_refs[revision["id"]] = _history_binding_refs(revision, history, bindings)
            except (KnowledgeError, AttributeError, TypeError):
                history_refs[revision["id"]] = None
        visible_rows = []
        for row in rows:
            locator = row["locator"]
            refs = None
            has_provenance = False
            if (
                locator.get("kind") == "managed"
                and locator.get("name") == "current"
            ):
                refs = metadata.get("compiled_from")
                has_provenance = "compiled_from" in metadata
            elif locator.get("kind") == "history":
                revision_id = locator.get("revision_id")
                has_provenance = revision_id in history_refs
                refs = history_refs.get(revision_id)
            if has_provenance:
                omission_reason = "source-excluded"
                try:
                    admitted_refs = isinstance(refs, list) and all(
                        source_ref_admitted(ref, admitted) for ref in refs
                    )
                    if locator.get("kind") == "history" and refs:
                        # Only checked, lease-bound index context can establish the full live closure.
                        if admitted_refs and isinstance(history_context, dict):
                            # A caller that holds the vault fixed passes `verdicts` to reuse each binding's
                            # verdict; every check re-resolves the whole vault.
                            verdicts = history_context.get("verdicts")
                            key = json.dumps([bindings[revision_id], refs], sort_keys=True, default=str)
                            if verdicts is None or key not in verdicts:
                                failure = history_context["index"].verify_history_binding(
                                    history_context["connection"], lease=history_context["lease"],
                                    binding=bindings[revision_id], refs=refs, core=sys.modules[__name__],
                                )
                                if verdicts is not None:
                                    verdicts[key] = failure
                            else:
                                failure = verdicts[key]
                            admitted_refs = failure is None
                            if failure == "native-unbound":
                                omission_reason = failure
                        else:
                            admitted_refs = False
                except (KnowledgeError, KeyError, AttributeError, TypeError):
                    admitted_refs = False
                if not admitted_refs:
                    first = bisect.bisect_left(offsets, row["start_byte"])
                    last = bisect.bisect_left(offsets, row["end_byte"])
                    omitted.append(
                        {
                            "reason": omission_reason,
                            "line_start": bisect.bisect_right(line_starts, first),
                            "line_end": bisect.bisect_right(
                                line_starts, max(first, last - 1)
                            ),
                        }
                    )
                    continue
            visible_rows.append(row)
        rows = visible_rows
    ranges: list[tuple[int, int, dict[str, Any]]] = []
    visible = [character if character in "\r\n" else " " for character in text]
    for row in rows:
        first = bisect.bisect_left(offsets, row["start_byte"])
        last = bisect.bisect_left(offsets, row["end_byte"])
        if (
            offsets[first] != row["start_byte"]
            or offsets[last] != row["end_byte"]
            or text[first:last] != row["text"]
        ):
            raise KnowledgeError("projection source span is unavailable")
        visible[first:last] = text[first:last]
        ranges.append((first, last, row))
    for index, line in enumerate(text.splitlines(keepends=True)):
        if _REVISION_META.fullmatch(line.rstrip("\r\n")):
            first = line_starts[index]
            visible[first : first + len(line)] = [
                character if character in "\r\n" else " " for character in line
            ]
    context = "".join(visible)
    if (
        not content_eligibility(context)[0]
        or not content_eligibility(
            json.dumps(metadata, default=str, ensure_ascii=False)
        )[0]
    ):
        return {
            "sections": [],
            "links": [],
            "assets": [],
            "omitted": [
                {
                    "reason": "sensitive-content",
                    "line_start": 1,
                    "line_end": len(line_starts),
                }
            ],
        }
    environment: dict[str, Any] = {"_knowledge_projection": True}
    tokens = _PROJECTION_MARKDOWN.parse(context, environment)
    removals: list[tuple[int, int, str]] = []
    failed: list[tuple[int, int, str]] = []
    events: list[tuple[int, int, str, str | None, str]] = []
    unsafe_headings: set[str] = set()

    def block_range(token: Any) -> tuple[int, int]:
        return _char_range_for_token(context, line_starts, token.map[0], token.map[1])

    def hide_heading(first: int, last: int) -> None:
        for start, _end, row in ranges:
            if first <= start < last and row["locator"]["kind"] == "authored-section":
                unsafe_headings.add(row["heading"])

    definitions = list(environment.get("references", {}).values())
    duplicates = environment.get("duplicate_refs", [])
    for duplicate in duplicates:
        original = environment.get("references", {}).get(duplicate["label"])
        if original and (original["href"], original["title"]) != (
            duplicate["href"],
            duplicate["title"],
        ):
            raise KnowledgeError("ambiguous projection reference definitions")
    for definition in definitions + duplicates:
        allowed, _path, _anchor = _projection_destination(
            relative, definition["href"], admitted
        )
        if (
            not allowed
            or not content_eligibility(html.unescape(definition["title"]))[0]
        ):
            first, last = _char_range_for_token(
                context, line_starts, *definition["map"]
            )
            removals.append((first, last, "denied-reference-definition"))

    for index, token in enumerate(tokens):
        if not token.map:
            continue
        if token.type == "html_block":
            first, last = block_range(token)
            failed.append((first, last, "unsupported-active-html"))
            continue
        if token.type != "inline":
            continue
        first, last = block_range(token)
        heading = index > 0 and tokens[index - 1].type == "heading_open"
        if any(child.type == "html_inline" for child in token.children or []):
            failed.append((first, last, "unsupported-active-html"))
            if heading:
                hide_heading(first, last)
            continue
        for child in token.children or []:
            if child.type not in {"knowledge_wiki", "link_open", "image"}:
                continue
            span = child.meta.get("knowledge_span")
            if not span:
                failed.append((first, last, "unavailable-inline-source-span"))
                continue
            source_span = _projection_source_span(
                token.content, span, context[first:last], first
            )
            if child.type == "knowledge_wiki":
                destination, kind = child.attrGet("target"), child.attrGet("kind")
            else:
                destination = child.attrGet("src" if child.type == "image" else "href")
                kind = "embed" if child.type == "image" else "link"
            allowed, path, anchor, denial = _projection_destination_detail(
                relative, destination or "", admitted
            )
            if not allowed or not _projection_inline_safe(relative, child, admitted):
                if source_span is None:
                    failed.append((first, last, "unavailable-inline-source-span"))
                else:
                    removals.append((*source_span, "denied-reference"))
                dangling_wiki = (
                    child.type == "knowledge_wiki"
                    and kind == "link"
                    and denial == "unresolved"
                    and source_span is not None
                    and content_eligibility(html.unescape(child.content or ""))[0]
                )
                if heading and not dangling_wiki:
                    hide_heading(first, last)
            elif path is not None:
                if source_span is None:
                    failed.append((first, last, "unavailable-inline-source-span"))
                else:
                    events.append((*source_span, path, anchor, kind))

    output: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    assets: set[str] = set()
    reference_definitions = sorted(
        (label, definition["href"], definition["title"])
        for label, definition in environment.get("references", {}).items()
    )
    for first, last, reason in removals + failed:
        if reason in {
            "denied-reference-definition",
            "unsupported-active-html",
            "unavailable-inline-source-span",
        }:
            visible[first:last] = [
                character if character in "\r\n" else " "
                for character in context[first:last]
            ]
    context = "".join(visible)
    for first, last, reason in removals + failed:
        omitted.append(
            {
                "reason": reason,
                "line_start": bisect.bisect_right(line_starts, first),
                "line_end": bisect.bisect_right(line_starts, max(first, last - 1)),
            }
        )
    for first, last, row in ranges:
        if any(
            heading in unsafe_headings for heading in row["locator"].get("headings", [])
        ):
            omitted.append(
                {
                    "reason": "denied-heading-identity",
                    "line_start": bisect.bisect_right(line_starts, first),
                    "line_end": bisect.bisect_right(line_starts, max(first, last - 1)),
                }
            )
            continue
        projected = dict(row)
        unit_edges = sorted(
            {
                (path, anchor or "", kind)
                for start, end, path, anchor, kind in events
                if first <= start < end <= last
            }
        )
        reference_context = {"definitions": reference_definitions, "links": unit_edges}
        projected["reference_context_sha256"] = hash_bytes(
            json.dumps(
                reference_context,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        affected = [
            (max(first, start), min(last, end))
            for start, end, reason in removals
            if start < last and first < end and reason != "denied-reference-definition"
        ]
        definition_changed = any(
            start < last and first < end and reason == "denied-reference-definition"
            for start, end, reason in removals
        )
        failed_spans = [
            (max(first, start), min(last, end))
            for start, end, _reason in failed
            if start < last and first < end
        ]
        if any(start <= first and last <= end for start, end, _reason in failed):
            projected["text"] = ""
            projected["projection_status"] = "failed"
        else:
            merged: list[list[int]] = []
            for start, end in sorted(affected):
                if merged and start <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], end)
                else:
                    merged.append([start, end])
            cursor, pieces = first, []
            for start, end in merged:
                pieces.extend((context[cursor:start], "(reference omitted)"))
                cursor = end
            pieces.append(context[cursor:last])
            projected["text"] = "".join(pieces)
            projected["projection_status"] = (
                "partial"
                if merged or definition_changed or failed_spans
                else "complete"
            )
            if failed_spans and not projected["text"].strip():
                projected["text"] = ""
                projected["projection_status"] = "failed"
            for start, end, path, anchor, kind in events:
                if first <= start < end <= last and not any(
                    left < end and start < right
                    for left, right in affected + failed_spans
                ):
                    links.append(
                        {
                            "source_locator": row["locator"],
                            "target": path,
                            "anchor": anchor,
                            "kind": kind,
                        }
                    )
                    if kind == "embed" and Path(path).suffix.casefold() != ".md":
                        assets.add(path)
        output.append(projected)
    unique_omitted = {
        (item["reason"], item["line_start"], item["line_end"]): item for item in omitted
    }
    unique_links = {
        (
            json.dumps(item["source_locator"], ensure_ascii=False, sort_keys=True),
            item["target"],
            item["anchor"],
            item["kind"],
        ): item
        for item in links
    }
    return {
        "sections": output,
        "links": list(unique_links.values()),
        "assets": sorted(assets),
        "omitted": list(unique_omitted.values()),
    }


def source_ref_admitted(ref: dict[str, Any], targets: dict[str, Any]) -> bool:
    if not _valid_source_ref(ref):
        raise KnowledgeError("source reference is invalid")
    path = ref["path"]
    if path is not None:
        if _path_denial(path) is not None or path not in targets:
            return False
        anchors = {_anchor_key(item) for item in targets[path]["visible_anchors"]}
        if any(
            _anchor_key(item) not in anchors
            for item in ref["locator"].get("headings", [])
        ):
            return False
    for url in ref["urls"]:
        allowed, destination, _anchor = _projection_destination(
            path or "", url, targets
        )
        if not allowed or destination is not None:
            return False
    return True


def project_metadata(
    relative: str, metadata: dict[str, Any], targets: dict[str, Any]
) -> dict[str, Any]:
    """Project display metadata without rewriting admitted identities or SourceRefs."""
    if not isinstance(metadata, dict):
        raise KnowledgeError("metadata projection requires a mapping")
    prefix = "# Metadata\n\n"
    project_document(relative, prefix, targets)
    admitted_targets = _admit_targets(targets)   # validated once, reused for every metadata value
    omitted = object()

    def project(value: Any, field: str) -> Any:
        if isinstance(value, dict) and _valid_source_ref(value):
            if not source_ref_admitted(value, targets):
                return omitted
            return dict(value)
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise KnowledgeError("metadata projection requires text keys")
                if project(key, "") != key:
                    continue
                projected = project(item, key)
                if projected is not omitted:
                    result[key] = projected
            return result
        if isinstance(value, list):
            result = []
            for item in value:
                projected = project(item, field)
                if projected is not omitted:
                    result.append(projected)
            return result
        if not isinstance(value, str):
            return value
        allowed, reason = eligibility(relative, prefix + value)
        projection = (
            _project_admitted(relative, prefix + value, admitted_targets)
            if allowed
            else _denied_projection(reason)
        )
        if projection["omitted"] or any(
            row["projection_status"] != "complete" for row in projection["sections"]
        ):
            if field in {"title", "aliases"}:
                raise KnowledgeError("metadata identity is not publishable")
            return omitted
        projected = "".join(row["text"] for row in projection["sections"])
        if projected != prefix + value:
            if field in {"title", "aliases"}:
                raise KnowledgeError("metadata identity is not publishable")
            return omitted
        if field in {"links", "urls", "source", "mocs", "projects"}:
            tokens = _PROJECTION_MARKDOWN.parseInline(
                value, {"_knowledge_projection": True}
            )
            references = any(
                child.type in {"knowledge_wiki", "link_open", "image"}
                for token in tokens
                for child in token.children or []
            )
            plain_source = field == "source" and not any(
                character in value for character in "/:#"
            )
            if (
                not references
                and not plain_source
                and not _projection_destination(relative, value, targets)[0]
            ):
                return omitted
        elif any(character in value for character in "/\\") and _path_denial(value) in {
            "protected-path",
            "sensitive-name",
            "sealed-daily-runs",
            "sealed-daily-logs",
            "sealed-project-records",
        }:
            if field in {"title", "aliases"}:
                raise KnowledgeError("metadata identity is not publishable")
            return omitted
        return value

    return project({key: value for key, value in metadata.items() if key != "history_bindings"}, "")


def _utc_now() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _safe_path(
    root: str | os.PathLike[str], relative: str, *, for_write: bool = False
) -> str:
    relative = _safe_relative(relative)
    root_abs = os.path.realpath(os.fspath(root))
    path = os.path.abspath(os.path.join(root_abs, *relative.split("/")))
    if os.path.commonpath([root_abs, path]) != root_abs:
        raise KnowledgeError(f"path escapes vault: {relative}")
    cursor = root_abs
    for part in relative.split("/"):
        cursor = os.path.join(cursor, part)
        if not os.path.lexists(cursor):
            continue
        if os.path.islink(cursor):
            target = os.path.realpath(cursor)
            if os.path.commonpath([root_abs, target]) != root_abs:
                raise KnowledgeError(f"symlink escapes vault: {relative}")
            if for_write:
                raise KnowledgeError(f"writes through symlinks are denied: {relative}")
    return path


def _reject_symlink_path(root: str | os.PathLike[str], relative: str) -> None:
    cursor = os.path.realpath(os.fspath(root))
    for part in _safe_relative(relative).split("/"):
        cursor = os.path.join(cursor, part)
        if os.path.islink(cursor):
            raise KnowledgeError(
                f"symlink paths are not valid source identities: {relative}"
            )


def _is_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX_256.fullmatch(value))


def _urls(text: str) -> list[str]:
    return sorted(set(match.rstrip(".,;:!?)\"'") for match in _URL_RE.findall(text)))


def _date_string(value: Any) -> str | None:
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value.strip()).isoformat()
        except ValueError:
            return None
    return None


def _docx_blocks(document: Any) -> tuple[list[tuple[str, str]], int, int]:
    blocks: list[tuple[str, str]] = []
    paragraphs = tables = 0
    for item in document.iter_inner_content():
        if hasattr(item, "rows"):
            tables += 1
            value = "\n".join(
                " | ".join(cell.text for cell in row.cells) for row in item.rows
            )
            blocks.append(("table", value))
        else:
            paragraphs += 1
            blocks.append(("paragraph", item.text))
    return blocks, paragraphs, tables


def _attachment_evidence(
    relative: str, raw: bytes, locator: dict[str, Any]
) -> tuple[str, str, str | None]:
    suffix = Path(relative).suffix.casefold()
    if suffix == ".txt":
        if locator.get("kind") != "text-lines":
            raise KnowledgeError("TXT evidence requires a text-lines locator")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise KnowledgeError(
                f"TXT source is not UTF-8: UnicodeDecodeError at byte {exc.start}"
            ) from None
        start, end = locator.get("start"), locator.get("end")
        lines = text.splitlines(keepends=True)
        if (
            not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(end, int)
            or isinstance(end, bool)
            or start < 1
            or end < start
            or end > len(lines)
        ):
            raise KnowledgeError("TXT line locator is out of range")
        evidence = "".join(lines[start - 1 : end])
        if not evidence.strip():
            raise KnowledgeError("TXT line range has no extractable text")
        return evidence, "utf-8-lines/1", None
    if suffix == ".pdf":
        if locator.get("kind") != "pdf-page":
            raise KnowledgeError("PDF evidence requires a pdf-page locator")
        page_number = locator.get("page")
        if (
            not isinstance(page_number, int)
            or isinstance(page_number, bool)
            or page_number < 1
        ):
            raise KnowledgeError("PDF page number must be 1-based")
        try:
            pages, created, encrypted = _pdf_pages(hash_bytes(raw), raw)
            if encrypted:
                raise KnowledgeError("encrypted PDF is not available as text evidence")
            if page_number > len(pages):
                raise KnowledgeError("PDF page locator is out of range")
            text = pages[page_number - 1]
            if not isinstance(text, str) or not text.strip():
                raise KnowledgeError("PDF page has no extractable text")
            return text, "pypdf/6.7.3", created
        except KnowledgeError:
            raise
        except Exception as exc:
            raise KnowledgeError(
                f"PDF page extraction failed: {type(exc).__name__}"
            ) from None
    if suffix == ".docx":
        if locator.get("kind") != "docx-block":
            raise KnowledgeError("DOCX evidence requires a docx-block locator")
        block_number = locator.get("index")
        if (
            not isinstance(block_number, int)
            or isinstance(block_number, bool)
            or block_number < 1
        ):
            raise KnowledgeError("DOCX block index must be 1-based")
        try:
            from docx import Document

            document = Document(BytesIO(raw))
            blocks, _paragraphs, _tables = _docx_blocks(document)
            if block_number > len(blocks):
                raise KnowledgeError("DOCX block locator is out of range")
            text = blocks[block_number - 1][1]
            if not text.strip():
                raise KnowledgeError("DOCX block has no extractable text")
            created = getattr(document.core_properties, "created", None)
            return text, "python-docx/1.2.0", _date_string(created)
        except KnowledgeError:
            raise
        except Exception as exc:
            raise KnowledgeError(
                f"DOCX block extraction failed: {type(exc).__name__}"
            ) from None
    raise KnowledgeError("only Markdown, PDF, DOCX, and TXT expose text SourceRefs")


@functools.lru_cache(maxsize=16)
def _pdf_pages(digest: str, raw: bytes) -> tuple[tuple[str | None, ...], str | None, bool]:
    """(page texts or None for a failed page, creation date, encrypted) for one PDF, cached by content hash so a
    PDF is extracted once per process however many page SourceRefs and coverage checks need it."""
    del digest
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(raw), strict=True)
    if reader.is_encrypted:
        return (), None, True
    pages: list[str | None] = []
    for page in reader.pages:
        try:
            value = page.extract_text()
        except Exception:
            value = None
        pages.append(value if isinstance(value, str) else None)
    created = _date_string(getattr(reader.metadata, "creation_date", None)) if reader.metadata else None
    return tuple(pages), created, False


def make_source_ref(
    root: str | os.PathLike[str], path: str, locator: dict[str, Any]
) -> dict[str, Any]:
    relative = _safe_relative(path)
    absolute = _safe_path(root, relative)
    _reject_symlink_path(root, relative)
    try:
        raw = Path(absolute).read_bytes()
    except OSError as exc:
        raise KnowledgeError(f"cannot read source {relative}: {exc}") from exc
    suffix = Path(relative).suffix.casefold()
    text: str | None = None
    metadata: dict[str, Any] | None = None
    published_at: str | None = None
    parser: str | None = None
    if suffix == ".md":
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise KnowledgeError(f"Markdown source is not UTF-8: {relative}") from exc
    eligible, reason = eligibility(relative, text)
    if not eligible:
        raise KnowledgeError(f"source is excluded: {relative}: {reason}")
    if not isinstance(locator, dict):
        raise KnowledgeError("locator must be a mapping")

    if suffix == ".md":
        metadata, _body = parse_note(text or "")
        if locator.get("kind") == "whole":
            blocks = _managed_regions(text or "")
            rows = sections(relative, text or "")
            _metadata, body = parse_note(text or "")
            note_type = metadata.get("type") if isinstance(metadata, dict) else None
            if blocks or note_type in {
                "topic",
                "moc",
                "index",
                "daily",
                "weekly",
                "project",
                "area",
            }:
                raise KnowledgeError(
                    "whole-note evidence is forbidden for mixed-owner documents"
                )
            if _sealed_ranges(text or "") or any(
                row["role"] not in {"authored", "source"} for row in rows
            ):
                raise KnowledgeError(
                    "whole-note evidence is not entirely authored/source content"
                )
            evidence = body
            section_hash = _hash_text(evidence)
        elif locator.get("kind") == "authored-section":
            matches = [
                row
                for row in sections(relative, text or "")
                if row["locator"] == locator
            ]
            if len(matches) != 1:
                raise KnowledgeError("authored section locator is missing or ambiguous")
            row = matches[0]
            if row["role"] not in {"authored", "source"}:
                raise KnowledgeError(
                    f"section role {row['role']} is not primary evidence"
                )
            evidence = row["text"]
            section_hash = row["section_sha256"]
        else:
            raise KnowledgeError(
                "Markdown source locator must be whole or authored-section"
            )
        parser = "markdown-it-py/4.2.0"
        published_at = (
            _date_string(metadata.get("date")) if isinstance(metadata, dict) else None
        )
    else:
        if locator.get("kind") == "whole":
            raise KnowledgeError("whole-file evidence is only allowed for Markdown")
        evidence, parser, published_at = _attachment_evidence(relative, raw, locator)
        section_hash = _hash_text(evidence)

    return {
        "document_id": f"vault:{relative}",
        "path": relative,
        "locator": locator,
        "file_sha256": hash_bytes(raw),
        "section_sha256": section_hash,
        "parser": parser,
        "urls": _urls(evidence),
        "published_at": published_at,
        "observed_at": _utc_now(),
    }


def _normalize_locator(locator: Any) -> str:
    return json.dumps(
        locator, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def resolve_source_ref(
    root: str | os.PathLike[str],
    ref: dict[str, Any],
    native_records: dict[str, Any] | list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not isinstance(ref, dict) or not _valid_source_ref(ref):
        raise KnowledgeError("SourceRef is malformed")
    if ref.get("path") is None:
        records: dict[str, Any]
        if isinstance(native_records, dict):
            records = native_records
        elif isinstance(native_records, list):
            records = {
                row.get("document_id"): row
                for row in native_records
                if isinstance(row, dict)
            }
        else:
            records = {}
        record = records.get(ref["document_id"])
        if record is None:
            return {
                "resolution": "revision-unavailable",
                "text": None,
                "section_sha256": ref["section_sha256"],
            }
        text = record.get("text") if isinstance(record, dict) else None
        observed_hash = (
            record.get("section_sha256") if isinstance(record, dict) else None
        )
        if (
            not isinstance(text, str)
            or observed_hash != ref["section_sha256"]
            or _hash_text(text) != observed_hash
        ):
            return {
                "resolution": "revision-unavailable",
                "text": None,
                "section_sha256": ref["section_sha256"],
            }
        return {"resolution": "resolved", "text": text, "section_sha256": observed_hash}

    path = _safe_relative(ref["path"])
    if ref["document_id"] != f"vault:{path}":
        raise KnowledgeError("SourceRef document_id does not match its vault path")
    try:
        absolute = _safe_path(root, path)
        _reject_symlink_path(root, path)
    except KnowledgeError as exc:
        return {
            "resolution": "excluded",
            "text": None,
            "section_sha256": ref["section_sha256"],
            "reason": str(exc),
        }
    if not os.path.isfile(absolute):
        return {
            "resolution": "revision-unavailable",
            "text": None,
            "section_sha256": ref["section_sha256"],
        }
    try:
        raw = Path(absolute).read_bytes()
    except OSError:
        return {
            "resolution": "revision-unavailable",
            "text": None,
            "section_sha256": ref["section_sha256"],
        }
    if not isinstance(ref.get("locator"), dict):
        raise KnowledgeError("SourceRef locator is malformed")
    suffix = Path(path).suffix.casefold()
    text: str | None = None
    if suffix == ".md":
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {
                "resolution": "revision-unavailable",
                "text": None,
                "section_sha256": ref["section_sha256"],
            }
    allowed, reason = eligibility(path, text)
    if not allowed:
        return {
            "resolution": "excluded",
            "text": None,
            "section_sha256": ref["section_sha256"],
            "reason": reason,
        }

    if suffix == ".md" and ref["locator"].get("kind") == "whole":
        _metadata, candidate_text = parse_note(text or "")
        blocks = _managed_regions(text or "")
        rows = sections(path, text or "")
        note_type = _metadata.get("type") if isinstance(_metadata, dict) else None
        if (
            blocks
            or note_type
            in {"topic", "moc", "index", "daily", "weekly", "project", "area"}
            or _sealed_ranges(text or "")
            or any(row["role"] not in {"authored", "source"} for row in rows)
        ):
            return {
                "resolution": "excluded",
                "text": None,
                "section_sha256": ref["section_sha256"],
                "reason": "whole-note-locator-no-longer-permitted",
            }
        candidate_hash = _hash_text(candidate_text)
        match_text = candidate_text if candidate_hash == ref["section_sha256"] else None
    elif suffix == ".md":
        rows = sections(path, text or "")
        locator_json = _normalize_locator(ref.get("locator"))
        exact = [
            row
            for row in rows
            if _normalize_locator(row["locator"]) == locator_json
            and row["section_sha256"] == ref["section_sha256"]
        ]
        if exact and exact[0]["role"] in {"authored", "source"}:
            match_text = exact[0]["text"]
        else:
            same_hash = [
                row
                for row in rows
                if row["section_sha256"] == ref["section_sha256"]
                and row["role"] in {"authored", "source"}
            ]
            match_text = same_hash[0]["text"] if len(same_hash) == 1 else None
            if len(same_hash) > 1:
                return {
                    "resolution": "ambiguous",
                    "text": None,
                    "section_sha256": ref["section_sha256"],
                }
    else:
        try:
            match_text, current_parser, _published = _attachment_evidence(
                path, raw, ref["locator"]
            )
        except KnowledgeError:
            return {
                "resolution": "revision-unavailable",
                "text": None,
                "section_sha256": ref["section_sha256"],
            }
        if (
            ref.get("parser") != current_parser
            or _hash_text(match_text) != ref["section_sha256"]
        ):
            match_text = None
    if match_text is None:
        return {
            "resolution": "revision-unavailable",
            "text": None,
            "section_sha256": ref["section_sha256"],
        }
    return {
        "resolution": "resolved",
        "text": match_text,
        "section_sha256": ref["section_sha256"],
    }


def _digest_value(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key in sorted(value):
            if key in {
                "file_sha256",
                "observed_at",
                "published_at",
                "reviewed_at",
                "date_compiled",
                "summary_hash",
                "input_digest",
                "compiled_from",
                "history_bindings",
                "timestamp",
                "generated_at",
                "compiled_at",
                "updated_at",
            }:
                continue
            result[key] = _digest_value(value[key])
        return result
    if isinstance(value, (list, tuple)):
        return [_digest_value(item) for item in value]
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


def input_digest(refs: list[dict[str, Any]], context: Any = None) -> str:
    if not isinstance(refs, list):
        raise TypeError("refs must be a list")
    normalized_refs = []
    for ref in refs:
        if not isinstance(ref, dict):
            raise KnowledgeError("input reference must be a mapping")
        normalized_refs.append(_digest_value(ref))
    normalized_refs.sort(
        key=lambda item: (
            str(item.get("document_id", "")),
            _normalize_locator(item.get("locator")),
            str(item.get("section_sha256", "")),
        )
    )
    payload = {"refs": normalized_refs, "context": _digest_value(context)}
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hash_bytes(encoded)


def _media_coverage(
    path: str, raw: bytes, text: str | None = None
) -> tuple[str, dict[str, Any], str | None]:
    suffix = Path(path).suffix.casefold()
    if suffix in {".md", ".txt"}:
        try:
            decoded = raw.decode("utf-8") if text is None else text
        except UnicodeDecodeError as exc:
            return "failed", {"error": f"utf8-decode:{exc.start}"}, None
        if suffix == ".md":
            try:
                parsed, _body = parse_note(decoded)
                rows = sections(path, decoded)
            except KnowledgeError as exc:
                return "failed", {"error": str(exc)}, None
            detail = {"sections": len(rows), "frontmatter": parsed is not None}
        else:
            detail = {"characters": len(decoded)}
        return "text-indexed", detail, decoded
    if suffix == ".pdf":
        try:
            pages, created, encrypted = _pdf_pages(hash_bytes(raw), raw)
            if encrypted:
                return "failed", {"error": "encrypted-pdf"}, None
            extracted: list[str] = []
            failed_pages: list[int] = []
            nonempty: list[int] = []
            for number, value in enumerate(pages, 1):
                if value is None:
                    failed_pages.append(number)
                    continue
                if value.strip():   # same rule as a pdf-page SourceRef: whitespace-only is no text
                    nonempty.append(number)
                    extracted.append(value)
            details: dict[str, Any] = {
                "pages": len(pages),
                "text_pages": nonempty,
                "failed_pages": failed_pages,
                "creation_date": created,
            }
            if not nonempty:
                return ("failed" if failed_pages else "catalogued-only"), details, None
            return "text-indexed", details, "\n\n".join(extracted)
        except Exception as exc:
            return "failed", {"error": f"pdf-extraction:{type(exc).__name__}"}, None
    if suffix == ".docx":
        try:
            from docx import Document

            document = Document(BytesIO(raw))
            blocks, paragraph_count, table_count = _docx_blocks(document)
            text_parts = [value for _kind, value in blocks if value]
            body = document.part.element.body
            unsupported = sum(
                1
                for child in body
                if not (
                    child.tag.endswith("}p")
                    or child.tag.endswith("}tbl")
                    or child.tag.endswith("}sectPr")
                )
            )
            unsupported += sum(
                1
                for element in body.iter()
                if element.tag.endswith(
                    ("}drawing", "}object", "}altChunk", "}sdt", "}customXml")
                )
            )
            value = "\n".join(text_parts)
            created = getattr(document.core_properties, "created", None)
            details = {
                "paragraphs": paragraph_count,
                "tables": table_count,
                "unsupported_elements": unsupported,
                "created": _date_string(created),
            }
            if not value.strip():
                return "catalogued-only", details, None
            return "text-indexed", details, value
        except Exception as exc:
            return "failed", {"error": f"docx-extraction:{type(exc).__name__}"}, None
    if suffix in {".jpg", ".jpeg", ".png"}:
        return (
            "catalogued-only",
            {"pixels_read": False, "ocr": False, "text_sources": ["filename"]},
            None,
        )
    return "excluded", {"error": "unsupported-media"}, None


def _media_extractor_identity(media: str) -> str | None:
    distribution = {"pdf": "pypdf", "docx": "python-docx"}.get(media)
    if distribution is None:
        return None
    try:
        version = importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        version = "unavailable"
    return f"{distribution}/{version}"


def _media_cache_complete(entry: dict[str, Any], media: str) -> bool:
    if entry.get("coverage") == "failed":
        return False
    details = entry.get("detail")
    if media == "pdf":
        failed_pages = details.get("failed_pages") if isinstance(details, dict) else None
        return isinstance(failed_pages, list) and not failed_pages
    if media == "docx":
        unsupported = (
            details.get("unsupported_elements") if isinstance(details, dict) else None
        )
        return (
            isinstance(unsupported, int)
            and not isinstance(unsupported, bool)
            and unsupported == 0
        )
    return True


def _filename_date(path: str) -> str | None:
    name = Path(path).stem
    match = re.search(r"(?<!\d)(20\d{2})[-_](\d{2})[-_](\d{2})(?!\d)", name)
    if match:
        try:
            return dt.date(
                int(match.group(1)), int(match.group(2)), int(match.group(3))
            ).isoformat()
        except ValueError:
            return None
    match = re.match(r"^(\d{2})(\d{2})(\d{2})(?:\D|$)", name)
    if match:
        try:
            return dt.date(
                2000 + int(match.group(1)), int(match.group(2)), int(match.group(3))
            ).isoformat()
        except ValueError:
            return None
    return None


def _date_basis(
    path: str, metadata: dict[str, Any] | None, details: dict[str, Any]
) -> dict[str, Any]:
    if metadata and metadata.get("date") is not None:
        return {
            "basis": "frontmatter.date",
            "value": _date_string(metadata.get("date")),
        }
    filename_date = _filename_date(path)
    if filename_date:
        return {"basis": "filename", "value": filename_date}
    for key, basis in (
        ("creation_date", "pdf.metadata.creation_date"),
        ("created", "docx.core_properties.created"),
    ):
        if details.get(key):
            return {"basis": basis, "value": details[key]}
    return {"basis": "unknown", "value": None}


def _walk_scoped(root: str) -> Iterator[tuple[str, str | None]]:
    ignored_dirs = {".git", ".gjc", ".trash", "_workspace"}
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        kept: list[str] = []
        for directory in sorted(dirs):
            absolute = os.path.join(current, directory)
            relative = os.path.relpath(absolute, root).replace(os.sep, "/")
            if os.path.islink(absolute):
                yield relative, "symlink-directory"
                continue
            if directory.casefold() in ignored_dirs:
                yield relative, "protected-directory"
                continue
            kept.append(directory)
        dirs[:] = kept
        for filename in sorted(files):
            absolute = os.path.join(current, filename)
            relative = os.path.relpath(absolute, root).replace(os.sep, "/")
            if Path(filename).suffix.casefold() in MEDIA_EXTENSIONS:
                yield relative, None
            elif re.search(r"(^|/)(secrets?|credentials?)(/|$)", relative, re.I):
                yield relative, "sensitive-path"


def _inventory_stat(path: str) -> tuple[int, int, int, int, int, int]:
    value = os.lstat(path)
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def inventory_stable(
    root: str | os.PathLike[str], inventory_value: dict[str, Any]
) -> bool:
    """Compare the scoped path/stat snapshot captured with an inventory, without rereading file contents."""
    state = inventory_value.get("_stability")
    root_abs = os.path.realpath(os.fspath(root))
    if (
        not isinstance(state, dict)
        or state.get("stable") is not True
        or inventory_value.get("root") != root_abs
        or not isinstance(state.get("root"), tuple)
        or not isinstance(state.get("entries"), dict)
    ):
        return False
    try:
        if _inventory_stat(root_abs) != state["root"]:
            return False
        expected = state["entries"]
        expected_paths = {
            entry.get("path")
            for entry in inventory_value.get("files", [])
            if isinstance(entry, dict) and isinstance(entry.get("path"), str)
        }
        if expected_paths != set(expected):
            return False
        current: dict[str, tuple[int, int, int, int, int, int]] = {}
        protected: set[str] = set()
        for relative, walk_reason in _walk_scoped(root_abs):
            if relative in current:
                return False
            current[relative] = _inventory_stat(
                os.path.join(root_abs, *relative.split("/"))
            )
            if walk_reason == "protected-directory":
                protected.add(relative)
        if set(current) != set(expected):
            return False
        # a protected directory (.git, .gjc, ...) is never read, so only its presence is compared: git rewrites
        # .git on every status, fetch or commit and that is not a change to the indexed vault
        if any(current[path] != expected[path] for path in current if path not in protected):
            return False
        for relative in expected_paths:
            absolute = os.path.join(root_abs, *relative.split("/"))
            if not stat.S_ISLNK(os.lstat(absolute).st_mode):
                continue
            target = os.path.realpath(absolute)
            try:
                target_is_external = os.path.commonpath((root_abs, target)) != root_abs
            except ValueError:
                return False
            reason = next(
                entry.get("reason")
                for entry in inventory_value["files"]
                if entry.get("path") == relative
            )
            if target_is_external != (reason == "symlink-escape"):
                return False
        return _inventory_stat(root_abs) == state["root"]
    except (OSError, TypeError, ValueError):
        return False


def _inventory_role(
    path: str, metadata: dict[str, Any] | None, content: str | None
) -> str:
    if metadata and metadata.get("type") in NOTE_TYPES:
        return str(metadata["type"])
    if content is not None and Path(path).suffix.casefold() == ".md":
        try:
            rows = sections(path, content)
            roles = {row["role"] for row in rows}
            if "source" in roles:
                return "source"
            if "navigation" in roles:
                return "navigation"
        except KnowledgeError:
            pass
    return "authored"


def inventory(
    root: str | os.PathLike[str],
    *,
    previous: dict[str, Any] | None = None,
    include_stability: bool = False,
) -> dict[str, Any]:
    root_abs = os.path.realpath(os.fspath(root))
    if not os.path.isdir(root_abs):
        raise KnowledgeError(f"vault is not a directory: {root}")
    root_stat = _inventory_stat(root_abs) if include_stability else None
    stability_entries: dict[str, tuple[int, int, int, int, int, int] | None] = {}
    stable_scan = True
    previous_files: dict[tuple[str, str], dict[str, Any]] = {}
    if (
        isinstance(previous, dict)
        and previous.get("schema") == SCHEMA
        and previous.get("root") == root_abs
        and isinstance(previous.get("files"), list)
    ):
        for entry in previous["files"]:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                previous_files[("path", entry["path"])] = entry
            elif isinstance(entry, dict) and isinstance(entry.get("path_hash"), str):
                previous_files[("hash", entry["path_hash"])] = entry
    entries: list[dict[str, Any]] = []
    extractor_identities: dict[str, str | None] = {}
    for relative, walk_reason in _walk_scoped(root_abs):
        suffix = Path(relative).suffix.casefold()
        if walk_reason == "protected-directory":
            if include_stability:
                try:
                    stability_entries[relative] = _inventory_stat(
                        os.path.join(root_abs, *relative.split("/"))
                    )
                except OSError:
                    stability_entries[relative] = None
                    stable_scan = False
            entries.append(
                {
                    "path": relative,
                    "media": "directory",
                    "sha256": None,
                    "role": "excluded",
                    "eligibility": False,
                    "reason": "protected-directory",
                    "coverage": "excluded",
                    "writer": "none",
                    "protected_regions": [],
                    "date_basis": {"basis": "unknown", "value": None},
                }
            )
            continue
        if walk_reason == "symlink-directory":
            if include_stability:
                try:
                    stability_entries[relative] = _inventory_stat(
                        os.path.join(root_abs, *relative.split("/"))
                    )
                except OSError:
                    stability_entries[relative] = None
                    stable_scan = False
            entries.append(
                {
                    "path": relative,
                    "media": "directory",
                    "sha256": None,
                    "role": "excluded",
                    "eligibility": False,
                    "reason": walk_reason,
                    "coverage": "excluded",
                    "writer": "none",
                    "protected_regions": [],
                    "date_basis": {"basis": "unknown", "value": None},
                }
            )
            continue
        if suffix not in MEDIA_EXTENSIONS and walk_reason is None:
            continue
        reason = walk_reason or _path_denial(relative)
        absolute = os.path.join(root_abs, *relative.split("/"))
        if (
            reason is None
            and suffix in {".pdf", ".docx"}
            and os.path.isfile(os.path.splitext(absolute)[0] + ".md")
        ):
            # a PDF/DOCX next to a same-name note is a rendered copy: the Markdown note is the one indexed source
            reason = "markdown-duplicate"
        stat_before: tuple[int, int, int, int, int, int] | None = None
        try:
            file_stat = os.lstat(absolute) if include_stability else None
            if file_stat is not None:
                stat_before = (
                    file_stat.st_dev,
                    file_stat.st_ino,
                    file_stat.st_mode,
                    file_stat.st_size,
                    file_stat.st_mtime_ns,
                    file_stat.st_ctime_ns,
                )
                stability_entries[relative] = stat_before
            symlink_source = (
                stat.S_ISLNK(file_stat.st_mode)
                if file_stat is not None
                else os.path.islink(absolute)
            )
            if symlink_source:
                target = os.path.realpath(absolute)
                if os.path.commonpath([root_abs, target]) != root_abs:
                    reason = "symlink-escape"
                else:
                    reason = reason or "symlink-alias"
            raw = (
                Path(absolute).read_bytes()
                if not os.path.isdir(absolute) and not symlink_source
                else b""
            )
            file_hash = (
                hash_bytes(raw)
                if not os.path.isdir(absolute) and not symlink_source
                else None
            )
            if include_stability:
                stat_after = _inventory_stat(absolute)
                stability_entries[relative] = stat_after
                if stat_before != stat_after:
                    stable_scan = False
        except OSError as exc:
            if include_stability:
                try:
                    stat_after = _inventory_stat(absolute)
                    stability_entries[relative] = stat_after
                    if stat_before is not None and stat_before != stat_after:
                        stable_scan = False
                except OSError:
                    stability_entries[relative] = None
                    stable_scan = False
            entries.append(
                {
                    "path": relative,
                    "media": suffix.lstrip(".") or "unknown",
                    "sha256": None,
                    "role": "excluded",
                    "eligibility": False,
                    "reason": f"read-error:{type(exc).__name__}",
                    "coverage": "failed",
                    "writer": "none",
                    "protected_regions": [],
                    "date_basis": {"basis": "unknown", "value": None},
                }
            )
            continue

        cached_entry = previous_files.get(("path", relative)) or previous_files.get(
            ("hash", hash_bytes(relative.encode("utf-8")))
        )
        media = suffix.lstrip(".") or "unknown"
        if reason is None:
            if media not in extractor_identities:
                extractor_identities[media] = _media_extractor_identity(media)
            extractor = extractor_identities[media]
        else:
            extractor = None
        if (
            isinstance(cached_entry, dict)
            and cached_entry.get("media") == media
            and cached_entry.get("sha256") == file_hash
            and cached_entry.get("reason") == reason
            and cached_entry.get("coverage") != "failed"
            and (
                reason is not None
                or (
                    cached_entry.get("extractor") == extractor
                    and _media_cache_complete(cached_entry, media)
                )
            )
        ):
            reused_entry = dict(cached_entry)
            reused_entry.pop("path_hash", None)
            reused_entry["path"] = relative
            entries.append(reused_entry)
            continue

        text: str | None = None
        metadata: dict[str, Any] | None = None
        details: dict[str, Any] = {}
        if reason:
            coverage, details = "excluded", {"reason": reason}
        else:
            coverage, details, text = _media_coverage(relative, raw)
            if suffix == ".md" and text is not None:
                try:
                    metadata, _body = parse_note(text)
                    if metadata is not None:
                        allowed, policy_reason = eligibility(relative, text, metadata)
                        if not allowed:
                            coverage, details, text, reason = (
                                "excluded",
                                {"reason": policy_reason},
                                None,
                                policy_reason,
                            )
                except KnowledgeError as exc:
                    coverage, details, text, reason = (
                        "failed",
                        {"error": str(exc)},
                        None,
                        str(exc),
                    )

        protected_regions: list[str] = []
        if text is not None:
            try:
                protected_regions = sorted(managed_blocks(text))
                protected_regions.extend(
                    label for _start, _end, label in _sealed_ranges(text)
                )
                if suffix == ".md":
                    _meta, body = parse_note(text)
                    protected_regions.extend(
                        "tracking" for _ in _tracking_ranges(relative, body, text)
                    )
            except KnowledgeError:
                coverage = "failed"
                details["error"] = "invalid ownership markers"
        entries.append(
            {
                "path": relative,
                "media": media,
                "sha256": file_hash,
                "extractor": extractor,
                "role": "excluded"
                if reason
                else _inventory_role(relative, metadata, text),
                "eligibility": not bool(reason),
                "reason": reason,
                "coverage": coverage,
                "writer": "none"
                if reason
                else (
                    "compiler"
                    if metadata and metadata.get("type") in {"topic", "moc"}
                    else "owner"
                ),
                "protected_regions": protected_regions,
                "date_basis": _date_basis(relative, metadata, details),
                "detail": details,
            }
        )
    entries.sort(key=lambda row: row["path"])
    counts = {
        key: sum(1 for entry in entries if entry["coverage"] == key)
        for key in ("text-indexed", "catalogued-only", "excluded", "failed")
    }
    result = {
        "schema": SCHEMA,
        "root": root_abs,
        "baseline": _git_head(root_abs),
        "files": entries,
        "counts": counts,
    }
    if include_stability:
        try:
            root_stat_after = _inventory_stat(root_abs)
        except OSError:
            root_stat_after = None
        result["_stability"] = {
            "root": root_stat,
            "entries": stability_entries,
            "stable": stable_scan and root_stat is not None and root_stat == root_stat_after,
        }
    return result


def _valid_source_ref(ref: Any) -> bool:
    if not isinstance(ref, dict):
        return False
    required = {
        "document_id",
        "path",
        "locator",
        "file_sha256",
        "section_sha256",
        "parser",
        "urls",
        "published_at",
        "observed_at",
    }
    if set(ref) != required:
        return False
    if (
        not isinstance(ref["document_id"], str)
        or not isinstance(ref["locator"], dict)
        or not _is_sha(ref["section_sha256"])
    ):
        return False
    if ref["path"] is not None and not isinstance(ref["path"], str):
        return False
    if ref["file_sha256"] is not None and not _is_sha(ref["file_sha256"]):
        return False
    if ref["parser"] is not None and not isinstance(ref["parser"], str):
        return False
    if ref["path"] is None and not ref["document_id"].startswith(("telegram/", "x/")):
        return False
    if ref["path"] is not None:
        try:
            path = _safe_relative(ref["path"])
        except KnowledgeError:
            return False
        if ref["document_id"] != f"vault:{path}":
            return False
    if not isinstance(ref["urls"], list) or any(
        not isinstance(url, str) for url in ref["urls"]
    ):
        return False
    if ref["published_at"] is not None:
        if (
            not isinstance(ref["published_at"], str)
            or _date_string(ref["published_at"]) is None
        ):
            try:
                dt.datetime.fromisoformat(ref["published_at"].replace("Z", "+00:00"))
            except (AttributeError, ValueError):
                return False
    if ref["observed_at"] is not None:
        if not isinstance(ref["observed_at"], str):
            return False
        try:
            dt.datetime.fromisoformat(ref["observed_at"].replace("Z", "+00:00"))
        except ValueError:
            return False

    locator = ref["locator"]
    kind = locator.get("kind")
    if ref["path"] is None:
        return (
            ref["document_id"].startswith(("telegram/", "x/"))
            and kind == "native"
            and set(locator) == {"kind"}
            and ref["file_sha256"] is None
        )
    if not _is_sha(ref["file_sha256"]) or not isinstance(ref["parser"], str):
        return False
    if kind == "authored-section":
        return (
            set(locator) == {"kind", "headings", "occurrence", "part"}
            and isinstance(locator["headings"], list)
            and all(isinstance(heading, str) for heading in locator["headings"])
            and isinstance(locator["occurrence"], int)
            and not isinstance(locator["occurrence"], bool)
            and locator["occurrence"] > 0
            and isinstance(locator["part"], int)
            and not isinstance(locator["part"], bool)
            and locator["part"] > 0
        )
    if kind == "whole":
        return set(locator) == {"kind"}
    if kind == "pdf-page":
        return (
            set(locator) == {"kind", "page"}
            and isinstance(locator["page"], int)
            and not isinstance(locator["page"], bool)
            and locator["page"] > 0
        )
    if kind == "docx-block":
        return (
            set(locator) == {"kind", "index"}
            and isinstance(locator["index"], int)
            and not isinstance(locator["index"], bool)
            and locator["index"] > 0
        )
    if kind == "text-lines":
        start, end = locator.get("start"), locator.get("end")
        return (
            set(locator) == {"kind", "start", "end"}
            and isinstance(start, int)
            and not isinstance(start, bool)
            and isinstance(end, int)
            and not isinstance(end, bool)
            and 1 <= start <= end
        )
    return False


def capture_source_refs(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate capture lineage; the SDK must resolve its pinned source inputs."""
    origin = metadata.get("origin")
    if not isinstance(origin, str) or not origin.strip() or origin != origin.strip():
        raise KnowledgeError(
            "capture origin must be nonempty text without surrounding whitespace"
        )
    platform = origin.partition("/")[0].casefold()
    native = platform in {"telegram", "x"}
    if "source_refs" not in metadata:
        if native:
            raise KnowledgeError("native capture requires source_refs")
        return []
    refs = metadata["source_refs"]
    if not isinstance(refs, list) or any(not _valid_source_ref(ref) for ref in refs):
        raise KnowledgeError("capture source_refs must be a SourceRef list")
    identities = {json.dumps(ref, sort_keys=True, ensure_ascii=False) for ref in refs}
    if len(identities) != len(refs):
        raise KnowledgeError("capture source_refs cannot contain duplicates")
    if native and not any(
        ref["document_id"].startswith(platform + "/") for ref in refs
    ):
        raise KnowledgeError(
            "native capture source_refs must include its source platform"
        )
    return refs


def _valid_path_list(value: Any) -> bool:
    if not isinstance(value, list) or any(not isinstance(path, str) for path in value):
        return False
    try:
        for path in value:
            _safe_relative(path)
    except KnowledgeError:
        return False
    return True


def _summary_hash(metadata: dict[str, Any], current_content: str) -> None:
    expected = metadata.get("summary_hash")
    if not _is_sha(expected) or _hash_text(current_content) != expected:
        raise KnowledgeError("current summary hash mismatch")


def _validate_topic_history(
    text: str, metadata: dict[str, Any], blocks: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    if "current" not in blocks or "history" not in blocks:
        raise KnowledgeError("topic requires current and history managed regions")
    _summary_hash(metadata, blocks["current"]["content"])
    entries = _revision_entries(blocks["history"]["content"])
    bindings = metadata.get("history_bindings", {})
    if not isinstance(bindings, dict) or set(bindings) != {entry["id"] for entry in entries}:
        raise KnowledgeError("history revision bindings are missing or inconsistent")
    for entry in entries:
        _history_binding_refs(entry, blocks["history"]["content"], bindings)
    return entries


def _history_binding_refs(entry: dict[str, Any], history: str, bindings: dict[str, Any]) -> list[dict[str, Any]] | None:
    binding = bindings.get(entry["id"])
    if not isinstance(binding, dict) or set(binding) != {"revision_sha256", "status", "refs", "reason", "context", "relocated_snapshot_id", "closure_pins", "verifier_version"}:
        raise KnowledgeError("history revision binding is invalid")
    if binding["verifier_version"] != "history-binding/1":
        raise KnowledgeError("history revision verifier version is invalid")
    if binding["revision_sha256"] != _hash_text(history[entry["start"]:entry["end"]]):
        raise KnowledgeError("history revision binding hash mismatch")
    refs = binding["refs"]
    if binding["status"] == "unavailable":
        if (refs != [] or binding["context"] != "unavailable" or not isinstance(binding["reason"], str)
                or not binding["reason"] or binding["relocated_snapshot_id"] is not None or binding["closure_pins"] is not None):
            raise KnowledgeError("unavailable history binding must not assert references")
        return None
    if binding["status"] != "bound" or binding["reason"] is not None or binding["context"] not in {"verified", "unverified-historic"} or not isinstance(refs, list):
        raise KnowledgeError("history revision binding status is invalid")
    original = entry["metadata"]["compiled_from"]
    if len(refs) != len(original):
        raise KnowledgeError("history revision binding reference count mismatch")
    snapshot_id = binding["relocated_snapshot_id"]
    pins = binding["closure_pins"]
    if not isinstance(pins, dict) or set(pins) != {"source_closure", "source_roots", "consumed_native_sha256", "consumed_vault_context_sha256"}:
        raise KnowledgeError("history revision closure pins are invalid")
    closure, roots = pins["source_closure"], pins["source_roots"]
    native_pins, vault_pins = pins["consumed_native_sha256"], pins["consumed_vault_context_sha256"]
    if (not isinstance(closure, list) or any(not _valid_source_ref(ref) for ref in closure)
            or not isinstance(roots, list) or any(not isinstance(root, str) for root in roots)
            or not isinstance(native_pins, dict) or not isinstance(vault_pins, dict)
            or any(not isinstance(key, str) or not _is_sha(value) for key, value in native_pins.items())
            or any(not _is_sha(key) or not _is_sha(value) for key, value in vault_pins.items())):
        raise KnowledgeError("history revision closure pins are invalid")
    if refs:
        if not _is_sha(snapshot_id):
            raise KnowledgeError("history revision snapshot is unavailable")
        identities = {input_digest([ref]) for ref in closure}
        if any(input_digest([ref]) not in identities for ref in refs):
            raise KnowledgeError("history revision closure is incomplete")
    elif snapshot_id is not None or closure or roots or native_pins or vault_pins:
        raise KnowledgeError("empty history binding has nonempty closure pins")
    for old, new in zip(original, refs):
        if not _valid_source_ref(old) or not _valid_source_ref(new):
            raise KnowledgeError("history revision binding reference is invalid")
        if any(old[key] != new[key] for key in ("locator", "section_sha256", "parser", "urls")):
            raise KnowledgeError("history revision binding evidence changed")
        if old["path"] is None and old != new:
            raise KnowledgeError("history revision native reference changed")
        if (old["path"] is None) != (new["path"] is None):
            raise KnowledgeError("history revision source kind changed")
    return refs


def _frontmatter_nodes(
    text: str,
) -> (
    tuple[dict[str, Any], dict[str, tuple[int, int, int, int]], tuple[int, int, int]]
    | None
):
    parsed = _compose_frontmatter(text)
    if parsed is None:
        return None
    metadata, mapping, span = parsed
    nodes: dict[str, tuple[int, int, int, int]] = {}
    if mapping is not None:
        yaml_start = span[0]
        for key_node, value_node in mapping.value:
            if isinstance(key_node, yaml.ScalarNode):
                nodes[key_node.value] = (
                    yaml_start + key_node.start_mark.index,
                    yaml_start + key_node.end_mark.index,
                    yaml_start + value_node.start_mark.index,
                    yaml_start + value_node.end_mark.index,
                )
    return metadata, nodes, span


def _metadata_ranges(text: str, keys: set[str]) -> list[tuple[int, int, str]]:
    parsed = _frontmatter_nodes(text)
    if parsed is None:
        return []
    _metadata, nodes, _span = parsed
    lines = _line_starts(text)
    ranges: list[tuple[int, int, str]] = []
    for key in keys:
        if key not in nodes:
            continue
        key_start, _key_end, value_start, value_end = nodes[key]
        first_line = text.count("\n", 0, key_start)
        last_line = text.count("\n", 0, max(value_start, value_end - 1))
        start = lines[first_line]
        end = _line_end(text, lines, last_line)
        ranges.append((start, end, f"metadata:{key}"))
    return ranges


def _daily_owned_headers(relative: str, text: str) -> list[dict[str, Any]]:
    if not relative.startswith(ACE_PATHS["daily"] + "/"):
        return []
    marker = re.compile(r"(?m)^<!-- daily:(focus|efforts|atlas|operations|next):(start|end) -->\n")
    marker_like = list(re.finditer(r"<!--\s*daily\s*:", text, re.IGNORECASE))
    matches = list(marker.finditer(text))
    if len(marker_like) != len(matches):
        raise KnowledgeError("malformed or foreign daily marker")
    owned: list[dict[str, Any]] = []
    pending = None
    seen: set[str] = set()
    body_start = _frontmatter_span(text)[2] if _frontmatter_span(text) else 0
    for match in matches:
        name, kind = match.groups()
        if match.start() < body_start:
            raise KnowledgeError("daily marker in frontmatter")
        if kind == "start":
            if pending is not None or name in seen:
                raise KnowledgeError("duplicate or nested daily marker")
            pending = match
            seen.add(name)
        else:
            if pending is None or pending.group(1) != name:
                raise KnowledgeError("unpaired daily marker")
            start, end = pending.start(), match.end()
            owned.append({"key": name, "occurrence": 1, "label": f"daily:section:{name}:1", "start": start, "end": end, "text": text[start:end]})
            pending = None
    if pending is not None:
        raise KnowledgeError("unpaired daily marker")
    return owned


_EFFORT_PREFIX = r"(?:" + "|".join(re.escape(ACE_PATHS[key]) for key in ("on", "ongoing", "simmering", "sleeping")) + r")"
_PROJECT_INDEX = re.compile(_EFFORT_PREFIX + r"/[^/]+/_index\.md")
_PROJECT_ACTIVITY = re.compile(_EFFORT_PREFIX + r"/([^/]+)/activity/(\d{2})-W(\d{2})\.md")
_PROJECT_DECISIONS = re.compile(_EFFORT_PREFIX + r"/([^/]+)/decisions\.md")
_PROJECT_RECORD = re.compile(
    re.escape(ACE_PATHS["logs"]) + r"/Projects/(Herdr|Travel)/records/session-log/sessions-(\d{4}-\d{2}-\d{2})\.md"
)
_PROJECT_TRACKING_MARKER = re.compile(
    r"(?m)^<!-- project-tracking:(start|end) -->\r?$"
)
_PROJECT_TRACKING_MARKER_LIKE = re.compile(
    r"(?m)^<!--\s*project-tracking:[^>]*-->[^\r\n]*\r?$"
)
_DAILY_PROJECT_FILE_LABELS = {
    "dashboard": "daily:project-dashboard",
    "pending": "daily:project-pending",
    "state": "daily:project-notify-state",
    "activity": "daily:project-activity",
    "decisions": "daily:project-decisions",
    "record": "daily:project-record",
}


def _classify_daily_project_target(relative: str) -> str | None:
    """Classify only the exact project files owned by Daily's refresh helpers."""
    if relative == ACE_PATHS["aliases"]:
        return "aliases"
    if relative == ACE_PATHS["dashboard"]:
        return "dashboard"
    if relative == ACE_PATHS["pending"]:
        return "pending"
    if relative == ACE_PATHS["scripts"] + "/_state.json":
        return "state"
    if _PROJECT_INDEX.fullmatch(relative) and _path_denial(relative) is None:
        return "hub"

    activity = _PROJECT_ACTIVITY.fullmatch(relative)
    if (
        activity
        and 1 <= int(activity.group(3)) <= 53
        and _path_denial(relative) is None
    ):
        return "activity"
    if _PROJECT_DECISIONS.fullmatch(relative) and _path_denial(relative) is None:
        return "decisions"

    record = _PROJECT_RECORD.fullmatch(relative)
    if record:
        try:
            dt.date.fromisoformat(record.group(2))
        except ValueError:
            return None
        return "record"
    return None


def _daily_project_hub_exists(root: str | os.PathLike[str], relative: str) -> bool:
    parts = relative.split("/")
    if relative.startswith(ACE_PATHS["logs"] + "/Projects/"):
        project = parts[3]
        hubs = [f"{ACE_PATHS[key]}/{project}/_index.md" for key in ("on", "ongoing", "simmering", "sleeping")]
        return sum(os.path.isfile(_safe_path(root, hub, for_write=True)) for hub in hubs) == 1
    hub = "/".join(parts[:3] + ["_index.md"])
    return os.path.isfile(_safe_path(root, hub, for_write=True))


def _project_tracking_span(relative: str, text: str) -> list[tuple[int, int, str]]:
    if not re.fullmatch(_EFFORT_PREFIX + r"/(?:Herdr|Travel)/_index\.md", relative):
        return []
    marker_like = _marker_matches(_PROJECT_TRACKING_MARKER_LIKE, text)
    markers = _marker_matches(_PROJECT_TRACKING_MARKER, text)
    if len(marker_like) != len(markers):
        raise KnowledgeError("project tracking markers are malformed")
    if not markers:
        return []
    if (
        len(markers) != 2
        or markers[0].group(1) != "start"
        or markers[1].group(1) != "end"
    ):
        raise KnowledgeError("project tracking markers must be one ordered span")
    end = markers[1].end()
    if text[end : end + 2] == "\r\n":
        end += 2
    elif end < len(text) and text[end] == "\n":
        end += 1
    return [(markers[0].start(), end, "daily:project-tracking")]


def _project_weekly_log(relative: str, text: str) -> list[tuple[int, int, str]]:
    """Daily's only region in a project hub: the whole `## Weekly Log` H2 section (heading through the next H2)."""
    if not _PROJECT_INDEX.fullmatch(relative):
        return []
    span = _frontmatter_span(text)
    body_start = span[2] if span else 0
    body = text[body_start:]
    tokens = _MARKDOWN.parse(body)
    line_starts = _line_starts(body)
    headings = [
        (token.map[0], int(token.tag[1:]), _heading_text(tokens[i + 1] if i + 1 < len(tokens) else None))
        for i, token in enumerate(tokens)
        if token.type == "heading_open" and token.map
    ]
    ranges = []
    for index, (line, level, heading) in enumerate(headings):
        if level != 2 or heading != "Weekly Log":
            continue
        end_line = next((n for n, lvl, _h in headings[index + 1 :] if lvl <= 2), len(line_starts))
        start_char, end_char = _char_range_for_token(body, line_starts, line, end_line)
        ranges.append((body_start + start_char, body_start + end_char, "daily:project-weekly-log"))
    if len(ranges) > 1:
        raise KnowledgeError("project hub has more than one Weekly Log section")
    return ranges


def _validate_daily_project_hub(
    relative: str, before: str | None, after: str, operation: str
) -> list[str]:
    if operation != "patch" or before is None:
        raise KnowledgeError("daily may only patch an existing project hub")
    if not _protected_bytes_match(relative, before, after, "daily"):
        raise KnowledgeError("daily changed a project hub outside owned regions")

    old_metadata, _old_body = parse_note(before)
    new_metadata, _new_body = parse_note(after)
    if old_metadata is None or new_metadata is None:
        raise KnowledgeError("project hubs require frontmatter")
    changed = {
        key
        for key in set(old_metadata) | set(new_metadata)
        if (key in old_metadata) != (key in new_metadata)
        or old_metadata.get(key) != new_metadata.get(key)
    }
    if not changed <= DAILY_PROJECT_METADATA_FIELDS:
        raise KnowledgeError("daily may change only approved project metadata keys")
    if any(key in old_metadata and key not in new_metadata for key in changed):
        raise KnowledgeError("daily cannot remove project metadata keys")

    updates = {
        key: value for key, value in new_metadata.items() if key in changed
    }
    expected_frontmatter = patch_frontmatter(before, updates) if updates else before
    expected_span = _frontmatter_span(expected_frontmatter)
    actual_span = _frontmatter_span(after)
    if (
        expected_span is None
        or actual_span is None
        or expected_frontmatter[: expected_span[2]] != after[: actual_span[2]]
    ):
        raise KnowledgeError("daily changed project frontmatter outside approved keys")

    regions = [f"daily:project-metadata:{key}" for key in changed]
    old_weekly = _project_weekly_log(relative, before)
    new_weekly = _project_weekly_log(relative, after)
    old_weekly_text = (
        before[old_weekly[0][0] : old_weekly[0][1]] if old_weekly else None
    )
    new_weekly_text = (
        after[new_weekly[0][0] : new_weekly[0][1]] if new_weekly else None
    )
    if old_weekly_text != new_weekly_text:
        regions.append("daily:project-weekly-log")

    old_tracking = _project_tracking_span(relative, before)
    new_tracking = _project_tracking_span(relative, after)
    old_tracking_text = (
        before[old_tracking[0][0] : old_tracking[0][1]] if old_tracking else None
    )
    new_tracking_text = (
        after[new_tracking[0][0] : new_tracking[0][1]] if new_tracking else None
    )
    if old_tracking_text != new_tracking_text:
        regions.append("daily:project-tracking")
    return sorted(regions)


def _validate_daily_project_file(
    relative: str, target: str, before: str | None, after: str, operation: str
) -> list[str]:
    label = _DAILY_PROJECT_FILE_LABELS[target]
    if target == "record":
        if operation != "create" or before is not None:
            raise KnowledgeError("daily project records are create-only")
    elif operation == "create":
        if before is not None:
            raise KnowledgeError("daily project create target already exists")
    elif operation == "patch":
        if before is None:
            raise KnowledgeError("daily project patch target is missing")
    else:
        raise KnowledgeError("daily project output must be created or patched")

    if target == "state":
        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate JSON key")
                result[key] = value
            return result

        try:
            state = json.loads(after, object_pairs_hook=unique_object)
        except (json.JSONDecodeError, ValueError):
            raise KnowledgeError("daily notify state must be a JSON object") from None
        if not isinstance(state, dict) or set(state) != {
            "cost_scope",
            "status",
            "costs",
            "last_run",
        }:
            raise KnowledgeError("daily notify state has an invalid key set")
    else:
        try:
            metadata, body = parse_note(after)
            if metadata is None:
                raise KnowledgeError("Markdown note requires frontmatter")
            _MARKDOWN.parse(body)
        except KnowledgeError:
            raise KnowledgeError(
                "daily project output must be a valid Markdown note"
            ) from None
        if target != "record":
            # generated project notes are ordinary vault notes, so they must meet the vault standard like any other
            errors, _warnings = _lint_one(relative, after)
            if errors:
                raise KnowledgeError(f"daily project output fails lint: {errors[0]}")
    return [label] if before != after else []


def _yaml_comments(raw: str) -> list[str]:
    comments: list[str] = []
    quote: str | None = None
    for line in raw.splitlines():
        index = 0
        while index < len(line):
            char = line[index]
            if quote == "'":
                if char == "'":
                    if index + 1 < len(line) and line[index + 1] == "'":
                        index += 2
                        continue
                    quote = None
            elif quote == '"':
                if char == "\\":
                    index += 2
                    continue
                if char == '"':
                    quote = None
            elif char in {"'", '"'}:
                quote = char
            elif char == "#" and (index == 0 or line[index - 1].isspace()):
                comments.append(line[index:])
                break
            index += 1
    return comments


def _yaml_tree(text: str) -> tuple[dict[str, Any], yaml.MappingNode]:
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise KnowledgeError(
            f"YAML does not parse: {_yaml_error_details(exc)}"
        ) from None
    if not isinstance(node, yaml.MappingNode) or not isinstance(data, dict):
        raise KnowledgeError("YAML document must be a top-level mapping")

    visited: set[int] = set()

    def validate_mapping(mapping: yaml.MappingNode) -> None:
        if id(mapping) in visited:
            return
        visited.add(id(mapping))
        seen: set[str] = set()
        for key_node, value_node in mapping.value:
            if not isinstance(key_node, yaml.ScalarNode) or not isinstance(
                key_node.value, str
            ):
                raise KnowledgeError("YAML mapping keys must be strings")
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise KnowledgeError(
                    "YAML merge keys are not supported for project aliases"
                )
            if key_node.value in seen:
                raise KnowledgeError(f"duplicate YAML key: {key_node.value}")
            seen.add(key_node.value)
            if isinstance(value_node, yaml.MappingNode):
                validate_mapping(value_node)
            elif isinstance(value_node, yaml.SequenceNode):
                for child in value_node.value:
                    if isinstance(child, yaml.MappingNode):
                        validate_mapping(child)

    validate_mapping(node)
    return data, node


def _yaml_project_fields(
    text: str, field_name: str
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    data, root = _yaml_tree(text)
    lines = _line_starts(text)
    fields: dict[str, dict[str, Any]] = {}
    for project_key, project_node in root.value:
        project = project_key.value
        if project.startswith("_") or not isinstance(project_node, yaml.MappingNode):
            continue
        pairs = project_node.value
        matched: tuple[int, int, Any] | None = None
        for index, (key_node, value_node) in enumerate(pairs):
            if key_node.value != field_name:
                continue
            first_line = key_node.start_mark.line
            if index + 1 < len(pairs):
                end_line = pairs[index + 1][0].start_mark.line
            else:
                end_line = project_node.end_mark.line + (
                    1 if project_node.end_mark.column else 0
                )
            start = lines[first_line]
            end = lines[end_line] if end_line < len(lines) else len(text)
            matched = (start, end, data[project].get(field_name))
            break
        if matched is None:
            insertion_line = project_node.end_mark.line + (
                1 if project_node.end_mark.column else 0
            )
            insertion = (
                lines[insertion_line] if insertion_line < len(lines) else len(text)
            )
            matched = (insertion, insertion, None)
        start, end, value = matched
        fields[project] = {
            "start": start,
            "end": end,
            "raw": text[start:end],
            "value": value,
            "present": any(
                key_node.value == field_name for key_node, _value_node in pairs
            ),
        }
    return data, fields


def _yaml_project_ranges(text: str, field_name: str) -> list[tuple[int, int, str]]:
    _data, fields = _yaml_project_fields(text, field_name)
    return [
        (field["start"], field["end"], f"{field_name}:{project}")
        for project, field in fields.items()
    ]


def _without_ranges(text: str, ranges: list[tuple[int, int, str]]) -> str:
    chunks: list[str] = []
    cursor = 0
    for start, end, _label in sorted(ranges):
        if start < cursor or end < start:
            raise KnowledgeError("overlapping owned regions")
        chunks.append(text[cursor:start])
        cursor = end
    chunks.append(text[cursor:])
    return "".join(chunks)


def _policy_ranges(relative: str, text: str, writer: str) -> list[tuple[int, int, str]]:
    ranges: list[tuple[int, int, str]] = []
    blocks = managed_blocks(text)
    if writer == "compiler":
        for name in ("current", "topics"):
            if name in blocks:
                ranges.append(
                    (blocks[name]["start"], blocks[name]["end"], f"managed:{name}")
                )
        ranges.extend(_metadata_ranges(text, set(COMPILER_FIELDS)))
    elif writer == "migration":
        ranges.extend(_metadata_ranges(text, set(MIGRATION_FIELDS)))
        for name in ("current", "history"):
            if name in blocks:
                ranges.append((blocks[name]["start"], blocks[name]["end"], f"managed:{name}"))
    elif writer == "cleanup":
        ranges.extend(_metadata_ranges(text, {"tags", "topics"}))
    elif writer in {"daily", "daily-project"}:
        target = _classify_daily_project_target(relative)
        if writer == "daily" and re.fullmatch(re.escape(ACE_PATHS["logs"]) + r"/\d{6}\.md", relative):
            ranges.append((0, len(text), "daily:log"))
        elif target == "aliases":
            ranges.extend(_yaml_project_ranges(text, "aliases"))
            ranges.extend(_yaml_project_ranges(text, "slack_channels"))
        elif target == "hub":
            ranges.extend(_project_weekly_log(relative, text))
            ranges.extend(
                _metadata_ranges(text, set(DAILY_PROJECT_METADATA_FIELDS))
            )
            ranges.extend(_project_tracking_span(relative, text))
        elif target in _DAILY_PROJECT_FILE_LABELS:
            ranges.append(
                (0, len(text), _DAILY_PROJECT_FILE_LABELS[target])
            )
        elif writer == "daily":
            ranges.extend(_metadata_ranges(text, set(DAILY_FIELDS)))
            ranges.extend(
                (item["start"], item["end"], item["label"])
                for item in _daily_owned_headers(relative, text)
            )
    return ranges


def _protected_bytes(relative: str, text: str, writer: str) -> bytes:
    """Every byte the writer does not own, in order. Owned regions (which a writer may add, fill or rename, e.g. an
    absent metadata key or a Daily status suffix) contribute nothing, so only foreign bytes are protected."""
    ranges = sorted(_policy_ranges(relative, text, writer))
    chunks: list[str] = []
    cursor = 0
    for start, end, _label in ranges:
        if start < cursor or end < start:
            raise KnowledgeError("overlapping policy-owned regions")
        chunks.append(text[cursor:start])
        cursor = end
    chunks.append(text[cursor:])
    return "".join(chunks).encode("utf-8")


def _protected_anchors(relative: str, text: str, writer: str) -> list[tuple[str, bytes]]:
    ranges = sorted(_policy_ranges(relative, text, writer))
    anchors: list[tuple[str, bytes]] = []
    prefix = hashlib.sha256()
    cursor = 0
    for start, end, label in ranges:
        if start < cursor or end < start:
            raise KnowledgeError("overlapping policy-owned regions")
        prefix.update(text[cursor:start].encode("utf-8"))
        anchors.append((label, prefix.digest()))
        cursor = end
    return anchors


def _protected_bytes_match(
    relative: str, before: str, after: str, writer: str
) -> bool:
    if (
        writer in {"daily", "daily-project"}
        and _classify_daily_project_target(relative) in _DAILY_PROJECT_FILE_LABELS
    ):
        return True
    if _protected_bytes(relative, before, writer) != _protected_bytes(
        relative, after, writer
    ):
        return False
    before_anchors = _protected_anchors(relative, before, writer)
    after_anchors = _protected_anchors(relative, after, writer)
    common = {label for label, _anchor in before_anchors} & {
        label for label, _anchor in after_anchors
    }
    return [item for item in before_anchors if item[0] in common] == [
        item for item in after_anchors if item[0] in common
    ]


def protected_digest(relative: str, text: str, writer: str) -> str:
    if writer not in _ALLOWED_WRITERS:
        raise KnowledgeError(f"unknown writer: {writer}")
    relative = _safe_relative(relative)
    if (
        writer in {"daily", "daily-project"}
        and _classify_daily_project_target(relative) in _DAILY_PROJECT_FILE_LABELS
    ):
        return hash_bytes(b"")
    return hash_bytes(_protected_bytes(relative, text, writer))


def _same_managed(before: str, after: str, name: str) -> tuple[str | None, str | None]:
    old = managed_blocks(before).get(name)
    new = managed_blocks(after).get(name)
    return (old["content"] if old else None, new["content"] if new else None)


def _metadata(text: str) -> dict[str, Any]:
    value, _body = parse_note(text)
    return value or {}


def _verify_compiler_history_binding(lease: Any, binding: dict[str, Any], refs: list[dict[str, Any]], digest: Any) -> None:
    """Recheck a new binding with the release-pinned index and leased read-only database."""
    import sqlite3
    import types

    if not isinstance(lease, _Lease) or lease.writer != "compiler":
        raise KnowledgeError("verified history binding requires a compiler lease")
    require_lease(lease, lease.vault, "compiler")
    install, _state = _runtime_documents(lease.runtime)
    relative = "research-index/index.py"
    expected = install["files"].get(relative)
    if not _is_sha(expected):
        raise KnowledgeError("checked history index is unavailable")
    _reject_symlink_path(lease.source_root, relative)
    path = _safe_path(lease.source_root, relative)
    try:
        source = Path(path).read_bytes()
        if hash_bytes(source) != expected:
            raise KnowledgeError("checked history index changed")
        name = "_knowledge_history_index_" + uuid.uuid4().hex
        index = types.ModuleType(name)
        index.__file__ = path
        sys.modules[name] = index
        try:
            exec(compile(source, path, "exec", dont_inherit=True), index.__dict__)
            with contextlib.closing(sqlite3.connect(Path(lease.db).as_uri() + "?mode=ro", uri=True)) as connection:
                if (index.recorded_snapshot_for_refs(connection, digest, refs, sys.modules[__name__])
                        != binding.get("relocated_snapshot_id")
                        or index.verify_history_binding(connection, lease=lease, binding=binding,
                                                        refs=refs, core=sys.modules[__name__]) is not None):
                    raise KnowledgeError("new history binding is not verified")
        finally:
            sys.modules.pop(name, None)
    except KnowledgeError:
        raise
    except Exception as exc:
        raise KnowledgeError("new history binding is not verified") from exc


def _validate_compiler_diff(relative: str, before: str, after: str, lease: Any = None) -> list[str]:
    old_meta, new_meta = _metadata(before), _metadata(after)
    old_blocks, new_blocks = managed_blocks(before), managed_blocks(after)
    note_type = old_meta.get("type")
    if note_type != new_meta.get("type"):
        raise KnowledgeError("compiler cannot change semantic type")
    if not isinstance(note_type, str) or note_type not in {"topic", "moc"}:
        raise KnowledgeError("compiler note must have type=topic or type=moc")
    changed: list[str] = []
    if note_type == "topic":
        if (
            "current" not in old_blocks
            or "history" not in old_blocks
            or "current" not in new_blocks
            or "history" not in new_blocks
        ):
            raise KnowledgeError(
                "topic compiler write requires current and history markers"
            )
        _validate_topic_history(before, old_meta, old_blocks)
        _validate_topic_history(after, new_meta, new_blocks)
        old_current = old_blocks["current"]["content"]
        new_current = new_blocks["current"]["content"]
        old_history = old_blocks["history"]["content"]
        new_history = new_blocks["history"]["content"]
        current_changed = old_current != new_current
        history_changed = old_history != new_history
        first_compilation = (
            "date_compiled" in old_meta
            and old_meta["date_compiled"] is None
            and old_meta.get("compiled_from") == []
            and not old_current.strip()
            and not old_history.strip()
        )
        if current_changed and first_compilation:
            if history_changed:
                raise KnowledgeError("first compilation cannot create history")
            changed.append("managed:current")
        elif current_changed:
            changed.append("managed:current")
            if not new_history.startswith(old_history):
                raise KnowledgeError("compiler may append history only")
            additions = new_history[len(old_history) :]
            if not additions.strip():
                raise KnowledgeError("summary replacement must append a revision")
            old_entries = _revision_entries(old_history)
            new_entries = _revision_entries(new_history)
            if len(new_entries) != len(old_entries) + 1:
                raise KnowledgeError(
                    "summary replacement must append exactly one revision"
                )
            appended = new_entries[-1]
            expected_id = f"r{len(old_entries) + 1:06d}"
            if appended["id"] != expected_id:
                raise KnowledgeError("revision ID is not the next monotonic ID")
            expected_meta = {
                "date_compiled": _json_value(old_meta.get("date_compiled")),
                "input_digest": old_meta.get("input_digest"),
                "summary_hash": old_meta.get("summary_hash"),
                "compiled_from": _json_value(old_meta.get("compiled_from", [])),
            }
            if (
                appended["metadata"] != expected_meta
                or appended["summary"] != old_current
            ):
                raise KnowledgeError(
                    "history does not preserve the exact previous summary metadata and bytes"
                )
            changed.append("managed:history-append")
        elif history_changed:
            raise KnowledgeError(
                "history cannot change without replacing the current summary"
            )

        old_bindings = old_meta.get("history_bindings", {})
        new_bindings = new_meta.get("history_bindings", {})
        if current_changed and not first_compilation:
            appended_id = new_entries[-1]["id"]
            if {key: value for key, value in new_bindings.items() if key != appended_id} != old_bindings:
                raise KnowledgeError("compiler cannot alter existing history bindings")
            binding = new_bindings[appended_id]
            original_refs = _json_value(old_meta.get("compiled_from", []))
            expected_status = "bound" if isinstance(original_refs, list) and not original_refs else "unavailable"
            if original_refs and binding["status"] == "bound":
                if binding["refs"] != original_refs or binding["reason"] is not None or binding["context"] != "unverified-historic":
                    raise KnowledgeError("new history binding must preserve previous source references")
                _verify_compiler_history_binding(lease, binding, original_refs, old_meta.get("input_digest"))
                expected_status = "bound"
            expected_refs = original_refs if expected_status == "bound" else []
            expected_reason = None if expected_status == "bound" else "source-closure-unverified"
            expected_context = "unverified-historic" if expected_status == "bound" else "unavailable"
            if binding["status"] != expected_status or binding["refs"] != expected_refs or binding["reason"] != expected_reason or binding["context"] != expected_context:
                raise KnowledgeError("new history binding must preserve previous source references")
        elif old_bindings != new_bindings:
            raise KnowledgeError("history bindings cannot change without a revision")

        old_topics = old_blocks.get("topics")
        new_topics = new_blocks.get("topics")
        if (old_topics is None) != (new_topics is None) or (
            old_topics is not None and old_topics["content"] != new_topics["content"]
        ):
            raise KnowledgeError("topic compiler cannot change a topics-list region")
        for key in COMPILER_FIELDS:
            if old_meta.get(key) != new_meta.get(key):
                changed.append("metadata:compiled")
        allowed_fields = set(COMPILER_FIELDS)
        if {
            key: value for key, value in old_meta.items() if key not in allowed_fields
        } != {
            key: value for key, value in new_meta.items() if key not in allowed_fields
        }:
            raise KnowledgeError("compiler changed owner metadata")
    elif note_type == "moc":
        if "topics" not in old_blocks or "topics" not in new_blocks:
            raise KnowledgeError(
                "MOC compiler write requires an existing topics marker pair"
            )
        if old_meta != new_meta:
            raise KnowledgeError("compiler cannot change MOC metadata")
        if old_blocks["topics"]["content"] != new_blocks["topics"]["content"]:
            changed.append("managed:topics")
        for name in ("current", "history"):
            old_region, new_region = old_blocks.get(name), new_blocks.get(name)
            if (old_region is None) != (new_region is None) or (
                old_region is not None
                and old_region["content"] != new_region["content"]
            ):
                raise KnowledgeError(
                    "MOC compiler cannot change topic summary/history regions"
                )
    else:
        raise KnowledgeError(
            "compiler can write only topic current/history or MOC topics regions"
        )

    updates = {key: value for key, value in new_meta.items()
               if key in COMPILER_FIELDS and old_meta.get(key) != value}
    if any(key in old_meta and key not in new_meta for key in COMPILER_FIELDS):
        raise KnowledgeError("compiler cannot remove generated metadata fields")
    expected = patch_frontmatter(before, updates) if updates else before
    region_names = ("current", "history") if note_type == "topic" else ("topics",)
    for name in region_names:
        expected = replace_managed(expected, name, new_blocks[name]["content"])
    if after != expected:
        raise KnowledgeError(
            "compiler changed bytes outside generated metadata and managed regions"
        )
    return sorted(set(changed))


def _validate_capture(
    relative: str, before: str | None, after: str, operation: str
) -> list[str]:
    parts = relative.split("/")
    if operation == "create":
        if not relative.startswith(ACE_PATHS["sources"] + "/"):
            raise KnowledgeError("new captures must use the sources subtree")
        metadata = _metadata(after)
        if (
            metadata.get("type") != "capture"
            or not isinstance(metadata.get("title"), str)
            or not metadata["title"].strip()
        ):
            raise KnowledgeError("new capture requires type=capture and a title")
        date_value = _date_string(metadata.get("date"))
        if date_value is None:
            raise KnowledgeError("new capture requires a real date")
        expected = re.compile(
            re.escape(ACE_PATHS["sources"]) + r"/(?:crypto|ai|development|learning|macro|career|life)/\d{2}-\d{2}/\d{6}_[a-z0-9_]+\.md"
        )
        if not expected.fullmatch(relative):
            raise KnowledgeError("new capture path must use the dated source layout")
        stem = Path(relative).stem
        capture_date = dt.date.fromisoformat(date_value)
        if not stem.startswith(capture_date.strftime("%y%m%d") + "_"):
            raise KnowledgeError("capture filename date does not match metadata")
        if relative.split("/")[3] != capture_date.strftime("%y-%m"):
            raise KnowledgeError("capture month directory does not match metadata")
        required = {
            "source",
            "origin",
            "kind",
            "tickers",
            "links",
            "importance",
            "tags",
            "aliases",
            "topics",
        }
        if not required <= set(metadata):
            raise KnowledgeError(
                f"capture is missing required fields: {sorted(required - set(metadata))}"
            )
        if not isinstance(metadata["source"], str) or not metadata["source"].strip():
            raise KnowledgeError("capture source must be nonempty text")
        if not isinstance(metadata["origin"], str) or not metadata["origin"].strip():
            raise KnowledgeError("capture origin must be nonempty text")
        if not isinstance(metadata["kind"], str) or metadata["kind"] not in {
            "hot",
            "trending",
            "digest",
            "deep",
            "forward",
            "post",
            "article",
            "paper",
            "video",
            "note",
        }:
            raise KnowledgeError("capture kind is invalid")
        if not isinstance(metadata["importance"], str) or metadata[
            "importance"
        ] not in {"low", "normal", "high"}:
            raise KnowledgeError("capture importance is invalid")
        for key in ("tickers", "links", "tags", "aliases", "topics"):
            if not isinstance(metadata[key], list):
                raise KnowledgeError(f"capture {key} must be a list")
        if any(not isinstance(value, str) for value in metadata["topics"]):
            raise KnowledgeError("capture topics must be paths")
        if not _valid_path_list(metadata["topics"]):
            raise KnowledgeError("capture topics must contain safe vault paths")
        errors, _warnings = _lint_one(relative, after)
        if errors:
            raise KnowledgeError(
                f"capture note does not satisfy knowledge/1: {errors[0]}"
            )
        return ["capture:create"]
    if (
        operation == "patch"
        and before is not None
        and after.startswith(before)
        and len(after) > len(before)
    ):
        old_meta, _ = parse_note(before)
        new_meta, _ = parse_note(after)
        if (
            old_meta != new_meta
            or old_meta is None
            or old_meta.get("type") != "capture"
        ):
            raise KnowledgeError(
                "capture append cannot modify metadata or non-capture notes"
            )
        capture_source_refs(old_meta)
        return ["capture:append"]
    raise KnowledgeError(
        "capture writer may only create captures or append to an existing capture"
    )


def _validate_daily(
    relative: str, before: str | None, after: str, operation: str, *, cutover_authorized: bool = False
) -> list[str]:
    expected = re.fullmatch(re.escape(ACE_PATHS["daily"]) + r"/(\d{2}-\d{2})/(\d{6})\.md", relative)
    if not expected:
        raise KnowledgeError("daily path must use the canonical calendar layout")
    year, month = int(expected.group(2)[:2]), int(expected.group(2)[2:4])
    day = int(expected.group(2)[4:6])
    try:
        date_value = dt.date(2000 + year, month, day)
    except ValueError as exc:
        raise KnowledgeError("daily path contains an invalid date") from exc
    if expected.group(1) != date_value.strftime("%y-%m"):
        raise KnowledgeError("daily month path does not match filename")
    errors, _warnings = _lint_one(relative, after)
    if errors:
        raise KnowledgeError(f"Daily note does not satisfy knowledge/1: {errors[0]}")
    metadata = _metadata(after)
    if (
        metadata.get("type") != "daily"
        or _date_string(metadata.get("date")) != date_value.isoformat()
    ):
        raise KnowledgeError("daily write requires matching type and date metadata")
    if not isinstance(metadata.get("title"), str) or not metadata["title"].strip():
        raise KnowledgeError("Daily note requires a title")
    if any(not isinstance(metadata.get(key), list) for key in ("aliases", "tags")):
        raise KnowledgeError("Daily aliases and tags must be lists")
    if type(metadata.get("daily_schema")) is not int or metadata["daily_schema"] != 3:
        raise KnowledgeError("daily write requires schema 3")
    if {item["key"] for item in _daily_owned_headers(relative, after)} != {"focus", "efforts", "atlas", "operations", "next"}:
        raise KnowledgeError("daily write requires all five managed regions")
    if operation == "create" and before is None:
        if not DAILY_FIELDS <= set(metadata):
            raise KnowledgeError(
                "new Daily note requires all renderer-owned metadata fields"
            )
        if not isinstance(metadata["stats"], dict) or not isinstance(
            metadata["stat_coverage"], dict
        ):
            raise KnowledgeError("new Daily statistics and coverage must be mappings")
        return ["daily:init"]
    if operation != "patch" or before is None:
        raise KnowledgeError(
            "daily writer may only create or patch a canonical Daily note"
        )

    old_metadata, old_body = parse_note(before)
    new_metadata, new_body = parse_note(after)
    if old_metadata is None or new_metadata is None:
        raise KnowledgeError("Daily notes require frontmatter")
    if (type(old_metadata.get("daily_schema")) is not int
            or (old_metadata["daily_schema"] != 3 and not (old_metadata["daily_schema"] == 2 and cutover_authorized))):
        raise KnowledgeError("Daily schema transition requires an authorized cutover migration")
    if "stats" in new_metadata and not isinstance(new_metadata["stats"], dict):
        raise KnowledgeError("Daily stats must be a mapping")
    if "stat_coverage" in new_metadata and not isinstance(
        new_metadata["stat_coverage"], dict
    ):
        raise KnowledgeError("Daily stat_coverage must be a mapping")
    changed_fields = {
        key
        for key in set(old_metadata) | set(new_metadata)
        if old_metadata.get(key) != new_metadata.get(key)
    }
    if not changed_fields <= DAILY_FIELDS:
        raise KnowledgeError(
            "Daily writer may change only daily_schema, stats, and stat_coverage metadata"
        )
    if any(key in old_metadata and key not in new_metadata for key in DAILY_FIELDS):
        raise KnowledgeError("Daily writer cannot remove renderer-owned metadata")
    old_sections = _daily_owned_headers(relative, before)
    new_sections = _daily_owned_headers(relative, after)
    old_by_key = {(item["key"], item["occurrence"]): item for item in old_sections}
    new_by_key = {(item["key"], item["occurrence"]): item for item in new_sections}
    old_protected_body = _without_ranges(
        old_body,
        [
            (
                item["start"] - _frontmatter_span(before)[2],
                item["end"] - _frontmatter_span(before)[2],
                item["label"],
            )
            for item in old_sections
        ],
    )
    new_protected_body = _without_ranges(
        new_body,
        [
            (
                item["start"] - _frontmatter_span(after)[2],
                item["end"] - _frontmatter_span(after)[2],
                item["label"],
            )
            for item in new_sections
        ],
    )
    if old_protected_body != new_protected_body or not _protected_bytes_match(
        relative, before, after, "daily"
    ):
        raise KnowledgeError("Daily writer changed TODO or another unowned section")

    updates = {key: value for key, value in new_metadata.items() if key in changed_fields}
    expected = patch_frontmatter(before, updates) if updates else before
    span = _frontmatter_span(expected)
    if span is None:
        raise KnowledgeError("Daily frontmatter disappeared during validation")
    expected = expected[: span[2]] + new_body
    if expected != after:
        raise KnowledgeError(
            "Daily writer changed YAML bytes outside a surgical renderer-owned metadata patch"
        )

    regions = [f"daily:metadata:{key}" for key in changed_fields]
    for key in set(old_by_key) | set(new_by_key):
        old_text = old_by_key.get(key, {}).get("text")
        new_text = new_by_key.get(key, {}).get("text")
        if old_text != new_text:
            regions.append(f"daily:section:{key[0]}:{key[1]}")
    if not _protected_bytes_match(relative, before, after, "daily"):
        raise KnowledgeError("Daily protected digest changed")
    return sorted(set(regions))


def _validate_daily_aliases(
    relative: str, before: str | None, after: str, operation: str
) -> list[str]:
    if relative != ACE_PATHS["aliases"] or operation != "patch" or before is None:
        raise KnowledgeError(
            "daily alias writer is restricted to effort alias updates"
        )
    old_data, old_alias_fields = _yaml_project_fields(before, "aliases")
    old_data, old_channel_fields = _yaml_project_fields(before, "slack_channels")
    new_data, new_alias_fields = _yaml_project_fields(after, "aliases")
    new_data, new_channel_fields = _yaml_project_fields(after, "slack_channels")
    if list(old_data) != list(new_data):
        raise KnowledgeError(
            "daily alias update cannot add, remove, or reorder project identities"
        )
    old_canonical, old_aliases = _alias_identity_owners(old_data)
    _alias_identity_owners(new_data)
    old_identities = set(old_canonical) | set(old_aliases)
    regions: list[str] = []
    for project, old_entry in old_data.items():
        if project.startswith("_"):
            if old_entry != new_data[project]:
                raise KnowledgeError(
                    "daily alias update cannot change non-project metadata"
                )
            continue
        old_project = old_entry or {}
        new_project = new_data[project] or {}
        if not isinstance(old_project, dict) or not isinstance(new_project, dict):
            raise KnowledgeError(f"project alias entry is not a mapping: {project}")
        mutable_fields = {"aliases", "slack_channels"}
        old_other = {
            key: value
            for key, value in old_project.items()
            if key not in mutable_fields
        }
        new_other = {
            key: value
            for key, value in new_project.items()
            if key not in mutable_fields
        }
        if old_other != new_other:
            raise KnowledgeError(
                f"daily alias update changed other project fields: {project}"
            )
        old_keys = [key for key in old_project if key not in mutable_fields]
        new_keys = [key for key in new_project if key not in mutable_fields]
        if old_keys != new_keys:
            raise KnowledgeError(
                f"daily alias update reordered project fields: {project}"
            )
        for field_name, old_fields, new_fields in (
            ("aliases", old_alias_fields, new_alias_fields),
            ("slack_channels", old_channel_fields, new_channel_fields),
        ):
            old_field, new_field = old_fields[project], new_fields[project]
            old_present = old_field["present"]
            new_present = new_field["present"]
            if field_name == "aliases" and old_present != new_present:
                raise KnowledgeError(
                    f"daily alias update cannot add or remove an aliases field: {project}"
                )
            if old_present and new_present:
                old_values = old_project.get(field_name)
                new_values = new_project.get(field_name)
            elif field_name == "slack_channels":
                old_values = old_project.get(field_name, [])
                new_values = new_project.get(field_name, [])
            else:
                old_values = new_values = []
            if (
                not isinstance(old_values, list)
                or not isinstance(new_values, list)
                or any(
                    not isinstance(value, str) or not value.strip()
                    for value in old_values + new_values
                )
            ):
                raise KnowledgeError(
                    f"{field_name} must be a nonempty string list: {project}"
                )
            normalized_values = (
                [normalize_alias(value) for value in new_values[len(old_values) :]]
                if field_name == "aliases"
                else new_values
            )
            if len(set(normalized_values)) != len(normalized_values):
                raise KnowledgeError(
                    f"daily alias update requires unique {field_name}: {project}"
                )
            if new_values[: len(old_values)] != old_values:
                raise KnowledgeError(
                    f"daily alias update may only append {field_name}: {project}"
                )
            additions = new_values[len(old_values) :]
            if field_name == "aliases" and any(
                normalize_alias(value) in old_identities for value in additions
            ):
                raise KnowledgeError(
                    f"daily alias update reuses an existing project identity: {project}"
                )
            if not additions:
                if (
                    old_present != new_present
                    or old_values != new_values
                    or old_field["raw"] != new_field["raw"]
                ):
                    raise KnowledgeError(
                        f"daily alias update changed existing {field_name} bytes: {project}"
                    )
                continue
            if not new_present:
                raise KnowledgeError(f"new {field_name} field is missing: {project}")
            old_comments = _yaml_comments(old_field["raw"])
            new_comments = _yaml_comments(new_field["raw"])
            comment_index = 0
            for comment in new_comments:
                if (
                    comment_index < len(old_comments)
                    and comment == old_comments[comment_index]
                ):
                    comment_index += 1
            if comment_index != len(old_comments):
                raise KnowledgeError(
                    f"daily alias update changed comments in {field_name}: {project}"
                )
            regions.append(f"daily:{field_name}:{project}")
    if not regions:
        raise KnowledgeError("daily alias update contains no approved additions")
    if not _protected_bytes_match(relative, before, after, "daily"):
        raise KnowledgeError(
            "daily alias update changed unrelated YAML bytes or comments"
        )
    return sorted(regions)


def _alias_identity_owners(
    data: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str]]:
    canonical: dict[str, str] = {}
    aliases: dict[str, str] = {}
    projects: dict[str, dict[str, Any]] = {}
    for project, entry in data.items():
        if not isinstance(project, str):
            raise KnowledgeError("project identity must be text")
        if project.startswith("_"):
            continue
        if not isinstance(entry, dict):
            raise KnowledgeError("project alias entry is not a mapping")
        normalized_project = normalize_alias(project)
        if not normalized_project or normalized_project in canonical:
            raise KnowledgeError(
                "project aliases contain ambiguous canonical identities"
            )
        canonical[normalized_project] = project
        projects[project] = entry

    for project, entry in projects.items():
        values = entry.get("aliases", [])
        if not isinstance(values, list) or any(
            not isinstance(value, str) or not value.strip() for value in values
        ):
            raise KnowledgeError("aliases must be a nonempty string list")
        for value in values:
            normalized = normalize_alias(value)
            canonical_owner = canonical.get(normalized)
            if canonical_owner is not None and canonical_owner != project:
                raise KnowledgeError("project alias crosses canonical identity")
            alias_owner = aliases.get(normalized)
            if alias_owner is not None and alias_owner != project:
                raise KnowledgeError("project aliases are ambiguous across projects")
            aliases[normalized] = project
    return canonical, aliases


def _validate_cleanup_topics(
    relative: str, old_meta: dict[str, Any], new_meta: dict[str, Any], root: str | None
) -> None:
    """A capture's topics may only gain existing Wiki topic paths (2026-11-01: captures were written with
    `topics: []`, so the nightly compile had no inputs); nothing is removed or reordered."""
    old_topics, new_topics = old_meta.get("topics"), new_meta.get("topics")
    if old_meta.get("type") != "capture":
        raise KnowledgeError("cleanup may change topics only on source captures")
    if not isinstance(old_topics, list) or not _valid_path_list(new_topics):
        raise KnowledgeError("cleanup topics must stay a list of vault paths")
    if new_topics[: len(old_topics)] != old_topics or len(new_topics) == len(old_topics):
        raise KnowledgeError("cleanup may only append topics")
    added = new_topics[len(old_topics):]
    if len(new_topics) > 3 or len(set(new_topics)) != len(new_topics):
        raise KnowledgeError("cleanup topics must be 1-3 unique paths")
    for path in added:
        if not path.startswith(ACE_PATHS["notes"] + "/") or not path.endswith(".md"):
            raise KnowledgeError("cleanup topics must be Atlas topic notes")
        if root is None or not os.path.isfile(_safe_path(root, path)):
            raise KnowledgeError(f"cleanup topic does not exist: {path}")
        if _metadata(Path(_safe_path(root, path)).read_text(encoding="utf-8")).get("type") != "topic":
            raise KnowledgeError("cleanup target must have type topic")


def _validate_cleanup(
    relative: str, before: str, after: str, root: str | None = None
) -> list[str]:
    old_meta, old_body = parse_note(before)
    new_meta, new_body = parse_note(after)
    if old_meta is None or new_meta is None or old_body != new_body:
        raise KnowledgeError("cleanup cannot add or change authored body text")
    old_copy, new_copy = dict(old_meta), dict(new_meta)
    if old_copy.get("topics") != new_copy.get("topics"):
        _validate_cleanup_topics(relative, old_meta, new_meta, root)
        if old_copy.get("tags") != new_copy.get("tags"):
            raise KnowledgeError("cleanup changes tags or topics, not both in one file")
        expected = patch_frontmatter(before, {"topics": new_meta["topics"]})
        if after != expected:
            raise KnowledgeError("cleanup changed bytes outside the topics value")
        return ["metadata:topics"]
    old_tags, new_tags = old_copy.pop("tags", None), new_copy.pop("tags", None)
    if (
        old_copy != new_copy
        or not isinstance(old_tags, list)
        or not isinstance(new_tags, list)
    ):
        raise KnowledgeError("cleanup may only normalize existing tags")
    if any(not isinstance(tag, str) for tag in old_tags + new_tags):
        raise KnowledgeError("cleanup tags must remain strings")
    if sorted({str(tag).strip().casefold() for tag in old_tags}) != sorted(
        {str(tag).strip().casefold() for tag in new_tags}
    ):
        raise KnowledgeError("cleanup cannot add or remove tag meaning")
    if new_tags != sorted(
        set(new_tags), key=lambda item: (str(item).casefold(), str(item))
    ):
        raise KnowledgeError("cleanup tags must be sorted and unique")
    expected = (
        patch_frontmatter(before, {"tags": new_tags})
        if old_tags != new_tags
        else before
    )
    if after != expected:
        raise KnowledgeError("cleanup changed bytes outside the tags value")
    return ["metadata:tags"] if old_tags != new_tags else []


def _validate_migration(relative: str, before: str, after: str) -> list[str]:
    old_meta, old_body = parse_note(before)
    new_meta, new_body = parse_note(after)
    if old_meta is None or new_meta is None:
        raise KnowledgeError("migration must preserve authored body bytes")
    topic_init = (
        new_body == old_body + TOPIC_INIT_SUFFIX
        and old_body.endswith("\n")
        and not managed_blocks(before)
        and new_meta.get("type") == "topic"
    )
    if old_body != new_body and not topic_init:
        raise KnowledgeError("migration must preserve authored body bytes")
    if old_meta.get("title") not in (None, "") and old_meta.get("title") != new_meta.get("title"):
        raise KnowledgeError("migration must preserve existing source titles")
    if ("type" in old_meta) != ("type" in new_meta) or old_meta.get("type") != new_meta.get("type"):
        raise KnowledgeError("migration must preserve the original semantic type")
    changed_keys = {
        key
        for key in set(old_meta) | set(new_meta)
        if (key in old_meta) != (key in new_meta) or old_meta.get(key) != new_meta.get(key)
    }
    if not changed_keys:
        return []
    if not changed_keys <= MIGRATION_FIELDS:
        raise KnowledgeError("migration changed unapproved semantic metadata")
    if "title" in changed_keys and (
        old_meta.get("title") not in (None, "")
        or not isinstance(new_meta.get("title"), str)
        or new_meta["title"] != _evidenced_title(relative, new_body)
    ):
        raise KnowledgeError("migration may only add a missing title from the note's own H1 or filename")
    topic_changes = changed_keys & TOPIC_INIT_FIELDS
    if topic_changes and not (
        topic_init
        and new_meta.get("date_compiled") is None
        and new_meta.get("compiled_from") == []
        and new_meta.get("summary_hash") == hash_bytes(b"")
        and new_meta.get("input_digest") == input_digest([])
        and all(new_meta.get(key) == (old_meta.get(key) if old_meta.get(key) is not None else []) for key in ("mocs", "projects"))
        and new_meta.get("legacy_compiled_from") == (old_meta.get("compiled_from") or None)
        and old_meta.get("legacy_compiled_from") is None
    ):
        raise KnowledgeError("migration may only initialise an uncompiled topic and keep its legacy provenance verbatim")
    daily_changes = changed_keys & DAILY_FIELDS
    if daily_changes and (
        new_meta.get("type") != "daily"
        or any(old_meta.get(key) is not None for key in daily_changes)
        or any(new_meta.get(key) != MIGRATION_DAILY_INIT[key] for key in daily_changes)
    ):
        raise KnowledgeError("migration may only initialise absent Daily schema fields to unknown statistics")
    updates = {key: new_meta[key] for key in sorted(changed_keys) if key in new_meta}
    if any(key in old_meta and key not in new_meta for key in changed_keys):
        raise KnowledgeError("migration cannot remove existing metadata keys")
    expected = patch_frontmatter(before, updates)
    if topic_init:
        expected += TOPIC_INIT_SUFFIX
    if after != expected:
        raise KnowledgeError(
            "migration changed bytes outside approved semantic metadata"
        )
    return ["metadata:semantic"]


def _validate_sync(
    relative: str, before: str | None, after: str, operation: str
) -> list[str]:
    allowed, reason = eligibility(relative, after if relative.endswith(".md") else None)
    if not allowed:
        raise KnowledgeError(f"sync target is excluded: {reason}")
    if Path(relative).suffix.casefold() != ".md":
        raise KnowledgeError("sync writer accepts only explicit UTF-8 Markdown outputs")
    if operation not in {"create", "patch"}:
        raise KnowledgeError("sync supports only exact creates and patches")
    for value in (before, after):
        if value is None:
            continue
        blocks = managed_blocks(value)
        if blocks or _sealed_ranges(value):
            raise KnowledgeError("sync writer cannot change managed or sealed outputs")
        _metadata, body = parse_note(value)
        if _tracking_ranges(relative, body, value):
            raise KnowledgeError(
                "sync writer cannot change sealed Project Tracking sections"
            )
    if before == after:
        return []
    return ["sync:exact"]


def _validate_patch(
    relative: str, writer: str, before: str | None, after: str | None, operation: str,
    root: str | os.PathLike[str] | None = None, lease: Any = None,
) -> list[str]:
    if operation == "remove":
        return _validate_remove(relative, writer)
    if operation not in {"create", "patch"}:
        raise KnowledgeError(f"unsupported file operation: {operation}")
    if after is None:
        raise KnowledgeError("create/patch requires complete UTF-8 content")
    if "\x00" in after:
        raise KnowledgeError("NUL bytes are not valid UTF-8 Markdown content")
    daily_project_target = (
        _classify_daily_project_target(relative) if writer in {"daily", "daily-project"} else None
    )
    if writer == "daily-project" and daily_project_target is None:
        raise KnowledgeError("daily-project writer is restricted to effort refresh targets")
    if writer == "daily":
        log = re.fullmatch(re.escape(ACE_PATHS["logs"]) + r"/(\d{6})\.md", relative)
        if log:
            date_name = log.group(1)
            try:
                dt.datetime.strptime(date_name, "%y%m%d")
            except ValueError as exc:
                raise KnowledgeError("daily log date is invalid") from exc
            marker = f"<!-- daily:log:{date_name} -->\n"
            if not after.startswith(marker) or (before is not None and not before.startswith(marker)):
                raise KnowledgeError("daily log marker missing or collision")
            if (operation == "create") != (before is None):
                raise KnowledgeError("daily log operation does not match existing file")
            return ["daily:log"] if before != after else []
    if writer in {"daily", "daily-project"} and daily_project_target == "aliases":
        return _validate_daily_aliases(relative, before, after, operation)
    allowed, reason = eligibility(relative, after if relative.endswith(".md") else None)
    if not allowed:
        if daily_project_target is None:
            raise KnowledgeError(f"target is excluded: {reason}")
        if relative.endswith(".md"):
            content_allowed, content_reason = content_eligibility(after)
            if not content_allowed:
                raise KnowledgeError(f"target is excluded: {content_reason}")
    if writer == "capture":
        return _validate_capture(relative, before, after, operation)
    if writer in {"daily", "daily-project"}:
        if daily_project_target == "hub":
            return _validate_daily_project_hub(relative, before, after, operation)
        if daily_project_target in _DAILY_PROJECT_FILE_LABELS:
            return _validate_daily_project_file(
                relative, daily_project_target, before, after, operation
            )
        authorized = (before is not None and root is not None and lease is not None
                      and _daily_cutover_authorized(os.fspath(root), relative, before, lease))
        return _validate_daily(relative, before, after, operation, cutover_authorized=authorized)
    if writer == "compiler":
        if operation != "patch" or before is None:
            raise KnowledgeError("compiler cannot create or remove notes")
        return _validate_compiler_diff(relative, before, after, lease)
    if writer == "cleanup":
        if operation != "patch" or before is None:
            raise KnowledgeError("cleanup can only patch existing metadata")
        return _validate_cleanup(relative, before, after, None if root is None else os.fspath(root))
    if writer == "migration":
        if operation != "patch" or before is None:
            raise KnowledgeError(
                "migration metadata patch must target an existing note"
            )
        return _validate_migration(relative, before, after)
    if writer == "sync":
        return _validate_sync(relative, before, after, operation)
    raise KnowledgeError(f"writer cannot apply file changes: {writer}")


def _validate_remove(relative: str, writer: str) -> list[str]:
    if writer != "migration":
        raise KnowledgeError("only reviewed migration entries may remove files")
    if not re.fullmatch(r"\d{6}\.md", relative):
        raise KnowledgeError(
            "migration removal is limited to duplicate root Daily notes"
        )
    date_name = Path(relative).stem
    year, month, day = int(date_name[:2]), int(date_name[2:4]), int(date_name[4:6])
    try:
        date_value = dt.date(2000 + year, month, day)
    except ValueError as exc:
        raise KnowledgeError(
            "root Daily removal path contains an invalid date"
        ) from exc
    if date_value.strftime("%y%m%d") != date_name:
        raise KnowledgeError("root Daily removal path contains an invalid date")
    canonical = f"{ACE_PATHS['daily']}/{date_value:%y-%m}/{date_name}.md"
    return [f"migration:duplicate-daily:{canonical}"]


def _reject_legacy_daily(root: str | os.PathLike[str]) -> None:
    with os.scandir(root) as entries:
        for entry in entries:
            if re.fullmatch(r"\d{6}\.md", entry.name) and (
                entry.is_file(follow_symlinks=False) or entry.is_symlink()
            ):
                raise KnowledgeError(
                    f"root-level Daily note requires migration before runtime writes: {entry.name}"
                )


def _git_head(root: str | os.PathLike[str]) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", os.fspath(root), "rev-parse", "--verify", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    value = result.stdout.strip().lower()
    return value if result.returncode == 0 and _HEX_GIT.fullmatch(value) else None


def _validated_manifest(
    root: str, manifest: dict[str, Any], lease: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    return _validated_manifest_core(root, manifest, lease, None)


def _validated_manifest_core(
    root: str,
    manifest: dict[str, Any],
    lease: Any,
    recovery_entries: dict[str, dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise KnowledgeError("manifest schema mismatch")
    required_manifest = {
        "schema",
        "release",
        "run_id",
        "root",
        "baseline",
        "writer",
        "files",
        "moves",
        "conflicts",
    }
    if not required_manifest <= set(manifest):
        raise KnowledgeError("manifest is missing frozen fields")
    writer = manifest.get("writer")
    if writer not in _ALLOWED_WRITERS:
        raise KnowledgeError("manifest writer is invalid")
    require_lease(lease, root, writer)
    if manifest.get("release") != lease.release:
        raise KnowledgeError("manifest release does not match active lease")
    if not isinstance(manifest.get("run_id"), str) or not manifest["run_id"].strip():
        raise KnowledgeError("manifest run_id is required")
    if os.path.realpath(os.fspath(root)) != lease.vault:
        raise KnowledgeError("manifest root does not match installed vault")
    if manifest.get("root") != lease.vault:
        raise KnowledgeError("manifest root binding mismatch")
    if manifest.get("conflicts"):
        raise KnowledgeError("manifest contains unresolved conflicts")
    baseline = manifest.get("baseline")
    if baseline is not None and (
        not isinstance(baseline, str) or not re.fullmatch(r"[0-9a-f]{40,64}", baseline)
    ):
        raise KnowledgeError("manifest baseline must be a Git HEAD or explicit null")
    if baseline != _git_head(root):
        raise KnowledgeError(
            "manifest Git baseline changed or does not match repository state"
        )
    if writer == "daily":
        _reject_legacy_daily(root)

    files = manifest.get("files")
    moves = manifest.get("moves")
    if not isinstance(files, list) or not isinstance(moves, list):
        raise KnowledgeError("manifest files and moves must be lists")
    if writer == "daily":
        paths = [item.get("path") for item in files if isinstance(item, dict)]
        daily_pattern = re.escape(ACE_PATHS["daily"]) + r"/(\d{2}-\d{2})/(\d{6})\.md"
        log_pattern = re.escape(ACE_PATHS["logs"]) + r"/(\d{6})\.md"
        days = [m.group(2) for path in paths if isinstance(path, str) for m in [re.fullmatch(daily_pattern, path)] if m]
        logs = [m.group(1) for path in paths if isinstance(path, str) for m in [re.fullmatch(log_pattern, path)] if m]
        if len(days) != 1 or days != logs or moves:
            raise KnowledgeError("daily manifest requires exactly one same-date note and log pair")
    normalized_files: list[dict[str, Any]] = []
    normalized_moves: list[dict[str, Any]] = []
    claimed: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            raise KnowledgeError("manifest file entry must be a mapping")
        required_entry = {
            "path",
            "operation",
            "regions",
            "before_sha256",
            "after_sha256",
            "protected_sha256",
        }
        if not required_entry <= set(item):
            raise KnowledgeError("manifest file entry is missing frozen fields")
        relative = _safe_relative(item.get("path"))
        if relative in claimed:
            raise KnowledgeError(f"duplicate manifest path: {relative}")
        claimed.add(relative)
        operation = item.get("operation")
        if operation not in {"create", "patch", "remove"}:
            raise KnowledgeError(f"invalid operation for {relative}")
        reviewed = item.get("reviewed", False)
        if operation == "remove" and (writer != "migration" or reviewed is not True):
            raise KnowledgeError(
                "remove requires an explicitly reviewed migration entry"
            )
        if writer == "sync" and reviewed is not True:
            raise KnowledgeError(
                "sync output requires an explicitly reviewed exact entry"
            )
        if operation == "remove":
            expected_regions = _validate_remove(relative, writer)
            if item.get("after_sha256") is not None or item.get("content") is not None:
                raise KnowledgeError(
                    f"{relative}: remove must have null after hash and content"
                )
        else:
            raw_content = item.get("content")
            if not isinstance(raw_content, str):
                raise KnowledgeError(f"{relative}: content must be complete UTF-8 text")
            after_bytes = raw_content.encode("utf-8")
            if (
                not _is_sha(item.get("after_sha256"))
                or hash_bytes(after_bytes) != item["after_sha256"]
            ):
                raise KnowledgeError(
                    f"{relative}: after_sha256 does not match submitted content"
                )
            after_text = raw_content
            daily_project_target = (
                _classify_daily_project_target(relative) if writer in {"daily", "daily-project"} else None
            )
            policy_aliases = writer in {"daily", "daily-project"} and daily_project_target == "aliases"
            daily_log = writer == "daily" and re.fullmatch(re.escape(ACE_PATHS["logs"]) + r"/\d{6}\.md", relative)
            allowed, reason = eligibility(
                relative, after_text if relative.endswith(".md") else None
            )
            if not allowed and not policy_aliases and not daily_log:
                if daily_project_target is None:
                    raise KnowledgeError(f"{relative}: excluded target: {reason}")
                if relative.endswith(".md"):
                    content_allowed, content_reason = content_eligibility(after_text)
                    if not content_allowed:
                        raise KnowledgeError(
                            f"{relative}: excluded target: {content_reason}"
                        )
            absolute = _safe_path(root, relative, for_write=True)
            if daily_project_target in {"activity", "decisions"} and not (
                _daily_project_hub_exists(root, relative)
            ):
                raise KnowledgeError(
                    f"{relative}: daily project output requires an existing project hub"
                )
            current_hash = _current_hash(absolute)
            recorded_entry = (
                recovery_entries.get(relative) if recovery_entries is not None else None
            )
            if recorded_entry is None:
                before_bytes = (
                    Path(absolute).read_bytes() if current_hash is not None else None
                )
                before_hash = current_hash
            else:
                before_bytes = _decode_b64(recorded_entry.get("before_b64"))
                before_hash = (
                    hash_bytes(before_bytes) if before_bytes is not None else None
                )
            expected_before = item.get("before_sha256")
            if before_hash != expected_before:
                raise KnowledgeError(f"{relative}: before_sha256 mismatch")
            exists = before_bytes is not None
            if operation == "create" and exists:
                raise KnowledgeError(f"{relative}: create target already exists")
            if operation != "create" and not exists:
                raise KnowledgeError(f"{relative}: patch target is missing")
            before_text = (
                before_bytes.decode("utf-8") if before_bytes is not None else None
            )
            expected_protected = item.get("protected_sha256")
            if operation == "create":
                if before_hash is not None or expected_protected is not None:
                    raise KnowledgeError(
                        f"{relative}: create requires null before and protected hashes"
                    )
            elif not _is_sha(expected_protected):
                raise KnowledgeError(f"{relative}: patch requires a protected SHA-256")
            protected_source = before_text or ""
            if (
                operation != "create"
                and protected_digest(relative, protected_source, writer)
                != expected_protected
            ):
                raise KnowledgeError(f"{relative}: protected_sha256 mismatch")
            if (
                writer in {"daily", "daily-project"}
                and relative == ACE_PATHS["aliases"]
                and operation == "create"
            ):
                raise KnowledgeError(
                    "daily alias writer cannot create the effort aliases file"
                )
            expected_regions = _validate_patch(
                relative, writer, before_text, after_text, operation, root, lease
            )
            regions = item.get("regions")
            if (
                not isinstance(regions, list)
                or any(not isinstance(region, str) for region in regions)
                or sorted(set(regions)) != sorted(expected_regions)
            ):
                raise KnowledgeError(
                    f"{relative}: submitted regions do not match policy-derived ownership"
                )
            if operation != "create" and writer not in {
                "compiler",
                "cleanup",
                "migration",
            }:
                if not _protected_bytes_match(
                    relative, before_text or "", after_text, writer
                ) and writer not in {
                    "capture",
                    "daily",
                    "daily-project",
                    "sync",
                }:
                    raise KnowledgeError(f"{relative}: protected content changed")
            if writer in {"compiler", "cleanup", "migration"}:
                comparison_after = after_text
                if writer == "compiler" and before_text is not None:
                    old_blocks, new_blocks = (
                        managed_blocks(before_text),
                        managed_blocks(after_text),
                    )
                    if "history" in old_blocks and "history" in new_blocks:
                        comparison_after = replace_managed(
                            after_text, "history", old_blocks["history"]["content"]
                        )
                if not _protected_bytes_match(
                    relative, before_text or "", comparison_after, writer
                ):
                    raise KnowledgeError(f"{relative}: protected digest changed")
            normalized_files.append(
                {
                    "path": relative,
                    "operation": "noop"
                    if operation == "patch" and before_bytes == after_bytes
                    else operation,
                    "before_sha256": before_hash,
                    "after_sha256": item.get("after_sha256"),
                    "before_content": before_bytes,
                    "content": after_bytes,
                    "regions": expected_regions,
                }
            )
            continue

        absolute = _safe_path(root, relative, for_write=True)
        current_hash = _current_hash(absolute)
        recorded_entry = (
            recovery_entries.get(relative) if recovery_entries is not None else None
        )
        if recorded_entry is None:
            if current_hash is None:
                raise KnowledgeError(f"{relative}: removal source is missing")
            before_bytes = Path(absolute).read_bytes()
        else:
            before_bytes = _decode_b64(recorded_entry.get("before_b64"))
            if before_bytes is None:
                raise KnowledgeError(f"{relative}: removal before bytes are missing")
        before_hash = hash_bytes(before_bytes)
        if before_hash != item.get("before_sha256"):
            raise KnowledgeError(f"{relative}: before_sha256 mismatch")
        expected_protected = item.get("protected_sha256")
        try:
            before_text = before_bytes.decode("utf-8")
            daily_metadata = _metadata(before_text)
            source_date = dt.date(
                2000 + int(Path(relative).stem[:2]),
                int(Path(relative).stem[2:4]),
                int(Path(relative).stem[4:6]),
            )
        except (UnicodeDecodeError, ValueError, KnowledgeError) as exc:
            raise KnowledgeError(
                f"{relative}: removal source is not a valid UTF-8 Daily note"
            ) from exc
        if (
            daily_metadata.get("type") != "daily"
            or _date_string(daily_metadata.get("date")) != source_date.isoformat()
        ):
            raise KnowledgeError(
                f"{relative}: removal source type/date does not match Daily path"
            )
        if (
            not _is_sha(expected_protected)
            or protected_digest(relative, before_text, writer) != expected_protected
        ):
            raise KnowledgeError(f"{relative}: protected_sha256 mismatch")
        if item.get("after_sha256") is not None or item.get("content") is not None:
            raise KnowledgeError(
                f"{relative}: remove must have null after hash and content"
            )
        canonical = expected_regions[0].split(":", 2)[2]
        canonical_path = _safe_path(root, canonical, for_write=True)
        if (
            not os.path.isfile(canonical_path)
            or hash_bytes(Path(canonical_path).read_bytes()) != before_hash
        ):
            raise KnowledgeError(
                f"{relative}: duplicate Daily pair is missing or divergent"
            )
        normalized_files.append(
            {
                "path": relative,
                "operation": "remove",
                "before_sha256": before_hash,
                "after_sha256": None,
                "before_content": before_bytes,
                "content": None,
                "regions": expected_regions,
            }
        )

    for move in moves:
        if not isinstance(move, dict) or move.get("reviewed") is not True:
            raise KnowledgeError("moves require explicit reviewed entries")
        if not {"from", "to", "before_sha256"} <= set(move):
            raise KnowledgeError("move entry is missing frozen fields")
        if writer != "migration":
            raise KnowledgeError("only migration may move files")
        source = _safe_relative(move.get("from"))
        target = _safe_relative(move.get("to"))
        if source == target or source in claimed or target in claimed:
            raise KnowledgeError("move paths conflict with another manifest entry")
        claimed.update({source, target})
        source_abs = _safe_path(root, source, for_write=True)
        target_abs = _safe_path(root, target, for_write=True)
        source_hash = _current_hash(source_abs)
        target_hash = _current_hash(target_abs)
        recorded_entry = (
            recovery_entries.get(source) if recovery_entries is not None else None
        )
        if recorded_entry is None:
            if source_hash is None or target_hash is not None:
                raise KnowledgeError(f"move target conflict: {source} -> {target}")
            before_bytes = Path(source_abs).read_bytes()
        else:
            before_bytes = _decode_b64(recorded_entry.get("before_b64"))
            if before_bytes is None:
                raise KnowledgeError(f"move source bytes are missing: {source}")
        before_hash = hash_bytes(before_bytes)
        if move.get("before_sha256") != before_hash:
            raise KnowledgeError(f"move source changed: {source}")
        if not re.fullmatch(r"\d{6}\.md", source) or not re.fullmatch(
            re.escape(ACE_PATHS["daily"]) + r"/\d{2}-\d{2}/\d{6}\.md", target
        ):
            raise KnowledgeError(
                "migration moves are limited to root Daily canonicalization"
            )
        source_date = Path(source).stem
        try:
            parsed_date = dt.date(
                2000 + int(source_date[:2]),
                int(source_date[2:4]),
                int(source_date[4:6]),
            )
            source_text = before_bytes.decode("utf-8")
            source_metadata = _metadata(source_text)
        except (ValueError, UnicodeDecodeError, KnowledgeError) as exc:
            raise KnowledgeError(
                f"migration Daily source is invalid: {source}"
            ) from exc
        if (
            source_metadata.get("type") != "daily"
            or _date_string(source_metadata.get("date")) != parsed_date.isoformat()
        ):
            raise KnowledgeError(
                f"migration Daily source semantic date does not match path: {source}"
            )
        expected_target = f"{ACE_PATHS['daily']}/{parsed_date:%y-%m}/{source_date}.md"
        if target != expected_target:
            raise KnowledgeError("root Daily move target does not match source date")
        normalized_moves.append(
            {
                "from": source,
                "to": target,
                "before_sha256": before_hash,
                "content": before_bytes,
            }
        )

    digest = hash_bytes(
        json.dumps(
            manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    )
    return normalized_files, normalized_moves, digest


def _state_paths(
    lease: Any, journal: str | os.PathLike[str], receipt: str | os.PathLike[str]
) -> tuple[str, str]:
    return (
        _scratch_path(lease, journal),
        _scratch_path(lease, receipt),
    )


def _scratch_path(lease: Any, path: str | os.PathLike[str]) -> str:
    if not isinstance(lease, _Lease) or not lease.project_root or not lease.vault:
        raise KnowledgeError("private journal owner bindings are required")
    raw = os.fspath(path)
    absolute = os.path.abspath(
        raw if os.path.isabs(raw) else os.path.join(lease.project_root, raw)
    )
    owners = sorted({lease.project_root, lease.vault}, key=len, reverse=True)
    for owner in owners:
        private_root = os.path.join(owner, ".gjc")
        try:
            if (
                os.path.commonpath([private_root, absolute]) != private_root
                or absolute == private_root
            ):
                continue
        except ValueError:
            continue
        cursor = owner
        relative = os.path.relpath(absolute, owner)
        if not relative.startswith(f".gjc{os.sep}"):
            continue
        for part in relative.split(os.sep):
            cursor = os.path.join(cursor, part)
            if os.path.lexists(cursor) and os.path.islink(cursor):
                raise KnowledgeError(
                    "journal and receipt paths cannot traverse symlinks"
                )
        return absolute
    raise KnowledgeError(
        "journal and receipt must be under project_root/.gjc or vault/.gjc"
    )


def _fsync_directory(path: str) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_json_atomic(path: str, value: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    if os.path.islink(parent) or os.path.islink(path):
        raise KnowledgeError("journal/receipt path cannot be a symlink")
    payload = (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    descriptor, temp_path = tempfile.mkstemp(prefix=".knowledge-", dir=parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
        _fsync_directory(parent)
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp_path)
        raise


def _write_private_json_atomic(path: str, value: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    if os.path.islink(parent) or os.path.islink(path):
        raise KnowledgeError("receipt path cannot be a symlink")
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    descriptor, temporary = tempfile.mkstemp(prefix=".knowledge-", dir=parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), 0o400)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _fsync_directory(parent)
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def _read_json(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as stream:
            value = json.load(stream)
    except (OSError, json.JSONDecodeError) as exc:
        raise KnowledgeError(f"cannot read journal/state JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise KnowledgeError("journal/state must be a JSON object")
    return value


def _current_hash(path: str) -> str | None:
    if not os.path.lexists(path):
        return None
    if os.path.islink(path) or not os.path.isfile(path):
        raise KnowledgeError(f"target is not a regular file: {path}")
    return hash_bytes(Path(path).read_bytes())


def _daily_import_blob_hash(root: str, commit: str, relative: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", root, "show", f"{commit}:{relative}"],
            check=False, capture_output=True,
        )
    except OSError:
        return None
    return hash_bytes(result.stdout) if result.returncode == 0 else None


def _daily_source_commit(lease: Any) -> str:
    """The pre-migration vault commit the Daily history is imported from: the installed anchor's old_commit."""
    require_lease(lease, lease.vault, "migration")
    _require_crosswalk_hold(lease)
    install, _state = _runtime_documents(lease.runtime)
    anchor = install.get("crosswalk")
    if not isinstance(anchor, dict) or not re.fullmatch(r"[0-9a-f]{40}", str(anchor["pins"].get("old_commit", ""))):
        raise KnowledgeError("daily import source anchor unavailable")
    return anchor["pins"]["old_commit"]


def _daily_target_commit(lease: Any) -> str:
    require_lease(lease, lease.vault, "migration")
    _require_crosswalk_hold(lease)
    install, _state = _runtime_documents(lease.runtime)
    anchor = install.get("crosswalk")
    commit = _git_head(lease.vault)
    if not isinstance(anchor, dict) or commit is None:
        raise KnowledgeError("daily import final tree anchor unavailable")
    result = subprocess.run(["git", "-C", lease.vault, "rev-parse", "HEAD^{tree}"],
                            capture_output=True, text=True, check=False)
    if result.returncode or result.stdout.strip() != anchor["pins"]["final_tree"]:
        raise KnowledgeError("daily import target is not the final published tree")
    if _crosswalk_rows_applicable(lease):
        manifest = _read_json(os.path.join(lease.runtime, "crosswalk-evidence", "manifest.json"))
        _crosswalk_check_rows_receipt(lease, manifest)
    return commit


def is_partial_current_note(content: str, date: str) -> bool:
    """Recognize the uncollected cutover-day before-image."""
    if not isinstance(content, str) or not content.startswith("---\n") or "\n---\n" not in content[4:]:
        return False
    frontmatter, body = content[4:].split("\n---\n", 1)
    try:
        metadata = yaml.safe_load(frontmatter)
        if not isinstance(date, str) or not re.fullmatch(r"\d{6}", date):
            return False
        expected = dt.datetime.strptime("20" + date, "%Y%m%d").date().isoformat()
    except (yaml.YAMLError, ValueError):
        return False
    if not isinstance(metadata, dict):
        return False
    stats = metadata.get("stats")
    return (metadata.get("type") == "daily" and str(metadata.get("date")) == expected
            and type(metadata.get("daily_schema")) is int and metadata["daily_schema"] == 2
            and isinstance(stats, dict) and set(stats) == {"github", "slack", "sessions"}
            and all(value is None for value in stats.values()) and "<!-- daily:" not in body)


def issue_daily_cutover_authorization(ledger_path: str | os.PathLike[str], lease: Any) -> dict[str, Any] | None:
    """Issue the single partial-day authorization from the frozen V1 Git image."""
    if not isinstance(lease, _Lease) or lease.writer != "migration" or not lease.maintenance:
        raise KnowledgeError("a migration maintenance lease is required")
    require_lease(lease, lease.vault, "migration")
    ledger_file = os.path.abspath(os.fspath(ledger_path))
    private_root = os.path.join(lease.vault, ".gjc", "evidence", "daily-import")
    if os.path.dirname(ledger_file) != private_root:
        raise KnowledgeError("daily import ledger must be in the staged imports directory")
    _reject_symlink_path(lease.vault, os.path.relpath(ledger_file, lease.vault))
    if not os.path.isfile(ledger_file) or stat.S_IMODE(os.stat(ledger_file).st_mode) != 0o600:
        raise KnowledgeError("daily import ledger must be private")
    raw = Path(ledger_file).read_bytes()
    try:
        ledger = json.loads(raw)
        partial = ledger["cutover_partial"]
        cutover = dt.datetime.strptime(ledger["cutover_date"], "%y%m%d").date()
        commit = ledger["target_commit"]
        if (ledger["schema"] != "daily-import-ledger/1" or ledger["target_root"] != lease.vault
                or commit != _daily_target_commit(lease)):
            raise KnowledgeError("daily cutover ledger binding mismatch")
        if partial is None:
            return None
        path = f'{ACE_PATHS["daily"]}/{cutover:%y-%m}/{cutover:%y%m%d}.md'
        if (not isinstance(partial, dict) or set(partial) != {"date", "path", "sha256"}
                or partial["date"] != cutover.isoformat() or partial["path"] != path
                or not _is_sha(partial["sha256"])):
            raise KnowledgeError("daily cutover partial binding invalid")
        _reject_symlink_path(lease.vault, path)
        if (_current_hash(_safe_path(lease.vault, path)) != partial["sha256"]
                or _daily_import_blob_hash(lease.vault, commit, path) != partial["sha256"]):
            raise KnowledgeError("daily cutover before image mismatch")
        before = Path(_safe_path(lease.vault, path)).read_bytes()
        if hash_bytes(before) != partial["sha256"] or not is_partial_current_note(before.decode("utf-8"), ledger["cutover_date"]):
            raise KnowledgeError("daily cutover note is not an uncollected partial day")
        require_lease(lease, lease.vault, "migration")
        if Path(ledger_file).read_bytes() != raw or _current_hash(_safe_path(lease.vault, path)) != partial["sha256"]:
            raise KnowledgeError("daily cutover source changed")
        receipt = {"schema": "daily-cutover/1", "target_root": lease.vault, "target_commit": commit,
                   "ledger_sha256": hash_bytes(raw), "cutover_partial": partial}
        relative = ".gjc/evidence/daily-records/cutover.json"
        _reject_symlink_path(lease.vault, relative)
        destination = _safe_path(lease.vault, relative, for_write=True)
        if os.path.exists(destination) and _read_json(destination) != receipt:
            raise KnowledgeError("daily cutover authorization already differs")
        if not os.path.exists(destination):
            _write_private_json_atomic(destination, receipt)
        return receipt
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise KnowledgeError("daily cutover ledger invalid") from exc


def _daily_cutover_authorized(root: str, relative: str, before: str, lease: Any) -> bool:
    authorization = ".gjc/evidence/daily-records/cutover.json"
    _reject_symlink_path(root, authorization)
    path = _safe_path(root, authorization)
    if not os.path.exists(path):
        return False
    if not os.path.isfile(path) or stat.S_IMODE(os.stat(path).st_mode) != 0o400:
        raise KnowledgeError("daily cutover authorization is unsafe")
    receipt = _read_json(path)
    partial = receipt.get("cutover_partial")
    if (receipt.get("schema") != "daily-cutover/1" or receipt.get("target_root") != lease.vault
            or not isinstance(receipt.get("target_commit"), str) or not _HEX_GIT.fullmatch(receipt["target_commit"])
            or not _is_sha(receipt.get("ledger_sha256")) or not isinstance(partial, dict)):
        raise KnowledgeError("daily cutover authorization is invalid")
    return (partial.get("path") == relative and partial.get("sha256") == hash_bytes(before.encode("utf-8"))
            and _date_string(_metadata(before).get("date")) == partial.get("date"))


def issue_daily_import_receipt(ledger_path: str | os.PathLike[str], date: str, lease: Any) -> dict[str, Any]:
    """Bind one pre-cutover day to a frozen private source, never to a Daily apply."""
    if not isinstance(lease, _Lease):
        raise KnowledgeError("a migration lease is required")
    require_lease(lease, lease.vault, "migration")
    private_root = os.path.join(lease.vault, ".gjc", "evidence", "daily-import")
    path = os.path.abspath(os.fspath(ledger_path))
    if os.path.dirname(path) != private_root:
        raise KnowledgeError("daily import ledger must be in the staged imports directory")
    _reject_symlink_path(lease.vault, os.path.relpath(path, lease.vault))
    if not os.path.isfile(path) or os.path.islink(path) or stat.S_IMODE(os.stat(path).st_mode) != 0o600:
        raise KnowledgeError("daily import ledger must be a private regular file")
    raw = Path(path).read_bytes()

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise KnowledgeError("duplicate daily import ledger key")
            result[key] = value
        return result

    try:
        ledger = json.loads(raw, object_pairs_hook=unique)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise KnowledgeError("invalid daily import ledger") from exc
    if not isinstance(ledger, dict) or set(ledger) != {"schema", "cutover_date", "cutover_partial", "source_root", "source_commit", "target_root", "target_commit", "days", "missing_dates"}:
        raise KnowledgeError("invalid daily import ledger fields")
    source_root = ledger.get("source_root")
    source_commit = _daily_source_commit(lease)
    target_commit = _daily_target_commit(lease)
    if (not isinstance(source_root, str) or not os.path.isabs(source_root) or os.path.realpath(source_root) != source_root
            or ledger["schema"] != "daily-import-ledger/1"
            or ledger["target_root"] != lease.vault or ledger["source_commit"] != source_commit
            or ledger["target_commit"] != target_commit or _git_head(source_root) != source_commit
            or _git_head(lease.vault) != target_commit):
        raise KnowledgeError("daily import ledger binding mismatch")

    def day(value: Any) -> dt.date:
        if not isinstance(value, str) or not re.fullmatch(r"\d{6}", value):
            raise KnowledgeError("daily import date is invalid")
        try:
            return dt.date(2000 + int(value[:2]), int(value[2:4]), int(value[4:]))
        except ValueError as exc:
            raise KnowledgeError("daily import date is invalid") from exc

    cutover = day(ledger["cutover_date"])
    selected = day(date)
    if selected >= cutover:
        raise KnowledgeError("daily import date must precede cutover")
    rows, missing = ledger["days"], ledger["missing_dates"]
    if not isinstance(rows, list) or not isinstance(missing, list):
        raise KnowledgeError("invalid daily import ledger rows")
    seen: set[str] = set()
    match = None
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"date", "source_path", "original_path", "source_sha256", "revision_sha256", "exceptions"}:
            raise KnowledgeError("invalid daily import row")
        row_date = day(row["date"])
        if row_date >= cutover or row["date"] in seen:
            raise KnowledgeError("duplicate or post-cutover import date")
        seen.add(row["date"])
        if not _is_sha(row["source_sha256"]) or not _is_sha(row["revision_sha256"]):
            raise KnowledgeError("invalid daily import hash")
        if not isinstance(row["exceptions"], list) or any(not isinstance(item, str) for item in row["exceptions"]):
            raise KnowledgeError("invalid daily import exceptions")
        original_path = _safe_relative(row["original_path"])
        expected_paths = {row["date"] + ".md", "Daily/" + row["date"][:2] + "-" + row["date"][2:4] + "/" + row["date"] + ".md"}
        if original_path not in expected_paths:
            raise KnowledgeError("daily import original path does not match date")
        if row["date"] == date:
            match = row
    for missing_date in missing:
        if day(missing_date) >= cutover or missing_date in seen:
            raise KnowledgeError("duplicate or post-cutover missing date")
        seen.add(missing_date)
    if match is None:
        raise KnowledgeError("daily import source date is absent")
    relative = _safe_relative(match["source_path"])
    source_prefix = "sources/"
    if not relative.startswith(source_prefix):
        raise KnowledgeError("daily import source must be a private frozen copy")
    _reject_symlink_path(private_root, relative)
    source = _safe_path(private_root, relative)
    if not os.path.isfile(source) or stat.S_IMODE(os.stat(source).st_mode) != 0o600:
        raise KnowledgeError("daily import source must be a private regular file")
    if _current_hash(source) != match["source_sha256"]:
        raise KnowledgeError("daily import frozen source hash mismatch")
    original = _safe_relative(match["original_path"])
    _reject_symlink_path(source_root, original)
    if (_current_hash(_safe_path(source_root, original)) != match["source_sha256"]
            or _daily_import_blob_hash(source_root, source_commit, original) != match["source_sha256"]):
        raise KnowledgeError("daily import original source hash mismatch")
    revision_relative = "revisions/" + match["revision_sha256"] + ".json"
    _reject_symlink_path(private_root, revision_relative)
    revision = _safe_path(private_root, revision_relative)
    if (not os.path.isfile(revision) or stat.S_IMODE(os.stat(revision).st_mode) != 0o600
            or _current_hash(revision) != match["revision_sha256"]):
        raise KnowledgeError("daily import revision hash mismatch")
    require_lease(lease, lease.vault, "migration")
    if Path(path).read_bytes() != raw:
        raise KnowledgeError("daily import ledger changed during validation")
    _reject_symlink_path(private_root, relative)
    if (_current_hash(source) != match["source_sha256"]
            or _current_hash(_safe_path(source_root, original)) != match["source_sha256"]
            or _daily_import_blob_hash(source_root, source_commit, original) != match["source_sha256"]
            or _current_hash(revision) != match["revision_sha256"]
            or _git_head(source_root) != source_commit or _git_head(lease.vault) != target_commit):
        raise KnowledgeError("daily import source changed during validation")
    receipt = {"schema": "daily-import/1", "kind": "daily-import", "date": date,
            "cutover_date": ledger["cutover_date"], "ledger_sha256": hash_bytes(raw),
            "source_path": relative, "source_sha256": match["source_sha256"],
            "revision_sha256": match["revision_sha256"], "release": lease.release, "epoch": lease.epoch,
            "target_root": lease.vault, "original_path": original}
    receipt_relative = ".gjc/evidence/daily-records/import-receipts/" + receipt["ledger_sha256"] + "/" + date + ".json"
    _reject_symlink_path(lease.vault, receipt_relative)
    receipt_path = _safe_path(lease.vault, receipt_relative, for_write=True)
    if os.path.exists(receipt_path):
        if _read_json(receipt_path) != receipt:
            raise KnowledgeError("daily import receipt already exists with different binding")
    else:
        _write_json_atomic(receipt_path, receipt)
    return receipt


def verify_daily_import_receipt(ledger_path: str | os.PathLike[str], date: str,
                                receipt_path: str | os.PathLike[str], vault: str | os.PathLike[str]) -> dict[str, Any]:
    """Read an issued receipt only when its ledger, destination and exact bytes agree."""
    root = os.path.realpath(os.fspath(vault))
    if not re.fullmatch(r"\d{6}", date):
        raise KnowledgeError("daily import date is invalid")
    try:
        raw = Path(ledger_path).read_bytes()
        ledger = json.loads(raw)
        rows = [row for row in ledger["days"] if row["date"] == date]
        if len(rows) != 1 or ledger["target_root"] != root:
            raise KnowledgeError("daily import ledger binding mismatch")
        relative = ".gjc/evidence/daily-records/import-receipts/" + hash_bytes(raw) + "/" + date + ".json"
        _reject_symlink_path(root, relative)
        authoritative = _safe_path(root, relative)
        if os.path.islink(receipt_path) or Path(receipt_path).read_bytes() != Path(authoritative).read_bytes():
            raise KnowledgeError("daily import receipt is not authoritative")
        receipt = _read_json(authoritative)
        row = rows[0]
        if (receipt.get("schema") != "daily-import/1" or receipt.get("kind") != "daily-import"
                or receipt.get("date") != date or receipt.get("target_root") != root
                or receipt.get("ledger_sha256") != hash_bytes(raw)
                or receipt.get("cutover_date") != ledger["cutover_date"]
                or any(receipt.get(key) != row.get(key) for key in ("source_path", "original_path", "source_sha256", "revision_sha256"))):
            raise KnowledgeError("daily import receipt binding mismatch")
        return receipt
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise KnowledgeError("daily import receipt unavailable or invalid") from exc


def _verify_plan_state(
    root: str, files: list[dict[str, Any]], moves: list[dict[str, Any]]
) -> None:
    for item in files:
        absolute = _safe_path(root, item["path"], for_write=True)
        actual = _current_hash(absolute)
        if actual != item["before_sha256"]:
            raise KnowledgeError(f"preflight changed: {item['path']}")
    for move in moves:
        source = _safe_path(root, move["from"], for_write=True)
        target = _safe_path(root, move["to"], for_write=True)
        if _current_hash(source) != move["before_sha256"] or os.path.lexists(target):
            raise KnowledgeError(
                f"preflight move changed: {move['from']} -> {move['to']}"
            )


def _verify_applied_state(root: str | os.PathLike[str], files: list[dict[str, Any]], moves: list[dict[str, Any]]) -> None:
    for item in files:
        if _current_hash(_safe_path(root, item["path"], for_write=True)) != item["after_sha256"]:
            raise KnowledgeError(f"after hash mismatch: {item['path']}")
    for move in moves:
        if (_current_hash(_safe_path(root, move["from"], for_write=True)) is not None
                or _current_hash(_safe_path(root, move["to"], for_write=True)) != move["before_sha256"]):
            raise KnowledgeError(f"after move mismatch: {move['from']}")


def _journal_entry(item: dict[str, Any], root: str) -> dict[str, Any]:
    return {
        "operation": item["operation"],
        "path": item["path"],
        "before_sha256": item["before_sha256"],
        "after_sha256": item["after_sha256"],
        "before_b64": base64.b64encode(item["before_content"]).decode("ascii")
        if item["before_content"] is not None
        else None,
        "content_b64": base64.b64encode(item["content"]).decode("ascii")
        if item["content"] is not None
        else None,
        "state": "pending",
    }


def _journal_move(move: dict[str, Any]) -> dict[str, Any]:
    return {
        "operation": "move",
        "path": move["from"],
        "to": move["to"],
        "before_sha256": move["before_sha256"],
        "after_sha256": move["before_sha256"],
        "before_b64": base64.b64encode(move["content"]).decode("ascii"),
        "content_b64": None,
        "state": "pending",
    }


def _validated_recovery_manifest(
    root: str,
    manifest: dict[str, Any],
    lease: Any,
    journal_entries: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    if not isinstance(journal_entries, list):
        raise KnowledgeError("journal entries are malformed")
    entries_by_path: dict[str, dict[str, Any]] = {}
    for entry in journal_entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise KnowledgeError("journal entry is malformed")
        path = _safe_relative(entry["path"])
        if path in entries_by_path:
            raise KnowledgeError("journal has duplicate operation paths")
        entries_by_path[path] = entry

    files, moves, manifest_hash = _validated_manifest_core(
        root, manifest, lease, entries_by_path
    )
    expected_entries = [
        _journal_entry(item, root)
        for item in files
        if item["operation"] != "noop"
    ] + [_journal_move(move) for move in moves]
    if len(expected_entries) != len(journal_entries):
        raise KnowledgeError("journal operations do not match the recorded manifest")
    for expected, actual in zip(expected_entries, journal_entries):
        actual_state = actual.get("state")
        actual_operation = {
            key: value for key, value in actual.items() if key != "state"
        }
        expected_operation = {
            key: value for key, value in expected.items() if key != "state"
        }
        if (
            not isinstance(actual_state, str)
            or actual_state not in {"pending", "applied", "rolled-back"}
            or actual_operation != expected_operation
        ):
            raise KnowledgeError("journal operation differs from the recorded manifest")
    return files, moves, manifest_hash


def _decode_b64(value: str | None) -> bytes | None:
    if value is None:
        return None
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        raise KnowledgeError("journal content encoding is invalid") from exc


def _atomic_write(path: str, data: bytes, expected_hash: str | None) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    actual = _current_hash(path)
    if actual != expected_hash:
        raise KnowledgeError(f"hash guard failed before replace: {path}")
    mode = stat.S_IMODE(os.stat(path).st_mode) if actual is not None else 0o600
    descriptor, temp_path = tempfile.mkstemp(prefix=".knowledge-", dir=parent)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if _current_hash(path) != expected_hash:
            raise KnowledgeError(f"hash guard raced before replace: {path}")
        os.replace(temp_path, path)
        _fsync_directory(parent)
        if _current_hash(path) != hash_bytes(data):
            raise KnowledgeError(f"after-write hash mismatch: {path}")
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp_path)
        raise


def _apply_journal_entry(root: str, entry: dict[str, Any]) -> None:
    operation = entry["operation"]
    path = _safe_path(root, entry["path"], for_write=True)
    before_hash, after_hash = entry["before_sha256"], entry["after_sha256"]
    if operation == "move":
        target = _safe_path(root, entry["to"], for_write=True)
        if _current_hash(path) != before_hash or os.path.lexists(target):
            raise KnowledgeError(f"move hash guard failed: {entry['path']}")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        os.replace(path, target)
        _fsync_directory(os.path.dirname(path))
        _fsync_directory(os.path.dirname(target))
        if _current_hash(target) != after_hash or os.path.lexists(path):
            raise KnowledgeError(f"move after-state mismatch: {entry['path']}")
    elif operation == "remove":
        if _current_hash(path) != before_hash:
            raise KnowledgeError(f"remove hash guard failed: {entry['path']}")
        os.unlink(path)
        _fsync_directory(os.path.dirname(path))
    else:
        content = _decode_b64(entry["content_b64"])
        if content is None or hash_bytes(content) != after_hash:
            raise KnowledgeError(f"journal after bytes are invalid: {entry['path']}")
        _atomic_write(path, content, before_hash)


def _receipt(
    lease: Any,
    run_id: str,
    manifest_hash: str,
    state: str,
    files: list[dict[str, Any]],
    conflicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "release": lease.release,
        "epoch": lease.epoch,
        "run_id": run_id,
        "manifest_sha256": manifest_hash,
        "write_state": state,
        "files": files,
        "conflicts": conflicts or [],
        "sync": {"state": "not-attempted", "reference": None},
        "delivery": {"state": "not-attempted", "reference": None},
    }


def apply_manifest(
    root: str | os.PathLike[str],
    manifest: dict[str, Any],
    journal: str | os.PathLike[str],
    receipt: str | os.PathLike[str],
    lease: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if isinstance(manifest, dict) and manifest.get("kind") == "crosswalk":
        return _apply_crosswalk_manifest(os.fspath(root), manifest, journal, receipt, lease, dry_run)
    _require_write_capable(lease)
    files, moves, manifest_hash = _validated_manifest(os.fspath(root), manifest, lease)
    journal_path, receipt_path = _state_paths(lease, journal, receipt)
    file_receipts = [
        {
            "path": item["path"],
            "before_sha256": item["before_sha256"],
            "after_sha256": item["after_sha256"],
        }
        for item in files
    ]
    file_receipts.extend(
        {
            "path": move["from"],
            "before_sha256": move["before_sha256"],
            "after_sha256": move["before_sha256"],
            "moved_to": move["to"],
        }
        for move in moves
    )
    if dry_run:
        result = _receipt(
            lease,
            manifest["run_id"],
            manifest_hash,
            "blocked",
            file_receipts,
            [{"reason": "dry-run", "writes": 0}],
        )
        _write_json_atomic(receipt_path, result)
        return result

    _verify_plan_state(os.fspath(root), files, moves)
    effective_files = [item for item in files if item["operation"] != "noop"]
    if not effective_files and not moves:
        require_lease(lease, root, manifest["writer"])
        _verify_applied_state(root, files, moves)
        result = _receipt(
            lease, manifest["run_id"], manifest_hash, "applied", file_receipts
        )
        _write_json_atomic(receipt_path, result)
        return result
    journal_doc = {
        "schema": SCHEMA,
        "release": lease.release,
        "epoch": lease.epoch,
        "writer": lease.writer,
        "root": lease.vault,
        "project_root": lease.project_root,
        "run_id": manifest["run_id"],
        "manifest_sha256": manifest_hash,
        "manifest": manifest,
        "receipt_path": receipt_path,
        "phase": "prepared",
        "entries": [_journal_entry(item, os.fspath(root)) for item in effective_files]
        + [_journal_move(move) for move in moves],
    }
    _write_json_atomic(journal_path, journal_doc)
    try:
        require_lease(lease, root, manifest["writer"])
        _verify_plan_state(os.fspath(root), files, moves)
        journal_doc["phase"] = "committing"
        _write_json_atomic(journal_path, journal_doc)
        for entry in journal_doc["entries"]:
            require_lease(lease, root, manifest["writer"])
            _apply_journal_entry(os.fspath(root), entry)
            entry["state"] = "applied"
            _write_json_atomic(journal_path, journal_doc)
        require_lease(lease, root, manifest["writer"])
        _verify_applied_state(root, files, moves)
        journal_doc["phase"] = "applied"
        _write_json_atomic(journal_path, journal_doc)
        result = _receipt(
            lease, manifest["run_id"], manifest_hash, "applied", file_receipts
        )
        _write_json_atomic(receipt_path, result)
        return result
    except Exception as exc:
        journal_doc["phase"] = (
            "partial"
            if any(entry.get("state") == "applied" for entry in journal_doc["entries"])
            else "blocked"
        )
        journal_doc["last_error"] = str(exc)
        _write_json_atomic(journal_path, journal_doc)
        result = _receipt(
            lease,
            manifest["run_id"],
            manifest_hash,
            journal_doc["phase"],
            file_receipts,
            [{"reason": str(exc), "journal": journal_path}],
        )
        _write_json_atomic(receipt_path, result)
        if journal_doc["phase"] == "partial":
            return result
        raise KnowledgeError(str(exc)) from exc


def _entry_state(root: str, entry: dict[str, Any]) -> str:
    path = _safe_path(root, entry["path"], for_write=True)
    operation = entry.get("operation")
    before_hash, after_hash = entry.get("before_sha256"), entry.get("after_sha256")
    current = _current_hash(path)
    if operation == "move":
        target = _safe_path(root, entry["to"], for_write=True)
        target_hash = _current_hash(target)
        if current == before_hash and target_hash is None:
            return "before"
        if current is None and target_hash == after_hash:
            return "after"
        return "third"
    if operation == "remove":
        if current == before_hash:
            return "before"
        if current is None:
            return "after"
        return "third"
    if current == before_hash:
        return "before"
    if current == after_hash and current is not None:
        return "after"
    return "third"


def _rollback_journal_entry(root: str, entry: dict[str, Any]) -> None:
    operation = entry["operation"]
    path = _safe_path(root, entry["path"], for_write=True)
    if operation == "move":
        target = _safe_path(root, entry["to"], for_write=True)
        if _current_hash(target) != entry["after_sha256"] or os.path.lexists(path):
            raise KnowledgeError(f"move rollback state changed: {entry['path']}")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.replace(target, path)
        _fsync_directory(os.path.dirname(path))
        _fsync_directory(os.path.dirname(target))
    elif operation == "remove":
        content = _decode_b64(entry.get("before_b64"))
        if (
            content is None
            or hash_bytes(content) != entry["before_sha256"]
            or os.path.lexists(path)
        ):
            raise KnowledgeError(
                f"remove rollback bytes/state invalid: {entry['path']}"
            )
        _atomic_write(path, content, None)
    else:
        if _current_hash(path) != entry["after_sha256"]:
            raise KnowledgeError(f"rollback state changed: {entry['path']}")
        before = _decode_b64(entry.get("before_b64"))
        if before is None:
            os.unlink(path)
            _fsync_directory(os.path.dirname(path))
        else:
            if hash_bytes(before) != entry["before_sha256"]:
                raise KnowledgeError(f"rollback bytes are invalid: {entry['path']}")
            _atomic_write(path, before, entry["after_sha256"])


def recover(
    root: str | os.PathLike[str],
    journal: str | os.PathLike[str],
    action: str,
    lease: Any = None,
) -> dict[str, Any]:
    if action not in {"resume", "rollback"}:
        raise KnowledgeError("recover action must be resume or rollback")
    if not isinstance(lease, _Lease):
        raise KnowledgeError("a live write lease is required for recovery")
    _require_write_capable(lease)
    require_lease(lease, root, lease.writer)
    journal_path = _scratch_path(lease, journal)
    document = _read_json(journal_path)
    if isinstance(document.get("manifest"), dict) and document["manifest"].get("kind") == "crosswalk":
        return _recover_crosswalk(os.fspath(root), journal_path, document, action, lease)
    if (
        document.get("schema") != SCHEMA
        or document.get("root") != lease.vault
        or document.get("project_root") != lease.project_root
    ):
        raise KnowledgeError("journal binding mismatch")
    manifest = document.get("manifest")
    if not isinstance(manifest, dict):
        raise KnowledgeError("journal does not contain its original manifest")
    try:
        manifest_hash = hash_bytes(
            json.dumps(
                manifest,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )
    except (TypeError, ValueError):
        raise KnowledgeError("journal manifest is not canonical JSON") from None
    if manifest_hash != document.get("manifest_sha256"):
        raise KnowledgeError("journal manifest hash mismatch")
    if (
        manifest.get("writer") != document.get("writer")
        or manifest.get("run_id") != document.get("run_id")
        or manifest.get("root") != document.get("root")
    ):
        raise KnowledgeError("journal manifest binding mismatch")
    require_lease(lease, root, manifest.get("writer"))
    if document.get("writer") == "daily":
        _reject_legacy_daily(root)
    if document.get("release") != lease.release or document.get("epoch") != lease.epoch:
        raise KnowledgeError("journal belongs to a different release epoch")
    receipt_path = _scratch_path(lease, document.get("receipt_path", ""))
    if receipt_path == journal_path:
        raise KnowledgeError("journal and receipt paths must differ")
    entries = document.get("entries")
    files, moves, validated_hash = _validated_recovery_manifest(
        os.fspath(root), manifest, lease, entries
    )
    if validated_hash != manifest_hash:
        raise KnowledgeError("journal manifest hash mismatch")
    states = [_entry_state(os.fspath(root), entry) for entry in entries]
    third = [entry["path"] for entry, state in zip(entries, states) if state == "third"]
    if third:
        return _receipt(
            lease,
            document.get("run_id", ""),
            document.get("manifest_sha256", ""),
            "blocked",
            [],
            [{"reason": "third-hash", "paths": third}],
        )

    order = (
        range(len(entries)) if action == "resume" else range(len(entries) - 1, -1, -1)
    )
    try:
        _write_json_atomic(receipt_path, _receipt(lease, document["run_id"], manifest_hash,
                                                   "partial", [], [{"reason": "recovery-in-progress"}]))
        for index in order:
            require_lease(lease, root, document["writer"])
            state = states[index]
            entry = entries[index]
            if action == "resume" and state == "before":
                _apply_journal_entry(os.fspath(root), entry)
                entry["state"] = "applied"
                _write_json_atomic(journal_path, document)
            elif action == "rollback" and state == "after":
                _rollback_journal_entry(os.fspath(root), entry)
                entry["state"] = "rolled-back"
                _write_json_atomic(journal_path, document)
        if action == "resume":
            require_lease(lease, root, document["writer"])
            _verify_applied_state(root, files, moves)
        else:
            for item in files:
                if _current_hash(_safe_path(root, item["path"], for_write=True)) != item["before_sha256"]:
                    raise KnowledgeError(f"recovery rollback hash mismatch: {item['path']}")
            for move in moves:
                if (_current_hash(_safe_path(root, move["from"], for_write=True)) != move["before_sha256"]
                        or _current_hash(_safe_path(root, move["to"], for_write=True)) is not None):
                    raise KnowledgeError(f"recovery rollback move mismatch: {move['from']}")
        require_lease(lease, root, document["writer"])
    except Exception as exc:
        document["phase"] = "partial"
        document["last_error"] = str(exc)
        _write_json_atomic(journal_path, document)
        return _receipt(
            lease,
            document.get("run_id", ""),
            document.get("manifest_sha256", ""),
            "partial",
            [],
            [{"reason": str(exc), "journal": journal_path}],
        )

    file_receipts = []
    if action == "resume":
        file_receipts = [
            {"path": item["path"], "before_sha256": item["before_sha256"], "after_sha256": item["after_sha256"]}
            for item in files
        ]
        file_receipts.extend(
            {"path": move["from"], "before_sha256": move["before_sha256"],
             "after_sha256": move["before_sha256"], "moved_to": move["to"]}
            for move in moves
        )
    result = _receipt(
        lease,
        document.get("run_id", ""),
        document.get("manifest_sha256", ""),
        "applied" if action == "resume" else "rolled-back",
        file_receipts,
    )
    _write_json_atomic(receipt_path, result)
    document["phase"] = result["write_state"]
    _write_json_atomic(journal_path, document)
    return result


@dataclass
class _Lease:
    runtime: str
    writer: str
    maintenance: bool
    project_root: str
    source_root: str
    vault: str
    db: str
    sources_json: str
    release: str
    epoch: Any
    manifest_sha256: str
    lock_fd: int
    lock_path: str
    pid: int
    thread_id: int
    token: str
    crosswalk_sha256: str | None = None
    purpose: str | None = None
    crosswalk_cache: Any = None
    active: bool = True


def install_manifest_sha256(install: dict[str, Any]) -> str:
    """The release identity of an install document: SHA-256 of its canonical JSON (same form ops/deploy.sh writes)."""
    return hash_bytes(
        json.dumps(install, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    )


def _crosswalk_anchor_sha256(install: dict[str, Any]) -> str | None:
    if "crosswalk" not in install:
        return None
    anchor = install["crosswalk"]
    if (not isinstance(anchor, dict) or set(anchor) != {"release_id", "manifest_sha256", "verifier_version", "pins"}
            or not isinstance(anchor["release_id"], str) or not anchor["release_id"].strip()
            or not _is_sha(anchor["manifest_sha256"]) or anchor["verifier_version"] != "crosswalk-proof/1"):
        raise KnowledgeError("crosswalk release anchor is invalid")
    pins = anchor["pins"]
    sha_fields = {"old_bundle_sha256", "v1_bundle_sha256", "old_overlay_sha256", "new_overlay_sha256", "index_sha256", "scripts_manifest_sha256",
                  "path_manifest_sha256", "old_core_sha256", "old_index_sha256", "link_rewriter_sha256", "path_mapper_sha256"}
    if (not isinstance(pins, dict) or set(pins) != sha_fields | {"old_commit", "new_tree", "final_tree", "overlay_exclusions"}
            or any(not _is_sha(pins[key]) for key in sha_fields)
            or any(not isinstance(pins[key], str) or not re.fullmatch(r"[0-9a-f]{40}", pins[key])
                   for key in ("old_commit", "new_tree", "final_tree"))):
        raise KnowledgeError("crosswalk release pins are invalid")
    exclusions = pins["overlay_exclusions"]
    if not isinstance(exclusions, list):
        raise KnowledgeError("crosswalk overlay exclusions are invalid")
    paths = set()
    for item in exclusions:
        if (not isinstance(item, dict) or set(item) != {"path", "reason"}
                or not isinstance(item["reason"], str) or not item["reason"]):
            raise KnowledgeError("crosswalk overlay exclusions are invalid")
        path = _safe_relative(item["path"])
        if path in paths:
            raise KnowledgeError("crosswalk overlay exclusions are invalid")
        paths.add(path)
    return hash_bytes(json.dumps(anchor, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def _crosswalk_index_tree(vault: str, env: dict[str, str]) -> tuple[str, dict[str, tuple[bytes, str]]]:
    try:
        result = subprocess.run(["git", "-C", vault, "ls-files", "--stage", "-z"],
                                env=env, capture_output=True, check=False)
    except OSError as exc:
        raise KnowledgeError("crosswalk Git index is unavailable") from exc
    if result.returncode:
        raise KnowledgeError("crosswalk Git index is unavailable")
    tree: dict[bytes, Any] = {}
    tracked: dict[str, tuple[bytes, str]] = {}
    try:
        for item in result.stdout.split(b"\0"):
            if not item:
                continue
            header, path = item.split(b"\t", 1)
            mode, oid, stage = header.split()
            if mode not in {b"100644", b"100755"} or stage != b"0" or not re.fullmatch(rb"[0-9a-f]{40}", oid):
                raise ValueError("unsupported index entry")
            parts = path.split(b"/")
            if any(part in {b"", b".", b".."} for part in parts):
                raise ValueError("unsafe index path")
            relative = _safe_relative(path.decode("utf-8"))
            tracked[relative] = (mode, oid.decode("ascii"))
            node = tree
            for part in parts[:-1]:
                child = node.setdefault(part, {})
                if not isinstance(child, dict):
                    raise ValueError("index path collision")
                node = child
            if parts[-1] in node:
                raise ValueError("duplicate index path")
            node[parts[-1]] = (mode, bytes.fromhex(oid.decode("ascii")))

        def digest_tree(node: dict[bytes, Any]) -> bytes:
            parts = []
            for name, value in sorted(node.items(), key=lambda item: item[0] + (b"/" if isinstance(item[1], dict) else b"")):
                mode, oid = (b"40000", digest_tree(value)) if isinstance(value, dict) else value
                parts.append(mode + b" " + name + b"\0" + oid)
            payload = b"".join(parts)
            return hashlib.sha1(b"tree " + str(len(payload)).encode("ascii") + b"\0" + payload).digest()

        return digest_tree(tree).hex(), tracked
    except (UnicodeError, ValueError, TypeError, KnowledgeError) as exc:
        raise KnowledgeError("crosswalk Git index is invalid") from exc


def _crosswalk_v1_tree(runtime: str, pins: dict[str, Any], plans: list[dict[str, Any]],
                       overlay: set[str], *, derive: bool = False) -> tuple[dict[str, tuple[bytes, str]], dict[str, bytes], str]:
    """Derive the final tree from the authenticated V1 bundle, never the candidate index."""
    env = {"PATH": os.defpath, "HOME": runtime, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
    bundle = os.path.join(runtime, "crosswalk-evidence", "v1.bundle")
    with tempfile.TemporaryDirectory(prefix="crosswalk-v1-", dir=runtime) as directory:
        def git(*args: str, data: bytes | None = None) -> bytes:
            result = subprocess.run(["git", "-C", directory, *args], env=env, input=data,
                                    capture_output=True, check=False)
            if result.returncode:
                raise KnowledgeError("crosswalk V1 bundle or tree unavailable")
            return result.stdout
        git("init", "-q")
        heads = git("bundle", "list-heads", bundle).decode("ascii").splitlines()
        if len(heads) != 1 or not re.fullmatch(r"[0-9a-f]{40} refs/crosswalk/v1", heads[0]):
            raise KnowledgeError("crosswalk V1 bundle head invalid")
        git("fetch", "-q", "--no-tags", bundle, "refs/crosswalk/v1")
        git("read-tree", "FETCH_HEAD")
        tree, tracked = _crosswalk_index_tree(directory, env)
        if tree != pins["new_tree"]:
            raise KnowledgeError("crosswalk V1 tree mismatch")
        before = {}
        for plan in plans:
            path = _safe_relative(plan["path"])
            if path in before or path in overlay or path not in tracked:
                raise KnowledgeError("crosswalk plan must target a unique tracked V1 file")
            mode, oid = tracked[path]
            data = git("cat-file", "blob", oid)
            if hash_bytes(data) != plan["before_sha256"]:
                raise KnowledgeError("crosswalk V1 before image mismatch")
            after = plan["content"].encode("utf-8")
            if hash_bytes(after) != plan["after_sha256"]:
                raise KnowledgeError("crosswalk after image mismatch")
            new_oid = git("hash-object", "-w", "--stdin", data=after).decode("ascii").strip()
            git("update-index", "--cacheinfo", mode.decode("ascii"), new_oid, path)
            before[path] = data
        final_tree, _ = _crosswalk_index_tree(directory, env)
        if not derive and final_tree != pins["final_tree"]:
            raise KnowledgeError("crosswalk final tree mismatch")
        return tracked, before, final_tree


@contextlib.contextmanager
def _crosswalk_modules(lease: Any, install: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Load only authenticated release and frozen evidence modules."""
    import types

    evidence = Path(lease.runtime) / "crosswalk-evidence"
    pins = install["crosswalk"]["pins"]
    specs = {
        "crosswalk": (Path(lease.source_root) / "vault-pipeline/crosswalk.py", install["files"].get("vault-pipeline/crosswalk.py")),
        "index": (Path(lease.source_root) / "research-index/index.py", install["files"].get("research-index/index.py")),
        "compiler": (Path(lease.source_root) / "vault-pipeline/compile.py", install["files"].get("vault-pipeline/compile.py")),
        "old_core": (evidence / "old-core.py", pins["old_core_sha256"]),
        "old_index": (evidence / "old-index.py", pins["old_index_sha256"]),
        "migrate": (evidence / "migrate.py", pins["link_rewriter_sha256"]),
        "mapper": (evidence / "map.py", pins["path_mapper_sha256"]),
    }
    names = []
    modules = {}
    try:
        for key, (path, expected) in specs.items():
            if not _is_sha(expected) or path.is_symlink() or not path.is_file():
                raise KnowledgeError("crosswalk checked module unavailable")
            source = path.read_bytes()
            if hash_bytes(source) != expected:
                raise KnowledgeError("crosswalk checked module changed")
            name = "_knowledge_crosswalk_" + key + "_" + uuid.uuid4().hex
            module = types.ModuleType(name)
            module.__file__ = str(path)
            sys.modules[name] = module
            names.append(name)
            exec(compile(source, str(path), "exec", dont_inherit=True), module.__dict__)
            modules[key] = module
        yield modules
    finally:
        for name in names:
            sys.modules.pop(name, None)


def verify_crosswalk_manifest(root: str | os.PathLike[str], manifest: dict[str, Any], lease: Any,
                              _recovery_entries: dict[str, dict[str, Any]] | None = None,
                              _return_before: bool = False, _return_rows: bool = False) -> dict[str, Any]:
    """Recompute the anchored crosswalk in a private disposable image without a journal."""
    import shutil
    import sqlite3

    if not isinstance(lease, _Lease) or lease.writer != "migration" or not lease.maintenance:
        raise KnowledgeError("crosswalk requires a migration maintenance lease")
    require_lease(lease, root, "migration")
    install, state = _runtime_documents(lease.runtime)
    anchor = install.get("crosswalk")
    if not anchor or lease.crosswalk_sha256 is None:
        raise KnowledgeError("crosswalk release anchor is required")
    evidence = Path(lease.runtime) / "crosswalk-evidence"
    try:
        encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if encoded != (evidence / "manifest.json").read_bytes() or hash_bytes(encoded) != anchor["manifest_sha256"]:
            raise KnowledgeError("crosswalk manifest bytes do not match anchor")
        with (evidence / "path-manifest.tsv").open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        mapping = {row["old_path"]: row["new_path"] for row in rows}
        if len(mapping) != len(rows) or len(set(mapping.values())) != len(rows):
            raise KnowledgeError("crosswalk path mapping is ambiguous")
        for old, new in mapping.items():
            _safe_relative(old)
            _safe_relative(new)
        env = {"PATH": os.defpath, "HOME": lease.runtime, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
        _tree, tracked = _crosswalk_index_tree(lease.vault, env)
        with (evidence / "new-overlay.tsv").open(encoding="utf-8", newline="") as stream:
            overlay_rows = list(csv.DictReader(stream, delimiter="\t"))
        overlay = {row["new_path"] for row in overlay_rows}
        hosts_overlay = _validate_runtime_layout(lease.project_root, lease.source_root, lease.runtime, lease.writer, lease.maintenance)
        cache = lease.crosswalk_cache
        if not isinstance(cache, dict) or cache.get("key") != lease.crosswalk_sha256:
            raise KnowledgeError("crosswalk lease proof cache unavailable")
        v1_before = cache["before"]
        with _crosswalk_modules(lease, install) as modules, tempfile.TemporaryDirectory(prefix="crosswalk-proof-", dir=lease.runtime) as temporary:
            temp = Path(temporary)
            old = temp / "old"
            commands = (["git", "init", "-q", str(old)],
                        ["git", "-C", str(old), "fetch", "-q", "--no-tags", str(evidence / "old.bundle"), "refs/crosswalk/old"],
                        ["git", "-C", str(old), "checkout", "-q", "--detach", anchor["pins"]["old_commit"]])
            for command in commands:
                if subprocess.run(command, env=env, capture_output=True, check=False).returncode:
                    raise KnowledgeError("crosswalk old image reconstruction failed")
            old_tree, old_tracked = _crosswalk_index_tree(str(old), env)
            committed_tree = subprocess.run(
                ["git", "-C", str(old), "rev-parse", anchor["pins"]["old_commit"] + "^{tree}"],
                env=env, capture_output=True, text=True, check=False)
            if committed_tree.returncode or committed_tree.stdout.strip() != old_tree:
                raise KnowledgeError("crosswalk old Git tree mismatch")
            for relative, (mode, oid) in old_tracked.items():
                _reject_symlink_path(old, relative)
                absolute = _safe_path(old, relative)
                descriptor = os.open(absolute, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(descriptor, "rb") as stream:
                    before_stat = os.fstat(stream.fileno())
                    if (not stat.S_ISREG(before_stat.st_mode)
                            or bool(before_stat.st_mode & 0o111) != (mode == b"100755")):
                        raise KnowledgeError("crosswalk old Git file mode mismatch")
                    blob = hashlib.sha1(b"blob " + str(before_stat.st_size).encode("ascii") + b"\0")
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        blob.update(chunk)
                    after_stat = os.fstat(stream.fileno())
                    named = os.stat(absolute, follow_symlinks=False)
                    if ((before_stat.st_dev, before_stat.st_ino, before_stat.st_size, before_stat.st_mtime_ns, before_stat.st_ctime_ns)
                            != (after_stat.st_dev, after_stat.st_ino, after_stat.st_size, after_stat.st_mtime_ns, after_stat.st_ctime_ns)
                            or (named.st_dev, named.st_ino) != (after_stat.st_dev, after_stat.st_ino)
                            or blob.hexdigest() != oid):
                        raise KnowledgeError("crosswalk old Git file content mismatch")
            for line in (evidence / "old-overlay.sha256").read_text(encoding="utf-8").splitlines():
                _digest, relative = line.split("  ", 1)
                relative = _safe_relative(relative.removeprefix("./"))
                target = old / relative
                _reject_symlink_path(old, relative)
                if target.exists():
                    raise KnowledgeError("crosswalk old overlay collides with Git tree")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(evidence / "old-overlay" / relative, target)
            project = temp / "project"
            runtime = project / ".knowledge"
            source_root = runtime / "code"
            vault = temp / "vault"
            db = runtime / "data/index.db"
            shutil.copytree(lease.vault, vault, symlinks=True)
            if not hosts_overlay:
                proof = modules["crosswalk"]._LinkContextProof(str(old), mapping, sys.modules[__name__],
                                                            modules["old_core"], modules["migrate"], modules["mapper"])
                for row in overlay_rows:
                    old_path, new_path = row["old_path"], row["new_path"]
                    data = (old / old_path).read_bytes()
                    if hash_bytes(data) != row["sha256"] and old_path.lower().endswith(".md"):
                        text = data.decode("utf-8")
                        lines, _, _, _ = proof.migrate.rewrite_links(
                            text, old_path, mapping, proof.directories, proof.old_files, proof.old_base,
                            proof.new_files, proof.new_base, proof.mapper, proof.never, proof.never)
                        data = proof.migrate.reseal(text, "".join(proof.migrate.normalize_tags(lines)), old_path)[0].encode("utf-8")
                    if hash_bytes(data) != row["sha256"]:
                        raise KnowledgeError("crosswalk reconstructed overlay hash mismatch")
                    target = vault / new_path
                    _reject_symlink_path(vault, new_path)
                    if os.path.lexists(target):
                        raise KnowledgeError("crosswalk reconstructed overlay collides with candidate")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
            scripts = set()
            for line in (evidence / "scripts.sha256").read_text(encoding="utf-8").splitlines():
                digest, separator, relative = line.partition("  ")
                if not separator or not _is_sha(digest):
                    raise KnowledgeError("crosswalk scripts manifest is invalid")
                relative = _safe_relative(relative.removeprefix("./"))
                if relative in scripts:
                    raise KnowledgeError("crosswalk scripts manifest has duplicates")
                scripts.add(relative)
            for old_path, new_path in mapping.items():
                _reject_symlink_path(old, old_path)
                _reject_symlink_path(vault, new_path)
                if not (old / old_path).is_file():
                    raise KnowledgeError("crosswalk old mapped file is missing")
                retired = old_path.startswith("Project/.scripts/") and old_path[len("Project/.scripts/"):] not in scripts
                if not (vault / new_path).is_file() and not retired:
                    raise KnowledgeError("crosswalk mapped destination is missing")
            for relative, expected in install["files"].items():
                relative = _safe_relative(relative)
                source = Path(lease.source_root) / relative
                _reject_symlink_path(lease.source_root, relative)
                data = source.read_bytes()
                if hash_bytes(data) != expected:
                    raise KnowledgeError("crosswalk release source changed")
                target = source_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            db.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect((evidence / "original-index.db").as_uri() + "?mode=ro", uri=True)) as source_db:
                with contextlib.closing(sqlite3.connect(db)) as copy_db:
                    source_db.backup(copy_db)
            copied_install = {key: value for key, value in install.items() if key != "crosswalk"}
            copied_install.update(project_root=str(project), source_root=str(source_root), vault=str(vault), db=str(db))
            copied_state = {**state, "phase": "blocked", "manifest_sha256": install_manifest_sha256(copied_install)}
            _write_json_atomic(str(runtime / "install.json"), copied_install)
            _write_json_atomic(str(runtime / "state/release.json"), copied_state)
            plans = manifest["note_plans"]
            history_plans = [plan for plan in plans if "history_bindings" in plan["changes"]]
            typed_plans = [plan for plan in plans if "typed_edges" in plan["changes"]]
            repins = {plan["path"]: plan["changes"]["active_repin"] for plan in plans if "active_repin" in plan["changes"]}
            before_contents = {}
            for plan in plans:
                relative = plan["path"]
                target = vault / relative
                current = target.read_bytes()
                before = v1_before[relative]
                if before is None or hash_bytes(before) != plan["before_sha256"]:
                    raise KnowledgeError("crosswalk before image mismatch")
                if hash_bytes(current) not in {plan["before_sha256"], plan["after_sha256"]}:
                    raise KnowledgeError("crosswalk candidate is neither before nor after")
                target.write_bytes(before)
                before_contents[relative] = before
            crosswalk = modules["crosswalk"]
            core = sys.modules[__name__]
            with contextlib.closing(sqlite3.connect((evidence / "original-index.db").as_uri() + "?mode=ro", uri=True)) as original:
                with contextlib.closing(sqlite3.connect(db)) as connection:
                    active_snapshot_ids = {repin["relocated_snapshot_id"] for repin in repins.values()}
                    with write_lease(runtime, "migration", maintenance=True) as prepared_lease:
                        rewriter = crosswalk._LinkContextProof(str(old), mapping, core, modules["old_core"], modules["migrate"], modules["mapper"])
                        for snapshot_id, expected_id in manifest["relocated_snapshots"].items():
                            snapshot = crosswalk.materialize_historic_snapshot(
                                connection, prepared_lease, snapshot_id, str(old), str(vault), mapping,
                                modules["old_core"], core, modules["old_index"], modules["index"], rewriter)
                            if snapshot["input_digest"] != expected_id:
                                raise KnowledgeError("crosswalk relocated snapshot identity mismatch")
                    counts, history_patches = crosswalk._verify_history_plans(history_plans, connection, str(old), str(vault), mapping,
                                                            modules["old_core"], core, modules["old_index"], modules["index"],
                                                            manifest["relocated_snapshots"], modules["migrate"], modules["mapper"])
                    crosswalk._verify_typed_inventory(set(tracked) | overlay, str(vault), mapping, typed_plans, core, str(old))
                    edges = 0
                    for plan in plans:
                        relative = plan["path"]
                        text = history_patches.get(relative, before_contents[relative].decode("utf-8"))
                        if "typed_edges" in plan["changes"]:
                            count, text = crosswalk._verify_typed_edge_plan(str(old), str(vault), mapping, plan,
                                                                            before_contents[relative], core, text)
                            edges += count
                        if relative in repins:
                            repin = repins[relative]
                            if core._metadata(text).get("type") != "topic":
                                raise KnowledgeError("active repin owner is not a topic")
                            text = patch_frontmatter(text, {"compiled_from": repin["compiled_from"], "input_digest": repin["input_digest"]})
                        if text != plan["content"] or hash_bytes(text.encode("utf-8")) != plan["after_sha256"]:
                            raise KnowledgeError("crosswalk combined note after image mismatch")
                        (vault / relative).write_text(text, encoding="utf-8", newline="")
                    old_contexts: dict[str, Any] = {}
                    old_targets, old_states = modules["compiler"]._build(str(old), modules["old_core"], old_contexts)
                    new_contexts: dict[str, Any] = {}
                    with write_lease(runtime, "migration", maintenance=True) as prepared_lease:
                        history_context = {"index": modules["index"], "connection": connection, "lease": prepared_lease}
                        new_targets, new_states = modules["compiler"]._build(str(vault), core, new_contexts, history_context=history_context)
                        active = crosswalk._verify_active_dispositions(
                            manifest["active_stale"], connection, str(old), str(vault), mapping, modules["old_core"], core,
                            modules["old_index"], modules["index"], modules["migrate"], modules["mapper"], old_targets,
                            old_states, old_contexts, new_targets, new_states, new_contexts, repins)
                        inverse = {new: old_path for old_path, new in mapping.items()}
                        proof = crosswalk._LinkContextProof(str(old), mapping, core, modules["old_core"], modules["migrate"], modules["mapper"])
                        for path, repin in repins.items():
                            old_path = inverse.get(path)
                            if old_path not in old_contexts or path not in new_contexts or old_path not in old_targets:
                                raise KnowledgeError("active repin compiler context unavailable")
                            old_context, new_context = old_contexts[old_path], new_contexts[path]
                            new_sources = {item["path"]: item["metadata"] for item in new_context["source_metadata"]}
                            lineage = {}
                            for item in old_context["source_metadata"]:
                                old_digest = item["metadata"].get("lineage_digest")
                                if old_digest is not None:
                                    new_digest = new_sources[mapping[item["path"]]]["lineage_digest"]
                                    if old_digest in lineage and lineage[old_digest] != new_digest:
                                        raise KnowledgeError("active repin lineage is ambiguous")
                                    lineage[old_digest] = new_digest
                            with contextlib.closing(sqlite3.connect(db)) as repin_connection:
                                snapshot, digest = crosswalk.materialize_current_snapshot(
                                    repin_connection, prepared_lease, repin["old_snapshot_id"], str(old), str(vault), mapping,
                                    modules["old_core"], core, modules["old_index"], modules["index"], old_context, new_context,
                                    old_targets[old_path]["input_digest"], modules["compiler"], lineage, proof)
                            if (snapshot["input_digest"] != repin["relocated_snapshot_id"]
                                    or snapshot["source_refs"] != repin["compiled_from"] or digest != repin["input_digest"]
                                    or new_states.get(path) != "current-inputs"):
                                raise KnowledgeError("active repin proof mismatch")
                    crosswalk._verify_copied_index_rows(original, connection, manifest["relocated_snapshots"], active_snapshot_ids)
                    row_ids = set(manifest["relocated_snapshots"].values()) | active_snapshot_ids
                    payload_rows = dict(connection.execute("SELECT input_digest,payload_json FROM source_snapshots") .fetchall())
                    payload_rows = {key: payload_rows[key] for key in row_ids}
                    if ({key: hash_bytes(value.encode("utf-8")) for key, value in payload_rows.items()}
                            != manifest["relocated_payload_sha256"]):
                        raise KnowledgeError("crosswalk relocated payload hash mismatch")
            require_lease(lease, root, "migration")
            result = {"manifest_sha256": anchor["manifest_sha256"], "history": counts, "typed_edges": edges,
                      "note_changes": len(plans), "active_stale": active,
                      "final_tree": anchor["pins"]["final_tree"], "applied": False}
            if _return_before:
                result["_before"] = before_contents
            if _return_rows:
                result["_rows"] = payload_rows
            return result
    except KnowledgeError:
        raise
    except Exception as exc:
        raise KnowledgeError("crosswalk proof failed") from exc


def _crosswalk_original_rows(connection: Any, original: Any, extra: set[str], policy_sha256: str) -> str:
    """Hash and compare original rows, excluding release-bound document policy."""
    old = dict(original.execute("SELECT input_digest,payload_json FROM source_snapshots"))
    current = dict(connection.execute("SELECT input_digest,payload_json FROM source_snapshots"))
    if set(current) != set(old) | extra or any(current.get(key) != value for key, value in old.items()):
        raise KnowledgeError("crosswalk original snapshot rows changed")
    if connection.execute("SELECT 1 FROM documents WHERE kind != 'vault' AND "
                          "(policy_sha256 IS NULL OR policy_sha256 != ?) LIMIT 1", (policy_sha256,)).fetchone():
        raise KnowledgeError("crosswalk live document policy mismatch")
    tables = []
    for query in ("SELECT * FROM native_revisions ORDER BY 1,2,3",
                  "SELECT document_id,path,kind,semantic_type,title,date,aliases_json,metadata_json,"
                  "file_sha256,current_native_sha256 FROM documents WHERE kind != 'vault' ORDER BY document_id"):
        expected = [list(row) for row in original.execute(query)]
        actual = [list(row) for row in connection.execute(query)]
        if actual != expected:
            raise KnowledgeError("crosswalk original native rows changed")
        tables.append(expected)
    return hash_bytes(json.dumps({"source_snapshots": sorted(old.items()), "tables": tables},
                                 ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def _crosswalk_rows_receipt_path(lease: Any) -> str:
    relative = "state/crosswalk-rows.json"
    _reject_symlink_path(lease.runtime, relative)
    return _safe_path(lease.runtime, relative, for_write=True)


def _crosswalk_rows_applicable(lease: Any) -> bool:
    mac = _validate_runtime_layout(lease.project_root, lease.source_root, lease.runtime,
                                   lease.writer, lease.maintenance)
    if mac and lease.db != os.path.join(lease.runtime, "data", "index.db"):
        raise KnowledgeError("crosswalk Mac index binding mismatch")
    return not mac


def _crosswalk_policy_sha256(lease: Any) -> str:
    install, _state = _runtime_documents(lease.runtime)
    files = install["files"]
    paths = {"core": "vault-pipeline/vault.py", "primary": "research-index/primary_sources.py",
             "index": "research-index/index.py"}
    sources = {key: files.get(path) for key, path in paths.items()}
    if any(not _is_sha(value) for value in sources.values()):
        raise KnowledgeError("crosswalk installed policy is unavailable")
    return hash_bytes(json.dumps(sources, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def _require_crosswalk_hold(lease: Any) -> None:
    path = os.path.join(lease.runtime, "release-hold.json")
    hold = read_release_hold(path)
    install, _state = _runtime_documents(lease.runtime)
    anchor = install.get("crosswalk")
    if (not isinstance(anchor, dict) or hold["release_id"] != anchor.get("release_id")
            or "crosswalk" not in hold["allow"]):
        raise KnowledgeError("crosswalk release hold binding mismatch")


def _crosswalk_check_rows_receipt(lease: Any, manifest: dict[str, Any]) -> dict[str, Any]:
    import sqlite3

    path = _crosswalk_rows_receipt_path(lease)
    if not os.path.isfile(path) or stat.S_IMODE(os.stat(path).st_mode) != 0o400:
        raise KnowledgeError("crosswalk row receipt unavailable")
    receipt = _read_json(path)
    expected_hash = hash_bytes(json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
    payloads = manifest["relocated_payload_sha256"]
    if (set(receipt) != {"schema", "state", "manifest_sha256", "anchor_sha256", "release", "epoch", "db", "rows", "original_before", "original_after"}
            or receipt["schema"] != "crosswalk-rows/1" or receipt["state"] != "installed"
            or receipt["manifest_sha256"] != expected_hash or receipt["release"] != lease.release
            or receipt["anchor_sha256"] != lease.crosswalk_sha256 or not _is_sha(lease.crosswalk_sha256)
            or receipt["epoch"] != lease.epoch or receipt["db"] != lease.db or receipt["rows"] != payloads):
        raise KnowledgeError("crosswalk row receipt binding mismatch")
    original_path = Path(lease.runtime) / "crosswalk-evidence/original-index.db"
    with contextlib.closing(sqlite3.connect(original_path.as_uri() + "?mode=ro", uri=True)) as original:
        with contextlib.closing(sqlite3.connect(Path(lease.db).as_uri() + "?mode=ro", uri=True)) as connection:
            digest = _crosswalk_original_rows(connection, original, set(payloads), _crosswalk_policy_sha256(lease))
            rows = dict(connection.execute("SELECT input_digest,payload_json FROM source_snapshots"))
            if any(hash_bytes(rows[key].encode("utf-8")) != digest_value for key, digest_value in payloads.items()):
                raise KnowledgeError("crosswalk installed row payload changed")
    if receipt["original_before"] != digest or receipt["original_after"] != digest:
        raise KnowledgeError("crosswalk original row digest mismatch")
    require_lease(lease, lease.vault, "migration")
    return receipt


def crosswalk_materialize_rows(root: str, manifest: dict[str, Any], lease: Any, *, inverse: bool = False) -> dict[str, Any]:
    """Install or invert only independently recomputed snapshot rows in one transaction."""
    import sqlite3

    if not isinstance(lease, _Lease) or lease.writer != "migration" or not lease.maintenance:
        raise KnowledgeError("crosswalk requires a migration maintenance lease")
    require_lease(lease, root, "migration")
    _require_crosswalk_hold(lease)
    if not _is_sha(lease.crosswalk_sha256):
        raise KnowledgeError("crosswalk release anchor is required")
    if not _crosswalk_rows_applicable(lease):
        raise KnowledgeError("crosswalk rows not applicable to this index")
    proof = verify_crosswalk_manifest(root, manifest, lease, _return_rows=True)
    rows = proof.pop("_rows")
    payloads = {key: hash_bytes(value.encode("utf-8")) for key, value in rows.items()}
    path = _crosswalk_rows_receipt_path(lease)
    existing = None
    rebind = False
    if os.path.exists(path):
        if not os.path.isfile(path) or stat.S_IMODE(os.stat(path).st_mode) != 0o400:
            raise KnowledgeError("crosswalk row receipt unsafe")
        existing = _read_json(path)
        if (set(existing) != {"schema", "state", "manifest_sha256", "anchor_sha256", "release", "epoch", "db", "rows", "original_before", "original_after"}
                or existing["schema"] != "crosswalk-rows/1" or existing["state"] not in {"installing", "installed", "reversing", "rolled-back"}
                or existing["manifest_sha256"] != proof["manifest_sha256"]
                or not _is_sha(lease.crosswalk_sha256) or existing["anchor_sha256"] != lease.crosswalk_sha256
                or existing["db"] != lease.db or existing["rows"] != payloads
                or existing["original_before"] != existing["original_after"]):
            raise KnowledgeError("crosswalk row receipt binding mismatch")
        rebind = existing["release"] != lease.release or existing["epoch"] != lease.epoch
        if rebind:
            install, _state = _runtime_documents(lease.runtime)
            anchor = install.get("crosswalk")
            manifest_hash = hash_bytes(json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
            if (inverse or existing["state"] != "installed" or not isinstance(anchor, dict)
                    or _crosswalk_anchor_sha256(install) != existing["anchor_sha256"]
                    or anchor.get("manifest_sha256") != existing["manifest_sha256"]
                    or manifest_hash != existing["manifest_sha256"] or anchor.get("pins") != manifest.get("pins")
                    or not isinstance(anchor.get("pins"), dict) or manifest.get("relocated_payload_sha256") != payloads
                    or not re.fullmatch(r"[A-Za-z0-9_-]+", str(existing["epoch"]))):
                raise KnowledgeError("crosswalk row receipt binding mismatch")
    if inverse and existing is None:
        raise KnowledgeError("crosswalk installed row receipt required for inverse")
    if existing is not None and ((inverse and existing["state"] == "installing")
                                 or (not inverse and existing["state"] == "reversing")):
        raise KnowledgeError("crosswalk row recovery direction mismatch")
    original_path = Path(lease.runtime) / "crosswalk-evidence/original-index.db"
    with contextlib.closing(sqlite3.connect(original_path.as_uri() + "?mode=ro", uri=True)) as original:
        with contextlib.closing(sqlite3.connect(Path(lease.db).as_uri() + "?mode=rw", uri=True)) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute("SELECT 1 FROM source_snapshots LIMIT 1").fetchone() is None:
                    raise KnowledgeError("crosswalk rows not applicable to this index")
                present = {key for key, _ in connection.execute("SELECT input_digest,payload_json FROM source_snapshots") if key in rows}
                state = existing["state"] if existing is not None else None
                if (present not in (set(), set(rows)) or (state in {None, "rolled-back"} and present)
                        or (state == "installed" and present != set(rows))):
                    raise KnowledgeError("crosswalk relocated row inventory is partial")
                before = _crosswalk_original_rows(connection, original, present, _crosswalk_policy_sha256(lease))
                if existing is not None and existing["original_before"] != before:
                    raise KnowledgeError("crosswalk row receipt original digest mismatch")
                if present:
                    live = dict(connection.execute("SELECT input_digest,payload_json FROM source_snapshots"))
                    if any(live[key] != rows[key] for key in rows):
                        raise KnowledgeError("crosswalk relocated row payload mismatch")
                if rebind:
                    require_lease(lease, root, "migration")
                    _require_crosswalk_hold(lease)
                    archive = f'{path}.rebound-{existing["epoch"]}.json'
                    try:
                        os.link(path, archive, follow_symlinks=False)
                        _fsync_directory(os.path.dirname(path))
                    except FileExistsError:
                        if (os.path.islink(archive) or not os.path.isfile(archive)
                                or stat.S_IMODE(os.stat(archive).st_mode) != 0o400
                                or Path(archive).read_bytes() != Path(path).read_bytes()):
                            raise KnowledgeError("crosswalk row receipt archive mismatch")
                    receipt = {**existing, "release": lease.release, "epoch": lease.epoch}
                    _write_private_json_atomic(path, receipt)
                    if _crosswalk_check_rows_receipt(lease, manifest) != receipt:
                        raise KnowledgeError("crosswalk row receipt readback mismatch")
                    _require_crosswalk_hold(lease)
                    return receipt
                intent = {"schema": "crosswalk-rows/1", "state": "reversing" if inverse else "installing",
                          "manifest_sha256": proof["manifest_sha256"], "anchor_sha256": lease.crosswalk_sha256, "release": lease.release, "epoch": lease.epoch,
                          "db": lease.db, "rows": payloads, "original_before": before, "original_after": before}
                require_lease(lease, root, "migration")
                _require_crosswalk_hold(lease)
                _write_private_json_atomic(path, intent)
                if inverse:
                    connection.executemany("DELETE FROM source_snapshots WHERE input_digest=?", [(key,) for key in sorted(rows)])
                elif not present:
                    connection.executemany("INSERT INTO source_snapshots(input_digest,payload_json) VALUES(?,?)", sorted(rows.items()))
                after = _crosswalk_original_rows(connection, original, set() if inverse else set(rows), _crosswalk_policy_sha256(lease))
                if before != after:
                    raise KnowledgeError("crosswalk original rows changed during transaction")
                require_lease(lease, root, "migration")
                _require_crosswalk_hold(lease)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
    receipt = {"schema": "crosswalk-rows/1", "state": "rolled-back" if inverse else "installed",
               "manifest_sha256": proof["manifest_sha256"], "anchor_sha256": lease.crosswalk_sha256, "release": lease.release, "epoch": lease.epoch,
               "db": lease.db, "rows": payloads, "original_before": before, "original_after": after}
    _write_private_json_atomic(path, receipt)
    if not inverse:
        if _crosswalk_check_rows_receipt(lease, manifest) != receipt:
            raise KnowledgeError("crosswalk row receipt readback mismatch")
    else:
        with contextlib.closing(sqlite3.connect(original_path.as_uri() + "?mode=ro", uri=True)) as original:
            with contextlib.closing(sqlite3.connect(Path(lease.db).as_uri() + "?mode=ro", uri=True)) as connection:
                if _crosswalk_original_rows(connection, original, set(), _crosswalk_policy_sha256(lease)) != after:
                    raise KnowledgeError("crosswalk inverse row readback mismatch")
        require_lease(lease, root, "migration")
    _require_crosswalk_hold(lease)
    return receipt


def verify_crosswalk_published(root: str, manifest: dict[str, Any], lease: Any) -> dict[str, Any]:
    """Accept the committed final V1 tree and any applicable installed row receipt."""
    _require_crosswalk_hold(lease)
    proof = verify_crosswalk_manifest(root, manifest, lease)
    receipt = _crosswalk_check_rows_receipt(lease, manifest) if _crosswalk_rows_applicable(lease) else None
    env = {"PATH": os.defpath, "HOME": lease.runtime, "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0"}
    tree, _tracked = _crosswalk_index_tree(root, env)
    expected = manifest["pins"]["final_tree"]
    head = _git_head(root)
    resolved = subprocess.run(["git", "-C", root, "rev-parse", "HEAD^{tree}"], env=env,
                              capture_output=True, text=True, check=False)
    if head is None or resolved.returncode or resolved.stdout.strip() != expected or tree != expected:
        raise KnowledgeError("crosswalk published tree mismatch")
    for plan in manifest["note_plans"]:
        _reject_symlink_path(root, plan["path"])
        if _current_hash(_safe_path(root, plan["path"])) != plan["after_sha256"]:
            raise KnowledgeError("crosswalk published after image mismatch")
    require_lease(lease, root, "migration")
    _require_crosswalk_hold(lease)
    return {**proof, "published_commit": head, "published_tree": tree, "rows": receipt["rows"] if receipt else {}}


def _crosswalk_journal_validation(root: str, manifest: dict[str, Any], lease: Any,
                                  document: dict[str, Any] | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    entries = document.get("entries") if document is not None else []
    if not isinstance(entries, list):
        raise KnowledgeError("crosswalk journal entries invalid")
    by_path = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise KnowledgeError("crosswalk journal entry invalid")
        path = _safe_relative(entry["path"])
        if path in by_path:
            raise KnowledgeError("duplicate crosswalk journal entry")
        by_path[path] = entry
    if document is not None and (document.get("schema") != SCHEMA or document.get("writer") != "migration"
            or document.get("release") != lease.release or document.get("epoch") != lease.epoch
            or document.get("root") != lease.vault or document.get("project_root") != lease.project_root
            or document.get("manifest") != manifest):
        raise KnowledgeError("crosswalk journal binding mismatch")
    proof = verify_crosswalk_manifest(root, manifest, lease, by_path, _return_before=True)
    if _crosswalk_rows_applicable(lease):
        _crosswalk_check_rows_receipt(lease, manifest)
    before = proof.pop("_before")
    operations = [{"operation": "patch", "path": plan["path"], "before_sha256": plan["before_sha256"],
                   "after_sha256": plan["after_sha256"], "before_content": before[plan["path"]],
                   "content": plan["content"].encode("utf-8")} for plan in manifest["note_plans"]]
    expected = [_journal_entry(item, root) for item in operations]
    if document is not None:
        if (document.get("manifest_sha256") != proof["manifest_sha256"] or document.get("crosswalk") != proof
                or len(entries) != len(expected)):
            raise KnowledgeError("crosswalk journal proof mismatch")
        for actual, wanted in zip(entries, expected):
            if (actual.get("state") not in {"pending", "applied", "rolled-back"}
                    or {key: value for key, value in actual.items() if key != "state"}
                    != {key: value for key, value in wanted.items() if key != "state"}):
                raise KnowledgeError("crosswalk journal operation mismatch")
    return proof, expected


def _crosswalk_receipt(lease: Any, proof: dict[str, Any], state: str, entries: list[dict[str, Any]],
                       conflicts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    files = [{"path": item["path"], "before_sha256": item["before_sha256"], "after_sha256": item["after_sha256"]}
             for item in entries]
    receipt = _receipt(lease, "crosswalk-" + proof["manifest_sha256"], proof["manifest_sha256"], state, files, conflicts)
    receipt["crosswalk"] = proof
    return receipt


def _crosswalk_terminal_receipt(path: str, result: dict[str, Any]) -> None:
    if os.path.exists(path):
        existing = _read_json(path)
        if existing.get("write_state") in {"applied", "rolled-back"}:
            if existing != result:
                raise KnowledgeError("crosswalk terminal receipt already differs")
            return
    _write_json_atomic(path, result)


def _apply_crosswalk_manifest(root: str, manifest: dict[str, Any], journal: str | os.PathLike[str],
                              receipt: str | os.PathLike[str], lease: Any, dry_run: bool) -> dict[str, Any]:
    _require_write_capable(lease)
    if not isinstance(lease, _Lease):
        raise KnowledgeError("crosswalk requires a migration maintenance lease")
    journal_path, receipt_path = _state_paths(lease, journal, receipt)
    document = _read_json(journal_path) if os.path.exists(journal_path) else None
    proof, entries = _crosswalk_journal_validation(root, manifest, lease, document)
    if dry_run:
        return _crosswalk_receipt(lease, proof, "blocked", entries, [{"reason": "dry-run", "writes": 0}])
    states = [_entry_state(root, entry) for entry in entries]
    if document is not None:
        if document.get("receipt_path") != receipt_path:
            raise KnowledgeError("crosswalk journal receipt binding mismatch")
        if document.get("phase") == "applied" and all(state == "after" for state in states):
            result = _crosswalk_receipt(lease, proof, "applied", entries)
            _crosswalk_terminal_receipt(receipt_path, result)
            return result
        raise KnowledgeError("existing crosswalk journal requires recovery")
    if any(state != "before" for state in states):
        raise KnowledgeError("crosswalk candidate is not a complete before image")
    document = {"schema": SCHEMA, "release": lease.release, "epoch": lease.epoch, "writer": "migration",
                "root": lease.vault, "project_root": lease.project_root, "run_id": "crosswalk-" + proof["manifest_sha256"],
                "manifest_sha256": proof["manifest_sha256"], "manifest": manifest, "crosswalk": proof,
                "receipt_path": receipt_path, "phase": "prepared", "entries": entries}
    _write_json_atomic(journal_path, document)
    try:
        require_lease(lease, root, "migration")
        if any(_entry_state(root, entry) != "before" for entry in entries):
            raise KnowledgeError("crosswalk before image changed")
        document["phase"] = "committing"
        _write_json_atomic(journal_path, document)
        for entry in entries:
            require_lease(lease, root, "migration")
            _apply_journal_entry(root, entry)
            entry["state"] = "applied"
            _write_json_atomic(journal_path, document)
        require_lease(lease, root, "migration")
        if any(_entry_state(root, entry) != "after" for entry in entries):
            raise KnowledgeError("crosswalk after image mismatch")
        document["phase"] = "applied"
        _write_json_atomic(journal_path, document)
        result = _crosswalk_receipt(lease, proof, "applied", entries)
    except Exception as exc:
        document["phase"] = "partial" if any(_entry_state(root, entry) == "after" for entry in entries) else "blocked"
        document["last_error"] = str(exc)
        _write_json_atomic(journal_path, document)
        result = _crosswalk_receipt(lease, proof, document["phase"], entries, [{"reason": str(exc), "journal": journal_path}])
        _write_json_atomic(receipt_path, result)
        if document["phase"] != "partial":
            raise KnowledgeError(str(exc)) from exc
        return result
    _crosswalk_terminal_receipt(receipt_path, result)
    return result


def _recover_crosswalk(root: str, journal_path: str, document: dict[str, Any], action: str, lease: Any) -> dict[str, Any]:
    proof, expected = _crosswalk_journal_validation(root, document["manifest"], lease, document)
    receipt_path = _scratch_path(lease, document.get("receipt_path", ""))
    if receipt_path == journal_path:
        raise KnowledgeError("crosswalk journal and receipt paths must differ")
    entries = document["entries"]
    progress_path = _scratch_path(lease, receipt_path + ".recovery.json")
    terminal_path = receipt_path if action == "resume" else _scratch_path(lease, receipt_path + ".inverse.json")
    states = [_entry_state(root, entry) for entry in entries]
    if "third" in states:
        return _crosswalk_receipt(lease, proof, "blocked", expected, [{"reason": "third-hash"}])
    order = range(len(entries)) if action == "resume" else range(len(entries) - 1, -1, -1)
    try:
        require_lease(lease, root, "migration")
        _write_json_atomic(progress_path, _crosswalk_receipt(lease, proof, "partial", expected,
                                                           [{"reason": "recovery-in-progress"}]))
        for index in order:
            require_lease(lease, root, "migration")
            if action == "resume" and states[index] == "before":
                _apply_journal_entry(root, entries[index])
                entries[index]["state"] = "applied"
                _write_json_atomic(journal_path, document)
            elif action == "rollback" and states[index] == "after":
                _rollback_journal_entry(root, entries[index])
                entries[index]["state"] = "rolled-back"
                _write_json_atomic(journal_path, document)
        wanted = "after" if action == "resume" else "before"
        if any(_entry_state(root, entry) != wanted for entry in entries):
            raise KnowledgeError("crosswalk recovery image mismatch")
        require_lease(lease, root, "migration")
        document["phase"] = "applied" if action == "resume" else "rolled-back"
        result = _crosswalk_receipt(lease, proof, document["phase"], expected)
        _crosswalk_terminal_receipt(terminal_path, result)
        _write_json_atomic(journal_path, document)
        return result
    except Exception as exc:
        document["phase"] = "partial"
        document["last_error"] = str(exc)
        _write_json_atomic(journal_path, document)
        return _crosswalk_receipt(lease, proof, "partial", expected, [{"reason": str(exc)}])


def _verify_crosswalk_candidate(vault: str, allowed: set[str], env: dict[str, str]) -> None:
    """Reject unpinned candidate paths except ignored, excluded tool state."""
    allowed_dirs = {"."} | {parent.as_posix() for path in allowed for parent in PurePosixPath(path).parents}
    entries: list[tuple[str, bool, bool]] = []
    for directory, dirs, names in os.walk(vault, followlinks=False):
        if directory == vault and ".git" in dirs:
            dirs.remove(".git")
        for name in dirs:
            absolute = os.path.join(directory, name)
            relative = os.path.relpath(absolute, vault).replace(os.sep, "/")
            entries.append((relative, True, os.path.islink(absolute)))
        for name in names:
            absolute = os.path.join(directory, name)
            relative = os.path.relpath(absolute, vault).replace(os.sep, "/")
            entries.append((relative, False, os.path.islink(absolute)))
    try:
        result = subprocess.run(
            ["git", "-C", vault, "check-ignore", "--no-index", "--stdin", "-z"],
            input=b"".join(os.fsencode(path) + b"\0" for path, _, _ in entries),
            env=env, capture_output=True, check=False,
        )
    except OSError as exc:
        raise KnowledgeError("crosswalk Git ignore check is unavailable") from exc
    if result.returncode not in {0, 1}:
        raise KnowledgeError("crosswalk Git ignore check failed")
    ignored = {os.fsdecode(path) for path in result.stdout.split(b"\0") if path}
    for relative, is_dir, is_link in entries:
        pinned = relative in (allowed_dirs if is_dir else allowed)
        if is_link and is_dir:
            raise KnowledgeError("crosswalk candidate contains a symlink")
        if not pinned and relative in ignored and (is_dir or _path_denial(relative) is not None):
            continue
        if not pinned:
            kind = "directory" if is_dir else "file"
            raise KnowledgeError(f"crosswalk candidate contains an unpinned {kind}")


def _verify_crosswalk_evidence(runtime: str, vault: str, anchor: dict[str, Any], hosts_overlay: bool, cache: dict[str, Any] | None = None) -> None:
    """Authenticate the fixed, private migration evidence without consulting live old paths."""
    _crosswalk_anchor_sha256({"crosswalk": anchor})
    pins = anchor["pins"]
    root = os.path.join(runtime, "crosswalk-evidence")
    _reject_symlink_path(runtime, "crosswalk-evidence")
    if not os.path.isdir(root) or stat.S_IMODE(os.stat(root).st_mode) not in {0o500, 0o700}:
        raise KnowledgeError("crosswalk evidence directory is unsafe")
    files = {
        "old.bundle": "old_bundle_sha256", "v1.bundle": "v1_bundle_sha256", "old-overlay.sha256": "old_overlay_sha256",
        "new-overlay.tsv": "new_overlay_sha256", "path-manifest.tsv": "path_manifest_sha256",
        "original-index.db": "index_sha256", "scripts.sha256": "scripts_manifest_sha256",
        "old-core.py": "old_core_sha256", "old-index.py": "old_index_sha256",
        "migrate.py": "link_rewriter_sha256", "map.py": "path_mapper_sha256",
    }
    if set(os.listdir(root)) != set(files) | {"old-overlay", "manifest.json"}:
        raise KnowledgeError("crosswalk evidence membership mismatch")

    def checked_file(path: str, expected: str | set[str], *, private: bool = True) -> None:
        digest = hashlib.sha256()
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or (private and stat.S_IMODE(before.st_mode) != 0o400):
                    raise KnowledgeError("crosswalk evidence file is unsafe")
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
                after = os.fstat(stream.fileno())
                named = os.stat(path, follow_symlinks=False)
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) or (
                        named.st_dev, named.st_ino) != (after.st_dev, after.st_ino):
                    raise KnowledgeError("crosswalk evidence changed during verification")
        except OSError as exc:
            raise KnowledgeError("crosswalk evidence file is unavailable") from exc
        if digest.hexdigest() not in ({expected} if isinstance(expected, str) else expected):
            raise KnowledgeError("crosswalk evidence hash mismatch")

    for name, pin in files.items():
        checked_file(os.path.join(root, name), pins[pin])
    checked_file(os.path.join(root, "manifest.json"), anchor["manifest_sha256"])
    try:
        manifest_bytes = Path(root, "manifest.json").read_bytes()
        manifest = json.loads(manifest_bytes)
        canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if (canonical != manifest_bytes or not isinstance(manifest, dict)
                or set(manifest) != {"schema", "kind", "verifier_version", "pins", "note_plans", "relocated_snapshots", "relocated_payload_sha256", "active_stale"}
                or manifest["schema"] != "ace-crosswalk/1" or manifest["kind"] != "crosswalk"
                or manifest["verifier_version"] != anchor["verifier_version"] or manifest["pins"] != pins):
            raise ValueError("manifest contract mismatch")
        claimed = {}
        if not isinstance(manifest["note_plans"], list):
            raise ValueError("manifest changes invalid")
        for item in manifest["note_plans"]:
            if (not isinstance(item, dict) or set(item) != {"old_path", "path", "before_sha256", "after_sha256", "content", "changes"}
                    or not _is_sha(item["before_sha256"]) or not _is_sha(item["after_sha256"])
                    or not isinstance(item["content"], str) or hash_bytes(item["content"].encode("utf-8")) != item["after_sha256"]):
                raise ValueError("manifest change invalid")
            _safe_relative(item["old_path"])
            path = _safe_relative(item["path"])
            if path in claimed:
                raise ValueError("duplicate manifest path")
            changes = item["changes"]
            if not isinstance(changes, dict) or not changes or set(changes) - {"history_bindings", "typed_edges", "active_repin"}:
                raise ValueError("manifest change fields invalid")
            if "history_bindings" in changes:
                history = changes["history_bindings"]
                if not isinstance(history, dict) or set(history) != {"unavailable_revisions"}:
                    raise ValueError("manifest history fields invalid")
                revisions = history["unavailable_revisions"]
                if (not isinstance(revisions, list) or any(not isinstance(value, str) or not value for value in revisions)
                        or len(set(revisions)) != len(revisions)):
                    raise ValueError("manifest revision inventory invalid")
            if "typed_edges" in changes:
                proofs = changes["typed_edges"]
                if not isinstance(proofs, dict) or not proofs or set(proofs) - {"topics", "mocs", "projects"}:
                    raise ValueError("manifest typed fields invalid")
                for proof in proofs.values():
                    if (not isinstance(proof, dict) or set(proof) != {"before", "after"}
                            or any(not isinstance(proof[key], list) or any(not isinstance(value, str) for value in proof[key])
                                   for key in ("before", "after")) or len(proof["before"]) != len(proof["after"])):
                        raise ValueError("manifest typed proof invalid")
                    for value in proof["before"] + proof["after"]:
                        _safe_relative(value)
            if "active_repin" in changes:
                repin = changes["active_repin"]
                if (not isinstance(repin, dict) or set(repin) != {"topic_path", "old_snapshot_id", "relocated_snapshot_id", "compiled_from", "input_digest"}
                        or repin["topic_path"] != path
                        or not all(_is_sha(repin[key]) for key in ("old_snapshot_id", "relocated_snapshot_id", "input_digest"))
                        or not isinstance(repin["compiled_from"], list) or any(not _valid_source_ref(ref) for ref in repin["compiled_from"])):
                    raise ValueError("manifest active repin invalid")
            claimed[path] = (item["before_sha256"], item["after_sha256"])
        if list(claimed) != sorted(claimed):
            raise ValueError("manifest note plans are not sorted")
        snapshots = manifest["relocated_snapshots"]
        if (not isinstance(snapshots, dict) or any(not _is_sha(key) or not _is_sha(value) for key, value in snapshots.items())
                or len(set(snapshots.values())) != len(snapshots)):
            raise ValueError("manifest snapshot inventory invalid")
        payload_hashes = manifest["relocated_payload_sha256"]
        repin_ids = {item["changes"]["active_repin"]["relocated_snapshot_id"] for item in manifest["note_plans"]
                     if "active_repin" in item["changes"]}
        if (not isinstance(payload_hashes, dict) or set(payload_hashes) != set(snapshots.values()) | repin_ids
                or any(not _is_sha(key) or not _is_sha(value) for key, value in payload_hashes.items())):
            raise ValueError("manifest snapshot payload hashes invalid")
        active = manifest["active_stale"]
        if not isinstance(active, list):
            raise ValueError("manifest active inventory invalid")
        active_paths = set()
        for item in active:
            if (not isinstance(item, dict) or set(item) != {"path", "reason", "original_snapshot_id", "detail"}
                    or not isinstance(item["reason"], str)
                    or not item["reason"] or not _is_sha(item["original_snapshot_id"]) or not isinstance(item["detail"], dict)):
                raise ValueError("manifest active disposition invalid")
            path = _safe_relative(item["path"])
            if path in active_paths:
                raise ValueError("duplicate active disposition")
            active_paths.add(path)
        if [item["path"] for item in active] != sorted(active_paths):
            raise ValueError("manifest active dispositions are not sorted")
    except (OSError, ValueError, TypeError, KeyError, KnowledgeError) as exc:
        raise KnowledgeError("crosswalk manifest is invalid") from exc
    overlay_root = os.path.join(root, "old-overlay")
    if os.path.islink(overlay_root) or not os.path.isdir(overlay_root):
        raise KnowledgeError("crosswalk old overlay is unsafe")
    old_overlay = {}
    for line in Path(root, "old-overlay.sha256").read_text(encoding="utf-8").splitlines():
        digest, separator, path = line.partition("  ")
        if not separator or not _is_sha(digest):
            raise KnowledgeError("crosswalk old overlay manifest is invalid")
        path = _safe_relative(path.removeprefix("./"))
        if path in old_overlay:
            raise KnowledgeError("crosswalk old overlay manifest is invalid")
        old_overlay[path] = digest
    observed = set()
    expected_dirs = {"."} | {PurePosixPath(path).parent.as_posix() for path in old_overlay}
    expected_dirs |= {parent.as_posix() for path in old_overlay for parent in PurePosixPath(path).parents}
    observed_dirs = set()
    for directory, dirs, names in os.walk(overlay_root, followlinks=False):
        if stat.S_IMODE(os.stat(directory).st_mode) not in {0o500, 0o700}:
            raise KnowledgeError("crosswalk old overlay directory is unsafe")
        observed_dirs.add(os.path.relpath(directory, overlay_root).replace(os.sep, "/"))
        for name in dirs:
            if os.path.islink(os.path.join(directory, name)):
                raise KnowledgeError("crosswalk old overlay is unsafe")
        for name in names:
            absolute = os.path.join(directory, name)
            relative = os.path.relpath(absolute, overlay_root).replace(os.sep, "/")
            if relative not in old_overlay:
                raise KnowledgeError("crosswalk old overlay membership mismatch")
            checked_file(absolute, old_overlay[relative])
            observed.add(relative)
    if observed != set(old_overlay) or observed_dirs != expected_dirs:
        raise KnowledgeError("crosswalk old overlay membership mismatch")
    with open(os.path.join(root, "path-manifest.tsv"), encoding="utf-8", newline="") as stream:
        path_rows = list(csv.DictReader(stream, delimiter="\t"))
    mapping = {row["old_path"]: row["new_path"] for row in path_rows}
    if len(mapping) != len(path_rows) or len(set(mapping.values())) != len(path_rows):
        raise KnowledgeError("crosswalk path mapping is ambiguous")
    with open(os.path.join(root, "new-overlay.tsv"), encoding="utf-8", newline="") as stream:
        new_rows = list(csv.DictReader(stream, delimiter="\t"))
    if (len(new_rows) != len(old_overlay) or {row["old_path"] for row in new_rows} != set(old_overlay)
            or len({row["new_path"] for row in new_rows}) != len(new_rows)):
        raise KnowledgeError("crosswalk new overlay membership mismatch")
    exclusions = []
    for row in new_rows:
        old_path, new_path, digest = row["old_path"], _safe_relative(row["new_path"]), row["sha256"]
        if mapping.get(old_path) != new_path or not _is_sha(digest):
            raise KnowledgeError("crosswalk overlay mapping mismatch")
        expected = {digest}
        if new_path in claimed:
            before, after = claimed[new_path]
            if before != digest:
                raise KnowledgeError("crosswalk overlay before hash mismatch")
            expected.add(after)
        if hosts_overlay:
            _reject_symlink_path(vault, new_path)
            checked_file(_safe_path(vault, new_path), expected, private=False)
        else:
            if os.path.lexists(os.path.join(vault, new_path)) or os.path.lexists(os.path.join(vault, old_path)):
                raise KnowledgeError("crosswalk overlay present on a non-hosting clone")
            _reject_symlink_path(vault, old_path)
            _reject_symlink_path(vault, new_path)
        allowed, reason = eligibility(new_path)
        if not allowed:
            exclusions.append({"path": new_path, "reason": reason})
    if sorted(exclusions, key=lambda item: item["path"]) != sorted(pins["overlay_exclusions"], key=lambda item: item["path"]):
        raise KnowledgeError("crosswalk overlay exclusions changed")
    env = {"PATH": os.defpath, "HOME": runtime, "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0"}
    try:
        bundle = os.path.join(root, "old.bundle")
        verify = subprocess.run(["git", "-C", vault, "bundle", "verify", bundle], env=env, capture_output=True, check=False)
        heads = subprocess.run(["git", "bundle", "list-heads", bundle], env=env, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise KnowledgeError("crosswalk Git bundle is unavailable") from exc
    if verify.returncode or heads.returncode or heads.stdout.splitlines() != [pins["old_commit"] + " refs/crosswalk/old"]:
        raise KnowledgeError("crosswalk Git bundle is invalid")
    tree, tracked = _crosswalk_index_tree(vault, env)
    if tree not in {pins["new_tree"], pins["final_tree"]}:
        raise KnowledgeError("crosswalk candidate tree changed")
    overlay_paths = {row["new_path"] for row in new_rows}
    if set(claimed) & overlay_paths:
        raise KnowledgeError("crosswalk plan targets an untracked overlay")
    key = _crosswalk_anchor_sha256({"crosswalk": anchor})
    if cache is None or cache.get("key") != key:
        v1_tracked, _before, _final_tree = _crosswalk_v1_tree(runtime, pins, manifest["note_plans"], overlay_paths)
        if cache is not None:
            cache.update(key=key, tracked=v1_tracked, before=_before, final_tree=_final_tree)
    else:
        v1_tracked = cache["tracked"]
    if set(v1_tracked) != set(tracked):
        raise KnowledgeError("crosswalk tracked inventory changed")
    if set(tracked) & overlay_paths:
        raise KnowledgeError("crosswalk overlay collides with the candidate tree")
    if not set(claimed) <= set(tracked) | overlay_paths:
        raise KnowledgeError("crosswalk manifest owner is not in the candidate")
    for relative, (mode, oid) in tracked.items():
        _reject_symlink_path(vault, relative)
        absolute = _safe_path(vault, relative)
        try:
            descriptor = os.open(absolute, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or bool(before.st_mode & 0o111) != (mode == b"100755"):
                    raise KnowledgeError("crosswalk candidate file mode changed")
                git_hash = hashlib.sha1(b"blob " + str(before.st_size).encode("ascii") + b"\0")
                content_hash = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    git_hash.update(chunk)
                    content_hash.update(chunk)
                after = os.fstat(stream.fileno())
                named = os.stat(absolute, follow_symlinks=False)
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) or (
                        named.st_dev, named.st_ino) != (after.st_dev, after.st_ino):
                    raise KnowledgeError("crosswalk candidate changed during verification")
        except OSError as exc:
            raise KnowledgeError("crosswalk candidate file is unavailable") from exc
        digest = content_hash.hexdigest()
        if relative in claimed:
            expected_before, expected_after = claimed[relative]
            if digest not in {expected_before, expected_after}:
                raise KnowledgeError("crosswalk candidate file changed")
        elif (mode, oid) != v1_tracked[relative] or git_hash.hexdigest() != oid:
            raise KnowledgeError("crosswalk candidate file changed")
    allowed = set(tracked) | (overlay_paths if hosts_overlay else set())
    _verify_crosswalk_candidate(vault, allowed, env)


def _runtime_documents(runtime: str) -> tuple[dict[str, Any], dict[str, Any]]:
    install = _read_json(os.path.join(runtime, "install.json"))
    state = _read_json(os.path.join(runtime, "state", "release.json"))
    required_install = {
        "schema",
        "release",
        "project_root",
        "source_root",
        "vault",
        "db",
        "python",
        "files",
        "sources",
    }
    required_state = {"schema", "release", "epoch", "phase", "manifest_sha256"}
    if not required_install <= set(install) or not required_state <= set(state):
        raise KnowledgeError("install/release document is missing frozen fields")
    if (
        install["schema"] != SCHEMA
        or state["schema"] != SCHEMA
        or install["release"] != state["release"]
    ):
        raise KnowledgeError("install/release schema binding mismatch")
    if not isinstance(install["release"], str) or not install["release"]:
        raise KnowledgeError("release identifier is invalid")
    if not isinstance(install["files"], dict):
        raise KnowledgeError("install files must map source paths to SHA-256 values")
    if not install["files"]:
        raise KnowledgeError("install files must pin at least one source file")
    _crosswalk_anchor_sha256(install)
    if (
        not isinstance(state["epoch"], (str, int))
        or isinstance(state["epoch"], bool)
        or not state["epoch"]
    ):
        raise KnowledgeError("release epoch is invalid")
    if state["phase"] not in {"active", "quiescing", "blocked", "staged"}:
        raise KnowledgeError("release phase is invalid")
    if not _is_sha(state["manifest_sha256"]):
        raise KnowledgeError("release manifest hash is invalid")
    if state["manifest_sha256"] != install_manifest_sha256(install):
        # a changed corpus/interpreter/source binding is a different release, never authorised by the old state
        raise KnowledgeError("install document does not match the release manifest")
    for key in ("project_root", "source_root", "vault", "db", "python"):
        value = install[key]
        if not isinstance(value, str) or not os.path.isabs(value):
            raise KnowledgeError(f"install {key} must be an absolute path")
    sources = install["sources"]
    if sources is not None and (
        not isinstance(sources, dict) or set(sources) - {"telegram", "x"}
    ):
        raise KnowledgeError(
            "install sources must be null or contain only telegram/x bindings"
        )
    for key, value in (sources or {}).items():
        if value is not None and not isinstance(value, (str, dict)):
            raise KnowledgeError(f"install source binding {key} is invalid")
        if isinstance(value, dict) and not all(isinstance(name, str) for name in value):
            raise KnowledgeError(f"install source binding {key} is invalid")
    return install, state


def _verify_install_files(install: dict[str, Any]) -> None:
    source_root = os.path.realpath(install["source_root"])
    for relative, expected in install["files"].items():
        relative = _safe_relative(relative)
        if not _is_sha(expected):
            raise KnowledgeError(f"install source hash is invalid: {relative}")
        absolute = os.path.abspath(os.path.join(source_root, *relative.split("/")))
        if os.path.commonpath(
            [source_root, absolute]
        ) != source_root or not os.path.isfile(absolute):
            raise KnowledgeError(f"installed source is missing or unsafe: {relative}")
        cursor = source_root
        for part in relative.split("/"):
            cursor = os.path.join(cursor, part)
            if os.path.islink(cursor):
                raise KnowledgeError(
                    f"installed source traverses a symlink: {relative}"
                )
        if hash_bytes(Path(absolute).read_bytes()) != expected:
            raise KnowledgeError(f"installed source drift: {relative}")


def _validate_runtime_layout(
    project_root: str, source_root: str, runtime_path: str, writer: str, maintenance: bool
) -> bool:
    project = os.path.realpath(project_root)
    source = os.path.realpath(source_root)
    runtime = os.path.realpath(runtime_path)
    import_runtime = os.path.join(project, "evidence", "vault-ace", "stage", "daily-import", "runtime")
    if runtime == import_runtime:
        if source == os.path.join(project, "oci-gajaeway", "knowledge") and writer == "migration" and maintenance:
            return False
        raise KnowledgeError("staged import runtime requires a migration maintenance lease")
    layouts = (
        (
            os.path.join(project, "oci-gajaeway", "knowledge"),
            os.path.join(project, "var", "knowledge", "runtime"),
        ),
        (
            os.path.join(project, ".knowledge", "code"),
            os.path.join(project, ".knowledge"),
        ),
        (
            "/home/ubuntu/.gajaeway/workspace/knowledge",
            "/workspace/opt/knowledge",
        ) if project == "/workspace" else ("", ""),
    )
    if (source, runtime) not in layouts:
        raise KnowledgeError(
            "source/runtime roots do not match an approved project layout"
        )
    return (source, runtime) == layouts[0] and project != "/workspace"


def read_release_hold(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read the strict operator hold contract without following symlinks."""
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate hold key")
            result[key] = value
        return result

    try:
        descriptor = os.open(os.fspath(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o400:
                raise ValueError("unsafe hold file")
            hold = json.load(stream, object_pairs_hook=unique)
        if (not isinstance(hold, dict) or set(hold) != {"schema", "release_id", "held_at", "allow"}
                or hold["schema"] != "knowledge-release-hold/1"
                or not isinstance(hold["release_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", hold["release_id"])
                or not isinstance(hold["held_at"], str)
                or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", hold["held_at"])
                or not isinstance(hold["allow"], list)
                or any(not isinstance(item, str) or not re.fullmatch(r"[a-z][a-z-]*", item) for item in hold["allow"])
                or hold["allow"] != sorted(set(hold["allow"]))):
            raise ValueError("invalid hold schema")
        dt.datetime.fromisoformat(hold["held_at"][:-1] + "+00:00")
        return hold
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise KnowledgeError("release hold invalid") from exc


def _lease_hold_check(runtime: str, install: dict[str, Any], purpose: str | None) -> None:
    path = os.path.join(runtime, "release-hold.json")
    if not os.path.lexists(path):
        if purpose == "crosswalk":
            raise KnowledgeError("crosswalk release hold required")
        return
    hold = read_release_hold(path)
    if purpose not in hold["allow"]:
        raise KnowledgeError("release held")
    if purpose == "crosswalk":
        anchor = install.get("crosswalk")
        if not isinstance(anchor, dict) or anchor.get("release_id") != hold["release_id"]:
            raise KnowledgeError("crosswalk release hold binding mismatch")
    if purpose == "site-release" and os.environ.get("KNOWLEDGE_SITE_RELEASE_ID") != hold["release_id"]:
        raise KnowledgeError("site release hold binding mismatch")


@contextlib.contextmanager
def write_lease(
    runtime: str | os.PathLike[str], writer: str, maintenance: bool = False, *, purpose: str | None = None
) -> Iterator[_Lease]:
    if writer not in _ALLOWED_WRITERS:
        raise KnowledgeError(f"unknown writer: {writer}")
    if maintenance and writer not in {"migration", "sync"}:
        raise KnowledgeError("maintenance leases are reserved for migration and staged-release validation")
    if writer == "migration" and not maintenance:
        raise KnowledgeError("migration requires a maintenance lease")
    if purpose not in {None, "crosswalk", "installer-stage", "site-release"}:
        raise KnowledgeError("invalid lease purpose")
    if purpose == "crosswalk" and (writer != "migration" or not maintenance):
        raise KnowledgeError("crosswalk purpose requires migration maintenance lease")
    if purpose in {"installer-stage", "site-release"} and (writer != "sync" or not maintenance):
        raise KnowledgeError("staged purpose requires sync maintenance lease")
    runtime_path = os.path.realpath(os.fspath(runtime))
    if not os.path.isdir(runtime_path):
        raise KnowledgeError("runtime directory does not exist")
    install_path = os.path.join(runtime_path, "install.json")
    state_path = os.path.join(runtime_path, "state", "release.json")
    if os.path.islink(install_path) or os.path.islink(state_path):
        raise KnowledgeError("install and release documents cannot be symlinks")
    lock_path = os.path.join(runtime_path, "writer.lock")
    if os.path.islink(lock_path):
        raise KnowledgeError("writer lock cannot be a symlink")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        install, state = _runtime_documents(runtime_path)
        _lease_hold_check(runtime_path, install, purpose)
        _verify_install_files(install)
        phase = state["phase"]
        if maintenance and writer == "sync":
            # installer readiness: the index may be built and read while the release is staged, so no ordinary
            # writer (which needs an active release) can touch the vault before every probe has passed
            if phase != "staged":
                raise KnowledgeError("staged-release validation lease requires a staged release")
        elif maintenance:
            if phase not in {"blocked", "staged"}:
                raise KnowledgeError(
                    "migration maintenance lease requires blocked or staged release"
                )
        elif phase != "active":
            raise KnowledgeError("ordinary writes require an active release")
        project_root = os.path.realpath(install["project_root"])
        source_root = os.path.realpath(install["source_root"])
        vault = os.path.realpath(install["vault"])
        hosts_overlay = _validate_runtime_layout(project_root, source_root, runtime_path, writer, maintenance)
        if runtime_path == os.path.join(project_root, "evidence", "vault-ace", "stage", "daily-import", "runtime"):
            _reject_symlink_path(project_root, "evidence/vault-ace/stage/daily-import/runtime")
            if (vault != os.path.join(project_root, "evidence", "vault-ace", "stage", "vault-v1")
                    or os.path.commonpath([runtime_path, os.path.realpath(install["db"])]) != runtime_path):
                raise KnowledgeError("staged import runtime bindings are invalid")
        if (
            not os.path.isdir(project_root)
            or not os.path.isdir(source_root)
            or not os.path.isdir(vault)
        ):
            raise KnowledgeError(
                "installed project root, source root, or vault does not exist"
            )
        crosswalk_cache: dict[str, Any] = {}
        if "crosswalk" in install:
            _verify_crosswalk_evidence(runtime_path, vault, install["crosswalk"], hosts_overlay, crosswalk_cache)
        token = uuid.uuid4().hex
        lease = _Lease(
            runtime=runtime_path,
            writer=writer,
            maintenance=maintenance,
            project_root=project_root,
            source_root=source_root,
            vault=vault,
            db=os.path.realpath(install["db"]),
            sources_json=json.dumps(
                install["sources"],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            release=install["release"],
            epoch=state["epoch"],
            manifest_sha256=state["manifest_sha256"],
            lock_fd=descriptor,
            lock_path=lock_path,
            pid=os.getpid(),
            thread_id=threading.get_ident(),
            token=token,
            crosswalk_sha256=_crosswalk_anchor_sha256(install),
            purpose=purpose,
            crosswalk_cache=crosswalk_cache,
        )
        _ACTIVE_LEASES[token] = lease
        try:
            yield lease
        finally:
            lease.active = False
            _ACTIVE_LEASES.pop(token, None)
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _require_write_capable(lease: Any) -> None:
    """Every vault-writing entrypoint (apply, recover) refuses the read-only staged-release validation lease."""
    if isinstance(lease, _Lease) and lease.maintenance and lease.writer == "sync":
        raise KnowledgeError("a staged-release validation lease cannot write vault files")
    if isinstance(lease, _Lease) and lease.runtime == os.path.join(lease.project_root, "evidence", "vault-ace", "stage", "daily-import", "runtime"):
        raise KnowledgeError("a staged import lease cannot write vault files")


def require_lease(lease: Any, root: str | os.PathLike[str], writer: str) -> None:
    if (
        not isinstance(lease, _Lease)
        or not lease.active
        or _ACTIVE_LEASES.get(lease.token) is not lease
    ):
        raise KnowledgeError("a live write lease is required")
    if lease.pid != os.getpid() or lease.thread_id != threading.get_ident():
        raise KnowledgeError("write lease belongs to a different process or thread")
    if writer != lease.writer:
        raise KnowledgeError("write lease writer mismatch")
    if os.path.realpath(os.fspath(root)) != lease.vault:
        raise KnowledgeError("write lease vault mismatch")
    try:
        lock_stat = os.stat(lease.lock_path, follow_symlinks=False)
        fd_stat = os.fstat(lease.lock_fd)
    except OSError as exc:
        raise KnowledgeError("write lease lock is no longer held") from exc
    if stat.S_ISLNK(lock_stat.st_mode) or (lock_stat.st_dev, lock_stat.st_ino) != (
        fd_stat.st_dev,
        fd_stat.st_ino,
    ):
        raise KnowledgeError("write lease lock identity changed")
    try:
        fcntl.flock(lease.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise KnowledgeError("write lease lock is not held") from exc
    install, state = _runtime_documents(lease.runtime)
    _lease_hold_check(lease.runtime, install, lease.purpose)
    _verify_install_files(install)
    if state["phase"] not in (
        {"blocked", "staged"} if lease.maintenance else {"active"}
    ):
        raise KnowledgeError("release phase no longer permits this writer")
    if (
        install["release"] != lease.release
        or state["release"] != lease.release
        or state["epoch"] != lease.epoch
        or state["manifest_sha256"] != lease.manifest_sha256
    ):
        raise KnowledgeError("write lease release/epoch changed")
    if _crosswalk_anchor_sha256(install) != lease.crosswalk_sha256:
        raise KnowledgeError("write lease crosswalk anchor changed")
    if (
        os.path.realpath(install["project_root"]) != lease.project_root
        or os.path.realpath(install["source_root"]) != lease.source_root
        or os.path.realpath(install["vault"]) != lease.vault
        or os.path.realpath(install["db"]) != lease.db
        or json.dumps(
            install["sources"],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        != lease.sources_json
    ):
        raise KnowledgeError("write lease roots changed")
    hosts_overlay = _validate_runtime_layout(lease.project_root, lease.source_root, lease.runtime, lease.writer, lease.maintenance)
    if "crosswalk" in install:
        _verify_crosswalk_evidence(lease.runtime, lease.vault, install["crosswalk"], hosts_overlay, lease.crosswalk_cache)


def _metadata_date_from_text(text: str) -> str | None:
    metadata, _body = parse_note(text)
    return _date_string(metadata.get("date")) if isinstance(metadata, dict) else None


def _evidenced_title(relative: str, body: str) -> str:
    """The note's own first H1, else its filename stem: the only titles migration may add."""
    match = re.search(r"(?m)^#[ \t]+(.+?)[ \t#]*$", body)
    return match.group(1).strip() if match else Path(relative).stem


_NATIVE_ORIGINS = frozenset({"x", "telegram"})


def plan_migration(
    root: str | os.PathLike[str], inventory_doc: dict[str, Any]
) -> dict[str, Any]:
    root_abs = os.path.realpath(os.fspath(root))
    if (
        not isinstance(inventory_doc, dict)
        or inventory_doc.get("schema") != SCHEMA
        or inventory_doc.get("root") != root_abs
    ):
        raise KnowledgeError("migration requires matching current inventory")
    entries = inventory_doc.get("files")
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict) for entry in entries
    ):
        raise KnowledgeError("inventory files are malformed")
    baseline = inventory_doc.get("baseline")
    if baseline is not None and (
        not isinstance(baseline, str) or not _HEX_GIT.fullmatch(baseline)
    ):
        raise KnowledgeError("inventory baseline is malformed")
    files: list[dict[str, Any]] = []
    moves: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    inventory_by_path = {
        entry.get("path"): entry
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("path"), str)
    }

    for entry in entries:
        relative = entry.get("path")
        if (
            not isinstance(relative, str)
            or not relative.endswith(".md")
            or entry.get("eligibility") is not True
        ):
            continue
        absolute = _safe_path(root_abs, relative)
        if not os.path.isfile(absolute):
            continue
        try:
            before_bytes = Path(absolute).read_bytes()
            if hash_bytes(before_bytes) != entry.get("sha256"):
                conflicts.append(
                    {"path": relative, "reason": "changed-since-inventory"}
                )
                continue
            before = before_bytes.decode("utf-8")
            metadata, _body = parse_note(before)
        except (OSError, UnicodeDecodeError, KnowledgeError):
            continue
        if metadata is None:
            if not ("/" not in relative and re.fullmatch(r"\d{6}\.md", relative)):
                conflicts.append({"path": relative, "reason": "no-frontmatter-needs-review"})
            continue
        if not isinstance(metadata, dict):
            metadata = {}
        updates: dict[str, Any] = {}
        topic_suffix = False
        note_type = metadata.get("type")
        if note_type == "topic" and not managed_blocks(before):
            legacy = metadata.get("compiled_from")
            if not before.endswith("\n") or metadata.get("legacy_compiled_from") is not None:
                conflicts.append({"path": relative, "reason": "topic-init-needs-review"})
            else:
                updates.update({
                    "mocs": metadata.get("mocs") if metadata.get("mocs") is not None else [],
                    "projects": metadata.get("projects") if metadata.get("projects") is not None else [],
                    "date_compiled": None, "compiled_from": [], "summary_hash": hash_bytes(b""),
                    "input_digest": input_digest([]),
                })
                if legacy:
                    updates["legacy_compiled_from"] = legacy
                topic_suffix = True
        elif note_type not in NOTE_TYPES:
            conflicts.append({"path": relative, "reason": "semantic-type-needs-review"})
        for key in ("aliases", "tags"):
            if metadata.get(key) is None:
                updates[key] = []
        if metadata.get("title") in (None, ""):
            updates["title"] = _evidenced_title(relative, _body)
        if "date" not in metadata:
            conflicts.append({"path": relative, "reason": "date-needs-review"})
        root_daily = "/" not in relative and re.fullmatch(r"\d{6}\.md", relative)
        if note_type == "daily" and not root_daily:
            # Recorded statistics are kept; only absent fields are initialized to schema 3 and unknown values.
            for key, value in MIGRATION_DAILY_INIT.items():
                if metadata.get(key) is None:
                    updates[key] = copy.deepcopy(value)
        if note_type == "capture" and str(metadata.get("origin", "")).partition("/")[0].casefold() in _NATIVE_ORIGINS and not metadata.get("source_refs"):
            conflicts.append({"path": relative, "reason": "capture-source-refs-unavailable"})
        if note_type == "moc" and (not isinstance(metadata.get("parents"), list) or "topics" not in managed_blocks(before)):
            conflicts.append({"path": relative, "reason": "moc-needs-owner-curation"})
        if updates:
            # one canonical key order, shared with the migration validator
            after = patch_frontmatter(before, dict(sorted(updates.items())))
            if topic_suffix:
                after += TOPIC_INIT_SUFFIX
            files.append(
                {
                    "path": relative,
                    "operation": "patch",
                    "regions": ["metadata:semantic"],
                    "before_sha256": hash_bytes(before_bytes),
                    "after_sha256": _hash_text(after),
                    "protected_sha256": protected_digest(relative, before, "migration"),
                    "content": after,
                    "reviewed": False,
                }
            )
        if "/" not in relative and re.fullmatch(r"\d{6}\.md", relative):
            source_date = Path(relative).stem
            try:
                date_value = dt.date(
                    2000 + int(source_date[:2]),
                    int(source_date[2:4]),
                    int(source_date[4:6]),
                )
            except ValueError:
                conflicts.append(
                    {"path": relative, "reason": "daily-source-path-invalid-date"}
                )
                continue
            if (
                metadata.get("type") != "daily"
                or _date_string(metadata.get("date")) != date_value.isoformat()
            ):
                conflicts.append(
                    {"path": relative, "reason": "daily-source-type-or-date-mismatch"}
                )
                continue
            target = f"{ACE_PATHS['daily']}/{date_value:%y-%m}/{relative}"
            target_absolute = _safe_path(root_abs, target)
            if not os.path.lexists(target_absolute):
                moves.append(
                    {
                        "from": relative,
                        "to": target,
                        "before_sha256": hash_bytes(before_bytes),
                        "reviewed": False,
                    }
                )
                continue
            if not os.path.isfile(target_absolute):
                conflicts.append(
                    {
                        "path": relative,
                        "target": target,
                        "reason": "daily-target-not-file",
                    }
                )
                continue
            target_bytes = Path(target_absolute).read_bytes()
            target_inventory = inventory_by_path.get(target)
            if target_inventory is None or hash_bytes(
                target_bytes
            ) != target_inventory.get("sha256"):
                conflicts.append(
                    {
                        "path": relative,
                        "target": target,
                        "reason": "daily-target-changed-since-inventory",
                    }
                )
                continue
            if target_bytes != before_bytes:
                conflicts.append(
                    {
                        "path": relative,
                        "target": target,
                        "reason": "daily-collision-divergent",
                    }
                )
            else:
                files.append(
                    {
                        "path": relative,
                        "operation": "remove",
                        "regions": [f"migration:duplicate-daily:{target}"],
                        "before_sha256": hash_bytes(before_bytes),
                        "after_sha256": None,
                        "protected_sha256": protected_digest(
                            relative, before, "migration"
                        ),
                        "content": None,
                        "reviewed": False,
                    }
                )

    return {
        "schema": SCHEMA,
        "release": inventory_doc.get("release"),
        "run_id": f"migration-{uuid.uuid4().hex}",
        "root": root_abs,
        "baseline": baseline,
        "writer": "migration",
        "files": files,
        "moves": moves,
        "conflicts": conflicts,
    }


def _iter_markdown(root: str) -> Iterator[str]:
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        dirs[:] = [
            name for name in dirs if not os.path.islink(os.path.join(current, name))
        ]
        for filename in files:
            if filename.casefold().endswith(".md"):
                yield os.path.relpath(os.path.join(current, filename), root).replace(
                    os.sep, "/"
                )


def _lint_one(relative: str, text: str) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        metadata, body = parse_note(text)
        blocks = managed_blocks(text)
    except KnowledgeError:
        return ["frontmatter-or-managed-markers:invalid"], warnings
    if metadata is None:
        return ["frontmatter:missing"], warnings
    note_type = metadata.get("type")
    if not isinstance(note_type, str) or note_type not in NOTE_TYPES:
        errors.append("type:invalid")
    if relative == ACE_PATHS["home"] and note_type != "index":
        errors.append("type:home-requires-index")
    if note_type == "index" and relative != ACE_PATHS["notes_index"] and not relative.startswith(ACE_PATHS["maps"] + "/"):
        errors.append("type:index-reserved-path")
    if note_type == "daily" and not re.fullmatch(
        re.escape(ACE_PATHS["daily"]) + r"/\d{2}-\d{2}/\d{6}\.md", relative
    ):
        errors.append("path:daily-canonical-format-required")
    if not isinstance(metadata.get("title"), str) or not metadata["title"].strip():
        errors.append("title:required-nonempty-string")
    if "date" not in metadata:
        errors.append("date:required")
    elif metadata["date"] is not None and _date_string(metadata["date"]) is None:
        errors.append("date:invalid-format")
    elif (
        metadata["date"] is None
        and isinstance(note_type, str)
        and note_type in {"capture", "daily", "weekly"}
    ):
        errors.append("date:required-for-semantic-type")
    elif metadata["date"] is None:
        warnings.append("date:null-requires-reviewed-migration-evidence")
    for key in ("aliases", "tags"):
        if (
            key not in metadata
            or not isinstance(metadata[key], list)
            or any(not isinstance(item, str) for item in metadata.get(key, []))
        ):
            errors.append(f"{key}:invalid-string-list")
    if note_type == "capture":
        if not _valid_path_list(metadata.get("topics", [])):
            errors.append("topics:invalid-path-list")
        if (
            not isinstance(metadata.get("source"), str)
            or not metadata["source"].strip()
            or not isinstance(metadata.get("origin"), str)
            or not metadata["origin"].strip()
        ):
            errors.append("source-or-origin:required")
        try:
            capture_source_refs(metadata)
        except KnowledgeError:
            errors.append("source_refs:invalid")
        for key in ("tickers", "links"):
            if not isinstance(metadata.get(key, []), list) or any(
                not isinstance(value, str) for value in metadata.get(key, [])
            ):
                errors.append(f"{key}:invalid-string-list")
        if not isinstance(metadata.get("importance"), str) or metadata[
            "importance"
        ] not in {"low", "normal", "high"}:
            errors.append("importance:invalid")
        if not isinstance(metadata.get("kind"), str) or metadata["kind"] not in {
            "hot",
            "trending",
            "digest",
            "deep",
            "forward",
            "post",
            "article",
            "paper",
            "video",
            "note",
        }:
            errors.append("kind:invalid")
    if note_type == "topic":
        for key in ("mocs", "projects", "compiled_from"):
            if key not in metadata or not isinstance(metadata[key], list):
                errors.append(f"{key}:required-list")
        for key in ("mocs", "projects"):
            if key in metadata and not _valid_path_list(metadata[key]):
                errors.append(f"{key}:invalid-path-list")
        for key in ("date_compiled", "summary_hash", "input_digest"):
            if key not in metadata:
                errors.append(f"{key}:required")
        if "current" not in blocks or "history" not in blocks:
            errors.append("managed:topic-current-and-history-required")
        elif isinstance(metadata, dict):
            try:
                _validate_topic_history(text, metadata, blocks)
            except KnowledgeError:
                errors.append("history:invalid")
        if "input_digest" in metadata and not _is_sha(metadata["input_digest"]):
            errors.append("input_digest:invalid-sha256")
        if "summary_hash" in metadata and not _is_sha(metadata["summary_hash"]):
            errors.append("summary_hash:invalid-sha256")
        if (
            "date_compiled" in metadata
            and metadata["date_compiled"] is not None
            and _date_string(metadata["date_compiled"]) is None
        ):
            errors.append("date_compiled:invalid-format")
        if "compiled_from" in metadata and any(
            not _valid_source_ref(ref) for ref in metadata["compiled_from"]
        ):
            errors.append("compiled_from:invalid-source-ref")
    if note_type == "moc":
        if not _valid_path_list(metadata.get("parents")):
            errors.append("parents:invalid-path-list")
        if "topics" not in blocks:
            errors.append("managed:topics-required")
    if note_type == "daily":
        if type(metadata.get("daily_schema")) is not int or metadata["daily_schema"] not in {2, 3}:
            errors.append("daily_schema:unsupported")
        if not isinstance(metadata.get("stats"), dict) or not isinstance(
            metadata.get("stat_coverage"), dict
        ):
            errors.append("stats-or-stat_coverage:invalid-mapping")
    if not body.strip():
        warnings.append("body:empty")
    return errors, warnings


def lint(
    root: str | os.PathLike[str],
    warn: bool = False,
    paths: Iterable[str] | None = None,
) -> int:
    """Validate every Markdown note, or only the given vault-relative ``paths`` (the files a writer commits)."""
    root_abs = os.path.realpath(os.fspath(root))
    if not os.path.isdir(root_abs):
        print("ERROR vault: not-directory")
        return 1
    errors = 0
    warnings = 0
    files = 0
    if paths is None:
        selected = sorted(_iter_markdown(root_abs))
    else:
        selected = sorted(
            {_safe_relative(path) for path in paths if path.casefold().endswith(".md")}
        )
    for relative in selected:
        absolute = os.path.join(root_abs, *relative.split("/"))
        if _path_denial(relative):
            continue
        if paths is not None and any(
            os.path.islink(os.path.join(root_abs, *relative.split("/")[: depth + 1]))
            for depth in range(relative.count("/") + 1)
        ):
            # full lint never descends into symlinked directories; a named note may not reach outside the vault either
            print(f"ERROR {relative}: symlink:refused")
            errors += 1
            files += 1
            continue
        try:
            raw = Path(absolute).read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            print(f"ERROR {relative}: read:failed")
            errors += 1
            files += 1
            continue
        allowed, reason = eligibility(relative, text)
        if not allowed:
            continue
        item_errors, item_warnings = _lint_one(relative, text)
        files += 1
        for message in item_errors:
            print(f"ERROR {relative}: {message}")
            errors += 1
        if warn:
            for message in item_warnings:
                print(f"WARN  {relative}: {message}")
                warnings += 1
    print(f"lint: {errors} errors in {files} files, {warnings} warnings")
    return 1 if errors else 0


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Canonical knowledge/1 vault validator"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    lint_parser = commands.add_parser(
        "lint", help="read-only semantic and ownership validation"
    )
    lint_parser.add_argument("vault")
    lint_parser.add_argument("--warn", action="store_true")
    lint_parser.add_argument(
        "paths", nargs="*", help="vault-relative notes to check (default: every note)"
    )
    # paths may follow --warn; argparse cannot resume a variadic positional after an option inside a subcommand
    args, extra = parser.parse_known_args(argv)
    if any(item.startswith("-") for item in extra):
        parser.error("unrecognized arguments: " + " ".join(extra))
    if args.command == "lint":
        return lint(args.vault, args.warn, (args.paths + extra) or None)
    return 2


if __name__ == "__main__":
    sys.exit(_main())
