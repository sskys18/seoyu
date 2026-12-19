"""Render the static Seoyu Vault reader and self-contained journal reports."""

import html
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

BASE_URL = "https://oci.example"
READER_NAV = (
    ("/", "Home"),
    ("/Atlas/Notes", "Wiki"),
    ("/Atlas/Sources", "Research"),
    ("/usage/", "AI usage"),
    ("/health/", "System"),
)
_BAD_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_KOREAN = re.compile(r"[\uac00-\ud7a3]")
_HOME_H1 = re.compile(r"<h1\b[^>]*>.*?</h1\s*>", re.IGNORECASE | re.DOTALL)
_STYLE_END = re.compile(r"</style", re.IGNORECASE)


class _Page:
    __slots__ = (
        "title",
        "url",
        "path",
        "display_title",
        "display_path",
    )

    def __init__(
        self,
        title: str,
        url: str,
        path: str,
        display_title: str | None = None,
        display_path: str | None = None,
    ) -> None:
        self.title = title
        self.url = url
        self.path = path
        self.display_title = title if display_title is None else display_title
        self.display_path = path if display_path is None else display_path


class _Directory:
    __slots__ = ("children", "pages")

    def __init__(self) -> None:
        self.children: dict[str, "_Directory"] = {}
        self.pages: list[_Page] = []


def _local_url(value: object) -> str | None:
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        return None
    if "\\" in value or _CONTROL.search(value) or _BAD_PERCENT.search(value):
        return None
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment or not parsed.path:
        return None
    decoded = unquote(parsed.path)
    if decoded.startswith("//") or "\\" in decoded or _CONTROL.search(decoded):
        return None
    if any(part in {".", ".."} for part in decoded.split("/")):
        return None
    return value


def _export_href(value: object) -> str | None:
    """Accept an escaped root-relative export link, never an external destination."""
    if not isinstance(value, str) or not value or value.startswith("//"):
        return None
    if "\\" in value or _CONTROL.search(value) or _BAD_PERCENT.search(value):
        return None
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return None
    path = parsed.path
    if not path.startswith("/"):
        return None
    decoded = unquote(path)
    if decoded.startswith("//") or "\\" in decoded or _CONTROL.search(decoded):
        return None
    if any(part in {".", ".."} for part in decoded.split("/")):
        return None
    return value


def _page_record(value: object) -> _Page | None:
    if not isinstance(value, Mapping):
        return None
    title = value.get("title")
    path = value.get("path")
    url = _local_url(value.get("url"))
    display_title = value.get("displayTitle")
    display_path = value.get("displayPath")
    if not isinstance(title, str) or not isinstance(path, str) or url is None:
        return None
    if not isinstance(display_title, str) or not display_title.strip() or _CONTROL.search(display_title):
        display_title = None
    if not isinstance(display_path, str) or not display_path.strip() or _CONTROL.search(display_path):
        display_path = None
    if _CONTROL.search(title) or _CONTROL.search(path):
        return None
    if path.startswith("/") or "\\" in path or any(part in {".", ".."} for part in path.split("/")):
        return None
    if display_path and (
        display_path.startswith("/")
        or "\\" in display_path
        or any(part in {".", ".."} for part in display_path.split("/"))
    ):
        return None
    return _Page(
        title=title,
        url=url,
        path=path,
        display_title=display_title,
        display_path=display_path,
    )


def _records(values: Sequence[Mapping]) -> list[_Page]:
    records: list[_Page] = []
    seen: set[str] = set()
    for value in values:
        item = _page_record(value)
        if item is not None and item.url not in seen:
            records.append(item)
            seen.add(item.url)
    return records


def _esc(value: str) -> str:
    return html.escape(value, quote=True)


def _lang_attr(value: str) -> str:
    return ' lang="ko"' if _KOREAN.search(value) else ""


def _directory_tree(records: Sequence[_Page]) -> _Directory:
    root = _Directory()
    folders = {item.path.rpartition("/")[0] for item in records if "/" in item.path}
    for item in records:
        parts = [part for part in item.display_path.split("/") if part]
        if item.url == "/" or not parts or (len(parts) == 1 and item.path not in folders):
            root.children.setdefault("Other pages", _Directory()).pages.append(item)
            continue
        node = root
        for folder in (parts if item.path in folders else parts[:-1]):
            node = node.children.setdefault(folder, _Directory())
        node.pages.append(item)
    return root


def _directory_count(node: _Directory) -> int:
    return len(node.pages) + sum(_directory_count(child) for child in node.children.values())


def _directory_search_text(item: _Page) -> str:
    return " ".join((item.title, item.path, item.display_title, item.display_path))


def _directory_markup(node: _Directory) -> str:
    pieces = ['<ul class="reader-directory-list">']
    for item in sorted(
        node.pages,
        key=lambda page: (page.display_title.casefold(), page.display_path.casefold(), page.url),
    ):
        label = item.display_title or item.display_path or "Home"
        path_label = "Home" if item.url == "/" else item.display_path
        pieces.append(
            '<li class="reader-directory-entry" data-reader-entry '
            f'data-reader-search="{_esc(_directory_search_text(item))}">'
            f'<a href="{_esc(item.url)}" data-reader-link>'
            f'<span class="reader-directory-title"{_lang_attr(label)}>{_esc(label)}</span>'
            f'<span class="reader-directory-path"{_lang_attr(path_label)}>{_esc(path_label)}</span>'
            "</a></li>"
        )
    for name, child in sorted(node.children.items(), key=lambda pair: pair[0].casefold()):
        count = _directory_count(child)
        pieces.append(
            '<li class="reader-directory-folder">'
            '<details data-reader-group data-initial-open="false">'
            f'<summary><span{_lang_attr(name)}>{_esc(name)}</span>'
            f'<span class="reader-directory-count">{count:,}</span></summary>'
            f"{_directory_markup(child)}</details></li>"
        )
    pieces.append("</ul>")
    return "".join(pieces)


def _directory_section(records: Sequence[_Page]) -> str:
    count = len(records)
    tree = _directory_tree(records)
    if not records:
        contents = '<p class="reader-empty">No published pages. <a href="">Reload</a></p>'
    else:
        contents = _directory_markup(tree)
    return (
        '<section class="reader-directory" aria-labelledby="reader-directory-heading">'
        '<h2 id="reader-directory-heading">All pages</h2>'
        '<label class="reader-filter-label" for="reader-directory-filter">Filter by title or path</label>'
        '<div class="reader-filter-row">'
        '<input id="reader-directory-filter" type="search" autocomplete="off" '
        'placeholder="Find a page" data-reader-filter>'
        '<button class="reader-button reader-button-clear" type="button" data-reader-filter-clear>Clear</button>'
        "</div>"
        '<p class="reader-filter-status" aria-live="polite" data-reader-filter-status>'
        f"{count:,} pages</p>"
        f'<nav aria-label="All pages" data-reader-directory>{contents}</nav>'
        "</section>"
    )


