"""Cooperative clarification central/GUI/Git. Synthetic transport and bare Git only."""
import copy
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
import pytest
from starlette.testclient import TestClient
from orchestrator.remote_machines import RemoteMachineError, RemoteMachineManager
from orchestrator.clarification_manager import SCHEMA, diagnostic, retained
from orchestrator.web import create_app
from test_remote_machines import FakeBridge, manager, ready, job_payload
from test_orchestrator import env
from test_remote_web import Forms, fields
from test_workspace import HDR, InertDispatcher
from test_remote_git import channel, remote_manager, enable, add, tick, exported, ledger, request, action, commit_manifest

HASH='a'*64
QID='question-path'
ANSWER='El fichero ya existente es el documentado. No cambies permisos.'

class ClarificationBridge(FakeBridge):
    def __init__(self):
        super().__init__(); self.state='running'; self.ack=None; self.error=None; self.bad_ack=False
        self.q={'schema':SCHEMA,'supported':True,'state':'PENDING','kind':'factual',
                'question_id':QID,'question_sha256':HASH,'text':'¿Qué fichero existente corresponde al alcance?'}
    def call(self,machine,req,secret):
        if req['operation']=='answer_clarification':
            self.calls.append(req); p=req['payload']
            self.ack={'schema':SCHEMA,'dispatch_id':p['dispatch_id'],'question_id':p['question_id'],
                      'question_sha256':p['expected_question_sha256'],'answer_id':p['answer_id'],
                      'answer_sha256':hashlib.sha256(p['answer_text'].encode()).hexdigest(),
                      'answer_state':'AVAILABLE','acceptance':'NOT_INFERRED'}
            if self.error: raise self.error
            out={k:req[k] for k in ('schema','authority_id','machine_id','project_id','agent_id','thread_id','command_id','operation')}
            out.update(status='OK',result=dict(self.ack))
            if self.bad_ack:out['result']['question_sha256']='b'*64
            return out
        out=super().call(machine,req,secret)
        if req['operation']=='capabilities':
            out['result']['projects'][0]['agents'][0].update(clarification_supported=True,clarification_schema=SCHEMA)
        if req['operation'] in ('results','status'):
            q=dict(self.q)
            if self.ack:q.update(state='AVAILABLE',answer_id=self.ack['answer_id'],answer_sha256=self.ack['answer_sha256'])
            out['result']['clarification']=q
        return out


def calls(m):return [c for c in m.transport.calls if c['operation']=='answer_clarification']
def setup(m):
    m.transport=ClarificationBridge();ready(m)
    j=m.dispatch('machine',job_payload(),'dispatch-clarification-001','owner')
    return m.refresh_job('machine',j['id'],'owner')
def answer(m,j,key='answer-clarification-001',**updates):
    args=dict(machine_id='machine',job_id=j['id'],revision=j['revision'],question_id=QID,
              expected_question_sha256=HASH,request_key=key,answer_text=ANSWER,by='owner')
    args.update(updates);return m.answer_clarification(**args)


def test_concurrent_answer_dedup_keeps_original_execution(manager):
    m=manager;j=setup(m);before=m.store.job(j['id']);closure=m._closures().get(j['id'])
    with ThreadPoolExecutor(4) as pool:out=list(pool.map(lambda _:answer(m,j),range(4)))
    assert len(calls(m))==1 and all(v['answer_state'] in ('AVAILABLE','UNCERTAIN') for v in out)
    assert retained(m,j['id'])[0]['answer_state']=='AVAILABLE'
    assert m.store.job(j['id'])==before and m._closures().get(j['id'])==closure
    assert ANSWER not in json.dumps(retained(m,j['id'])) and not closure['dependency_satisfied']
    with pytest.raises(RemoteMachineError):answer(m,j,key='another-answer-0001')
    with pytest.raises(RemoteMachineError):answer(m,j,answer_text='Different answer')
    assert len(calls(m))==1


