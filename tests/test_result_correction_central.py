"""Isolated central/GUI/Git receipt recovery. No native agent, socket or provider."""
import copy
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from starlette.testclient import TestClient

from orchestrator.remote_machines import RemoteMachineError, RemoteMachineManager
from orchestrator.result_correction import diagnostic, retained
from orchestrator.web import create_app
from test_remote_machines import FakeBridge, manager, ready, job_payload
from test_orchestrator import env
from test_remote_web import Forms, fields
from test_workspace import HDR, InertDispatcher
from test_remote_git import (channel, remote_manager, enable, add, tick, exported,
                             ledger, request, action, commit_manifest)

HASH = 'a' * 64


class RecoveryBridge(FakeBridge):
    def __init__(self):
        super().__init__()
        self.state = 'unknown'
        self.correction_error = None
        self.ack_state = 'DELIVERED'
        self.bad_ack = False

    def call(self, machine, req, secret):
        if req['operation'] == 'request_result_correction':
            self.calls.append(req)
            if self.correction_error:
                raise self.correction_error
            out = {k:req[k] for k in ('schema','authority_id','machine_id','project_id','agent_id','thread_id','command_id','operation')}
            out.update(status='ok', result={'dispatch_id':req['payload']['dispatch_id'],
                'correction_id':req['payload']['correction_id'], 'source_sha256':req['payload']['expected_result_sha256'],
                'correction_state':self.ack_state, 'technical_status':'unknown','acceptance':'NOT_INFERRED'})
            if self.bad_ack:out['result']['dispatch_id'] = 'remote-' + 'f'*32
            return out
        out = super().call(machine, req, secret)
        if req['operation'] == 'capabilities':
            out['result']['projects'][0]['agents'][0]['result_correction_supported'] = True
        if req['operation'] in ('results','status') and self.state == 'unknown':
            out['result']['phase'] = 'invalid_local_result'
            out['result']['result_correction'] = {'schema':'aiorchestrator-result-correction/1',
                'eligible':True,'source_sha256':HASH,
                'issues':[{'code':'criterion_evidence_too_long','criterion_id':1,'actual':18756,'limit':16000}]}
        return out


def correction_calls(m):
    return [x for x in m.transport.calls if x['operation'] == 'request_result_correction']


def setup(m):
    m.transport = RecoveryBridge()
    ready(m)
    job = m.dispatch('machine', job_payload(), 'dispatch-correction-001', 'owner')
    return m.refresh_job('machine', job['id'], 'owner')


def apply(m, job, key='correction-request-0001', **updates):
    values = dict(machine_id='machine',job_id=job['id'],revision=job['revision'],
                  expected_result_sha256=HASH,request_key=key,by='owner')
    values.update(updates)
    return m.request_result_correction(**values)


def test_central_exactly_once_concurrent_no_execution_or_acceptance_change(manager):
    m=manager; job=setup(m)
    before=m.store.job(job['id']); closure=m._closures().get(job['id'])
    with ThreadPoolExecutor(4) as pool:
        results=list(pool.map(lambda _:apply(m,job),range(4)))
    assert len(correction_calls(m))==1
    assert all(x['correction_id']=='correction-request-0001' for x in results)
    assert retained(m,job['id'])[0]['correction_state']=='DELIVERED'
    assert m.store.job(job['id'])==before and m._closures().get(job['id'])==closure
    assert not closure['dependency_satisfied']
    replay=apply(m,job)
    assert replay['technical_status']=='unknown' and replay['acceptance']=='NOT_INFERRED'
    assert m.list_jobs('machine')[0]['result_recovery']['can_request'] is False


@pytest.mark.parametrize('mutation',['stale','hash','pause','allowlist','capability','backend','wrongmachine'])
def test_recovery_guarded_before_effect(manager,mutation):
    m=manager;job=setup(m);updates={}
    if mutation=='stale':updates['revision']=job['revision']-1
    elif mutation=='hash':updates['expected_result_sha256']='b'*64
    elif mutation=='wrongmachine':updates['machine_id']='other'
    else:
        with m.store.connect() as c:
            machine=m.store.machine('machine',c)
            if mutation=='pause':machine['status']='paused'
            elif mutation=='allowlist':machine['agents']['demo']=[]
            else:
                binding=machine['capabilities']['demo']['projects'][0]['agents'][0]
                if mutation=='capability':binding.pop('result_correction_supported')
                else:binding['backend']='control'
            m.store.put(machine,c)
    with pytest.raises(RemoteMachineError):apply(m,job,**updates)
    assert not correction_calls(m) and not retained(m,job['id'])


