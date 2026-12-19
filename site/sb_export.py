#!/usr/bin/env python3
"""Build and independently inspect a SilverBullet space from prepped Core output."""

from __future__ import annotations

import argparse
import datetime
import email.utils
import hashlib
import html
import json
import os
import posixpath
import re
import sys
import unicodedata
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

import yaml

ASSET_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".pdf": "application/pdf", ".txt": "text/plain",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
LIBRARY_MANIFEST = Path(__file__).resolve().parent / "sb/library-manifest.txt"  # SilverBullet 3.0.1 bundled Library paths
LIBRARY_TEXT: str | None = None  # set by a loader that pinned the manifest bytes (ops/sb-publish.py)


def _library_text() -> str:
    return LIBRARY_TEXT if LIBRARY_TEXT is not None else LIBRARY_MANIFEST.read_text(encoding="utf-8")
WIKI = re.compile(r"(!?)\[\[([^\]\n]+)\]\]")
# Core projection emits inline links and may retain reference definitions.
MD_LINK = re.compile(r"(!?)\[([^\]\n]*)\]\(\s*(<[^>\n]*>|[^\s)]+)(?:\s+([\"'][^\n]*?[\"']))?\s*\)")
MD_DEFINITION = re.compile(r"(?m)^(\s{0,3}\[[^\]\n]+\]:\s*)(<[^>\n]*>|\S+)([^\n]*)$")
INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`)[^\n]*?(?<!`)\1(?!`)")
RUN = re.compile(r"(`{3,}|~{3,})(.*)$")
LIST_ITEM = re.compile(r" *(?:[-*+]|\d{1,9}[.)])[ \t]+")  # any depth: the innermost item sets the content column
HTML_TAG = re.compile(r"<\s*/?\s*[a-zA-Z][a-zA-Z0-9:-]*(?=[\s/>])[^>]*>|<!--|<![A-Za-z]|<\?")
SAFE_TAG = re.compile(r"<\s*/?\s*(?:br|sup|sub)\s*/?\s*>", re.I)
# Checked only on link targets: plain prose such as "xrp_data:" is not a link.
UNSAFE_SCHEME = re.compile(r"(?:javascript|data|vbscript)\s*:", re.I)
AUTOLINK = re.compile(r"<([A-Za-z][A-Za-z0-9+.-]*:[^>\s]*)>")
FORBIDDEN_FENCES = {"space-lua", "space-style", "space-config", "template", "query"}


class ExportError(ValueError):
    pass


class UniqueLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if not isinstance(key, str) or key in result:
            raise ExportError("frontmatter keys must be unique strings")
        result[key] = loader.construct_object(value_node)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _frontmatter(text: str, name: str) -> tuple[dict, str, int]:
    if not re.match(r"\A---\s*\n", text):
        return {}, text, 0
    end = re.search(r"(?m)^---\s*$", text[text.find("\n") + 1:])
    if not end:
        raise ExportError(f"{name}:1: unclosed frontmatter")
    start = text.find("\n") + 1
    end_start, end_end = start + end.start(), start + end.end()
    try:
        metadata = yaml.load(text[start:end_start], Loader=UniqueLoader)
    except (yaml.YAMLError, ExportError) as exc:
        raise ExportError(f"{name}:1: invalid frontmatter: {exc}") from exc
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise ExportError(f"{name}:1: frontmatter must be a mapping")
    body_start = end_end + (text[end_end:end_end + 1] == "\n")
    return metadata, text[body_start:], text[:body_start].count("\n")


def _public_fields(metadata: dict, name: str) -> dict:
    public = {}
    if "title" in metadata:
        if not isinstance(metadata["title"], str):
            raise ExportError(f"{name}:1: title must be a string")
        public["title"] = metadata["title"]
    if "tags" in metadata:
        tags = metadata["tags"]
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            raise ExportError(f"{name}:1: tags must be a list of strings")
        public["tags"] = tags
    return public


