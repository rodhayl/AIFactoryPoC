"""Central GUI/adapter tests; real SQLite/WAL, inert SSH/systemd fixtures."""
from dataclasses import replace
import json
from types import SimpleNamespace
import pytest
from starlette.testclient import TestClient
from orchestrator.central_maintenance import CentralAdmin, TARGET, profile
from orchestrator.remote_machines import RemoteMachineManager, RemoteMachineError
from orchestrator.remote_admin import handle, SCHEMA
from orchestrator.offline_maintenance import OfflineLifecycle, CentralOfflineBase
from orchestrator.web import create_app
from test_orchestrator import env
from test_remote_admin_ssh import Remote, profile as ssh_profile
from test_remote_web import fields
from test_workspace import HDR, InertDispatcher
from test_offline_maintenance import worker
from test_backup import state


def setup(env, tmp_path):
    p=ssh_profile(tmp_path, actions=['offline_backup','offline_verify','offline_restore_test','review'],maintenance_config='/srv/offline.json')
    env.cfg=replace(env.cfg, central_maintenance=p)
    m=RemoteMachineManager(env.cfg);a=CentralAdmin(m,env.db,Remote())
    a.transport.wrong={'component':'offline_maintenance','bindings':[], 'unit':'aiorchestrator.service',
        'component_status':{'action':'backup','phase':'completed','outcome':'verified','service_state':'active','file_count':3}}
    return m,a


def test_central_profile_closed_scope(tmp_path):
    p=ssh_profile(tmp_path,actions=['review','offline_backup'],maintenance_config='/srv/offline.json')
    p.pop('update_release',None)
    assert profile(p)['actions']==['review','offline_backup']
    for change in ({'actions':['review','install']},{'component_config':'/srv/herdr.json'},{'maintenance_config':None}):
        with pytest.raises(RemoteMachineError):profile({**p,**change})


def test_central_no_dispatch_registration_and_pause_required(env,tmp_path):
    m,a=setup(env,tmp_path)
    assert a.records(TARGET)==[] and a.transport.calls==[]
    with pytest.raises(RemoteMachineError):a.prepare(TARGET,'offline_backup',a.target(TARGET)['revision'],'backup-request-00001','owner')
    assert not a.transport.calls
    env.db.set_paused(True,'owner')
    p=a.prepare(TARGET,'offline_backup',a.target(TARGET)['revision'],'backup-request-00001','owner')
    assert p['phase']=='prepared'
    result=a.apply(TARGET,p['id'],p['plan']['release']['sha'],p['plan']['plan_token'],'owner')
    assert result['phase']=='applied' and result['result']['component_status']['outcome']=='verified'
    with pytest.raises(RemoteMachineError):m.get_machine(TARGET)
    assert len(a.transport.calls)==2


def test_central_queue_change_invalidates_prepared_plan(env,tmp_path):
    m,a=setup(env,tmp_path);env.db.set_paused(True,'owner')
    p=a.prepare(TARGET,'offline_backup',a.target(TARGET)['revision'],'backup-request-00001','owner')
    env.db.set_paused(False,'owner')
    with pytest.raises(RemoteMachineError):a.apply(TARGET,p['id'],p['plan']['release']['sha'],p['plan']['plan_token'],'owner')
    assert len(a.transport.calls)==1


def test_central_page_readonly_and_no_fake_machine(env,tmp_path,monkeypatch):
    m,a=setup(env,tmp_path)
    monkeypatch.setattr('orchestrator.central_maintenance.CentralAdmin',lambda *args:a)
    c=TestClient(create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b'x'*32,remotes=m),client=('127.0.0.1',5000))
    page=c.get('/operation/maintenance',headers=HDR)
    assert page.status_code==200 and not a.transport.calls
    assert 'todos los proyectos' in page.text and 'central-maintenance' in page.text
    assert '/machines/central-maintenance' not in page.text
    env.db.set_paused(True,'owner')
    page=c.get('/operation/maintenance',headers=HDR)
    form=fields(page,'/operation/maintenance/prepare')
    assert c.post('/operation/maintenance/prepare',data={**form,'action':'offline_backup','confirm_ssh':'yes'},headers=HDR).status_code==200
    assert len(a.transport.calls)==1
    assert c.post('/operation/maintenance/prepare',data={},headers=HDR).status_code==403


def test_central_missing_profile_is_explicit_without_io(env):
    c=TestClient(create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b'x'*32),client=('127.0.0.1',5000))
    page=c.get('/operation/maintenance',headers=HDR)
    assert page.status_code==200 and 'No hay un perfil administrativo autorizado' in page.text
    assert '/operation/maintenance/prepare' not in page.text