def test_same_hash_new_key_and_same_key_other_content_are_rejected(manager):
    m=manager;job=setup(m);apply(m,job)
    with pytest.raises(RemoteMachineError):apply(m,job,key='another-correction-key')
    with pytest.raises(RemoteMachineError):apply(m,job,expected_result_sha256='b'*64)
    assert len(correction_calls(m))==1


@pytest.mark.parametrize('lost',['transport','crash','wrongack'])
def test_uncertain_is_durable_and_never_retried_even_after_restart(manager,lost):
    m=manager;job=setup(m)
    class Crash(BaseException):pass
    if lost=='crash':m.transport.correction_error=Crash()
    elif lost=='transport':m.transport.correction_error=RemoteMachineError('transport','secret must not leak')
    else:m.transport.bad_ack=True
    if lost=='crash':
        with pytest.raises(Crash):apply(m,job)
    else:assert apply(m,job)['correction_state']=='UNCERTAIN'
    new=RemoteMachineManager(m.cfg,transport=m.transport,secret_provider=lambda _:b'x'*32,clock=m.clock)
    assert apply(new,job)['correction_state']=='UNCERTAIN'
    with pytest.raises(RemoteMachineError):apply(new,job,key='fresh-correction-key')
    assert len(correction_calls(m))==1
    assert 'secret must not leak' not in json.dumps(retained(new,job['id']))


def test_replay_after_pause_is_readonly_and_valid_return_still_required(manager):
    m=manager;job=setup(m);first=apply(m,job)
    machine=m.get_machine('machine')
    m.action('machine','pause',machine['revision'],'pause-recovery-machine','owner')
    assert apply(m,job)==first
    m.transport.state='succeeded';m.transport.sequence+=1
    final=m.refresh_job('machine',job['id'],'owner')
    assert final['status']=='succeeded'
    assert m._closures().get(job['id'])['acceptance']=='NOT_REVIEWED'
    assert len(correction_calls(m))==1


def test_diagnostic_never_exposes_arbitrary_native_fields(manager):
    m=manager;job=setup(m)
    job['result']['result_correction']['nonce']='secret'
    job['result']['result_correction']['issues'][0]['content']='private source'
    assert 'secret' not in json.dumps(diagnostic(job))
    assert 'private source' not in json.dumps(diagnostic(job))
    job['result']['result_correction']['issues'][0]['code']='arbitrary secret'
    assert diagnostic(job) is None


def test_gui_real_form_csrf_confirmation_cas_double_post_and_refresh(env):
    m=RemoteMachineManager(env.cfg,transport=RecoveryBridge(),secret_provider=lambda _:b'x'*32,clock=lambda:1000)
    job=setup(m)
    client=TestClient(create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b'r'*32,remotes=m),client=('127.0.0.1',5000))
    url=f"/machines/machine/jobs/{job['id']}/correct-result"
    page=client.get('/machines/machine/jobs',headers=HDR)
    assert 'Pedir corrección del recibo' in page.text and HASH in page.text
    data=fields(page,'/correct-result')
    assert data['expected_result_sha256']==HASH and data['revision']==str(job['revision'])
    assert client.post(url,data={'confirm_correction':'yes'},headers=HDR).status_code==403
    rejected=client.post(url,data=data,headers=HDR)
    assert rejected.status_code==400 and not correction_calls(m)
    stale=client.post(url,data={**data,'confirm_correction':'yes','revision':'1'},headers=HDR)
    assert stale.status_code==409 and not correction_calls(m)
    sent=client.post(url,data={**data,'confirm_correction':'yes'},headers=HDR)
    assert sent.status_code==200 and 'Petición entregada al agente' in sent.text
    assert not any(f['action'].endswith('/correct-result') for f in Forms(sent.text).forms)
    again=client.post(url,data={**data,'confirm_correction':'yes'},headers=HDR)
    assert again.status_code==200 and len(correction_calls(m))==1
    assert not env.herdr.prompts


