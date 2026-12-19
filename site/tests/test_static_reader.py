from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys

import pytest

SITE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SITE))

import reader_ui
import sb_export
import static_reader


def put(root: Path, name: str, content: str | bytes) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)


class RecordingUI:
    def __init__(self) -> None:
        self.calls: dict[str, dict] = {}

    def write_assets(self, dest: Path) -> None:
        pass

    def page(self, title: str, url: str, body: str, pages: list[dict], backlinks: list[dict]) -> str:
        self.calls[url] = {"title": title, "body": body, "pages": pages, "backlinks": backlinks}
        return body


def test_render_uses_exported_pages_and_real_reader_ui(tmp_path: Path) -> None:
    source, exported, dest = tmp_path / "source", tmp_path / "exported", tmp_path / "static"
    put(
        source,
        "index.md",
        "---\ntitle: 'Home & <owner>'\n---\n"
        "# Home\n\n[[문서/상세#중요 제목|위키 링크]]\n\n"
        "[보통 링크](문서/상세.md)\n\n![사진](media/photo.png)\n\n"
        "<script>alert('unsafe')</script>\n",
    )
    put(
        source,
        "문서/상세.md",
        "---\ntitle: '상세 페이지'\n---\n"
        "## 중요 제목\n\n## 중요 제목\n\n"
        "| 항목 | 값 |\n| --- | --- |\n| 검색토큰 | SearchToken |\n",
    )
    put(source, "media/photo.png", b"png fixture")
    sb_export.export(source, exported)
    dest.mkdir()

    static_reader.render(exported / "space", dest, sb_export, reader_ui)

    home_name = hashlib.sha256(b"index.md").hexdigest() + ".html"
    detail_path = "문서/상세.md"
    detail_name = hashlib.sha256(detail_path.encode("utf-8")).hexdigest() + ".html"
    home_html = (dest / home_name).read_text(encoding="utf-8")
    detail_html = (dest / detail_name).read_text(encoding="utf-8")

    assert '<link rel="canonical" href="https://oci.example/">' in home_html
    assert '<meta property="og:title" content="Home &amp; &lt;owner&gt;">' in home_html
    assert "<title>Home &amp; &lt;owner&gt; | Seoyu</title>" in home_html
    assert 'href="/%EB%AC%B8%EC%84%9C/%EC%83%81%EC%84%B8#%EC%A4%91%EC%9A%94-%EC%A0%9C%EB%AA%A9"' in home_html
    assert 'href="/%EB%AC%B8%EC%84%9C/%EC%83%81%EC%84%B8"' in home_html
    assert 'src="/.fs/media/photo.png"' in home_html
    assert 'id="중요-제목"' in detail_html
    assert 'id="중요-제목-1"' in detail_html
    assert "<table>" in detail_html and "SearchToken" in detail_html
    assert 'href="/">Home &amp; &lt;owner&gt;</a>' in detail_html
    article = re.search(r'<article[^>]*>(.*?)</article>', home_html, re.DOTALL)
    assert article is not None
    assert "<script>" not in article.group(1) and "&lt;script&gt;" in article.group(1)

    index = json.loads((dest / "search.json").read_text(encoding="utf-8"))
    assert {item["path"] for item in index} == {"index", "문서/상세", "문서", "tags", "adjacency"}
    directory = home_html.split("data-reader-directory>", 1)[1].split("</nav>", 1)[0]
    for item in index:
        assert f'href="{item["url"]}"' in directory
    indexed_by_path = {item["path"]: item for item in index}
    assert indexed_by_path["index"] == {
        "title": "Home & <owner>",
        "url": "/",
        "path": "index",
        "text": "home 위키 링크 보통 링크 사진 <script>alert('unsafe')</script>",
    }
    assert indexed_by_path["문서/상세"] == {
        "title": "상세 페이지",
        "url": "/%EB%AC%B8%EC%84%9C/%EC%83%81%EC%84%B8",
        "path": "문서/상세",
        "displayPath": "Folder 1/상세",
        "text": "중요 제목 중요 제목 항목 값 검색토큰 searchtoken",
    }
    assert all(item["text"] == item["text"].lower() for item in index)
    assert (dest / "reader.css").is_file()
    assert (dest / "reader.js").is_file()
    assert (dest / "search.json").is_file()


