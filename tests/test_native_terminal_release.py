"""Native terminal proof frees occupancy, never delivery acceptance.
Real SQLite and inert RPC; no host endpoints or product data.
"""
import json
import pytest
from test_orchestrator import env
from test_native_executor_independent import native_queue, one_criterion_turn


def submit(x,key='native-ordinary-request-001'):
    return x.m.enqueue('local-primary',dict(project_id='aio',agent_id='codex',thread_id='native-thread',
        title='Ordinary native task',instructions='Authorized fixture',criteria=['Bound result']),key,'owner')['primary_job_id']


def complete(x):
    x.m.git_execution_test=None
    jid=submit(x);assert x.db.reserve_next()==jid
    x.m.dispatch_queued(jid);remote=x.m.queued_remote_job('local-primary',jid)
    x.rpc.turn_value=one_criterion_turn();x.m.refresh_job('local-primary',remote['id'],'owner')
    return jid,remote


def test_ordinary_native_completion_releases_only_execution_without_acceptance(native_queue):
    x=native_queue;jid,remote=complete(x)
    assert x.db.job(jid)['status']=='succeeded'
    assert not x.db.reservations()
    execution=json.loads(x.db.job(jid)['result_json'])['execution']
    assert execution['policy']=='native_execution' and execution['turn_released']
    closure=x.m._closures().get(remote['id'])
    assert closure['acceptance']=='NOT_REVIEWED' and not closure['dependency_satisfied']
    assert not x.db.dependency_succeeded(x.db.job(jid)) and not x.m.queue_completion_valid(x.db.job(jid))
    nextid=submit(x,'next-native-ordinary-001');assert x.db.reserve_next()==nextid
    held=[tuple(r) for r in x.db.reservations()]
    x.m.refresh_job('local-primary',remote['id'],'owner');x.m.dispatch_queued(jid)
    assert [tuple(r) for r in x.db.reservations()]==held and len(x.rpc.starts)==1
    listed=next(r for r in x.m.list_jobs('local-primary') if r['id']==remote['id'])
    assert listed['queue_execution']==execution


def test_restart_reconciles_retained_native_terminal_without_another_send(native_queue,monkeypatch):
    x=native_queue;x.m.git_execution_test=None;jid=submit(x);assert x.db.reserve_next()==jid;x.m.dispatch_queued(jid);r=x.m.queued_remote_job('local-primary',jid)
    sync=x.m._sync_queue_job;monkeypatch.setattr(x.m,'_sync_queue_job',lambda value:None)
    x.rpc.turn_value=one_criterion_turn();x.m.refresh_job('local-primary',r['id'],'owner');assert x.db.reservations()
    monkeypatch.setattr(x.m,'_sync_queue_job',sync);before=len(x.rpc.reads);x.m.refresh_due()
    assert x.db.job(jid)['status']=='succeeded' and not x.db.reservations()
    assert len(x.rpc.reads)==before and len(x.rpc.starts)==1


@pytest.mark.parametrize('state',['working','lost_ack'])
def test_nonterminal_or_unknown_native_send_keeps_reservations(native_queue,state):
    x=native_queue;x.m.git_execution_test=None
    if state=='lost_ack':x.rpc.start_error=OSError('ACK lost')
    jid=submit(x);assert x.db.reserve_next()==jid;x.m.dispatch_queued(jid);r=x.m.queued_remote_job('local-primary',jid)
    x.m.refresh_job('local-primary',r['id'],'owner')
    assert x.db.reservations() and not json.loads(x.db.job(jid)['result_json'] or '{}').get('execution')
    x.m.dispatch_queued(jid);assert len(x.rpc.starts)==1

from copy import deepcopy
from types import SimpleNamespace
from orchestrator.remote_machines import native_terminal_receipt
from test_remote_machines import manager,ready,job_payload


def terminal_envelope():
    return {'source':'native_agent_report','thread_id':'123abc-thread',
            'turn_id':'turn-original','turn_status':'completed','report':{'acceptance':'NOT_REVIEWED'}}


