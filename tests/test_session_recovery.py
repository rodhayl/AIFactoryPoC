"""Real SQLite/HTTP; inert native and Herdr boundaries, no model or real session."""
from dataclasses import replace
import json
import threading
import time
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from orchestrator.herdr import HerdrTimeout
from orchestrator.local_agent_bridge import LocalAgentConfig, LocalAgentBridge
from orchestrator.native_executor import NativeTransportError
from orchestrator.remote_machines import RemoteMachineManager
from orchestrator.web import create_app
from test_orchestrator import env
from test_workspace import HDR, InertDispatcher
from test_remote_web import fields
from test_local_agent_bridge import enqueue


class Native:
    status = 'idle'
    failure = False
    calls = 0
    def identity(self, endpoint, thread, cwd):
        self.calls += 1
        assert thread == 'native-thread'
        if self.failure:
            raise NativeTransportError(access=True)
        return {'agent_status': self.status}


class Herdr:
    def __init__(self, path):
        self.path = str(path);self.open = True;self.pane_exists = True;self.starts = [];self.created = []
        self.physical = dict(pane_id='wOwn:p1', terminal_id='terminal-own', workspace_id='wOwn')
        self.wrong_thread = False;self.lost_start = False;self.lost_create = False;self.delay = 0
    def info(self):
        return {**self.physical, 'cwd':self.path, 'agent':'codex' if self.open else None,
                'agent_status':'idle' if self.open else None,
                'agent_session':{'source':'herdr:codex','kind':'id','value':'other' if self.wrong_thread else 'native-thread'}}
    def agent_get(self, pane, **kwargs):
        return self.info() if self.open and pane == self.physical['pane_id'] else None
    def pane_get(self, pane):
        return self.info() if self.pane_exists and pane == self.physical['pane_id'] else None
    def workspace_list(self):return self.created
    def pane_list(self, workspace):return [self.info()]
    def workspace_create(self, cwd, label, env):
        assert cwd==self.path and env=={}
        self.created.append({'label':label,'workspace_id':'wRecovered'})
        if self.lost_create:raise HerdrTimeout('timeout','secret must never appear')
        self.physical=dict(pane_id='wRecovered:p1',terminal_id='terminal-new',workspace_id='wRecovered');self.pane_exists=True
        return {'root_pane':self.physical,'workspace':{'workspace_id':'wRecovered'}}
    def agent_start(self, name, kind, pane, args, timeout):
        assert kind=='codex' and pane==self.physical['pane_id']
        assert args==('resume','native-thread','--remote','ws://127.0.0.1:19999','--cd',self.path)
        self.starts.append(args);time.sleep(self.delay)
        if self.lost_start:raise HerdrTimeout('timeout','private endpoint and token should not leak')
        self.open=True
        return {'agent':self.info()}
    def conversation_of(self,*args):pytest.fail('Recovery must never inspect /proc or session files')
    def agent_prompt(self,*args):pytest.fail('Recovery must not send a message')


@pytest.fixture
def recovery(env):
    setting=LocalAgentConfig('local-primary','aio','codex','native-thread',str(env.proj),
                            'wOwn:p1','wOwn:p1','terminal-own','wOwn',True,True,True,
                            native_endpoint='ws://127.0.0.1:19999')
    cfg=replace(env.cfg,local_agent_bridge=setting);m=RemoteMachineManager(cfg);m.bind_queue(env.db)
    h=Herdr(env.proj);runtime=LocalAgentBridge(m,h);m.local_bridge=runtime;runtime.register();n=Native();runtime.adapter.native=n
    machine=m.get_machine('local-primary');machine=m.verify(machine['id'],machine['revision'],'owner','verify-session-0001')
    m.action(machine['id'],'activate',machine['revision'],'activate-session-01','owner')
    m.git_channel_guard=lambda target:(True,'');m.git_execution_test=lambda *a:'git_authorized_work'
    return SimpleNamespace(m=m,h=h,n=n,db=env.db,cfg=cfg,r=runtime,s=runtime.session_recovery)


