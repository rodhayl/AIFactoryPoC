"""Local supervisor contract with real private files/WAL and inert systemd."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import pytest
from orchestrator.central_maintenance import profile, TARGET, CentralAdmin
from orchestrator import central_supervisor as s
from orchestrator.remote_admin import SCHEMA
from orchestrator.offline_maintenance import OfflineLifecycle,CentralOfflineBase
from orchestrator.remote_machines import RemoteMachineError,RemoteMachineManager
from test_offline_maintenance import worker
from test_backup import state as backup_state
from test_orchestrator import env


@pytest.fixture
def state(tmp_path):
    # Separate real WAL backup source from the ASGI application's own fixture DB.
    root=tmp_path/'supervised';root.mkdir()
    yield from backup_state.__wrapped__(root)


@pytest.fixture
def local(worker,monkeypatch):
    state,w,system=worker
    p={**w.profile,'admin_identity':{'machine_id':TARGET,'authority_id':'authority'}}
    private=state.tmp/'offline.json';private.write_text(json.dumps(p));private.chmod(0o600)
    checkout=state.tmp/'installed';(checkout/'.venv/bin').mkdir(parents=True);(checkout/'orchestrator').mkdir()
    python=checkout/'.venv/bin/python';python.write_text('inert executable fixture');python.chmod(0o700)
    (checkout/'orchestrator/central_supervisor.py').write_text('# fixture')
    config=profile({'transport':'local_supervisor','checkout':str(checkout),'config':str(state.config),
                    'maintenance_config':str(private),'scope':'system','actions':['review','offline_backup','offline_verify','offline_restore_test']})
    original=OfflineLifecycle
    monkeypatch.setattr('orchestrator.offline_maintenance.OfflineLifecycle',lambda config,**kw:original(config,**kw,run=system,cgroup=w.cgroup))
    monkeypatch.setattr(CentralOfflineBase,'release_info',lambda self,r:{'path':r,'sha':'a'*40,'python':'Python 3.12.14'})
    monkeypatch.setattr(s.os,'geteuid',lambda:0)
    request={'schema':SCHEMA,'request_id':'backup-request-00001','machine_id':TARGET,'authority_id':'authority',
             'config':str(state.config),'scope':'system','action':'offline_backup','release':str(checkout),'apply':False,'maintenance_config':str(private)}
    calls=[]
    def finish(argv):
        monkeypatch.setattr(s.sys,'argv',['central_supervisor','--worker',argv[-1]])
        s.main()
    def run(argv):
        calls.append(argv)
        assert argv[0]=='systemd-run'
        finish(argv)
        return 0,''
    return SimpleNamespace(profile=config,request=request,worker=w,system=system,run=run,calls=calls,finish=finish)


def test_local_profile_has_no_ssh_or_dispatch_machine_fields():
    raw={'transport':'local_supervisor','checkout':'/srv/aio','config':'/srv/aio/config.toml',
         'maintenance_config':'/srv/offline.json','actions':['review','offline_backup']}
    p=profile(raw)
    assert p['address']=='local-supervisor' and 'known_hosts' not in p and 'user' not in p
    for wrong in ({'actions':['review','install']},{'user':'root'},{'known_hosts':'/tmp/hosts'},{'scope':'sudo'}):
        with pytest.raises(ValueError):profile({**raw,**wrong})


def test_prepare_and_backup_use_same_journal_outside_parent_and_replay_once(local):
    x=local;transport=s.LocalSupervisor(run=x.run)
    plan=transport.call(x.profile,x.request)
    assert plan['dry_run'] and all('show' in call for call in x.system.calls)
    effect={**x.request,'apply':True,'expected_sha':'a'*40,'expected_plan':plan['plan_token']}
    result=transport.call(x.profile,effect)
    assert result['component_status']['outcome']=='verified' and result['verified']
    assert transport.call(x.profile,effect)==result and len(x.calls)==2
    assert sum('stop' in c for c in x.system.calls)==sum('start' in c for c in x.system.calls)==1
    assert len(list(x.worker.backup_root.iterdir()))==1
    for argv in x.calls:
        assert '--no-block' in argv and '--collect' in argv and '--service-type=exec' in argv
        assert '--scope' not in argv and not any('sudo' in v for v in argv)
        assert all('--property='+k+'=null' in argv for k in ('StandardInput','StandardOutput','StandardError'))


def test_observation_timeout_does_not_stop_relaunch_or_recopy(local):
    x=local;plan=s.LocalSupervisor(run=x.run).call(x.profile,x.request)
    effect={**x.request,'apply':True,'expected_sha':'a'*40,'expected_plan':plan['plan_token']}
    pending=[]
    def launch(argv):pending.append(argv);return 0,''
    t=s.LocalSupervisor(run=launch,observation_seconds=0)
    with pytest.raises(RemoteMachineError,match='observación'):t.call(x.profile,effect)
    with pytest.raises(RemoteMachineError,match='reclamada'):t.call(x.profile,effect)
    assert len(pending)==1 and all('show' in c for c in x.system.calls)
    x.finish(pending[0])
    result=t.call(x.profile,effect)
    assert result['verified'] and len(pending)==1
    assert sum('stop' in c for c in x.system.calls)==1


def test_no_privilege_creation_for_unprivileged_system_owner(local,monkeypatch):
    x=local;monkeypatch.setattr(s.os,'geteuid',lambda:1000)
    with pytest.raises(RemoteMachineError,match='permisos'):s.LocalSupervisor(run=x.run).call(x.profile,x.request)
    assert not x.calls and not list(x.worker.state_dir.glob('*.supervisor-*'))


def test_retained_request_content_or_identity_cannot_change(local):
    x=local;t=s.LocalSupervisor(run=x.run);t.call(x.profile,x.request)
    with pytest.raises(RemoteMachineError):t.call(x.profile,{**x.request,'release':'/another'})
    with pytest.raises(RemoteMachineError):t.call(x.profile,{**x.request,'authority_id':'other'})
    assert len(x.calls)==1


def test_failed_launch_keeps_claim_and_never_retries(local):
    x=local;calls=[]
    def fail(argv):calls.append(argv);return 1,''
    t=s.LocalSupervisor(run=fail)
    with pytest.raises(RemoteMachineError):t.call(x.profile,x.request)
    with pytest.raises(RemoteMachineError):t.call(x.profile,x.request)
    assert len(calls)==1


def test_local_gui_uses_no_ssh_and_get_is_readonly(env,local,monkeypatch):
    from dataclasses import replace
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from test_workspace import HDR,InertDispatcher
    from test_remote_web import fields
    x=local;env.cfg=replace(env.cfg,central_maintenance=x.profile,data_dir=x.worker.data)
    manager=RemoteMachineManager(env.cfg)
    p=json.loads(Path(x.profile['maintenance_config']).read_text());p['admin_identity']['authority_id']=manager.authority_id
    Path(x.profile['maintenance_config']).write_text(json.dumps(p))
    supervisor=s.LocalSupervisor(run=x.run)
    monkeypatch.setattr(s,'LocalSupervisor',lambda:supervisor)
    client=TestClient(create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b'x'*32,remotes=manager),client=('127.0.0.1',5000))
    page=client.get('/operation/maintenance',headers=HDR)
    assert page.status_code==200 and not x.calls and 'Supervisor systemd local' in page.text
    assert 'sin SSH' in page.text
    env.db.set_paused(True,'owner')
    page=client.get('/operation/maintenance',headers=HDR)
    form=fields(page,'/operation/maintenance/prepare')
    result=client.post('/operation/maintenance/prepare',headers=HDR,data={**form,'action':'offline_backup','confirm_ssh':'yes'})
    assert result.status_code==200 and len(x.calls)==1
    assert 'Plan preparado' in result.text



def test_supervisor_refuses_another_local_instance(env,local):
    from dataclasses import replace
    x=local;env.cfg=replace(env.cfg,central_maintenance=x.profile)
    admin=CentralAdmin(RemoteMachineManager(env.cfg),env.db,transport=SimpleNamespace(call=lambda *a:pytest.fail('no supervisor')))
    env.db.set_paused(True,'owner')
    with pytest.raises(RemoteMachineError,match='otra instancia'):
        admin.prepare(TARGET,'offline_backup',admin.target(TARGET)['revision'],'another-instance-00001','owner')


def test_malformed_private_response_is_not_success_or_relaunch(local):
    x=local;t=s.LocalSupervisor(run=x.run);t.call(x.profile,x.request)
    path=x.worker.state_dir/'backup-request-00001.plan.supervisor-response.json'
    path.write_text('[]')
    with pytest.raises(ValueError,match='inválida'):t.call(x.profile,x.request)
    assert len(x.calls)==1


def test_backup_yields_http_before_waiting_for_the_worker_to_stop_its_caller(local):
    x=local;plan=s.LocalSupervisor(run=x.run).call(x.profile,x.request)
    effect={**x.request,'apply':True,'expected_sha':'a'*40,'expected_plan':plan['plan_token']}
    launched=[]
    def launch(argv):
        assert argv[0]=='systemd-run' # no polling while the caller must stop
        launched.append(argv);return 0,''
    def no_wait(*args):pytest.fail('Backup must release the HTTP request before caller shutdown')
    transport=s.LocalSupervisor(run=launch,clock=no_wait,sleep=no_wait)
    with pytest.raises(RemoteMachineError,match='observación'):transport.call(x.profile,effect)
    with pytest.raises(RemoteMachineError,match='reclamada'):transport.call(x.profile,effect)
    assert len(launched)==1 and not list(x.worker.backup_root.iterdir())
    x.finish(launched[0])
    retained=transport.call(x.profile,effect)
    assert retained['component_status']['outcome']=='verified' and len(launched)==1
    assert sum('stop' in call for call in x.system.calls)==1


def test_managed_central_runtime_uses_wrapper_without_touching_legacy(local):
    x = local
    checkout = Path(x.profile['checkout'])
    legacy = checkout / '.venv/bin/python'
    before = legacy.read_bytes()
    (checkout / '.aio-install.json').write_text('{"fixture": true}')
    wrapper = checkout / 'python.sh'
    wrapper.write_text('# inert executable wrapper fixture')
    wrapper.chmod(0o700)
    plan = s.LocalSupervisor(run=x.run).call(x.profile, x.request)
    assert plan['dry_run']
    assert str(wrapper) in x.calls[0] and str(legacy) not in x.calls[0]
    assert legacy.read_bytes() == before
