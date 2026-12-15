import fcntl
import hashlib
import importlib.util
import os
import stat
import subprocess
from pathlib import Path

import pytest

BUNDLE_SOURCE = Path(__file__).resolve().parents[1] / "mac/ci-usage/bundle.py"
SPEC = importlib.util.spec_from_file_location("seoyu_ci_usage_bundle", BUNDLE_SOURCE)
bundle = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bundle)


def git(repository, *arguments):
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
    result = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def write_file(root, relative, contents):
    path = root / relative
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(contents)
    path.chmod(0o600)
    return hashlib.sha256(contents).hexdigest()


def commit(repository, message):
    git(repository, "add", "--all")
    git(repository, "commit", "--quiet", "-m", message)
    return git(repository, "rev-parse", "HEAD")


def make_checkout(fixture):
    checkout = fixture / "checkout"
    checkout.mkdir()
    git(checkout, "init", "--quiet", "--initial-branch=main")
    git(checkout, "config", "user.name", "Synthetic bundle test")
    git(checkout, "config", "user.email", "bundle-test@example.invalid")
    contents = {
        "monitor.py": b"# synthetic monitor\n",
        "launchd.py": b"# synthetic launchd renderer\n",
        "bundle.py": b"# synthetic bundle source\n",
    }
    hashes = {
        name: write_file(checkout, f"mac/ci-usage/{name}", value)
        for name, value in contents.items()
    }
    return checkout, commit(checkout, "synthetic release"), hashes, contents


def install(fixture, checkout, revision, hashes):
    return bundle.install_bundle(
        checkout,
        fixture,
        trusted_commit=revision,
        expected_sha256=hashes,
    )


def current_target(fixture):
    return os.readlink(fixture / ".ci-usage-bundle" / "current")


def test_installs_exact_blobs_as_a_private_versioned_offline_fixture(tmp_path):
    checkout, revision, hashes, contents = make_checkout(tmp_path)

    generation = install(tmp_path, checkout, revision, hashes)

    assert generation == tmp_path / ".ci-usage-bundle" / "versions" / revision
    assert current_target(tmp_path) == f"versions/{revision}"
    assert stat.S_IMODE(generation.stat().st_mode) == 0o700
    assert stat.S_IMODE((generation / "monitor.py").stat().st_mode) == 0o600
    for name, expected in contents.items():
        assert (generation / name).read_bytes() == expected
    assert not (tmp_path / "Library").exists()


@pytest.mark.parametrize("change", ["tracked", "untracked"])
def test_rejects_dirty_checkout_before_creating_runtime(tmp_path, change):
    checkout, revision, hashes, _contents = make_checkout(tmp_path)
    if change == "tracked":
        with (checkout / "mac/ci-usage/monitor.py").open("ab") as stream:
            stream.write(b"dirty\n")
    else:
        (checkout / "untracked.txt").write_text("dirty\n", encoding="utf-8")

    with pytest.raises(bundle.BundleError, match="not clean"):
        install(tmp_path, checkout, revision, hashes)
    assert not (tmp_path / ".ci-usage-bundle").exists()


def test_rejects_checkout_at_a_different_full_revision(tmp_path):
    checkout, trusted, hashes, _contents = make_checkout(tmp_path)
    (checkout / "release-note.txt").write_text("new revision\n", encoding="utf-8")
    commit(checkout, "advance synthetic release")

    with pytest.raises(bundle.BundleError, match="HEAD does not equal"):
        install(tmp_path, checkout, trusted, hashes)
    assert not (tmp_path / ".ci-usage-bundle").exists()


def test_rejects_abbreviated_revision_and_wrong_blob_hash(tmp_path):
    checkout, revision, hashes, _contents = make_checkout(tmp_path)
    with pytest.raises(bundle.BundleError, match="exact full Git commit SHA"):
        install(tmp_path, checkout, revision[:12], hashes)

    wrong = {**hashes, "monitor.py": "0" * 64}
    with pytest.raises(bundle.BundleError, match="does not match"):
        install(tmp_path, checkout, revision, wrong)
    assert not (tmp_path / ".ci-usage-bundle").exists()


def test_rejects_symlinked_source_file(tmp_path):
    checkout, revision, hashes, _contents = make_checkout(tmp_path)
    monitor = checkout / "mac/ci-usage/monitor.py"
    monitor.unlink()
    monitor.symlink_to("launchd.py")

    with pytest.raises(bundle.BundleError, match="must not be symlinks"):
        install(tmp_path, checkout, revision, hashes)
    assert not (tmp_path / ".ci-usage-bundle").exists()


def test_rejects_unmanaged_runtime_without_changing_it(tmp_path):
    checkout, revision, hashes, _contents = make_checkout(tmp_path)
    runtime = tmp_path / ".ci-usage-bundle"
    runtime.mkdir(mode=0o700)
    keep = runtime / "keep"
    keep.write_text("unmanaged", encoding="utf-8")

    with pytest.raises(bundle.BundleError, match="not managed"):
        install(tmp_path, checkout, revision, hashes)
    assert keep.read_text(encoding="utf-8") == "unmanaged"


def test_rejects_duplicate_install_and_corrupt_existing_target(tmp_path):
    checkout, revision, hashes, _contents = make_checkout(tmp_path)
    generation = install(tmp_path, checkout, revision, hashes)
    previous = current_target(tmp_path)

    with pytest.raises(bundle.BundleError, match="already installed"):
        install(tmp_path, checkout, revision, hashes)
    assert current_target(tmp_path) == previous

    (generation / "monitor.py").write_bytes(b"corrupt\n")
    with pytest.raises(bundle.BundleError, match="corrupt"):
        install(tmp_path, checkout, revision, hashes)
    assert current_target(tmp_path) == previous
    assert (generation / "monitor.py").read_bytes() == b"corrupt\n"


def test_rejects_a_concurrent_writer_lock(tmp_path):
    checkout, revision, hashes, _contents = make_checkout(tmp_path)
    lock_path = tmp_path / ".ci-usage-bundle.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(bundle.BundleError, match="another bundle writer"):
            install(tmp_path, checkout, revision, hashes)
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
    assert not (tmp_path / ".ci-usage-bundle").exists()


def test_publish_failure_keeps_previous_current_link_unchanged(tmp_path, monkeypatch):
    checkout, first_revision, first_hashes, _first_contents = make_checkout(tmp_path)
    install(tmp_path, checkout, first_revision, first_hashes)
    previous = current_target(tmp_path)

    second_content = b"# revised synthetic launchd renderer\n"
    second_hash = write_file(checkout, "mac/ci-usage/launchd.py", second_content)
    second_revision = commit(checkout, "second synthetic release")
    second_hashes = {**first_hashes, "launchd.py": second_hash}
    original_replace = os.replace
    current = tmp_path / ".ci-usage-bundle" / "current"

    def fail_current_replace(source, destination):
        if Path(destination) == current:
            raise OSError("synthetic link-flip failure")
        return original_replace(source, destination)

    monkeypatch.setattr(bundle.os, "replace", fail_current_replace)
    with pytest.raises(bundle.BundleError, match="could not publish"):
        install(tmp_path, checkout, second_revision, second_hashes)

    assert current_target(tmp_path) == previous
    versions = tmp_path / ".ci-usage-bundle" / "versions"
    assert sorted(path.name for path in versions.iterdir()) == [first_revision]