def _code_segments(body: str, name: str = "note", offset: int = 0):
    """Yield text, inline code, and fenced code using shared fence boundaries."""
    def inline_segments(text):
        start = 0
        for match in INLINE_CODE.finditer(text):
            yield "text", text[start:match.start()]
            yield "inline", match.group()
            start = match.end()
        yield "text", text[start:]

    start = 0
    position = 0
    fence_start = None
    fence = None          # opening marker of the open fence
    fence_indent = 0      # column of the open fence's marker
    fence_item = 0        # content column of the list item holding the open fence; 0 at top level
    items = []            # content columns of open list items, innermost last
    item_indent = 0
    previous_blank = True
    for number, line in enumerate(body.splitlines(keepends=True), offset + 1):
        bare = line.rstrip("\r\n")
        indent = len(bare) - len(bare.lstrip(" "))
        stripped = bare.lstrip(" ")
        run = RUN.match(stripped)
        if fence is not None:
            # Inside a fence opened in a list item, a non-blank line dedented below the item ends the item and so
            # (CommonMark) the fence: this scanner cannot place that boundary safely, so the note fails closed.
            if fence_item and bare.strip() and indent < fence_item:
                raise ExportError(f"{name}:{number}: fence inside a list item ends with the item; close it explicitly")
            if run and run.group(1)[0] == fence[0] and len(run.group(1)) >= len(fence) and not run.group(2).strip(" \t") \
                    and fence_item <= indent <= fence_item + 3:
                yield "fence", body[fence_start:position + len(line)]
                start = position + len(line)
                fence = None
            position += len(line)
            previous_blank = not bare.strip()
            continue
        quoted = stripped.lstrip("> \t-*+0123456789.)")
        if stripped.startswith(">") and RUN.match(quoted) and not (RUN.match(quoted).group(1)[0] == "`" and "`" in RUN.match(quoted).group(2)):
            raise ExportError(f"{name}:{number}: unsupported fence")   # fences inside blockquotes are not tracked
        if bare.strip():
            # Maintain the stack of open list items' content columns. A non-blank line closes every item whose
            # content column it does not reach (after a blank line, or when it starts a sibling/parent item).
            listed = LIST_ITEM.match(bare)
            if listed or previous_blank:
                while items and indent < items[-1]:
                    items.pop()
            if listed:
                items.append(len(listed.group(0)))
                rest = bare[items[-1]:].lstrip("> \t-*+0123456789.)")
                if RUN.match(rest) and not (RUN.match(rest).group(1)[0] == "`" and "`" in RUN.match(rest).group(2)):
                    raise ExportError(f"{name}:{number}: unsupported fence")   # fence on the list marker line
        item_indent = items[-1] if items else 0
        if run and not (run.group(1)[0] == "`" and "`" in run.group(2)):
            if items and indent <= 3 and indent < items[0]:
                items.clear()   # a fence below the outermost item's content column interrupts the list (CommonMark)
                item_indent = 0
            elif items and not (item_indent <= indent <= item_indent + 3):
                # inside a list but not at the innermost item's content column: the owning item is ambiguous
                raise ExportError(f"{name}:{number}: fence position inside a list is ambiguous; indent it to its item")
            if not items and indent > 3:
                run = None   # indented code block line, not a fence
        if run and not (run.group(1)[0] == "`" and "`" in run.group(2)):
            yield from inline_segments(body[start:position])
            fence_start = position
            fence = run.group(1)
            fence_indent = indent
            fence_item = item_indent
        previous_blank = not bare.strip()
        position += len(line)
    if fence is not None:
        yield "fence", body[fence_start:]
    else:
        yield from inline_segments(body[start:])


def _strip_comments(body: str, name: str, offset: int = 0) -> str:
    # Comment delimiters inside code are literal, even while a comment is open.
    result = []
    in_comment = False

    def strip(text: str) -> str:
        nonlocal in_comment
        parts = text.split("%%")
        output = []
        for i, part in enumerate(parts):
            if i:
                in_comment = not in_comment
            output.append("\n" * part.count("\n") if in_comment else part)
        return "".join(output)

    for kind, text in _code_segments(body, name, offset):
        if kind == "text":
            result.append(strip(text))
        else:
            result.append("\n" * text.count("\n") if in_comment else text)
    return "".join(result)


def _escape_html(body: str) -> str:
    """Render raw HTML outside code as literal text; inert tags and autolinks stay."""
    def escape(text: str) -> str:
        def tag(match):
            value = match.group()
            return value if SAFE_TAG.fullmatch(value) or AUTOLINK.fullmatch(value) else "&lt;" + value[1:]
        # Every `<` that does not open an inert tag or a complete autolink becomes text.
        return re.sub(r"<[^<>\n]*>|<", tag, text)
    return _outside_code(body, escape)


