import importlib
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

KEY='research:'+'a'*64
TOPIC='Atlas/Notes/ai/Example.md'


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/'oci-gajaeway/ops'))
    a=importlib.import_module('research_archive')
    monkeypatch.setattr(a,'ROOT',tmp_path/'archive')
    monkeypatch.setattr(a,'DATA',tmp_path)
    db=sqlite3.connect(':memory:')
    db.executescript('''create table link_research(key,revision,reply_revision,status,msg_key,msg_id,date);
        create table stories(key,tg_chat_id,tg_message_id,edit_dead);
        create table duksua_ledger(msg_key,status,capture);''')
    db.execute('insert into stories values(?,?,100,0)',(KEY,a.GROUP))
    db.execute("insert into link_research values(?,1,1,'answered',?,42,1794201233)",(KEY,a.GROUP+':42'))
    db.execute("insert into duksua_ledger values(?,'skipped',null)",(a.GROUP+':42',))
    yield a,db
    db.close()


def test_dm_report_deduplicates_and_retries(archive,monkeypatch):
    a,db=archive
    a.ROOT.mkdir()
    args=('Title','ai',[TOPIC],'Report [source](https://example.org/post)')
    a.stage_dm(*args)
    a.stage_dm(*args)
    files=list((a.ROOT/'dm-pending').glob('*.json'))
    assert len(files)==1 and files[0].stat().st_mode & 0o777 == 0o600
    writer=SimpleNamespace(save_reports=lambda items: (_ for _ in ()).throw(RuntimeError()))
    monkeypatch.setitem(sys.modules,'research_writer',writer)
    with pytest.raises(RuntimeError):
        a.drain_dm()
    assert files[0].exists()
    reports=[]
    writer.save_reports=reports.extend
    a.drain_dm()
    a.stage_dm(*args)
    a.drain_dm()
    assert len(reports)==1 and reports[0]['links']==['https://example.org/post']
    assert not files[0].exists()


@pytest.mark.parametrize('body',['https://t.me/c/123/456','https://example.org/?token=secret','user@example.org','chat_id: 123','https://example.slack.com/archives/x'])
def test_private_material_rejected(archive,body):
    a,_=archive
    with pytest.raises(ValueError):
        a.stage_dm('Title','ai',[TOPIC],body)
    assert not a.ROOT.exists()


def test_reject_stale_revision_and_conflicting_content(archive):
    a,db=archive
    args=['Title','ai',[TOPIC],'Body']
    with pytest.raises(ValueError):
        a.stage(db,KEY,2,*args)
    a.stage(db,KEY,1,*args)
    a.stage(db,KEY,1,*args)
    with pytest.raises(ValueError):
        a.stage(db,KEY,1,*args[:-1],'Other')
    db.execute('update stories set edit_dead=1')
    with pytest.raises(ValueError):
        a.stage(db,KEY,1,*args)
    assert len(list((a.ROOT/'pending').glob('*.json')))==1


def test_recover_skipped_retains_source_until_confirmed(archive,monkeypatch):
    a,db=archive
    source=a.DATA/'research-notes'/f'{a.GROUP}_42.md'
    source.parent.mkdir()
    source.write_text(f'research_key: {KEY}\nrevision: 1\nmsg_key: {a.GROUP}:42\n\nfull report')
    a.recover(db,{'42':['Title','ai',TOPIC]})
    writer=SimpleNamespace(save_many=lambda items:['Atlas/Sources/verified.md'],receipt_for=lambda path:{'proof':1})
    monkeypatch.setitem(sys.modules,'research_writer',writer)
    def mark(args,**kwargs):
        assert args[2:5]==['mark',a.GROUP+':42','captured']
        assert json.loads(kwargs['input'])=={'proof':1}
        raise RuntimeError('rejected')
    monkeypatch.setattr(a.subprocess,'run',mark)
    with pytest.raises(RuntimeError):
        a.drain(db)
    assert source.exists() and list((a.ROOT/'pending').glob('*.json'))
    monkeypatch.setattr(a.subprocess,'run',lambda *args,**kwargs:None)
    a.drain(db)
    assert (source.parent/'done'/source.name).read_text().endswith('full report')
    assert not list((a.ROOT/'pending').glob('*.json'))
