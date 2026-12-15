import copy
import io
import os
import shutil
import subprocess
import tarfile

import pytest

from ops import source_archive


def git_env(home):
    return {
        **os.environ,
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


def run_git(repository, *args, env=None, stdout=subprocess.PIPE):
    return subprocess.run(
        ["git", "-C", str(repository), *args],
        check=True,
        env=env or git_env(repository.parent),
        stdout=stdout,
        stderr=subprocess.PIPE,
    )


def write_archive(repository, commit, path):
    with path.open("wb") as output:
        run_git(
            repository,
            "archive",
            "--format=tar",
            "--prefix=seoyu/",
            commit,
            stdout=output,
        )


def make_checkout(tmp_path, files=None, *, symlink=None):
    if shutil.which("git") is None:
        pytest.skip("Git is required for synthetic source archive tests")
    repository = tmp_path / "fixture-checkout"
    repository.mkdir()
    env = git_env(tmp_path)
    run_git(repository, "init", "--quiet", env=env)
    run_git(repository, "config", "user.name", "Synthetic Fixture", env=env)
    run_git(
        repository,
        "config",
        "user.email",
        "fixture@example.invalid",
        env=env,
    )

    source_files = files or {
        "README.txt": b"synthetic source\n",
        "nested/module.py": b"value = 'fixture'\n",
        "bin/tool": b"#!/bin/sh\necho fixture\n",
    }
    for name, content in source_files.items():
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        if name == "bin/tool":
            path.chmod(0o755)
    if symlink is not None:
        link_name, link_target = symlink
        link_path = repository / link_name
        link_path.parent.mkdir(parents=True, exist_ok=True)
        link_path.symlink_to(link_target)

    run_git(repository, "add", "--all", env=env)
    run_git(repository, "commit", "--quiet", "-m", "synthetic fixture", env=env)
    commit = run_git(repository, "rev-parse", "HEAD", env=env).stdout.decode().strip()
    archive = tmp_path / "source.tar"
    write_archive(repository, commit, archive)
    return {
        "repository": repository,
        "archive": archive,
        "commit": commit,
        "env": env,
    }


def rewrite_archive(
    case,
    output,
    *,
    omit=None,
    duplicate=None,
    extra=None,
    traversal=None,
    symlink=None,
    content_change=None,
    mode_change=None,
):
    omit = set(omit or ())
    with (
        tarfile.open(case["archive"], "r:") as original,
        tarfile.open(
            output,
            "w",
            format=tarfile.PAX_FORMAT,
            pax_headers={"comment": case["commit"]},
        ) as rewritten,
    ):
        duplicate_member = None
        for member in original.getmembers():
            if member.name in omit:
                continue
            copied = copy.copy(member)
            if copied.name == mode_change:
                copied.mode = 0o755
            if copied.name == symlink:
                copied.type = tarfile.SYMTYPE
                copied.linkname = "../../outside"
                copied.size = 0
                rewritten.addfile(copied)
                continue
            if copied.type == tarfile.REGTYPE:
                source = original.extractfile(member)
                assert source is not None
                content = source.read()
                source.close()
                if copied.name == content_change:
                    content = b"modified source\n"
                copied.size = len(content)
                rewritten.addfile(copied, io.BytesIO(content))
            else:
                rewritten.addfile(copied)
            if copied.name == duplicate:
                duplicate_member = member

        if duplicate_member is not None:
            copied = copy.copy(duplicate_member)
            content = original.extractfile(duplicate_member)
            assert content is not None
            rewritten.addfile(copied, content)
        if extra is not None:
            info = tarfile.TarInfo(extra)
            info.mode = 0o644
            content = b"extra fixture member\n"
            info.size = len(content)
            rewritten.addfile(info, io.BytesIO(content))
        if traversal is not None:
            info = tarfile.TarInfo(traversal)
            info.mode = 0o644
            content = b"traversal fixture member\n"
            info.size = len(content)
            rewritten.addfile(info, io.BytesIO(content))


def verify(case, *, archive=None, expected_commit=None):
    return source_archive.verify_source_archive(
        archive or case["archive"],
        case["repository"],
        expected_commit or case["commit"],
    )


def test_verifies_git_archive_content_paths_modes_and_commit(tmp_path):
    case = make_checkout(tmp_path)

    result = verify(case)

    assert result.source_commit == case["commit"]
    assert result.file_count == 3
    assert result.directory_count == 3


@pytest.mark.parametrize("change", ["tracked", "untracked"])
def test_rejects_dirty_or_untracked_checkout(tmp_path, change):
    case = make_checkout(tmp_path)
    if change == "tracked":
        (case["repository"] / "README.txt").write_bytes(b"local modification\n")
    else:
        (case["repository"] / "untracked.txt").write_bytes(b"not committed\n")

    with pytest.raises(source_archive.SourceArchiveError, match="not clean"):
        verify(case)


def test_rejects_wrong_expected_commit(tmp_path):
    case = make_checkout(tmp_path)

    with pytest.raises(source_archive.SourceArchiveError, match="commit"):
        verify(case, expected_commit="0" * len(case["commit"]))


def test_rejects_archive_from_different_commit_with_identical_tree(tmp_path):
    case = make_checkout(tmp_path)
    tree = (
        run_git(
            case["repository"],
            "rev-parse",
            f"{case['commit']}^{{tree}}",
            env=case["env"],
        )
        .stdout.decode()
        .strip()
    )
    alternate = (
        run_git(
            case["repository"],
            "commit-tree",
            tree,
            "-m",
            "different synthetic commit",
            env=case["env"],
        )
        .stdout.decode()
        .strip()
    )
    wrong_archive = tmp_path / "wrong-commit.tar"
    write_archive(case["repository"], alternate, wrong_archive)

    with pytest.raises(source_archive.SourceArchiveError, match="commit ID"):
        verify(case, archive=wrong_archive)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("extra", "member set mismatch"),
        ("missing", "member set mismatch"),
        ("private", "private evidence"),
        ("duplicate", "duplicate"),
        ("traversal", "unsafe"),
        ("symlink", "link"),
        ("content", "content"),
        ("mode", "mode mismatch"),
    ],
)
def test_rejects_nonexact_or_unsafe_archive_members(tmp_path, change, message):
    case = make_checkout(tmp_path)
    archive = tmp_path / "changed.tar"
    if change == "extra":
        rewrite_archive(case, archive, extra="seoyu/untracked.txt")
    elif change == "missing":
        rewrite_archive(case, archive, omit={"seoyu/README.txt"})
    elif change == "private":
        rewrite_archive(case, archive, extra="seoyu/evidence/private-note.json")
    elif change == "duplicate":
        rewrite_archive(case, archive, duplicate="seoyu/README.txt")
    elif change == "traversal":
        rewrite_archive(case, archive, traversal="seoyu/../escape.txt")
    elif change == "symlink":
        rewrite_archive(case, archive, symlink="seoyu/README.txt")
    elif change == "content":
        rewrite_archive(case, archive, content_change="seoyu/README.txt")
    else:
        rewrite_archive(case, archive, mode_change="seoyu/README.txt")

    with pytest.raises(source_archive.SourceArchiveError, match=message):
        verify(case, archive=archive)