def _body_violations(body: str, name: str, offset: int = 0) -> list[str]:
    violations = []
    masked = []
    number = offset + 1
    for kind, text in _code_segments(body, name, offset):
        if kind == "fence":
            info = RUN.match(text.splitlines()[0].lstrip(" ")).group(2).strip().split(maxsplit=1)
            if info and info[0].lower() in FORBIDDEN_FENCES:
                violations.append(f"{name}:{number}: forbidden fence")
        masked.append(text if kind == "text" else re.sub(r"[^\n]", " ", text))
        number += text.count("\n")
    for number, line in enumerate("".join(masked).splitlines(), offset + 1):
        targets = [m.group(3) for m in MD_LINK.finditer(line)]
        targets += [m.group(2) for m in MD_DEFINITION.finditer(line)]
        targets += AUTOLINK.findall(line)
        for target in targets:
            decoded = html.unescape(target.strip("<>"))
            for _ in range(3):
                decoded = unquote(decoded)
            decoded = re.sub(r"[\x00-\x20]+", "", decoded)
            if UNSAFE_SCHEME.match(decoded):
                violations.append(f"{name}:{number}: forbidden URL scheme")
                break
        # Markdown renders entity-escaped `&lt;` as text, so only literal `<` can open a tag.
        for tag in HTML_TAG.finditer(AUTOLINK.sub("", line)):
            if not SAFE_TAG.fullmatch(tag.group()):
                violations.append(f"{name}:{number}: forbidden HTML")
    return violations


def _key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _validate_path(path: str, library: set[str], *, generated: bool = False, nested_index: bool = False) -> None:
    parts = PurePosixPath(path).parts
    if not path or path.startswith("/") or "\\" in path or any(p in {".", ".."} for p in path.split("/")):
        raise ExportError(f"invalid path: {path}")
    folded = _key(path)
    if folded in library or _key(parts[0]) == "library":
        raise ExportError(f"library collision: {path}")
    if any(_key(part) in {"config.md", "settings.md"} for part in parts):
        raise ExportError(f"reserved path: {path}")
    if _key(parts[-1]) == "index.md" and path != "index.md" and not (nested_index and len(parts) > 1):
        raise ExportError(f"reserved index path: {path}")
    if folded == "adjacency.md" and not generated:
        raise ExportError(f"reserved generated path: {path}")


def _inventory(root: Path) -> dict[str, Path]:
    if root.is_symlink() or not root.is_dir():
        raise ExportError(f"not a real directory: {root}")
    files = {}
    seen = {}
    for directory, dirs, names in os.walk(root, followlinks=False):
        for name in dirs + names:
            item = Path(directory) / name
            relative = item.relative_to(root).as_posix()
            if item.is_symlink():
                raise ExportError(f"symlink: {relative}")
            normalized = _key(relative)
            if normalized in seen:
                raise ExportError(f"path collision: {seen[normalized]} and {relative}")
            seen[normalized] = relative
            if item.is_file():
                files[relative] = item
            elif not item.is_dir():
                raise ExportError(f"unsupported filesystem entry: {relative}")
    return files


def _resolve(raw: str, source: str, lookup: dict[str, str]) -> str | None:
    value = html.unescape(unquote(raw.strip().strip("<>")))
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or not parsed.path:
        return None
    path = parsed.path
    if "\\" in path:
        raise ExportError(f"{source}: path traversal: {raw}")
    if path.startswith("/.fs/"):
        path = path[5:]
    elif path.startswith("/"):
        path = path[1:]
    candidates = [path, str(PurePosixPath(source).parent / path)]
    if any(part == ".." for part in path.split("/")):
        # Relative `..` links are fine when they resolve inside the tree; escaping the root is rejected.
        resolved = posixpath.normpath(str(PurePosixPath(source).parent / path))
        if resolved == ".." or resolved.startswith("../"):
            raise ExportError(f"{source}: path traversal: {raw}")
        candidates = [resolved]
    if not PurePosixPath(path).suffix:
        candidates += [p + ".md" for p in candidates]
    for candidate in candidates:
        candidate = candidate.removeprefix("./")
        if _key(candidate) in lookup:
            return lookup[_key(candidate)]
    if "/" not in path:
        matches = sorted({target for key, target in lookup.items() if PurePosixPath(key).name in {_key(path), _key(path + ".md")}})
        if len(matches) > 1:
            raise ExportError(f"{source}: ambiguous target: {raw}")
        if matches:
            return matches[0]
    return None


def _asset_url(path: str, raw: str) -> str:
    parsed = urlsplit(html.unescape(unquote(raw.strip().strip("<>"))))
    return "/.fs/" + quote(path, safe="/") + ("?" + parsed.query if parsed.query else "") + ("#" + parsed.fragment if parsed.fragment else "")


def _note_url(path: str, raw: str) -> str:
    parsed = urlsplit(html.unescape(unquote(raw.strip().strip("<>"))))
    return "/" + quote(path[:-3], safe="/") + ("?" + parsed.query if parsed.query else "") + ("#" + parsed.fragment if parsed.fragment else "")


def _outside_code(body: str, transform) -> str:
    return "".join(transform(text) if kind == "text" else text for kind, text in _code_segments(body))


