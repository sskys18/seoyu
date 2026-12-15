from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

SITE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SITE))

import prepare


def put(root: Path, relative: str, content: str | bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
    return path


def test_prepare_strips_frontmatter_and_private_comments(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    put(
        source,
        "Atlas/Notes/guide.md",
        "---\ntitle: FRONTMATTER_CANARY\ndate: 2026-12-15\n---\n"
        "# Public guide\n\nVisible text. %% COMMENT_CANARY %%\n",
    )
    destination = tmp_path / "prepared"

    digests = prepare.prepare_content(source, destination, ["Atlas/Notes/guide.md"])

    prepared = (destination / "Atlas/Notes/guide.md").read_bytes()
    assert digests == {"Atlas/Notes/guide.md": hashlib.sha256(prepared).hexdigest()}
    assert b"Public guide" in prepared and b"Visible text." in prepared
    assert b"FRONTMATTER_CANARY" not in prepared
    assert b"date: 2026-12-15" not in prepared
    assert b"COMMENT_CANARY" not in prepared


def test_prepare_only_reads_explicit_paths_and_rejects_path_traversal(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    put(source, "public.md", "# Public\n")
    put(source, "private.md", "PRIVATE_UNAPPROVED_CANARY\n")
    destination = tmp_path / "prepared"

    prepare.prepare_content(source, destination, ["public.md"])

    assert (destination / "public.md").is_file()
    assert not (destination / "private.md").exists()
    with pytest.raises(ValueError, match="visible relative"):
        prepare.prepare_content(source, tmp_path / "rejected", ["../private.md"])
    assert not (tmp_path / "rejected").exists()


def test_prepare_rejects_symlinked_source_roots_and_files(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    target = put(tmp_path, "outside.md", "# Outside\n")
    (source / "linked.md").symlink_to(target)

    with pytest.raises(ValueError, match="regular files"):
        prepare.prepare_content(source, tmp_path / "prepared", ["linked.md"])
    assert not (tmp_path / "prepared").exists()

    source_link = tmp_path / "source-link"
    source_link.symlink_to(source, target_is_directory=True)
    with pytest.raises(ValueError, match="directory path"):
        prepare.prepare_content(source_link, tmp_path / "other", ["linked.md"])
    assert not (tmp_path / "other").exists()


@pytest.mark.parametrize(
    "frontmatter",
    ["---\ndraft: true\n---\n", "+++\nprivate = true\n+++\n"],
)
def test_prepare_rejects_private_frontmatter_instead_of_publishing_its_body(
    tmp_path: Path, frontmatter: str
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    put(source, "note.md", frontmatter + "PRIVATE_BODY_CANARY\n")

    with pytest.raises(ValueError, match="private or publication metadata"):
        prepare.prepare_content(source, tmp_path / "prepared", ["note.md"])
    assert not (tmp_path / "prepared").exists()


def test_cli_builds_a_static_home_from_a_real_local_fixture(tmp_path: Path) -> None:
    source = tmp_path / "vault"
    source.mkdir()
    put(
        source,
        "Atlas/Notes/guide.md",
        "---\ntitle: PRIVATE_FRONTMATTER_CANARY\ndate: 2026-12-15\n---\n"
        "# Public guide\n\nThe visible guide body.\n\n"
        "%% PRIVATE_COMMENT_CANARY %%\n",
    )
    put(source, "quick-start.md", "# Quick start\n\nLocal fixture content.\n")
    put(source, "Drafts/not-approved.md", "UNAPPROVED_CONTENT_CANARY\n")
    output = tmp_path / "static-site"

    result = subprocess.run(
        [
            sys.executable,
            str(SITE / "gen_home.py"),
            "--source",
            str(source),
            "--output",
            str(output),
            "--approved",
            "Atlas/Notes/guide.md",
            "--approved",
            "quick-start.md",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "no deployment was attempted" in result.stdout
    assert (output / "index.html").is_file()
    assert (output / "documents/Atlas/Notes/guide.html").is_file()
    assert (output / "documents/quick-start.html").is_file()
    home = (output / "index.html").read_text(encoding="utf-8")
    pages = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(output.rglob("*.html"))
        if path.name != "index.html" or path.parent != output
    )
    built = home + pages
    assert "Public guide" in pages and "Quick start" in pages
    assert 'href="documents/Atlas/Notes/guide.html"' in home
    for canary in (
        "PRIVATE_FRONTMATTER_CANARY",
        "PRIVATE_COMMENT_CANARY",
        "UNAPPROVED_CONTENT_CANARY",
    ):
        assert canary not in built
    assert "default-src 'none'" in built
    assert "script-src 'none'" in built
    assert "<script" not in built.lower()
    assert "https://" not in built and "http://" not in built
    assert sorted(
        path.relative_to(output).as_posix() for path in output.rglob("*")
    ) == [
        "documents",
        "documents/Atlas",
        "documents/Atlas/Notes",
        "documents/Atlas/Notes/guide.html",
        "documents/quick-start.html",
        "index.html",
    ]


def test_cli_rejects_symlinked_approved_file_without_output(tmp_path: Path) -> None:
    source = tmp_path / "vault"
    source.mkdir()
    target = put(tmp_path, "outside.md", "# Outside\n")
    (source / "linked.md").symlink_to(target)
    output = tmp_path / "static-site"

    result = subprocess.run(
        [
            sys.executable,
            str(SITE / "gen_home.py"),
            "--source",
            str(source),
            "--output",
            str(output),
            "--approved",
            "linked.md",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert not output.exists()


def test_cli_refuses_output_symlink_without_changing_its_target(tmp_path: Path) -> None:
    source = tmp_path / "vault"
    source.mkdir()
    put(source, "guide.md", "# Public\n")
    target = tmp_path / "existing"
    target.mkdir()
    marker = put(target, "keep.txt", "unchanged\n")
    output = tmp_path / "static-site"
    output.symlink_to(target, target_is_directory=True)

    result = subprocess.run(
        [
            sys.executable,
            str(SITE / "gen_home.py"),
            "--source",
            str(source),
            "--output",
            str(output),
            "--approved",
            "guide.md",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert output.is_symlink()
    assert marker.read_text(encoding="utf-8") == "unchanged\n"
