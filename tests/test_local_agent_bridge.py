"""Local runtime with real SQLite/journal and inert Herdr, no model or socket."""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.local_agent_bridge import LocalAgentConfig, LocalAgentBridge, parse_config
from orchestrator.remote_bridge import RemoteBridgeError
from orchestrator.remote_machines import RemoteMachineManager, RemoteMachineError
from test_orchestrator import env


class Native:
    def __init__(self, path):
        self.path = str(path)
        self.phase = 'idle'
        self.thread = 'native-thread'
        self.terminal = 'terminal-own'
        self.prompts = []
        self.lose_response = False

    def agent_get(self, name, **kwargs):
        assert name == 'wOwn:p1'
        return dict(pane_id='wOwn:p1', terminal_id=self.terminal, workspace_id='wOwn',
                    cwd=self.path, agent_status=self.phase)

    def conversation_of(self, pane, info):
        return {'id':self.thread,'source':'herdr:codex'} if self.thread else None

    def agent_prompt(self, name, text):
        self.prompts.append(text)
        if self.lose_response:
            raise OSError('Lost response, effect unknown')

    def agent_read_visible(self, name):
        return 'A finite observation, not proof of completion'


@pytest.fixture
def local(env):
    setting = LocalAgentConfig('local-primary','aio','codex','native-thread',str(env.proj),
                              'wOwn:p1','wOwn:p1','terminal-own','wOwn',True,True,True)
    cfg = replace(env.cfg, local_agent_bridge=setting)
    def forbidden(*a):
        pytest.fail('Local runtime must not request a secret or use network transport')
    m = RemoteMachineManager(cfg, transport=SimpleNamespace(call=forbidden),secret_provider=forbidden)
    m.bind_queue(env.db)
    h = Native(env.proj)
    m.local_bridge = LocalAgentBridge(m,h);m.local_bridge.register()
    machine = m.get_machine('local-primary')
    machine = m.verify(machine['id'],machine['revision'],'owner','verify-local-000001')
    m.action(machine['id'],'activate',machine['revision'],'activate-local-0001','owner')
    m.git_channel_guard = lambda target:(True,'')
    m.git_execution_test = lambda *args:'git_authorized_work'
    return SimpleNamespace(m=m,h=h,db=env.db,cfg=cfg)


def enqueue(x, key='request-local-00001'):
    return x.m.enqueue('local-primary',dict(project_id='aio',agent_id='codex',thread_id='native-thread',
             title='Finite work',instructions='Authorized inert fixture',criteria=['Bound result']),key,'owner',
             source_channel={'channel':'aio','fingerprint':'f'*64,'request_id':key})['primary_job_id']


def receipt(x,jid):
    project=Path(x.cfg.local_agent_bridge.project_path);p=project/'.orq/results'/f'{jid}.json'
    p.parent.mkdir(parents=True,exist_ok=True)
    j=x.db.job(jid);p.write_text(json.dumps({'job_id':jid,'nonce':j['nonce'],'status':'completed',
             'summary':'Finite fixture result','criteria':[{'id':1,'met':True,'evidence':'Fixture evidence'}]}))


def test_capability_and_discovery_without_network_or_new_jobs(local):
    x=local;m=x.m.get_machine('local-primary')
    assert m['transport']=='local' and not m['enrollment']['key_environment']
    assert not m['enrollment']['ssh_command'] and not x.db.jobs() and not x.h.prompts
    observed=x.m.discover_agents(m['id'],m['revision'],'owner','discover-local-0001')
    assert observed['availability']['aio']['agents'][0]['identity']=='matched'


@pytest.mark.parametrize('reason',['busy','wrong-thread','missing-thread','wrong-terminal','wrong-cwd'])
def test_unavailable_or_wrong_native_identity_never_reserves_or_sends(local,reason):
    x=local;jid=enqueue(x)
    if reason=='busy':x.h.phase='working'
    elif reason=='wrong-thread':x.h.thread='other'
    elif reason=='missing-thread':x.h.thread=None
    elif reason=='wrong-terminal':x.h.terminal='other'
    else:x.h.path='/unrelated'
    assert x.db.reserve_next() is None
    assert x.db.job(jid)['attempts']==0 and not x.db.reservations() and not x.h.prompts


