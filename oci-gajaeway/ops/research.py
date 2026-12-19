#!/usr/bin/env python3
"""One report, two transports. No conversation content is read across scopes."""
import argparse
import contextlib
import html
import json
import ipaddress
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from urllib.parse import urlsplit

import research_archive as archive

VAULT = Path('/workspace/Personal-Vault')
ALERT = Path('/workspace/tg/alert')
SECTIONS = ('결론', '근거와 작동 방식', '검증과 비교', '반론과 한계', '적용과 다음 판단')


def prior(scope, term):
    term = term.strip().casefold()
    if len(term) < 3:
        raise ValueError('use a specific topic or URL')
    folders = ('dm-pending', 'dm-done') if scope == 'dm' else ('pending', 'done')
    paths = [p for folder in folders for p in (archive.ROOT / folder).glob('*.json')]
    for path in sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True):
        if path.is_symlink():
            continue
        record = json.loads(path.read_text())
        item = record if scope == 'dm' else record['item']
        if any(term in item[k].casefold() for k in ('title','body')):
            return {k: item[k] for k in ('title','date','body')}
    return None


def compile_report(data, scope, tag='Research'):
    title, domain, topics = data['title'], data['domain'], data['topics']
    if len(title)>40 or not isinstance(topics,list):
        raise ValueError('check title and topics')
    sources = data['sources']
    if not isinstance(sources,list) or len(sources)>12:
        raise ValueError('provide up to twelve sources')
    hosts = set()
    refs = []
    for n, url in enumerate(sources,1):
        parsed = urlsplit(url)
        if (parsed.scheme!='https' or not parsed.hostname or parsed.username is not None
                or re.search(r'[\s<>"`\[\]()]',url) or parsed.hostname.endswith(('.local','.internal','.ts.net'))):
            raise ValueError('use public HTTPS source links')
        host=parsed.hostname.rstrip('.')
        try:
            address=ipaddress.ip_address(host)
        except ValueError:
            if '.' not in host or host.endswith(('.localhost','.ts.net','.internal','.local')):
                raise ValueError('not a public hostname')
        else:
            if not address.is_global:
                raise ValueError('not a public address')
        hosts.add(host.removeprefix('www.'))
        refs.append(f'[{n}]({url})')
    limitations = data.get('limitations','').strip()
    if len(hosts)<3 and not limitations:
        raise ValueError('provide corroboration or explicitly state the missing evidence')
    report, brief = [], []
    for label in SECTIONS:
        section = data[label]
        summary = section['summary'].strip()
        detail = section.get('detail','').strip()
        if not summary or '\n' in summary:
            raise ValueError(f'{label}: provide a single summary paragraph')
        report.append(f'## {label}\n\n{summary}'+('\n\n'+detail if detail else ''))
        brief.append((label,summary))
    if limitations:
        report.append('## 근거 범위\n\n'+limitations)
        brief.append(('근거 범위',limitations))
    if refs:
        report.append('## 출처\n\n'+'\n'.join(refs))
    body='\n\n'.join(report)
    citations = re.findall(r'\[(\d+)\]', '\n'.join(report[:-1] if refs else report))
    if set(citations) != {str(i) for i in range(1,len(sources)+1)}:
        raise ValueError('cite each listed source by number in the report')
    archive.report(title,domain,topics,body)
    if any(not (VAULT/t).is_file() for t in topics):
        raise ValueError('select existing Atlas topic paths')
    group = scope=='group'
    def render(text):
        if group:
            return html.escape(text,quote=False)
        return text
    def heading(text):
        return f'<b>{render(text)}</b>' if group else f'**{text}**'
    lines=[heading(f'[{tag}] {title}')]
    for label,text in brief:
        if label!='결론':
            lines.extend(['',heading(label)])
        lines.append(render(text))
    if refs:
        links = [f'<a href="{html.escape(url,quote=True)}">[{n}]</a>' for n,url in enumerate(sources,1)] if group else refs
        lines.extend(['','출처 · '+' · '.join(links)])
    answer='\n'.join(lines)
    if len(answer.encode('utf-16-le'))>8192:
        raise ValueError('shorten summaries; retain details in full report')
    return (title,domain,topics,body), answer


def deliver_group(key,revision,document,answer):
    if re.fullmatch('research:[0-9a-f]{64}',key):
        table,mark='link_research','research-mark'
    elif re.fullmatch('reply:'+archive.GROUP+':[1-9][0-9]*',key):
        table,mark='owner_replies','reply-mark'
    else:
        raise ValueError('invalid group key')
    with contextlib.closing(sqlite3.connect(archive.DB.as_uri()+'?mode=ro',uri=True)) as db:
        row=db.execute(f"SELECT status,reply_revision FROM {table} WHERE key=? AND revision=? AND msg_key=? || ':' || msg_id",(key,revision,archive.GROUP)).fetchone()
        if not row or row[0] not in ('pending','sent','answered'):
            raise ValueError('stale or inactive group request')
        # Keep the report that generated the delivered reply across retries.
        draft=archive.ROOT/'prepared'/f'{key}.{revision}.json'
        if draft.exists():
            saved=json.loads(draft.read_text())
            document,answer=saved['document'],saved['answer']
        elif row[0]=='answered' or row[1]==revision:
            raise ValueError('already delivered without a matching prepared report')
        else:
            archive.store(draft,dict(document=list(document),answer=answer))
        if row[0]!='answered':
            if row[1]!=revision:
                subprocess.run([str(ALERT/'dispatch.sh'),'send','msg','--story',key,'--revision',str(revision)],
                               input=answer,text=True,check=True,capture_output=True)
            subprocess.run(['node',str(ALERT/'ledger.js'),mark,key,'answered',document[0],'--revision',str(revision)],
                           check=True,capture_output=True)
        archive.stage(db,key,revision,*document)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('scope',choices=['dm','group'])
    parser.add_argument('--prior')
    parser.add_argument('--preview',action='store_true')
    parser.add_argument('--key')
    parser.add_argument('--revision',type=int)
    args=parser.parse_args()
    os.umask(0o077)
    if args.prior:
        print(json.dumps(prior(args.scope,args.prior),ensure_ascii=False))
        return
    tag='Answer' if (args.key or '').startswith('reply:') else 'Research'
    document,answer=compile_report(json.load(sys.stdin),args.scope,tag)
    if args.preview:
        print(answer)
        return
    archive.ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    if args.scope=='dm':
        if args.key or args.revision is not None:
            parser.error('DM does not accept group routing')
        archive.stage_dm(*document)
        print(answer)
    elif args.key and args.revision and args.revision>0:
        deliver_group(args.key,args.revision,document,answer)
    else:
        parser.error('group delivery requires key and positive revision')


if __name__=='__main__':
    main()
