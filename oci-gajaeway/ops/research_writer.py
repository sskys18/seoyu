#!/usr/bin/env python3
"""Persist Telegram-backed research notes through the guarded knowledge API."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date as Date
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Iterator, Mapping

WORKSPACE = Path(__file__).resolve().parents[1]
KNOWLEDGE = Path("/workspace/opt/knowledge/bin/knowledge")
PENDING = Path("/workspace/.gjc/knowledge/receipts/pending")
SYNCED = Path("/workspace/.gjc/knowledge/receipts/synced")
BLOCKED = Path("/workspace/.gjc/knowledge/receipts/blocked")
DOMAINS = frozenset({"crypto", "ai", "development", "learning", "macro", "career", "life"})
ITEM_FIELDS = frozenset({"chat_id", "msg_id", "title", "body", "date", "domain", "topics"})
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_CHAT_ID = re.compile(r"-?[0-9]+\Z")
_LAST_RECEIPTS: dict[str, dict[str, Any]] = {}


class ResearchWriterError(RuntimeError):
    """A fail-closed capture or receipt validation error."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _read_json(path: Path) -> Any:
    _reject_symlink_components(path)
    try:
        with path.open("r", encoding="utf-8") as stream:
            return json.load(stream, object_pairs_hook=_reject_duplicate_keys)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        raise ResearchWriterError("knowledge state file is unreadable") from None


def _reject_symlink_components(path: Path) -> None:
    absolute = Path(os.path.abspath(path))
    cursor = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        cursor /= component
        if cursor.is_symlink():
            raise ResearchWriterError("refusing a symlink in a knowledge path")


