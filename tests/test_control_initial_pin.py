"""Initial pin adoption only. Local SQLite/Git fixture, never a real CONTROL."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

import pytest

from orchestrator.control_cycle import ControlCycles
from orchestrator.control_reader import ReaderError
from orchestrator.db import DB
from test_control_cycle import native
from test_orchestrator import env
from test_workspace import HDR, InertDispatcher
from test_bridge_manager import Notifier

OLD='1e828f990159ea713b7d49367a5a2346fbb56f374a037fbd5eb5a5c143a151f1'


@pytest.fixture
def initial(native):
    n=native;db=DB(n.tmp_path/'initial-pin.sqlite')
    old_spec=replace(n.spec,sha256=OLD,enabled=False)
    old_project=replace(n.project,control_reader=old_spec)
    old_cfg=SimpleNamespace(projects={'fixture':old_project},bridges=n.cfg.bridges,inbound_sources=n.cfg.inbound_sources)
    ControlCycles(db,old_cfg,reader_factory=n.reader_factory)
    spec=replace(n.spec,enabled=False);project=replace(n.project,control_reader=spec)
    cfg=SimpleNamespace(projects={'fixture':project},bridges=n.cfg.bridges,inbound_sources=n.cfg.inbound_sources)
    cycle=ControlCycles(db,cfg,reader_factory=n.reader_factory)
    def adopt(**changes):
        v=cycle.view('fixture');args=dict(revision=v['revision'],fingerprint=v['fingerprint'],by='fixture-owner')
        args.update(changes)
        return cycle.reconcile_initial_pin('fixture',{'previous_reader_sha256':OLD,'confirm_initial_pin':True},**args)
    return SimpleNamespace(**locals())


def test_initial_adoption_audits_without_execution_or_native_mutation(initial):
    x=initial;n=x.n
    # The native owner may already retain accepted work; AIO has never observed it.
    first=n.reader.invoke('check');n.reader.invoke('accept',control_sha256=first['control_sha256'],control_commit=first['control_commit'])
    before={p.name:p.read_bytes() for p in n.project.control_state.parent.iterdir() if p.is_file()}
    calls=list(n.calls);result=x.adopt()
    assert result['enabled'] is False and result['execution_started'] is False
    assert x.cycle.view('fixture')['status']=='NOT_OBSERVED' and not x.cycle.enabled('fixture')
    assert n.calls==calls and before=={p.name:p.read_bytes() for p in n.project.control_state.parent.iterdir() if p.is_file()}
    assert not x.db.rows('SELECT * FROM jobs') and not x.db.rows('SELECT * FROM reservations')
    assert not x.db.rows('SELECT * FROM control_cycle_operations')
    audits=x.db.rows('SELECT * FROM control_cycle_pin_adoptions')
    assert len(audits)==1 and audits[0]['by_actor']=='fixture-owner'


def test_double_post_lost_ack_is_same_immutable_adoption(initial):
    x=initial;v=x.cycle.view('fixture');args=dict(revision=v['revision'],fingerprint=v['fingerprint'])
    with ThreadPoolExecutor(2) as pool:results=list(pool.map(lambda _:x.adopt(**args),range(2)))
    assert results[0]==results[1] and not x.n.calls
    before=[dict(r) for r in x.db.rows('SELECT * FROM control_cycle_pin_adoptions')]
    restarted=ControlCycles(x.db,x.cfg,reader_factory=x.n.reader_factory)
    result=restarted.reconcile_initial_pin('fixture',{'previous_reader_sha256':OLD,'confirm_initial_pin':True},by='fixture-owner',**args)
    assert result==results[0] and before==[dict(r) for r in x.db.rows('SELECT * FROM control_cycle_pin_adoptions')]
    assert len(before)==1


@pytest.mark.parametrize('field',['observed_json','observed_sha256','observed_at','next_check','status','operation'])
def test_any_observation_or_attempt_blocks_initial_adoption(initial,field):
    x=initial
    with x.db.tx() as c:
        if field=='operation':
            c.execute("INSERT INTO control_cycle_operations VALUES('operation','fixture','fp','accept','uncertain','{}','sha',NULL,NULL,1,1)")
        else:
            value={'observed_json':'{}','observed_sha256':'a'*64,'observed_at':1,'next_check':1,'status':'CHECKING'}[field]
            c.execute('UPDATE control_cycles SET '+field+'=? WHERE project_id=?',(value,'fixture'))
    before=[dict(r) for r in x.db.rows('SELECT * FROM control_cycles')]
    with pytest.raises(ReaderError):x.adopt()
    assert before==[dict(r) for r in x.db.rows('SELECT * FROM control_cycles')]
    assert not x.n.calls and not x.db.rows('SELECT * FROM control_cycle_pin_adoptions')


@pytest.mark.parametrize('change',['owner','source','path','python','bridge','state','repo'])
def test_only_hash_may_change_not_any_identity(initial,change):
    x=initial;p=x.project;spec=x.spec;bridge=x.cfg.bridges['fixture']
    if change=='owner':spec=replace(spec,executor_id='other')
    elif change=='source':spec=replace(spec,source='different')
    elif change=='path':spec=replace(spec,path=str(x.n.tmp_path/'another-reader'))
    elif change=='python':spec=replace(spec,python='/another/python')
    elif change=='bridge':bridge=replace(bridge,branch='different')
    elif change=='state':p=replace(p,control_state=x.n.tmp_path/'different-state.json')
    else:p=replace(p,path=x.n.tmp_path/'different-repository')
    x.cycle.projects['fixture']=replace(p,control_reader=spec)
    x.cycle.cfg=SimpleNamespace(**{**vars(x.cfg),'bridges':{'fixture':bridge}})
    with pytest.raises(ReaderError):x.adopt()
    assert not x.n.calls and not x.db.rows('SELECT * FROM control_cycle_pin_adoptions')


@pytest.mark.parametrize('change',['enabled','bytes','revision','fingerprint','confirmation','extra'])
def test_guard_validation_is_no_effect(initial,change):
    x=initial;args={};request={'previous_reader_sha256':OLD,'confirm_initial_pin':True}
    if change=='enabled':x.cycle.projects['fixture']=replace(x.project,control_reader=replace(x.spec,enabled=True))
    elif change=='bytes':x.cycle.projects['fixture']=replace(x.project,control_reader=replace(x.spec,sha256='f'*64))
    elif change=='revision':args['revision']=0
    elif change=='fingerprint':args['fingerprint']='0'*64
    elif change=='confirmation':request['confirm_initial_pin']=False
    else:request['owner']='other'
    v=x.cycle.view('fixture');params=dict(revision=v['revision'],fingerprint=v['fingerprint'],by='fixture-owner');params.update(args)
    with pytest.raises(ReaderError):x.cycle.reconcile_initial_pin('fixture',request,**params)
    assert not x.n.calls and not x.db.rows('SELECT * FROM control_cycle_pin_adoptions')


def test_verification_failure_rolls_back_audit_and_fingerprint(initial,monkeypatch):
    x=initial;before=[dict(r) for r in x.db.rows('SELECT * FROM control_cycles')]
    # Failure between audit INSERT and row update is one DB transaction.
    with x.db.tx() as c:
        c.execute("CREATE TRIGGER reject_pin BEFORE UPDATE OF fingerprint ON control_cycles BEGIN SELECT RAISE(ABORT,'fixture fault'); END")
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):x.adopt()
    assert before==[dict(r) for r in x.db.rows('SELECT * FROM control_cycles')]
    assert not x.db.rows('SELECT * FROM control_cycle_pin_adoptions') and not x.n.calls


def test_gui_initial_pin_cas_draft_and_csrf_no_owner_or_reader(initial,env):
    from orchestrator.bridge_manager import BridgeManager
    from orchestrator.web import create_app
    from starlette.testclient import TestClient
    from test_control_cycle_ui import form,post
    x=initial;n=x.n
    env.cfg.projects['fixture']=x.project;env.cfg.bridges['fixture']=x.cfg.bridges['fixture']
    env.cfg.inbound_sources['native']=x.cfg.inbound_sources['native']
    manager=BridgeManager(x.db,env.cfg,notifier=Notifier());manager.control_cycles.reader_factory=n.reader_factory
    dispatcher=InertDispatcher()
    client=TestClient(create_app(env.cfg,x.db,dispatcher,env.herdr,b'q'*32,bridges=manager),client=('127.0.0.1',5000))
    try:
        fields,page=form(client);assert 'Conciliar el pin inicial' in page.text
        view=manager.control_cycles.view('fixture')
        assert view['retained_fingerprint'] in page.text and view['fingerprint'] in page.text
        assert view['retained_fingerprint']!=view['fingerprint']
        data={**fields,'action':'reconcile_initial_pin','previous_reader_sha256':OLD,'confirm_initial_pin':'yes'}
        assert post(client,{**data,'csrf':'bad'}).status_code==403
        stale=post(client,{**data,'revision':'0'})
        assert stale.status_code==409 and 'value="'+OLD+'"' in stale.text and 'name="revision" value="0"' in stale.text
        assert post(client,{**data,'confirm_initial_pin':'no'}).status_code==409
        assert post(client,data).status_code==303
        assert post(client,data).status_code==303
        current=client.get('/projects/fixture/control',headers=HDR)
        assert 'NOT_OBSERVED' in current.text and 'Adaptador desactivado' in current.text
        assert 'Conciliar el pin inicial' not in current.text
        assert not n.calls and not manager._owners and not manager.notifier.sent and not dispatcher.launches
        assert len(x.db.rows('SELECT * FROM control_cycle_pin_adoptions'))==1
    finally:manager.close()
