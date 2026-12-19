from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

MODULE = Path(__file__).resolve().parents[1] / "sb_export.py"
spec = importlib.util.spec_from_file_location("sb_export", MODULE)
sb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sb)


def put(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode() if isinstance(content, str) else content)


def test_prepared_home_replaced_and_adjacency_uses_dashboard(tmp_path):
    # Public Core-prepared Home copied from var/site/runtime/sb-content/index.md.
    prepared_home = """---
type: index
title: Home
date: 2026-10-21
aliases: []
tags: []
---
## 도메인

- [[Atlas/Maps/크립토|크립토]]
- [[Atlas/Maps/크립토_전략|크립토 전략]]
- [[Atlas/Maps/개발_참고|개발 참고]]
- [[Atlas/Maps/커리어|커리어]]
- [[Atlas/Maps/회사_블록웨이브|회사 블록웨이브]]
- [[Atlas/Maps/프로젝트_인덱스|프로젝트 인덱스]]
- [[Atlas/Maps/생활|생활]]
- [[Atlas/Maps/AI|AI]]
- [[Atlas/Maps/학습|학습]]
- [[Atlas/Maps/매크로|매크로]]

## 전체 목록

- [[Atlas/Notes/_index|Wiki]]
"""
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", prepared_home)
    for path in re.findall(r"\[\[([^|\]]+)", prepared_home):
        if path != "Atlas/Notes/_index":
            put(src, path + ".md", "# Public\n")
    put(src, "Atlas/Sources/crypto/261208_news.md", "---\ntitle: News\n---\nbody\n")
    sb.export(src, out)
    space = out / "space"
    home = (space / "index.md").read_text()
    assert "## 도메인" not in home and "## 전체 목록" not in home
    adjacency = (space / "adjacency.md").read_text()
    home_section = adjacency.split("## [[index]]", 1)[1].split("## ", 1)[0]
    assert "[[Atlas/Sources/crypto/261208_news|News]]" in home_section
    assert "[[Atlas/Notes/_index|Wiki]]" not in home_section
    assert sb.check(space, json.loads((out / "manifest.json").read_text())) == []


def test_home_uses_rewritten_headlines_and_excludes_source_indexes(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "# My home\n")
    put(src, "Drafts/secret_target.md", "---\ndraft: true\n---\nSecret\n")
    put(src, "Atlas/Notes/domain/topic.md", "---\ntitle: Topic\n---\n"
        "## 2026-12-08 업데이트\n### [[Drafts/secret_target|공개라벨]]\n")
    put(src, "Atlas/Notes/domain/index.md", "---\ntitle: Domain index\n---\n")
    put(src, "Atlas/Sources/crypto/26-12/index.md", "---\ntitle: Monthly index\n---\n")
    put(src, "Atlas/Sources/crypto/26-12/261208_news.md", "---\ntitle: News\n---\n")
    sb.export(src, out)
    space = out / "space"
    home = (space / "index.md").read_text()
    note = (space / "Atlas/Notes/domain/topic.md").read_text()
    assert "secret_target" not in note and "secret_target" not in home
    assert "공개라벨" in note and "공개라벨" in home
    research = home.split("## 최신 리서치", 1)[1].split("## 주제별 위키", 1)[0]
    assert "News" in research and "Monthly index" not in research
    assert "[[Atlas/Notes/domain|domain]] (1)" in home
    assert "[[Atlas/Notes|위키]] (1)" in home
    assert "[[Atlas/Sources|리서치]] (1)" in home
    assert sb.check(space, json.loads((out / "manifest.json").read_text())) == []