def test_reader_navigation_uses_wiki_and_research_routes() -> None:
    assert reader_ui.READER_NAV == (
        ("/", "Home"),
        ("/Atlas/Notes", "Wiki"),
        ("/Atlas/Sources", "Research"),
        ("/usage/", "AI usage"),
        ("/health/", "System"),
    )
    document = reader_ui.page(
        "Research", "/Atlas/Sources", '<h1 id="research">Research</h1>',
        [{"title": "Research", "url": "/Atlas/Sources", "path": "Atlas/Sources"}], [],
    )
    assert document.count('<a href="/Atlas/Notes">Wiki</a>') == 2
    assert document.count('<a href="/Atlas/Sources" aria-current="page">Research</a>') == 2
    assert '<a href="/health/">System</a>' in document
    assert '<a href="/tags">Tags</a>' not in document


def test_research_archive_is_chronological_filtered_and_preserves_listing(tmp_path: Path) -> None:
    source, exported, dest = tmp_path / "source", tmp_path / "exported", tmp_path / "static"
    put(source, "index.md", "# Home\n")
    put(
        source,
        "Atlas/Sources/index.md",
        "# Sources\n\n## 목록\n\n"
        "- [[Atlas/Sources/ethereum/261215_new|Newest source]]\n"
        "- [[Atlas/Sources/ethereum/26-12/261214_month-note|Month source]]\n"
        "- [[Atlas/Sources/ai/251201_old|Older source]]\n"
        "- [[Atlas/Sources/ethereum/undated|Undated source]]\n"
        "- [[Atlas/Sources/career/261216_job|Career source]]\n",
    )
    put(
        source,
        "Atlas/Sources/ethereum/261215_new.md",
        "---\ntitle: 이더리움 최신 연구\ntags: [topic/bridge, source/web]\n---\n"
        "[URL](https://alice:secret@url.example.test/research/path?token=private)\n\n"
        "[출처](https://origin.example.test/report?key=private)\n\n"
        "[원문](https://original.example.test/article/path)\n\n"
        "[링크](https://link.example.test/path)\n\n"
        "[Source](https://source.example.test/path)\n\n"
        "[Other](https://unrelated.example.test/path)\n",
    )
    put(
        source,
        "Atlas/Sources/ethereum/26-12/index.md",
        "# 26-12\n\n## 목록\n\n"
        "- [[Atlas/Sources/ethereum/26-12/261214_month-note]]\n",
    )
    put(
        source,
        "Atlas/Sources/ethereum/26-12/261214_month-note.md",
        "---\ntitle: 12월 중간 연구\n---\nMonth body\n",
    )
    put(
        source,
        "Atlas/Sources/ai/251201_old.md",
        "---\ntitle: Older research\n---\nOlder body\n",
    )
    put(source, "Atlas/Sources/ethereum/undated.md", "---\ntitle: 미분류 연구\n---\nUndated body\n")
    put(source, "Atlas/Sources/career/261216_job.md", "---\ntitle: Career only\n---\nPrivate career note\n")
    put(source, "Atlas/Notes/index.md", "# Notes\n\n## 목록\n\n- [[Atlas/Notes/bridge]]\n")
    put(source, "Atlas/Notes/bridge.md", "---\ntitle: Bridge\ntags: [bridge]\n---\nTopic body\n")
    sb_export.export(source, exported)
    dest.mkdir()
    ui = RecordingUI()

    static_reader.render(exported / "space", dest, sb_export, ui)

    research = ui.calls["/Atlas/Sources"]["body"]
    archive_start = research.index('<section class="research-archive"')
    depth = 0
    archive_end = None
    for match in re.finditer(r"</?section\b[^>]*>", research[archive_start:]):
        depth += -1 if match.group().startswith("</") else 1
        if depth == 0:
            archive_end = archive_start + match.end()
            break
    assert archive_end is not None
    archive = research[archive_start:archive_end]
    assert research.index("Research archive") < research.index('<h2 id="목록">Contents</h2>')
    assert 'id="목록"' in research
    assert research.count('href="/Atlas/Sources/ethereum/261215_new"') == 2
    assert "Career only" not in archive
    assert '<a href="/Atlas/Sources/ethereum/26-12">26-12</a>' not in archive
    assert "12월 중간 연구" in archive
    assert archive.index("December 2026") < archive.index("December 2025") < archive.index("Undated")
    assert archive.index('datetime="2026-12-15"') < archive.index('datetime="2026-12-14"')
    assert '<a href="/Atlas/Sources/ethereum/261215_new" lang="ko">이더리움 최신 연구</a>' in archive
    assert '<label for="research-archive-topic">Topic</label>' in archive
    assert '<option value="ai">ai</option>' in archive
    assert '<option value="ethereum">ethereum</option>' in archive
    source_filter = re.search(
        r'<select id="research-archive-source".*?</select>', archive, re.DOTALL
    )
    assert source_filter is not None
    for host in (
        "url.example.test", "origin.example.test", "original.example.test",
        "link.example.test", "source.example.test",
    ):
        assert f'<option value="{host}">{host}</option>' in source_filter.group()
    assert "unrelated.example.test" not in source_filter.group()
    assert "alice" not in archive and "secret" not in archive and "token" not in archive
    assert "research/path" not in archive and "?key=" not in archive
    assert 'data-reader-research-topic="ethereum"' in archive
    assert 'data-reader-research-topic="topic/bridge"' in archive
    assert 'data-reader-research-source="url.example.test"' in archive
    assert "source/web" not in source_filter.group()

    notes = ui.calls["/Atlas/Notes"]["body"]
    assert notes.index('href="/tags">Tags</a>') < notes.index('<h2 id="목록">Contents</h2>')

    search = json.loads((dest / "search.json").read_text(encoding="utf-8"))
    source_record = next(item for item in search if item["path"] == "Atlas/Sources/ethereum/261215_new")
    assert set(source_record) == {"title", "url", "path", "displayPath", "text"}
    assert "Research archive" not in source_record["text"]


