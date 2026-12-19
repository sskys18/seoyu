"""System page data contract and privacy checks."""

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
from datetime import datetime, timedelta, timezone


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("system_stats", ROOT / "oci-gajaeway/ops/system_stats.py")
system_stats = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(system_stats)

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone(timedelta(hours=9))).timestamp()


def test_load_usage_returns_efficiency_name_to_counters(tmp_path, monkeypatch):
    report = tmp_path / "monitor-usage.json"
    report.write_text(json.dumps({
        "as_of": NOW,
        "hours": 24,
        "usage": {
            "monitor-name": {"calls": 2, "total": 300, "cached": 200, "fresh": 60, "output": 40},
            "bad-row": {"calls": -1, "total": "unknown"},
        },
    }))
    monkeypatch.setattr(system_stats, "USAGE_REPORT", report)

    assert system_stats.load_usage() == {
        "monitor-name": {"calls": 2, "total": 300, "cached": 200, "fresh": 60, "output": 40},
    }


def test_render_aggregates_local_metadata_and_redacts_identifiers(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    report = data / "monitor-usage.json"
    report.write_text(json.dumps({"as_of": NOW - 600, "hours": 24, "usage": {}}))
    monkeypatch.setattr(system_stats, "USAGE_REPORT", report)

    queue_path = tmp_path / "mac-dispatch.db"
    with sqlite3.connect(queue_path) as db:
        db.execute("CREATE TABLE jobs(id INTEGER, state TEXT, body TEXT)")
        db.executemany("INSERT INTO jobs VALUES(?,?,?)", [
            (1, "waiting", "SECRET_TASK_BODY"), (2, "waiting", "SECRET_TASK_BODY"),
            (3, "sending", "SECRET_TASK_BODY"), (4, "review", None), (5, "sent", None),
        ])
    monkeypatch.setattr(system_stats, "MAC_QUEUE_DB", queue_path)

    index_path = tmp_path / "index.db"
    with sqlite3.connect(index_path) as db:
        db.execute("CREATE TABLE documents(kind TEXT, path TEXT, semantic_type TEXT, metadata_json TEXT)")
        db.executemany("INSERT INTO documents VALUES(?,?,?,?)", [
            ("vault", "Atlas/Notes/secret-topic.md", "topic", json.dumps({"title": "SECRET_TITLE", "date_compiled": "2026-12-12"})),
            ("vault", "Atlas/Sources/secret-capture.md", "capture", "{}"),
            ("vault", "Atlas/Notes/attachment.pdf", "topic", "{}"),
            ("telegram", "telegram/secret-id", "capture", "{}"),
        ])
    monkeypatch.setattr(system_stats, "KNOWLEDGE_DB", index_path)

    receipt_root = tmp_path / "receipts"
    pending = receipt_root / "pending"
    blocked = receipt_root / "blocked"
    pending.mkdir(parents=True)
    blocked.mkdir()
    (pending / "private-run.json").write_text("receipt content must not be read")
    (pending / "private-run.json.sync-pending-1.json").write_text("sidecar")
    (blocked / "private-blocked.json").write_text("receipt content must not be read")
    monkeypatch.setattr(system_stats, "RECEIPTS", receipt_root)

    signal_paths = [tmp_path / f"signal-{i}" for i in range(3)]
    for path in signal_paths[:2]:
        path.write_text("")
    signal_paths[2].unlink(missing_ok=True)
    monkeypatch.setattr(system_stats, "MAC_SIGNALS", ((signal_paths[0], 3600), (signal_paths[1], 10), (signal_paths[2], 3600)))
    # Make the second available signal stale while the first remains fresh.
    os.utime(signal_paths[0], (NOW - 60, NOW - 60))
    os.utime(signal_paths[1], (NOW - 60, NOW - 60))

    usage = {
        "SECRET_MONITOR": {"calls": 2, "total": 300, "cached": 200, "fresh": 60, "output": 40},
        "another-secret-name": {"calls": 1, "total": 100, "cached": 25, "fresh": 50, "output": 25},
    }
    page = system_stats.render(NOW, usage)

    assert '<section class="sys-section" id="ai-usage">' in page
    assert '<section class="sys-section" id="knowledge">' in page
    assert '<section class="sys-section" id="infrastructure">' in page
    assert '<div class="sys-facts"><div class="sys-fact">' in page
    assert '<strong>400</strong>' in page
    assert '<strong>225</strong>' in page
    assert '<strong>110</strong>' in page
    assert '<strong>65</strong>' in page
    assert "Fresh input tokens" in page and "Output tokens" in page
    assert 'href="/usage/"' in page and "Daily trends" in page
    assert "Scheduled context roll" in page and "10,000 tokens" in page
    assert '<span>Pending sync receipts</span><strong>1</strong>' in page
    assert '<span>Blocked receipts</span><strong>1</strong>' in page
    assert '<strong>2026-12-12 · Fresh</strong>' in page and '<strong>2</strong>' in page
    assert "Mac queue waiting" in page and "Mac queue sending" in page
    assert "Mac signals available" in page and "Stale signals" in page
    assert '<span>Fresh signals</span><strong>1</strong>' in page
    assert '<span>Stale signals</span><strong>1</strong>' in page
    assert '<span>Missing signals</span><strong>1</strong>' in page
    for secret in ("SECRET_TASK_BODY", "SECRET_TITLE", "secret-topic", "private-run", "SECRET_MONITOR", "another-secret-name"):
        assert secret not in page
    assert "<h1" not in page
    assert "<script" not in page


def test_missing_sources_are_reported_unavailable_not_as_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(system_stats, "USAGE_REPORT", tmp_path / "missing-usage.json")
    monkeypatch.setattr(system_stats, "MAC_QUEUE_DB", tmp_path / "missing-queue.db")
    monkeypatch.setattr(system_stats, "KNOWLEDGE_DB", tmp_path / "missing-index.db")
    monkeypatch.setattr(system_stats, "RECEIPTS", tmp_path / "missing-receipts")
    monkeypatch.setattr(system_stats, "MAC_SIGNALS", ((tmp_path / "missing-signal", 60),))

    assert system_stats.load_usage() == {}
    page = system_stats.render(NOW, {})
    assert "Usage freshness" in page and "No readable local usage snapshot" in page
    assert "Mac queue" in page and "Local dispatch database unavailable" in page
    assert "Indexed vault notes" in page and "Local read-only knowledge index unavailable" in page
    assert "Pending sync receipts" in page and "Unavailable" in page

