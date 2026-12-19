import importlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def timeline(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'oci-gajaeway/ops'))
    m = importlib.import_module('system_timeline')
    path = tmp_path / 'gateway.db'
    with sqlite3.connect(path) as db:
        db.executescript('''CREATE TABLE monitors(monitor_id, name, enabled, trigger_json);
            CREATE TABLE monitor_events(monitor_id, event_id, fired_at, updated_at, stage);
            CREATE TABLE monitor_failures(event_id,code);
            CREATE TABLE deliveries(state, updated_at, attempts);
            INSERT INTO monitors VALUES(1,'calendar-morning',1,'{"kind":"cron","schedule":"0 8 * * *","timezone":"Asia/Seoul"}'),
                (2,'secret',1,'{}'), (3,'ops-tg-unread',0,'{"kind":"cron","schedule":"0 3 * * *","timezone":"Asia/Seoul"}');
            INSERT INTO monitor_events VALUES(1,'a','2026-12-12T23:00:00.000Z','2026-12-12T23:01:12.000Z','delivered'),
                (1,'b','2026-12-12T14:59:59.000Z','2026-12-12T15:00:01.000Z','failed_no_retry'),
                (2,'c','2026-12-12T19:00:00.000Z','2026-12-12T19:00:00.000Z','secret');
            INSERT INTO monitor_failures VALUES('a','secret'),('b','operator_settled');
            INSERT INTO deliveries VALUES('confirmed','2026-12-12T23:01:13.000Z',2);''')
    return m, path, datetime(2026,12,13,tzinfo=timezone.utc).timestamp()


def test_gateway_and_forecast(timeline):
    m, db, now = timeline
    rows = sorted(m.gateway(db, now-86400, now, now+86400))
    assert [(r[0],r[3]) for r in rows] == [
        ('2026-12-12 23:59:59','Settled'), ('2026-12-13 08:00:00','Recovered'),
        ('2026-12-13 08:01:13','Confirmed'), ('2026-12-14 08:00:00','Planned')]
    assert '+72s' in rows[1][-1] and 'secret' not in str(rows)


def test_utc_and_weekdays(timeline):
    m, _, now = timeline
    rows = list(m.slots('45 22 * * *', timezone.utc, now, now+86400, 'Host','Report'))
    assert rows == [('2026-12-14 07:45:00','Host','Report','Planned','')]
    days = list(m.slots('4 8 * * 1,3,5',m.KST,now,now+7*86400,'Gateway','Stars'))
    assert [r[0][:10] for r in days] == ['2026-12-14','2026-12-16','2026-12-18']
    assert not list(m.slots('0 0 * * *',timezone.utc,now,now+86400,'Host','test'))


def test_journal_only_recognized_commands(timeline,monkeypatch):
    m, db, now = timeline
    marker = db.parent / 'mac-daily.json'
    marker.write_text('private-script')
    os.utime(marker, (now, now))
    monkeypatch.setattr(m.system_stats, 'MAC_SIGNALS', ((marker, 3600),))
    command = next(iter(m.HOST))
    output = '\n'.join(json.dumps({'MESSAGE': text, '__REALTIME_TIMESTAMP': int(now*1e6)}) for text in
                        [f'(ubuntu) CMD ({command})', '(ubuntu) CMD (private-script)', f'(root) CMD ({command})'])
    monkeypatch.setattr(m.subprocess,'run',lambda *a,**k:SimpleNamespace(stdout=output))
    monkeypatch.setattr(m.catalog,'_read_crontab',lambda:['@reboot '+command, '45 22 * * * '+command])
    page = m.render(db,now)
    payload = json.loads(page.split('id="tl-data">')[1].split('</script>')[0])
    assert 'private-script' not in page and command not in page and 'secret' not in page
    assert [r[3] for r in payload['rows'] if r[1]=='Mac'] == ['Observed']
    assert payload['rows'] == sorted(payload['rows'], key=lambda row:row[0])
    assert [(r[0],r[3]) for r in payload['rows'] if r[1]=='Host'] == [
        ('2026-12-13 09:00:00','Launched'),('2026-12-14 07:45:00','Planned')]


def test_unavailable_journal_preserves_gateway(timeline,monkeypatch):
    m, db, now = timeline
    def unavailable(*a, **k):
        raise OSError('no journal')
    monkeypatch.setattr(m.subprocess,'run',unavailable)
    page = m.render(db,now)
    assert 'No recognized host launches' in page and 'Host schedules unavailable' in page
    assert 'Recovered' in page and 'Planned' in page