def test_research_archive_omits_source_filter_without_labeled_source_hosts() -> None:
    page = static_reader._Page(
        "Atlas/Sources/ethereum/undated.md", "Undated", "/Atlas/Sources/ethereum/undated",
        "Atlas/Sources/ethereum/undated", "body", [],
    )
    markup = static_reader._research_archive_markup([page], set())

    assert 'data-reader-research-topic-filter' in markup
    assert 'data-reader-research-source-filter' not in markup


def test_markdown_renderer_blocks_raw_html_and_unsafe_destinations() -> None:
    rendered = static_reader._markdown().render(
        "<img src=x onerror=alert(1)>\n\n"
        "[script](javascript:alert(1))\n\n"
        "[protocol relative](//evil.example)\n\n"
        "[safe](https://example.com)\n"
    )

    assert "&lt;img src=x onerror=alert(1)&gt;" in rendered
    assert '<a href="javascript:' not in rendered
    assert '<a href="//evil.example"' not in rendered
    assert '<a href="https://example.com">safe</a>' in rendered


def test_render_requires_empty_destination(tmp_path: Path) -> None:
    source, exported, dest = tmp_path / "source", tmp_path / "exported", tmp_path / "static"
    put(source, "index.md", "# Home\n")
    sb_export.export(source, exported)
    dest.mkdir()
    (dest / "occupied").write_text("keep", encoding="utf-8")

    with pytest.raises(ValueError, match="empty"):
        static_reader.render(exported / "space", dest, sb_export, reader_ui)

    assert (dest / "occupied").read_text(encoding="utf-8") == "keep"


