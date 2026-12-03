"""Cooperative clarification contract, real files/SQLite/helper; no model or host."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from orchestrator import clarification_io as ci
from orchestrator import remote_bridge as rb
from test_remote_bridge import local, setup, request, SECRET

ANSWER_ID='answer-fixture-00001'


def pending(local, qid='question-1', text='Which fixture revision is the intended source?'):
    svc,adapter,owner,p,db=local
    result=svc.handle(request())
    assert result['status']=='DELIVERED',result
    job=db.job(result['result']['local_job_id'])
    path=ci.context_path(p,job['id'])
    value=ci.submit(path,qid,text)
    return job,path,value


def answer(q, text='Use the existing revision B; no additional action is authorized.', aid=ANSWER_ID):
    return request('answer_clarification',aid,payload={'dispatch_id':'cmd1','question_id':q['question_id'],
        'expected_question_sha256':q['question_sha256'],'answer_id':aid,'answer_text':text})


def test_full_native_same_job_question_answer_consumed_without_prompt_or_execution_change(local):
    svc,adapter,owner,p,db=local
    old_binding=adapter.binding_hash(svc.cfg.bindings[0])
    caps=svc.handle(request('capabilities'))['result']['projects'][0]['agents'][0]
    assert caps['clarification_supported'] and caps['clarification_schema']==ci.SCHEMA
    job,path,q=pending(local)
    before=list(db.conn().iterdump())
    projected=svc.handle(request('results','poll-before'))['result']['clarification']
    assert projected==q and projected['state']=='PENDING'
    assert job['nonce'] not in json.dumps(projected) and str(path) not in json.dumps(projected)
    req=answer(q);out=svc.handle(req)['result']
    assert out['answer_state']=='AVAILABLE'
    assert out['answer_sha256']==hashlib.sha256(req['payload']['answer_text'].encode()).hexdigest()
    assert 'answer_text' not in out and job['nonce'] not in json.dumps(out)
    got=ci.consume(path,q['question_id'])
    assert got['answer_text']==req['payload']['answer_text'] and got['authority']=='factual_data_only_not_permission'
    assert svc.handle(req)['result']['answer_state']=='READ'
    assert svc.handle(request('results','poll-after'))['result']['clarification']['state']=='READ'
    assert list(db.conn().iterdump())==before and len(owner.prompts)==1
    assert adapter.binding_hash(svc.cfg.bindings[0])==old_binding
    assert svc.journal.lookup('cmd1')['state']=='DELIVERED' and len(db.jobs())==1


def test_prompt_contract_is_explicit_only_new_dispatch(local):
    job,path,q=pending(local)
    from orchestrator.engine import build_prompt
    assert str(path) in local[2].prompts[0] and '--wait' in local[2].prompts[0]
    assert 'trust' in local[2].prompts[0] and 'nativas' in local[2].prompts[0]
    assert str(path) not in build_prompt(job,local[3])


def test_existing_inflight_without_adopted_context_not_interpreted(local):
    job,path,q=pending(local)
    # Fixture emulates a historical job whose producer never opted in.
    for p in path.parent.iterdir():p.unlink()
    path.parent.rmdir()
    value=local[0].handle(request('results','legacy-poll'))['result']['clarification']
    assert value=={'schema':ci.SCHEMA,'supported':False,'state':'NONE'}
    with pytest.raises(rb.RemoteBridgeError):local[0].handle(answer(q))
    assert len(local[2].prompts)==1


@pytest.mark.parametrize('mutation',['nonce','target','criteria','owner','terminal','cancel','paused','result'])
def test_changed_identity_or_inactive_job_blocks_deposit_and_consumption(local,mutation):
    job,path,q=pending(local);svc,adapter,owner,p,db=local
    # Deposit first; consumption must also consult the authoritative current job.
    svc.handle(answer(q))
    if mutation=='nonce':db.update_job(job['id'],nonce='other-nonce')
    elif mutation=='target':db.update_job(job['id'],target_json='{"mode":"remote_bridge","thread_id":"other"}')
    elif mutation=='criteria':db.update_job(job['id'],criteria_json='["Changed"]')
    elif mutation=='owner':db.update_job(job['id'],agent_id='other')
    elif mutation=='terminal':db.update_job(job['id'],status='succeeded')
    elif mutation=='cancel':db.update_job(job['id'],cancel_requested=1)
    elif mutation=='paused':db.set_paused(True,'test')
    elif mutation=='result':(p.result_dir/(job['id']+'.json')).write_text('{}')
    with pytest.raises(ci.ClarificationError):ci.consume(path,q['question_id'])
    assert not (path.parent/(q['question_id']+'.read.json')).exists()
    assert len(owner.prompts)==1


@pytest.mark.parametrize('reason',['blocked','wrong-thread','paused','terminal','cancel'])
def test_native_guard_precedes_intent_and_file(local,reason):
    job,path,q=pending(local);svc,adapter,owner,p,db=local
    if reason=='blocked':owner.phase='blocked'
    elif reason=='wrong-thread':owner.thread='other'
    elif reason=='paused':db.set_paused(True,'test')
    elif reason=='terminal':db.update_job(job['id'],status='failed')
    else:db.update_job(job['id'],cancel_requested=1)
    with pytest.raises(rb.RemoteBridgeError):svc.handle(answer(q))
    assert ci.journal_get(svc.journal,ANSWER_ID) is None
    assert not list(path.parent.glob('*.answer.json')) and len(owner.prompts)==1


def test_duplicate_and_conflicting_answers_preserve_first(local):
    job,path,q=pending(local);svc=local[0]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda _:svc.handle(answer(q)),range(4)))
    assert all(x['result']['answer_state'] in ('AVAILABLE','UNCERTAIN') for x in results)
    assert svc.handle(answer(q))['result']['answer_state']=='AVAILABLE'
    raw=(path.parent/(q['question_id']+'.answer.json')).read_bytes()
    for req in (answer(q,text='different'),answer(q,aid='answer-different-00002')):
        with pytest.raises(rb.RemoteBridgeError):svc.handle(req)
    assert (path.parent/(q['question_id']+'.answer.json')).read_bytes()==raw
    assert len(local[2].prompts)==1


def test_intent_precedes_file_and_lost_ack_reconciles_no_second_deposit(local,monkeypatch):
    job,path,q=pending(local);svc,adapter=local[:2]
    original=adapter.answer_clarification;calls=[]
    def lost(*args,**kwargs):
        assert ci.journal_get(svc.journal,ANSWER_ID)['state']==('IN_FLIGHT' if kwargs['create'] else 'UNCERTAIN')
        calls.append(kwargs['create'])
        result=original(*args,**kwargs)
        if kwargs['create']:raise OSError('synthetic lost response after file persisted')
        return result
    monkeypatch.setattr(adapter,'answer_clarification',lost)
    assert svc.handle(answer(q))['result']['answer_state']=='UNCERTAIN'
    assert svc.handle(answer(q))['result']['answer_state']=='AVAILABLE'
    assert calls==[True,False] and len(local[2].prompts)==1


def test_crash_intent_without_file_does_not_blindly_repeat(local,monkeypatch):
    job,path,q=pending(local);svc,adapter=local[:2];original=adapter.answer_clarification
    monkeypatch.setattr(adapter,'answer_clarification',lambda *a,**k:(_ for _ in ()).throw(OSError('before write')))
    assert svc.handle(answer(q))['result']['answer_state']=='UNCERTAIN'
    monkeypatch.setattr(adapter,'answer_clarification',original)
    assert svc.handle(answer(q))['result']['answer_state']=='UNCERTAIN'
    assert not list(path.parent.glob('*.answer.json'))


@pytest.mark.parametrize('mutation',['hash','question','extra','permission','secret','control','short-id'])
def test_invalid_request_cannot_become_native_input(local,mutation):
    job,path,q=pending(local);svc=local[0];req=answer(q)
    if mutation=='hash':req['payload']['expected_question_sha256']='a'*64
    elif mutation=='question':req['payload']['question_id']='other'
    elif mutation=='extra':req['payload']['key']='enter'
    elif mutation=='permission':req['payload']['approval']='trust'
    elif mutation=='secret':req['payload']['answer_text']='api_key=fictional-secret-value'
    elif mutation=='control':req['payload']['answer_text']='ok\x1b[1m'
    else:req.update(command_id='short',idempotency_key='short');req['payload']['answer_id']='short'
    with pytest.raises(rb.RemoteBridgeError):svc.handle(req)
    assert not list(path.parent.glob('*.answer.json')) and len(local[2].prompts)==1


@pytest.mark.parametrize('mutation',['symlink','hardlink','json','kind'])
def test_invalid_question_is_retained_unknown_not_answerable(local,tmp_path,mutation):
    job,path,q=pending(local);svc=local[0];source=path.parent/(q['question_id']+'.question.json')
    raw=source.read_bytes()
    if mutation in ('symlink','hardlink'):
        other=tmp_path/'original-question';other.write_bytes(raw);os.chmod(other,0o600);source.unlink()
        source.symlink_to(other) if mutation=='symlink' else os.link(other,source)
    elif mutation=='json':source.write_text('{bad')
    else:
        value=json.loads(raw);value['kind']='trust';source.write_bytes(ci.canonical(value))
    corrupted=source.read_bytes()
    assert svc.handle(request('results','poll-corrupt'))['result']['clarification']['state']=='UNKNOWN'
    with pytest.raises(rb.RemoteBridgeError):svc.handle(answer(q))
    assert source.read_bytes()==corrupted and not list(path.parent.glob('*.answer.json'))


def test_helper_process_wait_returns_same_answer_and_read_ack(local):
    job,path,q=pending(local)
    proc=subprocess.Popen([sys.executable,'-I','-B',ci.__file__,'--context',str(path),'read',
                           '--question-id',q['question_id'],'--wait'],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        time.sleep(.1);assert proc.poll() is None
        local[0].handle(answer(q))
        stdout,stderr=proc.communicate(timeout=5)
        assert proc.returncode==0 and not stderr
        assert json.loads(stdout)['answer_text']==answer(q)['payload']['answer_text']
        assert local[0].handle(request('status','helper-read'))['result']['clarification']['state']=='READ'
    finally:
        if proc.poll() is None:proc.kill();proc.communicate()


def test_second_question_only_after_consumed_and_id_content_immutable(local):
    job,path,q=pending(local)
    with pytest.raises(ci.ClarificationError):ci.submit(path,'question-2','Another factual datum?')
    with pytest.raises(ci.ClarificationError):ci.submit(path,'question-1','Changed text?')
    local[0].handle(answer(q));ci.consume(path,'question-1')
    q2=ci.submit(path,'question-2','Another factual datum?')
    assert q2['state']=='PENDING' and q2['question_sha256']!=q['question_sha256']
    assert local[0].handle(answer(q))['result']['answer_state']=='READ'
    assert local[0].handle(request('results','latest'))['result']['clarification']==q2


@pytest.mark.parametrize('reason',['paused','terminal','blocked','wrong-thread'])
def test_guard_rechecked_after_intent_before_deposit(local,monkeypatch,reason):
    job,path,q=pending(local);svc,adapter,owner,p,db=local
    original=adapter.answer_clarification
    def changed(*args,**kwargs):
        assert ci.journal_get(svc.journal,ANSWER_ID)['state']=='IN_FLIGHT'
        if reason=='paused':db.set_paused(True,'test')
        elif reason=='terminal':db.update_job(job['id'],status='succeeded')
        elif reason=='blocked':owner.phase='blocked'
        else:owner.thread='other'
        return original(*args,**kwargs)
    monkeypatch.setattr(adapter,'answer_clarification',changed)
    with pytest.raises(rb.RemoteBridgeError):svc.handle(answer(q))
    assert ci.journal_get(svc.journal,ANSWER_ID)['state']=='BLOCKED'
    assert not list(path.parent.glob('*.answer.json')) and len(owner.prompts)==1


@pytest.mark.parametrize('value',['   ','x'*8001,'a\x00b','a\x7fb','a\x85b','api_key=fictional-value','apikey_fictional000000000000'])
def test_text_rejected_before_question_file(local,value):
    job,path,q=pending(local)
    with pytest.raises(ci.ClarificationError):ci.submit(path,'invalid-q',value)
    assert not (path.parent/'invalid-q.question.json').exists()


def test_answer_preserves_utf8_and_whitespace_exactly(local):
    job,path,q=pending(local);value='  Revisión B.\n\tDato factual.  '
    result=local[0].handle(answer(q,text=value))['result']
    assert result['answer_sha256']==hashlib.sha256(value.encode('utf-8')).hexdigest()
    assert ci.consume(path,q['question_id'])['answer_text']==value


from test_local_agent_bridge import local as queue_local, enqueue
from test_orchestrator import env


def test_same_queue_primary_job_clarification_keeps_reservation_and_prompt(queue_local):
    x=queue_local;jid=enqueue(x);assert x.db.reserve_next()==jid;x.m.dispatch_queued(jid)
    runtime=x.m.local_bridge;svc=runtime.service
    remote=x.m.queued_remote_job('local-primary',jid)
    job=x.db.job(jid);project=runtime.adapter.validate(runtime.binding)
    path=ci.context_path(project,jid)
    q=ci.submit(path,'local-question','Which existing revision should be used?')
    req=json.loads(svc.journal.lookup(remote['id'])['request_json'])
    req.update(operation='answer_clarification',command_id=ANSWER_ID,idempotency_key=ANSWER_ID,
        payload={'dispatch_id':remote['id'],'question_id':q['question_id'],
        'expected_question_sha256':q['question_sha256'],'answer_id':ANSWER_ID,'answer_text':'Existing revision B.'})
    before=list(x.db.conn().iterdump())
    assert svc.handle(req)['result']['answer_state']=='AVAILABLE'
    assert ci.consume(path,q['question_id'])['answer_text']=='Existing revision B.'
    assert svc.handle(req)['result']['answer_state']=='READ'
    assert list(x.db.conn().iterdump())==before
    assert len(x.db.jobs())==len(x.h.prompts)==1 and {r['job_id'] for r in x.db.reservations()}=={jid}


def test_duplicate_with_stale_missing_intent_observation_reconciles(local,monkeypatch):
    job,path,q=pending(local);svc=local[0]
    assert svc.handle(answer(q))['result']['answer_state']=='AVAILABLE'
    original=ci.journal_get;calls=[]
    def stale(*args):
        calls.append(1)
        return None if len(calls)==1 else original(*args)
    monkeypatch.setattr(ci,'journal_get',stale)
    assert svc.handle(answer(q))['result']['answer_state']=='AVAILABLE'
    assert len(local[2].prompts)==1 and len(list(path.parent.glob('*.answer.json')))==1


def test_lost_ack_remains_provable_after_helper_asks_next_question(local,monkeypatch):
    job,path,q=pending(local);svc,adapter=local[:2];original=adapter.answer_clarification
    def lost(*args,**kwargs):
        original(*args,**kwargs)
        raise OSError('Lost ACK after persisted answer')
    monkeypatch.setattr(adapter,'answer_clarification',lost)
    assert svc.handle(answer(q))['result']['answer_state']=='UNCERTAIN'
    ci.consume(path,q['question_id'])
    q2=ci.submit(path,'question-2','Which existing branch is intended?')
    result=svc.handle(request('results','lost-ack-next-question'))['result']
    assert result['clarification']==q2 and result['clarification']['state']=='PENDING'
    history=result['clarification_answers']
    assert len(history)==1 and history[0]['question_sha256']==q['question_sha256']
    assert history[0]['answer_state']=='READ' and history[0]['answer_id']==ANSWER_ID
    assert 'answer_text' not in history[0] and job['nonce'] not in json.dumps(history)
    assert result['cursor']=='' and result['has_more'] is False


def test_ack_pages_have_independent_bound_context_cursor_and_late_read(local):
    job,path,q=pending(local);svc=local[0];svc.handle(answer(q));ci.consume(path,q['question_id'])
    q2=ci.submit(path,'question-2','Which existing branch is intended?')
    svc.handle(answer(q2,text='Existing branch B.',aid='answer-second-00002'))
    query=lambda cursor:request('results','history-page',payload={'dispatch_id':'cmd1','limit':1,
                                                               'clarification_cursor':cursor})
    first=svc.handle(query(''))['result']
    assert first['clarification_has_more'] and len(first['clarification_answers'])==1
    assert first['cursor']=='' and first['has_more'] is False
    second=svc.handle(query(first['clarification_cursor']))['result']
    assert not second['clarification_has_more'] and second['clarification_cursor']==''
    assert second['clarification_answers'][0]['answer_state']=='AVAILABLE'
    ci.consume(path,q2['question_id'])
    third=svc.handle(query(first['clarification_cursor']))['result']
    assert third['clarification_answers'][0]['answer_state']=='READ'
    invalid=svc.handle(query('clarification:1:'+'a'*64+':1'))['result']
    assert invalid['clarification_history_state']=='UNKNOWN' and not invalid['clarification_answers']
    assert invalid['dispatch_id']=='cmd1' and invalid['technical_status']==third['technical_status']


def test_history_budget_does_not_replace_valid_original_execution_result(local,monkeypatch):
    job,path,q=pending(local);svc,adapter=local[:2];svc.handle(answer(q));original=adapter.observe
    def large(*args,**kwargs):
        result,state=original(*args,**kwargs)
        evidence={'id':'large-capture','kind':'capture','sha256':'a'*64,'content':''}
        result['evidence']=[evidence]
        evidence['content']='x'*(199750-len(rb.canonical(result)))
        return result,state
    monkeypatch.setattr(adapter,'observe',large)
    result=svc.handle(request('results','large-retained'))['result']
    assert result['phase']!='result_exceeds_budget' and result['evidence'][0]['id']=='large-capture'
    assert len(result['evidence'][0]['content'])>199000
    assert not result.get('clarification_answers')
    assert result.get('clarification_history_state','UNKNOWN')=='UNKNOWN'