def git_ready(x):
    x.remote.transport=RecoveryBridge()
    machine=x.remote.get_machine('machine')
    x.remote.verify('machine',machine['revision'],'owner','verify-recovery-key-01')
    enable(x);add(x,request());tick(x)
    jid=x.db.reserve_next();x.remote.dispatch_queued(jid)
    job=x.remote.queued_remote_job('machine',jid)
    x.remote.refresh_job('machine',job['id'],'owner');tick(x)
    return x.remote.store.job(job['id'])


def git_correction(job,rid='repair-qa1'):
    return {'request_id':rid,'kind':'result_correction','original_request_id':'qa1',
            'dispatch_id':job['id'],'expected_result_sha256':HASH}


def test_git_existing_channel_recovery_roundtrip_does_not_enqueue_or_release(channel):
    x=channel;job=git_ready(x)
    original=exported(x)
    assert original['result_correction_diagnostic']['source_sha256']==HASH
    reservations=list(x.db.reservations())
    add(x,git_correction(job));tick(x)
    correction=exported(x,'repair-qa1')
    assert correction['result_correction']['correction_state']=='DELIVERED'
    assert correction['job_id']==original['job_id'] and correction['dispatch_id']==original['dispatch_id']
    assert correction['queue_status']=='uncertain' and correction['acceptance']=='NOT_REVIEWED'
    assert list(x.db.reservations())==reservations and len(x.db.jobs())==1
    tick(x);commit_manifest(x);tick(x)
    assert len(correction_calls(x.remote))==1
    assert len([c for c in x.remote.transport.calls if c['operation']=='dispatch'])==1
    x.remote.transport.state='succeeded';x.remote.transport.sequence+=1
    x.remote.refresh_job('machine',job['id'],'owner');tick(x)
    assert exported(x,'repair-qa1')['execution']['turn_released'] is True
    assert exported(x,'repair-qa1')['acceptance']=='NOT_REVIEWED'
    assert not x.db.reservations()


@pytest.mark.parametrize('stop',['pause','stop','removed'])
def test_gui_and_git_recovery_preserve_channel_pause_stop_and_owner(channel,stop):
    x=channel;job=git_ready(x)
    if stop=='pause':action(x,'disable')
    elif stop=='stop':(x.work/'.git'/x.b.state_directory/'STOP').write_text('pause')
    else:x.remote.git_channel_guard=None
    with pytest.raises(RemoteMachineError):apply(x.remote,job)
    add(x,git_correction(job));tick(x)
    assert not correction_calls(x.remote) and len(x.db.jobs())==1 and x.db.reservations()


@pytest.mark.parametrize('change',[{'original_request_id':'unknown'}, {'dispatch_id':'remote-'+'f'*32}, {'expected_result_sha256':'b'*64}])
def test_git_correction_cannot_retarget_or_use_stale_hash(channel,change):
    x=channel;job=git_ready(x);add(x,{**git_correction(job),**change});tick(x)
    assert not correction_calls(x.remote) and len(x.db.jobs())==1
    assert ledger(x)['requests']['repair-qa1'].get('admission_error')


def test_git_recovery_crash_after_central_effect_reconciles_same_intent(channel,monkeypatch):
    x=channel;job=git_ready(x);add(x,git_correction(job))
    original=x.remote.request_result_correction
    class Crash(BaseException):pass
    def crash(*a,**kw):
        original(*a,**kw);raise Crash()
    monkeypatch.setattr(x.remote,'request_result_correction',crash)
    with pytest.raises(Crash):tick(x)
    assert len(correction_calls(x.remote))==1
    x.remote.transport.sequence+=1
    x.remote.refresh_job('machine',job['id'],'owner')
    monkeypatch.setattr(x.remote,'request_result_correction',original)
    tick(x)
    assert exported(x,'repair-qa1')['result_correction']['correction_state']=='DELIVERED'
    assert len(correction_calls(x.remote))==1 and len(x.db.jobs())==1


