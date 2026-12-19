"""Render a checked Vault export as static reader pages."""

import datetime
import hashlib
import html
from html.parser import HTMLParser
import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

from markdown_it import MarkdownIt


WIKI_LINK = re.compile(r"(!?)\[\[([^\]\n]+)\]\]")
ALLOWED_SCHEMES = {"http", "https", "mailto"}
DISPLAY_PATH_LABELS = {
    "Atlas/Notes": "Wiki",
    "Atlas/Sources": "Research",
    "Atlas/Sources/career": "Career",
    "Atlas/Maps": "Hubs",
    "Efforts/On": "Projects",
    "Calendar/Daily": "Daily",
    "Efforts/Ongoing": "Ongoing",
    "Efforts/Simmering": "Someday",
    "Calendar/Weekly": "Weekly",
    "Efforts/Sleeping": "Archive",
}
HOME_HEADINGS = {
    "허브": "Hubs",
    "최신 리서치": "Latest research",
    "주제별 위키": "Wiki topics",
    "위키 업데이트": "Wiki updates",
    "오늘의 데일리": "Today's daily",
    "전체 둘러보기": "Browse all",
    "운영": "Operations",
}
HOME_OPERATION_LABELS = {"/usage/": "AI usage", "/health/": "Health"}
MONTH_ABBREVIATIONS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                       "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MONTH_NAMES = ("January", "February", "March", "April", "May", "June",
               "July", "August", "September", "October", "November", "December")
BLOCK_TAGS = {
    "address", "article", "blockquote", "br", "dd", "div", "dl", "dt", "fieldset",
    "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "hr", "li", "main", "ol", "p", "pre", "section", "table", "tr", "ul",
}


@dataclass(slots=True)
class _Page:
    relative_path: str
    title: str
    url: str
    path: str
    body: str
    tokens: list
    metadata: dict = field(default_factory=dict)
    display_title: str | None = None
    display_path: str | None = None
    generated_kind: str = ""
    folder_listing: bool = False
    anchors: set[str] = field(default_factory=set)
    source_hosts: list[str] = field(default_factory=list)
    rendered: str = ""
    search_text: str = ""
    backlinks: set[str] = field(default_factory=set)

    def record(self) -> dict[str, str]:
        record = {"title": self.title, "url": self.url, "path": self.path}
        if self.display_title and self.display_title != self.title:
            record["displayTitle"] = self.display_title
        if self.display_path and self.display_path != self.path:
            record["displayPath"] = self.display_path
        return record


class _PlainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in BLOCK_TAGS:
            self.parts.append(" ")
        if tag == "img":
            alt = dict(attrs).get("alt")
            if alt:
                self.parts.append(alt)

    def handle_endtag(self, tag: str) -> None:
        if tag in BLOCK_TAGS:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _safe_link(value: str) -> bool:
    """Allow local links and a small set of non-executable external schemes."""
    decoded = unquote(value).strip()
    for _ in range(2):
        decoded = unquote(decoded)
    if any(ord(char) < 32 or ord(char) == 127 for char in decoded) or "\\" in decoded:
        return False
    parsed = urlsplit(decoded)
    if parsed.scheme:
        return parsed.scheme.casefold() in ALLOWED_SCHEMES
    return not decoded.startswith("//")


def _markdown() -> MarkdownIt:
    parser = MarkdownIt("default", {"html": False, "linkify": False, "typographer": False})
    parser.validateLink = _safe_link
    return parser