@pytest.mark.parametrize('change',['revision','hash','question','terminal','pause','capability','allowlist','kind','none'])
def test_guard_no_native_input_before_valid_factual_question(manager,change):
    m=manager;j=setup(m);updates={}
    if change=='revision':updates['revision']=j['revision']-1
    elif change=='hash':updates['expected_question_sha256']='b'*64
    elif change=='question':updates['question_id']='other'
    elif change in ('terminal','kind','none'):
        with m.store.connect() as c:
            current=m.store.job(j['id'],c)
            if change=='terminal':current['status']='succeeded'
            elif change=='none':current['result'].pop('clarification')
            else:current['result']['clarification']['kind']='approval'
            m.store.put_job(current,c)
    else:
        with m.store.connect() as c:
            machine=m.store.machine('machine',c)
            if change=='pause':machine['status']='paused'
            elif change=='allowlist':machine['agents']['demo']=[]
            else:machine['capabilities']['demo']['projects'][0]['agents'][0]['clarification_supported']=False
            m.store.put(machine,c)
    with pytest.raises(RemoteMachineError):answer(m,j,**updates)
    assert not calls(m) and not retained(m,j['id'])


@pytest.mark.parametrize('lost',['transport','crash','wrongack'])
def test_uncertainty_and_restart_never_resend_original_answer(manager,lost):
    m=manager;j=setup(m)
    class Crash(BaseException):pass
    if lost=='transport':m.transport.error=RemoteMachineError('transport','PRIVATE ERROR')
    elif lost=='crash':m.transport.error=Crash()
    else:m.transport.bad_ack=True
    if lost=='crash':
        with pytest.raises(Crash):answer(m,j)
    else:assert answer(m,j)['answer_state']=='UNCERTAIN'
    new=RemoteMachineManager(m.cfg,transport=m.transport,secret_provider=lambda _:b'x'*32,clock=m.clock)
    assert answer(new,j)['answer_state']=='UNCERTAIN' and len(calls(m))==1
    m.transport.sequence+=1;m.refresh_job('machine',j['id'],'owner')
    assert retained(m,j['id'])[0]['answer_state']=='AVAILABLE'
    assert answer(m,j)['answer_state']=='AVAILABLE' and len(calls(m))==1


def test_late_passive_ack_wins_over_transport_failure(manager,monkeypatch):
    m=manager;j=setup(m);orig=m.transport.call
    def racing(machine,req,secret):
        out=orig(machine,req,secret)
        if req['operation']=='answer_clarification':
            m.transport.sequence+=1;m.refresh_job('machine',j['id'],'owner')
            raise RemoteMachineError('transport','PRIVATE')
        return out
    monkeypatch.setattr(m.transport,'call',racing)
    assert answer(m,j)['answer_state']=='AVAILABLE' and len(calls(m))==1


def test_corrupt_side_audit_does_not_hide_original_return(manager):
    m=manager;j=setup(m);answer(m,j)
    with m.store.connect() as c:c.execute("UPDATE remote_clarification_answers SET data='broken'")
    m.transport.sequence+=1;m.transport.state='succeeded';m.refresh_job('machine',j['id'],'owner')
    projected=m.list_jobs('machine')[0]
    assert projected['status']=='succeeded' and projected['clarification_view']['unreadable']
    assert not projected['clarification_view']['can_answer'] and len(calls(m))==1


def test_projection_rejects_private_arbitrary_fields(manager):
    m=manager;j=setup(m);j['result']['clarification'].update(nonce='PRIVATE',answer_text='PRIVATE',path='/private')
    assert 'PRIVATE' not in json.dumps(diagnostic(j))
    j['result']['clarification']['text']='api_key=synthetic_secret_token'
    assert diagnostic(j) is None


