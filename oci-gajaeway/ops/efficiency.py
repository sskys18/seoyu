"""Host cron jobs. Only changes and actionable exceptions enter the model-backed inbox."""
import collections
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

HOME = Path.home() / '.gajaeway'
OPS = HOME / 'workspace/ops'
INBOX = Path('/workspace/tg/data/ops-inbox')
SESSION_MAP = OPS.parent / 'data/monitor-sessions.json'


def publish(kind, text):
    with tempfile.NamedTemporaryFile(mode='w', dir=INBOX.parent, delete=False) as f:
        json.dump(dict(at=dt.datetime.now(dt.timezone.utc).isoformat(), kind=kind,
                       title=f'[{kind}]', text=text), f, ensure_ascii=False)
    os.replace(f.name, INBOX / f'{kind}-{uuid.uuid4().hex}.json')


def health():
    result = subprocess.run(['bash', str(OPS / 'health.sh')], cwd=OPS.parent,
                            text=True, capture_output=True, timeout=180, check=True)
    if result.stderr:
        raise RuntimeError('diagnostic on health stderr')
    changes = [line for line in result.stdout.splitlines() if line.startswith(('NEW ', 'CLEARED '))]
    if changes:
        publish('Health', '\n'.join(changes))
    try:
        collect_current_sessions()
    except Exception as exc:
        print(f'session mapping collection failed: {type(exc).__name__}', file=sys.stderr)


def memory():
    for action in ('autolink', 'audit'):
        output = subprocess.check_output([str(Path.home() / 'gajaeway/bin/gajaeway'), 'memory', action],
                                         timeout=300, text=True)
        if action == 'audit' and json.loads(output):
            publish('Memory', 'Memory audit has findings. Review locally; do not send memory contents.')


def monitor_sessions(db):
    return {session_id: name for session_id, name in db.execute(
        'SELECT s.gjc_session_id,m.name FROM sessions s JOIN monitors m '
        'ON instr(s.origin_key,m.monitor_id)>0')
        if isinstance(session_id, str) and session_id and isinstance(name, str) and name}


def read_session_mappings(path):
    try:
        mappings = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(mappings, dict):
        raise ValueError('invalid session mapping file')
    return {session_id: name for session_id, name in mappings.items()
            if isinstance(session_id, str) and session_id and isinstance(name, str) and name}


def remember_session_mappings(path, current):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f'{path.name}.lock')
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock_fd, 'r+') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            mappings = read_session_mappings(path)
            changed = False
            for session_id, name in current.items():
                if session_id not in mappings:
                    mappings[session_id] = name
                    changed = True
            if not changed:
                return
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                                 prefix=f'.{path.name}.', suffix='.tmp', delete=False) as f:
                    temporary = Path(f.name)
                    json.dump(mappings, f, ensure_ascii=False, sort_keys=True)
                    f.write('\n')
                os.replace(temporary, path)
                temporary = None
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def collect_session_mappings(db, path):
    remember_session_mappings(path, monitor_sessions(db))


def collect_current_sessions():
    db = sqlite3.connect(f'file:{HOME}/gateway.db?mode=ro', uri=True)
    try:
        collect_session_mappings(db, SESSION_MAP)
    finally:
        db.close()


def usage(root, db, now, historical_sessions=None):
    sessions = monitor_sessions(db)
    for session_id, name in (historical_sessions or {}).items():
        sessions.setdefault(session_id, name)
    result = collections.defaultdict(collections.Counter)
    for path in root.glob('*/**/*.jsonl'):
        if path.stat().st_mtime < now - 86400:
            continue
        name = sessions.get(path.stem.rsplit('_', 1)[-1], 'interactive-or-unmapped')
        with path.open(errors='replace') as f:
            for line in f:
                if '"assistant"' not in line:
                    continue
                try:
                    row = json.loads(line)
                    ts = dt.datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00')).timestamp()
                except (ValueError, KeyError):
                    continue
                msg = row.get('message') or {}
                if not now - 86400 <= ts < now or msg.get('role') != 'assistant' or not msg.get('model'):
                    continue
                u = msg.get('usage') or {}
                result[name].update(calls=1, total=u.get('totalTokens', 0), cached=u.get('cacheRead', 0),
                                    fresh=u.get('input', 0), output=u.get('output', 0))
    return result


def report():
    now = time.time()
    try:
        historical_sessions = read_session_mappings(SESSION_MAP)
    except (OSError, ValueError):
        historical_sessions = {}
    with sqlite3.connect(f'file:{HOME}/gateway.db?mode=ro', uri=True) as db:
        rows = usage(HOME / 'broker/agent/sessions', db, now, historical_sessions)
    dest = OPS.parent / 'data/monitor-usage.json'
    temp = dest.with_suffix('.tmp')
    temp.write_text(json.dumps({'as_of': now, 'hours': 24, 'usage': rows}, indent=2))
    temp.replace(dest)


if __name__ == '__main__':
    job = sys.argv[1]
    try:
        {'health': health, 'memory': memory, 'report': report}[job]()
    except Exception as exc:
        publish('Maintenance', f'{job} failed: {type(exc).__name__}')
        raise