def test_lost_ack_reconciles_from_authenticated_original_return(manager,monkeypatch):
    m=manager;job=setup(m)
    m.transport.correction_error=RemoteMachineError('transport','lost')
    attempt=apply(m,job)
    assert attempt['correction_state']=='UNCERTAIN'
    original=m.transport.call
    def observed(machine,req,secret):
        out=original(machine,req,secret)
        if req['operation']=='results':
            out['result']['result_correction_request']={**attempt,'correction_state':'DELIVERED'}
        return out
    monkeypatch.setattr(m.transport,'call',observed)
    m.transport.sequence+=1
    m.refresh_job('machine',job['id'],'owner')
    assert retained(m,job['id'])[0]['correction_state']=='DELIVERED'
    assert len(correction_calls(m))==1
    assert m.store.job(job['id'])['status']=='unknown'


def test_global_queue_pause_prevents_recovery(env):
    m=RemoteMachineManager(env.cfg,secret_provider=lambda _:b'x'*32)
    m.bind_queue(env.db)
    job=setup(m)
    env.db.set_paused(True,'owner')
    with pytest.raises(RemoteMachineError,match='central pausada'):apply(m,job)
    assert not correction_calls(m)


def test_nonobject_result_and_corrupt_correction_do_not_hide_jobs(manager):
    m=manager;job=setup(m)
    malformed={**job,'result':['not an object']}
    assert diagnostic(malformed) is None
    apply(m,job)
    with m.store.connect() as c:
        c.execute("UPDATE remote_result_corrections SET data='broken'")
    projected=m.list_jobs('machine')
    assert len(projected)==1 and projected[0]['result_recovery']['unreadable']
    assert not projected[0]['result_recovery']['can_request']
    assert len(correction_calls(m))==1


def test_passive_ack_during_lost_transport_is_not_overwritten(manager,monkeypatch):
    m=manager;job=setup(m);original=m.transport.call;ack=[None]
    def wrapped(machine,req,secret):
        out=original(machine,req,secret)
        if req['operation']=='request_result_correction':
            ack[0]=out['result']
            m.transport.sequence+=1
            m.refresh_job('machine',job['id'],'owner')
            raise RemoteMachineError('transport','response lost after passive ACK')
        if req['operation']=='results' and ack[0]:
            out['result']['result_correction_request']=ack[0]
        return out
    monkeypatch.setattr(m.transport,'call',wrapped)
    result=apply(m,job)
    assert result['correction_state']=='DELIVERED' and 'reconciled_at' in result
    assert 'error' not in result and len(correction_calls(m))==1


def test_pause_after_intent_preflight_is_proven_no_send(env,monkeypatch):
    from orchestrator import result_correction as recovery
    m=RemoteMachineManager(env.cfg,secret_provider=lambda _:b'x'*32).bind_queue(env.db)
    job=setup(m);original=recovery.guard;count=[0]
    def pausing(*args):
        original(*args);count[0]+=1
        if count[0]==1:env.db.set_paused(True,'owner')
    monkeypatch.setattr(recovery,'guard',pausing)
    result=apply(m,job)
    assert result['correction_state']=='BLOCKED' and not correction_calls(m)
    assert m.store.job(job['id'])['status']=='unknown'


@pytest.mark.parametrize('bad_record',['broken','{}'])
def test_corrupt_correction_ack_never_suppresses_valid_original_return(manager,monkeypatch,bad_record):
    m=manager;job=setup(m);attempt=apply(m,job)
    with m.store.connect() as c:
        c.execute('UPDATE remote_result_corrections SET data=?',(bad_record,))
    original=m.transport.call
    def returning(machine,req,secret):
        out=original(machine,req,secret)
        if req['operation']=='results':out['result']['result_correction_request']=attempt
        return out
    monkeypatch.setattr(m.transport,'call',returning)
    m.transport.state='succeeded';m.transport.sequence+=1
    assert m.refresh_job('machine',job['id'],'owner')['status']=='succeeded'
    assert m._closures().get(job['id'])['acceptance']=='NOT_REVIEWED'
    with m.store.connect() as c:assert c.execute('SELECT data FROM remote_result_corrections').fetchone()[0]==bad_record
