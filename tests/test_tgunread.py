import importlib.util
import tempfile
import json
import os
from pathlib import Path

import pytest

_PROFILE = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
json.dump({'owner_chat_id': '1000000001'}, _PROFILE)
_PROFILE.close()
os.environ["SEOYU_PROFILE"] = _PROFILE.name
spec = importlib.util.spec_from_file_location("tgunread", Path(__file__).resolve().parents[1] / "oci-gajaeway/ops/tgunread.py")
tu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tu)


def setup(tmp_path, monkeypatch, summary_age):
    monkeypatch.setattr(tu, "DIR", str(tmp_path))
    monkeypatch.setattr(tu, "today", lambda: "2026-12-12")
    snap = tmp_path / "2026-12-12.json"
    snap.write_text(json.dumps({"rows": [{"peer": "p", "max_id": 5, "messages": [{"id": 7}]}]}))
    md = tmp_path / "2026-12-12.md"
    md.write_text("summary")
    os.utime(md, (snap.stat().st_mtime + summary_age,) * 2)
    sent, marked = [], []
    monkeypatch.setattr(tu, "send", sent.append)
    monkeypatch.setattr(tu, "request", lambda op, body, timeout: marked.append(body) or {"marked": 1, "requested": 1, "missing": []})
    return md, sent, marked


def test_summary_older_than_fetch_is_not_sent(tmp_path, monkeypatch):
    md, sent, marked = setup(tmp_path, monkeypatch, -60)
    with pytest.raises(SystemExit, match="stale summary"):
        tu.deliver(str(md))
    assert sent == [] and marked == []


def test_fresh_summary_is_sent_and_marked(tmp_path, monkeypatch):
    md, sent, marked = setup(tmp_path, monkeypatch, 60)
    tu.deliver(str(md))
    assert sent == ["summary"] and marked == [{"chats": [{"peer": "p", "max_id": 7}]}]