def test_same_primary_job_single_send_and_terminal_proof_releases_only_own_turn(local):
    x=local;jid=enqueue(x);assert x.db.reserve_next()==jid;x.m.dispatch_queued(jid)
    assert len(x.db.jobs())==1 and len(x.h.prompts)==1 and x.db.job(jid)['attempts']==1
    remote=x.m.queued_remote_job('local-primary',jid);assert remote
    x.m.dispatch_queued(jid);assert len(x.h.prompts)==1
    x.m.refresh_job('local-primary',remote['id'],'owner')
    assert x.db.reservations() and x.db.job(jid)['status']!='succeeded'
    receipt(x,jid);x.m.refresh_job('local-primary',remote['id'],'owner')
    assert x.db.job(jid)['status']=='succeeded' and not x.db.reservations()
    closure=x.m._closures().get(remote['id']);assert closure['acceptance']=='NOT_REVIEWED'
    assert not closure['dependency_satisfied'] and not x.m.queue_completion_valid(x.db.job(jid))
    nextid=enqueue(x,'next-request-00001');assert x.db.reserve_next()==nextid
    x.m.refresh_job('local-primary',remote['id'],'owner');assert {r['job_id'] for r in x.db.reservations()}=={nextid}
    assert len(x.h.prompts)==1


def test_restart_and_response_loss_never_replays_prompt(local):
    x=local;jid=enqueue(x);assert x.db.reserve_next()==jid;x.h.lose_response=True;x.m.dispatch_queued(jid)
    assert len(x.h.prompts)==1 and x.db.reservations()
    x.m.local_bridge=LocalAgentBridge(x.m,x.h);x.m.local_bridge.register()
    x.m.dispatch_queued(jid);assert len(x.h.prompts)==1
    remote=x.m.queued_remote_job('local-primary',jid);receipt(x,jid)
    x.m.refresh_job('local-primary',remote['id'],'owner')
    assert x.db.job(jid)['status']=='succeeded' and len(x.db.jobs())==1 and len(x.h.prompts)==1


def test_pause_and_revocation_block_new_dispatch_but_not_existing_result(local):
    x=local;jid=enqueue(x);assert x.db.reserve_next()==jid;x.m.dispatch_queued(jid)
    remote=x.m.queued_remote_job('local-primary',jid)
    x.db.set_paused(True,'owner');receipt(x,jid)
    cfg=replace(x.cfg.local_agent_bridge,dispatch_enabled=False,handoff_confirmed=False)
    x.m.cfg=replace(x.cfg,local_agent_bridge=cfg);x.m.local_bridge=LocalAgentBridge(x.m,x.h)
    x.m.refresh_job('local-primary',remote['id'],'owner')
    assert x.db.job(jid)['status']=='succeeded' and not x.db.reservations() and x.db.paused()
    x.db.set_paused(False,'owner');nextid=enqueue(x,'next-revoked-00001')
    assert x.db.reserve_next() is None and x.db.job(nextid)['attempts']==0


def test_foreign_machine_transport_is_not_routed_locally(local):
    x=local;other=dict(x.m.store.machine('local-primary'),id='other')
    with pytest.raises(RemoteMachineError):x.m._call(other,'aio','capabilities')
    assert not x.h.prompts


def test_replaced_or_lost_journal_blocks_without_new_owner(local):
    x=local;path=x.cfg.data_dir/'local-agent-bridge/journal.sqlite';before=x.db.one("select value from settings where key='local_agent_bridge.owner:local-primary'")[0]
    path.rename(path.with_suffix('.retained'))
    with pytest.raises(RemoteBridgeError,match='perdido'):LocalAgentBridge(x.m,x.h)
    assert not path.exists() and x.db.one("select value from settings where key='local_agent_bridge.owner:local-primary'")[0]==before


def test_http_auth_not_available_for_in_process_service(local):
    with pytest.raises(RemoteBridgeError):local.m.local_bridge.service.authenticate({},b'{}')