def _navigation_label(href: str, slug: str) -> bool:
    clean_slug = unquote(slug).strip("/").casefold()
    if href == "/":
        return clean_slug in {"", "index"}
    if href == "/Atlas/Notes":
        return clean_slug == "atlas/notes" or clean_slug.startswith("atlas/notes/")
    if href == "/Atlas/Sources":
        return clean_slug == "atlas/sources" or clean_slug.startswith("atlas/sources/")
    if href == "/tags":
        return clean_slug == "tags" or clean_slug.startswith("tags/")
    if href == "/usage/":
        return clean_slug in {"usage", "usage/index"}
    if href == "/health/":
        return clean_slug in {"health", "health/index"}
    return False


def _navigation_links(links: object, slug: str) -> str:
    if not isinstance(links, Sequence) or isinstance(links, (str, bytes)):
        return ""
    rendered: list[str] = []
    for link in links:
        if not isinstance(link, Mapping):
            continue
        href = _export_href(link.get("href"))
        label = link.get("label")
        if href is None or not isinstance(label, str) or _CONTROL.search(label):
            continue
        current = ' aria-current="page"' if _navigation_label(href, slug) else ""
        rendered.append(
            f'<a href="{_esc(href)}"{current}{_lang_attr(label)}>{_esc(label)}</a>'
        )
    return "".join(rendered)


def _site_header(slug: str, nav_links: Sequence[tuple[str, str]] = READER_NAV) -> str:
    rendered_links: list[str] = []
    for href, label in nav_links:
        current = ' aria-current="page"' if _navigation_label(href, slug) else ""
        rendered_links.append(f'<a href="{_esc(href)}"{current}>{_esc(label)}</a>')
    links = "".join(rendered_links)
    return f"""<header class="site-header">
<div class="site-header-inner">
<a class="site-brand" href="/" aria-label="Seoyu home">
<svg viewBox="0 0 28 32" aria-hidden="true"><path fill="currentColor" d="M1 5 13 1v25L1 31zm15-4 11 5v25l-11-5z"></path><path stroke="var(--bg)" stroke-width="2" d="M18 8l7 3m-7 3 7 3"></path></svg>
<span>Seoyu</span></a>
<nav class="site-nav desktop-nav" aria-label="Primary navigation">{links}</nav>
<div class="site-header-actions">
<button class="reader-button" type="button" data-reader-search-open aria-haspopup="dialog">Search</button>
<button class="reader-button reader-button-quiet" type="button" data-reader-theme aria-label="Switch to dark theme" aria-pressed="false">Theme</button>
</div>
<nav class="site-nav mobile-nav" aria-label="Primary navigation">{links}</nav>
</div>
</header>"""


def _backlinks_section(
    backlinks: Sequence[Mapping], current: _Page, records: Sequence[_Page]
) -> str:
    pages = _records(backlinks)
    entries = "".join(
        '<li><a href="'
        + _esc(item.url)
        + '"'
        + _lang_attr(item.display_title)
        + ">"
        + _esc(item.display_title or item.display_path or "Untitled")
        + "</a>"
        + (f'<span class="reader-backlink-path">{_esc(item.display_path)}</span>' if item.display_path else "")
        + "</li>"
        for item in pages
    )
    if not entries:
        original_parts = [part for part in current.path.split("/") if part]
        parent_path = "/".join(original_parts[:-1])
        parent = next((item for item in records if item.path == parent_path), None) if parent_path else None
        parent_href = parent.url if parent is not None else "/"
        parent_label = parent.display_title if parent is not None else "Home"
        entries = (
            '<li class="reader-empty">No backlinks</li>'
            f'<li><a href="{_esc(parent_href)}">{_esc(parent_label)}</a></li>'
        )
    return (
        '<section class="reader-backlinks" aria-labelledby="reader-backlinks-heading">'
        f'<h2 id="reader-backlinks-heading">Backlinks <span>{len(pages)}</span></h2>'
        f'<ul>{entries}</ul></section>'
    )


def _breadcrumbs(current: _Page) -> str:
    source_parts = [part for part in current.path.split("/") if part]
    display_parts = [part for part in current.display_path.split("/") if part]
    if len(display_parts) != len(source_parts):
        display_parts = source_parts
    links = ['<li><a href="/">Home</a></li>'] if current.url != "/" else []
    for index, part in enumerate(source_parts):
        is_current = index == len(source_parts) - 1
        label = current.display_title if is_current else display_parts[index]
        if is_current:
            links.append(f'<li aria-current="page"{_lang_attr(label)}>{_esc(label)}</li>')
        else:
            parent_url = "/" + quote("/".join(source_parts[: index + 1]), safe="/")
            links.append(f'<li><a href="{_esc(parent_url)}"{_lang_attr(label)}>{_esc(label)}</a></li>')
    if not source_parts:
        links.append(f'<li aria-current="page"{_lang_attr(current.display_title)}>{_esc(current.display_title)}</li>')
    return '<nav class="reader-breadcrumbs" aria-label="Breadcrumb"><ol>' + "".join(links) + "</ol></nav>"


def _search_dialog() -> str:
    return """<dialog class="reader-search-dialog" data-reader-search-dialog aria-labelledby="reader-search-heading" aria-describedby="reader-search-status">
<div class="reader-search-panel">
<div class="reader-search-heading"><div><p class="reader-eyebrow">Search the Vault</p><h2 id="reader-search-heading">Search</h2></div><button class="reader-button reader-button-quiet" type="button" data-reader-search-close aria-label="Close search">Close</button></div>
<label class="reader-sr-only" for="reader-search-input">Search terms</label>
<input id="reader-search-input" class="reader-search-input" type="search" autocomplete="off" placeholder="Search titles, paths, and text" data-reader-search-input>
<p id="reader-search-status" class="reader-search-status" aria-live="polite" data-reader-search-status>Type to search</p>
<ol class="reader-search-results" data-reader-search-results></ol>
</div>
</dialog>"""


def _site_footer(report_sections: object = None) -> str:
    footer_links = ""
    if isinstance(report_sections, Mapping):
        footer_links = _navigation_links(report_sections.get("footer"), "")
    nav = (
        f'<nav class="site-footer-nav" aria-label="Footer navigation">{footer_links}</nav>'
        if isinstance(report_sections, Mapping)
        else ""
    )
    return f"""<footer class="site-footer"><a href="#reader-main">Back to top</a>{nav}</footer>"""


