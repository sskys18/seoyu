import subprocess
from pathlib import Path

import pytest

from ops.change_policy import inspect_range


@pytest.fixture
def repository(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Synthetic")
    git("config", "user.email", "fixture@example.invalid")

    def revision():
        git("add", "-f", "--", ".")
        git("commit", "-qm", "synthetic")
        return git("rev-parse", "HEAD")

    (tmp_path / "source").write_text("base")
    base = revision()

    def propose(name, data, remove=False):
        path = tmp_path / name
        if data is None:
            path.symlink_to("source")
        else:
            path.write_bytes(data)
        head = revision()
        if remove:
            path.unlink()
            head = revision()
        git("checkout", "--detach", "-q", base)
        return base, head

    return propose


def test_clean_source(repository):
    assert inspect_range(*repository("module.py", b"raise RuntimeError()")) == (1, 1)


def test_exact_reviewed_compose_template(repository):
    template = Path(__file__).resolve().parents[1] / ".env.example"
    assert inspect_range(*repository(".env.example", template.read_bytes())) == (1, 1)


def test_changed_template_rejected_even_if_removed(repository):
    with pytest.raises(ValueError, match="restricted path"):
        inspect_range(
            *repository(".env.example", b"SEOYU_OWNER_IDS=synthetic", remove=True)
        )


@pytest.mark.parametrize(
    ("name", "data"),
    [
        (".env", b"x"),
        ("link", None),
        ("dump", b"\0"),
        ("data.sqlite", b"test"),
        ("file", b"-----BEGIN " + b"PRIVATE KEY-----"),
    ],
)
def test_rejects_even_if_removed_in_later_revision(repository, name, data):
    with pytest.raises(ValueError):
        inspect_range(*repository(name, data, True))
