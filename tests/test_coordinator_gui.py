"""GUI → real queue/journal/native adapter → inert RPC → retained GUI result.

This is source integration, not a socket or installed Linux/Windows observation.
"""
from copy import deepcopy
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from starlette.testclient import TestClient

from orchestrator import coordinator_view
from orchestrator.local_agent_bridge import LocalAgentConfig, LocalAgentBridge
from orchestrator.remote_machines import RemoteMachineManager
from orchestrator.remote_web import capability_targets
from orchestrator.web import create_app
from test_orchestrator import env  # noqa: F401
from test_local_agent_bridge import Native
from test_native_executor_independent import FakeRPC, native_turn
from test_gui_presentation import Markup
from test_remote_web import fields
from test_workspace import HDR, InertDispatcher


class HiddenFields(HTMLParser):
    def __init__(self, html, action):
        super().__init__(); self.action=action; self.current=False; self.values={}; self.feed(html)
    def handle_starttag(self, tag, pairs):
        attrs=dict(pairs)
        if tag=='form': self.current=attrs.get('action')==self.action
        if tag=='input' and self.current and attrs.get('type')=='hidden':
            key=attrs['name']; value=attrs.get('value','')
            if key in ('dependencies','weekdays'): self.values.setdefault(key,[]).append(value)
            else:self.values[key]=value
    def handle_endtag(self, tag):
        if tag=='form':self.current=False


@pytest.fixture
def external(env):
    config=LocalAgentConfig('local-primary','aio','codex','native-thread',str(env.proj),
        'wOwn:p1','wOwn:p1','terminal-own','wOwn',True,True,True,native_endpoint='ws://127.0.0.1:49522')
    cfg=replace(env.cfg,local_agent_bridge=config)
    def forbidden(*args):raise AssertionError('No transport/socket/secret access is permitted in this fixture')
    manager=RemoteMachineManager(cfg,transport=SimpleNamespace(call=forbidden),secret_provider=forbidden)
    dispatch=InertDispatcher();manager.bind_queue(env.db,dispatch.wake)
    native=Native(env.proj);rpc=FakeRPC()
    runtime=LocalAgentBridge(manager,native);runtime.adapter.native.rpc_factory=lambda endpoint:rpc
    manager.local_bridge=runtime;runtime.register()
    machine=manager.get_machine('local-primary')
    machine=manager.verify(machine['id'],machine['revision'],'qa','verify-native-gui-00001')
    manager.action(machine['id'],'activate',machine['revision'],'activate-native-gui-001','qa')
    client=TestClient(create_app(cfg,env.db,dispatch,env.herdr,b'q'*32,remotes=manager),client=('127.0.0.1',5000))
    return SimpleNamespace(c=client,m=manager,d=dispatch,h=native,rpc=rpc,runtime=runtime,cfg=cfg,db=env.db)


def draft(x):
    page=x.c.get('/machines/local-primary/jobs?target=aio%7Ccodex%7Cnative-thread',headers=HDR)
    assert page.status_code==200
    return {**fields(page,'/jobs/preview'),'target':'aio|codex|native-thread','title':' Exact <title> ',
        'instructions':' First <text> & accents á\nSecond line ', 'criteria':' First criterion \n Second criterion ',
        'delivery':'now','kind':'once','tz':'Europe/Madrid','grace_min':'15'}