def snapshot(x):
    result = {t:[tuple(r) for r in x.db.rows('SELECT * FROM '+t)] for t in
              ['jobs','intents','reservations','decisions']}
    with x.r.journal.connection() as c:
        result['commands'] = [tuple(r) for r in c.execute('select * from commands')]
    with x.m.store.connect() as c:
        result['remote_jobs'] = [tuple(r) for r in c.execute('select * from remote_jobs')]
    return result


def test_native_execution_available_without_any_herdr_window(recovery):
    x=recovery;x.h.open=False;x.h.pane_exists=False
    assert x.r.ready()==(True,'')
    assert not x.h.starts and not x.h.created


def test_open_session_no_start_no_message_and_readonly_view(recovery):
    x=recovery;before=snapshot(x);calls=x.n.calls
    assert x.s.view()['code']=='not_checked' and x.n.calls==calls
    assert x.s.recover('recover-session-001')['code']=='available'
    assert not x.h.starts and snapshot(x)==before


@pytest.mark.parametrize('pane_exists',[True,False])
def test_resume_exact_thread_and_double_request_never_starts_twice(recovery,pane_exists):
    x=recovery;x.h.open=False;x.h.pane_exists=pane_exists;before=snapshot(x)
    assert x.s.recover('recover-session-001')['code']=='available'
    assert x.s.recover('recover-session-001')['code']=='available'
    assert x.s.recover('recover-session-002')['code']=='available'
    assert len(x.h.starts)==1 and len(x.h.created)==(0 if pane_exists else 1)
    assert snapshot(x)==before


def test_concurrent_posts_serialized_to_one_start(recovery):
    x=recovery;x.h.open=False;x.h.delay=.05;out=[]
    threads=[threading.Thread(target=lambda:out.append(x.s.recover('recover-session-001'))) for _ in range(2)]
    for t in threads:t.start()
    for t in threads:t.join()
    assert len(out)==2 and all(v['code']=='available' for v in out) and len(x.h.starts)==1


@pytest.mark.parametrize('phase',['start','create'])
def test_lost_ack_survives_restart_without_relaunch_or_state_mutation(recovery,phase):
    x=recovery;x.h.open=False;x.h.pane_exists=phase!='create';x.h.lost_start=phase=='start';x.h.lost_create=phase=='create'
    before=snapshot(x);assert x.s.recover('recover-session-001')['code']=='uncertain'
    replacement=LocalAgentBridge(x.m,x.h);replacement.adapter.native=x.n
    assert replacement.session_recovery.recover('recover-session-002')['code']=='uncertain'
    assert len(x.h.starts)==(1 if phase=='start' else 0) and len(x.h.created)==(1 if phase=='create' else 0)
    assert snapshot(x)==before
    assert 'secret' not in json.dumps(x.s.view()) and 'token' not in json.dumps(x.s.view())


def test_native_unavailable_no_workspace_or_start_and_safe_message(recovery):
    x=recovery;x.n.failure=True;x.h.open=False
    assert x.s.recover('recover-session-001')['code']=='native_unavailable'
    assert not x.h.starts and not x.h.created
    assert '19999' not in json.dumps(x.s.view())


@pytest.mark.parametrize('mismatch',['thread','cwd','terminal'])
def test_foreign_occupant_never_touched(recovery,mismatch):
    x=recovery
    if mismatch=='thread':x.h.wrong_thread=True
    elif mismatch=='cwd':x.h.path='/other-project'
    else:x.h.physical['terminal_id']='other-terminal'
    assert x.s.recover('recover-session-001')['code']=='identity'
    assert not x.h.starts and not x.h.created


def test_working_turn_not_interrupted(recovery):
    x=recovery;x.h.open=False;x.n.status='working';before=snapshot(x)
    assert x.s.recover('recover-session-001')['code']=='working'
    assert not x.h.starts and snapshot(x)==before


def test_queue_uses_existing_preparation_hook_once_only_if_opted_in(recovery):
    x=recovery;x.s.recover('recover-session-001',auto_open=True);jid=enqueue(x);x.h.open=False;before=snapshot(x)
    x.m.prepare_queued_sessions();x.m.prepare_queued_sessions()
    assert len(x.h.starts)==1 and snapshot(x)==before and x.db.job(jid)['attempts']==0
    assert x.db.prepare_remote_sessions.__self__ is x.m


