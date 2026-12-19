#!/usr/bin/env python3
"""Export the eligible vault projection into a fresh site content tree."""

from __future__ import annotations

import argparse
import html
import importlib.util
import re
import shutil
import sys
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any
from urllib.parse import unquote

# BEGIN GENERATED ACE PATHS
ACE_CONTRACT_SHA256 = 'a96fc30ee52ce980b4ead02e89c43efd0ebd81f2a6cd531fec7c5bfb5364e707'
# END GENERATED ACE PATHS

_BASE_MOC_NAMES = frozenset(
    {
        "회사_블록웨이브.md",
        "프로젝트_인덱스.md",
        "크립토_전략.md",
        "크립토.md",
        "커리어.md",
        "생활.md",
        "개발_참고.md",
    }
)
_OPTIONAL_MOC_NAMES = frozenset({"AI.md", "학습.md", "매크로.md"})


def _load_core(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("knowledge_vault", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Core module cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _is_moc_path_allowed(core: ModuleType, relative: str) -> bool:
    maps = core.ACE_PATHS["maps"]
    if not relative.startswith(maps + "/"):
        return True
    return relative == core.ACE_PATHS["home"] or relative in {
        f"{maps}/{name}" for name in _BASE_MOC_NAMES | _OPTIONAL_MOC_NAMES
    }


def _names(path: str, metadata: dict[str, Any]) -> list[str]:
    result = [PurePosixPath(path).stem]
    title = metadata.get("title")
    if isinstance(title, str):
        result.append(title)
    aliases = metadata.get("aliases")
    if isinstance(aliases, str):
        result.append(aliases)
    elif isinstance(aliases, list):
        result.extend(alias for alias in aliases if isinstance(alias, str))
    return list(dict.fromkeys(result))


def _target_map(
    notes: dict[str, dict[str, Any]],
    attachments: set[str],
    anchors: dict[str, set[str]],
) -> dict[str, dict[str, list[str]]]:
    targets: dict[str, dict[str, list[str]]] = {}
    for path, note in sorted(notes.items()):
        metadata = note.get("projected_metadata", note["metadata"])
        targets[path] = {
            "names": _names(path, metadata),
            "visible_anchors": sorted(anchors.get(path, set())),
        }
    for path in sorted(attachments):
        targets[path] = {"names": [PurePosixPath(path).stem], "visible_anchors": []}
    return targets


def _anchor_candidates(core: ModuleType, path: str, text: str) -> set[str]:
    anchors: set[str] = set()
    for section in core.sections(path, text):
        if section.get("locator", {}).get("kind") != "authored-section":
            continue
        anchors.update(
            heading
            for heading in section.get("locator", {}).get("headings", [])
            if isinstance(heading, str)
        )
    return anchors


def _visible_anchors(projection: dict[str, Any]) -> set[str]:
    anchors: set[str] = set()
    for section in projection.get("sections", []):
        if section.get("locator", {}).get("kind") != "authored-section":
            continue
        anchors.update(
            heading
            for heading in section.get("locator", {}).get("headings", [])
            if isinstance(heading, str)
        )
    return anchors


def _unsafe_projection(projection: dict[str, Any]) -> bool:
    if any(
        item.get("reason") == "sensitive-content"
        for item in projection.get("omitted", [])
    ):
        return True
    return any(
        section.get("projection_status") == "failed"
        for section in projection.get("sections", [])
    )


def _json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError("metadata value is not JSON-compatible")


def _note_admitted(
    core: ModuleType,
    relative: str,
    text: str,
    metadata: dict[str, Any],
) -> bool:
    """Core's single note admission (shared with the index and the compiler); no site-side variant."""
    allowed, reason = core.markdown_admission(relative, text)
    if not isinstance(allowed, bool) or not isinstance(reason, str):
        raise RuntimeError("Core note admission returned an invalid result")
    return allowed


def _read_vault(
    core: ModuleType, vault_root: Path
) -> tuple[dict[str, dict[str, Any]], set[str], list[tuple[str, str]]]:
    if core.ACE_CONTRACT_SHA256 != ACE_CONTRACT_SHA256:
        raise RuntimeError("Core and site ACE path contracts differ")
    inventory = core.inventory(str(vault_root))
    notes: dict[str, dict[str, Any]] = {}
    images: set[str] = set()
    excluded_attachments: list[tuple[str, str]] = []
    for item in inventory["files"]:
        relative = item["path"]
        if (
            item.get("media") == "directory"
            or not item.get("eligibility")
            or relative == "index.md"
        ):
            continue
        if not core.eligibility(relative)[0]:
            continue
        suffix = PurePosixPath(relative).suffix.casefold()
        if not _is_moc_path_allowed(core, relative):
            continue
        if item.get("coverage") == "failed":
            continue
        source = vault_root.joinpath(*PurePosixPath(relative).parts)
        if source.is_symlink() or not source.is_file():
            continue
        if suffix in {".jpg", ".jpeg", ".png"}:
            images.add(relative)
            continue
        if suffix in core.ATTACHMENT_SUFFIXES:
            allowed, reason = core.attachment_admission(str(vault_root), relative)
            if allowed is True:
                images.add(relative)
            else:
                excluded_attachments.append((relative, "attachment-content-unadmitted"))
            continue
        if suffix != ".md":
            continue
        try:
            text = source.read_bytes().decode("utf-8")
            metadata, _body = core.parse_note(text)
            metadata = metadata if isinstance(metadata, dict) else {}
            if not core.eligibility(relative, text, metadata)[0]:
                continue
            if not _note_admitted(core, relative, text, metadata):
                continue
            anchors = _anchor_candidates(core, relative, text)
        except (OSError, UnicodeError, core.KnowledgeError):
            continue
        notes[relative] = {
            "text": text,
            "metadata": metadata,
            "candidate_anchors": anchors,
        }
    home = notes.get(core.ACE_PATHS["home"])
    if home is None or home["metadata"].get("type") != "index":
        raise RuntimeError(f"eligible {core.ACE_PATHS['home']} with type=index is required")
    return notes, images, excluded_attachments


def _project_notes(
    core: ModuleType,
    notes: dict[str, dict[str, Any]],
    attachments: set[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Corpus projection, a pure function of the note texts and admitted attachments. One build step asks for it
    several times (the export itself and the input fingerprint before and after it), and each pass costs minutes
    on the site host, so the result for the last inputs is reused; callers only read it."""
    global _PROJECTED
    inputs = ({path: note["text"] for path, note in notes.items()}, frozenset(attachments))
    if _PROJECTED is not None and _PROJECTED[0] is core and _PROJECTED[1] == inputs:
        return _PROJECTED[2]
    result = _project_corpus(core, notes, attachments)
    _PROJECTED = (core, inputs, result)
    return result


_PROJECTED: tuple[ModuleType, tuple[dict[str, str], frozenset[str]], Any] | None = None


def _project_corpus(
    core: ModuleType,
    notes: dict[str, dict[str, Any]],
    attachments: set[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    active = dict(notes)
    anchors = {
        path: set(note["candidate_anchors"]) for path, note in active.items()
    }
    while active:
        targets = _target_map(active, attachments, anchors)
        projections: dict[str, dict[str, Any]] = {}
        rejected: set[str] = set()
        for path, note in active.items():
            projection = core.project_document(path, note["text"], targets)
            if _unsafe_projection(projection):
                rejected.add(path)
            else:
                projections[path] = projection
        if rejected:
            for path in rejected:
                active.pop(path, None)
                anchors.pop(path, None)
            continue

        projected_anchors = {
            path: _visible_anchors(projection)
            for path, projection in projections.items()
        }
        if projected_anchors != anchors:
            anchors = projected_anchors
            continue

        metadata: dict[str, dict[str, Any]] = {}
        for path, note in active.items():
            try:
                projected = core.project_metadata(path, note["metadata"], targets)
            except core.KnowledgeError:
                rejected.add(path)
                continue
            if not isinstance(projected, dict):
                rejected.add(path)
                continue
            note["projected_metadata"] = projected
            metadata[path] = projected
        if rejected:
            for path in rejected:
                active.pop(path, None)
                anchors.pop(path, None)
            continue

        projected_targets = _target_map(active, attachments, anchors)
        if projected_targets != targets:
            continue
        return projections, metadata
    raise RuntimeError(f"eligible {core.ACE_PATHS['home']} with type=index is required")


def published_assets(
    projections: dict[str, dict[str, Any]], assets: set[str]
) -> set[str]:
    """Admitted images and attachments that an exported note embeds or links; nothing else is published."""
    return {
        target
        for projection in projections.values()
        for target in [*projection["assets"], *(link["target"] for link in projection["links"])]
        if target in assets
    }


def _prepare_output(output_root: Path, vault_root: Path) -> None:
    if (
        output_root == vault_root
        or output_root in vault_root.parents
        or vault_root in output_root.parents
    ):
        raise RuntimeError("vault and output must be separate trees")
    if output_root == Path(output_root.anchor):
        raise RuntimeError("refusing to replace a filesystem root")
    if output_root.is_symlink():
        raise RuntimeError("output directory cannot be a symlink")
    if output_root.exists():
        if not output_root.is_dir():
            raise RuntimeError("output path is not a directory")
        shutil.rmtree(output_root)
    output_root.mkdir(parents=True)


def _rewrite_home_links(core: ModuleType, source_path: str, body: str, targets: dict[str, Any]) -> str:
    """Point admitted links at the exported root without changing vault identities."""
    environment = {"_knowledge_projection": True}
    tokens = core._PROJECTION_MARKDOWN.parse(body, environment)
    lines = core._line_starts(body)
    edits: dict[tuple[int, int], str] = {}

    def destination(value: str) -> str | None:
        if value.startswith("#"):
            return None
        allowed, path, anchor = core._projection_destination(source_path, value, targets)
        if not allowed or path != core.ACE_PATHS["home"]:
            return None
        return "index.md" + (f"#{anchor}" if anchor else "")

    def replace_url(raw: str, value: str, replacement: str) -> str | None:
        matches = list(re.finditer(r"\]\([ \t]*(?:<([^>\n]+)>|([^\s)]+))", raw))
        matching = [match for match in matches if unquote(html.unescape(match.group(1) or match.group(2))) == unquote(html.unescape(value))]
        if len(matching) != 1:
            return None
        match = matching[0]
        start, end = match.span(1 if match.group(1) is not None else 2)
        return raw[:start] + replacement + raw[end:]

    pending_references: set[str] = set()
    for token in tokens:
        if token.type != "inline" or not token.map:
            continue
        first, last = core._char_range_for_token(body, lines, token.map[0], token.map[1])
        for child in token.children or []:
            if child.type not in {"knowledge_wiki", "link_open"}:
                continue
            value = child.attrGet("target" if child.type == "knowledge_wiki" else "href")
            replacement = destination(value or "")
            if replacement is None:
                continue
            span = core._projection_source_span(token.content, child.meta.get("knowledge_span"), body[first:last], first)
            if span is None:
                raise RuntimeError("Home link source span is unavailable")
            start, end = span
            raw = body[start:end]
            if child.type == "knowledge_wiki":
                embed = raw.startswith("![[")
                inner = raw[3 if embed else 2:-2]
                original, separator, label = inner.partition("|")
                suffix = "|" + (label if separator else original)
                rewritten = ("![[" if embed else "[[") + replacement + suffix + "]]"
            else:
                rewritten = replace_url(raw, value, replacement)
                if rewritten is None:
                    pending_references.add(unquote(html.unescape(value)))
                    continue
            edits[(start, end)] = rewritten

    rewritten_definitions: set[str] = set()
    for definition in list(environment.get("references", {}).values()) + environment.get("duplicate_refs", []):
        replacement = destination(definition["href"])
        if replacement is None:
            continue
        start, end = core._char_range_for_token(body, lines, *definition["map"])
        raw = body[start:end]
        match = re.search(r"(?m)^[ \t]{0,3}\[[^\]\n]+\]:[ \t]*(?:<([^>\n]+)>|([^\s]+))", raw)
        if match is None or unquote(html.unescape(match.group(1) or match.group(2))) != unquote(html.unescape(definition["href"])):
            raise RuntimeError("Home reference definition source is unavailable")
        left, right = match.span(1 if match.group(1) is not None else 2)
        edits[(start, end)] = raw[:left] + replacement + raw[right:]
        rewritten_definitions.add(unquote(html.unescape(definition["href"])))
    if not pending_references <= rewritten_definitions:
        raise RuntimeError("Home reference definition is unavailable")
    for (start, end), replacement in sorted(edits.items(), reverse=True):
        body = body[:start] + replacement + body[end:]
    return body


def _write_note(
    core: ModuleType,
    output_root: Path,
    source_path: str,
    metadata: dict[str, Any],
    projection: dict[str, Any],
    targets: dict[str, Any],
) -> None:
    rendered_metadata = dict(metadata)
    if source_path == core.ACE_PATHS["home"] and not isinstance(
        rendered_metadata.get("title"), str
    ):
        rendered_metadata["title"] = "Home"
    yaml = core.yaml.safe_dump(
        rendered_metadata,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=10000,
    ).rstrip("\n") if rendered_metadata else ""  # no frontmatter: an empty block, not YAML "{}"
    body = "".join(section["text"] for section in projection["sections"])
    body = _rewrite_home_links(core, source_path, body, targets)
    destination = "index.md" if source_path == core.ACE_PATHS["home"] else source_path
    target = output_root.joinpath(*PurePosixPath(destination).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(f"---\n{yaml}\n---\n{body}".encode("utf-8"))


def _copy_attachment(vault_root: Path, output_root: Path, relative: str) -> None:
    source = vault_root.joinpath(*PurePosixPath(relative).parts)
    if source.is_symlink() or not source.is_file():
        return
    target = output_root.joinpath(*PurePosixPath(relative).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target, follow_symlinks=False)


def export(vault_root: Path, core_path: Path, output_root: Path) -> None:
    if (
        not vault_root.is_absolute()
        or not core_path.is_absolute()
        or not output_root.is_absolute()
    ):
        raise RuntimeError("vault, Core, and output paths must be absolute")
    vault_root = vault_root.resolve(strict=True)
    core_path = core_path.resolve(strict=True)
    if output_root.is_symlink():
        raise RuntimeError("output directory cannot be a symlink")
    output_root = output_root.resolve()
    if not vault_root.is_dir() or not core_path.is_file():
        raise RuntimeError("vault directory or Core module is unavailable")
    _prepare_output(output_root, vault_root)

    core = _load_core(core_path)
    notes, images, excluded_attachments = _read_vault(core, vault_root)
    projections, metadata = _project_notes(core, notes, images)
    if core.ACE_PATHS["home"] not in projections:
        raise RuntimeError(f"eligible {core.ACE_PATHS['home']} with type=index is required")
    admitted_images = published_assets(projections, images)
    projection_targets = _target_map(
        {path: notes[path] for path in projections}, admitted_images,
        {path: _visible_anchors(projection) for path, projection in projections.items()},
    )
    excluded_attachments.extend(
        (path, "attachment-not-embedded") for path in images - admitted_images
    )
    for path in sorted(projections):
        _write_note(core, output_root, path, metadata[path], projections[path], projection_targets)
    for path, reason in sorted(excluded_attachments):
        print(f"excluded attachment {path}: {reason}", file=sys.stderr)
    for path in sorted(admitted_images):
        _copy_attachment(vault_root, output_root, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", required=True, type=Path)
    parser.add_argument("--core", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    if (
        not args.vault.is_absolute()
        or not args.core.is_absolute()
        or not args.output.is_absolute()
    ):
        parser.error("--vault, --core, and --output must be absolute paths")
    try:
        export(args.vault, args.core, args.output)
    except Exception as exc:
        print(f"site export failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