def test_config_requires_explicit_own_root_and_handoff(tmp_path):
    d=dict(machine_id='local-primary',project_id='aio',agent_id='codex',thread_id='native-thread',
           project_path=str(tmp_path),herdr_name='wOwn:p1',pane_id='wOwn:p1',terminal_id='terminal-own',workspace_id='wOwn')
    assert parse_config(d,tmp_path).dispatch_enabled is False
    with pytest.raises(ValueError):parse_config({**d,'project_path':'/other'},tmp_path)
    with pytest.raises(ValueError):parse_config({**d,'dispatch_enabled':True},tmp_path)
    with pytest.raises(ValueError):parse_config({**d,'secret':'no'},tmp_path)


def test_native_transport_error_is_scoped_and_never_reserves(local, monkeypatch):
    from orchestrator.herdr import HerdrUnavailable
    x=local;jid=enqueue(x)
    def unavailable(*a, **k):
        raise HerdrUnavailable('socket_not_found', 'private native detail')
    monkeypatch.setattr(x.h,'agent_get',unavailable)
    ready, reason=x.m.queue_ready(x.db.job(jid))
    assert not ready and 'private native detail' not in reason
    assert x.db.reserve_next() is None and not x.h.prompts


def test_other_project_or_authority_never_claims_or_changes_queue(local):
    x=local;m=x.m.store.machine('local-primary');before=len(x.db.jobs())
    with pytest.raises(RemoteMachineError):x.m._call(m,'other','capabilities')
    envelope=dict(schema='aiorchestrator-remote/1',authority_id='foreign',machine_id='local-primary',
                  project_id='aio',agent_id='',thread_id='',command_id='query-foreign-00001',
                  idempotency_key='query-foreign-00001',operation='capabilities',payload={})
    with pytest.raises(RemoteBridgeError):x.m.local_bridge.call(m,envelope)
    assert len(x.db.jobs())==before and not x.h.prompts


def test_local_machine_ui_has_no_ssh_or_shared_key_contract(local):
    from orchestrator.web import create_app
    from starlette.testclient import TestClient
    from test_workspace import HDR, InertDispatcher
    x=local;app=create_app(x.cfg,x.db,InertDispatcher(),x.h,b'q'*32,remotes=x.m)
    with TestClient(app,client=('127.0.0.1',1234)) as client:
        response=client.get('/machines/local-primary',headers=HDR)
        assert response.status_code==200
        assert 'Proceso local AIO' in response.text and 'sin red ni clave nueva' in response.text
        assert 'data-enrollment-command' not in response.text and 'data-ssh-command' not in response.text
        assert 'AIO_REMOTE_LOCAL_AIO' not in response.text
    assert not x.h.prompts and not x.db.jobs()


def test_config_local_root_is_checkout_even_with_external_data(tmp_path):
    from orchestrator.config import load
    root=tmp_path/'checkout';(root/'config').mkdir(parents=True)
    cfg=root/'config/instance.toml'
    cfg.write_text('[server]\nhost="127.0.0.1"\nport=47613\nallowed_hosts=["localhost"]\npublic_origin="https://host.tail123.ts.net:9443"\n'
                   '[auth]\nallowed_logins=["owner@example.invalid"]\n'
                   '[storage]\ndata_dir="'+str(tmp_path/'external-data')+'"\n'
                   '[local_agent_bridge]\nmachine_id="local-primary"\nproject_id="aio"\nagent_id="codex"\nthread_id="native-thread"\n'
                   'project_path="'+str(root)+'"\nherdr_name="wOwn:p1"\npane_id="wOwn:p1"\nterminal_id="terminal-own"\nworkspace_id="wOwn"\n')
    assert load(cfg).local_agent_bridge.project_path==str(root)


