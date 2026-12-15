import fcntl
import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from ops import profile_check, render


def git(root, *args):
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    return subprocess.run(
        ["git", *args],
        cwd=root,
        env=env,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()


def make_checkout(path):
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.name", "Synthetic Test")
    git(path, "config", "user.email", "synthetic@example.invalid")
    (path / "source.txt").write_text("synthetic release\n", encoding="utf-8")
    git(path, "add", "source.txt")
    git(path, "commit", "-m", "synthetic release")
    return git(path, "rev-parse", "HEAD")


def write_private(root, relative, content):
    path = root / relative
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o600)
    return hashlib.sha256(content).hexdigest()


def module(host, name, inventory, *, enabled=True, kind="gateway"):
    return {
        "id": f"{host}:{name}",
        "kind": kind,
        "inventory": inventory,
        "enabled": enabled,
        "state": name,
        "requires": [],
        "trigger": "launchd" if host == "mac" else "systemd",
        "activationDigest": hashlib.sha256(
            b"RunAtLoad=true\0N/A" if host == "mac" else b"systemd service\0N/A"
        ).hexdigest(),
    }


def prepare_profile(root, release):
    root.mkdir(mode=0o700)
    oci_modules = [
        module("oci", "gateway", "service:" + "1" * 64),
        module(
            "oci",
            "disabled",
            "service:" + "2" * 64,
            enabled=False,
            kind="knowledge",
        ),
    ]
    mac_modules = [module("mac", "backup", "mac:" + "3" * 64, kind="backup")]
    digests = {}
    for host, modules in (("oci", oci_modules), ("mac", mac_modules)):
        target = {"host": host, "release": release, "modules": modules}
        raw = json.dumps(target, separators=(",", ":")).encode()
        digests[host] = write_private(root, f"targets/{host}.json", raw)
    profile = {
        "schema": "seoyu-profile/1",
        "release": release,
        "targets": digests,
    }
    write_private(root, "profile.json", json.dumps(profile).encode())
    rows = ["host,id,enabled,trigger,timezone\n"]
    for host, modules in (("oci", oci_modules), ("mac", mac_modules)):
        rows.extend(
            f"{host},{item['inventory']},{str(item['enabled']).lower()},{'RunAtLoad=true' if host == 'mac' else 'systemd service'},N/A\n"
            for item in modules
        )
    write_private(root, "inventory/rows.csv", "".join(rows).encode())
    return oci_modules[0]


@pytest.fixture
def rendering_case(tmp_path, monkeypatch):
    checkout = tmp_path / "synthetic-checkout"
    release = make_checkout(checkout)
    monkeypatch.setattr(render, "ROOT", checkout)
    monkeypatch.setattr(profile_check, "ROOT", checkout)
    outside = {folder / ".git" for folder in tmp_path.parents}
    exists = Path.exists
    monkeypatch.setattr(
        Path, "exists", lambda path: path not in outside and exists(path)
    )
    profile_root = tmp_path / "private-profile"
    selected = prepare_profile(profile_root, release)
    return checkout, profile_root, release, selected


def test_renders_only_selected_host_deterministically_and_privately(
    rendering_case,
):
    _checkout, profile_root, release, selected = rendering_case

    first = render.render(profile_root, "oci")
    keep = first / "keep.txt"
    keep.write_text("synthetic existing generation\n", encoding="utf-8")
    keep.chmod(0o600)
    second = render.render(profile_root, "oci")

    first_manifest = first / "manifest.json"
    second_manifest = second / "manifest.json"
    first_bytes = first_manifest.read_bytes()
    assert first != second
    assert first.parent == profile_root / "generations"
    assert second.parent == profile_root / "generations"
    assert first_bytes == second_manifest.read_bytes()
    assert keep.read_text(encoding="utf-8") == "synthetic existing generation\n"
    document = json.loads(first_bytes)
    assert document["host"] == "oci"
    assert document["release"] == release
    assert document["modules"] == [selected]
    assert "mac:backup" not in first_bytes.decode()
    assert "oci:disabled" not in first_bytes.decode()
    assert stat.S_IMODE(first.stat().st_mode) == 0o700
    assert stat.S_IMODE(first_manifest.stat().st_mode) == 0o600
    lock = profile_root / "generations" / ".render.lock"
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600


def test_rejects_dirty_release_checkout_before_creating_generations(
    rendering_case,
):
    checkout, profile_root, _release, _selected = rendering_case
    (checkout / "untracked.txt").write_text("synthetic drift\n", encoding="utf-8")

    with pytest.raises(ValueError, match="not clean"):
        render.render(profile_root, "oci")

    assert not (profile_root / "generations").exists()


def test_rejects_profile_bound_to_a_previous_clean_head(rendering_case):
    checkout, profile_root, _release, _selected = rendering_case
    git(checkout, "commit", "--allow-empty", "-m", "new synthetic release")

    with pytest.raises(ValueError, match="release mismatch"):
        render.render(profile_root, "oci")

    assert not (profile_root / "generations").exists()


def test_removes_unpublished_generation_when_profile_drifts(
    rendering_case, monkeypatch
):
    _checkout, profile_root, _release, _selected = rendering_case
    original = render._write_manifest

    def write_then_drift(directory, payload):
        identity = original(directory, payload)
        target = profile_root / "targets/oci.json"
        raw = target.read_bytes().replace(b'"kind":"gateway"', b'"kind":"blog"')
        target.write_bytes(raw)
        target.chmod(0o600)
        return identity

    monkeypatch.setattr(render, "_write_manifest", write_then_drift)
    with pytest.raises(ValueError, match="profile changed during rendering"):
        render.render(profile_root, "oci")

    generations = profile_root / "generations"
    assert not list(generations.glob("gen-oci-*"))


def test_refuses_a_concurrent_writer_without_creating_a_generation(
    rendering_case,
):
    _checkout, profile_root, _release, _selected = rendering_case
    generations = profile_root / "generations"
    generations.mkdir(mode=0o700)
    lock = generations / ".render.lock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="concurrent render"):
            render.render(profile_root, "oci")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert not list(generations.glob("gen-oci-*"))


def test_rejects_non_private_generations_directory(rendering_case):
    _checkout, profile_root, _release, _selected = rendering_case
    generations = profile_root / "generations"
    generations.mkdir(mode=0o755)
    generations.chmod(0o755)

    with pytest.raises(ValueError, match="unsafe private generations directory"):
        render.render(profile_root, "oci")

    assert list(generations.iterdir()) == []