@pytest.mark.parametrize('gate',['optout','paused','machine','attempted'])
def test_automatic_recovery_respects_gates(recovery,gate,monkeypatch):
    x=recovery;x.s.recover('recover-session-001',auto_open=gate!='optout');jid=enqueue(x);x.h.open=False
    if gate=='paused':monkeypatch.setattr(x.db,'paused',lambda:True)
    if gate=='machine':
        machine=x.m.get_machine('local-primary');x.m.action(machine['id'],'pause',machine['revision'],'pause-session-001','owner')
    if gate=='attempted':
        with x.db.tx() as c:c.execute('update jobs set attempts=1 where id=?',(jid,))
    x.m.prepare_queued_sessions();assert not x.h.starts


def test_stale_config_and_key_reuse_rejected(recovery):
    x=recovery;x.s.recover('recover-session-001')
    with pytest.raises(ValueError):x.s.recover('recover-session-001',auto_open=True)
    x.s.fingerprint='different'
    with pytest.raises(ValueError):x.s.recover('recover-session-002')
    assert not x.h.starts


def test_http_get_csrf_stale_and_duplicate_post(recovery):
    x=recovery;app=create_app(x.cfg,x.db,InertDispatcher(),x.h,b'q'*32,remotes=x.m)
    with TestClient(app,client=('127.0.0.1',5000)) as client:
        calls=x.n.calls
        page=client.get('/machines/local-primary',headers=HDR);assert page.status_code==200 and x.n.calls==calls
        assert 'Recuperar sesión' in page.text and not x.h.starts
        data=fields(page,'/session/recover');x.h.open=False
        assert client.post('/machines/local-primary/session/recover',data={**data,'csrf':'bad'},headers=HDR).status_code==403
        assert not x.h.starts
        stale=client.post('/machines/local-primary/session/recover',data={**data,'revision':'0'},headers=HDR)
        assert stale.status_code==409 and not x.h.starts
        for _ in range(2):
            response=client.post('/machines/local-primary/session/recover',data=data,headers=HDR,follow_redirects=False)
            assert response.status_code==303
        assert len(x.h.starts)==1
        html=client.get('/machines/local-primary',headers=HDR).text
        assert 'Sesión disponible en Herdr' in html and 'ws://127.0.0.1:19999' not in html


def test_working_observation_does_not_erase_unknown_launch(recovery):
    x=recovery;x.h.open=False;x.h.lost_start=True
    assert x.s.recover('recover-session-001')['code']=='uncertain'
    x.n.status='working';assert x.s.recover('recover-session-002')['code']=='working'
    x.n.status='idle';assert x.s.recover('recover-session-003')['code']=='uncertain'
    assert len(x.h.starts)==1


def test_corrupt_state_remains_visible_without_get_mutation(recovery):
    x=recovery
    with x.db.tx() as c:c.execute('insert into settings(key,value) values(?,?)',(x.s.key,'[]'))
    assert x.s.view()['code']=='configuration'
    with pytest.raises(ValueError):x.s.recover('recover-session-001')
    assert x.db.one('select value from settings where key=?',(x.s.key,))['value']=='[]'


def test_wrong_native_thread_is_identity_not_transport(recovery,monkeypatch):
    from orchestrator.native_executor import NativeExecutionError
    x=recovery
    def wrong(*a):raise NativeExecutionError('private metadata',reason='thread_id_mismatch')
    monkeypatch.setattr(x.n,'identity',wrong)
    assert x.s.recover('recover-session-001')['code']=='identity'
    assert not x.h.starts and not x.h.created


def test_stale_auto_policy_does_not_stop_dispatcher(recovery):
    x=recovery;x.s.recover('recover-session-001',auto_open=True);enqueue(x);x.h.open=False
    x.s.fingerprint='changed-config';x.m.prepare_queued_sessions()
    assert not x.h.starts


def test_uncertain_intent_does_not_trigger_automatic_open(recovery):
    x=recovery;x.s.recover('recover-session-001',auto_open=True);jid=enqueue(x);x.h.open=False
    with x.db.tx() as c:c.execute("update intents set state='uncertain' where job_id=? and kind='send_prompt'",(jid,))
    x.m.prepare_queued_sessions();assert not x.h.starts
