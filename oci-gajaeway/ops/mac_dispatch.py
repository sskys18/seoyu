"""Owner-approved work only. Run from the gateway or drain from OCI cron."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time

import efficiency
import sessions

NAMED = {'apply': '[Apply package] ', 'security': '[Exposure check] '}
DB = Path(sessions.HOME) / 'workspace/data/mac-dispatch.db'
PROFILE = json.load(open(os.environ['SEOYU_PROFILE']))
SEOYU_ROOT = Path(PROFILE['seoyu_root']).expanduser().resolve()


def workspace_path(folder):
    path = Path(folder)
    if not folder or '..' in path.parts:
        raise ValueError('expected a folder inside a configured Mac repository')
    if path.is_absolute() or (path.parts and path.parts[0] == '~'):
        target = path.expanduser().resolve()
        roots = [SEOYU_ROOT, *(Path(root).expanduser().resolve() for root in PROFILE['repo_roots'])]
        if not any(target == root or root in target.parents for root in roots):
            raise ValueError('folder is outside configured Mac repositories')
        return target
    target = (SEOYU_ROOT / path).resolve()
    if target != SEOYU_ROOT and SEOYU_ROOT not in target.parents:
        raise ValueError('folder escapes the configured repository')
    return target


def submit(db, folder, label, text):
    workspace_path(folder)
    if not re.fullmatch(r'[\w.-]{1,100}', label) or not text.strip():
        raise ValueError('invalid label or empty request')
    if label in NAMED and (folder != '.' or not text.startswith(NAMED[label])):
        raise ValueError('invalid named session request')
    key = hashlib.sha256(json.dumps([folder, label, text]).encode()).hexdigest()
    with db:
        db.execute('INSERT OR IGNORE INTO jobs(key,folder,label,body) VALUES(?,?,?,?)',
                   (key, folder, label, text))
    return db.execute('SELECT id FROM jobs WHERE key=?', (key,)).fetchone()[0]


def finish(db, job, state, pane=None):
    with db:
        db.execute('UPDATE jobs SET state=?, body=NULL, pane=?, updated=? WHERE id=?',
                   (state, pane, int(time.time()), job))


def drain(db, current=None):
    # Caller holds a process lock. A previous worker exiting during a POST leaves
    # unknown delivery, not a safe retry. Do not send task bodies to the inbox.
    for job, in db.execute("SELECT id FROM jobs WHERE state='sending'").fetchall():
        efficiency.publish('Dispatch', f'Mac job {job}: interrupted; verify workspace before retrying')
        finish(db, job, 'review')
    rows = db.execute("SELECT id,folder,label,body FROM jobs WHERE state='waiting' ORDER BY id").fetchall()
    if not rows:
        return
    try:
        snap = sessions.call('/api/session')['snapshot']
    except sessions.Unreachable:
        return
    except SystemExit:
        # HTTP errors are not sleep. Report once rather than retrying bad credentials silently.
        with db:
            if db.execute("UPDATE jobs SET warned=1 WHERE id=? AND warned=0", (rows[0][0],)).rowcount:
                efficiency.publish('Dispatch', 'Mac workspace preflight rejected; check Ovis access')
        return
    watched = sessions.load_watch()
    busy = [p.get('cwd') or '' for p in snap['panes']
            if p['pane_id'] in watched and p.get('agent_status') != 'idle']
    if len(busy) >= 2:
        return
    for job, folder, label, text in rows:
        if str(workspace_path(folder)) in busy:
            continue
        if label in NAMED:
            workspaces = [w['workspace_id'] for w in snap['workspaces'] if w.get('label') == label]
            matches = [p for p in snap['panes'] if p.get('workspace_id') in workspaces
                       and p.get('agent') == 'gjc' and Path(p.get('cwd') or '').resolve() == SEOYU_ROOT]
            if len(workspaces) != 1 or len(matches) != 1:
                efficiency.publish('Dispatch', f'Mac job {job}: {label} session missing or ambiguous')
                finish(db, job, 'review')
                continue
            if matches[0].get('agent_status') != 'idle':
                continue
        with db:
            db.execute("UPDATE jobs SET state='sending' WHERE id=?", (job,))
        try:
            if label in NAMED:
                pane = matches[0]['pane_id']
                sessions.send(pane, text)
            else:
                pane = sessions.open_workspace(str(workspace_path(folder)), label, text)
        except (Exception, SystemExit):
            efficiency.publish('Dispatch', f'Mac job {job}: verify workspace; automatic replay stopped')
            finish(db, job, 'review')
        else:
            finish(db, job, 'sent', pane)
            if job != current:
                efficiency.publish('Dispatch', f'Mac job {job} started in pane {pane}')
        return


def run(path, request=None):
    if not request and not path.exists():
        return
    with contextlib.closing(sqlite3.connect(path, timeout=10)) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS jobs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE,
            folder TEXT NOT NULL, label TEXT NOT NULL, body TEXT, pane TEXT,
            state TEXT NOT NULL DEFAULT 'waiting', updated INTEGER, warned INTEGER DEFAULT 0)''')
        with db:
            db.execute("DELETE FROM jobs WHERE state='sent' AND updated<?", (int(time.time())-86400,))
        job = submit(db, *request) if request else None
        with path.with_suffix('.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                drain(db, job)
        if job:
            state, pane = db.execute('SELECT state,pane FROM jobs WHERE id=?', (job,)).fetchone()
            print(state, job, pane or '')


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request', nargs='*', metavar='folder label text')
    args = parser.parse_args()
    if len(args.request) not in (0, 3):
        parser.error('expected folder label text, or no arguments to drain')
    run(DB, args.request)