def test_home_dashboard_uses_only_exported_titles_paths_and_headings(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "---\ntitle: Home\nsecret: PRIVATE_CANARY\n---\n# Home\n\n## 도메인\n\n- [[Atlas/Maps/Hub|허브]]\n\n## 전체 목록\n\n- [[Atlas/Notes/topic]]\n")
    put(src, "Atlas/Maps/Hub.md", "---\ntitle: Test MOC\n---\nHub\n")
    for day in range(1, 16):
        put(src, f"Atlas/Sources/crypto/26-12/2612{day:02}_note.md",
            f"---\ntitle: Research {day:02}\ndate: 1999-01-01\nsecret: PRIVATE_CANARY\n---\nBODY_CANARY\n")
    put(src, "Atlas/Sources/career/261231_private.md", "---\ntitle: Career\n---\nbody\n")
    put(src, "Atlas/Sources/crypto/261231_draft.md", "---\ndraft: true\ntitle: DRAFT_CANARY\n---\nbody\n")
    put(src, "Atlas/Notes/topic.md", "---\ntitle: Topic\nsecret: PRIVATE_CANARY\n---\n"
        "%%\n## 2099-01-01 업데이트\n### COMMENT_CANARY\n%%\n"
        "```\n## 2098-01-01 업데이트\n### CODE_CANARY\n```\n"
        "## 2026-12-08 업데이트\n\n### Public headline\n\nBODY_CANARY\n"
        "## 2026-12-07 업데이트\n\n## Another heading\n")
    sb.export(src, out)
    space = out / "space"
    home = (space / "index.md").read_text()
    assert home.index("# 크립토") < home.index("## 허브") < home.index("## 최신 리서치") < home.index("## 위키 업데이트") < home.index("## 운영")
    assert "[[Atlas/Maps/Hub|Test]]" in home
    assert "## 도메인" not in home and "## 전체 목록" not in home
    research = home.split("## 최신 리서치", 1)[1].split("## 위키 업데이트", 1)[0]
    assert research.count("[[Atlas/Sources/") == 13
    assert research.index("Research 15") < research.index("Research 14") < research.index("Research 03")
    assert "Research 02" not in research and "Career" not in research
    assert "2026-12-15" in research and "1999-01-01" not in research
    assert "[[Atlas/Notes/topic#2026-12-08 업데이트|Topic]] : Public headline" in home
    assert "[[Atlas/Notes/topic#2026-12-07 업데이트|Topic]]" in home
    assert all(canary not in home for canary in ("PRIVATE_CANARY", "BODY_CANARY", "COMMENT_CANARY", "CODE_CANARY", "DRAFT_CANARY", "%%"))
    assert sb.check(space, json.loads((out / "manifest.json").read_text())) == []


def test_home_preserves_authored_content_and_does_not_infer_study_metadata(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "# My home\n\nOriginal content\n")
    put(src, "Atlas/Notes/topic.md", "## 2026-01-01 업데이트\n### Headline\n")
    put(src, "Efforts/On/Rust-Quant-Crypto/L01.md", "---\ntitle: L01\nstudy_id: L01\nstudy_order: 1\nstudy_track: cs\nrequires: [L00]\n---\n## 체크리스트\n- [ ] PRIVATE_ITEM\n")
    sb.export(src, out)
    space = out / "space"
    assert "Original content" in (space / "index.md").read_text()
    note = (space / "Efforts/On/Rust-Quant-Crypto/L01.md").read_text()
    assert "study_id" not in note and "study_track" not in note and "학습 단계 이동" not in note
    assert "PRIVATE_ITEM" not in (space / "index.md").read_text()
    assert sb.check(space, json.loads((out / "manifest.json").read_text())) == []


