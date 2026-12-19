#!/usr/bin/env python3
"""Archive delivered group research independently of the raw daily capture filter."""
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

DATA = Path(__file__).resolve().parents[1] / 'data'
ROOT = DATA / 'research-archive'
DB = Path('/workspace/tg/data/tg.db')
GROUP = str(json.load(open(os.environ["SEOYU_PROFILE"]))["spread_chat_id"])
KST = dt.timezone(dt.timedelta(hours=9))


def store(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w') as tmp:
        json.dump(value, tmp, ensure_ascii=False)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.link(tmp.name, path)
    except FileExistsError:
        if json.loads(path.read_text()) != value:
            raise ValueError('conflicting research revision')
    finally:
        Path(tmp.name).unlink()


def delivered(db, key, revision):
    if re.fullmatch(r'research:[0-9a-f]{64}', key):
        table = 'link_research'
    elif re.fullmatch('reply:' + GROUP + r':[1-9][0-9]*', key):
        table = 'owner_replies'
    else:
        raise ValueError('invalid delivery key')
    row = db.execute(f'''SELECT r.msg_id,r.date FROM {table} r JOIN stories s ON s.key=r.key
        WHERE r.key=? AND r.revision=? AND r.reply_revision=r.revision AND r.status='answered'
        AND r.msg_key=? || ':' || r.msg_id AND s.tg_chat_id=? AND s.tg_message_id>0 AND s.edit_dead=0''',
        (key, revision, GROUP, GROUP)).fetchone()
    if not row:
        raise ValueError('unverified delivery')
    return row


def stage(db, key, revision, title, domain, topics, body):
    msg, timestamp = delivered(db, key, revision)
    if not title.strip() or len(title)>40 or '\n' in title or not body.strip() or len(body)>100000:
        raise ValueError('invalid report')
    if not 1 <= len(topics) <= 3 or any(not re.fullmatch(r'Atlas/Notes/[\w-]+/[\w.-]+\.md', t) for t in topics):
        raise ValueError('invalid topics')
    if domain not in {'crypto','ai','development','learning','macro','career','life'}:
        raise ValueError('invalid domain')
    item = dict(chat_id=GROUP, msg_id=msg, date=dt.datetime.fromtimestamp(timestamp,KST).date().isoformat(),
                title=title, domain=domain, topics=topics, body=body)
    name = hashlib.sha256(f'{key}:{revision}'.encode()).hexdigest()+'.json'
    record = dict(key=key, revision=revision, item=item)
    if (ROOT/'done'/name).exists():
        store(ROOT/'done'/name, record)
    else:
        store(ROOT/'pending'/name, record)


def recover(db, metadata):
    for msg, (title, domain, topic) in metadata.items():
        if not msg.isdecimal():
            raise ValueError('invalid source')
        key = GROUP+':'+msg
        note = DATA/'research-notes'/f'{GROUP}_{msg}.md'
        if note.is_symlink():
            raise ValueError('invalid note')
        header, body = note.read_text().split('\n\n',1)
        fields = dict(line.split(': ',1) for line in header.splitlines())
        rkey, rev = fields['research_key'], int(fields['revision'])
        if fields['msg_key'] != key or delivered(db,rkey,rev)[0] != int(msg):
            raise ValueError('source mismatch')
        stage(db,rkey,rev,title,domain,[topic],body)


def drain(db):
    batch = ROOT/'active.json'
    if not batch.exists():
        names = [p.name for p in sorted((ROOT/'pending').glob('*.json'))[:20]]
        if not names:
            return
        store(batch, names)
    names = json.loads(batch.read_text())
    if not all(re.fullmatch(r'[0-9a-f]{64}\.json', name) for name in names):
        raise ValueError('invalid archive batch')
    paths = [ROOT/'pending'/name for name in names]
    paths = [p if p.exists() else ROOT/'done'/p.name for p in paths]
    import research_writer
    records = [json.loads(p.read_text()) for p in paths]
    for record in records:
        msg, _ = delivered(db, record['key'], record['revision'])
        if msg != record['item']['msg_id'] or record['item']['chat_id'] != GROUP:
            raise ValueError('source mismatch')
    targets = research_writer.save_many([r['item'] for r in records])
    for path, record, target in zip(paths, records, targets, strict=True):
        if path.parent == ROOT/'done':
            continue
        msg = record['item']['msg_id']
        key = f'{GROUP}:{msg}'
        row = db.execute('select status,capture from duksua_ledger where msg_key=?',(key,)).fetchone()
        if row and row[0] not in ('captured','appended'):
            receipt = research_writer.receipt_for(target)
            subprocess.run(['node','/workspace/tg/alert/ledger.js','mark',key,'captured','Research archive',target,
                            '--sync-receipt','-'], input=json.dumps(receipt), text=True, check=True, capture_output=True)
        original = DATA/'research-notes'/f'{GROUP}_{msg}.md'
        if original.exists() and original.read_text().partition('\n\n')[2] == record['item']['body']:
            done = original.parent/'done'/original.name
            done.parent.mkdir(exist_ok=True)
            if not done.exists():
                original.rename(done)
        (ROOT/'done').mkdir(mode=0o700,exist_ok=True)
        path.rename(ROOT/'done'/path.name)
    batch.unlink()
    print('Archived:',len(targets))


def report(title, domain, topics, body):
    if not title.strip() or len(title)>80 or '\n' in title or not body.strip() or len(body)>100000:
        raise ValueError('invalid report')
    if domain not in {'crypto','ai','development','learning','macro','career','life'}:
        raise ValueError('invalid domain')
    if not 1 <= len(topics) <= 3 or any(not re.fullmatch(r'Atlas/Notes/[\w-]+/[\w.-]+\.md', t) for t in topics):
        raise ValueError('invalid topics')
    text = title.strip()+'\n'+body.strip()
    if re.search(r'(?i)https?://(?:t\.me/c/|[^/\s]*@)|(?:token|password|signature|api[_-]?key|x-amz-credential)\s*[=:]|\bBearer\s+\S+|-----BEGIN .*PRIVATE KEY|[\w.+-]+@[\w.-]+\.\w+|\b(?:chat_id|message_id|owner_id)\s*[:=]|slack\.com/archives/',text):
        raise ValueError('remove private material before archiving')
    identity = hashlib.sha256(text.encode()).hexdigest()
    return dict(title=title.strip(),domain=domain,topics=topics,body=body.strip(),report_id=identity,
                links=list(dict.fromkeys(re.findall(r'https://[^\s<>\])]+',body))))


def stage_dm(title,domain,topics,body):
    item = report(title,domain,topics,body)
    name = item['report_id']+'.json'
    with (ROOT/'dm.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if any((ROOT/d/name).exists() for d in ('dm-pending','dm-done')):
            return
        item['date'] = dt.datetime.now(KST).date().isoformat()
        store(ROOT/'dm-pending'/name,item)


def drain_dm():
    import research_writer
    for path in sorted((ROOT/'dm-pending').glob('*.json'))[:10]:
        item = json.loads(path.read_text())
        expected = report(item['title'],item['domain'],item['topics'],item['body'])
        if item != dict(expected,date=item['date']) or path.stem != expected['report_id']:
            raise ValueError('report identity mismatch')
        research_writer.save_reports([item])
        (ROOT/'dm-done').mkdir(mode=0o700,exist_ok=True)
        path.rename(ROOT/'dm-done'/path.name)


def main(args):
    os.umask(0o077)
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    if len(args)>=4 and args[0]=='dm':
        return stage_dm(args[1],args[2],args[3:],sys.stdin.read())
    with contextlib.closing(sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
        if args == ['recover']:
            recover(db,json.load(sys.stdin))
        elif args == ['drain']:
            with (ROOT/'worker.lock').open('a') as lock:
                try:
                    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                try:
                    drain(db)
                finally:
                    drain_dm()
        elif len(args)>=6 and args[0]=='group':
            stage(db,args[1],int(args[2]),args[3],args[4],args[5:],sys.stdin.read())
        else:
            raise SystemExit('group KEY REV TITLE DOMAIN TOPIC... < report.md | recover | drain')


if __name__=='__main__':
    main(sys.argv[1:])
