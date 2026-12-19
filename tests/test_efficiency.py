import importlib.util
import json
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location('efficiency', Path(__file__).parents[1] / 'oci-gajaeway/ops/efficiency.py')
eff = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eff)


def test_only_health_transitions_wake_inbox(monkeypatch):
    sent = []
    result = SimpleNamespace(stdout='ONGOING existing\nchecked now\n', stderr='')
    monkeypatch.setattr(eff.subprocess, 'run', lambda *a, **kw: result)
    monkeypatch.setattr(eff, 'publish', lambda *args: sent.append(args))
    eff.health()
    assert not sent
    result.stdout += 'NEW offline\nCLEARED error\n'
    eff.health()
    assert sent == [('Health', 'NEW offline\nCLEARED error')]


def test_health_mapping_collection_is_gated_and_cannot_mask_health(monkeypatch):
    sent = []
    collected = []
    result = SimpleNamespace(stdout='NEW offline\n', stderr='')
    monkeypatch.setattr(eff.subprocess, 'run', lambda *a, **kw: result)
    monkeypatch.setattr(eff, 'publish', lambda *args: sent.append(args))

    def fail_collection():
        collected.append(True)
        raise OSError('mapping store unavailable')

    monkeypatch.setattr(eff, 'collect_current_sessions', fail_collection)
    eff.health()
    assert collected == [True]
    assert sent == [('Health', 'NEW offline')]

    result.stderr = 'health diagnostic'
    with pytest.raises(RuntimeError, match='health stderr'):
        eff.health()
    assert collected == [True]


def test_concurrent_session_mapping_updates_keep_all_ids(tmp_path):
    path = tmp_path / 'data' / 'monitor-sessions.json'
    barrier = threading.Barrier(4)
    errors = []

    def collect(index):
        try:
            barrier.wait()
            eff.remember_session_mappings(path, {f'session-{index}': f'monitor-{index}'})
        except Exception as exc:
            errors.append(exc)

    workers = [threading.Thread(target=collect, args=(index,)) for index in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert errors == []
    assert eff.read_session_mappings(path) == {
        f'session-{index}': f'monitor-{index}' for index in range(4)
    }


def test_usage_window_and_cache_accounting(tmp_path):
    db = sqlite3.connect(':memory:')
    db.executescript("CREATE TABLE sessions(gjc_session_id,origin_key); CREATE TABLE monitors(monitor_id,name);"
                     "INSERT INTO sessions VALUES ('s','monitor/id1'); INSERT INTO monitors VALUES ('id1','job');")
    root = tmp_path / 'sessions'
    root.mkdir()
    msg = {'role': 'assistant', 'model': 'model', 'usage': {'totalTokens': 30, 'cacheRead': 25, 'input': 4, 'output': 1}}
    (root / 'stamp_s.jsonl').write_text(''.join(json.dumps({'message': msg, 'timestamp': t}) + '\n' for t in
        ['1970-01-01T00:00:00Z', '1970-01-01T00:00:01Z', '1970-01-02T00:00:01Z']))
    assert eff.usage(tmp_path, db, 86401) == {'job': {'calls': 1, 'total': 30, 'cached': 25, 'fresh': 4, 'output': 1}}


def test_usage_keeps_historical_session_attribution_after_monitor_rotation(tmp_path):
    db = sqlite3.connect(':memory:')
    db.executescript("CREATE TABLE sessions(gjc_session_id,origin_key); CREATE TABLE monitors(monitor_id,name);")
    mapping = tmp_path / 'monitor-sessions.json'

    db.executescript("INSERT INTO sessions VALUES ('old','monitor/old-id');"
                     "INSERT INTO monitors VALUES ('old-id','job');")
    eff.collect_session_mappings(db, mapping)
    db.executescript("DELETE FROM sessions; DELETE FROM monitors;"
                     "INSERT INTO sessions VALUES ('new','monitor/new-id');"
                     "INSERT INTO monitors VALUES ('new-id','job');")
    eff.collect_session_mappings(db, mapping)
    historical = eff.read_session_mappings(mapping)
    assert historical == {'old': 'job', 'new': 'job'}

    root = tmp_path / 'sessions'
    (root / 'agent').mkdir(parents=True)
    msg = {'role': 'assistant', 'model': 'model', 'usage': {'totalTokens': 7, 'cacheRead': 2, 'input': 4, 'output': 1}}
    (root / 'agent' / 'stamp_old.jsonl').write_text(json.dumps(
        {'message': msg, 'timestamp': '1970-01-02T00:00:00Z'}) + '\n')
    assert eff.usage(root, db, 86401, historical) == {
        'job': {'calls': 1, 'total': 7, 'cached': 2, 'fresh': 4, 'output': 1}
    }


def test_usage_report_writes_file_without_waking_inbox(tmp_path, monkeypatch):
    home = tmp_path / '.gajaeway'
    (home / 'workspace/ops').mkdir(parents=True)
    (home / 'workspace/data').mkdir()
    db = sqlite3.connect(home / 'gateway.db')
    db.executescript("CREATE TABLE sessions(gjc_session_id,origin_key); CREATE TABLE monitors(monitor_id,name);")
    db.commit()
    db.close()
    sent = []
    monkeypatch.setattr(eff, 'HOME', home)
    monkeypatch.setattr(eff, 'OPS', home / 'workspace/ops')
    monkeypatch.setattr(eff, 'SESSION_MAP', home / 'workspace/data/monitor-sessions.json')
    monkeypatch.setattr(eff, 'usage', lambda *a: {'job': {'total': 5_000_000}})
    monkeypatch.setattr(eff, 'publish', lambda *args: sent.append(args))
    eff.report()
    assert json.loads((home / 'workspace/data/monitor-usage.json').read_text())['usage'] == {'job': {'total': 5_000_000}}
    assert not sent