def _validate_item(item: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(item, Mapping) or set(item) != ITEM_FIELDS:
        raise ValueError("each item must contain exactly chat_id, msg_id, title, body, date, domain, and topics")
    chat_id = item["chat_id"]
    msg_id = item["msg_id"]
    title = item["title"]
    body = item["body"]
    date_value = item["date"]
    domain = item["domain"]
    topics = item["topics"]
    if not isinstance(chat_id, str) or not _CHAT_ID.fullmatch(chat_id) or str(int(chat_id)) != chat_id:
        raise ValueError("chat_id must be a canonical Telegram integer ID string")
    if isinstance(msg_id, bool) or not isinstance(msg_id, int) or msg_id <= 0:
        raise ValueError("msg_id must be a positive integer")
    if not isinstance(title, str) or not title.strip() or any(char in title for char in "\r\n\0"):
        raise ValueError("title must be nonempty single-line text")
    if not isinstance(body, str) or not body.strip() or "\0" in body:
        raise ValueError("body must be nonempty text without NUL")
    if not isinstance(date_value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date_value):
        raise ValueError("date must use YYYY-MM-DD")
    try:
        Date.fromisoformat(date_value)
    except ValueError:
        raise ValueError("date must be a real calendar date") from None
    if not isinstance(domain, str) or domain not in DOMAINS:
        raise ValueError("domain is not supported")
    if not isinstance(topics, list):
        raise ValueError("topics must be a list of Atlas/Notes paths")
    normalized_topics: list[str] = []
    for topic in topics:
        if (
            not isinstance(topic, str)
            or not topic.startswith("Atlas/Notes/")
            or not topic.endswith(".md")
            or "\\" in topic
            or "\0" in topic
            or any(part in {"", ".", ".."} for part in topic.split("/"))
        ):
            raise ValueError("topics entries must be vault-relative Atlas/Notes/*.md paths")
        normalized_topics.append(topic)
    if len(set(normalized_topics)) != len(normalized_topics):
        raise ValueError("topics entries must be unique")
    return {
        "chat_id": chat_id,
        "msg_id": msg_id,
        "title": title,
        "body": body,
        "date": date_value,
        "domain": domain,
        "topics": sorted(normalized_topics),
        "document_id": f"telegram/{chat_id}/{msg_id}",
    }


@contextmanager
def _writer_lock() -> Iterator[None]:
    stage_dir = WORKSPACE / "evidence" / "research-writer"
    _reject_symlink_components(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = stage_dir / "writer.lock"
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except OSError:
        raise ResearchWriterError("could not acquire the research writer lock") from None
    with os.fdopen(descriptor, "a+b") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        except OSError:
            raise ResearchWriterError("could not acquire the research writer lock") from None
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _knowledge(arguments: list[str]) -> str:
    try:
        result = subprocess.run(
            [os.fspath(KNOWLEDGE), *arguments],
            cwd=WORKSPACE,
            check=False,
            capture_output=True,
            text=True,
            timeout=2700,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ResearchWriterError(f"knowledge {arguments[0]} command did not complete") from None
    if result.returncode != 0:
        raise ResearchWriterError(f"knowledge {arguments[0]} command failed ({result.returncode})")
    return result.stdout.strip()


def _json_output(arguments: list[str]) -> dict[str, Any]:
    try:
        value = json.loads(_knowledge(arguments), object_pairs_hook=_reject_duplicate_keys)
    except (json.JSONDecodeError, ValueError):
        raise ResearchWriterError(f"knowledge {arguments[0]} returned invalid JSON") from None
    if not isinstance(value, dict):
        raise ResearchWriterError(f"knowledge {arguments[0]} returned an invalid document")
    return value


def _primary_refs(document_ids: list[str]) -> dict[str, dict[str, Any]]:
    result = _json_output([
        "primary", "telegram", "--ids", *document_ids,
        "--source-topic", "general", "--json",
    ])
    if result.get("schema") != "knowledge/1" or result.get("source") != "telegram" or result.get("source_topic") != "general":
        raise ResearchWriterError("Telegram primary result binding mismatch")
    events = result.get("events")
    if not isinstance(events, list):
        raise ResearchWriterError("Telegram primary result is invalid")
    coverage = [event for event in events if isinstance(event, dict) and event.get("kind") == "coverage"]
    if len(coverage) != 1 or coverage[0].get("source") != "telegram" or coverage[0].get("status") != "ok":
        raise ResearchWriterError("Telegram primary coverage is not complete")
    refs: dict[str, dict[str, Any]] = {}
    required_ref_fields = {
        "document_id", "path", "locator", "file_sha256", "section_sha256",
        "parser", "urls", "published_at", "observed_at",
    }
    wanted = set(document_ids)
    for event in events:
        if not isinstance(event, dict) or event.get("kind") != "observation":
            continue
        document_id = event.get("document_id")
        source_ref = event.get("source_ref")
        if document_id not in wanted or not isinstance(source_ref, dict):
            raise ResearchWriterError("Telegram primary observation is invalid")
        if set(source_ref) != required_ref_fields or source_ref.get("document_id") != document_id:
            raise ResearchWriterError("Telegram primary SourceRef is invalid")
        if source_ref.get("path") is not None or source_ref.get("file_sha256") is not None or source_ref.get("locator") != {"kind": "native"}:
            raise ResearchWriterError("Telegram primary SourceRef is not a native reference")
        if not isinstance(source_ref.get("section_sha256"), str) or not _HEX.fullmatch(source_ref["section_sha256"]):
            raise ResearchWriterError("Telegram primary SourceRef hash is invalid")
        if not isinstance(source_ref.get("urls"), list) or any(not isinstance(url, str) for url in source_ref["urls"]):
            raise ResearchWriterError("Telegram primary SourceRef URLs are invalid")
        if not isinstance(source_ref.get("observed_at"), str) or not source_ref["observed_at"]:
            raise ResearchWriterError("Telegram primary SourceRef timestamp is invalid")
        if document_id in refs:
            raise ResearchWriterError("Telegram primary returned duplicate message identities")
        refs[document_id] = source_ref
    if set(refs) != wanted:
        raise ResearchWriterError("Telegram primary did not resolve every requested message")
    return refs


def _inventory() -> dict[str, Any]:
    result = _json_output(["inventory", "--json"])
    if (
        result.get("schema") != "knowledge/1"
        or not isinstance(result.get("release"), str)
        or not result["release"]
        or not isinstance(result.get("root"), str)
        or not Path(result["root"]).is_absolute()
        or "baseline" not in result
        or (result["baseline"] is not None and not re.fullmatch(r"[0-9a-f]{40,64}", str(result["baseline"])))
        or not isinstance(result.get("files"), list)
    ):
        raise ResearchWriterError("knowledge inventory is invalid")
    paths: set[str] = set()
    for entry in result["files"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or entry["path"] in paths:
            raise ResearchWriterError("knowledge inventory file list is invalid")
        paths.add(entry["path"])
    result["_paths"] = paths
    return result


def _run_id(document_ids: list[str]) -> str:
    encoded = json.dumps(sorted(document_ids), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "research-" + hashlib.sha256(encoded).hexdigest()[:32]


def _capture_path(item: dict[str, Any]) -> str:
    day = Date.fromisoformat(item["date"])
    identity_hash = hashlib.sha256(item["document_id"].encode("utf-8")).hexdigest()[:20]
    prefix = 'research' if 'report_id' in item else 'telegram'
    return f"Atlas/Sources/{item['domain']}/{day:%y-%m}/{day:%y%m%d}_{prefix}_{identity_hash}.md"


def _json_yaml(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _capture_text(item: dict[str, Any], source_ref: dict[str, Any] | None) -> str:
    # An authored report cites its web sources, never the private conversation.
    urls = item['links'] if source_ref is None else source_ref["urls"]
    source = urls[0] if urls else item["document_id"]
    tags = sorted({"source/research" if source_ref is None else "source/telegram", "status/raw", f"domain/{item['domain']}"})
    lines = [
        "---",
        "type: capture",
        f"title: {_json_yaml(item['title'])}",
        f"date: {item['date']}",
        "aliases: []",
        f"tags: {_json_yaml(tags)}",
        f"source: {_json_yaml(source)}",
        "origin: research/dm" if source_ref is None else "origin: telegram/확산 그룹",
        "kind: deep",
        "tickers: []",
        f"links: {_json_yaml(urls)}",
        "importance: normal",
        f"topics: {_json_yaml(item['topics'])}",
        f"source_refs: {_json_yaml([] if source_ref is None else [source_ref])}",
        "---",
        f"# {item['title']}",
        "",
        item["body"].rstrip("\n"),
        "",
    ]
    return "\n".join(lines)


def _normalize_source_refs(text: str) -> str:
    lines = text.splitlines(keepends=True)
    indexes = [index for index, line in enumerate(lines) if line.startswith("source_refs: ")]
    if len(indexes) != 1:
        raise ResearchWriterError("capture SourceRef frontmatter is invalid")
    index = indexes[0]
    try:
        refs = json.loads(lines[index][len("source_refs: "):].strip())
    except json.JSONDecodeError:
        raise ResearchWriterError("capture SourceRef frontmatter is invalid") from None
    if not isinstance(refs, list) or any(not isinstance(ref, dict) for ref in refs):
        raise ResearchWriterError("capture SourceRef frontmatter is invalid")
    normalized = []
    for ref in refs:
        copy_ref = dict(ref)
        copy_ref.pop("observed_at", None)
        normalized.append(copy_ref)
    lines[index] = "source_refs: " + _json_yaml(normalized) + "\n"
    return "".join(lines)


def _same_capture(actual: bytes, expected: str) -> bool:
    try:
        actual_text = actual.decode("utf-8")
        return _normalize_source_refs(actual_text) == _normalize_source_refs(expected)
    except (UnicodeError, ResearchWriterError):
        return False


def _stage_manifest(run_id: str, manifest: dict[str, Any]) -> Path:
    directory = WORKSPACE / "evidence" / "research-writer"
    _reject_symlink_components(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"{run_id}.manifest.json"
    _reject_symlink_components(path)
    payload = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    temporary = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{run_id}.", suffix=".tmp", dir=directory)
        temporary = Path(temporary_name)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError:
        try:
            if temporary is not None:
                temporary.unlink()
        except OSError:
            pass
        raise ResearchWriterError("could not stage the capture manifest") from None
    return path


def _manifest_matches(manifest: Any, run_id: str, root: str, captures: list[tuple[dict[str, Any], str, str]]) -> bool:
    if not isinstance(manifest, dict) or manifest.get("writer") != "capture" or manifest.get("run_id") != run_id or manifest.get("root") != root:
        return False
    files = manifest.get("files")
    if not isinstance(files, list) or len(files) != len(captures):
        return False
    expected = {path: text for _item, path, text in captures}
    by_path = {entry.get("path"): entry for entry in files if isinstance(entry, dict)}
    if set(by_path) != set(expected):
        return False
    for path, text in expected.items():
        entry = by_path[path]
        if (
            entry.get("operation") != "create"
            or entry.get("regions") != ["capture:create"]
            or entry.get("before_sha256") is not None
            or entry.get("protected_sha256") is not None
            or not isinstance(entry.get("content"), str)
            or not _same_capture(entry["content"].encode("utf-8"), text)
        ):
            return False
    return True


def _receipt_files(receipt: dict[str, Any], captures: list[tuple[dict[str, Any], str, str]]) -> dict[str, dict[str, Any]]:
    files = receipt.get("files")
    expected_paths = {path for _item, path, _text in captures}
    if not isinstance(files, list):
        raise ResearchWriterError("knowledge receipt files are invalid")
    by_path: dict[str, dict[str, Any]] = {}
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or entry["path"] in by_path:
            raise ResearchWriterError("knowledge receipt files are invalid")
        by_path[entry["path"]] = entry
    if set(by_path) != expected_paths:
        raise ResearchWriterError("knowledge receipt does not match the requested captures")
    return by_path


def _verify_applied_receipt(receipt: dict[str, Any], run_id: str, captures: list[tuple[dict[str, Any], str, str]], vault: Path) -> None:
    if (
        receipt.get("schema") != "knowledge/1"
        or receipt.get("run_id") != run_id
        or receipt.get("write_state") != "applied"
        or not isinstance(receipt.get("release"), str)
        or not isinstance(receipt.get("manifest_sha256"), str)
        or not _HEX.fullmatch(receipt["manifest_sha256"])
    ):
        raise ResearchWriterError("knowledge receipt is not an applied capture")
    entries = _receipt_files(receipt, captures)
    for _item, relative, expected in captures:
        entry = entries[relative]
        digest = entry.get("after_sha256")
        if entry.get("before_sha256") is not None or not isinstance(digest, str) or not _HEX.fullmatch(digest):
            raise ResearchWriterError("knowledge receipt hash is invalid")
        target = vault.joinpath(*relative.split("/"))
        _reject_symlink_components(target)
        try:
            actual = target.read_bytes()
        except OSError:
            raise ResearchWriterError("applied capture file is missing") from None
        if hashlib.sha256(actual).hexdigest() != digest or not _same_capture(actual, expected):
            raise ResearchWriterError("applied capture differs from the requested content")


def _receipt_paths(run_id: str) -> list[tuple[Path, str]]:
    name = f"{run_id}.json"
    found: list[tuple[Path, str]] = []
    for directory, state in ((PENDING, "pending"), (SYNCED, "synced"), (BLOCKED, "blocked")):
        path = directory / name
        _reject_symlink_components(path)
        if path.exists():
            if not path.is_file():
                raise ResearchWriterError("knowledge receipt is not a regular file")
            found.append((path, state))
    if len(found) > 1:
        raise ResearchWriterError("duplicate official receipts exist for this capture batch")
    return found


def _successful_sibling(receipt_path: Path, base: dict[str, Any]) -> tuple[Path, dict[str, Any]] | None:
    siblings = sorted(receipt_path.parent.glob(receipt_path.name + ".sync-*.json"))
    successes: list[tuple[Path, dict[str, Any]]] = []
    for sibling in siblings:
        _reject_symlink_components(sibling)
        if not sibling.is_file():
            raise ResearchWriterError("sync sibling receipt is not a regular file")
        value = _read_json(sibling)
        if not isinstance(value, dict):
            raise ResearchWriterError("sync sibling receipt is invalid")
        base_body = dict(base)
        base_body.pop("sync", None)
        sibling_body = dict(value)
        sibling_sync = sibling_body.pop("sync", None)
        if sibling_body != base_body or not isinstance(sibling_sync, dict):
            raise ResearchWriterError("sync sibling receipt does not match its applied receipt")
        if sibling_sync.get("state") == "succeeded":
            successes.append((sibling, value))
    if len(successes) > 1:
        raise ResearchWriterError("multiple successful sync receipts exist for one capture")
    return successes[0] if successes else None


def _verify_sync_receipt(path: Path, receipt: dict[str, Any], base: dict[str, Any], run_id: str, captures: list[tuple[dict[str, Any], str, str]], vault: Path) -> None:
    if path.parent not in {PENDING, SYNCED} or path.is_symlink():
        raise ResearchWriterError("sync receipt is outside the official receipt directories")
    base_body = dict(base)
    base_body.pop("sync", None)
    receipt_body = dict(receipt)
    sync = receipt_body.pop("sync", None)
    if receipt_body != base_body or not isinstance(sync, dict):
        raise ResearchWriterError("sync receipt does not match the applied receipt")
    if (
        receipt.get("run_id") != run_id
        or receipt.get("write_state") != "applied"
        or sync.get("state") != "succeeded"
        or not isinstance(sync.get("reference"), str)
        or not re.fullmatch(r"[0-9a-f]{40}", sync["reference"])
    ):
        raise ResearchWriterError("capture sync is not confirmed")
    _verify_applied_receipt(receipt, run_id, captures, vault)


def _sync(base_path: Path, base: dict[str, Any], run_id: str, captures: list[tuple[dict[str, Any], str, str]], vault: Path, date_label: str) -> list[str]:
    output = _knowledge([
        "sync", "--receipt", os.fspath(base_path), "--message", f"Research: capture {date_label}",
    ])
    returned = Path(output)
    _reject_symlink_components(returned)
    if returned.parent != PENDING:
        raise ResearchWriterError("knowledge sync returned a receipt outside the pending directory")
    receipt = _read_json(returned)
    if not isinstance(receipt, dict):
        raise ResearchWriterError("knowledge sync returned an invalid receipt")
    _verify_sync_receipt(returned, receipt, base, run_id, captures, vault)
    _remember_receipt(captures, receipt)
    return [relative for _item, relative, _text in captures]


def _remember_receipt(captures: list[tuple[dict[str, Any], str, str]], receipt: dict[str, Any]) -> None:
    for _item, relative, _text in captures:
        _LAST_RECEIPTS[relative] = copy.deepcopy(receipt)


def _ordered_paths(captures: list[tuple[dict[str, Any], str, str]], order: dict[str, int]) -> list[str]:
    return [
        relative
        for _item, relative, _text in sorted(
            captures, key=lambda capture: order[capture[0]["document_id"]]
        )
    ]


def _remember_successful_sibling(
    sibling: tuple[Path, dict[str, Any]],
    base: dict[str, Any],
    run_id: str,
    captures: list[tuple[dict[str, Any], str, str]],
    vault: Path,
) -> None:
    _verify_sync_receipt(sibling[0], sibling[1], base, run_id, captures, vault)
    _remember_receipt(captures, sibling[1])


def _journal_manifest(journal_path: Path, run_id: str, root: str, captures: list[tuple[dict[str, Any], str, str]]) -> dict[str, Any]:
    journal = _read_json(journal_path)
    if not isinstance(journal, dict) or journal.get("run_id") != run_id or journal.get("writer") != "capture" or journal.get("root") != root:
        raise ResearchWriterError("capture recovery journal binding mismatch")
    manifest = journal.get("manifest")
    if not _manifest_matches(manifest, run_id, root, captures):
        raise ResearchWriterError("capture recovery journal differs from the requested content")
    return manifest


def _recover(journal_path: Path, receipt_path: Path, run_id: str, root: str, captures: list[tuple[dict[str, Any], str, str]]) -> dict[str, Any]:
    _journal_manifest(journal_path, run_id, root, captures)
    output = _json_output(["recover", "--journal", os.fspath(journal_path), "--action", "resume"])
    if output.get("write_state") != "applied":
        raise ResearchWriterError("capture recovery did not reach applied state")
    receipt = _read_json(receipt_path)
    if not isinstance(receipt, dict):
        raise ResearchWriterError("capture recovery did not produce an official receipt")
    return receipt


def save_many(items: list[dict[str, Any]]) -> list[str]:
    """Save one batch using one primary snapshot, manifest, apply receipt, and sync."""
    if not isinstance(items, list):
        raise ValueError("items must be a list")
    if not items:
        return []
    normalized = [_validate_item(item) for item in items]
    return _save_batch(normalized, native=True)


def save_reports(items):
    normalized = []
    for item in items:
        report_id = item['report_id']
        if not _HEX.fullmatch(report_id):
            raise ValueError('invalid report identity')
        normalized.append(dict(item, document_id='research/dm/'+report_id))
    return _save_batch(normalized, native=False)


def _save_batch(normalized, *, native):
    document_ids = [item["document_id"] for item in normalized]
    if len(set(document_ids)) != len(document_ids):
        raise ValueError("a batch cannot contain the same Telegram message twice")
    run_id = _run_id(document_ids)
    output_order = {item["document_id"]: index for index, item in enumerate(normalized)}

    with _writer_lock():
        refs = _primary_refs(sorted(document_ids)) if native else {}
        inventory = _inventory()
        vault = Path(inventory["root"])
        captures_by_id = {
            item["document_id"]: (item, _capture_path(item), _capture_text(item, refs[item["document_id"]] if native else None))
            for item in normalized
        }
        captures = sorted(captures_by_id.values(), key=lambda capture: capture[1])
        known_paths = inventory["_paths"]
        if any(topic not in known_paths for item in normalized for topic in item["topics"]):
            raise ResearchWriterError("a requested Atlas/Notes topic is absent from the current vault")

        manifest_path = WORKSPACE / "evidence" / "research-writer" / f"{run_id}.manifest.json"
        journal_path = vault / ".gjc" / "evidence" / "knowledge" / "capture" / f"{run_id}.journal.json"
        receipt_path = PENDING / f"{run_id}.json"
        receipts = _receipt_paths(run_id)
        if receipts:
            official_path, location = receipts[0]
            if location == "blocked":
                raise ResearchWriterError("capture batch is parked in blocked receipts")
            base = _read_json(official_path)
            if not isinstance(base, dict):
                raise ResearchWriterError("official capture receipt is invalid")
            if location == "synced":
                sibling = _successful_sibling(official_path, base)
                if sibling is None:
                    raise ResearchWriterError("synced receipt has no successful sync sibling")
                _remember_successful_sibling(sibling, base, run_id, captures, vault)
                return _ordered_paths(captures, output_order)
            if base.get("write_state") == "applied":
                _verify_applied_receipt(base, run_id, captures, vault)
                sibling = _successful_sibling(official_path, base)
                if sibling is not None:
                    _remember_successful_sibling(sibling, base, run_id, captures, vault)
                    return _ordered_paths(captures, output_order)
                if official_path.parent != PENDING:
                    raise ResearchWriterError("unsynced receipt is outside the pending directory")
                _sync(official_path, base, run_id, captures, vault, normalized[0]["date"].replace("-", "")[2:])
                return _ordered_paths(captures, output_order)
            if not journal_path.is_file() or journal_path.is_symlink():
                raise ResearchWriterError("non-applied receipt has no recoverable journal")
            base = _recover(journal_path, receipt_path, run_id, inventory["root"], captures)
        elif journal_path.exists():
            if journal_path.is_symlink() or not journal_path.is_file():
                raise ResearchWriterError("capture recovery journal is not a regular file")
            base = _recover(journal_path, receipt_path, run_id, inventory["root"], captures)
        else:
            occupied = [path for _item, path, _text in captures if path in known_paths]
            if occupied:
                raise ResearchWriterError("capture target exists without a matching official receipt")
            manifest = {
                "schema": inventory["schema"],
                "release": inventory["release"],
                "run_id": run_id,
                "root": inventory["root"],
                "baseline": inventory["baseline"],
                "writer": "capture",
                "files": [
                    {
                        "path": path,
                        "operation": "create",
                        "regions": ["capture:create"],
                        "before_sha256": None,
                        "after_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                        "protected_sha256": None,
                        "content": text,
                    }
                    for _item, path, text in captures
                ],
                "moves": [],
                "conflicts": [],
            }
            _stage_manifest(run_id, manifest)
            applied = _json_output([
                "apply", "--writer", "capture", "--manifest", os.fspath(manifest_path),
                "--journal", os.fspath(journal_path), "--receipt", os.fspath(receipt_path),
            ])
            if applied.get("write_state") != "applied":
                raise ResearchWriterError("knowledge apply did not reach applied state")
            base = _read_json(receipt_path)
            if not isinstance(base, dict):
                raise ResearchWriterError("knowledge apply did not produce an official receipt")

        _verify_applied_receipt(base, run_id, captures, vault)
        if receipt_path.parent != PENDING:
            raise ResearchWriterError("applied receipt is outside the official pending directory")
        label = normalized[0]["date"].replace("-", "")[2:]
        _sync(receipt_path, base, run_id, captures, vault, label)
        return _ordered_paths(captures, output_order)


def save(chat_id: str, msg_id: int, title: str, body: str, date: str, domain: str, topics: list[str]) -> str:
    """Save one research note and return its vault-relative path."""
    return save_many([{
        "chat_id": chat_id,
        "msg_id": msg_id,
        "title": title,
        "body": body,
        "date": date,
        "domain": domain,
        "topics": topics,
    }])[0]


def receipt_for(path: str) -> dict[str, Any]:
    """Return the succeeded knowledge receipt that proves this capture was pushed."""
    if (
        not isinstance(path, str)
        or not path.startswith("Atlas/Sources/")
        or path.startswith("/")
        or "\\" in path
        or "\0" in path
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        raise ValueError("path must be a vault-relative Atlas/Sources path")
    cached = _LAST_RECEIPTS.get(path)
    if cached is not None:
        return copy.deepcopy(cached)

    matches: list[dict[str, Any]] = []
    for directory in (PENDING, SYNCED):
        _reject_symlink_components(directory)
        if not directory.is_dir():
            continue
        for candidate in directory.glob("*.json"):
            _reject_symlink_components(candidate)
            if not candidate.is_file():
                continue
            try:
                receipt = _read_json(candidate)
            except ResearchWriterError:
                continue
            if not isinstance(receipt, dict) or receipt.get("write_state") != "applied":
                continue
            run_id = receipt.get("run_id")
            if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id):
                continue
            sync = receipt.get("sync")
            if not isinstance(sync, dict) or sync.get("state") != "succeeded":
                continue
            reference = sync.get("reference")
            if not isinstance(reference, str) or not re.fullmatch(r"[0-9a-f]{40}", reference) or reference == "0" * 40:
                continue
            files = receipt.get("files")
            if not isinstance(files, list):
                continue
            matching = [entry for entry in files if isinstance(entry, dict) and entry.get("path") == path]
            if len(matching) != 1:
                continue
            base_path = directory / f"{run_id}.json"
            if candidate != base_path:
                try:
                    base = _read_json(base_path)
                except ResearchWriterError:
                    continue
                if not isinstance(base, dict):
                    continue
                base_body = dict(base)
                base_body.pop("sync", None)
                candidate_body = dict(receipt)
                candidate_body.pop("sync", None)
                if base.get("write_state") != "applied" or candidate_body != base_body:
                    continue
            digest = matching[0].get("after_sha256")
            if not isinstance(digest, str) or not _HEX.fullmatch(digest) or digest == "0" * 64:
                continue
            matches.append(receipt)
    if len(matches) != 1:
        raise ResearchWriterError("no unique succeeded receipt proves this capture")
    return copy.deepcopy(matches[0])