def _slug(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    value = re.sub(r"[^\w\-\s]", "", value, flags=re.UNICODE)
    return re.sub(r"-+", "-", re.sub(r"\s+", "-", value.strip())) or "section"


def _inline_text(tokens: list) -> str:
    parts: list[str] = []
    for token in tokens:
        if token.type in {"text", "code_inline", "html_inline"}:
            parts.append(token.content)
        elif token.type == "image":
            parts.append(token.attrGet("alt") or token.content)
        elif token.type in {"softbreak", "hardbreak"}:
            parts.append(" ")
    return "".join(parts)


def _set_heading_anchors(tokens: list) -> set[str]:
    used: set[str] = set()
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or index + 1 >= len(tokens):
            continue
        inline = tokens[index + 1]
        if inline.type != "inline":
            continue
        base = _slug(_inline_text(inline.children or []))
        anchor = base
        suffix = 1
        while anchor in used:
            anchor = f"{base}-{suffix}"
            suffix += 1
        used.add(anchor)
        token.attrSet("id", anchor)
    return used


def _markdown_label(value: str) -> str:
    return re.sub(r"([\\`*_{}\[\]()#+.!|>])", r"\\\1", value)


def _page_target(value: str, pages_by_path: dict[str, _Page]) -> _Page | None:
    path = unquote(value.strip()).strip("/")
    if path.endswith(".md"):
        path = path[:-3]
    if path in pages_by_path:
        return pages_by_path[path]
    if "/" not in path:
        matches = [page for name, page in pages_by_path.items() if PurePosixPath(name).name == path]
        if len(matches) == 1:
            return matches[0]
    return None


def _wiki_to_markdown(body: str, current: _Page, pages_by_path: dict[str, _Page], exporter) -> str:
    def replace(match: re.Match[str]) -> str:
        _embed, target = match.groups()
        path, separator, fragment = target.partition("#")
        label = ""
        if "|" in path:
            path, label = path.split("|", 1)
        elif separator and "|" in fragment:
            fragment, label = fragment.split("|", 1)
        target_page = current if not path.strip() else _page_target(path, pages_by_path)
        if target_page is None:
            return _markdown_label(label or target.strip())
        fragment_url = "#" + quote(_slug(unquote(fragment)), safe="-._~") if separator else ""
        href = target_page.url + fragment_url
        visible = label.strip() or (fragment.strip() if not path.strip() and separator else target_page.title)
        return f"[{_markdown_label(visible)}]({href})"

    return exporter._outside_code(body, lambda text: WIKI_LINK.sub(replace, text))


def _normalize_local_links(page: _Page, pages_by_url: dict[str, _Page]) -> None:
    for token in page.tokens:
        if token.type != "inline" or not token.children:
            continue
        for child in token.children:
            if child.type != "link_open":
                continue
            href = child.attrGet("href")
            if not href:
                continue
            parsed = urlsplit(href)
            if parsed.scheme or parsed.netloc:
                continue
            target_path = unquote(parsed.path or page.url)
            target_page = pages_by_url.get(target_path)
            if target_page is None:
                continue
            fragment = unquote(parsed.fragment)
            if fragment:
                normalized = _slug(fragment)
                if normalized in target_page.anchors:
                    fragment = normalized
            normalized_href = target_page.url
            if parsed.query:
                normalized_href += "?" + parsed.query
            if fragment:
                normalized_href += "#" + quote(fragment, safe="-._~")
            child.attrSet("href", normalized_href)


def _link_target(href: str, pages_by_url: dict[str, _Page]) -> _Page | None:
    parsed = urlsplit(href)
    if parsed.scheme or parsed.netloc or parsed.path.startswith("/.fs/"):
        return None
    path = unquote(parsed.path) if parsed.path else "/"
    return pages_by_url.get(path)


def _search_text(rendered: str) -> str:
    parser = _PlainText()
    parser.feed(rendered)
    parser.close()
    text = " ".join(" ".join(parser.parts).split())
    return unicodedata.normalize("NFKC", text).lower()


def _page_url(path: str) -> str:
    return "/" if path == "index" else "/" + quote(path, safe="/")


def _has_korean(value: str) -> bool:
    return any("\u1100" <= char <= "\u11ff" or "\u3130" <= char <= "\u318f" or
               "\uac00" <= char <= "\ud7af" for char in value)


def _path_prefixes(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:depth]) for depth in range(1, len(parts) + 1)]


def _folder_paths(paths: list[str]) -> set[str]:
    return {
        "/".join(parts[:depth])
        for path in paths
        for parts in [path.split("/")]
        for depth in range(1, len(parts))
        if "/".join(parts[:depth]) != "tags" and not "/".join(parts[:depth]).startswith("tags/")
    }


