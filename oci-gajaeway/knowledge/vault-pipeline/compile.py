#!/usr/bin/env python3
"""Prepare and apply guarded MOC-first topic summaries."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import uuid
from typing import Any


_PREPARED_FIELDS = {"schema", "release", "manifest_sha256", "targets"}
_TARGET_FIELDS = {
    "path",
    "before_sha256",
    "owned_hash",
    "source_refs",
    "input_digest",
    "context_chunks",
    "omitted_refs",
}
_ANSWER_FIELDS = {"schema", "prepared_sha256", "targets"}
_ANSWER_TARGET_FIELDS = {"path", "current_markdown", "citations"}
_COMPILER_FIELDS = ("date_compiled", "compiled_from", "summary_hash", "input_digest")
_SEMANTIC_FIELDS = (
    "type",
    "title",
    "date",
    "aliases",
    "tags",
    "mocs",
    "projects",
    "topics",
    "kind",
    "source",
    "origin",
)
_CITATION_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}\Z")
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")   # the run ids sync accepts (knowledge.py)


class CompileError(Exception):
    """A compiler contract or input validation failure."""


def _json_value(value: Any) -> Any:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_value(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(child) for child in value]
    return value


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        _json_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def prepared_sha256(prepared: dict[str, Any]) -> str:
    return _digest(prepared)


def _identity(ref: dict[str, Any]) -> tuple[str, str, str]:
    return (
        ref["document_id"],
        json.dumps(ref["locator"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        ref["section_sha256"],
    )


def _locator_key(locator: dict[str, Any]) -> str:
    return json.dumps(
        locator, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _normalized_observation(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _normalized_observation(child)
            for key, child in value.items()
            if key != "observed_at"
        }
    if isinstance(value, list):
        return [_normalized_observation(child) for child in value]
    return value


def _read_note(root: str | os.PathLike[str], path: str, core: Any) -> tuple[str, bytes]:
    absolute = core._safe_path(root, path)
    raw = Path(absolute).read_bytes()
    try:
        return raw.decode("utf-8"), raw
    except UnicodeDecodeError as exc:
        raise CompileError(f"{path}: note is not UTF-8") from exc


def _metadata_projection(metadata: dict[str, Any]) -> dict[str, Any]:
    return _json_value(
        {key: metadata[key] for key in _SEMANTIC_FIELDS if key in metadata}
    )


def _core_metadata_projection(
    path: str,
    metadata: dict[str, Any],
    core: Any,
    targets: dict[str, dict[str, list[str]]],
    omitted_refs: list[dict[str, Any]],
) -> dict[str, Any]:
    try:
        projected = core.project_metadata(path, metadata, targets)
    except Exception as exc:
        omitted_refs.append(
            {"path": path, "reason": f"metadata-projection-failed:{type(exc).__name__}"}
        )
        return {}
    if not isinstance(projected, dict):
        omitted_refs.append({"path": path, "reason": "metadata-projection-invalid"})
        return {}
    return _json_value(projected)


def _source_metadata_projection(
    path: str,
    metadata: dict[str, Any],
    core: Any,
    omitted_refs: list[dict[str, Any]],
    targets: dict[str, dict[str, list[str]]],
) -> dict[str, Any]:
    projection = _metadata_projection(metadata)
    if metadata.get("type") == "capture":
        try:
            lineage = core.capture_source_refs(metadata)
            projection["lineage_digest"] = core.input_digest(lineage)
        except Exception as exc:
            omitted_refs.append(
                {"path": path, "reason": f"capture-lineage-invalid:{type(exc).__name__}"}
            )
    return _core_metadata_projection(path, projection, core, targets, omitted_refs)


def _note_index(root: str | os.PathLike[str], core: Any) -> dict[str, dict[str, Any]]:
    inventory = core.inventory(root)
    notes: dict[str, dict[str, Any]] = {}
    for entry in inventory["files"]:
        path = entry["path"]
        if (
            entry.get("media") != "md"
            or not entry.get("eligibility")
            or not isinstance(path, str)
        ):
            continue
        try:
            text, raw = _read_note(root, path, core)
            metadata, _body = core.parse_note(text)
        except Exception:
            continue
        if not isinstance(metadata, dict):
            continue
        actual_hash = core.hash_bytes(raw)
        if actual_hash != entry.get("sha256"):
            continue
        if not core.markdown_admission(path, text)[0]:
            continue   # refused whole by the shared Core admission: never a target, input or context
        notes[path] = {
            "text": text,
            "metadata": metadata,
            "sha256": actual_hash,
        }
    return notes


def _projection_context(
    notes: dict[str, dict[str, Any]], core: Any, history_context: Any = None
) -> tuple[
    dict[str, dict[str, list[str]]],
    dict[str, dict[str, dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
]:
    targets: dict[str, dict[str, list[str]]] = {}
    for path, note in notes.items():
        metadata = note["metadata"]
        names: list[str] = []
        title = metadata.get("title")
        if isinstance(title, str) and title:
            names.append(title)
        aliases = metadata.get("aliases", [])
        if aliases is None:
            aliases = []
        if not isinstance(aliases, list) or any(
            not isinstance(alias, str) for alias in aliases
        ):
            raise CompileError("document aliases are invalid")
        names.extend(alias for alias in aliases if alias)
        try:
            sections = core.sections(path, note["text"])
        except Exception as exc:
            raise CompileError(
                f"Core sections failed: {type(exc).__name__}"
            ) from None
        anchors = {
            heading
            for section in sections
            for heading in section["locator"].get("headings", [])
            if isinstance(heading, str) and heading
        }
        targets[path] = {
            "names": list(dict.fromkeys(names)),
            "visible_anchors": sorted(anchors),
        }

    # The notes are fixed for this whole fixed-point loop, so each history binding is verified once per call.
    if isinstance(history_context, dict):
        history_context = {**history_context, "verdicts": {}}
    anchor_budget = sum(
        len(target["visible_anchors"]) for target in targets.values()
    )
    max_passes = anchor_budget + len(targets) + 1
    projected_sections: dict[str, dict[str, dict[str, Any]]] = {}
    projected_omissions: dict[str, list[dict[str, Any]]] = {}
    for _pass in range(max_passes):
        current_targets = {
            path: {
                "names": list(target["names"]),
                "visible_anchors": list(target["visible_anchors"]),
            }
            for path, target in targets.items()
        }
        next_sections: dict[str, dict[str, dict[str, Any]]] = {}
        next_anchors: dict[str, list[str]] = {}
        for path, note in notes.items():
            try:
                projection = (core.project_document(path, note["text"], current_targets, history_context=history_context)
                              if history_context is not None else core.project_document(path, note["text"], current_targets))
            except Exception as exc:
                raise CompileError(
                    f"Core document projection failed: {type(exc).__name__}"
                ) from None
            if (
                not isinstance(projection, dict)
                or set(projection) != {"sections", "links", "assets", "omitted"}
                or any(
                    not isinstance(projection[key], list)
                    for key in ("sections", "links", "assets", "omitted")
                )
            ):
                raise CompileError("Core document projection is invalid")
            if any(
                isinstance(item, dict)
                and item.get("reason") == "sensitive-content"
                for item in projection["omitted"]
            ):
                raise CompileError("Core document projection refused admitted note")
            rows: dict[str, dict[str, Any]] = {}
            anchors: set[str] = set()
            for row in projection["sections"]:
                if (
                    not isinstance(row, dict)
                    or not isinstance(row.get("locator"), dict)
                    or not isinstance(row.get("text"), str)
                    or not isinstance(row.get("projection_status"), str)
                    or row["projection_status"] not in {"complete", "partial", "failed"}
                ):
                    raise CompileError("Core projected section is invalid")
                key = _locator_key(row["locator"])
                if key in rows:
                    raise CompileError("Core projected section identity is duplicated")
                rows[key] = row
                if row["projection_status"] == "failed" or not row["text"].strip():
                    continue
                headings = row["locator"].get("headings", [])
                if not isinstance(headings, list) or any(
                    not isinstance(heading, str) for heading in headings
                ):
                    raise CompileError("Core projected heading identity is invalid")
                anchors.update(heading for heading in headings if heading)
            next_sections[path] = rows
            next_anchors[path] = sorted(anchors)
            projected_omissions[path] = projection["omitted"]

        changed = False
        for path, anchors in next_anchors.items():
            if anchors != targets[path]["visible_anchors"]:
                targets[path]["visible_anchors"] = anchors
                changed = True
        projected_sections = next_sections
        if not changed:
            return targets, projected_sections, projected_omissions
    raise CompileError("Core projection targets are unstable")


def _source_excluded_section(
    text: str, section: dict[str, Any], omissions: list[dict[str, Any]]
) -> bool:
    start_byte = section.get("start_byte")
    end_byte = section.get("end_byte")
    encoded = text.encode("utf-8")
    if (
        not isinstance(start_byte, int)
        or isinstance(start_byte, bool)
        or not isinstance(end_byte, int)
        or isinstance(end_byte, bool)
        or start_byte < 0
        or end_byte < start_byte
        or end_byte > len(encoded)
    ):
        return False
    line_start = encoded[:start_byte].count(b"\n") + 1
    line_end = encoded[:max(start_byte, end_byte - 1)].count(b"\n") + 1
    return any(
        isinstance(item, dict)
        and item.get("reason") == "source-excluded"
        and isinstance(item.get("line_start"), int)
        and not isinstance(item.get("line_start"), bool)
        and isinstance(item.get("line_end"), int)
        and not isinstance(item.get("line_end"), bool)
        and item["line_start"] <= line_end
        and line_start <= item["line_end"]
        for item in omissions
    )


def _owned_hash(metadata: dict[str, Any], blocks: dict[str, Any]) -> str:
    return _digest(
        {
            "metadata": {key: metadata.get(key) for key in _COMPILER_FIELDS},
            "history_bindings": metadata.get("history_bindings", {}),
            "current": blocks["current"]["content"],
            "history": blocks["history"]["content"],
        }
    )


def _add_refs_for_note(
    root: str | os.PathLike[str],
    path: str,
    note: dict[str, Any],
    core: Any,
    omitted_refs: list[dict[str, Any]],
    projected_sections: dict[str, dict[str, Any]],
) -> list[tuple[dict[str, Any], str]]:
    refs: list[tuple[dict[str, Any], str]] = []
    text = note["text"]
    expected_file_hash = note["sha256"]
    try:
        sections = core.sections(path, text)
    except Exception as exc:
        omitted_refs.append({"path": path, "reason": f"sections-unavailable:{type(exc).__name__}"})
        return refs

    for section in sections:
        if section.get("role") not in {"authored", "source"}:
            continue
        locator = section.get("locator")
        projected = projected_sections.get(_locator_key(locator))
        if (
            projected is None
            or projected.get("section_sha256") != section.get("section_sha256")
        ):
            omitted_refs.append(
                {"path": path, "locator": locator, "reason": "projected-section-unavailable"}
            )
            continue
        if projected.get("projection_status") == "failed":
            omitted_refs.append(
                {"path": path, "locator": locator, "reason": "projection-failed"}
            )
            continue
        try:
            ref = core.make_source_ref(root, path, locator)
            resolved = core.resolve_source_ref(root, ref)
        except Exception as exc:
            omitted_refs.append(
                {
                    "path": path,
                    "locator": locator,
                    "reason": f"source-ref-unavailable:{type(exc).__name__}",
                }
            )
            continue
        if (
            not core._valid_source_ref(ref)
            or ref.get("file_sha256") != expected_file_hash
            or resolved.get("resolution") != "resolved"
            or resolved.get("section_sha256") != ref.get("section_sha256")
            or not isinstance(resolved.get("text"), str)
            or ref.get("section_sha256") != projected.get("section_sha256")
        ):
            omitted_refs.append(
                {
                    "path": path,
                    "locator": locator,
                    "reason": "source-changed-or-unavailable-during-prepare",
                }
            )
            continue
        refs.append((ref, projected["text"]))

    try:
        _text_after, raw_after = _read_note(root, path, core)
    except Exception:
        raw_after = b""
    if core.hash_bytes(raw_after) != expected_file_hash:
        omitted_refs.append(
            {"path": path, "reason": "source-changed-during-prepare"}
        )
        return []
    return refs


def _target_snapshot(
    root: str | os.PathLike[str],
    path: str,
    notes: dict[str, dict[str, Any]],
    core: Any,
    projection_targets: dict[str, dict[str, list[str]]],
    projected_by_path: dict[str, dict[str, dict[str, Any]]],
    projected_omissions: dict[str, list[dict[str, Any]]],
    semantic_contexts: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], str]:
    note = notes[path]
    metadata = note["metadata"]
    omitted_refs: list[dict[str, Any]] = []
    context_chunks: list[dict[str, Any]] = []
    refs_by_identity: dict[tuple[str, str, str], tuple[dict[str, Any], str]] = {}
    source_metadata: dict[str, dict[str, Any]] = {}
    authored_context: list[dict[str, Any]] = []

    try:
        if metadata.get("type") != "topic":
            raise CompileError("target semantic type is not topic")
        if any(key not in metadata for key in _COMPILER_FIELDS):
            raise CompileError("topic compiler metadata is incomplete")
        blocks = core.managed_blocks(note["text"])
        if "current" not in blocks or "history" not in blocks:
            raise CompileError("topic current/history markers are required")
        core._validate_topic_history(note["text"], metadata, blocks)
        current_section = projected_by_path.get(path, {}).get(
            _locator_key({"kind": "managed", "name": "current"})
        )
        if current_section is None:
            original_current = next(
                (
                    section
                    for section in core.sections(path, note["text"])
                    if section.get("locator")
                    == {"kind": "managed", "name": "current"}
                ),
                None,
            )
            if original_current is None or not _source_excluded_section(
                note["text"],
                original_current,
                projected_omissions.get(path, []),
            ):
                raise CompileError("topic current projection is unavailable")
            previous_current = ""
        elif current_section.get("projection_status") == "failed":
            raise CompileError("topic current projection failed")
        else:
            previous_current = current_section["text"]
        before_hash = note["sha256"]
        owned_hash = _owned_hash(metadata, blocks)
    except Exception as exc:
        blocked_context = {
            "path": path,
            "reason": f"topic-blocked:{type(exc).__name__}:{exc}",
        }
        target = {
            "path": path,
            "before_sha256": note["sha256"],
            "owned_hash": _digest(blocked_context),
            "source_refs": [],
            "input_digest": core.input_digest([]),
            "context_chunks": [],
            "omitted_refs": [blocked_context],
        }
        return target, "blocked"

    related_paths = []
    for source_path, source_note in notes.items():
        if source_path == path:
            continue
        source_topics = source_note["metadata"].get("topics")
        if isinstance(source_topics, list) and path in source_topics:
            related_paths.append(source_path)

    note_paths = [path] + sorted(related_paths)
    for source_path in note_paths:
        source_note = notes[source_path]
        source_metadata[source_path] = _source_metadata_projection(
            source_path,
            source_note["metadata"],
            core,
            omitted_refs,
            projection_targets,
        )
        entries = _add_refs_for_note(
            root,
            source_path,
            source_note,
            core,
            omitted_refs,
            projected_by_path.get(source_path, {}),
        )
        for ref, text in entries:
            key = _identity(ref)
            existing = refs_by_identity.get(key)
            if existing is not None and existing[0] != ref:
                omitted_refs.append(
                    {"path": source_path, "locator": ref["locator"], "reason": "conflicting-source-observations"}
                )
                refs_by_identity.pop(key, None)
                continue
            refs_by_identity[key] = (ref, text)
            if source_path == path:
                authored_context.append(
                    {
                        "locator": ref["locator"],
                        "section_sha256": ref["section_sha256"],
                    }
                )
    ordered = [refs_by_identity[key] for key in sorted(refs_by_identity)]
    source_refs = [ref for ref, _text in ordered]
    if not source_refs:
        omitted_refs.append({"path": path, "reason": "no-eligible-source-sections"})

    topic_metadata = _core_metadata_projection(
        path,
        _metadata_projection(metadata),
        core,
        projection_targets,
        omitted_refs,
    )
    semantic_context = {
        "topic_path": path,
        "topic_metadata": topic_metadata,
        "source_metadata": [
            {"path": source_path, "metadata": source_metadata[source_path]}
            for source_path in sorted(source_metadata)
        ],
        "authored_context": sorted(
            authored_context,
            key=lambda row: (
                json.dumps(row["locator"], ensure_ascii=False, sort_keys=True),
                row["section_sha256"],
            ),
        ),
    }
    if semantic_contexts is not None:
        semantic_contexts[path] = semantic_context
    input_digest = core.input_digest(source_refs, semantic_context)
    context_chunks.append(
        {"kind": "topic-context", "metadata": topic_metadata}
    )
    context_chunks.append({"kind": "previous-current", "text": previous_current})
    for index, (ref, text) in enumerate(ordered, start=1):
        source_path = ref["path"]
        context_chunks.append(
            {
                "id": f"C{index:04d}",
                "kind": "authored-context" if source_path == path else "source",
                "ref": ref,
                "metadata": source_metadata.get(source_path, {}),
                "text": text,
            }
        )

    try:
        _final_text, final_bytes = _read_note(root, path, core)
    except Exception:
        final_bytes = b""
    if core.hash_bytes(final_bytes) != note["sha256"]:
        omitted_refs.append({"path": path, "reason": "target-changed-during-prepare"})

    target = {
        "path": path,
        "before_sha256": before_hash,
        "owned_hash": owned_hash,
        "source_refs": source_refs,
        "input_digest": input_digest,
        "context_chunks": context_chunks,
        "omitted_refs": omitted_refs,
    }
    return target, _freshness_from_snapshot(metadata, blocks, target, semantic_context, core)


def _freshness_from_snapshot(
    metadata: dict[str, Any],
    blocks: dict[str, Any],
    target: dict[str, Any],
    semantic_context: dict[str, Any],
    core: Any,
) -> str:
    if target["omitted_refs"]:
        return "blocked"
    refs = metadata.get("compiled_from")
    current = blocks["current"]["content"]
    history = blocks["history"]["content"]
    sentinel_like = (
        metadata.get("date_compiled") is None
        and refs == []
        and not current.strip()
        and not history.strip()
    )
    if sentinel_like:
        if (
            current != ""
            or history != ""
            or metadata.get("summary_hash") != core.hash_bytes(b"")
            or metadata.get("input_digest") != core.input_digest([])
        ):
            return "blocked"
        return "uncompiled"
    try:
        if not isinstance(refs, list) or any(
            not core._valid_source_ref(ref) for ref in refs
        ):
            return "blocked"
        recorded = metadata.get("input_digest")
        if not isinstance(recorded, str) or not re.fullmatch(r"[0-9a-f]{64}", recorded):
            return "blocked"
        if (
            recorded == target["input_digest"]
            and core.input_digest(refs, semantic_context) == recorded
        ):
            return "current-inputs"
    except Exception:
        return "blocked"
    return "stale"


def _build(root: str | os.PathLike[str], core: Any, semantic_contexts: dict[str, dict[str, Any]] | None = None, history_context: Any = None) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    notes = _note_index(root, core)
    projection_targets, projected_by_path, projected_omissions = _projection_context(
        notes, core, history_context
    )
    targets: dict[str, dict[str, Any]] = {}
    states: dict[str, str] = {}
    for path, note in sorted(notes.items()):
        if note["metadata"].get("type") != "topic":
            continue
        target, state = _target_snapshot(
            root,
            path,
            notes,
            core,
            projection_targets,
            projected_by_path,
            projected_omissions,
            semantic_contexts,
        )
        targets[path] = target
        states[path] = state
    return targets, states


def _check_lease(root: str | os.PathLike[str], lease: Any, core: Any, writers: set[str]) -> None:
    writer = getattr(lease, "writer", None)
    if writer not in writers:
        raise CompileError(f"writer lease must be one of {sorted(writers)}")
    core.require_lease(lease, root, writer)


def prepare(
    root: str | os.PathLike[str], lease: Any, core: Any, history_context: Any = None
) -> dict[str, Any]:
    """Build the exact bounded answer contract from Core-owned eligible notes."""
    _check_lease(root, lease, core, {"capture", "compiler"})
    targets, _states = _build(root, core, history_context=history_context)
    return {
        "schema": core.SCHEMA,
        "release": lease.release,
        "manifest_sha256": lease.manifest_sha256,
        "targets": [targets[path] for path in sorted(targets)],
    }


def freshness(root: str | os.PathLike[str], path: str, core: Any) -> str:
    """Return uncompiled, current-inputs, stale, or blocked for one topic."""
    try:
        _targets, states = _build(root, core)
    except Exception:
        return "blocked"
    return states.get(path, "blocked")


def _blocked_receipt(
    core: Any, lease: Any, run_id: str, reason: str, path: str | None = None
) -> dict[str, Any]:
    conflict: dict[str, Any] = {"reason": reason}
    if path is not None:
        conflict["path"] = path
    return {
        "schema": core.SCHEMA,
        "release": getattr(lease, "release", None),
        "epoch": getattr(lease, "epoch", None),
        "run_id": run_id,
        "manifest_sha256": None,
        "write_state": "blocked",
        "files": [],
        "conflicts": [conflict],
        "sync": {"state": "not-attempted", "reference": None},
        "delivery": {"state": "not-attempted", "reference": None},
    }


def _answer_objects(
    prepared: dict[str, Any], answers: dict[str, Any], core: Any
) -> dict[str, dict[str, Any]]:
    if not isinstance(prepared, dict) or set(prepared) != _PREPARED_FIELDS:
        raise CompileError("prepared object has an invalid shape")
    if not isinstance(answers, dict) or set(answers) != _ANSWER_FIELDS:
        raise CompileError("answers object has an invalid shape")
    if answers.get("schema") != prepared.get("schema") or prepared.get("schema") != core.SCHEMA:
        raise CompileError("answers schema does not match the prepared contract")
    if answers.get("prepared_sha256") != prepared_sha256(prepared):
        raise CompileError("prepared_sha256 mismatch")
    prepared_targets = prepared.get("targets")
    answer_targets = answers.get("targets")
    if not isinstance(prepared_targets, list) or not isinstance(answer_targets, list):
        raise CompileError("prepared and answer targets must be lists")
    expected: dict[str, dict[str, Any]] = {}
    for target in prepared_targets:
        if not isinstance(target, dict) or set(target) != _TARGET_FIELDS:
            raise CompileError("prepared target has an invalid shape")
        path = target.get("path")
        if not isinstance(path, str) or path in expected:
            raise CompileError("prepared target path is invalid or duplicated")
        expected[path] = target
    submitted: dict[str, dict[str, Any]] = {}
    for answer in answer_targets:
        if not isinstance(answer, dict) or set(answer) != _ANSWER_TARGET_FIELDS:
            raise CompileError("answer target has an invalid shape")
        path = answer.get("path")
        if not isinstance(path, str) or path in submitted:
            raise CompileError("answer target path is invalid or duplicated")
        submitted[path] = answer
    if set(submitted) != set(expected):
        raise CompileError("answers must cover the complete prepared batch")
    return submitted


def _validate_citations(
    target: dict[str, Any], answer: dict[str, Any], core: Any
) -> None:
    if target["omitted_refs"]:
        raise CompileError("omitted_refs block this target")
    current = answer.get("current_markdown")
    citations = answer.get("citations")
    if not isinstance(current, str) or not current.strip():
        raise CompileError("current_markdown must be nonempty text")
    if not current.endswith("\n"):
        raise CompileError("current_markdown must end with a newline for exact history")
    if not isinstance(citations, list) or not citations:
        raise CompileError("each summary requires at least one citation")
    citation_refs = {
        f"C{index:04d}": ref
        for index, ref in enumerate(target["source_refs"], start=1)
        if isinstance(ref, dict) and core._valid_source_ref(ref)
    }
    seen_ids: set[str] = set()
    seen_refs: set[bytes] = set()
    for citation in citations:
        if not isinstance(citation, dict) or set(citation) != {"id", "ref"}:
            raise CompileError("citation must contain exactly id and ref")
        citation_id = citation.get("id")
        ref = citation.get("ref")
        if not isinstance(citation_id, str) or not _CITATION_ID.fullmatch(citation_id):
            raise CompileError("citation ID is invalid")
        if citation_id in seen_ids:
            raise CompileError("citation IDs must be unique")
        seen_ids.add(citation_id)
        encoded_ref = _canonical_bytes(ref)
        if (
            citation_id not in citation_refs
            or encoded_ref != _canonical_bytes(citation_refs[citation_id])
            or not core._valid_source_ref(ref)
        ):
            raise CompileError("citation ID does not identify its prepared SourceRef")
        if encoded_ref in seen_refs:
            raise CompileError("citation refs must be unique")
        seen_refs.add(encoded_ref)
        if re.search(
            rf"(?<![A-Za-z0-9_-]){re.escape(citation_id)}(?![A-Za-z0-9_-])",
            current,
        ) is None:
            raise CompileError(f"citation ID {citation_id} is missing from current_markdown")
    rendered_ids = set(re.findall(r"(?<![A-Za-z0-9_-])C[0-9]{4,}(?![A-Za-z0-9_-])", current))
    if rendered_ids != seen_ids:
        raise CompileError("current_markdown contains an undefined citation ID")


def _history_entry(metadata: dict[str, Any], current: str, blocks: dict[str, Any], core: Any) -> str:
    entries = core._revision_entries(blocks["history"]["content"])
    revision_id = f"r{len(entries) + 1:06d}"
    previous = {
        "date_compiled": _json_value(metadata.get("date_compiled")),
        "input_digest": metadata.get("input_digest"),
        "summary_hash": metadata.get("summary_hash"),
        "compiled_from": _json_value(metadata.get("compiled_from", [])),
    }
    encoded = json.dumps(
        previous,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if current and not current.endswith("\n"):
        raise CompileError("previous current block cannot be preserved as a revision")
    return (
        f"<!-- knowledge:revision:{revision_id}:start -->\n"
        f"<!-- knowledge:revision-meta {encoded} -->\n"
        + current
        + f"<!-- knowledge:revision:{revision_id}:end -->\n"
    )


def _topic_after(
    path: str,
    before: str,
    answer: dict[str, Any],
    target: dict[str, Any],
    state: str,
    core: Any,
    history_context: Any = None,
) -> str | None:
    metadata, _body = core.parse_note(before)
    if not isinstance(metadata, dict):
        raise CompileError(f"{path}: topic metadata is missing")
    blocks = core.managed_blocks(before)
    current = answer["current_markdown"]
    old_current = blocks["current"]["content"]
    same_inputs = state == "current-inputs"
    unchanged = current == old_current and same_inputs
    if unchanged:
        return None

    if same_inputs:
        compiled_from = metadata.get("compiled_from", [])
    else:
        compiled_from = target["source_refs"]

    first_compilation = state == "uncompiled"
    after = core.replace_managed(before, "current", current)
    history_bindings = metadata.get("history_bindings", {})
    if current != old_current and not first_compilation:
        revision = _history_entry(
            metadata, old_current, blocks, core
        )
        history = blocks["history"]["content"] + revision
        after = core.replace_managed(after, "history", history)
        entry = core._revision_entries(history)[-1]
        previous_refs = _json_value(metadata.get("compiled_from", []))
        bound = isinstance(previous_refs, list) and not previous_refs
        history_bindings = dict(history_bindings)
        history_bindings[entry["id"]] = {
            "revision_sha256": core.hash_bytes(revision.encode("utf-8")),
            "status": "bound" if bound else "unavailable",
            "refs": previous_refs if bound else [],
            "reason": None if bound else "source-closure-unverified",
            "context": "unverified-historic" if bound else "unavailable",
            "relocated_snapshot_id": None,
            "closure_pins": {"source_closure": [], "source_roots": [], "consumed_native_sha256": {}, "consumed_vault_context_sha256": {}} if bound else None,
            "verifier_version": "history-binding/1",
        }
        live_paths = {ref.get("path") for ref in target["source_refs"] if isinstance(ref, dict)}
        # Historical references are evidence, not authority to open pre-cutover paths.
        # Only paths independently discovered in this compilation may be resolved.
        live_refs = (isinstance(previous_refs, list) and previous_refs
                     and all(isinstance(ref, dict) and ref.get("path") in live_paths for ref in previous_refs))
        if live_refs and isinstance(history_context, dict):
            try:
                index = history_context["index"]
                connection = history_context["connection"]
                lease = history_context["lease"]
                snapshot_id = index.recorded_snapshot_for_refs(connection, metadata.get("input_digest"), previous_refs, core)
                snapshot = index.read_source_snapshot(connection, snapshot_id=snapshot_id, core=core)
                context = snapshot["context"]
                provided = context.get("provided")
                if isinstance(provided, dict) and provided.get("semantic_input_digest") == metadata.get("input_digest"):
                    pins = {name: context[name] for name in ("source_closure", "source_roots", "consumed_native_sha256", "consumed_vault_context_sha256")}
                    candidate = {**history_bindings[entry["id"]], "status": "bound", "refs": previous_refs,
                                 "reason": None, "context": "unverified-historic", "relocated_snapshot_id": snapshot_id,
                                 "closure_pins": pins}
                    if index.verify_history_binding(connection, lease=lease, binding=candidate, refs=previous_refs, core=core) is None:
                        history_bindings[entry["id"]] = candidate
            except (KeyError, AttributeError, TypeError, ValueError, core.KnowledgeError):
                pass
            except Exception as exc:
                if not isinstance(exc, history_context["index"].IndexFailure):
                    raise

    updates = {
        "date_compiled": dt.date.today().isoformat(),
        "compiled_from": compiled_from,
        "summary_hash": core.hash_bytes(current.encode("utf-8")),
        "input_digest": target["input_digest"],
    }
    if history_bindings != metadata.get("history_bindings", {}):
        updates["history_bindings"] = history_bindings
    after = core.patch_frontmatter(after, updates)
    return after


def apply(
    root: str | os.PathLike[str],
    lease: Any,
    core: Any,
    prepared: dict[str, Any],
    answers: dict[str, Any],
    journal: str | os.PathLike[str],
    receipt: str | os.PathLike[str],
    dry_run: bool = False,
    skip: set[str] | frozenset[str] = frozenset(),
    history_context: Any = None,
) -> dict[str, Any]:
    """Validate the complete answered batch, then delegate every vault write to Core. Targets in `skip` (the
    launcher could not snapshot their sources) stay unchanged; every other target is validated and written."""
    # sync accepts a receipt only as <run_id>.json, so the run is named after the receipt file the caller chose
    # (a random run_id made every applied compile unsyncable from 2026-10-21 until 2026-10-26).
    receipt_name = Path(os.fspath(receipt)).name
    named = receipt_name[:-5] if receipt_name.endswith(".json") else ""
    run_id = named if _RUN_ID.fullmatch(named) else f"compiler-{uuid.uuid4().hex}"
    try:
        if run_id != named:
            raise CompileError("receipt file name must be <run_id>.json with a valid run id")
        _check_lease(root, lease, core, {"compiler"})
        if (
            not isinstance(prepared, dict)
            or prepared.get("release") != lease.release
            or prepared.get("manifest_sha256") != lease.manifest_sha256
        ):
            raise CompileError("prepared release binding does not match the live lease")
        answer_by_path = _answer_objects(prepared, answers, core)
        current_targets, states = _build(root, core, history_context=history_context)
        prepared_by_path = {target["path"]: target for target in prepared["targets"]}
        if set(prepared_by_path) != set(current_targets):
            raise CompileError("prepared target set changed; prepare again")

        if not set(skip) <= set(prepared_by_path):
            raise CompileError("skipped targets are not in the prepared batch")
        for path, prepared_target in prepared_by_path.items():
            if path in skip:
                continue
            fresh_target = current_targets[path]
            if _normalized_observation(fresh_target) != _normalized_observation(prepared_target):
                raise CompileError("prepared inputs or target changed; prepare again")
            if prepared_target["omitted_refs"]:
                raise CompileError("omitted_refs block this target")
            if states[path] == "blocked":
                raise CompileError("topic freshness is blocked")
            _validate_citations(prepared_target, answer_by_path[path], core)
            for ref in prepared_target["source_refs"]:
                if not core._valid_source_ref(ref):
                    raise CompileError("prepared SourceRef is invalid")
                ref_path = ref.get("path")
                if ref_path is None:
                    raise CompileError("native SourceRefs are unavailable to the vault compiler")
                _text, raw = _read_note(root, ref_path, core)
                observed_hash = core.hash_bytes(raw)
                expected_hash = (
                    prepared_target["before_sha256"]
                    if ref_path == path
                    else ref["file_sha256"]
                )
                if observed_hash != expected_hash:
                    raise CompileError(f"source before_sha256 mismatch: {ref_path}")
                resolved = core.resolve_source_ref(root, ref)
                if (
                    resolved.get("resolution") != "resolved"
                    or resolved.get("section_sha256") != ref["section_sha256"]
                ):
                    raise CompileError(f"source section is no longer eligible: {ref_path}")

        entries = []
        for path in sorted(prepared_by_path):
            if path in skip:
                continue
            target = prepared_by_path[path]
            before, raw = _read_note(root, path, core)
            if core.hash_bytes(raw) != target["before_sha256"]:
                raise CompileError(f"before_sha256 mismatch: {path}")
            metadata, _body = core.parse_note(before)
            blocks = core.managed_blocks(before)
            if _owned_hash(metadata, blocks) != target["owned_hash"]:
                raise CompileError(f"owned_hash mismatch: {path}")
            after = _topic_after(
                path, before, answer_by_path[path], target, states[path], core, history_context
            )
            if after is None or after == before:
                continue
            regions = core._validate_compiler_diff(path, before, after, lease)
            entries.append(
                {
                    "path": path,
                    "operation": "patch",
                    "regions": regions,
                    "before_sha256": core.hash_bytes(raw),
                    "after_sha256": core.hash_bytes(after.encode("utf-8")),
                    "protected_sha256": core.protected_digest(path, before, "compiler"),
                    "content": after,
                }
            )

        manifest = {
            "schema": core.SCHEMA,
            "release": lease.release,
            "run_id": run_id,
            "root": os.path.realpath(os.fspath(root)),
            "baseline": core._git_head(root),
            "writer": "compiler",
            "files": entries,
            "moves": [],
            "conflicts": [],
        }
        for path, target in prepared_by_path.items():
            if path in skip:
                continue
            for ref in target["source_refs"]:
                ref_path = ref["path"]
                _text, raw = _read_note(root, ref_path, core)
                expected_hash = (
                    target["before_sha256"] if ref_path == path else ref["file_sha256"]
                )
                if core.hash_bytes(raw) != expected_hash:
                    raise CompileError(f"source before_sha256 mismatch: {ref_path}")
                resolved = core.resolve_source_ref(root, ref)
                if (
                    resolved.get("resolution") != "resolved"
                    or resolved.get("section_sha256") != ref["section_sha256"]
                ):
                    raise CompileError(f"source section is no longer eligible: {ref_path}")
        return core.apply_manifest(
            root,
            manifest,
            journal,
            receipt,
            lease,
            dry_run=dry_run,
        )
    except Exception as exc:
        return _blocked_receipt(
            core,
            lease,
            run_id,
            f"{type(exc).__name__}: {exc}",
        )


def _load_core() -> Any:
    path = Path(__file__).with_name("vault.py").resolve()
    existing = sys.modules.get("knowledge_vault")
    if existing is not None:
        if Path(getattr(existing, "__file__", "")).resolve() != path:
            raise CompileError("existing knowledge_vault identity is not the adjacent Core")
        return existing
    spec = importlib.util.spec_from_file_location("knowledge_vault", path)
    if spec is None or spec.loader is None:
        raise CompileError("canonical vault Core cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CompileError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=_unique_object)


def _write_json(path: str, value: Any) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="compile.py")
    parser.add_argument("--runtime", default=None)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--out", required=True)
    prepare_parser.add_argument("--runtime", dest="command_runtime", default=None)
    apply_parser = commands.add_parser("apply")
    apply_parser.add_argument("--prepared", required=True)
    apply_parser.add_argument("--answers", required=True)
    apply_parser.add_argument("--receipt", required=True)
    apply_parser.add_argument("--dry-run", action="store_true")
    apply_parser.add_argument("--runtime", dest="command_runtime", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    runtime = args.command_runtime or args.runtime or os.environ.get("KNOWLEDGE_RUNTIME")
    if not runtime:
        print("ERROR: a runtime path is required; no lease will be acquired", file=sys.stderr)
        return 2
    try:
        core = _load_core()
        with core.write_lease(runtime, "compiler") as lease:
            script_source_root = Path(__file__).resolve().parent.parent
            if script_source_root != Path(lease.source_root).resolve():
                raise CompileError("compiler script is outside the installed source root")
            install, _release = core._runtime_documents(lease.runtime)
            compiler_hash = core.hash_bytes(Path(__file__).read_bytes())
            if install["files"].get("vault-pipeline/compile.py") != compiler_hash:
                raise CompileError("compiler source hash is not pinned by the active runtime")
            if args.command == "prepare":
                prepared = prepare(lease.vault, lease, core)
                _write_json(args.out, prepared)
                print(json.dumps(prepared, ensure_ascii=False, sort_keys=True))
                return 0
            prepared = _read_json(args.prepared)
            answers = _read_json(args.answers)
            journal = f".gjc/evidence/knowledge/compiler/{Path(args.receipt).name}.journal.json"
            result = apply(
                lease.vault,
                lease,
                core,
                prepared,
                answers,
                journal,
                args.receipt,
                dry_run=args.dry_run,
            )
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            if result.get("write_state") == "applied":
                return 0
            if args.dry_run and any(
                conflict.get("reason") == "dry-run"
                for conflict in result.get("conflicts", [])
                if isinstance(conflict, dict)
            ):
                return 0
            return 2
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