def test_projection_closure_and_checker(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", '---\ntitle: Home\ntags: [공개]\nprivate: PRIVATE_CANARY\n---\n[[노트/한글#제목|별명]]\n![[assets/사진.png]]\n%% HIDDEN_CANARY %%\n')
    put(src, "노트/한글.md", '---\ntitle: 한글\n---\n[[index.md#top|홈]]\n[문서](assets/서류.pdf)\n')
    put(src, "draft.md", '---\ndraft: "true"\n---\n![[assets/draft.png]]')
    put(src, "assets/사진.png", b"image")
    put(src, "assets/서류.pdf", b"pdf")
    put(src, "assets/draft.png", b"draft-only")
    put(src, "assets/orphan.png", b"orphan")
    sb.export(src, out)
    space = out / "space"
    manifest = json.loads((out / "manifest.json").read_text())
    assert set(manifest) == {"index.md", "노트.md", "노트/한글.md", "assets/사진.png", "assets/서류.pdf", "adjacency.md", "tags.md", "tags/공개.md"}
    assert (space / "assets/사진.png").read_bytes() == b"image"
    assert not (space / "draft.md").exists()
    assert not (space / "assets/draft.png").exists()
    home = (space / "index.md").read_text()
    assert "PRIVATE_CANARY" not in home and "HIDDEN_CANARY" not in home
    assert yaml.safe_load(home.split("---", 2)[1]) == {"title": "Home", "tags": ["공개"]}
    assert "/.fs/assets/%EC%82%AC%EC%A7%84.png" in home
    assert "/.fs/assets/%EC%84%9C%EB%A5%98.pdf" in (space / "노트/한글.md").read_text()
    adjacency = (space / "adjacency.md").read_text()
    home_section = adjacency.split("## [[index]]", 1)[1].split("## ", 1)[0]
    note_section = adjacency.split("## [[노트/한글]]", 1)[1]
    assert "[[노트/한글#제목|별명]]" in home_section
    assert "[[노트/한글]]" in home_section
    assert "[[index#top|홈]]" in note_section
    assert "[[index]]" in note_section
    assert "draft" not in adjacency
    assert sb.check(space, manifest) == []
    (space / "index.md").write_text(home + "tampered")
    put(space, "extra.txt", "extra")
    problems = sb.check(space, manifest)
    assert any("manifest mismatch: index.md" in p for p in problems)
    assert any("extra: extra.txt" in p for p in problems)


@pytest.mark.parametrize("body,problem", [
    ("before\n```space-lua\nprint('x')\n```\n", "forbidden fence"),
    ("~~~query\nselect\n~~~", "forbidden fence"),
    ("[bad](javas%63ript:alert)", "forbidden URL scheme"),
    ("![bad](data:image/png;base64,foo)", "forbidden URL scheme"),
    ("[ref]: javascript:alert(1)", "forbidden URL scheme"),
    ("<javascript:alert(1)>", "forbidden URL scheme"),
])
def test_rejects_unsafe_body_with_file_and_line(tmp_path, body, problem):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "bad.md", "---\ntitle: Test\n---\n" + body)
    with pytest.raises(sb.ExportError, match=r"bad.md:\d+: " + problem):
        sb.export(src, out)
    assert not out.exists()


def test_html_and_comment_markers_inside_code_are_literal(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "```html\n<span>x</span>\n```\n```mermaid\n  %% note\n```\nuse `<div>` here\n%%hidden%%visible\n")
    sb.export(src, out)
    text = (out / "space" / "index.md").read_text()
    assert "<span>x</span>" in text and "%% note" in text and "hidden" not in text and "visible" in text


def test_raw_html_is_escaped_not_rendered(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "<script>alert(1)</script> <@U1> <!-- x --> <https://a.example/> <br>\n")
    sb.export(src, out)
    text = (out / "space" / "index.md").read_text()
    assert "<script>" not in text and "&lt;script>" in text and "&lt;@U1>" in text and "&lt;!--" in text
    assert "<https://a.example/>" in text and "<br>" in text
    assert sb.check(out / "space", json.loads((out / "manifest.json").read_text())) == []


def test_unclosed_comment_hides_rest(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "shown\n%% hidden tail\nCANARY\n")
    sb.export(src, out)
    text = (out / "space" / "index.md").read_text()
    assert "shown" in text and "CANARY" not in text


