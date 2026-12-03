"""Distinct local owners, one existing queue; synthetic identity and no network."""
from dataclasses import asdict, replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.local_agent_bridge import (LocalAgentBridge, initialize_local_bridges,
                                            parse_project_configs)
from orchestrator.remote_bridge import RemoteBridgeError
from orchestrator.remote_machines import RemoteMachineError
from test_local_agent_bridge import local, enqueue
from test_orchestrator import env


class Owners:
    def __init__(self, configs):
        self.configs = {c.herdr_name: c for c in configs}
        self.phases = {}; self.threads = {}; self.prompts = []
    def agent_get(self, name, **kwargs):
        c = self.configs[name]
        return dict(cwd=c.project_path, pane_id=c.pane_id, terminal_id=c.terminal_id,
                    workspace_id=c.workspace_id, agent_status=self.phases.get(name, 'idle'))
    def conversation_of(self, pane, info):
        c = next(c for c in self.configs.values() if c.pane_id == pane)
        return {'id':self.threads.get(pane, c.thread_id)}
    def agent_prompt(self, name, text):
        self.prompts.append((name, text))
    def agent_read_visible(self, name):
        return 'Observed ' + name


@pytest.fixture
def multi(local, tmp_path):
    x = local
    path = tmp_path/'design'; path.mkdir()
    owner = x.cfg.local_agent_bridge
    design = replace(owner, machine_id='local-secondary', project_id='design', thread_id='design-thread',
                     project_path=str(path), herdr_name='wDesign:p1', pane_id='wDesign:p1',
                     terminal_id='design-terminal', workspace_id='wDesign')
    x.cfg = replace(x.cfg, local_project_bridges=(design,))
    x.m.cfg = x.cfg
    x.h = Owners((owner, design))
    x.design = design
    x.old_owner = x.db.one("SELECT value FROM settings WHERE key='local_agent_bridge.owner:local-primary'")[0]
    x.old_journal = x.m.local_bridge.journal.journal_id
    initialize_local_bridges(x.m, x.h)
    machine = x.m.get_machine(design.machine_id)
    machine = x.m.verify(machine['id'], machine['revision'], 'owner', 'verify-design-00001')
    x.m.action(machine['id'], 'activate', machine['revision'], 'activate-design-0001', 'owner')
    return x


def design_enqueue(x, key='design-request-0001'):
    c = x.design
    return x.m.enqueue(c.machine_id, dict(project_id=c.project_id, agent_id=c.agent_id,
        thread_id=c.thread_id, title='Design fixture', instructions='No external effect',
        criteria=['Owner result']), key, 'owner',
        source_channel={'channel':'design', 'fingerprint':'d'*64, 'request_id':key})['primary_job_id']


def write_receipt(x, jid):
    job = x.db.job(jid)
    c = x.design if job['project_id']=='design' else x.cfg.local_agent_bridge
    path = Path(c.project_path)/'.orq/results'/f'{jid}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps({'job_id':jid, 'nonce':job['nonce'], 'status':'completed', 'summary':'Result',
                      'criteria':[{'id':1, 'met':True, 'evidence':'Retained owner evidence'}]}).encode()
    path.write_bytes(raw)
    return raw


def test_distinct_state_keeps_existing_aio_owner_and_has_no_network_setup(multi):
    x=multi
    assert x.m.local_bridge.journal.journal_id==x.old_journal
    assert x.db.one("SELECT value FROM settings WHERE key='local_agent_bridge.owner:local-primary'")[0]==x.old_owner
    assert x.m.local_runtime('local-primary') is x.m.local_bridge
    assert x.m.local_runtime('local-secondary') is x.m.local_bridges['local-secondary']
    assert x.m.local_runtime('unknown') is None
    assert x.m.local_runtime('local-secondary').state_dir==x.cfg.data_dir/'local-project-bridges/local-secondary'
    assert x.m.local_runtime('local-secondary').journal.path!=x.m.local_bridge.journal.path
    for mid in ('local-primary', 'local-secondary'):
        machine=x.m.get_machine(mid)
        assert machine['transport']=='local' and machine['status']=='ready'
        assert not machine['enrollment']['key_environment'] and not machine['enrollment']['ssh_command']
    assert not x.h.prompts and not x.db.jobs()