def test_external_selector_preview_back_confirm_and_native_return_use_same_job(external):
    x=external
    home=x.c.get('/jobs/new',headers=HDR)
    assert 'Coordinador externo · Codex nativo' in home.text and 'Local al coordinador' in home.text
    assert 'aio%7Ccodex%7Cnative-thread#remote-job-form' in home.text
    assert x.cfg.local_agent_bridge.native_endpoint not in home.text
    data=draft(x);before=list(x.db.conn().iterdump());starts=len(x.rpc.starts);wakes=x.d.wakes
    preview=x.c.post('/machines/local-primary/jobs/preview',data=data,headers=HDR)
    assert preview.status_code==200 and '&lt;text&gt; &amp; accents á' in preview.text
    saved=HiddenFields(preview.text,'/machines/local-primary/jobs').values
    assert saved['preview_revision'] == str(x.m.get_machine('local-primary')['revision'])
    for key in ('request_key','target','title','instructions','criteria'):assert saved[key]==data[key]
    back=x.c.post('/machines/local-primary/jobs/form',data=saved,headers=HDR)
    assert back.status_code==200 and 'Exact &lt;title&gt;' in back.text and 'native-thread' in back.text
    section=next(d for d in Markup(back.text).details if d.get('id')=='remote-create')
    assert 'open' in section and 'data-remember-open' not in section
    assert list(x.db.conn().iterdump())==before and len(x.rpc.starts)==starts and x.d.wakes==wakes
    assert not x.h.prompts
    confirmed={**saved,'confirm_send':'yes'}
    for _ in range(2):
        result=x.c.post('/machines/local-primary/jobs',data=confirmed,headers=HDR,follow_redirects=False)
        assert result.status_code==303
    assert len(x.db.jobs())==1 and not x.rpc.starts and not x.h.prompts
    jid=x.db.jobs()[0]['id'];assert x.db.reserve_next()==jid
    x.m.dispatch_queued(jid);x.m.dispatch_queued(jid)
    assert len(x.rpc.starts)==1 and not x.h.prompts
    assert x.rpc.starts[0][0]=='native-thread'
    for marker in ('[ORQ','.orq','nonce','AIOrchestrator'):assert marker not in x.rpc.starts[0][2]
    assert not (Path(x.cfg.local_agent_bridge.project_path)/'.orq').exists()
    x.rpc.turn_value=native_turn()
    remote=x.m.queued_remote_job('local-primary',jid)
    page=x.c.get('/machines/local-primary/jobs',headers=HDR)
    refresh='/machines/local-primary/jobs/'+remote['id']+'/refresh'
    response=x.c.post(refresh,data=fields(page,'/refresh'),headers=HDR)
    assert response.status_code==200
    retained=x.m.list_jobs('local-primary')[0]
    assert retained['status']=='succeeded' and retained['primary_job_id']==jid
    assert retained['closure']['acceptance']=='NOT_REVIEWED' and not retained['closure']['dependency_satisfied']
    assert '/answer-clarification' not in response.text and '/correct-result' not in response.text
    assert len(x.rpc.starts)==1 and len(x.db.jobs())==1 and not x.h.prompts
    assert x.runtime.adapter.native._row(remote['id'])['turn_id']=='turn-original'


def test_external_schedule_preview_preserves_multivalue_draft_and_stays_inert(external):
    x=external;data={**draft(x),'delivery':'schedule','kind':'daily','times':'09:00, 17:30',
        'start':'2028-01-01T08:00','weekdays':['0','2'],'activate':'yes'}
    before=list(x.db.conn().iterdump());wakes=x.d.wakes
    for delivery in ('now', 'schedule'):
        response=x.c.post('/machines/local-primary/jobs/preview',data={**data,'delivery':delivery},headers=HDR)
        assert response.status_code==200
        if delivery == 'schedule': assert 'Europe/Madrid' in response.text
        saved=HiddenFields(response.text,'/machines/local-primary/jobs').values
        assert saved['weekdays']==['0','2'] and saved['activate']=='yes'
        assert saved['start']==data['start'] and saved['times']==data['times']
        back=x.c.post('/machines/local-primary/jobs/form',data=saved,headers=HDR)
        assert back.status_code==200 and 'value="0" checked' in back.text and 'value="2" checked' in back.text
        section=next(d for d in Markup(back.text).details if d.get('id')=='remote-create')
        assert 'open' in section and 'data-remember-open' not in section
        assert 'value="2028-01-01T08:00"' in back.text and 'value="09:00, 17:30"' in back.text
        assert list(x.db.conn().iterdump())==before and not x.m.list_schedules('local-primary')
        assert not x.rpc.starts and x.d.wakes==wakes


@pytest.mark.parametrize('change',[{'target':'aio|codex|foreign-thread'},{'title':''},{'criteria':''},{'dependencies':['missing']}])
def test_external_preview_reuses_final_validation_without_effects(external,change):
    x=external;data={**draft(x),**change};before=list(x.db.conn().iterdump())
    response=x.c.post('/machines/local-primary/jobs/preview',data=data,headers=HDR)
    assert response.status_code==400 and list(x.db.conn().iterdump())==before and not x.rpc.starts


def test_final_revalidates_current_machine_authority_after_preview(external):
    x=external;response=x.c.post('/machines/local-primary/jobs/preview',data=draft(x),headers=HDR)
    saved=HiddenFields(response.text,'/machines/local-primary/jobs').values
    machine=x.m.get_machine('local-primary');x.m.action(machine['id'],'pause',machine['revision'],'pause-external-000001','qa')
    result=x.c.post('/machines/local-primary/jobs',data={**saved,'confirm_send':'yes'},headers=HDR)
    assert result.status_code==409 and 'cambió desde la vista previa' in result.text and not x.db.jobs() and not x.rpc.starts


