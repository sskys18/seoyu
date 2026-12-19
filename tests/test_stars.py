import importlib.util
import json
from pathlib import Path

import pytest


SRC = Path(__file__).resolve().parents[1] / "oci-gajaeway/ops/stars.py"
spec = importlib.util.spec_from_file_location("stars", SRC)
stars = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stars)


@pytest.fixture
def setup_stars(tmp_path, monkeypatch):
    monkeypatch.setattr(stars, "STATE", str(tmp_path / "state.json"))
    monkeypatch.setattr(stars, "stars", lambda: [])
    return tmp_path


def repo(name):
    return {
        "repo": name,
        "starred_at": "2026-12-13T00:00:00Z",
        "description": "",
        "language": "Python",
        "stars": 1,
        "pushed_at": "2026-12-13T00:00:00Z",
        "topics": [],
        "url": f"https://github.com/{name}",
        "archived": False,
    }


def invoke(monkeypatch, *args):
    monkeypatch.setattr(stars.sys, "argv", ["stars.py", *args])
    stars.main()


def test_first_pending_run_records_silent_baseline(setup_stars, monkeypatch, capsys):
    initial = [repo("owner/old-one"), repo("owner/old-two")]
    monkeypatch.setattr(stars, "stars", lambda: initial)

    invoke(monkeypatch, "pending")

    result = json.loads(capsys.readouterr().out)
    assert result == {"total": 2, "unbriefed": 0, "items": []}
    state = json.loads(Path(stars.STATE).read_text())
    assert state == {
        "briefed": [],
        "first_seen": {"owner/old-one": "seed", "owner/old-two": "seed"},
    }


def test_only_unbriefed_non_seed_stars_remain_pending_until_mark(
    setup_stars, monkeypatch, capsys
):
    Path(stars.STATE).write_text(json.dumps({
        "briefed": ["owner/already-briefed"],
        "first_seen": {
            "owner/old-seed": "seed",
            "owner/already-briefed": "2026-12-10T00:00:00+00:00",
            "owner/new": "2026-12-13T00:00:00+00:00",
        },
    }))
    current = [repo("owner/old-seed"), repo("owner/already-briefed"), repo("owner/new")]
    monkeypatch.setattr(stars, "stars", lambda: current)

    invoke(monkeypatch, "pending")
    first = json.loads(capsys.readouterr().out)
    assert first["unbriefed"] == 1
    assert [item["repo"] for item in first["items"]] == ["owner/new"]
    assert [item["kind"] for item in first["items"]] == ["new"]
    assert json.loads(Path(stars.STATE).read_text())["briefed"] == ["owner/already-briefed"]

    # An undelivered item stays pending. Only the explicit post-delivery mark removes it.
    invoke(monkeypatch, "pending")
    second = json.loads(capsys.readouterr().out)
    assert [item["repo"] for item in second["items"]] == ["owner/new"]

    invoke(monkeypatch, "mark", "owner/new")
    assert capsys.readouterr().out.strip() == "marked 1"
    assert json.loads(Path(stars.STATE).read_text())["briefed"] == [
        "owner/already-briefed", "owner/new"
    ]

    invoke(monkeypatch, "pending")
    final = json.loads(capsys.readouterr().out)
    assert final["items"] == []


def test_pending_marks_stars_seen_after_the_baseline_as_new(setup_stars, monkeypatch, capsys):
    Path(stars.STATE).write_text(json.dumps({"briefed": [], "first_seen": {}}))
    monkeypatch.setattr(stars, "stars", lambda: [repo("owner/new-star")])

    invoke(monkeypatch, "pending")

    result = json.loads(capsys.readouterr().out)
    assert [item["repo"] for item in result["items"]] == ["owner/new-star"]
    state = json.loads(Path(stars.STATE).read_text())
    assert state["first_seen"]["owner/new-star"] != "seed"