@pytest.mark.parametrize("body,expected", [
    ("before %%secret `%% inside` still secret%% after\n", "before  after\n"),
    ("before\n%%secret\n```python\n%% inside\nsecret\n```\nstill secret%%\nafter\n",
     "before\n" + "\n" * 6 + "after\n"),
    ("before %%secret `%% inside` still secret\nCANARY\n", "before \n\n"),
    ("before\n%%secret\n```space-lua\n%% inside\n```\nstill secret\nCANARY\n",
     "before\n" + "\n" * 6),
    ("before `%% inline`\n```mermaid\n%% fenced\n```\nafter\n",
     "before `%% inline`\n```mermaid\n%% fenced\n```\nafter\n"),
    ("left %`code`% right\n", "left %`code`% right\n"),
    ("%%one `code` two%% visible %%three `code` four%% end\n", " visible  end\n"),
])
def test_comments_across_code_in_checked_export(tmp_path, body, expected):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", body)
    sb.export(src, out)
    space = out / "space"
    manifest = json.loads((out / "manifest.json").read_text())
    assert sb.check(space, manifest) == []
    _, exported_body, _ = sb._frontmatter((space / "index.md").read_text(), "index.md")
    assert exported_body == expected


@pytest.mark.parametrize("body", [
    "```python\n%% literal one\n````\n%% PRIVATE_CANARY %%\n```python\n%% literal two\n```\n",
    "~~~python\n%% literal one\n~~~~\n%% PRIVATE_CANARY %%\n~~~python\n%% literal two\n~~~\n",
    "  ```python\n%% literal one\n   ````\n%% PRIVATE_CANARY %%\n ```python\n%% literal two\n  ```\n",
    "%% PRIVATE_CANARY %%\n```python\n%% literal one\n``\n~~~\n````not a close\n%% literal two\n",
    "````python\n%% literal one\n```\n~~~~\n    ````\n%% literal two\n`````\n%% PRIVATE_CANARY %%\n",
])
def test_fence_boundaries_in_checked_export(tmp_path, body):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", body)
    sb.export(src, out)
    space = out / "space"
    exported = (space / "index.md").read_text()
    manifest = json.loads((out / "manifest.json").read_text())
    assert "PRIVATE_CANARY" not in exported
    assert "%% literal one" in exported and "%% literal two" in exported
    assert sb.check(space, manifest) == []


@pytest.mark.parametrize("opening", ["    ```python", "```python`invalid", "text with ``` marker"])
def test_non_fence_marker_runs_keep_comments_private(tmp_path, opening):
    # Not fences under CommonMark: the line is prose (or indented code) and the following %% comment is stripped.
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", f"---\ntitle: Test\n---\n{opening}\n\n%% PRIVATE_CANARY %%\nafter\n")
    sb.export(src, out)
    text = (out / "space/index.md").read_text(encoding="utf-8")
    assert "PRIVATE_CANARY" not in text and "after" in text


@pytest.mark.parametrize("opening", [
    "- ```python", "* ~~~python", "+ ```",
    "1. ```", "2) ~~~", "> ```", "> - ```", "- > 1. ~~~", "  >   + ```",
])
def test_unsupported_fence_rejected_before_private_comment(tmp_path, opening):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", f"---\ntitle: Test\n---\n{opening}\n  ```\n%% PRIVATE_CANARY %%\n")
    with pytest.raises(sb.ExportError, match=r"index.md:4: unsupported fence"):
        sb.export(src, out)
    assert not out.exists()


@pytest.mark.parametrize("opening", ["- ```python", "> ~~~python"])
def test_checker_rejects_unsupported_fence_in_tampered_export(tmp_path, opening):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "public\n")
    sb.export(src, out)
    space = out / "space"
    page = space / "index.md"
    page.write_text(page.read_text() + f"{opening}\n  ```\n%% PRIVATE_CANARY %%\n")
    manifest = json.loads((out / "manifest.json").read_text())
    manifest.update(sb._manifest({"index.md": page.read_bytes()}))
    assert any("index.md:5: unsupported fence" in problem for problem in sb.check(space, manifest))