@pytest.mark.parametrize('route',['preview','form'])
def test_new_external_routes_keep_csrf_and_origin_guards(external,route):
    x=external;data=draft(x);path='/machines/local-primary/jobs/'+route
    assert x.c.post(path,data={**data,'csrf':'bad'},headers=HDR).status_code==403
    assert x.c.post(path,data=data,headers={**HDR,'origin':'https://other.invalid'}).status_code==403
    assert not x.db.jobs() and not x.rpc.starts


def test_coordinator_projection_groups_actual_mailboxes_and_filters_without_probing(external):
    x=external
    common=dict(branch='coordination/aio-requests',control_path='coordination/aio/requests.json',
        results_branch='coordination/aio-results',results_dir='coordination/aio/results',machine_id='local-primary',
        agent_id='codex',thread_id='native-thread',enabled=True)
    channels={'aio':SimpleNamespace(**common,remote_url='git@github.com:example-org/sample-project.git'),
              'design':SimpleNamespace(**{**common,'branch':'coordination/design-requests'},remote_url='https://github.com/example-org/sample-project')}
    machines=x.m.list_machines();before=deepcopy(machines);calls=len(x.rpc.identities)
    retained=x.db.rows("SELECT 'aio' AS project_id, 0 AS enabled, 'PAUSED' AS status")
    out=coordinator_view.snapshot(x.cfg,machines,channels,retained)
    assert out['mailbox_groups']==[{'repository':'github.com/example-org/sample-project','projects':['aio','design']}]
    assert out['mailboxes'][0]['enabled'] is False and out['external_count']==1
    assert not coordinator_view.snapshot(x.cfg,machines,channels,filters={'project':'other'})['destinations']
    assert machines==before and len(x.rpc.identities)==calls
    assert x.cfg.local_agent_bridge.native_endpoint not in str(out)
    duplicate=deepcopy(machines[0]);row=duplicate['capabilities']['aio']['projects'][0]['agents'][0]
    duplicate['capabilities']['aio']['projects'][0]['agents'].append(deepcopy(row))
    assert capability_targets(duplicate,x.cfg)==[]


@pytest.mark.parametrize('value',['https://user:secret@github.com/private/repo','https://github.com/private/repo?token=secret','/private/mirror','https://[broken/private/repo'])
def test_mailbox_projection_never_echoes_credentials_or_local_paths(value):
    assert coordinator_view.repository_identity(value) is None


def load_helper():
    import importlib.util
    spec=importlib.util.spec_from_file_location('coordinator_e2e_client',Path(__file__).parents[1]/'scripts/e2e_client.py')
    helper=importlib.util.module_from_spec(spec);spec.loader.exec_module(helper)
    return helper


def test_script_uses_same_external_preview_and_final_queue(external,monkeypatch):
    x=external;helper=load_helper();calls=[]
    def get(path):
        calls.append(('GET',path));r=x.c.get(path,headers=HDR);return r.status_code,r.text
    def post(path,data):
        calls.append(('POST',path));r=x.c.post(path,data=data,headers=HDR,follow_redirects=False)
        return r.status_code,r.headers.get('location'),r.text
    monkeypatch.setattr(helper,'get',get);monkeypatch.setattr(helper,'post',post)
    args=('aio','codex','Script <title>','Exact & instructions',['One','Two'])
    preview,data,_=helper.preview_job(*args,machine='local-primary',thread='native-thread')
    assert preview['code']==200 and not x.db.jobs() and not x.rpc.starts
    first=helper.submit(*args,key=preview['key'],machine='local-primary',thread='native-thread')
    second=helper.submit(*args,key=preview['key'],machine='local-primary',thread='native-thread')
    assert first['code']==second['code']==303 and len(x.db.jobs())==1
    assert [path for method,path in calls if method=='POST']==[
        '/machines/local-primary/jobs/preview','/machines/local-primary/jobs/preview','/machines/local-primary/jobs',
        '/machines/local-primary/jobs/preview','/machines/local-primary/jobs']
    assert not x.rpc.starts and not x.h.prompts
    with pytest.raises(ValueError,match='hilo exacto'):helper.preview_job(*args,machine='local-primary')


def test_script_reads_effective_configuration_and_never_creates_a_database(tmp_path):
    import sqlite3
    helper=load_helper();config=tmp_path/'config/local.toml';config.parent.mkdir()
    source=(Path(__file__).parents[1]/'config/local.example.toml').read_text()
    source=source.replace('CHANGE_ME','fixture').replace('data_dir = "var"','data_dir = "../external-state"')
    config.write_text(source);helper.configure(config)
    assert helper.BASE=='https://fixture.tailnet.ts.net:9443'
    assert Path(helper.DB).resolve()==(tmp_path.parent/'external-state/app.sqlite').resolve()
    with pytest.raises(sqlite3.OperationalError):helper.database()
    assert not Path(helper.DB).exists()