@pytest.mark.parametrize('change',['backend','phase','source','thread','turn','status','kind','id','invalid_json'])
def test_terminal_label_or_uncorrelated_evidence_is_not_enough(change):
    body=terminal_envelope();item={'kind':'result','id':'native:turn-original','content':json.dumps(body)}
    remote={'backend':'codex','result':{'phase':'validated_native_report'},'identity':{'thread_id':'123abc-thread'}}
    if change=='backend':remote['backend']='herdr'
    elif change=='phase':remote['result']['phase']='native_turn_running'
    elif change=='source':body['source']='untrusted_text'
    elif change=='thread':body['thread_id']='different-thread'
    elif change=='turn':body['turn_id']=''
    elif change=='status':body['turn_status']='inProgress'
    elif change=='kind':item['kind']='capture'
    elif change=='id':item['id']='native:another-turn'
    item['content']='{}broken' if change=='invalid_json' else json.dumps(body)
    assert not native_terminal_receipt(remote,{'evidence':[item]})


def test_remote_native_http_receipt_frees_queue_but_dependencies_stay_unaccepted(manager,env):
    import hashlib
    manager.bind_queue(env.db);manager.transport.backend='codex';ready(manager)
    original=manager.transport.call
    def call(machine,request,secret):
        response=original(machine,request,secret)
        if request['operation']=='results':
            content=json.dumps(terminal_envelope());response['result'].update(phase='validated_native_report',evidence=[{'kind':'result','id':'native:turn-original','content':content,'sha256':hashlib.sha256(content.encode()).hexdigest()}])
        return response
    manager.transport.call=call
    submitted=manager.enqueue('machine',job_payload(),'native-remote-request-001','owner');jid=submitted['primary_job_id'];assert env.db.reserve_next()==jid
    manager.dispatch_queued(jid);remote=manager.queued_remote_job('machine',jid);manager.refresh_job('machine',remote['id'],'owner')
    assert env.db.job(jid)['status']=='succeeded' and not env.db.reservations()
    closure=manager._closures().get(remote['id']);assert closure['acceptance']=='NOT_REVIEWED' and not closure['dependency_satisfied']
    assert not env.db.dependency_succeeded(env.db.job(jid))
    nextid=manager.enqueue('machine',job_payload(),'native-remote-next-0001','owner')['primary_job_id'];assert env.db.reserve_next()==nextid
    held=[tuple(r) for r in env.db.reservations()]
    manager.refresh_due();manager.dispatch_queued(jid)
    assert [tuple(r) for r in env.db.reservations()]==held
    assert len([r for r in manager.transport.calls if r['operation']=='dispatch'])==1
    closure=manager._closures().get(remote['id']);manager.accept_job('machine',remote['id'],closure['revision'],'owner','Explicit independent review')
    assert env.db.dependency_succeeded(env.db.job(jid)) and [tuple(r) for r in env.db.reservations()]==held


def test_corrupt_retained_receipt_cannot_release_native_owner(native_queue,monkeypatch):
    import sqlite3
    x=native_queue;x.m.git_execution_test=None;jid=submit(x);assert x.db.reserve_next()==jid;x.m.dispatch_queued(jid);r=x.m.queued_remote_job('local-primary',jid)
    sync=x.m._sync_queue_job;monkeypatch.setattr(x.m,'_sync_queue_job',lambda value:None);x.rpc.turn_value=one_criterion_turn();x.m.refresh_job('local-primary',r['id'],'owner')
    with sqlite3.connect(x.cfg.data_dir/'remote-closure.sqlite') as c:c.execute("update remote_closure_receipts set body='{}'")
    monkeypatch.setattr(x.m,'_sync_queue_job',sync);sync(x.m.store.job(r['id']))
    assert x.db.reservations() and not json.loads(x.db.job(jid)['result_json'] or '{}').get('execution')