def _rewrite(body: str, name: str, lookup: dict[str, str], notes: dict[str, str], assets: set[str], edges: set[tuple[str, str, str, str]]) -> tuple[str, set[str]]:
    def wiki(match):
        embed, inner = match.groups()
        target, sep, label = inner.partition("|")
        target = target.strip()
        resolved = name if target.startswith("#") else _resolve(target.split("#", 1)[0], name, lookup)
        if resolved in assets:
            assets_used.add(resolved)
            return f"{'!' if embed else ''}[{label if sep else PurePosixPath(resolved).name}]({_asset_url(resolved, target)})"
        if resolved in notes:
            fragment = ("#" + target.split("#", 1)[1]) if "#" in target else ""
            edges.add((notes[name], notes[resolved], fragment, label if sep else ""))
            return f"{embed}[[{notes[resolved][:-3]}{fragment}{('|' + label) if sep else ''}]]"
        return label if sep else target

    assets_used: set[str] = set()
    body = _outside_code(body, lambda text: WIKI.sub(wiki, text))

    def link(match):
        embed, label, raw, title = match.groups()
        resolved = _resolve(raw, name, lookup)
        if resolved in assets:
            assets_used.add(resolved)
            return f"{embed}[{label}]({_asset_url(resolved, raw)}{(' ' + title) if title else ''})"
        if resolved in notes:
            target = _note_url(notes[resolved], raw)
            return f"{embed}[{label}]({target}{(' ' + title) if title else ''})"
        return match.group()

    body = _outside_code(body, lambda text: MD_LINK.sub(link, text))

    references = set()
    def collect_references(text):
        for match in re.finditer(r"!?\[([^\]\n]+)\](?:\[([^\]\n]*)\])?", MD_DEFINITION.sub("", text)):
            references.add(" ".join((match.group(2) or match.group(1)).split()).casefold())
        return text
    _outside_code(body, collect_references)

    def definition(match):
        prefix, raw, suffix = match.groups()
        label = prefix.strip().split("]", 1)[0][1:]
        if " ".join(label.split()).casefold() not in references:
            return match.group()
        resolved = _resolve(raw, name, lookup)
        if resolved in assets:
            assets_used.add(resolved)
            return prefix + _asset_url(resolved, raw) + suffix
        if resolved in notes:
            return prefix + _note_url(notes[resolved], raw) + suffix
        return match.group()

    body = _outside_code(body, lambda text: MD_DEFINITION.sub(definition, text))
    return body, assets_used


def _mime(path: str) -> str:
    return "text/markdown" if path.endswith(".md") else ASSET_MIME[Path(path).suffix.lower()]


def _manifest(files: dict[str, bytes]) -> dict:
    return {path: {"sha256": hashlib.sha256(data).hexdigest(), "mime": _mime(path)} for path, data in sorted(files.items())}


TAG = re.compile(r"[\w\-/]+")


def _tag_pages(output: dict[str, bytes], tags_by_page: dict[str, list[str]], library: set[str]) -> None:
    """One `tags/<tag>.md` per public frontmatter tag (nested `a/b` tags nest) plus a `tags.md` index.

    Quartz also made pages for inline `#words` in prose (Korean particles, Slack ids); those are not
    tags and get no page.
    """
    members: dict[str, set[str]] = {}
    for page, tags in tags_by_page.items():
        for tag in tags:
            tag = tag.strip().lstrip("#")
            if tag and TAG.fullmatch(tag) and ".." not in tag and not tag.startswith("/") and not tag.endswith("/"):
                members.setdefault(tag, set()).add(page[:-3])
    for tag, pages in sorted(members.items()):
        path = f"tags/{tag}.md"
        _validate_path(path, library, generated=True)
        if path in output:
            raise ExportError(f"output collision: {path}")
        body = "\n".join(f"- [[{p}]]" for p in sorted(pages))
        output[path] = f"---\ntitle: {json.dumps('#' + tag, ensure_ascii=False)}\n---\n# #{tag}\n\n{body}\n".encode("utf-8")
    index = "\n".join(f"- [[tags/{t}|#{t}]] ({len(p)})" for t, p in sorted(members.items()))
    if "tags.md" in output:
        raise ExportError("output collision: tags.md")
    output["tags.md"] = f"---\ntitle: \"Tags\"\n---\n# Tags\n\n{index}\n".encode("utf-8")


def _quartz_slug(page: str) -> str:
    """Quartz URL path for a page path without `.md`; mirrors Quartz `sluggify` in util/path.ts."""
    return "/".join(
        re.sub(r"\s", "-", segment).replace("&", "-and-").replace("%", "-percent").replace("?", "").replace("#", "")
        for segment in page.split("/")
    )