def _home_heading(body: str, title: str) -> tuple[str, str]:
    match = _HOME_H1.search(body)
    if match is None:
        return f"<h1>{_esc(title)}</h1>", body
    return match.group(0), body[: match.start()] + body[match.end() :]


def _report_sections_nav(sections: Mapping, slug: str) -> str:
    links = _navigation_links(sections.get("header"), slug)
    if not links:
        return ""
    return f'<nav class="site-section-nav" aria-label="Report sections">{links}</nav>'


def page(title: str, url: str, body: str, pages: list[dict], backlinks: list[dict]) -> str:
    """Return a complete English HTML document for a pre-rendered Vault page."""
    local_url = _local_url(url)
    if local_url is None:
        raise ValueError("page URL must be a local absolute path")
    if not isinstance(title, str) or not isinstance(body, str):
        raise TypeError("page title and rendered body must be strings")
    if _CONTROL.search(title):
        raise ValueError("page title contains control characters")

    records = _records(pages)
    current_path = "" if local_url == "/" else unquote(urlsplit(local_url).path).strip("/")
    current = next((item for item in records if item.url == local_url), None)
    if current is None:
        current = _Page(title=title, url=local_url, path=current_path)
    elif not current.title:
        current.title = title
    display_title = current.display_title
    slug = current_path or "index"
    canonical = BASE_URL + local_url
    description = f"{display_title} | Seoyu Vault"
    meta = f"""<meta name="description" content="{_esc(description)}">
<link rel="canonical" href="{_esc(canonical)}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Seoyu">
<meta property="og:title" content="{_esc(display_title)}">
<meta property="og:description" content="{_esc(description)}">
<meta property="og:url" content="{_esc(canonical)}">
<meta property="og:image" content="{_esc(BASE_URL + '/og-image.png')}">"""

    if local_url == "/":
        count = len(records)
        lead_heading, home_body = _home_heading(body, display_title)
        main_content = (
            f'<div class="lead">{lead_heading}'
            f'<p><a href="#reader-directory-heading">{count:,} published pages</a></p></div>'
            '<div class="reader-home-grid">'
            f"{_directory_section(records)}"
            f'<article class="reader-content ai-page" data-reader-content>{home_body}</article>'
            "</div>"
        )
    else:
        main_content = (
            '<div class="reading-grid">'
            f'<aside>{_breadcrumbs(current)}{_backlinks_section(backlinks, current, records)}</aside>'
            f'<article class="reader-content" data-reader-content>{body}</article></div>'
        )

    return f"""<!doctype html>
<html lang="en" data-reader="true">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#faf9f5">
<meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'">
<meta name="application-name" content="Seoyu">
{meta}
<link rel="stylesheet" href="/reader.css">
<script src="/reader.js" defer></script>
<title>{_esc(display_title)} | Seoyu</title>
</head>
<body data-slug="{_esc(slug)}">
<a class="reader-skip-link" href="#reader-main">Skip to content</a>
{_site_header(slug)}
<main id="reader-main" class="site-main">
{main_content}
</main>
{_site_footer()}
{_search_dialog()}
</body>
</html>
"""


def report(title: str, slug: str, style: str, body: str, sections: Mapping) -> str:
    """Wrap a dashboard in the same self-contained journal frame as the reader."""
    if not all(isinstance(value, str) for value in (title, slug, style, body)):
        raise TypeError("report title, slug, style, and body must be strings")
    if not isinstance(sections, Mapping):
        raise TypeError("report sections must be a navigation mapping")
    if _CONTROL.search(title) or _CONTROL.search(slug):
        raise ValueError("report title and slug must not contain control characters")

    section_nav = _report_sections_nav(sections, slug)
    safe_style = _STYLE_END.sub(lambda _: r"\3c /style", style)
    description = f"{title} | Seoyu"
    return f"""<!doctype html>
<html lang="en" data-reader="true">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#faf9f5">
<meta name="application-name" content="Seoyu">
<meta name="description" content="{_esc(description)}">
<title>{_esc(title)} | Seoyu</title>
<style>
{_READER_CSS}
{safe_style}
</style>
</head>
<body data-slug="{_esc(slug)}">
<a class="reader-skip-link" href="#reader-main">Skip to content</a>
{_site_header(slug)}
<main id="reader-main" class="site-main">
<article class="ai-page">{body}</article>
{section_nav}
</main>
{_site_footer(sections)}
{_search_dialog()}
<script>
{_READER_JS}
</script>
</body>
</html>
"""


def error_page(status: int) -> str:
    """Render an isolated static 404 or 503 page for the nginx error routes."""
    if status not in {404, 503}:
        raise ValueError("error page status must be 404 or 503")
    slug = str(status)
    if status == 404:
        title = "404 · Page not found"
        action = '<a class="reader-error-link" href="/">Home</a>'
        stylesheet = '<link rel="stylesheet" href="/reader.css">'
        csp = '<meta http-equiv="Content-Security-Policy" content="default-src \'self\'; script-src \'self\'; style-src \'self\'; img-src \'self\' data:; font-src \'self\'; connect-src \'self\'; object-src \'none\'; base-uri \'self\'; form-action \'self\'">'
        style = ""
    else:
        title = "503 · Vault unavailable"
        action = '<a class="reader-button" href="">Retry</a> <a class="reader-error-link" href="/health/">Health</a>'
        stylesheet = ""
        csp = ""
        style = """<style>
:root{color-scheme:light dark;--bg:#faf9f5;--text:#202321;--muted:#575c57;--primary:#174eaa;--control:#767970;--line:#d7d6cc;--rail:1080px;--edge:32px;font-family:system-ui,-apple-system,"Apple SD Gothic Neo","Malgun Gothic",sans-serif}
@media(prefers-color-scheme:dark){:root{--bg:#15181c;--text:#f6f4ed;--muted:#bfc4cb;--primary:#99bcff;--control:#959ca7;--line:#424851}}
.reader-error-link{display:inline-flex;align-items:center;min-height:44px}:focus-visible{outline:3px solid var(--primary);outline-offset:3px}@media(max-width:840px){:root{--edge:20px}}
</style>"""
    return f"""<!doctype html>
<html lang="en" data-reader="true">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#faf9f5">
<meta name="application-name" content="Seoyu">
{csp}
<title>{_esc(title)} | Seoyu</title>
{stylesheet}
{style}
</head>
<body data-slug="{slug}">
<a class="reader-skip-link" href="#reader-main">Skip to content</a>
<main id="reader-main" class="reader-error-main"><article class="ai-page reader-error">
<h1>{_esc(title)}</h1><div class="reader-error-actions">{action}</div>
</article></main>
</body>
</html>
"""


