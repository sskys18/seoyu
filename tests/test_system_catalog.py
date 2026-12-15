import os

import pytest

from ops.system_catalog import CatalogError, check_catalog, main


def put(root, relative, contents=""):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    return path


def prepare(root, documents=None):
    put(root, "src/app.py", "print('app')\n")
    put(root, "src/templates/page.html.j2", "<main></main>\n")
    documents = documents or {
        "docs/system/application.md": (
            "Covers: src/**/*.py\nCovers: src/templates/**/*.j2\n"
        )
    }
    for relative, contents in documents.items():
        put(root, relative, contents)


def test_explicit_roots_and_globs_are_deterministic(tmp_path):
    prepare(tmp_path)

    report = check_catalog(tmp_path, ["src"])

    assert report.source_paths == 2
    assert report.documents == 1
    assert report.patterns == 2
    assert check_catalog(tmp_path, ["src"]) == report


def test_requires_every_code_and_template_path_exactly_once(tmp_path):
    prepare(
        tmp_path,
        {
            "docs/system/application.md": "Covers: src/**/*.py\n",
        },
    )
    with pytest.raises(CatalogError, match="uncovered source paths"):
        check_catalog(tmp_path, ["src"])

    put(tmp_path, "docs/system/application.md", "Covers: src/**/*.py\n")
    put(
        tmp_path,
        "docs/system/templates.md",
        "Covers: src/**/*.j2\nCovers: src/templates/page.html.j2\n",
    )
    with pytest.raises(CatalogError, match="covered more than once"):
        check_catalog(tmp_path, ["src"])


def test_rejects_duplicate_pattern_and_orphan_pattern(tmp_path):
    prepare(
        tmp_path,
        {
            "docs/system/a.md": "Covers: src/**/*.py\n",
            "docs/system/b.md": "Covers: src/**/*.py\n",
        },
    )
    with pytest.raises(CatalogError, match="duplicate Covers pattern"):
        check_catalog(tmp_path, ["src"])

    put(
        tmp_path,
        "docs/system/a.md",
        "Covers: src/**/*.py\nCovers: src/missing/*.py\n",
    )
    put(tmp_path, "docs/system/b.md", "Covers: src/templates/**/*.j2\n")
    with pytest.raises(CatalogError, match="orphan Covers pattern"):
        check_catalog(tmp_path, ["src"])


@pytest.mark.parametrize(
    "pattern",
    ["../src/**/*.py", "/src/**/*.py", "src/../src/**/*.py", "src\\*.py"],
)
def test_rejects_escaping_and_non_posix_patterns(tmp_path, pattern):
    prepare(tmp_path, {"docs/system/application.md": f"Covers: {pattern}\n"})
    with pytest.raises(CatalogError, match="Covers pattern"):
        check_catalog(tmp_path, ["src"])


def test_source_roots_must_be_explicit_nonoverlapping_and_inside_checkout(tmp_path):
    prepare(tmp_path)
    with pytest.raises(CatalogError, match="duplicate source root"):
        check_catalog(tmp_path, ["src", "src"])
    with pytest.raises(CatalogError, match="overlapping source roots"):
        check_catalog(tmp_path, ["src", "src/templates"])
    with pytest.raises(CatalogError, match="repository-relative"):
        check_catalog(tmp_path, ["../outside"])


def test_rejects_symlinks_in_source_and_docs_trees(tmp_path):
    prepare(tmp_path)
    outside = put(tmp_path.parent, f"{tmp_path.name}-outside.py", "pass\n")
    try:
        os.symlink(outside, tmp_path / "src/linked.py")
        with pytest.raises(CatalogError, match="symlink"):
            check_catalog(tmp_path, ["src"])
        (tmp_path / "src/linked.py").unlink()

        os.symlink(outside, tmp_path / "docs/system/linked.md")
        with pytest.raises(CatalogError, match="symlink"):
            check_catalog(tmp_path, ["src"])
    finally:
        outside.unlink(missing_ok=True)


def test_changed_source_requires_each_affected_document_to_change(tmp_path):
    prepare(
        tmp_path,
        {
            "docs/system/app.md": "Covers: src/**/*.py\n",
            "docs/system/templates.md": "Covers: src/templates/**/*.j2\n",
        },
    )
    with pytest.raises(CatalogError, match="affected system documents"):
        check_catalog(tmp_path, ["src"], changed_paths=["src/app.py"])

    report = check_catalog(
        tmp_path,
        ["src"],
        changed_paths=["src/app.py", "docs/system/app.md"],
    )
    assert report.source_paths == 2


def test_changed_new_source_uses_patterns_and_rejects_duplicate_changes(tmp_path):
    prepare(tmp_path)
    with pytest.raises(CatalogError, match="affected system documents"):
        check_catalog(tmp_path, ["src"], changed_paths=["src/new.py"])
    with pytest.raises(CatalogError, match="duplicate changed path"):
        check_catalog(
            tmp_path,
            ["src"],
            changed_paths=["src/app.py", "src/app.py", "docs/system/application.md"],
        )


def test_private_invocation_does_not_disclose_paths_or_contents(tmp_path, capsys):
    put(tmp_path, "docs/system/private-notes.md", "secret-document-content\n")

    result = main(
        [
            "--private",
            "--repo-root",
            str(tmp_path),
            "--source-root",
            "secret-source-root",
        ]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert captured.out == ""
    assert captured.err == "private system catalog check failed\n"
    assert "secret" not in captured.out + captured.err
