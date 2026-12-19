#!/usr/bin/env python3
"""Evidence relocation primitives for the one-time vault crosswalk.

Callers supply authenticated snapshot context pins and the checked old and new Core
modules. Note planning is read-only; snapshot materialization requires a migration
maintenance lease and appends only a proved content-addressed snapshot.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any, Mapping


class CrosswalkError(ValueError):
    pass


def _verify_copied_index_rows(original: Any, destination: Any, relocated: Mapping[str, str],
                              additional_snapshots: set[str] | None = None) -> None:
    """Check copied immutable rows and reject unaccounted destination snapshots."""
    import sqlite3

    try:
        if any([tuple(row) for row in connection.execute("PRAGMA integrity_check")] != [("ok",)]
               or connection.execute("PRAGMA foreign_key_check").fetchall()
               for connection in (original, destination)):
            raise CrosswalkError("index integrity check failed")
        old_snapshots = dict(original.execute("SELECT input_digest,payload_json FROM source_snapshots"))
        new_snapshots = dict(destination.execute("SELECT input_digest,payload_json FROM source_snapshots"))
        added = set(relocated.values()) | (additional_snapshots or set())
        if (set(relocated) - set(old_snapshots) or set(relocated.values()) & set(old_snapshots)
                or len(set(relocated.values())) != len(relocated)
                or added & set(old_snapshots) or set(new_snapshots) != set(old_snapshots) | added
                or any(new_snapshots.get(key) != value for key, value in old_snapshots.items())):
            raise CrosswalkError("immutable snapshot rows changed")
        for query in (
            "SELECT document_id,normalized_sha256,record_json FROM native_revisions ORDER BY 1,2,3",
            "SELECT document_id,path,kind,semantic_type,title,date,aliases_json,metadata_json,"
            "file_sha256,current_native_sha256 FROM documents WHERE kind != 'vault' ORDER BY document_id",
        ):
            if ([tuple(row) for row in original.execute(query)]
                    != [tuple(row) for row in destination.execute(query)]):
                raise CrosswalkError("immutable native rows changed")
    except sqlite3.Error as exc:
        raise CrosswalkError("index rows unavailable") from exc


def _verify_typed_edge_plan(old_root: str, new_root: str, mapping: Mapping[str, str],
                            plan: dict[str, Any], before: bytes, core: Any,
                            prepared: str | None = None) -> tuple[int, str]:
    """Recompute one typed-edge patch from its before-image and pinned path map."""
    import os

    try:
        old_path, path = plan["old_path"], plan["path"]
        core._safe_relative(old_path)
        core._safe_relative(path)
        if mapping.get(old_path) != path or core.hash_bytes(before) != plan["before_sha256"]:
            raise CrosswalkError("typed edge owner or before hash mismatch")
        core._reject_symlink_path(old_root, old_path)
        core._reject_symlink_path(new_root, path)
        if (not os.path.isfile(core._safe_path(old_root, old_path))
                or not os.path.isfile(core._safe_path(new_root, path))):
            raise CrosswalkError("typed edge owner is unavailable")
        before_text = before.decode("utf-8") if prepared is None else prepared
        metadata, _body = core.parse_note(before_text)
        old_metadata, _ = core.parse_note(Path(core._safe_path(old_root, old_path)).read_bytes().decode("utf-8"))
        proofs = plan["changes"]["typed_edges"]
        if not isinstance(metadata, dict) or not isinstance(old_metadata, dict) or not isinstance(proofs, dict) or not proofs or set(proofs) - {"topics", "mocs", "projects"}:
            raise CrosswalkError("typed edge fields invalid")
        updates = {}
        count = 0
        for field, proof in proofs.items():
            values = metadata.get(field)
            if (not isinstance(proof, dict) or set(proof) != {"before", "after"}
                    or not isinstance(values, list) or proof["before"] != values
                    or old_metadata.get(field) != values):
                raise CrosswalkError("typed edge before proof mismatch")
            translated = []
            for value in values:
                if not isinstance(value, str) or value not in mapping:
                    raise CrosswalkError("typed edge target is unmapped")
                destination = mapping[value]
                core._reject_symlink_path(old_root, value)
                core._reject_symlink_path(new_root, destination)
                if (not os.path.isfile(core._safe_path(old_root, value))
                        or not os.path.isfile(core._safe_path(new_root, destination))):
                    raise CrosswalkError("typed edge target is unavailable")
                translated.append(destination)
                count += 1
            if proof["after"] != translated:
                raise CrosswalkError("typed edge translation mismatch")
            updates[field] = translated
        expected = before_text
        for field in ("topics", "mocs", "projects"):
            if field in updates:
                expected = core.patch_frontmatter(expected, {field: updates[field]})
        return count, expected
    except (KeyError, TypeError, UnicodeError, OSError, core.KnowledgeError) as exc:
        raise CrosswalkError("typed edge plan invalid") from exc


def _verify_typed_inventory(paths: set[str], root: str, mapping: Mapping[str, str],
                            plans: list[dict[str, Any]], core: Any, old_root: str) -> None:
    """Reject missing typed-edge plans and fields across the complete candidate image."""
    planned = {item["path"]: set(item["changes"]["typed_edges"]) for item in plans}
    if len(planned) != len(plans):
        raise CrosswalkError("duplicate typed-edge owner")
    found = {}
    for relative in sorted(paths):
        if not relative.casefold().endswith(".md"):
            continue
        core._reject_symlink_path(root, relative)
        try:
            metadata, _ = core.parse_note((Path(root) / relative).read_bytes().decode("utf-8"))
        except (UnicodeDecodeError, core.KnowledgeError):
            continue
        if not isinstance(metadata, dict):
            continue
        for field in ("topics", "mocs", "projects"):
            values = metadata.get(field)
            if values is None:
                continue
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                raise CrosswalkError("typed-edge inventory is invalid")
            for value in values:
                if value not in mapping:
                    core._safe_relative(value)
                    core._reject_symlink_path(root, value)
                    if not (Path(root) / value).is_file():
                        raise CrosswalkError("typed-edge target is unmapped and unavailable")
            if any(value in mapping for value in values):
                if any(value not in mapping for value in values):
                    raise CrosswalkError("typed-edge field contains an unmapped target")
                found.setdefault(relative, set()).add(field)
    if found != planned:
        raise CrosswalkError("typed-edge inventory does not match manifest")
    for old, new in mapping.items():
        if not old.casefold().endswith(".md") or new not in paths:
            continue
        core._reject_symlink_path(old_root, old)
        try:
            old_meta, _ = core.parse_note((Path(old_root) / old).read_bytes().decode("utf-8"))
        except (UnicodeDecodeError, core.KnowledgeError):
            continue
        if not isinstance(old_meta, dict):
            continue
        for field in ("topics", "mocs", "projects"):
            values = old_meta.get(field)
            if isinstance(values, list) and any(value in mapping for value in values if isinstance(value, str)):
                if field not in planned.get(new, set()):
                    raise CrosswalkError("old typed-edge inventory is missing from manifest")


class _LinkContextProof:
    """Reproject old evidence using the pinned migration link rewriter."""

    def __init__(self, old_root: str, mapping: Mapping[str, str], core: Any,
                 old_core: Any, migrate: Any, mapper: Any):
        from collections import defaultdict

        self.old_root, self.mapping, self.core = old_root, mapping, core
        self.old_core, self.migrate, self.mapper = old_core, migrate, mapper
        self.mapper.VAULT = Path(old_root)
        self.old_files, self.new_files = set(mapping), set(mapping.values())
        self.old_base, self.new_base = defaultdict(list), defaultdict(list)
        candidates = defaultdict(set)
        for old, new in mapping.items():
            a, b = PurePosixPath(old), PurePosixPath(new)
            self.old_base[migrate.key(a.name)].append(old)
            self.new_base[migrate.key(b.name)].append(new)
            for parent in a.parents:
                if parent == PurePosixPath("."):
                    continue
                relative = a.relative_to(parent)
                if len(b.parts) > len(relative.parts) and b.parts[-len(relative.parts):] == relative.parts:
                    candidates[parent.as_posix()].add(PurePosixPath(*b.parts[:-len(relative.parts)]).as_posix())
                else:
                    candidates[parent.as_posix()].add(None)
        self.directories = {path: next(iter(values)) for path, values in candidates.items()
                            if len(values) == 1 and None not in values}
        self.rewritten: dict[str, str] = {}
        self.projections: dict[str, Any] = {}
        self.never = re.compile(r"(?!)")

    def __call__(self, ref: dict[str, Any], destination: str, targets: Any, expected_pin: str) -> bool:
        source = ref["path"]
        try:
            if source not in self.rewritten:
                self.old_core._reject_symlink_path(self.old_root, source)
                with (Path(self.old_root) / source).open(encoding="utf-8", newline="") as stream:
                    text = stream.read()
                lines, _, _, _ = self.migrate.rewrite_links(
                    text, source, self.mapping, self.directories, self.old_files, self.old_base,
                    self.new_files, self.new_base, self.mapper, self.never, self.never)
                self.rewritten[source] = "".join(lines)
            if source not in self.projections:
                self.projections[source] = self.core.project_document(destination, self.rewritten[source], targets)
            matches = [row for row in self.projections[source]["sections"] if row["locator"] == ref["locator"]]
            return (len(matches) == 1 and matches[0]["projection_status"] == "complete"
                    and matches[0]["section_sha256"] == ref["section_sha256"]
                    and matches[0]["reference_context_sha256"] == expected_pin)
        except (OSError, ValueError, KeyError, self.core.KnowledgeError):
            return False


def _verify_history_plans(plans: list[dict[str, Any]], connection: Any, old_root: str,
                          new_root: str, mapping: Mapping[str, str], old_core: Any,
                          core: Any, old_index: Any, index: Any, relocated: Mapping[str, str],
                          migrate: Any, mapper: Any) -> tuple[dict[str, int], dict[str, str]]:
    """Recompute every historic binding, including explicit unavailability reasons."""
    from collections import Counter

    by_old = {plan["old_path"]: plan for plan in plans}
    if len(by_old) != len(plans):
        raise CrosswalkError("duplicate history owner")
    proof = _LinkContextProof(old_root, mapping, core, old_core, migrate, mapper)
    counts: Counter[str] = Counter()
    observed = set()
    used_snapshots = {}
    patches = {}
    for old, new in sorted(mapping.items()):
        if not old.casefold().endswith(".md"):
            continue
        old_core._reject_symlink_path(old_root, old)
        core._reject_symlink_path(new_root, new)
        old_file, new_file = Path(old_root) / old, Path(new_root) / new
        if not old_file.is_file() or not new_file.is_file():
            continue
        try:
            old_text = old_file.read_bytes().decode("utf-8")
            metadata, _ = old_core.parse_note(old_text)
        except (UnicodeDecodeError, old_core.KnowledgeError):
            continue
        if not isinstance(metadata, dict) or metadata.get("type") != "topic":
            continue
        blocks = old_core.managed_blocks(old_text)
        if "history" not in blocks or not old_core._revision_entries(blocks["history"]["content"]):
            continue
        if old not in by_old:
            raise CrosswalkError("history owner missing from manifest")
        plan = by_old[old]
        computed = plan_history_bindings(old_text, new_file.read_bytes().decode("utf-8"), connection,
                                         old_root, new_root, mapping, old_core, core, old_index, index,
                                         relocated, proof)
        if (plan["path"] != new or plan["before_sha256"] != computed["before_sha256"]
                or plan["changes"]["history_bindings"]["unavailable_revisions"] != computed["unavailable_revisions"]
                or core._metadata(plan["content"]).get("history_bindings") != core._metadata(computed["content"]).get("history_bindings")):
            raise CrosswalkError("history binding proof mismatch")
        patches[new] = computed["content"]
        bindings = core._metadata(computed["content"])["history_bindings"]
        counts.update(item["status"] for item in bindings.values())
        for entry in old_core._revision_entries(blocks["history"]["content"]):
            binding = bindings[entry["id"]]
            if binding["status"] == "bound":
                snapshot = index.recorded_snapshot_for_refs(connection, entry["metadata"].get("input_digest"),
                                                            entry["metadata"].get("compiled_from"), old_core)
                if snapshot in used_snapshots and used_snapshots[snapshot] != binding["relocated_snapshot_id"]:
                    raise CrosswalkError("ambiguous relocated snapshot")
                used_snapshots[snapshot] = binding["relocated_snapshot_id"]
        observed.add(old)
    if observed != set(by_old):
        raise CrosswalkError("history owner absent from pinned image")
    if used_snapshots != dict(relocated):
        raise CrosswalkError("relocated snapshot inventory does not match bound revisions")
    return dict(counts), patches


def _verify_active_dispositions(active: list[dict[str, Any]], connection: Any, old_root: str,
                                new_root: str, mapping: Mapping[str, str], old_core: Any,
                                core: Any, old_index: Any, index: Any, migrate: Any, mapper: Any,
                                old_targets: dict[str, Any], old_states: dict[str, Any],
                                old_contexts: dict[str, Any], new_targets: dict[str, Any],
                                new_states: dict[str, Any], new_contexts: dict[str, Any],
                                repins: Mapping[str, Any] | None = None) -> list[dict[str, str]]:
    """Recompute closure dispositions and require the compiler to report stale inputs."""
    import json
    from collections import Counter

    claimed = {item["path"]: item for item in active}
    if len(claimed) != len(active):
        raise CrosswalkError("duplicate active disposition")
    proof = _LinkContextProof(old_root, mapping, core, old_core, migrate, mapper)
    receipts = []
    observed = set()
    for old, new in sorted(mapping.items()):
        if not old.casefold().endswith(".md"):
            continue
        old_core._reject_symlink_path(old_root, old)
        path = Path(old_root) / old
        if not path.is_file():
            continue
        try:
            metadata, _ = old_core.parse_note(path.read_bytes().decode("utf-8"))
        except (UnicodeDecodeError, old_core.KnowledgeError):
            continue
        if not isinstance(metadata, dict) or metadata.get("type") != "topic":
            continue
        if new in (repins or {}):
            if new in claimed:
                raise CrosswalkError("active topic has conflicting dispositions")
            continue
        snapshot = index.recorded_snapshot_for_refs(connection, metadata.get("input_digest"),
                                                    metadata.get("compiled_from", []), old_core)
        if snapshot is None and new not in claimed:
            continue
        if snapshot is None or new not in claimed or claimed[new]["original_snapshot_id"] != snapshot:
            raise CrosswalkError("active snapshot inventory mismatch")
        freshness = {"old_target": old in old_targets, "new_target": new in new_targets,
                     "old_state": old_states.get(old, "missing"), "new_state": new_states.get(new, "missing"),
                     "old_context": old in old_contexts, "new_context": new in new_contexts,
                     "old_digest_matches": old in old_targets and old_targets[old]["input_digest"] == metadata.get("input_digest"),
                     "new_digest_differs": new in new_targets and new_targets[new]["input_digest"] != metadata.get("input_digest")}
        if (not freshness["old_target"] or not freshness["new_target"] or freshness["new_state"] != "stale"
                or not freshness["old_context"] or not freshness["new_context"] or not freshness["new_digest_differs"]):
            raise CrosswalkError("active compiler freshness mismatch: " + json.dumps(freshness, sort_keys=True))
        audit = audit_snapshot(connection, snapshot, old_root, new_root, mapping,
                               old_core, core, old_index, index, proof)
        reasons = Counter(row.get("reason") or "unspecified" for row in audit["refs"]
                          if row.get("status") != "evidence-equal")
        if reasons:
            reason, detail = "source-closure-not-proved", {"closure_reasons": dict(sorted(reasons.items()))}
        else:
            if freshness["old_state"] != "current-inputs" or not freshness["old_digest_matches"]:
                raise CrosswalkError("active tag disposition requires originally current inputs")
            old_context, new_context = old_contexts[old], new_contexts[new]
            new_sources = {item["path"]: item["metadata"] for item in new_context["source_metadata"]}
            lineage = {}
            for item in old_context["source_metadata"]:
                old_digest = item["metadata"].get("lineage_digest")
                if old_digest is None:
                    continue
                new_digest = new_sources[mapping[item["path"]]]["lineage_digest"]
                if old_digest in lineage and lineage[old_digest] != new_digest:
                    raise CrosswalkError("active lineage mapping is ambiguous")
                lineage[old_digest] = new_digest
            translated = translate_semantic_context(old_context, mapping, lineage)
            sources = {item["path"]: item["metadata"] for item in translated["source_metadata"]}
            changes = Counter(key for path in sources.keys() & new_sources.keys()
                              for key in sources[path].keys() | new_sources[path].keys()
                              if sources[path].get(key) != new_sources[path].get(key))
            def ref_ids(refs: Any, translate: bool) -> set[tuple[str, str, str]]:
                return {(mapping.get(ref["path"], ref["path"]) if translate and ref["path"] is not None
                         else ref["path"] if ref["path"] is not None else ref["document_id"],
                         json.dumps(ref["locator"], sort_keys=True), ref["section_sha256"]) for ref in refs}
            old_refs = ref_ids(old_targets[old]["source_refs"], True)
            new_refs = ref_ids(new_targets[new]["source_refs"], False)
            detail = {"snapshot_id": snapshot,
                      "topic_metadata_changed_fields": sorted(key for key in translated["topic_metadata"].keys() | new_context["topic_metadata"].keys()
                                                              if translated["topic_metadata"].get(key) != new_context["topic_metadata"].get(key)),
                      "source_metadata_changed_fields": dict(sorted(changes.items())),
                      "missing_source_metadata": len(sources.keys() - new_sources.keys()),
                      "added_source_metadata": len(new_sources.keys() - sources.keys()),
                      "authored_context_equal": translated["authored_context"] == new_context["authored_context"],
                      "missing_source_refs": len(old_refs - new_refs), "added_source_refs": len(new_refs - old_refs),
                      "old_omissions": len(old_targets[old]["omitted_refs"]), "new_omissions": len(new_targets[new]["omitted_refs"])}
            if (detail["topic_metadata_changed_fields"] != ["tags"] or set(changes) - {"tags"}
                    or not detail["authored_context_equal"] or any(detail[key] for key in (
                        "missing_source_metadata", "added_source_metadata", "missing_source_refs", "added_source_refs",
                        "old_omissions", "new_omissions"))):
                raise CrosswalkError("active semantic difference is not approved tag normalization")
            pairs = [(old, new)] + [(item["path"], mapping[item["path"]]) for item in old_context["source_metadata"]]
            for old_path, new_path in pairs:
                old_core._reject_symlink_path(old_root, old_path)
                core._reject_symlink_path(new_root, new_path)
                old_metadata, _ = old_core.parse_note((Path(old_root) / old_path).read_bytes().decode("utf-8"))
                new_metadata, _ = core.parse_note((Path(new_root) / new_path).read_bytes().decode("utf-8"))
                if (not isinstance(old_metadata, dict) or not isinstance(new_metadata, dict)
                        or mapper.normalized_tags(old_metadata) != new_metadata.get("tags", [])):
                    raise CrosswalkError("active tags do not match approved normalization")
            reason = "semantic-context-changed: tag normalization"
        if claimed[new] != {"path": new, "reason": reason,
                            "original_snapshot_id": snapshot, "detail": detail}:
            raise CrosswalkError("active disposition proof mismatch: " + json.dumps({
                "computed_reason": reason, "recorded_reason": claimed[new].get("reason"),
                "computed_detail": detail, "recorded_detail": claimed[new].get("detail"),
            }, ensure_ascii=False, sort_keys=True))
        observed.add(new)
        receipts.append({"path": new, "original_snapshot_id": snapshot, "reason": reason,
                         "old_input_digest": metadata["input_digest"], "new_input_digest": new_targets[new]["input_digest"],
                         "old_freshness": freshness["old_state"], "new_freshness": freshness["new_state"]})
    if observed != set(claimed):
        raise CrosswalkError("active owner absent from pinned image")
    return receipts


def audit_snapshots(connection: Any, old_root: str, new_root: str,
                    mapping: Mapping[str, str], old_core: Any, new_core: Any,
                    old_index: Any, new_index: Any) -> list[dict[str, Any]]:
    """Audit every immutable snapshot, retaining each occurrence independently."""
    snapshot_ids = [row[0] for row in connection.execute("SELECT input_digest FROM source_snapshots ORDER BY input_digest")]
    if len(snapshot_ids) != len(set(snapshot_ids)):
        raise CrosswalkError("duplicate snapshot identity")
    results = []
    for snapshot_id in snapshot_ids:
        try:
            results.append(audit_snapshot(connection, snapshot_id, old_root, new_root, mapping,
                                          old_core, new_core, old_index, new_index))
        except (CrosswalkError, old_index.IndexFailure, new_index.IndexFailure) as exc:
            results.append({"snapshot_id": snapshot_id, "refs": [], "blocked": type(exc).__name__})
    return results


def audit_snapshot(connection: Any, snapshot_id: str, old_root: str, new_root: str,
                   mapping: Mapping[str, str], old_core: Any, new_core: Any,
                   old_index: Any, new_index: Any, context_rewriter: Any = None) -> dict[str, Any]:
    """Resolve an authenticated snapshot and conservatively classify each closure ref."""
    import json

    snapshot = old_index.resolve_snapshot(connection, vault=old_root, snapshot_id=snapshot_id, core=old_core)
    refs = snapshot["context"]["source_closure"]
    _docs, units, targets, _paths = new_index._snapshot_views(new_core, new_root, refs)
    if context_rewriter is not None and any(ref["path"] is not None for ref in refs):
        targets = new_index.snapshot_projection_targets(new_core, new_root, refs)
    rows = []
    for outcome in snapshot["results"]:
        ref = outcome["source_ref"]
        row: dict[str, Any] = {"original": ref, "status": "unavailable", "reason": None, "translated": None}
        if outcome.get("resolution") != "resolved":
            row["reason"] = "original-" + str(outcome.get("resolution", "unavailable"))
            rows.append(row)
            continue
        try:
            if ref["path"] is None:
                pin = snapshot["context"]["consumed_native_sha256"].get(ref["document_id"])
                stored = connection.execute(
                    "SELECT record_json FROM native_revisions WHERE document_id=? AND normalized_sha256=?",
                    (ref["document_id"], pin),
                ).fetchone()
                if stored is None:
                    raise CrosswalkError("native revision pin unavailable")
                record = json.loads(stored[0])
                translated = relocate_source_ref(old_root, new_root, ref, mapping, old_core, new_core,
                                                 old_context_sha256="", new_context_sha256="",
                                                 native_record=record, native_pin=pin)
            else:
                destination = mapping.get(ref["path"])
                unit_key = (destination or "") + "#" + new_index._locator_key(ref["locator"])
                unit = units.get(unit_key)
                old_pin = snapshot["context"]["consumed_vault_context_sha256"].get(old_core.input_digest([ref]))
                is_markdown = destination is not None and PurePosixPath(destination).suffix.casefold() == ".md"
                if not unit or unit.get("status") != "text-indexed" or (is_markdown and unit.get("details", {}).get("projection_status") != "complete"):
                    raise CrosswalkError("destination projected unit unavailable")
                try:
                    candidate = new_core.make_source_ref(new_root, destination, ref["locator"])
                except Exception as exc:
                    raise CrosswalkError("destination source unavailable") from exc
                if candidate["section_sha256"] != ref["section_sha256"]:
                    raise CrosswalkError("cited evidence changed")
                new_pin = (unit.get("details", {}).get("reference_context_sha256") if is_markdown else
                           new_index._sha256_bytes(new_index._canonical_json({"parser": ref["parser"], "kind": ref["locator"]["kind"]}).encode("utf-8")))
                if (old_pin != new_pin and context_rewriter is not None and old_core._is_sha(old_pin)
                        and context_rewriter(ref, destination, targets, new_pin)):
                    # Old resolution authenticated its recorded pin. The rewriter must prove
                    # the same context after the approved path transformation.
                    old_pin = new_pin
                translated = relocate_source_ref(old_root, new_root, ref, mapping, old_core, new_core,
                                                 old_context_sha256=old_pin, new_context_sha256=new_pin)
            row.update(status="evidence-equal", translated=translated)
        except (CrosswalkError, KeyError, TypeError, ValueError) as exc:
            row["reason"] = str(exc)
        rows.append(row)
    return {"snapshot_id": snapshot_id, "refs": rows}


def _proved_snapshot_relocation(connection: Any, lease: Any, snapshot_id: str,
                                old_root: str, new_root: str, mapping: Mapping[str, str],
                                old_core: Any, new_core: Any, old_index: Any, new_index: Any,
                                context_rewriter: Any) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    import json
    import os

    if getattr(lease, "writer", None) != "migration" or not getattr(lease, "maintenance", False):
        raise CrosswalkError("migration maintenance lease required")
    new_core.require_lease(lease, new_root, "migration")
    if os.path.realpath(new_root) != lease.vault:
        raise CrosswalkError("relocation lease vault mismatch")
    snapshot = old_index.read_source_snapshot(connection, snapshot_id=snapshot_id, core=old_core)
    audit = audit_snapshot(connection, snapshot_id, old_root, new_root, mapping,
                           old_core, new_core, old_index, new_index, context_rewriter)
    closure = snapshot["context"]["source_closure"]
    key = lambda ref: json.dumps(ref, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    rows = audit["refs"]
    if (len(rows) != len(closure) or {key(row["original"]) for row in rows} != {key(ref) for ref in closure}
            or any(row.get("status") != "evidence-equal" for row in rows)):
        raise CrosswalkError("source closure is not proved")
    translated = {key(row["original"]): row["translated"] for row in rows}
    if len(translated) != len(rows):
        raise CrosswalkError("source closure is ambiguous")
    try:
        refs = [translated[key(ref)] for ref in snapshot["source_refs"]]
        expected_refs = [translated[key(ref)] for ref in closure]
        roots = sorted("vault:" + mapping[root[6:]] if root.startswith("vault:") else root
                       for root in snapshot["context"]["source_roots"])
    except KeyError as exc:
        raise CrosswalkError("source destination is unavailable") from exc
    expected = {"source_closure": expected_refs, "source_roots": roots,
                "consumed_native_sha256": snapshot["context"]["consumed_native_sha256"]}
    return snapshot, refs, expected


def materialize_historic_snapshot(connection: Any, lease: Any, snapshot_id: str,
                                   old_root: str, new_root: str, mapping: Mapping[str, str],
                                   old_core: Any, new_core: Any, old_index: Any, new_index: Any,
                                   context_rewriter: Any = None) -> dict[str, Any]:
    """Create a historic relocated snapshot only after recomputing the complete closure proof."""
    _snapshot, refs, expected = _proved_snapshot_relocation(
        connection, lease, snapshot_id, old_root, new_root, mapping,
        old_core, new_core, old_index, new_index, context_rewriter,
    )
    relocated = new_index.source_snapshot(
        connection, lease=lease, refs=refs,
        context={"historic_source_snapshot_id": snapshot_id, "context": "unverified-historic"},
        core=new_core, expected_closure=expected,
    )
    verified = new_index.read_source_snapshot(connection, snapshot_id=relocated["input_digest"], core=new_core)
    if verified != relocated:
        raise CrosswalkError("relocated snapshot authentication failed")
    return verified


def materialize_current_snapshot(connection: Any, lease: Any, snapshot_id: str,
                                  old_root: str, new_root: str, mapping: Mapping[str, str],
                                  old_core: Any, new_core: Any, old_index: Any, new_index: Any,
                                  old_context: Any, new_context: Any, recorded_digest: str,
                                  compiler: Any,
                                  lineage_digests: Mapping[str, str] | None = None,
                                  context_rewriter: Any = None) -> tuple[dict[str, Any], str]:
    """Materialize current provenance only with the original and translated semantic contexts proved."""
    import sqlite3
    from pathlib import Path

    snapshot, refs, expected = _proved_snapshot_relocation(
        connection, lease, snapshot_id, old_root, new_root, mapping,
        old_core, new_core, old_index, new_index, context_rewriter,
    )
    provided = snapshot["context"].get("provided")
    if not isinstance(provided, dict) or provided.get("semantic_input_digest") != recorded_digest:
        raise CrosswalkError("recorded semantic snapshot binding is unavailable")
    digest = recompute_semantic_digest(snapshot["source_refs"], refs, old_context, new_context,
                                       recorded_digest, old_core, new_core, mapping, lineage_digests)
    old_contexts: dict[str, Any] = {}
    new_contexts: dict[str, Any] = {}
    old_targets, old_states = compiler._build(old_root, old_core, old_contexts)
    readonly = sqlite3.connect(Path(lease.db).as_uri() + "?mode=ro", uri=True)
    try:
        history_context = {"index": new_index, "connection": readonly, "lease": lease}
        new_targets, _new_states = compiler._build(new_root, new_core, new_contexts, history_context=history_context)
    finally:
        readonly.close()
    old_path = old_context.get("topic_path")
    new_path = mapping.get(old_path)
    if (old_path not in old_targets or new_path not in new_targets
            or old_states.get(old_path) != "current-inputs"
            or old_contexts.get(old_path) != old_context or new_contexts.get(new_path) != new_context
            or old_targets[old_path]["input_digest"] != recorded_digest
            or new_targets[new_path]["input_digest"] != digest
            or old_core.input_digest(old_targets[old_path]["source_refs"]) != old_core.input_digest(snapshot["source_refs"])
            or new_core.input_digest(new_targets[new_path]["source_refs"]) != new_core.input_digest(refs)
            or old_targets[old_path]["omitted_refs"] or new_targets[new_path]["omitted_refs"]):
        raise CrosswalkError("compiler semantic context or target set is not proved")
    relocated = new_index.source_snapshot(
        connection, lease=lease, refs=refs, context={"semantic_input_digest": digest},
        core=new_core, expected_closure=expected,
    )
    verified = new_index.read_source_snapshot(connection, snapshot_id=relocated["input_digest"], core=new_core)
    if verified != relocated:
        raise CrosswalkError("relocated snapshot authentication failed")
    return verified, digest


def bind_history_revision(entry: dict[str, Any], history: str, connection: Any,
                          old_root: str, new_root: str, mapping: Mapping[str, str],
                          old_core: Any, new_core: Any, old_index: Any, new_index: Any,
                          relocated_snapshots: Mapping[str, str] | None = None,
                          context_rewriter: Any = None) -> dict[str, Any]:
    """Bind a revision only when its authenticated snapshot closure is fully proved."""
    import json

    raw = history[entry["start"]:entry["end"]]
    base = {"revision_sha256": old_core.hash_bytes(raw.encode("utf-8")),
            "status": "unavailable", "reason": "snapshot-unavailable", "context": "unavailable", "refs": [],
            "relocated_snapshot_id": None, "closure_pins": None, "verifier_version": "history-binding/1"}
    metadata = entry["metadata"]
    snapshot_id = new_index.recorded_snapshot_for_refs(connection, metadata.get("input_digest"), metadata.get("compiled_from"), old_core)
    if snapshot_id is None:
        return base
    try:
        audit = audit_snapshot(connection, snapshot_id, old_root, new_root, mapping,
                               old_core, new_core, old_index, new_index, context_rewriter)
        snapshot = old_index.read_source_snapshot(connection, snapshot_id=snapshot_id, core=old_core)
        provided = snapshot["context"].get("provided")
        if not isinstance(provided, dict) or provided.get("semantic_input_digest") != metadata.get("input_digest"):
            return {**base, "reason": "semantic-snapshot-binding-mismatch"}
        original_refs = metadata["compiled_from"]
        if old_core.input_digest(original_refs) != old_core.input_digest(snapshot["source_refs"]):
            return {**base, "reason": "recorded-provenance-mismatch"}
        rows = audit["refs"]
        if not isinstance(rows, list) or len(rows) != len(snapshot["context"]["source_closure"]):
            return {**base, "reason": "closure-audit-incomplete"}
        key = lambda ref: json.dumps(ref, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        expected = {key(ref) for ref in snapshot["context"]["source_closure"]}
        observed = {key(row["original"]) for row in rows}
        if len(expected) != len(rows) or observed != expected:
            return {**base, "reason": "closure-not-proved"}
        failed = [row for row in rows if row.get("status") != "evidence-equal"]
        if failed:
            from collections import Counter

            reasons = Counter(row.get("reason") or "unspecified" for row in failed)
            reason = ", ".join(f"{name}: {count}" for name, count in sorted(reasons.items()))
            return {**base, "reason": "closure-not-proved: " + reason}
        def reference_key(ref: dict[str, Any]) -> str:
            return key({name: value for name, value in ref.items() if name != "observed_at"})

        translated = {reference_key(row["original"]): row["translated"] for row in rows}
        if len(translated) != len(rows):
            return {**base, "reason": "closure-reference-ambiguous"}
        if any(not old_core._valid_source_ref(translated.get(reference_key(ref))) for ref in original_refs):
            return {**base, "reason": "translated-reference-invalid"}
        new_refs = [{**translated[reference_key(ref)], "observed_at": ref["observed_at"]} for ref in original_refs]
        relocated_id = (relocated_snapshots or {}).get(snapshot_id)
        if not new_core._is_sha(relocated_id):
            raise CrosswalkError("proved history snapshot is missing from relocation inventory")
        relocated = new_index.read_source_snapshot(connection, snapshot_id=relocated_id, core=new_core)
        old_context, new_context = snapshot["context"], relocated["context"]
        expected_closure = [translated[reference_key(ref)] for ref in old_context["source_closure"]]
        expected_roots = sorted("vault:" + mapping[root[6:]] if root.startswith("vault:") else root for root in old_context["source_roots"])
        actual_closure, actual_roots = new_index._capture_roots(new_core, new_root, new_refs)
        outcomes, native_pins, vault_pins = new_index._resolve_for_snapshot(
            connection, new_core, new_root, actual_closure, old_context["consumed_native_sha256"], None)
        if (new_core.input_digest(new_refs) != new_core.input_digest(relocated["source_refs"])
                or new_core.input_digest(expected_closure) != new_core.input_digest(new_context["source_closure"])
                or expected_roots != sorted(new_context["source_roots"])
                or old_context["consumed_native_sha256"] != new_context["consumed_native_sha256"]
                or new_context.get("provided") != {"historic_source_snapshot_id": snapshot_id, "context": "unverified-historic"}
                or new_core.input_digest(actual_closure) != new_core.input_digest(expected_closure)
                or sorted(actual_roots) != expected_roots
                or any(row.get("resolution") != "resolved" for row in outcomes)
                or native_pins != new_context["consumed_native_sha256"]
                or vault_pins != new_context["consumed_vault_context_sha256"]):
            return {**base, "reason": "relocated-snapshot-closure-mismatch"}
        pins = {name: new_context[name] for name in ("source_closure", "source_roots", "consumed_native_sha256", "consumed_vault_context_sha256")}
        return {**base, "status": "bound", "reason": None, "context": "unverified-historic", "refs": new_refs,
                "relocated_snapshot_id": relocated_id, "closure_pins": pins}
    except CrosswalkError:
        raise
    except (KeyError, TypeError, ValueError, old_index.IndexFailure, new_index.IndexFailure):
        return {**base, "reason": "snapshot-authentication-failed"}


def plan_history_bindings(old_text: str, new_text: str, connection: Any,
                          old_root: str, new_root: str, mapping: Mapping[str, str],
                          old_core: Any, new_core: Any, old_index: Any, new_index: Any,
                          relocated_snapshots: Mapping[str, str] | None = None,
                          context_rewriter: Any = None) -> dict[str, Any]:
    """Prepare, but do not apply, a hash-guarded per-topic history binding update."""
    old_meta, _ = old_core.parse_note(old_text)
    new_meta, _ = new_core.parse_note(new_text)
    if not isinstance(old_meta, dict) or not isinstance(new_meta, dict) or old_meta.get("type") != "topic" or new_meta.get("type") != "topic":
        raise CrosswalkError("history binding target is not the same semantic topic")
    try:
        old_blocks, new_blocks = old_core.managed_blocks(old_text), new_core.managed_blocks(new_text)
    except Exception as exc:
        raise CrosswalkError("immutable topic history is invalid") from exc
    if not {"current", "history"} <= old_blocks.keys() or not {"current", "history"} <= new_blocks.keys():
        raise CrosswalkError("topic managed regions are missing")
    history = old_blocks["history"]["content"]
    if (history != new_blocks["history"]["content"]
            or old_blocks["current"]["content"] != new_blocks["current"]["content"]
            or old_meta.get("summary_hash") != new_meta.get("summary_hash")
            or old_meta.get("date_compiled") != new_meta.get("date_compiled")):
        raise CrosswalkError("immutable topic history or recorded summary changed")
    entries = old_core._revision_entries(history)
    bindings = {entry["id"]: bind_history_revision(entry, history, connection, old_root, new_root, mapping,
                                                    old_core, new_core, old_index, new_index,
                                                    relocated_snapshots, context_rewriter) for entry in entries}
    existing = new_meta.get("history_bindings")
    if existing is not None and existing != bindings:
        raise CrosswalkError("existing history bindings differ from the proved plan")
    planned = new_text if not entries or existing == bindings else new_core.patch_frontmatter(new_text, {"history_bindings": bindings})
    planned_meta, _ = new_core.parse_note(planned)
    new_core._validate_topic_history(planned, planned_meta, new_core.managed_blocks(planned))
    return {"before_sha256": new_core.hash_bytes(new_text.encode("utf-8")),
            "after_sha256": new_core.hash_bytes(planned.encode("utf-8")),
            "content": planned,
            "unavailable_revisions": [revision for revision, binding in bindings.items() if binding["status"] != "bound"]}


def relocate_source_ref(
    old_root: str,
    new_root: str,
    ref: dict[str, Any],
    mapping: Mapping[str, str],
    old_core: Any,
    new_core: Any,
    *,
    old_context_sha256: str,
    new_context_sha256: str,
    native_record: dict[str, Any] | None = None,
    native_pin: str | None = None,
) -> dict[str, Any]:
    """Prove one source's identity without changing any immutable source record.

    Context pins must have been obtained from authenticated snapshot resolution and
    the new projected source, respectively. A changed context is withheld, even if
    it might become equivalent after translating links. Native inputs remain exact.
    """
    if not old_core._valid_source_ref(ref):
        raise CrosswalkError("invalid original reference")
    if ref["path"] is None:
        if not isinstance(native_record, dict) or not old_core._is_sha(native_pin):
            raise CrosswalkError("native revision pin unavailable")
        import hashlib
        import json
        encoded = json.dumps(native_record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if hashlib.sha256(encoded.encode("utf-8")).hexdigest() != native_pin:
            raise CrosswalkError("native revision pin mismatch")
        if not old_core.content_eligibility(encoded)[0] or not new_core.content_eligibility(encoded)[0]:
            raise CrosswalkError("native revision excluded by policy")
        result = old_core.resolve_source_ref(old_root, ref, {ref["document_id"]: native_record})
        if (result.get("resolution") != "resolved"
                or not old_core.source_ref_admitted(ref, {})
                or not new_core.source_ref_admitted(ref, {})):
            raise CrosswalkError("original native source unavailable")
        return dict(ref)

    if not old_core._is_sha(old_context_sha256) or old_context_sha256 != new_context_sha256:
        raise CrosswalkError("source context unavailable or changed")
    path = ref["path"]
    target = mapping.get(path)
    if not isinstance(target, str):
        raise CrosswalkError("source destination unavailable")
    if sum(1 for value in mapping.values() if value == target) != 1:
        raise CrosswalkError("source destination is ambiguous")
    try:
        old_core._reject_symlink_path(old_root, path)
        new_core._reject_symlink_path(new_root, target)
        original = old_core.resolve_source_ref(old_root, ref)
    except Exception as exc:
        raise CrosswalkError("original or destination source is unsafe") from exc
    if original.get("resolution") != "resolved":
        raise CrosswalkError("original source unavailable")
    if PurePosixPath(path).suffix.casefold() == ".md" and ref["locator"]["kind"] != "whole":
        try:
            text = Path(old_core._safe_path(old_root, path)).read_bytes().decode("utf-8")
            matches = [row for row in old_core.sections(path, text)
                       if row["locator"] == ref["locator"] and row["section_sha256"] == ref["section_sha256"]
                       and row["role"] in {"authored", "source"}]
        except (OSError, ValueError, old_core.KnowledgeError) as exc:
            raise CrosswalkError("original locator unavailable") from exc
        if len(matches) != 1:
            raise CrosswalkError("original locator unavailable or ambiguous")
    try:
        translated = new_core.make_source_ref(new_root, target, ref["locator"])
        resolved = new_core.resolve_source_ref(new_root, translated)
    except Exception as exc:
        raise CrosswalkError("destination source unavailable") from exc
    if resolved.get("resolution") != "resolved":
        raise CrosswalkError("destination source unavailable")
    if (PurePosixPath(path).suffix.casefold() != ".md"
            and (old_core._current_hash(old_core._safe_path(old_root, path)) != ref["file_sha256"]
                 or translated["file_sha256"] != ref["file_sha256"])):
        raise CrosswalkError("attachment whole-file pin changed")
    if (original.get("text") != resolved.get("text")
            or any(ref[key] != translated[key] for key in ("locator", "section_sha256", "parser", "urls"))):
        raise CrosswalkError("source evidence changed")
    # Relocation is not a new observation; retain the authenticated original time.
    translated["observed_at"] = ref["observed_at"]
    return translated


def translate_semantic_context(context: Any, mapping: Mapping[str, str], lineage_digests: Mapping[str, str]) -> dict[str, Any]:
    """Translate only compiler-declared identity fields, never arbitrary prose."""
    required = {"topic_path", "topic_metadata", "source_metadata", "authored_context"}
    if not isinstance(context, dict) or set(context) != required:
        raise CrosswalkError("compiler semantic context is invalid")

    def path(value: Any) -> str:
        if not isinstance(value, str) or value not in mapping:
            raise CrosswalkError("semantic path is not in reviewed mapping")
        destination = mapping[value]
        if sum(item == destination for item in mapping.values()) != 1:
            raise CrosswalkError("semantic destination is ambiguous")
        return destination

    def metadata(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise CrosswalkError("semantic metadata is invalid")
        translated = dict(value)
        for field in ("mocs", "projects", "topics"):
            if field in value:
                if not isinstance(value[field], list):
                    raise CrosswalkError("semantic path field is invalid")
                translated[field] = [path(item) for item in value[field]]
        if "lineage_digest" in value:
            digest = value["lineage_digest"]
            if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or digest not in lineage_digests or not isinstance(lineage_digests[digest], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", lineage_digests[digest])):
                raise CrosswalkError("capture lineage digest is unavailable")
            translated["lineage_digest"] = lineage_digests[digest]
        return translated

    sources = context["source_metadata"]
    if not isinstance(sources, list) or any(not isinstance(item, dict) or set(item) != {"path", "metadata"} for item in sources):
        raise CrosswalkError("semantic sources are invalid")
    translated_sources = [{"path": path(item["path"]), "metadata": metadata(item["metadata"])} for item in sources]
    translated_sources.sort(key=lambda item: item["path"])
    return {"topic_path": path(context["topic_path"]), "topic_metadata": metadata(context["topic_metadata"]),
            "source_metadata": translated_sources, "authored_context": context["authored_context"]}


def recompute_semantic_digest(
    old_refs: list[dict[str, Any]],
    new_refs: list[dict[str, Any]],
    old_context: Any,
    new_context: Any,
    recorded_digest: str,
    old_core: Any,
    new_core: Any,
    mapping: Mapping[str, str],
    lineage_digests: Mapping[str, str] | None = None,
) -> str:
    """Recompute for proved refs and exactly equivalent or structurally translated context."""
    if old_core.input_digest(old_refs, old_context) != recorded_digest:
        raise CrosswalkError("original semantic digest mismatch")
    try:
        translated_context = translate_semantic_context(old_context, mapping, lineage_digests or {})
    except CrosswalkError as exc:
        raise CrosswalkError("semantic context equivalence not proved") from exc
    if translated_context != new_context:
        raise CrosswalkError("semantic context equivalence not proved")
    if len(old_refs) != len(new_refs):
        raise CrosswalkError("reference count changed")
    import json
    def identity(ref: dict[str, Any], document_id: str) -> tuple[str, str, str]:
        return (document_id, json.dumps(ref["locator"], ensure_ascii=False, sort_keys=True, separators=(",", ":")), ref["section_sha256"])
    new_by_identity = {}
    for new in new_refs:
        if not new_core._valid_source_ref(new):
            raise CrosswalkError("invalid translated reference")
        key = identity(new, new["document_id"])
        if key in new_by_identity:
            raise CrosswalkError("translated reference is ambiguous")
        new_by_identity[key] = new
    seen = set()
    for old in old_refs:
        if not old_core._valid_source_ref(old):
            raise CrosswalkError("invalid translated reference")
        destination = old["document_id"] if old["path"] is None else "vault:" + str(mapping.get(old["path"]))
        key = identity(old, destination)
        if key in seen or key not in new_by_identity:
            raise CrosswalkError("translated reference identity changed")
        seen.add(key)
        new = new_by_identity[key]
        if old["path"] is None:
            if old != new:
                raise CrosswalkError("native reference changed")
        elif (mapping.get(old["path"]) != new["path"]
              or sum(value == new["path"] for value in mapping.values()) != 1
              or any(old[key] != new[key] for key in ("locator", "section_sha256", "parser", "urls"))):
            raise CrosswalkError("translated reference identity changed")
    return new_core.input_digest(new_refs, new_context)
