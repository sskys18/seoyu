import fcntl
import importlib
import json

from pathlib import Path
import sqlite3
from unittest.mock import Mock

import pytest


TASK = ('.', 'agent-fix', 'approved request')
APPLY = (TASK[0], 'apply', '[Apply package] approved posting')


@pytest.fixture
def queue(tmp_path, monkeypatch):
    root = tmp_path / 'checkout'
    root.mkdir()
    other = tmp_path / 'other-repository'
    other.mkdir()
    profile = tmp_path / 'profile.json'
    profile.write_text(json.dumps({
        'seoyu_root': str(root),
        'repo_roots': [str(root), str(other)],
        'sessions_base_url': 'https://sessions.example',
        'mac_home': str(tmp_path),
    }))
    monkeypatch.setenv('SEOYU_PROFILE', str(profile))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'oci-gajaeway/ops'))
    importlib.reload(importlib.import_module('sessions'))
    m = importlib.reload(importlib.import_module('mac_dispatch'))
    monkeypatch.setattr(m, 'DB', tmp_path / 'dispatch.db')
    monkeypatch.setattr(m.sessions, 'call', Mock(return_value={'snapshot': {'panes': [], 'workspaces': []}}))
    monkeypatch.setattr(m.sessions, 'send', Mock())
    monkeypatch.setattr(m.sessions, 'load_watch', lambda: {'p1', 'p2'})
    monkeypatch.setattr(m.sessions, 'open_workspace', Mock(return_value='p3'))
    monkeypatch.setattr(m.efficiency, 'publish', Mock())
    return m


def rows(m):
    with sqlite3.connect(m.DB) as db:
        return db.execute('SELECT state, body FROM jobs ORDER BY id').fetchall()


def test_resume_once_after_sleep(queue):
    m = queue
    m.run(m.DB, [])
    assert not m.DB.exists()
    m.sessions.call.side_effect = m.sessions.Unreachable()
    m.run(m.DB, TASK)
    m.run(m.DB, TASK)
    m.run(m.DB)
    assert rows(m) == [('waiting', TASK[-1])]
    m.efficiency.publish.assert_not_called()
    m.sessions.call.side_effect = None
    m.run(m.DB)
    m.run(m.DB, TASK)
    assert rows(m) == [('sent', None)]
    m.sessions.open_workspace.assert_called_once_with(str(m.SEOYU_ROOT), *TASK[1:])
    assert TASK[-1] not in str(m.efficiency.publish.call_args)
    m.efficiency.publish.assert_called_once()


def test_uncertain_post_never_replayed(queue):
    m = queue
    m.sessions.open_workspace.side_effect = m.sessions.Unreachable()
    m.run(m.DB, TASK)
    m.run(m.DB, TASK)
    m.run(m.DB)
    assert rows(m) == [('review', None)]
    m.sessions.open_workspace.assert_called_once()
    m.efficiency.publish.assert_called_once()


def test_lock_and_crashed_worker(queue):
    m = queue
    with m.DB.with_suffix('.lock').open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        m.run(m.DB, TASK)
        m.sessions.call.assert_not_called()
    with sqlite3.connect(m.DB) as db:
        db.execute("UPDATE jobs SET state='sending'")
    m.run(m.DB)
    assert rows(m) == [('review', None)]
    m.sessions.open_workspace.assert_not_called()


def test_busy_repo_and_other_work(queue):
    m = queue
    snap = m.sessions.call.return_value['snapshot']
    snap['panes'] = [dict(pane_id='p1', cwd=str(m.SEOYU_ROOT), agent_status='working')]
    m.run(m.DB, TASK)
    m.run(m.DB, ('subproject', 'pay-fix', 'test'))
    assert rows(m) == [('waiting', TASK[-1]), ('sent', None)]


def test_configured_other_repository_remains_dispatchable(queue, tmp_path):
    other = tmp_path / 'other-repository'
    m = queue
    m.run(m.DB, (str(other), 'other-fix', 'approved request'))
    m.sessions.open_workspace.assert_called_once_with(str(other), 'other-fix', 'approved request')


@pytest.mark.parametrize('label,body', [('apply', APPLY[-1]), ('security', '[Exposure check] read only')])
def test_named_job_only_to_verified_idle_pane(queue, label, body):
    m = queue
    snap = m.sessions.call.return_value['snapshot']
    snap['workspaces'] = [dict(label=label, workspace_id='w')]
    pane = dict(workspace_id='w', agent='gjc', pane_id='p4', cwd=str(m.SEOYU_ROOT), agent_status='working')
    snap['panes'] = [pane]
    m.run(m.DB, (TASK[0], label, body))
    m.sessions.send.assert_not_called()
    pane['agent_status'] = 'idle'
    m.run(m.DB)
    m.sessions.send.assert_called_once_with('p4', body)
    m.sessions.open_workspace.assert_not_called()


def test_missing_apply_pane_does_not_open_another(queue):
    m = queue
    m.run(m.DB, APPLY)
    assert rows(m) == [('review', None)]
    m.sessions.send.assert_not_called()
    m.sessions.open_workspace.assert_not_called()


def test_preflight_rejection_only_reports_once(queue):
    m = queue
    m.sessions.call.side_effect = SystemExit('HTTP 403')
    m.run(m.DB, TASK)
    m.run(m.DB)
    m.efficiency.publish.assert_called_once()
    assert rows(m) == [('waiting', TASK[-1])]


@pytest.mark.parametrize('folder', ['../x', '/outside/dir', '~/Mine/', '~/Mine/.', ''])
def test_refuse_invalid_paths(queue, folder):
    with pytest.raises(ValueError):
        queue.run(queue.DB, (folder, *TASK[1:]))
    queue.sessions.call.assert_not_called()


def test_tilde_resolves_against_mac_home(queue):
    # Runs on OCI: ~ must be the Mac owner's home from the profile, never this host's.
    m = queue
    assert m.workspace_path('~/other-repository/app') == m.REPO_ROOTS[-1] / 'app'
    with pytest.raises(ValueError):
        m.workspace_path(str(Path.home() / 'other-repository'))
