import importlib
import json
import sqlite3
from pathlib import Path

import pytest


@pytest.fixture
def engine(tmp_path,monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/'oci-gajaeway/ops'))
    r=importlib.import_module('research')
    monkeypatch.setattr(r,'VAULT',tmp_path)
    monkeypatch.setattr(r.archive,'ROOT',tmp_path/'archive')
    monkeypatch.setattr(r.archive,'DB',tmp_path/'tg.db')
    topic='Atlas/Notes/ai/Example.md'
    (tmp_path/topic).parent.mkdir(parents=True)
    (tmp_path/topic).touch()
    data=dict(title='A & B',domain='ai',topics=[topic],sources=['https://example.org/original'],limitations='Partial coverage')
    data.update({s:dict(summary='Summary [1] <test>',detail='Archive only') for s in r.SECTIONS})
    return r,data


def test_parity_and_private_reuse(engine):
    r,data=engine
    doc,md=r.compile_report(data,'dm')
    group,html=r.compile_report(data,'group')
    assert doc==group and 'Archive only' in doc[-1] and 'Archive only' not in md+html
    assert '&lt;test&gt;' in html and '**[Research]' in md
    r.archive.ROOT.mkdir()
    r.archive.stage_dm(*doc)
    assert r.prior('dm','example.org')['body']==doc[-1]
    assert r.prior('group','example.org') is None


@pytest.mark.parametrize('field,value',[('limitations',''),('sources',[]),('sources',['https://host.ts.net/path']),('title','token=secret')])
def test_rejects_invalid_reports(engine,field,value):
    r,data=engine
    data[field]=value
    with pytest.raises(ValueError):
        r.compile_report(data,'group')


def test_no_resend_after_ledger_interruption(engine,monkeypatch):
    r,data=engine
    key='research:'+'a'*64
    db=sqlite3.connect(r.archive.DB)
    db.executescript('create table link_research(key,revision,reply_revision,status,msg_key,msg_id,date);create table stories(key,tg_chat_id,tg_message_id,edit_dead);')
    db.execute("insert into link_research values(?,1,0,'sent',?,42,1794201233)",(key,r.archive.GROUP+':42'))
    db.execute('insert into stories values(?,?,123,0)',(key,r.archive.GROUP))
    db.commit()
    calls=[]
    def send(args,**kw):
        calls.append(args[0])
        if args[0]!='node':
            db.execute('update link_research set reply_revision=1')
            db.commit()
        elif len(calls)==2:
            raise RuntimeError('interrupted')
        else:
            db.execute("update link_research set status='answered'")
            db.commit()
    monkeypatch.setattr(r.subprocess,'run',send)
    with pytest.raises(RuntimeError):
        r.deliver_group(key,1,*r.compile_report(data,'group'))
    data['title']='New draft'
    r.deliver_group(key,1,*r.compile_report(data,'group'))
    assert len(calls)==3 and calls[-2:]==['node','node']
    assert r.prior('group','example.org')['title']=='A & B'
    assert not r.prior('dm','example.org')
    db.close()