def test_each_queued_job_checks_its_own_identity_not_aio(multi):
    x=multi; jid=design_enqueue(x)
    x.h.phases[x.design.herdr_name]='working'
    assert x.db.reserve_next() is None and not x.db.reservations()
    x.h.phases[x.design.herdr_name]='idle'
    x.h.threads[x.design.pane_id]='wrong-thread'
    assert x.db.reserve_next() is None and not x.h.prompts
    x.h.threads[x.design.pane_id]=x.design.thread_id
    x.h.phases[x.cfg.local_agent_bridge.herdr_name]='working'
    assert x.db.reserve_next()==jid
    x.m.dispatch_queued(jid)
    assert [name for name,_ in x.h.prompts]==[x.design.herdr_name]


def test_same_queue_separate_receipts_restart_and_exactly_one_delivery(multi):
    x=multi; aio=enqueue(x); design=design_enqueue(x)
    assert {x.db.reserve_next(), x.db.reserve_next()}=={aio,design}
    for jid in (aio,design): x.m.dispatch_queued(jid)
    assert len(x.db.jobs())==len(x.h.prompts)==2
    pending={r['job_id'] for r in x.db.reservations()}
    assert pending=={aio,design}
    raw=write_receipt(x,design)
    remote=x.m.queued_remote_job('local-secondary',design)
    x.m.refresh_job('local-secondary',remote['id'],'owner')
    assert x.db.job(design)['status']=='succeeded'
    assert {r['job_id'] for r in x.db.reservations()}=={aio}
    archived=x.m.local_runtime('local-secondary').state_dir/'native-results'/f'{design}.json'
    assert archived.read_bytes()==raw
    assert not (x.m.local_bridge.state_dir/'native-results'/f'{design}.json').exists()
    initialize_local_bridges(x.m,x.h)
    x.m.dispatch_queued(aio)
    x.m.refresh_job('local-secondary',remote['id'],'owner')
    assert len(x.db.jobs())==len(x.h.prompts)==2
    closure=x.m._closures().get(remote['id'])
    assert closure['acceptance']=='NOT_REVIEWED' and not closure['dependency_satisfied']


def test_wrong_machine_cannot_route_to_other_local_owner(multi):
    x=multi
    machine=x.m.store.machine('local-secondary')
    with pytest.raises(RemoteMachineError): x.m._call(machine,'aio','capabilities')
    x.m.local_bridges.clear()
    with pytest.raises(RemoteMachineError,match='configurado'): x.m._call(machine,'design','capabilities')
    assert not x.h.prompts


def test_missing_additional_journal_is_isolated_and_not_recreated(multi):
    x=multi; runtime=x.m.local_runtime('local-secondary'); path=runtime.journal.path
    path.rename(path.with_suffix('.retained'))
    initialize_local_bridges(x.m,x.h)
    assert x.m.local_runtime('local-secondary') is None and not path.exists()
    assert x.m.local_bridge.journal.journal_id==x.old_journal
    assert x.m.local_bridge.ready()==(True,'')
    assert not x.h.prompts


def test_disabled_configuration_does_not_register_or_create_journal(local,tmp_path):
    x=local;path=tmp_path/'other';path.mkdir()
    c=replace(x.cfg.local_agent_bridge,machine_id='disabled',project_id='other',thread_id='other-thread',
        project_path=str(path),herdr_name='other',pane_id='other',terminal_id='other',enabled=False)
    x.m.cfg=replace(x.cfg,local_project_bridges=(c,))
    initialize_local_bridges(x.m,x.h)
    assert x.m.local_runtime('disabled') is None
    assert not (x.cfg.data_dir/'local-project-bridges').exists()
    assert len(x.m.list_machines())==1