@pytest.mark.parametrize("private_root", ["evidence", ".gjc"])
def test_rejects_private_evidence_in_trusted_tree(tmp_path, private_root):
    case = make_checkout(
        tmp_path,
        files={
            "README.txt": b"synthetic source\n",
            f"{private_root}/private-note.json": b"synthetic private evidence\n",
        },
    )

    with pytest.raises(source_archive.SourceArchiveError, match="private evidence"):
        verify(case)


def test_rejects_links_in_trusted_git_tree(tmp_path):
    case = make_checkout(tmp_path, symlink=("linked-file", "README.txt"))

    with pytest.raises(source_archive.SourceArchiveError, match="link"):
        verify(case)


def test_rejects_symlinked_archive_file(tmp_path):
    case = make_checkout(tmp_path)
    alias = tmp_path / "archive-link.tar"
    alias.symlink_to(case["archive"])

    with pytest.raises(source_archive.SourceArchiveError, match="unsafe"):
        verify(case, archive=alias)


def test_cli_reports_verified_fixture_commit(tmp_path, capsys):
    case = make_checkout(tmp_path)

    status = source_archive.main(
        [
            "--archive",
            str(case["archive"]),
            "--repository",
            str(case["repository"]),
            "--source-commit",
            case["commit"],
        ]
    )

    assert status == 0
    assert case["commit"] in capsys.readouterr().out