def write_assets(dest: Path) -> None:
    """Write the reader's self-hosted stylesheet and search behavior."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "reader.css").write_text(_READER_CSS, encoding="utf-8")
    (dest / "reader.js").write_text(_READER_JS, encoding="utf-8")


_READER_CSS = r"""/* Seoyu research journal */
:root {
  color-scheme: light dark;
  --bg: #faf9f5;
  --surface: #efede6;
  --text: #202321;
  --muted: #575c57;
  --primary: #174eaa;
  --control: #767970;
  --line: #d7d6cc;
  --danger: #ab2921;
  --warn: #80530c;
  --rail: 1080px;
  --edge: 32px;
  --s1: 8px;
  --s2: 12px;
  --s3: 24px;
  --s4: 40px;
  --small: .875rem;
  --body: 1rem;
  --brand: 1.625rem;
  --section: 1.75rem;
  --title: 4rem;
  --hit: 44px;
  --radius: 8px;
  --serif: Georgia, "Times New Roman", serif;
  --focus: var(--primary);
  --hover: var(--surface);
  --pressed: var(--text);
  --selected: var(--surface);
  --selected-ink: var(--primary);
  --disabled-fill: var(--surface);
  --disabled-text: var(--control);
  --disabled-edge: var(--line);
  --overlay: var(--text);
  --row: 4px;
  font-family: system-ui, -apple-system, "Apple SD Gothic Neo", "Malgun Gothic", sans-serif;
  font-synthesis: none;
  text-rendering: optimizeLegibility;
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --bg: #15181c;
  --surface: #22262d;
  --text: #f6f4ed;
  --muted: #bfc4cb;
  --primary: #99bcff;
  --control: #959ca7;
  --line: #424851;
  --danger: #ff9990;
  --warn: #ffc576;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;
    --bg: #15181c;
    --surface: #22262d;
    --text: #f6f4ed;
    --muted: #bfc4cb;
    --primary: #99bcff;
    --control: #959ca7;
    --line: #424851;
    --danger: #ff9990;
    --warn: #ffc576;
  }
}
* { box-sizing: border-box; }
html { min-width: 320px; scroll-behavior: auto; }
body {
  min-height: 100vh;
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font: 400 var(--body)/1.6 system-ui, -apple-system, "Apple SD Gothic Neo", "Malgun Gothic", sans-serif;
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}
a { color: var(--primary); text-underline-offset: .18em; text-decoration-thickness: .08em; }
a:hover { color: var(--primary); }
button, input { color: inherit; font: inherit; }
:focus-visible { outline: 3px solid var(--focus); outline-offset: 3px; }
::selection { color: var(--selected-ink); background: var(--selected); }
.site-header-inner, .site-main, .site-footer {
  width: min(var(--rail), calc(100% - 2 * var(--edge)));
  margin-inline: auto;
}
.site-header-inner { display: flex; align-items: center; gap: var(--s3); padding: var(--s3) 0; border-bottom: 2px solid var(--text); }
.site-brand {
  display: inline-flex;
  flex: 0 0 auto;
  align-items: center;
  gap: var(--s1);
  color: var(--text);
  font: 700 var(--brand)/1.1 var(--serif);
  letter-spacing: -.04em;
  text-decoration: none;
}
.site-brand svg { display: block; width: 28px; height: 32px; color: var(--primary); }
.site-nav { display: flex; flex-wrap: wrap; align-items: center; gap: var(--s3); min-width: 0; margin-right: auto; }
.mobile-nav { display: none; }
.site-nav a, .site-footer-nav a {
  display: inline-flex;
  align-items: center;
  min-height: var(--hit);
  color: var(--muted);
  font-size: var(--small);
  line-height: 1.5;
  text-decoration: none;
  white-space: normal;
}
.site-nav a[aria-current="page"] { border-bottom: 2px solid var(--primary); color: var(--primary); font-weight: 700; }
.site-nav a:hover, .site-footer-nav a:hover { color: var(--primary); }
.site-section-nav { display: flex; flex-wrap: wrap; gap: var(--s2); margin-top: var(--s4); padding-top: var(--s2); border-top: 1px solid var(--line); }
.site-section-nav a { display: inline-flex; align-items: center; min-height: var(--hit); color: var(--muted); font-size: var(--small); text-decoration: none; }
.site-section-nav a:hover { color: var(--primary); }
.site-header-actions { display: flex; align-items: center; gap: var(--s1); }
.reader-button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: var(--hit);
  padding: var(--s1) var(--s2);
  border: 1px solid var(--control);
  border-radius: var(--radius);
  background: var(--bg);
  color: var(--text);
  cursor: pointer;
  font-size: var(--small);
  line-height: 1.4;
  text-decoration: none;
}
.reader-button:hover { background: var(--hover); }
.reader-button:active { color: var(--pressed); text-decoration: underline; }
.reader-button-quiet { border-color: transparent; background: transparent; }
.reader-button-clear { min-width: 64px; }
.reader-button:disabled { border: 1px dashed var(--disabled-edge); background: var(--disabled-fill); color: var(--disabled-text); cursor: not-allowed; }
.reader-skip-link {
  position: absolute;
  z-index: 10;
  top: -100px;
  left: var(--edge);
  padding: var(--s1) var(--s2);
  background: var(--bg);
}
.reader-skip-link:focus { top: var(--s1); }
.site-main { min-width: 0; padding-bottom: var(--s4); }
.lead {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--s2);
  margin: var(--s4) 0 var(--s3);
  padding-bottom: var(--s3);
  border-bottom: 1px solid var(--line);
}
.lead h1 {
  margin: 0;
  color: var(--text);
  font: 400 var(--title)/1.1 var(--serif);
  letter-spacing: -.045em;
}
.lead p { margin: 0; color: var(--muted); font-size: var(--small); }
.lead p a { font: inherit; }
.reader-home-grid { display: grid; grid-template-columns: minmax(0, 38%) minmax(0, 1fr); gap: var(--s4); }
.reading-grid { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 68ch); gap: var(--s4); margin-top: var(--s4); }
.reading-grid aside { overflow-wrap: anywhere; }
.reader-directory { min-width: 0; padding-right: var(--s4); border-right: 1px solid var(--line); }
.reader-directory h2, .reader-backlinks h2 {
  margin: 0 0 var(--s2);
  font: 700 var(--section)/1.25 var(--serif);
  letter-spacing: -.02em;
}
.reader-filter-label { display: block; margin: var(--s2) 0 var(--s1); font-size: var(--small); }
.reader-filter-row { display: flex; align-items: center; gap: var(--s1); }
.reader-filter-row input, .reader-search-input {
  width: 100%;
  min-width: 0;
  min-height: var(--hit);
  padding: var(--s1) var(--s2);
  border: 1px solid var(--control);
  border-radius: var(--radius);
  background: var(--bg);
  font-size: var(--small);
}
.reader-filter-row input { flex: 1 1 0; }
.reader-filter-row input::placeholder, .reader-search-input::placeholder { color: var(--muted); opacity: 1; }
.reader-filter-status { margin: var(--s1) 0 var(--s2); color: var(--muted); font-size: var(--small); }
.reader-directory-list { margin: 0; padding: 0; list-style: none; }
.reader-directory-folder { border-top: 1px solid var(--line); }
.reader-directory-folder > details > summary {
  display: flex;
  align-items: center;
  gap: var(--s1);
  min-height: var(--hit);
  color: var(--primary);
  cursor: pointer;
  font-size: var(--small);
  font-weight: 700;
  list-style-position: inside;
  overflow-wrap: anywhere;
}
.reader-directory-folder > details > summary::marker { color: var(--primary); }
.reader-directory-count { margin-left: auto; color: var(--muted); font-weight: 400; }
.reader-directory-folder .reader-directory-list { margin-left: var(--s2); padding-left: var(--s2); border-left: 1px solid var(--line); }
.reader-directory-entry { border-top: 1px solid var(--line); }
.reader-directory-entry > a { display: grid; gap: 2px; min-height: var(--hit); padding: var(--s1) 0; color: var(--text); text-decoration: none; }
.reader-directory-entry > a:hover .reader-directory-title { color: var(--primary); text-decoration: underline; }
.reader-directory-title { font-size: var(--small); font-weight: 700; }
.reader-directory-path { color: var(--muted); font-size: var(--small); overflow-wrap: anywhere; }
.reader-directory-entry[hidden], .reader-directory-folder[hidden] { display: none; }
.reader-empty { color: var(--muted); font-size: var(--small); }
.reader-content { min-width: 0; overflow-wrap: anywhere; }
.reader-content > :first-child { margin-top: 0; }
.reader-content > :last-child { margin-bottom: 0; }
.reader-content h1, .reader-content h2, .reader-content h3, .reader-content h4 {
  color: var(--text);
  font-weight: 700;
  letter-spacing: -.02em;
  line-height: 1.35;
  scroll-margin-top: var(--s4);
}
.reader-content h1 { margin: .2rem 0 var(--s3); font: 400 var(--title)/1.1 var(--serif); letter-spacing: -.045em; }
.reader-content h2 { margin: var(--s4) 0 var(--s2); font: 700 var(--section)/1.25 var(--serif); letter-spacing: -.02em; }
.reader-content h3 { margin: var(--s3) 0 var(--s1); font: 700 var(--brand)/1.4 var(--serif); }
.reader-content h4 { margin: var(--s3) 0 var(--s1); font-size: 1rem; }
.reader-content p, .reader-content ul, .reader-content ol, .reader-content blockquote { margin-block: var(--s2); }
.reader-content li + li { margin-top: var(--s1); }
.reader-content blockquote { margin-inline: 0; padding: var(--s1) var(--s2); border-left: 3px solid var(--primary); background: var(--surface); color: var(--muted); }
.reader-content hr { height: 1px; margin: var(--s4) 0; border: 0; background: var(--line); }
.reader-content code, .reader-content pre { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: .88em; }
.reader-content :not(pre) > code { padding: .13em .35em; border: 1px solid var(--line); background: var(--surface); }
.reader-content pre { max-width: 100%; padding: var(--s2); overflow: auto; border: 1px solid var(--control); background: var(--surface); line-height: 1.5; }
.reader-content pre code { padding: 0; border: 0; background: none; }
.reader-content table { display: block; max-width: 100%; overflow-x: auto; border-collapse: collapse; }
.reader-content th, .reader-content td { padding: var(--s1) var(--s2); border-bottom: 1px solid var(--line); text-align: left; }
.reader-content th { font-weight: 700; }
.reader-content img { max-width: 100%; height: auto; }
.reader-content input[type="checkbox"] { accent-color: var(--primary); }
.research-archive { margin-top: var(--s4); }
.research-archive-filters { display: flex; align-items: center; flex-wrap: wrap; gap: var(--s1); max-width: 68ch; }
.research-archive-filters label { font-size: var(--small); }
.research-archive-filters select { flex: 1 1 12rem; min-width: 0; min-height: var(--hit); padding: var(--s1) var(--s2); border: 1px solid var(--control); border-radius: var(--radius); background: var(--bg); color: var(--text); font-size: var(--small); }
.research-archive-status, .research-archive-meta { color: var(--muted); font-size: var(--small); }
.research-archive-status { margin: var(--s1) 0 var(--s2); }
.research-archive-month[hidden], .research-archive-month [data-reader-research-entry][hidden] { display: none; }
.research-archive-month ul { margin: 0; padding: 0; list-style: none; }
.research-archive-entry { display: grid; gap: var(--s1); padding: var(--s2) 0; border-top: 1px solid var(--line); }
.research-archive-entry > a { color: var(--text); font-weight: 700; text-decoration: none; }
.research-archive-entry > a:hover { color: var(--primary); text-decoration: underline; }
.research-archive-meta { display: flex; flex-wrap: wrap; gap: var(--s1) var(--s2); }
.research-archive-meta b { color: var(--text); font-weight: 600; }
.wiki-tags-link { margin-top: var(--s3); }
.reader-breadcrumbs { margin: var(--s3) 0; color: var(--muted); font-size: var(--small); }
.reader-breadcrumbs ol { display: flex; flex-wrap: wrap; gap: var(--s1); margin: 0; padding: 0; list-style: none; }
.reader-breadcrumbs li:not(:last-child)::after { margin-left: var(--s1); color: var(--muted); content: "/"; }
.reader-breadcrumbs a { color: var(--muted); }
.reader-backlinks { margin-top: var(--s4); padding-top: var(--s3); border-top: 1px solid var(--line); }
.reader-backlinks h2 span { color: var(--muted); font: 400 var(--small)/1.5 system-ui, sans-serif; }
.reader-backlinks ul { display: grid; gap: var(--s1); margin: 0; padding: 0; list-style: none; }
.reader-backlinks li { display: grid; gap: 2px; }
.reader-backlink-path { color: var(--muted); font-size: var(--small); }
.site-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--s2);
  padding: var(--s2) 0 var(--s4);
  border-top: 1px solid var(--line);
  color: var(--muted);
  font-size: var(--small);
}
.site-footer > a { color: var(--primary); }
.site-footer-nav { display: flex; flex-wrap: wrap; gap: var(--s2); }
.reader-search-dialog {
  width: min(600px, calc(100% - 2 * var(--edge)));
  max-height: min(80vh, 680px);
  padding: 0;
  border: 1px solid var(--control);
  border-radius: var(--radius);
  background: var(--bg);
  color: var(--text);
}
.reader-search-dialog::backdrop { background: color-mix(in srgb, var(--overlay) 60%, transparent); }
.reader-search-panel { display: grid; gap: var(--s2); max-height: min(80vh, 680px); padding: var(--s3); overflow: auto; }
.reader-search-heading { display: flex; align-items: center; justify-content: space-between; gap: var(--s2); }
.reader-search-heading h2 { margin: 0; font: 700 var(--section)/1.25 var(--serif); }
.reader-eyebrow { margin: 0; color: var(--muted); font-size: var(--small); }
.reader-search-status { margin: 0; color: var(--muted); font-size: var(--small); }
.reader-search-results { display: grid; gap: var(--s1); margin: 0; padding: 0; list-style: none; }
.reader-search-results li a { display: grid; gap: 2px; min-height: var(--hit); padding: var(--s1) 0; border-bottom: 1px solid var(--line); color: var(--text); text-decoration: none; }
.reader-search-results li a:hover .reader-search-result-title { color: var(--primary); text-decoration: underline; }
.reader-search-placeholder { display: flex; align-items: center; min-height: var(--hit); border-bottom: 1px solid var(--line); }
.reader-search-placeholder span { display: block; width: 62%; height: 10px; background: var(--surface); }
.reader-search-placeholder:nth-child(2) span { width: 42%; }
.reader-search-result-title { font-weight: 700; }
.reader-search-result-path { color: var(--muted); font-size: var(--small); overflow-wrap: anywhere; }
.reader-search-retry { margin-top: var(--s1); }
.reader-sr-only { position: absolute; width: 1px; height: 1px; padding: 0; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
/* Shared journal report vocabulary. Keep report presentation beneath .ai-page. */
.ai-page { min-width: 0; overflow-wrap: anywhere; }
.ai-page > :first-child { margin-top: 0; }
.ai-page .lead {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--s2);
  margin: var(--s4) 0 var(--s3);
  padding-bottom: var(--s3);
  border-bottom: 1px solid var(--line);
}
.ai-page .lead h1 { margin: 0; font: 400 var(--title)/1.1 var(--serif); letter-spacing: -.045em; }
.ai-page .lead p { margin: 0; color: var(--muted); font-size: var(--small); }
.ai-page .spread { display: grid; grid-template-columns: minmax(0, 38%) minmax(0, 1fr); gap: var(--s4); }
.ai-page .spread > div { min-width: 0; }
.ai-page .spread > div:first-child { padding-right: var(--s4); border-right: 1px solid var(--line); }
.ai-page h2 { margin: var(--s4) 0 var(--s2); font: 700 var(--section)/1.25 var(--serif); letter-spacing: -.02em; }
.ai-page .spread h2:first-child { margin-top: 0; }
.ai-page h3 { margin: var(--s3) 0 var(--s1); font: 700 var(--brand)/1.4 var(--serif); }
.ai-page p, .ai-page ol, .ai-page ul { margin-block: var(--s2); }
.ai-page table { width: 100%; border-collapse: collapse; font-size: var(--small); }
.ai-page th, .ai-page td { padding: var(--s2) 0; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
.ai-page th { font-weight: 700; }
.ai-page td { text-align: right; }
.ai-page th:not(:first-child) { text-align: right; }
.ai-page th:first-child { font-size: var(--body); }
.ai-page aside { margin: var(--s3) 0; padding: var(--s2); background: var(--surface); }
.ai-page summary { min-height: var(--hit); padding: var(--s1) 0; color: var(--primary); cursor: pointer; font-weight: 700; }
.ai-page details { margin-top: var(--s2); }
.ai-page details a { display: flex; }
.ai-page .story {
  display: grid;
  grid-template-columns: 4rem minmax(0, 1fr);
  align-items: baseline;
  gap: var(--s2);
  padding: var(--s3) 0;
  border-bottom: 1px solid var(--line);
  color: var(--text);
  text-decoration: none;
}
.ai-page .story:hover { color: var(--primary); }
.ai-page .story time, .ai-page .story small { color: var(--muted); font: 400 var(--small)/1.5 system-ui, sans-serif; }
.ai-page .story small { display: block; margin-top: var(--s1); }
.ai-page .story b { font-size: var(--brand); line-height: 1.4; }
.ai-page h2 + ul { padding: 0; list-style: none; }
.ai-page h2 + ul > li { margin: 0; }
.ai-page .measure { font-size: 1.75rem; line-height: 1.25; }
.ai-page .badge { display: inline-block; padding: var(--s1); background: var(--surface); font-size: var(--small); }
.ai-page .compact { max-width: 68ch; }
.ai-page .index { margin-top: var(--s4); padding-top: var(--s2); border-top: 1px solid var(--line); }
.ai-page .spread ol { columns: 2; column-gap: var(--s4); padding-left: var(--s3); color: var(--muted); font-size: var(--small); }
.ai-page .spread ol li { break-inside: avoid; padding-block: var(--row); }
.ai-page .spread ol li:nth-child(odd) { background: var(--surface); }
.ai-page .plot { display: flex; align-items: end; gap: var(--s1); max-width: 68ch; height: 120px; margin: var(--s2) 0; border-bottom: 1px solid var(--control); }
.ai-page .plot span { display: flex; flex: 1; flex-direction: column-reverse; }
.ai-page .plot i { display: block; flex: 1; background: var(--primary); }
.ai-page .hours { display: grid; grid-template-columns: repeat(24, minmax(0, 1fr)); gap: 3px; margin: var(--s2) 0; }
.ai-page .hours i { height: 20px; background: var(--primary); }
.ai-page .hours .fail { background: linear-gradient(45deg, transparent 40%, var(--danger) 40% 60%, transparent 60%), linear-gradient(-45deg, transparent 40%, var(--danger) 40% 60%, transparent 60%); }
.ai-page .hours .gap { border: 2px solid var(--control); background: none; }
.ai-page .stripe { background-image: repeating-linear-gradient(45deg, transparent 0 4px, var(--bg) 4px 6px) !important; }
.ai-page .scrim { padding: var(--s4); background: color-mix(in srgb, var(--overlay) 60%, transparent); }
.ai-page .dialog { max-width: 600px; margin: auto; padding: var(--s3); border: 1px solid var(--control); border-radius: var(--radius); background: var(--bg); }
.ai-page .dialog input { width: 100%; }
.ai-page .dialog section { display: flex; gap: var(--s2); margin-top: var(--s2); }
.ai-page .dialog h2, .ai-page .sample h1 { margin: var(--s2) 0; }
.ai-page .sample h1 { font: 700 var(--section)/1.25 var(--serif); }
.reader-error-main { width: min(var(--rail), calc(100% - 2 * var(--edge))); margin-inline: auto; padding-top: var(--s4); }
.reader-error h1 { max-width: 18ch; margin: 0 0 var(--s2); font: 400 var(--title)/1.1 var(--serif); letter-spacing: -.045em; }
.reader-error-actions { display: flex; align-items: center; gap: var(--s2); flex-wrap: wrap; }
@media (max-width: 840px) {
  :root { --edge: 20px; --title: 2.75rem; --section: 1.625rem; }
  .site-header-inner { flex-wrap: wrap; gap: var(--s1) var(--s2); padding: var(--s1) 0; }
  .site-brand { margin-right: auto; }
  .desktop-nav { display: none; }
  .mobile-nav { display: flex; width: 100%; gap: var(--s2); margin: 0; }
  .reading-grid { display: flex; flex-direction: column; gap: var(--s2); margin-top: var(--s3); }
  .reading-grid aside { display: contents; }
  .reading-grid .reader-backlinks { order: 1; }
  .site-header-actions { margin-left: auto; }
  .lead { display: block; margin: var(--s3) 0; }
  .lead p { margin-top: var(--s1); }
  .reader-home-grid { grid-template-columns: minmax(0, 1fr); gap: var(--s3); }
  .reader-directory { padding: 0 0 var(--s3); border: 0; border-bottom: 1px solid var(--line); }
  .reader-filter-row { flex-wrap: wrap; }
  .reader-filter-row input { flex-basis: 160px; }
  .reader-content h1 { font-size: var(--title); }
  .site-footer { align-items: flex-start; flex-direction: column; }
  .site-footer-nav { gap: var(--s1) var(--s2); }
  .ai-page .lead { display: block; margin: var(--s3) 0; }
  .ai-page .lead p { margin-top: var(--s1); }
  .ai-page .spread { grid-template-columns: minmax(0, 1fr); }
  .ai-page .spread > div:first-child { padding: 0; border: 0; }
  .ai-page .story { grid-template-columns: 3.5rem minmax(0, 1fr); }
  .ai-page .spread ol { columns: 1; }
  .ai-page .scrim { padding: 0; }
  .ai-page .dialog { padding: var(--s2); }
}
@media (max-width: 359px) {
  .reader-filter-row input { flex-basis: 100%; }
}
@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto; }
  *, *::before, *::after { animation-duration: 0ms !important; transition-duration: 0ms !important; }
}
"""


_READER_JS = r"""(() => {
  const root = document.documentElement;
  const normalize = (value) => String(value || "").normalize("NFKC").toLocaleLowerCase("en").trim();
  const hasKorean = (value) => /[\uac00-\ud7a3]/.test(value);

  const themeButton = document.querySelector("[data-reader-theme]");
  try {
    const savedTheme = localStorage.getItem("seoyu-reader-theme");
    if (savedTheme === "light" || savedTheme === "dark") root.dataset.theme = savedTheme;
  } catch (_) {}
  const currentTheme = () => root.dataset.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  const updateThemeButton = () => {
    if (!themeButton) return;
    const dark = currentTheme() === "dark";
    themeButton.setAttribute("aria-pressed", String(dark));
    themeButton.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
  };
  updateThemeButton();
  themeButton?.addEventListener("click", () => {
    const next = currentTheme() === "dark" ? "light" : "dark";
    root.dataset.theme = next;
    try { localStorage.setItem("seoyu-reader-theme", next); } catch (_) {}
    updateThemeButton();
  });

  const directory = document.querySelector("[data-reader-directory]");
  const filter = document.querySelector("[data-reader-filter]");
  const filterClear = document.querySelector("[data-reader-filter-clear]");
  const filterStatus = document.querySelector("[data-reader-filter-status]");
  if (directory && filter) {
    const entries = [...directory.querySelectorAll("[data-reader-entry]")];
    const groups = [...directory.querySelectorAll("[data-reader-group]")];
    const filterDirectory = () => {
      const query = normalize(filter.value);
      let visible = 0;
      for (const entry of entries) {
        const matchText = normalize(entry.dataset.readerSearch || entry.textContent);
        const match = !query || matchText.includes(query);
        entry.hidden = !match;
        if (match) visible += 1;
      }
      for (const group of [...groups].reverse()) {
        const hasVisibleEntry = [...group.querySelectorAll("[data-reader-entry]")].some((entry) => !entry.hidden);
        const item = group.closest(".reader-directory-folder");
        if (item) item.hidden = Boolean(query) && !hasVisibleEntry;
        group.open = query ? hasVisibleEntry : group.dataset.initialOpen === "true";
      }
      if (filterStatus) {
        if (!query) filterStatus.textContent = `${entries.length.toLocaleString("en")} pages`;
        else if (!visible) filterStatus.textContent = "No matching pages";
        else if (visible === 1) filterStatus.textContent = "1 matching page";
        else filterStatus.textContent = `${visible.toLocaleString("en")} matching pages`;
      }
    };
    filter.addEventListener("input", filterDirectory);
    filterClear?.addEventListener("click", () => {
      filter.value = "";
      filterDirectory();
      filter.focus();
    });
  }

  const researchArchive = document.querySelector("[data-reader-research-archive]");
  if (researchArchive) {
    const topicFilter = researchArchive.querySelector("[data-reader-research-topic-filter]");
    const sourceFilter = researchArchive.querySelector("[data-reader-research-source-filter]");
    const status = researchArchive.querySelector("[data-reader-research-status]");
    const entries = [...researchArchive.querySelectorAll("[data-reader-research-entry]")];
    const months = [...researchArchive.querySelectorAll("[data-reader-research-month]")];
    const hasValue = (entry, selector, property, value) => !value ||
      [...entry.querySelectorAll(selector)].some((node) => node.dataset[property] === value);
    const filterResearch = () => {
      const topic = topicFilter?.value || "";
      const source = sourceFilter?.value || "";
      let visible = 0;
      for (const entry of entries) {
        const match = hasValue(entry, "[data-reader-research-topic]", "readerResearchTopic", topic) &&
          hasValue(entry, "[data-reader-research-source]", "readerResearchSource", source);
        entry.hidden = !match;
        if (match) visible += 1;
      }
      for (const month of months) {
        month.hidden = !month.querySelector("[data-reader-research-entry]:not([hidden])");
      }
      if (status) {
        if (!visible) status.textContent = "No matching research notes";
        else if (visible === 1) status.textContent = "1 research note";
        else status.textContent = `${visible.toLocaleString("en")} research notes`;
      }
    };
    topicFilter?.addEventListener("change", filterResearch);
    sourceFilter?.addEventListener("change", filterResearch);
    filterResearch();
  }

  const dialog = document.querySelector("[data-reader-search-dialog]");
  const openButton = document.querySelector("[data-reader-search-open]");
  const closeButton = document.querySelector("[data-reader-search-close]");
  const searchInput = document.querySelector("[data-reader-search-input]");
  const searchStatus = document.querySelector("[data-reader-search-status]");
  const searchResults = document.querySelector("[data-reader-search-results]");
  let indexPromise;
  let searchSequence = 0;
  let loadingTimer = null;
  const safeHref = (value) => {
    if (typeof value !== "string" || !value.startsWith("/") || value.startsWith("//") || value.includes("\\") || /[\x00-\x1f\x7f]/.test(value) || /%(?![0-9a-fA-F]{2})/.test(value)) return null;
    try {
      const parsed = new URL(value, window.location.origin);
      const decoded = decodeURIComponent(parsed.pathname);
      if (parsed.origin !== window.location.origin || decoded.startsWith("//") || decoded.includes("\\") || decoded.split("/").some((part) => part === "." || part === "..")) return null;
      return value;
    } catch (_) {
      return null;
    }
  };
  const loadIndex = () => {
    if (!indexPromise) {
      const request = fetch("/search.json", { headers: { Accept: "application/json" } })
        .then((response) => {
          if (!response.ok) throw new Error("Search index unavailable");
          return response.json();
        })
        .then((items) => {
          if (!Array.isArray(items)) throw new Error("Invalid search index");
          return items;
        });
      indexPromise = request.catch((error) => {
        indexPromise = null;
        throw error;
      });
    }
    return indexPromise;
  };
  const setText = (node, value) => {
    node.textContent = value;
    if (hasKorean(value)) node.lang = "ko";
  };
  const makeSearchRetry = () => {
    const row = document.createElement("li");
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "reader-button reader-search-retry";
    retry.dataset.readerSearchRetry = "true";
    retry.textContent = "Retry";
    row.append(retry);
    searchResults.append(row);
  };
  const showLoadingRows = () => {
    for (let index = 0; index < 2; index += 1) {
      const row = document.createElement("li");
      row.className = "reader-search-placeholder";
      row.setAttribute("aria-hidden", "true");
      row.append(document.createElement("span"));
      searchResults.append(row);
    }
  };
  const runSearch = async () => {
    if (!searchInput || !searchResults || !searchStatus) return;
    const sequence = ++searchSequence;
    if (loadingTimer !== null) clearTimeout(loadingTimer);
    loadingTimer = null;
    const query = normalize(searchInput.value);
    searchResults.replaceChildren();
    if (!query) {
      searchStatus.textContent = "Type to search";
      return;
    }
    searchStatus.textContent = "Searching";
    loadingTimer = window.setTimeout(() => {
      if (sequence !== searchSequence) return;
      loadingTimer = null;
      showLoadingRows();
    }, 300);
    try {
      const terms = query.split(/\s+/).filter(Boolean);
      const items = await loadIndex();
      if (sequence !== searchSequence || query !== normalize(searchInput.value)) return;
      if (loadingTimer !== null) clearTimeout(loadingTimer);
      loadingTimer = null;
      searchResults.replaceChildren();
      const originals = [];
      const aliases = [];
      const seenUrls = new Set();
      for (const item of items) {
        const href = safeHref(item?.url);
        if (!href || seenUrls.has(href)) continue;
        seenUrls.add(href);
        const title = normalize(item?.title);
        const path = normalize(item?.path);
        const text = typeof item?.text === "string" ? item.text : "";
        const fields = [title, path, text];
        const matchesOriginal = terms.every((term) => fields.some((field) => field.includes(term)));
        if (matchesOriginal) {
          const score = terms.reduce((total, term) => total + (title.includes(term) ? 4 : 0) + (path.includes(term) ? 2 : 0) + (text.includes(term) ? 1 : 0), 0);
          originals.push({ item, score });
          continue;
        }
        const displayTitle = normalize(item?.displayTitle);
        const displayPath = normalize(item?.displayPath);
        const aliasesMatch = terms.every((term) => displayTitle.includes(term) || displayPath.includes(term));
        if (aliasesMatch) aliases.push(item);
      }
      originals.sort((left, right) => right.score - left.score || String(left.item.title || "").localeCompare(String(right.item.title || ""), "ko"));
      const matches = [...originals.map(({ item }) => item), ...aliases];
      const shown = matches.slice(0, 40);
      for (const item of shown) {
        const href = safeHref(item?.url);
        if (!href) continue;
        const link = document.createElement("a");
        link.href = href;
        const title = document.createElement("span");
        title.className = "reader-search-result-title";
        const displayTitle = typeof item?.displayTitle === "string" ? item.displayTitle : item?.title;
        const titleText = typeof displayTitle === "string" ? displayTitle : "Untitled";
        setText(title, titleText);
        const path = document.createElement("span");
        path.className = "reader-search-result-path";
        const displayPath = typeof item?.displayPath === "string" ? item.displayPath : item?.path;
        const pathText = typeof displayPath === "string" ? displayPath : "";
        setText(path, pathText);
        link.append(title, path);
        const row = document.createElement("li");
        row.append(link);
        searchResults.append(row);
      }
      const total = matches.length;
      if (!total) searchStatus.textContent = "No results. Try another term.";
      else if (total === 1) searchStatus.textContent = "1 result";
      else if (total > shown.length) searchStatus.textContent = `Showing ${shown.length} of ${total} results`;
      else searchStatus.textContent = `${total} results`;
    } catch (_) {
      if (sequence !== searchSequence || query !== normalize(searchInput.value)) return;
      if (loadingTimer !== null) clearTimeout(loadingTimer);
      loadingTimer = null;
      searchResults.replaceChildren();
      searchStatus.textContent = "Search unavailable";
      makeSearchRetry();
    }
  };
  const openSearch = () => {
    if (!dialog || typeof dialog.showModal !== "function") return;
    if (!dialog.open) dialog.showModal();
    searchInput?.focus();
    if (searchInput?.value) runSearch();
  };
  openButton?.addEventListener("click", openSearch);
  closeButton?.addEventListener("click", () => dialog?.close());
  searchInput?.addEventListener("input", runSearch);
  searchResults?.addEventListener("click", (event) => {
    const retry = event.target.closest("[data-reader-search-retry]");
    if (!retry) return;
    searchInput?.focus();
    runSearch();
  });
  dialog?.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
  document.addEventListener("keydown", (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      openSearch();
    }
  });
})();
"""