def test_git_authorized_work_uses_local_queue_and_exports_same_native_result(local,tmp_path):
    import subprocess
    from orchestrator.remote_git import RemoteGit, REQUEST_SCHEMA
    from orchestrator.bridge_manager import BridgeManager
    from test_remote_git import git
    x=local;work=tmp_path/'mail';work.mkdir();bare=tmp_path/'mail.git'
    subprocess.run(['git','init','--bare',str(bare)],check=True,capture_output=True)
    git(work,'init','-b','requests');git(work,'config','user.name','Fixture');git(work,'config','user.email','fixture@example.invalid')
    manifest={'schema':REQUEST_SCHEMA,'requests':[]};(work/'requests.json').write_text(json.dumps(manifest))
    git(work,'add','.');git(work,'commit','-m','baseline');git(work,'remote','add','origin',str(bare));git(work,'push','origin','requests')
    baseline=git(work,'rev-parse','HEAD');git(work,'push','origin',baseline+':refs/heads/results')
    channel=RemoteGit('aio',str(work),'origin',str(bare),'requests','requests.json','results','results',
                      'local-primary','codex','native-thread',baseline,'application_tests',
                      allowed_work_scopes=('correction',),authorization_revision=1)
    clock=[1000.];cfg=SimpleNamespace(projects={},bridges={},remote_git_channels={'aio':channel})
    manager=BridgeManager(x.db,cfg,clock=lambda:clock[0],remotes=x.m)
    try:
        row=manager.view()[0];manager.action('aio','enable',row['revision'],row['fingerprint']);manager.tick('aio')
        manifest['requests'].append({'request_id':'finite-authorized-one','kind':'authorized_work','work_scopes':['correction'],
                                    'title':'Finite fixture','instructions':'Inert authorized fixture','criteria':['Bound result']})
        (work/'requests.json').write_text(json.dumps(manifest));git(work,'add','.');git(work,'commit','-m','authorized request');git(work,'push','origin','requests')
        clock[0]+=60;manager.tick('aio');assert len(x.db.jobs())==1
        jid=x.db.reserve_next();assert jid;x.m.dispatch_queued(jid);assert len(x.h.prompts)==1
        remote=x.m.queued_remote_job('local-primary',jid);receipt(x,jid);x.m.refresh_job('local-primary',remote['id'],'owner')
        clock[0]+=60;manager.tick('aio');git(work,'fetch','origin','results')
        index=json.loads(git(work,'show','FETCH_HEAD:results/index.json'));entry=index['receipts']['finite-authorized-one']
        result=json.loads(git(work,'show','FETCH_HEAD:'+entry['path']))
        assert result['request_kind']=='authorized_work' and result['work_scopes']==['correction']
        assert result['job_id']==jid and result['dispatch_id']==remote['id']
        assert result['technical_status']=='succeeded' and result['acceptance']=='NOT_REVIEWED'
        assert result['execution']['turn_released'] and not x.db.reservations()
        clock[0]+=60;manager.tick('aio');assert len(x.db.jobs())==len(x.h.prompts)==1
    finally:
        manager.close()


def test_invalid_result_is_not_final_and_later_valid_result_is_read_without_resend(local):
    x=local;jid=enqueue(x);assert x.db.reserve_next()==jid;x.m.dispatch_queued(jid)
    remote=x.m.queued_remote_job('local-primary',jid);receipt(x,jid)
    path=Path(x.cfg.local_agent_bridge.project_path)/'.orq/results'/f'{jid}.json'
    raw=path.read_bytes();data=json.loads(raw);data['nonce']='wrong';path.write_text(json.dumps(data))
    x.m.refresh_job('local-primary',remote['id'],'owner')
    assert x.m.local_bridge.journal.lookup(remote['id'])['state']=='DELIVERED'
    assert x.db.job(jid)['status']!='succeeded' and x.db.reservations()
    path.write_bytes(raw);x.m.refresh_job('local-primary',remote['id'],'owner')
    archive=x.cfg.data_dir/'local-agent-bridge/native-results'/f'{jid}.json'
    assert archive.read_bytes()==raw and archive.stat().st_mode & 0o077==0
    assert x.db.job(jid)['status']=='succeeded' and len(x.h.prompts)==1


def test_archive_failure_preserves_turn_and_partial_file_for_reconciliation(local):
    x=local;jid=enqueue(x);assert x.db.reserve_next()==jid;x.m.dispatch_queued(jid)
    remote=x.m.queued_remote_job('local-primary',jid);receipt(x,jid)
    directory=x.cfg.data_dir/'local-agent-bridge/native-results';directory.mkdir(mode=0o700)
    path=directory/f'{jid}.json';path.write_text('retained partial evidence');path.chmod(0o600)
    x.m.refresh_job('local-primary',remote['id'],'owner')
    assert x.db.job(jid)['status']!='succeeded' and x.db.reservations()
    assert path.read_text()=='retained partial evidence' and len(x.h.prompts)==1