def test_gui_csrf_confirmation_draft_cas_and_double_post(env):
    m=RemoteMachineManager(env.cfg,transport=ClarificationBridge(),secret_provider=lambda _:b'x'*32,clock=lambda:1000)
    j=setup(m);client=TestClient(create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b'q'*32,remotes=m),client=('127.0.0.1',5000))
    url=f"/machines/machine/jobs/{j['id']}/answer-clarification";page=client.get('/machines/machine/jobs',headers=HDR)
    assert 'No sirve para aprobar permisos, responder avisos de seguridad ni crear otro encargo' in page.text
    data={**fields(page,'/answer-clarification'),'answer_text':ANSWER}
    assert client.post(url,headers=HDR,data={'answer_text':ANSWER}).status_code==403
    invalid=client.post(url,headers=HDR,data=data)
    assert invalid.status_code==400 and ANSWER in invalid.text and not calls(m)
    stale=client.post(url,headers=HDR,data={**data,'confirm_factual':'yes','revision':'1'})
    assert stale.status_code==409 and ANSWER in stale.text
    assert fields(stale,'/answer-clarification')['revision']=='1'
    sent=client.post(url,headers=HDR,data={**data,'confirm_factual':'yes'})
    assert sent.status_code==200 and 'Respuesta disponible' in sent.text
    assert not any(f['action'].endswith('/answer-clarification') for f in Forms(sent.text).forms)
    again=client.post(url,headers=HDR,data={**data,'confirm_factual':'yes'})
    assert again.status_code==200 and len(calls(m))==1 and not env.herdr.prompts


def git_ready(x):
    x.remote.transport=ClarificationBridge();machine=x.remote.get_machine('machine')
    x.remote.verify('machine',machine['revision'],'owner','verify-clarification-001')
    enable(x);add(x,request());tick(x)
    jid=x.db.reserve_next();x.remote.dispatch_queued(jid);j=x.remote.queued_remote_job('machine',jid)
    x.remote.refresh_job('machine',j['id'],'owner');tick(x);return x.remote.store.job(j['id'])
def git_answer(j,rid='answer-qa1'):
    return {'request_id':rid,'kind':'clarification_answer','original_request_id':'qa1','dispatch_id':j['id'],
            'question_id':QID,'expected_question_sha256':HASH,'answer_text':ANSWER,'confirmation':'factual_within_authorized_scope'}


def test_git_existing_roundtrip_keeps_same_job_reservations_and_private_answer(channel):
    x=channel;j=git_ready(x);original=exported(x);reservations=list(x.db.reservations());before=len(x.db.jobs())
    assert original['clarification']['question_sha256']==HASH
    add(x,git_answer(j));tick(x)
    from orchestrator.remote_git import receipt
    receipt(x.m,x.b,'answer-qa1',ledger(x)['requests']['answer-qa1'])
    out=exported(x,'answer-qa1')
    assert out['clarification_answer']['answer_state']=='AVAILABLE' and ANSWER not in json.dumps(out)
    assert out['job_id']==original['job_id'] and out['dispatch_id']==original['dispatch_id']
    assert x.db.reservations()==reservations and len(x.db.jobs())==before==1
    tick(x);commit_manifest(x);tick(x)
    assert len(calls(x.remote))==1
    x.remote.transport.sequence+=1;x.remote.transport.state='succeeded';x.remote.refresh_job('machine',j['id'],'owner');tick(x)
    final=exported(x,'answer-qa1');assert final['execution']['turn_released'] and final['acceptance']=='NOT_REVIEWED'


@pytest.mark.parametrize('how',['pause','stop','retarget'])
def test_git_and_gui_do_not_bypass_source_pause_stop_or_identity(channel,how):
    x=channel;j=git_ready(x);item=git_answer(j)
    if how=='pause':action(x,'disable')
    elif how=='stop':(x.work/'.git'/x.b.state_directory/'STOP').write_text('stop')
    else:item['dispatch_id']='remote-'+'b'*32
    if how!='retarget':
        with pytest.raises(RemoteMachineError):answer(x.remote,j)
    add(x,item);tick(x)
    assert not calls(x.remote) and len(x.db.jobs())==1 and x.db.reservations()