def _quartz_redirects(output: dict[str, bytes]) -> str:
    """nginx map of Quartz-era URLs to SilverBullet page URLs (both URI-decoded, as nginx `$uri`).

    Covers folder `/<dir>/` URLs and pages whose Quartz slug differs from the SilverBullet name.
    """
    def quoted(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    entries: dict[str, str] = {}
    for path in sorted(output):
        if not path.endswith(".md") or path == "index.md":
            continue
        page = path[:-3]
        target = "/" + page
        slug = "/" + _quartz_slug(page)
        if slug != target:
            entries[slug] = target
        entries[slug + "/"] = target
    lines = ["map $uri $sb_redirect {", "  default \"\";"]
    lines += [f"  {quoted(old)} {quoted(new)};" for old, new in sorted(entries.items()) if old != new]
    lines.append("}")
    return "\n".join(lines) + "\n"


def _folder_pages(output: dict[str, bytes], library: set[str]) -> None:
    """Give every folder a page `<dir>.md` (Quartz served folder listings at `/<dir>/`).

    An existing `<dir>.md` (from a prepped `<dir>/index.md`) gets the listing appended; otherwise a
    listing page is generated. Listings contain only already-exported notes and subfolders.
    """
    folders: dict[str, tuple[set[str], set[str]]] = {}
    for path in sorted(output):
        if not path.endswith(".md"):
            continue
        parts = PurePosixPath(path).parts
        for depth in range(1, len(parts)):
            folder = "/".join(parts[:depth])
            notes, subdirs = folders.setdefault(folder, (set(), set()))
            if depth == len(parts) - 1:
                notes.add(path[:-3])
            else:
                subdirs.add("/".join(parts[:depth + 1]))
    for folder, (notes, subdirs) in sorted(folders.items()):
        page = folder + ".md"
        _validate_path(page, library, generated=True)
        listing = [f"- [[{d}|{PurePosixPath(d).name}/]]" for d in sorted(subdirs)]
        listing += [f"- [[{n}|{PurePosixPath(n).name}]]" for n in sorted(notes) if n not in subdirs]
        section = "\n".join(["", "## 목록", "", *listing, ""])
        if page in output:
            output[page] = output[page].rstrip(b"\n") + ("\n" + section).encode("utf-8")
        else:
            title = json.dumps(PurePosixPath(folder).name, ensure_ascii=False)
            output[page] = (f"---\ntitle: {title}\n---\n# {PurePosixPath(folder).name}\n{section}").encode("utf-8")


BRAND_DIR = Path(__file__).resolve().parent / "brand"
BRAND_FILES = ("favicon.ico", "icon.png", "apple-touch-icon.png", "og-image.png")
WEB_FILES = frozenset((*BRAND_FILES, "index.xml", "nav.json"))
FEED_LIMIT = 10  # Quartz rssLimit default
# Reader sections over the ACE layout (was site/quartz/quartz/site.ts SECTIONS); a section is listed only when the
# export holds notes under it. Header order and footer order match the Quartz site.
SECTIONS = (
    ("Atlas/Notes", "위키"), ("Atlas/Sources", "리서치"), ("Atlas/Sources/career", "커리어"), ("Atlas/Maps", "허브"),
    ("Efforts/On", "프로젝트"), ("Calendar/Daily", "데일리"), ("Efforts/Ongoing", "영역"), ("Efforts/Simmering", "준비 중"),
    ("Calendar/Weekly", "위클리"), ("Efforts/Sleeping", "아카이브"),
)
OPERATIONS = (("/usage/", "AI 사용"), ("/health/", "시스템 상태"), ("/tags", "태그"))


def _nav(output: dict[str, bytes]) -> dict:
    present = [(d, label) for d, label in SECTIONS if any(p.startswith(d + "/") for p in output)]
    sections = [{"href": "/" + quote(d, safe="/"), "label": label} for d, label in present]
    return {"header": sections + [{"href": h, "label": l} for h, l in OPERATIONS], "footer": sections}


def _home_label(text: str) -> str:
    # Labels are public titles or headings, not trusted Markdown or HTML.
    text = html.escape(text, quote=False).replace("%", "&#37;")
    text = text.replace("[", "&#91;").replace("]", "&#93;").replace("|", "&#124;")
    return re.sub(r"([\\`*_])", r"\\\1", " ".join(text.split()))


def _home_date(path: str) -> str:
    parts = PurePosixPath(path).parts
    for part in (PurePosixPath(path).stem, *reversed(parts[:-1])):
        match = re.search(r"(?<!\d)(20\d{2})[-_]?(\d{2})[-_]?(\d{2})(?!\d)", part)
        if match:
            year, month, day = match.groups()
        else:
            match = re.search(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)", part)
            if not match:
                continue
            year, month, day = "20" + match[1], match[2], match[3]
        try:
            return datetime.date(int(year), int(month), int(day)).isoformat()
        except ValueError:
            continue
    return ""


def _home(output: dict[str, bytes], note_paths: dict[str, str]) -> None:
    if "index.md" not in output or not any(
        path.startswith(("Atlas/Notes/", "Atlas/Sources/", "Atlas/Maps/")) for path in note_paths.values()
    ):
        return
    pages = {path: _frontmatter(output[path].decode("utf-8"), path)[:2] for path in note_paths.values()}
    folder_indexes = {target for source, target in note_paths.items()
                      if "/" in source and _key(PurePosixPath(source).name) == "index.md"}

    def title(path: str) -> str:
        return pages[path][0].get("title") or PurePosixPath(path).stem

    def link(path: str, label: str, fragment: str = "") -> str:
        return f"[[{path[:-3]}{fragment}|{_home_label(label)}]]"

    def safe_path(path: str) -> bool:
        return "%%" not in path and not any(char in path for char in "[]|#<>\n\r")

    home_metadata, home_body, _ = _frontmatter(output["index.md"].decode("utf-8"), "index.md")
    hubs = []
    home_links = "".join(text if kind == "text" else " " for kind, text in _code_segments(home_body))
    for match in WIKI.finditer(home_links):
        path = match.group(2).split("|", 1)[0].split("#", 1)[0] + ".md"
        if path.startswith("Atlas/Maps/") and path in pages and safe_path(path) and path not in hubs:
            hubs.append(path)

    research = [p for p in pages if p.startswith("Atlas/Sources/") and not p.startswith("Atlas/Sources/career/")
                and p not in folder_indexes and safe_path(p)]
    research.sort(key=lambda p: (title(p).casefold(), p))
    research.sort(key=_home_date, reverse=True)
    updates = []
    for path, (_metadata, body) in pages.items():
        if not path.startswith("Atlas/Notes/") or not safe_path(path):
            continue
        visible = "".join(re.sub(r"[^\n]", " ", text) if kind == "fence" else text
                          for kind, text in _code_segments(body))
        headings = []
        for line in visible.splitlines():
            match = re.match(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", line)
            if match:
                headings.append((len(match[1]), match[2]))
        for i, (depth, heading) in enumerate(headings):
            match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}) 업데이트", heading)
            if match and depth == 2:
                headline = headings[i + 1][1] if i + 1 < len(headings) and headings[i + 1][0] > depth else ""
                updates.append((match[1], path, heading, headline))
    updates.sort(key=lambda item: (title(item[1]).casefold(), item[1]))
    updates.sort(key=lambda item: item[0], reverse=True)

    lines = ["# 크립토 · AI · 개발 리서치와 위키 노트", "", "## 허브", ""]
    lines += ["- " + link(p, re.sub(r"\s*MOC$", "", title(p))) for p in hubs]
    lines += ["", "## 최신 리서치", ""]
    lines += [f"- {_home_date(p)} {link(p, title(p))}".replace("-  [[", "- [[") for p in research[:13]]
    wiki = [p for p in pages if p.startswith("Atlas/Notes/") and p not in folder_indexes and safe_path(p)]
    domains = sorted({p.split("/")[2] for p in wiki if len(p.split("/")) > 3})
    if domains:
        lines += ["", "## 주제별 위키", ""]
        for domain in domains:
            members = [p for p in wiki if p.startswith(f"Atlas/Notes/{domain}/")]
            lines.append(f"- [[Atlas/Notes/{domain}|{_home_label(domain)}]] ({len(members)})")
    lines += ["", "## 위키 업데이트", ""]
    for date, path, heading, headline in updates[:6]:
        lines.append(f"- {date} {link(path, title(path), '#' + heading)}" +
                     (f" : {_home_label(headline)}" if headline else ""))
    dailies = [p for p in pages if re.fullmatch(r"Calendar/Daily/\d{2}-\d{2}/\d{6}\.md", p)]
    if dailies:
        latest = max(dailies, key=lambda p: PurePosixPath(p).stem)
        lines += ["", "## 오늘의 데일리", "", f"- {_home_date(latest)} {link(latest, title(latest))}"]
    lines += ["", "## 전체 둘러보기", ""]
    for directory, label in SECTIONS:
        count = sum(1 for path in pages if path not in folder_indexes and path.startswith(directory + "/") and
                    not any(path.startswith(other + "/") for other, _ in SECTIONS
                            if other.startswith(directory + "/")))
        if count:
            lines.append(f"- [[{directory}|{label}]] ({count})")
    lines += ["", "## 운영", ""]
    lines += [f"- [{label}]({href})" for href, label in OPERATIONS]
    dashboard = "\n".join(lines) + "\n"

    # Core's generated Home consists solely of these two link lists. Keep arbitrary authored homes intact.
    generated_home = re.fullmatch(
        r"\s*(?:# Home\s+)?## 도메인\s+(?:- \[\[Atlas/Maps/[^\[\]\n|]+\|[^\[\]\n]+\]\][ \t]*\n\s*)*"
        r"## 전체 목록\s+(?:- (?:\[\[[^\[\]\n|]+(?:\|[^\[\]\n]+)?\]\]|Wiki)[ \t]*(?:\n\s*|\Z))*",
        home_body,
    )
    fields = yaml.safe_dump(home_metadata, allow_unicode=True, sort_keys=False).rstrip() if home_metadata else ""
    output["index.md"] = (f"---\n{fields}\n---\n" + dashboard + ("\n" + home_body if not generated_home else "")).encode("utf-8")


