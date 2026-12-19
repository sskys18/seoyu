import importlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def page(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'oci-gajaeway/ops'))
    return importlib.import_module('system_page')


def test_render_keeps_health_and_hides_private_values(page, tmp_path, monkeypatch):
    sample = {'alerts': [{'state': 'firing', 'labels': {'severity': 'critical', 'alertname': 'GatewayDown',
               'instance': '10.0.0.4:8000', 'host': 'secret-host'}, 'annotations': {'description': 'private body'}}],
              'monitors': {'sample': []}, 'agy': {'signed_in': True, 'login': ['private@example.org']}}
    health = SimpleNamespace(collect=lambda now: sample, GATEWAY_DB=tmp_path / 'test.db',
                             render=lambda data, now: '<h1>System health</h1>' + str(data))
    monkeypatch.setattr(page.system_stats, 'load_usage', lambda: {})
    monkeypatch.setattr(page.system_stats, 'render', lambda now, usage: '<div id="ai-usage"></div>')
    monkeypatch.setattr(page.system_catalog, 'render', lambda db, now, usage: '<div id="automations"></div>')
    monkeypatch.setattr(page.system_timeline, 'render', lambda db, now: '<section id="timeline"></section>')
    monkeypatch.setattr(page, 'reliability', lambda db, now: '')
    html = page.body(health, 1797160000)
    assert html.count('<h1>') == 1 and 'GatewayDown' in html and 'Signed in' in html
    assert 'private' in sample['agy']['login'][0]
    for value in ['10.0.0.4', 'secret-host', 'private body', 'private@example.org']:
        assert value not in html
    for key, label in page.SECTIONS:
        assert f'href="#{key}"' in html
    assert html.count('<details>') >= 10


def test_recovery_counts_only_finished_events_once(page, tmp_path):
    path = tmp_path / 'events.db'
    with sqlite3.connect(path) as db:
        db.executescript('''CREATE TABLE monitor_events(event_id TEXT, fired_at TEXT, stage TEXT);
            CREATE TABLE monitor_failures(event_id TEXT);
            INSERT INTO monitor_events VALUES ('a','2026-12-12T15:00:00.000Z','delivered'),
                ('b','2026-12-12T15:01:00.000Z','authored_no_delivery'),
                ('c','2026-12-12T15:02:00.000Z','skipped'),
                ('d','2026-12-12T15:03:00.000Z','failed_no_retry'),
                ('e','2026-12-06T14:59:59.999Z','failed'),
                ('f','2026-12-14T00:01:00.000Z','delivered');
            INSERT INTO monitor_failures VALUES ('a'),('a'),('d');''')
    result = page.reliability(path, datetime(2026, 12, 13, tzinfo=timezone.utc).timestamp())
    assert ('2026-12-13</th><td data-label="Completed">2</td><td data-label="Recovered">1</td>'
            '<td data-label="Failed">1</td><td data-label="Skipped">1</td>') in result
    assert '2026-12-06' not in result and '2026-12-14' not in result


def test_failed_generation_preserves_existing_page(page, tmp_path, monkeypatch):
    target = tmp_path / 'index.html'
    target.write_text('previous')
    health = SimpleNamespace(wrap=lambda *args: 'replacement', OUT=tmp_path, STYLE='')
    monkeypatch.setattr(page, 'health_module', lambda: health)
    monkeypatch.setattr(page, 'body', lambda *args: 'content')
    def fail(*args):
        raise OSError('replace failed')
    monkeypatch.setattr(page.os, 'replace', fail)
    with pytest.raises(OSError):
        page.main()
    assert target.read_text() == 'previous' and list(tmp_path.iterdir()) == [target]