def test_git_crash_after_deposit_reconciles_intent_without_new_effect(channel,monkeypatch):
    x=channel;j=git_ready(x);add(x,git_answer(j));orig=x.remote.answer_clarification
    class Crash(BaseException):pass
    def crash(*a,**kw):orig(*a,**kw);raise Crash()
    monkeypatch.setattr(x.remote,'answer_clarification',crash)
    with pytest.raises(Crash):tick(x)
    monkeypatch.setattr(x.remote,'answer_clarification',orig)
    x.remote.transport.sequence+=1;x.remote.refresh_job('machine',j['id'],'owner');tick(x)
    assert len(calls(x.remote))==1 and len(x.db.jobs())==1
    assert exported(x,'answer-qa1')['clarification_answer']['answer_state']=='AVAILABLE'


def test_pretransport_pause_is_proven_blocked_and_only_same_explicit_key_can_retry(manager,monkeypatch):
    from orchestrator import clarification_manager as cm
    m=manager;j=setup(m);original=cm.guard;n=[0]
    def pause(*args):
        n[0]+=1
        if n[0]==2:raise RemoteMachineError('paused','Pause after retained intent')
        return original(*args)
    monkeypatch.setattr(cm,'guard',pause)
    assert answer(m,j)['answer_state']=='BLOCKED' and not calls(m)
    monkeypatch.setattr(cm,'guard',original)
    with pytest.raises(RemoteMachineError):answer(m,j,key='replacement-key-001')
    with pytest.raises(RemoteMachineError):answer(m,j,answer_text='Not the same answer')
    assert answer(m,j)['answer_state']=='AVAILABLE' and len(calls(m))==1


@pytest.mark.parametrize('text',['x'*8001,'á'*4001,'\ud800','abc\u202edef','apikey_'+'a'*16,'\x00','   '])
def test_invalid_utf8_controls_or_secrets_have_no_intent_or_effect(manager,text):
    m=manager;j=setup(m)
    with pytest.raises(RemoteMachineError):answer(m,j,answer_text=text)
    assert not calls(m) and not retained(m,j['id'])


def test_read_ack_never_downgrades_or_releases_execution(manager):
    m=manager;j=setup(m);answer(m,j);before=m.store.job(j['id'])
    from orchestrator.clarification_manager import observe
    q={**m.transport.q,'state':'READ','answer_id':'answer-clarification-001',
       'answer_sha256':hashlib.sha256(ANSWER.encode()).hexdigest()}
    with m.store.connect() as c:observe(m,j['id'],{'clarification':q},c)
    assert answer(m,j,revision=1)['answer_state']=='READ'
    q['state']='AVAILABLE'
    with m.store.connect() as c:observe(m,j['id'],{'clarification':q},c)
    assert retained(m,j['id'])[0]['answer_state']=='READ' and m.store.job(j['id'])==before


def test_unknown_diagnostic_has_no_fictional_question_or_form(manager):
    m=manager;j=setup(m)
    q={'schema':SCHEMA,'supported':True,'state':'UNKNOWN'}
    assert diagnostic({'result':{'clarification':q}})==q
    from orchestrator.clarification_manager import projection
    j['result']['clarification']=q
    assert not projection(m,m.store.machine('machine'),j)['can_answer']


def test_git_corrupt_answer_audit_does_not_hide_original_terminal_return(channel):
    x=channel;j=git_ready(x);add(x,git_answer(j));tick(x)
    with x.remote.store.connect() as c:c.execute("UPDATE remote_clarification_answers SET data='broken'")
    x.remote.transport.sequence+=1;x.remote.transport.state='succeeded'
    x.remote.refresh_job('machine',j['id'],'owner');tick(x)
    for rid in ('qa1','answer-qa1'):
        out=exported(x,rid)
        assert out['execution']['turn_released'] and out['technical_status']=='succeeded'
        assert out['clarification_error'] and out['acceptance']=='NOT_REVIEWED'
    assert len(calls(x.remote))==1