def test_real_central_adapter_no_bridge_config_and_single_wal_backup(worker,monkeypatch):
    state,w,system=worker
    p={**w.profile,'admin_identity':{'machine_id':TARGET,'authority_id':'authority'}}
    path=state.tmp/'central-offline.json';path.write_text(json.dumps(p));path.chmod(0o600)
    monkeypatch.setattr(CentralOfflineBase,'release_info',lambda self,r:{'path':r,'sha':'c'*40,'python':'Python 3.12.14'})
    original=OfflineLifecycle
    monkeypatch.setattr('orchestrator.offline_maintenance.OfflineLifecycle',lambda config,**kw:original(config,**kw,run=system,cgroup=w.cgroup))
    req={'schema':SCHEMA,'request_id':'backup-request-00001','machine_id':TARGET,'authority_id':'authority',
         'config':str(state.config),'scope':'system','action':'offline_backup','release':'/opt/aio','apply':False,'maintenance_config':str(path)}
    plan=handle(req)['result'];assert plan['bindings']==[]
    effect={**req,'apply':True,'expected_sha':'c'*40,'expected_plan':plan['plan_token']}
    result=handle(effect)
    assert result['result']['component_status']['outcome']=='verified'
    assert handle(effect)==result
    assert sum('stop' in cmd for cmd in system.calls)==1
    assert len(list(w.backup_root.iterdir()))==1
    with pytest.raises(Exception):handle({**req,'authority_id':'other'})


def test_detached_launch_is_finite_and_never_repeated(tmp_path,monkeypatch):
    from orchestrator import offline_detached as d
    request={'request_id':'backup-request-00001','action':'offline_backup'}
    monkeypatch.setattr(d,'context',lambda r:(tmp_path,r['request_id']))
    calls=[]
    def spawn(argv,**kw):
        calls.append((argv,kw))
        d.atomic(tmp_path/'backup-request-00001.response.json',d.canonical({'schema':'test-result'}))
        return SimpleNamespace(poll=lambda:0)
    assert d.launch(request,spawn=spawn)=={'schema':'test-result'}
    assert d.launch(request,spawn=spawn)=={'schema':'test-result'}
    assert len(calls)==1 and calls[0][1]['start_new_session'] and calls[0][1]['close_fds']
    assert calls[0][1]['stdin']==calls[0][1]['stdout']==calls[0][1]['stderr']==d.subprocess.DEVNULL
    with pytest.raises(ValueError):d.launch({**request,'action':'review'},spawn=spawn)


def test_detached_claim_without_reply_requires_reconciliation(tmp_path,monkeypatch):
    from orchestrator import offline_detached as d
    request={'request_id':'backup-request-00001','action':'offline_backup'}
    monkeypatch.setattr(d,'context',lambda r:(tmp_path,r['request_id']))
    calls=[]
    def spawn(*args,**kwargs):calls.append(1);return SimpleNamespace(poll=lambda:1)
    with pytest.raises(ValueError):d.launch(request,spawn=spawn)
    with pytest.raises(ValueError):d.launch(request,spawn=spawn)
    assert len(calls)==1


def test_uncertain_central_effect_blocks_queue_resume_then_review(env,tmp_path):
    from orchestrator.central_maintenance import resume_queue
    m,a=setup(env,tmp_path);env.db.set_paused(True,'owner')
    p=a.prepare(TARGET,'offline_backup',a.target(TARGET)['revision'],'backup-request-00001','owner')
    a.transport.fail=True
    assert a.apply(TARGET,p['id'],p['plan']['release']['sha'],p['plan']['plan_token'],'owner')['phase']=='uncertain'
    with pytest.raises(RemoteMachineError):resume_queue(m,env.db,'owner')
    assert env.db.paused()
    a.transport.fail=False
    r=a.prepare(TARGET,'review',a.target(TARGET)['revision'],'review-request-00001','owner')
    assert a.apply(TARGET,r['id'],r['plan']['release']['sha'],r['plan']['plan_token'],'owner')['phase']=='applied'
    resume_queue(m,env.db,'owner');assert not env.db.paused()


def test_private_worker_fifo_rejected_without_waiting(tmp_path):
    import os
    from orchestrator.offline_detached import read_private
    fifo=tmp_path/'response.json';os.mkfifo(fifo,0o600)
    with pytest.raises(ValueError,match='no verificable'):read_private(fifo)


def test_toml_loads_explicit_central_profile_without_remote_machine(env,tmp_path):
    from orchestrator.config import load, ConfigError
    config=tmp_path/'config/o.toml'
    with config.open('a') as f:
        f.write('''
[central_maintenance]
address = "central.tailtest.ts.net"
user = "agent"
checkout = "/srv/aio"
config = "/srv/aio/config/o.toml"
known_hosts = "/srv/existing-known-hosts"
maintenance_config = "/srv/offline.json"
actions = ["review", "offline_backup", "offline_verify", "offline_restore_test"]
''')
    cfg=load(config)
    assert cfg.central_maintenance['config']=='/srv/aio/config/o.toml' and cfg.remote_admin=={}
    config.write_text(config.read_text().replace('"offline_backup",','"herdr_stop",'))
    with pytest.raises(ConfigError):load(config)