def _fallback_label(kind: str, occupied: set[str]) -> str:
    ordinal = 1
    while f"{kind} {ordinal}".casefold() in occupied:
        ordinal += 1
    label = f"{kind} {ordinal}"
    occupied.add(label.casefold())
    return label


def _allocate_path_labels(paths: set[str], kind: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    literal: set[str] = set()
    occupied: set[str] = set()
    pending: list[str] = []
    for path in sorted(paths):
        label = DISPLAY_PATH_LABELS.get(path)
        is_literal = False
        if label is None:
            segment = path.rsplit("/", 1)[-1]
            if segment.isascii() and segment:
                label = segment
                is_literal = True
        if label is None:
            pending.append(path)
            continue
        labels[path] = label
        occupied.add(label.casefold())
        if is_literal:
            literal.add(path)

    for path in pending:
        labels[path] = _fallback_label(kind, occupied)

    siblings: dict[tuple[str, str], list[str]] = {}
    for path, label in labels.items():
        parent = path.rpartition("/")[0]
        siblings.setdefault((parent, label.casefold()), []).append(path)
    for paths_with_same_label in siblings.values():
        if len(paths_with_same_label) < 2:
            continue
        keep = min(paths_with_same_label, key=lambda path: (path not in literal, path))
        for path in sorted(paths_with_same_label):
            if path != keep:
                labels[path] = _fallback_label(kind, occupied)
    return labels


def _has_folder_listing(body: str) -> bool:
    lines = body.splitlines()
    for index, line in enumerate(lines):
        if line.strip() != "## 목록":
            continue
        listing = [value.strip() for value in lines[index + 1:]]
        items = [value for value in listing if value]
        if items and all(re.fullmatch(r"- \[\[[^\]\n]+\]\]", value) for value in items):
            return True
    return False


def _is_generated_folder(page: _Page) -> bool:
    lines = [line.strip() for line in page.body.splitlines()]
    lines = [line for line in lines if line]
    name = PurePosixPath(page.path).name
    if lines and lines[0] == f"# {name}":
        lines = lines[1:]
    return bool(
        len(lines) >= 2
        and lines[0] == "## 목록"
        and all(re.fullmatch(r"- \[\[[^\]\n]+\]\]", line) for line in lines[1:])
    )


def _heading_ranges(tokens: list) -> list[tuple[int, int, int, str]]:
    headings: list[tuple[int, int, int, str]] = []
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or index + 1 >= len(tokens):
            continue
        level = int(token.tag[1:])
        inline = tokens[index + 1]
        text = _inline_text(inline.children or []) if inline.type == "inline" else ""
        end = len(tokens)
        for next_index in range(index + 1, len(tokens)):
            next_token = tokens[next_index]
            if next_token.type == "heading_open" and int(next_token.tag[1:]) <= level:
                end = next_index
                break
        headings.append((index, end, level, text))
    return headings


def _display_path(page: _Page, folder_labels: dict[str, str], tag_labels: dict[str, str]) -> str:
    if page.generated_kind == "home":
        return "Home"
    if page.path == "tags":
        return "Tags"
    if page.path == "adjacency":
        return "Link graph"
    if page.path.startswith("tags/"):
        return "/".join("Tags" if path == "tags" else tag_labels.get(path, path.rsplit("/", 1)[-1])
                        for path in _path_prefixes(page.path))
    if page.path in folder_labels:
        return "/".join(folder_labels.get(path, path.rsplit("/", 1)[-1])
                        for path in _path_prefixes(page.path))
    parts = page.path.split("/")
    parent_labels = [folder_labels.get(path, path.rsplit("/", 1)[-1])
                     for path in _path_prefixes("/".join(parts[:-1]))] if len(parts) > 1 else []
    return "/".join([*parent_labels, parts[-1]])


def _apply_display_aliases(pages: list[_Page], folder_labels: dict[str, str], tag_labels: dict[str, str]) -> None:
    for page in pages:
        if page.generated_kind == "home":
            page.display_title = "Vault"
        elif page.path == "tags":
            page.display_title = "Tags"
        elif page.path.startswith("tags/"):
            page.display_title = tag_labels.get(page.path)
        elif page.path == "adjacency":
            page.display_title = "Link graph"
        elif page.path in folder_labels:
            page.display_title = folder_labels[page.path]
        page.display_path = _display_path(page, folder_labels, tag_labels)
        if page.display_path == page.path:
            page.display_path = None

    duplicate_titles: dict[str, list[_Page]] = {}
    for page in pages:
        if page.display_title:
            duplicate_titles.setdefault(page.display_title.casefold(), []).append(page)
    for duplicates in duplicate_titles.values():
        if len(duplicates) < 2:
            continue
        for page in duplicates:
            parent = (page.display_path or page.path).rpartition("/")[0]
            if parent:
                page.display_title = f"{parent} / {page.display_title}"


def _replace_inline_text(inline, value: str) -> None:
    inline.content = value
    if not inline.children:
        return
    child = inline.children[0]
    child.type = "text"
    child.tag = ""
    child.nesting = 0
    child.content = value
    child.children = None
    inline.children[:] = [child]


def _localize_link_labels(tokens: list, pages_by_url: dict[str, _Page], folder_labels: dict[str, str],
                          operation_labels: dict[str, str] | None = None,
                          localize_folder_paths: bool = False) -> None:
    for token in tokens:
        if token.type != "inline" or not token.children:
            continue
        children = token.children
        index = 0
        while index < len(children):
            child = children[index]
            if child.type != "link_open":
                index += 1
                continue
            href = child.attrGet("href") or ""
            target = _link_target(href, pages_by_url)
            label = None
            if target is not None and target.display_title:
                if target.generated_kind or (localize_folder_paths and target.path in folder_labels):
                    label = target.display_title
            if label is None and operation_labels:
                label = operation_labels.get(href)
            end = next((position for position in range(index + 1, len(children))
                        if children[position].type == "link_close"), None)
            if label and end is not None and end > index + 1:
                text_token = next((inner for inner in children[index + 1:end]
                                   if inner.type in {"text", "code_inline"}), None)
                if text_token is not None:
                    text_token.type = "text"
                    text_token.tag = ""
                    text_token.nesting = 0
                    text_token.content = label
                    text_token.children = None
                    children[index + 1:end] = [text_token]
                    index += 2
                    continue
            index += 1


def _first_list(tokens: list, start: int, end: int) -> list:
    for index in range(start, end):
        if tokens[index].type != "bullet_list_open":
            continue
        depth = 0
        for finish in range(index, end):
            if tokens[finish].type == "bullet_list_open":
                depth += 1
            elif tokens[finish].type == "bullet_list_close":
                depth -= 1
                if depth == 0:
                    return tokens[index:finish + 1]
    return []


def _home_story_markup(tokens: list, heading_id: str, pages_by_url: dict[str, _Page],
                       folder_labels: dict[str, str]) -> str:
    heading = f'<h2 id="{html.escape(heading_id, quote=True)}">Latest research</h2><ul>'
    entries: list[str] = []
    for token in tokens:
        if token.type != "inline" or not token.children:
            continue
        children = token.children
        for index, child in enumerate(children):
            if child.type != "link_open":
                continue
            close = next((position for position in range(index + 1, len(children))
                          if children[position].type == "link_close"), None)
            if close is None:
                continue
            href = child.attrGet("href") or ""
            title = _inline_text(children[index + 1:close])
            if not title:
                continue
            prefix = "".join(value.content for value in children[:index] if value.type == "text")
            match = re.match(r"\s*(\d{4}-\d{2}-\d{2})", prefix)
            date_value = match.group(1) if match else ""
            if date_value:
                try:
                    day = datetime.date.fromisoformat(date_value)
                    date_label = f"{MONTH_ABBREVIATIONS[day.month - 1]} {day.day}"
                    time_markup = (f'<time datetime="{date_value}">{date_label}</time>')
                except ValueError:
                    date_value = ""
                    time_markup = "<time>Undated</time>"
            else:
                time_markup = "<time>Undated</time>"
            target = _link_target(href, pages_by_url)
            category = ""
            if target and target.path.startswith("Atlas/Sources/"):
                source_parts = target.path.split("/")
                topic_path = "/".join(source_parts[:3])
                topic = folder_labels.get(topic_path, source_parts[2]) if len(source_parts) > 3 else ""
                category = "Research" + (f" / {topic}" if topic else "")
            lang = ' lang="ko"' if _has_korean(title) else ""
            details = f"<b{lang}>{html.escape(title)}</b>"
            if category:
                details += f"<small>{html.escape(category)}</small>"
            entries.append(
                '<li><a class="story" href="' + html.escape(href, quote=True) + '">'
                + time_markup + f"<span>{details}</span></a></li>"
            )
            break
    if not entries:
        entries.append('<li><a href="#reader-directory-heading">No recent research</a></li>')
    return heading + "".join(entries) + "</ul>"


def _metadata_values(metadata: dict, key: str) -> list[str]:
    value = metadata.get(key)
    values = value if isinstance(value, list) else [value]
    return list(dict.fromkeys(
        item.strip() for item in values
        if isinstance(item, str) and item.strip()
    ))


def _research_date(page: _Page) -> datetime.date | None:
    parts = PurePosixPath(page.relative_path).parts
    for part in (PurePosixPath(page.relative_path).stem, *reversed(parts[:-1])):
        match = re.search(r"(?<!\d)(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)(?!\d)", part)
        if match:
            year, month, day = match.groups()
        else:
            match = re.search(r"(?<!\d)(\d{2})([01]\d)([0-3]\d)(?!\d)", part)
            if not match:
                continue
            year, month, day = "20" + match[1], match[2], match[3]
        try:
            return datetime.date(int(year), int(month), int(day))
        except ValueError:
            continue
    return None


def _labeled_source_hosts(tokens: list) -> list[str]:
    labels = re.compile(r"(?:^|[\s|,;])(?:URL|출처|원문|링크|Source)\s*[:：]?\s*$", re.IGNORECASE)
    allowed_labels = {"url", "출처", "원문", "링크", "source"}
    hosts: set[str] = set()
    plain_source = re.compile(r"(?:^|\s)(?:URL|출처|원문|링크|Source)\s*[:：]?\s+(https?://[^\s<>]+)", re.I)
    for token in tokens:
        if token.type != "inline" or not token.children:
            continue
        children = token.children
        for index, child in enumerate(children):
            if child.type == "text":
                for match in plain_source.finditer(child.content):
                    try:
                        host = urlsplit(match[1]).hostname
                    except ValueError:
                        continue
                    if host:
                        hosts.add(host.casefold())
            if child.type != "link_open":
                continue
            close = next((position for position in range(index + 1, len(children))
                          if children[position].type == "link_close"), None)
            if close is None:
                continue
            label = _inline_text(children[index + 1:close]).strip()
            prefix = _inline_text(children[:index]).rstrip()
            label_matches = label.rstrip(":：").strip().casefold() in allowed_labels
            if not label_matches and not labels.search(prefix):
                continue
            href = child.attrGet("href") or ""
            try:
                parsed = urlsplit(href)
                hostname = parsed.hostname
            except ValueError:
                continue
            if parsed.scheme.casefold() not in {"http", "https"} or not hostname:
                continue
            hosts.add(hostname.casefold())
    return sorted(hosts)


def _research_topics(page: _Page) -> list[str]:
    topics = []
    for tag in _metadata_values(page.metadata, "tags"):
        prefix, separator, _value = tag.partition("/")
        if separator and prefix.casefold() in {"source", "status", "user"}:
            continue
        topics.append(tag)
    if topics:
        return list(dict.fromkeys(topics))

    parts = page.path.split("/")
    topic = parts[2] if len(parts) > 3 else ""
    if topic and not re.fullmatch(r"(?:\d{2}|20\d{2})[-_]\d{2}", topic):
        return [topic]
    return []


def _research_archive_markup(pages: list[_Page], existing_anchors: set[str]) -> str:
    folder_paths = _folder_paths([page.path for page in pages])
    research_pages = [
        page for page in pages
        if page.path.startswith("Atlas/Sources/")
        and not page.path.startswith("Atlas/Sources/career/")
        and page.path != "Atlas/Sources/career"
        and page.path not in folder_paths
        and page.generated_kind != "folder"
        and not page.folder_listing
    ]
    if not research_pages:
        return ""

    rows = []
    topics: set[str] = set()
    sources: set[str] = set()
    for page in research_pages:
        topic_values = _research_topics(page)
        source_values = page.source_hosts
        topics.update(topic_values)
        sources.update(source_values)
        rows.append((page, _research_date(page), topic_values, source_values))

    rows.sort(key=lambda item: (
        item[1] is None,
        -(item[1].toordinal()) if item[1] else 0,
        item[0].title.casefold(),
        item[0].path,
    ))

    used_ids = set(existing_anchors)

    def unique_id(value: str) -> str:
        base = _slug(value)
        candidate = base
        suffix = 1
        while candidate in used_ids:
            candidate = f"{base}-{suffix}"
            suffix += 1
        used_ids.add(candidate)
        return candidate

    archive_id = unique_id("research-archive")
    pieces = [
        '<section class="research-archive" data-reader-research-archive '
        f'aria-labelledby="{archive_id}">',
        f'<h2 id="{archive_id}">Research archive</h2>',
    ]
    if topics or sources:
        pieces.append('<div class="research-archive-filters">')
        if topics:
            pieces.extend((
                '<label for="research-archive-topic">Topic</label>',
                '<select id="research-archive-topic" data-reader-research-topic-filter>',
                '<option value="">All topics</option>',
            ))
            for topic in sorted(topics, key=str.casefold):
                escaped = html.escape(topic, quote=True)
                pieces.append(f'<option value="{escaped}">{html.escape(topic)}</option>')
            pieces.append('</select>')
        if sources:
            pieces.extend((
                '<label for="research-archive-source">Source</label>',
                '<select id="research-archive-source" data-reader-research-source-filter>',
                '<option value="">All sources</option>',
            ))
            for source in sorted(sources, key=str.casefold):
                escaped = html.escape(source, quote=True)
                pieces.append(f'<option value="{escaped}">{html.escape(source)}</option>')
            pieces.append('</select>')
        pieces.extend(('</div>',
                       f'<p class="research-archive-status" aria-live="polite" data-reader-research-status>{len(rows)} research notes</p>'))

    grouped: dict[str, list[tuple[_Page, datetime.date | None, list[str], list[str]]]] = {}
    for row in rows:
        key = f"{row[1].year:04d}-{row[1].month:02d}" if row[1] else "undated"
        grouped.setdefault(key, []).append(row)
    group_keys = sorted((key for key in grouped if key != "undated"), reverse=True)
    if "undated" in grouped:
        group_keys.append("undated")

    for key in group_keys:
        group_id = unique_id("research-archive-" + key)
        label = "Undated" if key == "undated" else f"{MONTH_NAMES[int(key[5:]) - 1]} {key[:4]}"
        pieces.append(
            f'<section class="research-archive-month" data-reader-research-month '
            f'aria-labelledby="{group_id}"><h3 id="{group_id}">{label}</h3><ul>'
        )
        for page, day, topic_values, source_values in grouped[key]:
            date_markup = (
                f'<time datetime="{day.isoformat()}">{MONTH_ABBREVIATIONS[day.month - 1]} '
                f'{day.day}, {day.year}</time>'
                if day else "<time>Undated</time>"
            )
            metadata_parts = [f'<span><b>Date:</b> {date_markup}</span>']
            for label_text, values, field_name in (
                ("Topic", topic_values, "topic"), ("Source", source_values, "source")
            ):
                if not values:
                    continue
                value_markup_parts = []
                for value in values:
                    lang = ' lang="ko"' if _has_korean(value) else ""
                    value_markup_parts.append(
                        f'<span data-reader-research-{field_name}="{html.escape(value, quote=True)}"'
                        f'{lang}>{html.escape(value)}</span>'
                    )
                value_markup = ", ".join(value_markup_parts)
                metadata_parts.append(f'<span><b>{label_text}:</b> {value_markup}</span>')
            title_lang = ' lang="ko"' if _has_korean(page.title) else ""
            pieces.append(
                '<li data-reader-research-entry><article class="research-archive-entry">'
                f'<a href="{html.escape(page.url, quote=True)}"{title_lang}>'
                f'{html.escape(page.title)}</a>'
                f'<div class="research-archive-meta">{" ".join(metadata_parts)}</div>'
                '</article></li>'
            )
        pieces.append("</ul></section>")
    pieces.append("</section>")
    return "".join(pieces)


def _insert_after_h1(body: str, markup: str) -> str:
    match = re.search(r"</h1\s*>", body, re.IGNORECASE)
    if match is None:
        return markup + body
    return body[:match.end()] + markup + body[match.end():]


def _localized_render(page: _Page, parser: MarkdownIt, pages_by_url: dict[str, _Page],
                      folder_labels: dict[str, str]) -> str:
    headings = _heading_ranges(page.tokens)
    ranges_by_title = {(level, text): (start, end) for start, end, level, text in headings}
    home_research_heading = next(
        ((start, end) for start, end, level, text in headings
         if page.generated_kind == "home" and level == 2 and text == "최신 리서치"),
        None,
    )
    home_operations = next(
        ((start, end) for start, end, level, text in headings
         if page.generated_kind == "home" and level == 2 and text == "운영"),
        None,
    )
    home_dashboard_end = home_operations[1] if home_operations else len(page.tokens)
    home_story = ""
    if home_research_heading:
        start, end = home_research_heading
        heading_id = page.tokens[start].attrGet("id") or ""
        home_story = _home_story_markup(page.tokens[start:end], heading_id, pages_by_url, folder_labels)

    for start, end, level, text in headings:
        replacement = None
        if page.generated_kind == "home" and level == 2 and start < home_dashboard_end:
            replacement = HOME_HEADINGS.get(text)
        elif page.path.startswith("tags/") and page.generated_kind == "tags" and level == 1:
            replacement = page.display_title
        elif page.generated_kind == "adjacency" and level == 1:
            replacement = page.display_title
        elif page.generated_kind == "folder" and level == 1:
            replacement = page.display_title
        elif page.folder_listing and level == 2 and text == "목록":
            replacement = "Contents"
        if replacement:
            _replace_inline_text(page.tokens[start + 1], replacement)

    if page.generated_kind == "tags" or page.generated_kind == "adjacency":
        _localize_link_labels(page.tokens, pages_by_url, folder_labels)
    elif page.folder_listing:
        listing = ranges_by_title.get((2, "목록"))
        if listing:
            _localize_link_labels(page.tokens[listing[0]:listing[1]], pages_by_url, folder_labels,
                                  localize_folder_paths=True)
    elif page.generated_kind == "home":
        for title in ("허브", "주제별 위키", "전체 둘러보기", "운영"):
            section = next(
                ((start, end) for start, end, level, text in headings
                 if level == 2 and text == title and start < home_dashboard_end),
                None,
            )
            if section:
                section_list = _first_list(page.tokens, section[0], section[1])
                _localize_link_labels(section_list, pages_by_url, folder_labels,
                                      HOME_OPERATION_LABELS,
                                      localize_folder_paths=title in {"주제별 위키", "전체 둘러보기"})

    if not home_research_heading:
        return parser.renderer.render(page.tokens, parser.options, {})

    removed = set(range(*home_research_heading))
    anchor = ""
    for start, _, level, text in headings:
        if level == 1 and text == "크립토 · AI · 개발 리서치와 위키 노트" and start < home_research_heading[0]:
            # Only heading_open, inline, heading_close. Its section spans the entire dashboard.
            removed.update(range(start, start + 3))
            anchor = html.escape(page.tokens[start].attrGet("id"), quote=True)
            break
    remaining = [token for index, token in enumerate(page.tokens) if index not in removed]
    return home_story + (f'<span id="{anchor}"></span>' if anchor else '') + parser.renderer.render(remaining, parser.options, {})


def render(space: Path, dest: Path, exporter, ui) -> None:
    """Build hashed HTML pages and the precomputed search index from an exported space."""
    space, dest = Path(space), Path(dest)
    if dest.is_symlink() or not dest.is_dir():
        raise ValueError("destination must be an existing real directory")
    if any(dest.iterdir()):
        raise ValueError("destination must be empty")

    files = exporter._inventory(space)
    markdown_paths = sorted(path for path in files if path.endswith(".md"))
    pages_by_path: dict[str, _Page] = {}
    for relative in markdown_paths:
        source = files[relative]
        raw = source.read_text(encoding="utf-8")
        metadata, body, _offset = exporter._frontmatter(raw, relative)
        path = relative[:-3]
        title = metadata.get("title") or PurePosixPath(path).name
        page = _Page(relative, title, _page_url(path), path, body, [], metadata=metadata)
        pages_by_path[path] = page

    pages = list(pages_by_path.values())
    folder_paths = _folder_paths([page.path for page in pages])
    tag_paths = {
        prefix
        for page in pages
        if page.path.startswith("tags/")
        for prefix in _path_prefixes(page.path)
        if prefix.startswith("tags/")
    }
    for page in pages:
        page.folder_listing = (
            (page.path in folder_paths or page.path.startswith("tags/"))
            and _has_folder_listing(page.body)
        )
        if (
            page.path == "index"
            and re.search(r"(?m)^# 크립토 · AI · 개발 리서치와 위키 노트\s*$", page.body)
            and re.search(r"(?m)^## 최신 리서치\s*$", page.body)
        ):
            page.generated_kind = "home"
        elif page.path == "tags" or page.path.startswith("tags/"):
            page.generated_kind = "tags"
        elif page.path == "adjacency":
            page.generated_kind = "adjacency"
        elif page.path in folder_paths and _is_generated_folder(page):
            page.generated_kind = "folder"
    folder_labels = _allocate_path_labels(folder_paths, "Folder")
    tag_labels = _allocate_path_labels(tag_paths, "Tag")
    _apply_display_aliases(pages, folder_labels, tag_labels)
    pages_by_url = {unquote(urlsplit(page.url).path): page for page in pages}
    parser = _markdown()
    for page in pages:
        markdown = _wiki_to_markdown(page.body, page, pages_by_path, exporter)
        page.tokens = parser.parse(markdown)
        page.anchors = _set_heading_anchors(page.tokens)
        if page.path.startswith("Atlas/Sources/"):
            page.source_hosts = _labeled_source_hosts(page.tokens)

    for page in pages:
        _normalize_local_links(page, pages_by_url)
        page.rendered = parser.renderer.render(page.tokens, parser.options, {})
        page.search_text = _search_text(page.rendered)
        for token in page.tokens:
            if token.type != "inline" or not token.children:
                continue
            for child in token.children:
                if child.type != "link_open":
                    continue
                href = child.attrGet("href")
                target = _link_target(href, pages_by_url) if href else None
                if target is not None and target is not page and page.path != "adjacency":
                    target.backlinks.add(page.path)
        page.rendered = _localized_render(page, parser, pages_by_url, folder_labels)
        page.tokens.clear()

    for page in pages:
        if page.path == "Atlas/Sources":
            page.rendered = _insert_after_h1(
                page.rendered, _research_archive_markup(pages, page.anchors)
            )
        elif page.path == "Atlas/Notes":
            page.rendered = _insert_after_h1(
                page.rendered, '<p class="wiki-tags-link"><a href="/tags">Tags</a></p>'
            )

    page_records = [page.record() for page in pages]
    records_by_path = {record["path"]: record for record in page_records}
    ui.write_assets(dest)
    for page in pages:
        filename = hashlib.sha256(page.relative_path.encode("utf-8")).hexdigest() + ".html"
        backlinks = [pages_by_path[path].record() for path in sorted(page.backlinks)]
        if page.url == "/":
            related_records = page_records
        else:
            related_records = []
            parent_path = page.path.rpartition("/")[0]
            parent = records_by_path.get(parent_path) if parent_path else None
            current = records_by_path.get(page.path)
            if parent is not None:
                related_records.append(parent)
            if current is not None:
                related_records.append(current)
        page_title = page.display_title if page.generated_kind and page.display_title else page.title
        document = ui.page(page_title, page.url, page.rendered, related_records, backlinks)
        (dest / filename).write_text(document, encoding="utf-8")

    index = [
        {**page.record(), "text": page.search_text}
        for page in pages
    ]
    (dest / "search.json").write_text(
        json.dumps(index, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