@pytest.mark.parametrize('key',['machine_id','project_id','project_path','herdr_name','pane_id','terminal_id','thread_id'])
def test_configuration_rejects_physical_and_logical_aliases(multi,key):
    x=multi;owner=x.cfg.local_agent_bridge
    changed={**asdict(x.design),key:getattr(owner,key)}
    with pytest.raises(ValueError):parse_project_configs([changed],Path(owner.project_path),owner)


def test_configuration_defaults_and_rejects_links_unbound_paths_and_fields(multi,tmp_path):
    x=multi;owner=x.cfg.local_agent_bridge
    d=asdict(x.design)
    for key in ('enabled','dispatch_enabled','handoff_confirmed'):d.pop(key)
    parsed=parse_project_configs([d],Path(owner.project_path),owner)
    assert not parsed[0].enabled and not parsed[0].dispatch_enabled
    link=tmp_path/'alias';link.symlink_to(x.design.project_path,target_is_directory=True)
    for change in ({'project_path':str(link)},{'project_path':str(tmp_path/'absent')},
                   {'project_path':'relative'},{'secret':'not allowed'},{'dispatch_enabled':True}):
        with pytest.raises(ValueError):parse_project_configs([{**d,**change}],Path(owner.project_path),owner)


def test_design_machine_gui_uses_existing_form_without_owner_replacement(multi):
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from test_workspace import HDR, InertDispatcher
    from test_remote_web import fields
    x=multi;app=create_app(x.cfg,x.db,InertDispatcher(),x.h,b'q'*32,remotes=x.m)
    with TestClient(app,client=('127.0.0.1',1234)) as client:
        page=client.get('/machines/local-secondary/jobs',headers=HDR)
        assert page.status_code==200 and 'design-thread' in page.text
        assert 'native-thread' not in page.text
        data=fields(page,'/jobs')
        # Existing endpoint validates capability identity and enqueues only once.
        data.update(target='design|codex|design-thread',confirm_send='yes',delivery='now',
                    title='GUI design fixture',instructions='Inert',criteria='Owner result')
        first=client.post('/machines/local-secondary/jobs',data=data,headers=HDR,follow_redirects=False)
        assert first.status_code==303, first.text
        again=client.post('/machines/local-secondary/jobs',data=data,headers=HDR,follow_redirects=False)
        assert again.status_code==303
    assert len(x.db.jobs())==1 and x.db.jobs()[0]['project_id']=='design' and not x.h.prompts


def test_pause_and_revoke_design_preserve_aio_and_read_existing_receipt(multi):
    x=multi; design=design_enqueue(x);assert x.db.reserve_next()==design
    x.m.dispatch_queued(design);remote=x.m.queued_remote_job('local-secondary',design)
    x.db.set_paused(True,'owner');write_receipt(x,design)
    x.cfg=replace(x.cfg,local_project_bridges=(replace(x.design,dispatch_enabled=False,handoff_confirmed=False),))
    x.m.cfg=x.cfg;initialize_local_bridges(x.m,x.h)
    x.m.refresh_job('local-secondary',remote['id'],'owner')
    assert x.db.job(design)['status']=='succeeded' and x.db.paused()
    x.db.set_paused(False,'owner')
    next_design=design_enqueue(x,'next-design-request')
    assert x.db.reserve_next() is None and x.db.job(next_design)['attempts']==0
    aio=enqueue(x);assert x.db.reserve_next()==aio
    assert len(x.h.prompts)==1