def test_generated_home_aliases_and_dated_stories_preserve_source_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, exported, dest = tmp_path / "source", tmp_path / "exported", tmp_path / "static"
    monkeypatch.setitem(static_reader.DISPLAY_PATH_LABELS, "tags/literal", "Tag 1")
    put(source, "index.md", "---\ntitle: Home\n---\n# Owner home\n\n집필한 홈 내용\n")
    put(
        source,
        "Atlas/Sources/ethereum/261213_availability.md",
        "---\ntitle: 이더리움 데이터 가용성\ndate: 2026-12-13\n---\n"
        "## 중요 제목\n\n원문 검색 토큰\n",
    )
    put(source, "Atlas/Notes/a.md", "---\ntitle: Note A\ntags: [literal, 기술, 시장]\n---\nbody\n")
    put(source, "Efforts/Ongoing/task.md", "---\ntitle: Ongoing task\n---\nbody\n")
    put(source, "Efforts/Simmering/idea.md", "---\ntitle: Future idea\n---\nbody\n")
    for folder in ("Folder 1", "가나다", "나가다"):
        put(source, f"{folder}/note.md", f"---\ntitle: {folder} note\n---\nbody\n")
    sb_export.export(source, exported)
    dest.mkdir()
    ui = RecordingUI()

    static_reader.render(exported / "space", dest, sb_export, ui)

    home = ui.calls["/"]
    assert home["title"] == "Vault"
    assert home["body"].startswith(
        '<h2 id="최신-리서치">Latest research</h2><ul>'
        '<li><a class="story" href="/Atlas/Sources/ethereum/261213_availability">'
        '<time datetime="2026-12-13">Dec 13</time>'
        '<span><b lang="ko">이더리움 데이터 가용성</b><small>Research / ethereum</small></span>'
        "</a></li></ul>"
    )
    assert "크립토 · AI · 개발 리서치와 위키 노트" not in home["body"]
    assert home["body"].count("<h1") == 1
    assert '<h1 id="owner-home">Owner home</h1>' in home["body"]
    assert '<h2 id="허브">Hubs</h2>' in home["body"]
    assert "집필한 홈 내용" in home["body"]
    assert '<a href="/usage/">AI usage</a>' in home["body"]
    assert '<a href="/health/">Health</a>' in home["body"]
    assert '<a href="/tags">Tags</a>' in home["body"]
    assert len(home["pages"]) > 2

    article_url = "/Atlas/Sources/ethereum/261213_availability"
    article = ui.calls[article_url]
    assert article["title"] == "이더리움 데이터 가용성"
    assert [record["path"] for record in article["pages"]] == [
        "Atlas/Sources/ethereum", "Atlas/Sources/ethereum/261213_availability"
    ]
    assert 'id="중요-제목"' in article["body"]

    index = json.loads((dest / "search.json").read_text(encoding="utf-8"))
    indexed_by_path = {item["path"]: item for item in index}
    assert {record["path"] for record in home["pages"]} == set(indexed_by_path)
    assert indexed_by_path["index"]["title"] == "Home"
    assert indexed_by_path["index"]["displayTitle"] == "Vault"
    source_record = indexed_by_path["Atlas/Sources/ethereum/261213_availability"]
    assert source_record["title"] == "이더리움 데이터 가용성"
    assert source_record["url"] == article_url
    assert source_record["path"] == "Atlas/Sources/ethereum/261213_availability"
    assert source_record["displayPath"] == "Atlas/Research/ethereum/261213_availability"
    assert source_record["text"] == "중요 제목 원문 검색 토큰"
    assert "Latest research" not in indexed_by_path["index"]["text"]
    assert "최신 리서치" in indexed_by_path["index"]["text"]

    assert indexed_by_path["Folder 1"]["title"] == "Folder 1"
    assert indexed_by_path["가나다"]["displayTitle"] == "Folder 2"
    assert indexed_by_path["나가다"]["displayTitle"] == "Folder 3"
    assert indexed_by_path["Folder 1"]["url"] != indexed_by_path["가나다"]["url"]
    assert indexed_by_path["가나다"]["url"] != indexed_by_path["나가다"]["url"]
    assert ui.calls["/Efforts/Ongoing"]["title"] == "Ongoing"
    assert ui.calls["/Efforts/Simmering"]["title"] == "Someday"
    tags = [indexed_by_path[f"tags/{tag}"] for tag in ("literal", "기술", "시장")]
    assert [record["displayTitle"] for record in tags] == ["Tag 1", "Tag 2", "Tag 3"]
    assert len({record["url"] for record in tags}) == 3
    assert tags[1]["path"] == "tags/기술"
    assert tags[1]["displayPath"] == "Tags/Tag 2"
    tag_page = ui.calls[tags[1]["url"]]
    assert tag_page["title"] == "Tag 2"
    assert '<h1 id="기술">Tag 2</h1>' in tag_page["body"]
    assert ">Tag 1</a>" in ui.calls["/tags"]["body"]


def test_generated_page_title_is_localized_without_expanding_non_home_records(tmp_path: Path) -> None:
    source, exported, dest = tmp_path / "source", tmp_path / "exported", tmp_path / "static"
    put(source, "index.md", "# Home\n")
    put(source, "노트/문서.md", "---\ntitle: 원문 문서\n---\n내용\n")
    sb_export.export(source, exported)
    dest.mkdir()
    ui = RecordingUI()

    static_reader.render(exported / "space", dest, sb_export, ui)

    folder = ui.calls["/%EB%85%B8%ED%8A%B8"]
    assert folder["title"] == "Folder 1"
    assert '<h1 id="노트">Folder 1</h1>' in folder["body"]
    assert "<h2 id=\"목록\">Contents</h2>" in folder["body"]
    assert [record["path"] for record in ui.calls["/%EB%85%B8%ED%8A%B8/%EB%AC%B8%EC%84%9C"]["pages"]] == [
        "노트", "노트/문서"
    ]


def test_home_without_dated_research_links_to_directory(tmp_path: Path) -> None:
    source, exported, dest = tmp_path / "source", tmp_path / "exported", tmp_path / "static"
    put(source, "index.md", "# Home\n")
    put(source, "Atlas/Maps/Hub.md", "---\ntitle: Hub\n---\nHub content\n")
    sb_export.export(source, exported)
    dest.mkdir()
    ui = RecordingUI()

    static_reader.render(exported / "space", dest, sb_export, ui)

    assert ui.calls["/"]["body"].startswith(
        '<h2 id="최신-리서치">Latest research</h2><ul>'
        '<li><a href="#reader-directory-heading">No recent research</a></li></ul>'
    )
