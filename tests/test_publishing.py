import hashlib

import pytest

from workspace.publishing.project import build_projection


def _write(root, relative, content):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


def test_build_projection_is_local_and_rejects_html_injection(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    digest = _write(
        source, "guide/start.md", b"# Public guide\n<script>alert(1)</script>\n"
    )
    # The raw-markup check fails closed rather than projecting executable input.
    destination = tmp_path / "site"
    with pytest.raises(ValueError, match="raw HTML"):
        build_projection(source, destination, {"guide/start.md": digest})
    assert not destination.exists()

    (source / "guide/start.md").write_bytes(
        b"# Public guide\n\nLiteral < 3 & 4 > 2\n\n"
        b"- Use `plain text`.\n\n```text\nsafe < 4 & sound\n```\n"
    )
    digest = hashlib.sha256((source / "guide/start.md").read_bytes()).hexdigest()
    build_projection(source, destination, {"guide/start.md": digest})

    index = (destination / "index.html").read_text(encoding="utf-8")
    page = (destination / "documents/guide/start.html").read_text(encoding="utf-8")
    assert 'href="documents/guide/start.html"' in index
    assert "<h1>Public guide</h1>" in page
    assert "<p>Literal &lt; 3 &amp; 4 &gt; 2</p>" in page
    assert "<li>Use `plain text`.</li>" in page
    assert "<pre><code>safe &lt; 4 &amp; sound</code></pre>" in page
    assert "<script" not in page
    assert "script-src 'none'" in page
    assert "connect-src 'none'" in page
    assert "https://" not in index + page


@pytest.mark.parametrize(
    ("approved_path", "source_path", "source_bytes", "digest_kind"),
    [
        ("../outside.md", "guide.md", b"safe\n", "valid"),
        (".private.md", ".private.md", b"safe\n", "valid"),
        ("guide.md", "guide.md", b"changed\n", "drift"),
        ("guide.md", "guide.md", b"---\nprivate: true\n---\ntext\n", "valid"),
        ("guide.md", "guide.md", b"[run](javascript:alert(1))\n", "valid"),
        ("guide.md", "guide.md", b"safe\n", "invalid-format"),
    ],
)
def test_rejects_unsafe_or_drifting_inputs(
    tmp_path, approved_path, source_path, source_bytes, digest_kind
):
    source = tmp_path / "source"
    source.mkdir()
    digest = _write(source, source_path, source_bytes)
    if digest_kind == "drift":
        digest = hashlib.sha256(b"expected different bytes\n").hexdigest()
    elif digest_kind == "invalid-format":
        digest = "not-a-sha256"
    destination = tmp_path / "site"

    with pytest.raises(ValueError):
        build_projection(source, destination, {approved_path: digest})
    assert not destination.exists()


def test_rejects_unapproved_file_and_preserves_existing_destination(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    approved_digest = _write(source, "guide.md", b"safe\n")
    _write(source, "extra.md", b"not approved\n")
    destination = tmp_path / "site"
    with pytest.raises(ValueError, match="unapproved"):
        build_projection(source, destination, {"guide.md": approved_digest})
    assert not destination.exists()

    destination.mkdir()
    sentinel = destination / "existing.txt"
    sentinel.write_text("unchanged", encoding="utf-8")
    (source / "extra.md").unlink()
    with pytest.raises(ValueError, match="already exists"):
        build_projection(source, destination, {"guide.md": approved_digest})
    assert sentinel.read_text(encoding="utf-8") == "unchanged"


def test_rejects_symlinks_and_hidden_entries(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    target = tmp_path / "target.md"
    target.write_bytes(b"safe\n")
    (source / "guide.md").symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        build_projection(
            source,
            tmp_path / "site",
            {"guide.md": hashlib.sha256(b"safe\n").hexdigest()},
        )

    (source / "guide.md").unlink()
    (source / ".secret").write_text("private", encoding="utf-8")
    with pytest.raises(ValueError, match="hidden"):
        build_projection(source, tmp_path / "site", {})

    source_link = tmp_path / "source-link"
    source_link.symlink_to(source, target_is_directory=True)
    with pytest.raises(ValueError, match="real directory"):
        build_projection(source_link, tmp_path / "other-site", {})


def test_empty_approval_builds_empty_projection(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    destination = tmp_path / "site"

    build_projection(source, destination, {})

    assert (destination / "index.html").is_file()
    assert not (destination / "documents").exists()