def test_fence_markers_inside_top_level_fence_are_literal(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    body = "````text\n- ```python\n> ~~~\n%% literal\n````\n%% PRIVATE_CANARY %%\n"
    put(src, "index.md", body)
    sb.export(src, out)
    space = out / "space"
    exported = (space / "index.md").read_text()
    assert "- ```python" in exported and "%% literal" in exported
    assert "PRIVATE_CANARY" not in exported
    assert sb.check(space, json.loads((out / "manifest.json").read_text())) == []


def test_checker_rejects_comment_between_longer_closing_fence_and_next_fence(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "```\ncode\n````\n```\nmore code\n```\n")
    sb.export(src, out)
    space = out / "space"
    page = space / "index.md"
    page.write_text(page.read_text().replace("````\n", "````\n%% PRIVATE_CANARY %%\n"))
    manifest = json.loads((out / "manifest.json").read_text())
    manifest.update(sb._manifest({"index.md": page.read_bytes()}))
    assert "index.md: comment marker" in sb.check(space, manifest)


def test_checker_rejects_comment_marker_outside_code(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "`%% literal`\n")
    sb.export(src, out)
    space = out / "space"
    page = space / "index.md"
    page.write_text(page.read_text() + "%% hidden %%\n")
    manifest = json.loads((out / "manifest.json").read_text())
    manifest.update(sb._manifest({"index.md": page.read_bytes()}))
    assert "index.md: comment marker" in sb.check(space, manifest)


def test_scheme_words_in_prose_are_allowed(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "- [x] xrp-xrp_data: indicators\nmetadata: ok\n")
    sb.export(src, out)
    assert "xrp_data:" in (out / "space" / "index.md").read_text()


def test_inert_tags_and_literal_code(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "<br><sup>2</sup><sub>x</sub>\n```python\nprint(1)\n```\n")
    sb.export(src, out)
    assert sb.check(out / "space", json.loads((out / "manifest.json").read_text())) == []


@pytest.mark.parametrize("name", ["Library/Std/Journal/Journal.md", "library/new.md", "Library/index.md", "CONFIG.md", "nested/SETTINGS.md", "adjacency.md"])
def test_rejects_reserved_paths(tmp_path, name):
    src = tmp_path / "src"
    put(src, name, "note")
    with pytest.raises(sb.ExportError):
        sb.export(src, tmp_path / "out")


@pytest.mark.parametrize("frontmatter", ["title: 12", "title: null", "tags: string", "tags: [yes]", "title: a\ntitle: b"])
def test_invalid_public_frontmatter_fails(tmp_path, frontmatter):
    src = tmp_path / "src"
    put(src, "bad.md", f"---\n{frontmatter}\n---\nbody")
    with pytest.raises(sb.ExportError):
        sb.export(src, tmp_path / "out")


def test_case_unicode_collision_and_symlink(tmp_path, monkeypatch):
    src = tmp_path / "src"
    put(src, "가.md", "a")
    walk = sb.os.walk
    with monkeypatch.context() as mock:
        mock.setattr(sb.os, "walk", lambda *args, **kwargs: [(str(src), [], ["가.md", "가.md"])])
        with pytest.raises(sb.ExportError, match="collision"):
            sb.export(src, tmp_path / "out")
    assert sb.os.walk is walk
    (src / "link.md").symlink_to(src / "가.md")
    with pytest.raises(sb.ExportError, match="symlink"):
        sb.export(src, tmp_path / "out")


def test_path_traversal_rejected(tmp_path):
    src = tmp_path / "src"
    put(src, "index.md", "[escape](../outside.png)")
    with pytest.raises(sb.ExportError, match="path traversal"):
        sb.export(src, tmp_path / "out")


def test_tag_pages_from_public_frontmatter_only(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "---\ntags: [ai, domain/dev]\n---\nprose #paychain에서\n")
    put(src, "n.md", "---\ntags: [ai]\n---\nx\n")
    put(src, "d.md", "---\ntags: [secret]\ndraft: true\n---\nx\n")
    sb.export(src, out)
    space = out / "space"
    assert "[[index]]" in (space / "tags/ai.md").read_text() and "[[n]]" in (space / "tags/ai.md").read_text()
    assert (space / "tags/domain/dev.md").exists()
    assert not (space / "tags/secret.md").exists() and not list(space.glob("tags/paychain*"))
    assert "[[tags/ai|#ai]] (2)" in (space / "tags.md").read_text()
    assert sb.check(space, json.loads((out / "manifest.json").read_text())) == []


def test_feed_and_brand_files_in_web(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "---\ntitle: Home\n---\nhome\n")
    put(src, "old.md", "---\ntitle: Old\ndate: '2026-01-01'\nsecret: CANARY\n---\nBODYCANARY\n")
    put(src, "new.md", "---\ntitle: New & <b>\ndate: 2026-12-01\n---\nx\n")
    put(src, "draft.md", "---\ndate: '2026-12-31'\ndraft: true\n---\nx\n")
    sb.export(src, out, base_url="https://blog.example")
    feed = (out / "web" / "index.xml").read_text()
    assert feed.index("New &amp; &lt;b&gt;") < feed.index("Old")
    assert "https://blog.example/new" in feed and "draft" not in feed
    assert "CANARY" not in feed and "BODYCANARY" not in feed and "2026-01-01" not in (out / "space" / "old.md").read_text()
    assert {p.name for p in (out / "web").iterdir()} == sb.WEB_FILES


def test_nav_lists_only_present_sections(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "home\n")
    put(src, "Atlas/Notes/a.md", "a\n")
    put(src, "Efforts/Sleeping/b.md", "b\n")
    sb.export(src, out)
    nav = json.loads((out / "web" / "nav.json").read_text())
    assert [i["label"] for i in nav["footer"]] == ["위키", "아카이브"]
    assert nav["header"][:2] == nav["footer"] and {"href": "/health/", "label": "시스템 상태"} in nav["header"]


def test_quartz_redirect_map(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "home\n")
    put(src, "A/Node_&_Validator.md", "x\n")
    put(src, "A/r & d 100%?.md", "x\n")
    sb.export(src, out)
    redirects = (out / "redirects.map.conf").read_text()
    assert '"/A/Node_-and-_Validator" "/A/Node_&_Validator";' in redirects
    assert '"/A/r--and--d-100-percent" "/A/r & d 100%?";' in redirects
    assert '"/A/" "/A";' in redirects
    assert not (out / "space" / "redirects.map.conf").exists()


def test_every_folder_gets_a_listing_page(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "home\n")
    put(src, "A/B/n1.md", "one\n")
    put(src, "A/n2.md", "two\n")
    put(src, "A/n2/child.md", "clash note and folder\n")
    sb.export(src, out)
    space = out / "space"
    a = (space / "A.md").read_text()
    assert "[[A/B|B/]]" in a and "[[A/n2|n2/]]" in a
    assert "[[A/B/n1|n1]]" in (space / "A/B.md").read_text()
    n2 = (space / "A/n2.md").read_text()
    assert n2.startswith("---") and "two" in n2 and "[[A/n2/child|child]]" in n2
    assert sb.check(space, json.loads((out / "manifest.json").read_text())) == []


def test_relative_parent_link_inside_tree_resolves(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "[[a/b/doc]]\n")
    put(src, "a/b/doc.md", "![d](../img/x.png)\n")
    (src / "a/img").mkdir(parents=True)
    (src / "a/img/x.png").write_bytes(b"\x89PNG")
    sb.export(src, out)
    assert (out / "space" / "a/img/x.png").exists()


def test_nested_index_maps_to_folder_page_and_rewrites_links(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "[[Atlas/index#part|map]] [map](Atlas/index.md#part)\n")
    put(src, "Atlas/index.md", "---\ntitle: Atlas\n---\n[[index.md|home]]\n")
    sb.export(src, out)
    space = out / "space"
    assert (space / "Atlas.md").is_file()
    assert not (space / "Atlas/index.md").exists()
    assert "[[Atlas#part|map]]" in (space / "index.md").read_text()
    assert "[map](/Atlas#part)" in (space / "index.md").read_text()
    assert "[[Atlas]]" in (space / "adjacency.md").read_text()
    assert sb.check(space, json.loads((out / "manifest.json").read_text())) == []


def test_nested_index_collision_fails(tmp_path):
    src = tmp_path / "src"
    put(src, "atlas.md", "a")
    put(src, "Atlas/index.md", "b")
    with pytest.raises(sb.ExportError, match="collision"):
        sb.export(src, tmp_path / "out")


def test_code_and_unused_reference_do_not_authorize_assets(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "`![[code.png]]`\n\n```text\n![[code.png]]\n```\n\n[unused]: orphan.png\n")
    put(src, "code.png", b"code")
    put(src, "orphan.png", b"orphan")
    sb.export(src, out)
    assert not (out / "space/code.png").exists()
    assert not (out / "space/orphan.png").exists()


def test_checker_independent_policy_even_with_updated_hash(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "ok")
    sb.export(src, out)
    put(out / "space", "index.md", '---\ntitle: ok\nsecret: canary\n---\n```space-style\nx\n```\n[bad](data:x)')
    manifest = sb._manifest({p.relative_to(out / "space").as_posix(): p.read_bytes() for p in (out / "space").rglob("*") if p.is_file()})
    result = "\n".join(sb.check(out / "space", manifest))
    assert "forbidden frontmatter" in result
    assert "forbidden fence" in result
    assert "forbidden URL scheme" in result


def test_cli(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "hello")
    for args in [("export", src, out), ("check", out)]:
        result = subprocess.run([sys.executable, str(MODULE), *map(str, args)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("body", [
    "- item\n\n    ```\n    code\n\n%% PRIVATE_CANARY %%\n",
    "1. item\n   ```\n   code\n%% PRIVATE_CANARY %%\n",
])
def test_fence_on_list_continuation_hides_following_comment(tmp_path, body):
    # A fence on an item's continuation line is tracked; when the item ends before the fence closes the note fails
    # closed. Either way the private comment never reaches the export.
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "---\ntitle: Test\n---\n" + body)
    try:
        sb.export(src, out)
    except sb.ExportError:
        return
    assert "PRIVATE_CANARY" not in (out / "space/index.md").read_text(encoding="utf-8")


def test_closed_fence_in_list_item_keeps_code_and_hides_comment(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "---\ntitle: Test\n---\n1. step\n   ```rust\n   let x = 1; // %% literal\n   ```\n%% PRIVATE_CANARY %%\nend\n")
    sb.export(src, out)
    text = (out / "space/index.md").read_text(encoding="utf-8")
    assert "PRIVATE_CANARY" not in text and "// %% literal" in text and "end" in text


def test_inline_code_at_list_start_and_fence_after_list_are_allowed(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "---\ntitle: Test\n---\n- ```inline``` text\n\nafter list\n\n```\nlit %% x\n```\n%% PRIVATE_CANARY %%\nend\n")
    sb.export(src, out)
    text = (out / "space/index.md").read_text(encoding="utf-8")
    assert "PRIVATE_CANARY" not in text and "lit %% x" in text and "end" in text


def test_builder_stamp_includes_static_reader_source_bytes(tmp_path, monkeypatch):
    import importlib.util
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("sb_publish_pin", root / "ops/sb-publish.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    import hashlib
    assert module.BUILDER == hashlib.sha256(
        module._SELF + module._EXPORTER + module.TEMPLATE + module.LIBRARY + module.UI + module.RENDERER
    ).hexdigest()
    assert module.TEMPLATE == (root / "site/sb-blog-nginx.conf").read_bytes()
    assert module.UI == (root / "site/reader_ui.py").read_bytes()
    assert module.RENDERER == (root / "site/static_reader.py").read_bytes()
    source = (root / "ops/sb-publish.py").read_text(encoding="utf-8")
    assert "TEMPLATE.decode('utf-8')" in source.split("def stage", 1)[1].split("def open_generation", 1)[0]


def test_nested_list_fence_dedent_to_parent_never_publishes_comment(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    body = "- a\n  - b\n    - c\n      ```\n      code\n  %% PRIVATE_CANARY %%\nend\n"
    put(src, "index.md", "---\ntitle: Test\n---\n" + body)
    try:
        sb.export(src, out)
    except sb.ExportError:
        return
    assert "PRIVATE_CANARY" not in (out / "space/index.md").read_text(encoding="utf-8")


def test_overindented_marker_inside_fence_does_not_close_it(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    body = "  ```\n    ```\n  ```\n%% PRIVATE_CANARY %%\nend\n"
    put(src, "index.md", "---\ntitle: Test\n---\n" + body)
    sb.export(src, out)
    assert "PRIVATE_CANARY" not in (out / "space/index.md").read_text(encoding="utf-8")


def test_quoted_prose_with_inline_triple_backticks_is_allowed(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "index.md", "---\ntitle: Test\n---\n> use ```code``` here\n")
    sb.export(src, out)
    assert "use ```code``` here" in (out / "space/index.md").read_text(encoding="utf-8")


def test_fence_after_child_item_at_parent_column_then_leaving_list(tmp_path):
    # Parent item content column 2, child item at column 4; the fence opens at column 2 (inside the parent).
    src, out = tmp_path / "src", tmp_path / "out"
    body = "- a\n  - child\n  ```\n  code\n%% PRIVATE_CANARY %%\nend\n"
    put(src, "index.md", "---\ntitle: Test\n---\n" + body)
    try:
        sb.export(src, out)
    except sb.ExportError:
        return
    assert "PRIVATE_CANARY" not in (out / "space/index.md").read_text(encoding="utf-8")


def test_top_level_indented_code_example_is_not_a_list(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    body = "para\n\n    - not a list\n    code\n\n```\nlit\n```\n%% PRIVATE_CANARY %%\nend\n"
    put(src, "index.md", "---\ntitle: Test\n---\n" + body)
    try:
        sb.export(src, out)
    except sb.ExportError:
        return
    text = (out / "space/index.md").read_text(encoding="utf-8")
    assert "PRIVATE_CANARY" not in text and "end" in text


def test_authored_home_lookalike_list_is_preserved(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "Atlas/Maps/A.md", "---\ntitle: A\n---\na\n")
    put(src, "Atlas/Maps/B.md", "---\ntitle: B\n---\nb\n")
    put(src, "index.md", "---\ntitle: Home\n---\n## 도메인\n\n- [[Atlas/Maps/A]] was superseded by [[Atlas/Maps/B]]\n\n## 전체 목록\n\n- Wiki\n")
    sb.export(src, out)
    assert "was superseded by" in (out / "space/index.md").read_text(encoding="utf-8")


def test_home_adjacency_keeps_dotted_page_edge(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    put(src, "Atlas/Notes/development/Software_3.0.md", "---\ntitle: Software 3.0\n---\n## 2026-10-20 업데이트\n\n### head\n")
    put(src, "index.md", "---\ntitle: Home\n---\n## 도메인\n\n## 전체 목록\n\n- Wiki\n")
    sb.export(src, out)
    adjacency = (out / "space/adjacency.md").read_text(encoding="utf-8")
    home_block = adjacency.split("## [[index]]", 1)[1].split("Incoming:", 1)[0]
    assert "Atlas/Notes/development/Software_3.0" in home_block