def test_negative_envelope_does_not_become_ack(manager,monkeypatch):
    m=manager;j=setup(m);original=m.transport.call
    def negative(*args):
        result=original(*args)
        if args[1]['operation']=='answer_clarification':result['status']='ERROR'
        return result
    monkeypatch.setattr(m.transport,'call',negative)
    assert answer(m,j)['answer_state']=='UNCERTAIN' and len(calls(m))==1


def test_git_crash_after_proven_block_does_not_retry_automatically(channel,monkeypatch):
    from orchestrator import clarification_manager as cm
    x=channel;j=git_ready(x);add(x,git_answer(j));original_guard=cm.guard;original=x.remote.answer_clarification;n=[0]
    class Crash(BaseException):pass
    def guard(*args):
        n[0]+=1
        if n[0]==2:raise RemoteMachineError('paused','Paused after intent')
        return original_guard(*args)
    def crash(*args,**kwargs):
        result=original(*args,**kwargs)
        assert result['answer_state']=='BLOCKED'
        raise Crash()
    monkeypatch.setattr(cm,'guard',guard);monkeypatch.setattr(x.remote,'answer_clarification',crash)
    with pytest.raises(Crash):tick(x)
    assert not calls(x.remote)
    monkeypatch.setattr(cm,'guard',original_guard)
    monkeypatch.setattr(x.remote,'answer_clarification',lambda *a,**kw:pytest.fail('Git must not retry any prior intent'))
    tick(x);tick(x)
    assert exported(x,'answer-qa1')['clarification_answer']['answer_state']=='BLOCKED'
    assert not calls(x.remote) and len(x.db.jobs())==1


def test_lost_ack_then_next_question_reconciles_original_history_without_resend(manager,monkeypatch):
    m=manager;j=setup(m);m.transport.error=RemoteMachineError('transport','lost ACK')
    assert answer(m,j)['answer_state']=='UNCERTAIN'
    ack={**m.transport.ack,'answer_state':'READ'};m.transport.ack=None;m.transport.error=None
    m.transport.q.update(question_id='question-two',question_sha256='b'*64)
    original=m.transport.call;seen=[]
    def historical(machine,req,secret):
        result=original(machine,req,secret)
        if req['operation']=='results':
            seen.append(dict(req['payload']))
            result['result'].update(clarification_answers=[ack],clarification_cursor='page-two',clarification_has_more=True)
        return result
    monkeypatch.setattr(m.transport,'call',historical)
    m.transport.sequence+=1;j=m.refresh_job('machine',j['id'],'owner')
    assert retained(m,j['id'])[0]['answer_state']=='READ'
    assert j['clarification_cursor']=='page-two'
    answer(m,j,key='answer-second-000001',question_id='question-two',expected_question_sha256='b'*64)
    assert len(calls(m))==2
    m.transport.sequence+=1;m.refresh_job('machine',j['id'],'owner')
    assert seen[-1]['clarification_cursor']=='page-two'
    assert 'cursor' not in seen[-1]  # Existing log cursor remains independent.


def test_malformed_history_cannot_advance_cursor_or_ack_or_hide_original_return(manager,monkeypatch):
    m=manager;j=setup(m);m.transport.error=RemoteMachineError('transport','lost ACK');answer(m,j)
    bad={**m.transport.ack,'answer_state':'READ','answer_text':'PRIVATE'};m.transport.ack=None
    original=m.transport.call
    def malformed(machine,req,secret):
        result=original(machine,req,secret)
        if req['operation']=='results':result['result'].update(clarification_answers=[bad],clarification_cursor='skip',clarification_has_more=True)
        return result
    monkeypatch.setattr(m.transport,'call',malformed)
    m.transport.sequence+=1;m.transport.state='succeeded';j=m.refresh_job('machine',j['id'],'owner')
    assert j['status']=='succeeded' and not j.get('clarification_cursor')
    assert retained(m,j['id'])[0]['answer_state']=='UNCERTAIN'