def test_config_loader_reads_explicit_additional_local_owner(tmp_path):
    from orchestrator.config import load
    root=tmp_path/'aio';(root/'config').mkdir(parents=True)
    design=tmp_path/'design';design.mkdir()
    cfg=root/'config/instance.toml'
    cfg.write_text('[server]\nhost="127.0.0.1"\nport=47613\nallowed_hosts=["localhost"]\n'
        'public_origin="https://host.tail123.ts.net:9443"\n[auth]\nallowed_logins=["owner@example.invalid"]\n'
        '[[local_project_bridges]]\nmachine_id="local-secondary"\nproject_id="design"\nagent_id="codex"\n'
        'thread_id="verified-thread"\nproject_path="'+str(design)+'"\nherdr_name="wDesign:p1"\n'
        'pane_id="wDesign:p1"\nterminal_id="design-terminal"\nworkspace_id="wDesign"\n')
    loaded=load(cfg)
    assert loaded.local_agent_bridge is None
    assert len(loaded.local_project_bridges)==1 and not loaded.local_project_bridges[0].enabled
    assert loaded.local_project_bridges[0].project_path==str(design)


def test_design_git_roundtrip_uses_same_queue_without_aio_job(multi,tmp_path):
    import subprocess
    from orchestrator.remote_git import RemoteGit, REQUEST_SCHEMA
    from orchestrator.bridge_manager import BridgeManager
    from test_remote_git import git
    x=multi;work=tmp_path/'mail';work.mkdir();bare=tmp_path/'mail.git'
    subprocess.run(['git','init','--bare',str(bare)],check=True,capture_output=True)
    git(work,'init','-b','requests');git(work,'config','user.name','Fixture');git(work,'config','user.email','fixture@example.invalid')
    manifest={'schema':REQUEST_SCHEMA,'requests':[]};(work/'requests.json').write_text(json.dumps(manifest))
    git(work,'add','.');git(work,'commit','-m','baseline');git(work,'remote','add','origin',str(bare));git(work,'push','origin','requests')
    baseline=git(work,'rev-parse','HEAD');git(work,'push','origin',baseline+':refs/heads/results')
    channel=RemoteGit('design',str(work),'origin',str(bare),'requests','requests.json','results','results',
                      'local-secondary','codex','design-thread',baseline,'application_tests',
                      allowed_work_scopes=('implementation',),authorization_revision=1)
    clock=[1000.];cfg=SimpleNamespace(projects={},bridges={},remote_git_channels={'design':channel})
    manager=BridgeManager(x.db,cfg,clock=lambda:clock[0],remotes=x.m)
    try:
        row=manager.view()[0];manager.action('design','enable',row['revision'],row['fingerprint']);manager.tick('design')
        manifest['requests'].append({'request_id':'design-finite-one','kind':'authorized_work','work_scopes':['implementation'],
            'title':'Finite fixture','instructions':'Inert authorized fixture','criteria':['Bound result']})
        (work/'requests.json').write_text(json.dumps(manifest));git(work,'add','.');git(work,'commit','-m','authorized request');git(work,'push','origin','requests')
        clock[0]+=60;manager.tick('design');assert len(x.db.jobs())==1
        jid=x.db.reserve_next();assert jid;x.m.dispatch_queued(jid)
        assert [name for name,_ in x.h.prompts]==[x.design.herdr_name]
        remote=x.m.queued_remote_job('local-secondary',jid);write_receipt(x,jid);x.m.refresh_job('local-secondary',remote['id'],'owner')
        clock[0]+=60;manager.tick('design');git(work,'fetch','origin','results')
        index=json.loads(git(work,'show','FETCH_HEAD:results/index.json'));entry=index['receipts']['design-finite-one']
        result=json.loads(git(work,'show','FETCH_HEAD:'+entry['path']))
        assert result['job_id']==jid and result['dispatch_id']==remote['id'] and result['technical_status']=='succeeded'
        assert result['acceptance']=='NOT_REVIEWED' and result['execution']['turn_released']
        assert not x.db.reservations() and x.db.jobs()[0]['project_id']=='design'
        clock[0]+=60;manager.tick('design');assert len(x.db.jobs())==len(x.h.prompts)==1
    finally:manager.close()