def _display_date(value) -> str | None:
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()[:10]
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        return value.strip()
    return None


def _feed(notes: dict, note_paths: dict[str, str], dates: dict[str, str | None], base_url: str) -> str:
    """RSS of the newest dated public notes: title, link and date only (no body text)."""
    dated = sorted(((d, p) for p, d in dates.items() if d), reverse=True)[:FEED_LIMIT]
    items = []
    for date, path in dated:
        page = note_paths[path][:-3]
        title = notes[path][0].get("title") or PurePosixPath(page).name
        when = email.utils.format_datetime(datetime.datetime.fromisoformat(date).replace(tzinfo=datetime.timezone.utc))
        link = f"{base_url}/{quote(page, safe='/')}"
        items.append(f"<item><title>{html.escape(title)}</title><link>{html.escape(link)}</link><guid>{html.escape(link)}</guid><pubDate>{when}</pubDate></item>")
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<rss version=\"2.0\"><channel><title>Seoyu</title>"
            f"<link>{html.escape(base_url)}</link><description>Recent notes</description>{''.join(items)}</channel></rss>\n")


def export(src: Path, out: Path, base_url: str = "https://oci.example") -> None:
    src, out = Path(src), Path(out)
    if out.exists() or out.is_symlink():
        raise ExportError("output must be a fresh, nonexistent directory")
    src_real, out_real = src.resolve(), out.resolve()
    if src_real == out_real or src_real in out_real.parents or out_real in src_real.parents:
        raise ExportError("input and output must be separate trees")
    library = {_key(line.strip()) for line in _library_text().splitlines() if line.strip()}
    inputs = _inventory(src)
    notes = {}
    display_dates: dict[str, str | None] = {}  # consumed for feed ordering only, never serialized
    note_paths: dict[str, str] = {}
    assets = {p for p in inputs if Path(p).suffix.lower() in ASSET_MIME}
    for path, source in inputs.items():
        if not path.endswith(".md"):
            continue
        metadata, body, offset = _frontmatter(source.read_text(encoding="utf-8"), path)
        if metadata.get("draft") is True or (isinstance(metadata.get("draft"), str) and metadata["draft"].strip().lower() == "true"):
            continue
        _validate_path(path, library, nested_index=True)
        output_path = path
        if _key(PurePosixPath(path).name) == "index.md" and "/" in path:
            output_path = str(PurePosixPath(path).parent) + ".md"
        _validate_path(output_path, library)
        public = _public_fields(metadata, path)
        body = _escape_html(_strip_comments(body, path, offset))
        problems = _body_violations(body, path, offset)
        if problems:
            raise ExportError(problems[0])
        notes[path] = (public, body)
        display_dates[path] = _display_date(metadata.get("date"))
        note_paths[path] = output_path
    output_keys: dict[str, str] = {}
    for path, output_path in note_paths.items():
        key = _key(output_path)
        if key in output_keys:
            raise ExportError(f"output collision: {output_keys[key]} and {path}")
        output_keys[key] = path
    lookup = {_key(path): path for path in set(notes) | assets}
    for path, output_path in note_paths.items():
        key = _key(output_path)
        if key in lookup and lookup[key] != path:
            raise ExportError(f"output collision: {lookup[key]} and {path}")
        lookup[key] = path
    edges: set[tuple[str, str, str, str]] = set()
    used: set[str] = set()
    output: dict[str, bytes] = {}
    for path, (metadata, body) in sorted(notes.items()):
        body, referenced = _rewrite(body, path, lookup, note_paths, assets, edges)
        used.update(referenced)
        fields = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).rstrip() if metadata else ""
        output[note_paths[path]] = (f"---\n{fields}\n---\n{body}").encode("utf-8")
    for path in sorted(used):
        _validate_path(path, library)
        output[path] = inputs[path].read_bytes()
    _tag_pages(output, {note_paths[p]: m.get("tags", []) for p, (m, _b) in notes.items()}, library)
    _folder_pages(output, library)
    original_home = output.get("index.md")
    _home(output, note_paths)
    if output.get("index.md") != original_home:
        edges = {edge for edge in edges if edge[0] != "index.md"}
        home_body = _frontmatter(output["index.md"].decode("utf-8"), "index.md")[1]
        output_lookup = {_key(path): path for path in output if path.endswith(".md")}
        def collect_home_links(text):
            for match in WIKI.finditer(text):
                target, sep, label = match.group(2).partition("|")
                target_path, fragment_sep, fragment = target.partition("#")
                # Home links are generated wiki page names (exported path without .md): match them canonically,
                # so a dotted name like `Software_3.0` is not mistaken for a file with an extension.
                dest = (output_lookup.get(_key(target_path + ".md")) or _resolve(target_path, "index.md", output_lookup)) \
                    if target_path else "index.md"
                if dest:
                    edges.add(("index.md", dest, ("#" + fragment) if fragment_sep else "", label if sep else ""))
            return text
        _outside_code(home_body, collect_home_links)
    lines = ["---", 'title: "Adjacency"', "---", "# Adjacency", ""]
    for path in sorted(note_paths.values()):
        target = path[:-3]
        lines += [f"## [[{target}]]", "", "Outgoing:"]
        lines += [f"- [[{dest[:-3]}{fragment}{('|' + label) if label else ''}]]" for source, dest, fragment, label in sorted(edges) if source == path] or ["- None"]
        lines += ["", "Incoming:"]
        lines += [f"- [[{source[:-3]}]]" + (f" via [[{dest[:-3]}{fragment}{('|' + label) if label else ''}]]" if fragment or label else "") for source, dest, fragment, label in sorted(edges) if dest == path] or ["- None"]
        lines.append("")
    output["adjacency.md"] = ("\n".join(lines) + "\n").encode("utf-8")
    manifest = _manifest(output)
    redirects = _quartz_redirects(output)
    out.mkdir(parents=True)
    space = out / "space"
    space.mkdir()
    for path, payload in output.items():
        destination = space / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
    (out / "redirects.map.conf").write_text(redirects, encoding="utf-8")
    web = out / "web"
    web.mkdir()
    (web / "index.xml").write_text(_feed(notes, note_paths, display_dates, base_url), encoding="utf-8")
    (web / "nav.json").write_text(json.dumps(_nav(output), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for name in BRAND_FILES:
        (web / name).write_bytes((BRAND_DIR / name).read_bytes())
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def check(space_dir: Path, manifest: dict) -> list[str]:
    violations = []
    try:
        files = _inventory(Path(space_dir))
    except (ExportError, OSError) as exc:
        return [str(exc)]
    if not isinstance(manifest, dict):
        return ["manifest must be an object"]
    for missing in sorted(set(manifest) - set(files)):
        violations.append(f"missing: {missing}")
    for extra in sorted(set(files) - set(manifest)):
        violations.append(f"extra: {extra}")
    library = {_key(line.strip()) for line in _library_text().splitlines() if line.strip()}
    for path, file in sorted(files.items()):
        try:
            _validate_path(path, library, generated=path == "adjacency.md")
            data = file.read_bytes()
            actual = {"sha256": hashlib.sha256(data).hexdigest(), "mime": _mime(path)}
            if manifest.get(path) != actual:
                violations.append(f"manifest mismatch: {path}")
            if path.endswith(".md"):
                metadata, body, offset = _frontmatter(data.decode("utf-8"), path)
                if set(metadata) - {"title", "tags"}:
                    violations.append(f"{path}: forbidden frontmatter keys")
                _public_fields(metadata, path)
                violations.extend(_body_violations(body, path, offset))
                if "%%" in "".join(text if kind == "text" else " " for kind, text in _code_segments(body)):
                    violations.append(f"{path}: comment marker")
        except (ExportError, OSError, UnicodeError, KeyError) as exc:
            violations.append(f"{path}: {exc}")
    return violations


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    build = sub.add_parser("export")
    build.add_argument("src", type=Path)
    build.add_argument("out", type=Path)
    inspect = sub.add_parser("check")
    inspect.add_argument("out", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "export":
            export(args.src, args.out)
        else:
            manifest = json.loads((args.out / "manifest.json").read_text(encoding="utf-8"))
            errors = check(args.out / "space", manifest)
            if errors:
                print("\n".join(errors), file=sys.stderr)
                return 1
    except (ExportError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
