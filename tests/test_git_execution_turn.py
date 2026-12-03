"""Git/SQLite fixtures only: execution occupancy is not delivery acceptance."""
import json
import sqlite3

import pytest
from orchestrator.bridge_manager import BridgeManager
from orchestrator.remote_machines import RemoteMachineManager
from test_remote_git import channel,remote_manager,enable,add,request,tick,exported,ledger,action


def sent(x):
    enable(x);add(x,request());tick(x)
    jid=x.db.reserve_next();assert jid
    x.remote.dispatch_queued(jid)
    return jid,next(j for j in x.remote.list_jobs('machine') if not j['id'].startswith('queued-'))


@pytest.mark.parametrize('technical',['succeeded','failed'])
def test_terminal_result_releases_own_turn_without_acceptance(channel,technical):
    x=channel;jid,r=sent(x);x.remote.transport.state=technical
    x.remote.refresh_job('machine',r['id'],'owner');c=x.remote._closures().get(r['id'])
    j=x.db.job(jid);result=json.loads(j['result_json'])
    assert j['status']==technical and j['finished_at'] is not None
    assert not x.db.reservations() and not result['ok']
    assert result['execution']['receipt_sha256']==c['receipt_sha256']
    assert c['integrity'] and c['acceptance']=='NOT_REVIEWED' and not c['dependency_satisfied']
    assert not x.remote.queue_completion_valid(j) and not x.db.dependency_succeeded(j)
    assert x.db.intent(jid,'send_prompt')['state']=='done'
    tick(x);v=exported(x)
    assert v['execution']['turn_released'] and v['acceptance']=='NOT_REVIEWED'
    assert 'entrega pendiente de revisión' in v['execution_detail']


def test_independent_can_reserve_dependent_cannot_and_late_receipts_never_release_next(channel):
    x=channel;jid,r=sent(x);x.remote.refresh_job('machine',r['id'],'owner')
    primary=x.db.job(jid)
    with x.db.tx() as c:
        tid=x.db.create_task(c,project_id='demo',origin='adhoc',created_by='owner',rev={
            'title':'Dependent','agent_id':'worker','instructions':'Next','criteria':['Checked'],
            'depends_on':[primary['task_id']],'target':{'mode':'managed'}})
        dependent,_=x.db.create_job(dedup_key='dependent',project_id='demo',agent_id='worker',title='Dependent',
            instructions='Next',criteria=['Checked'],created_by='owner',task_id=tid,task_revision=1,c=c)
    assert x.db.reserve_next() is None
    add(x,request('qa2'));tick(x);next_jid=x.db.reserve_next();assert next_jid and next_jid!=dependent
    held=[tuple(z) for z in x.db.reservations()];assert all(z['job_id']==next_jid for z in x.db.reservations())
    original_finish=json.loads(x.db.job(jid)['result_json'])['execution']
    x.remote.transport.sequence=2;x.remote.transport.state='running';x.remote.refresh_job('machine',r['id'],'owner')
    assert x.db.job(jid)['status']=='succeeded' and not x.db.dependency_succeeded(x.db.job(jid))
    x.remote.transport.sequence=3;x.remote.transport.state='succeeded';x.remote.refresh_job('machine',r['id'],'owner')
    c=x.remote._closures().get(r['id']);x.remote.accept_job('machine',r['id'],c['revision'],'owner','Legitimate later review')
    assert x.db.dependency_succeeded(x.db.job(jid))
    assert json.loads(x.db.job(jid)['result_json'])['execution']==original_finish
    assert [tuple(z) for z in x.db.reservations()]==held
    x.remote.dispatch_queued(jid)
    assert len([v for v in x.remote.transport.calls if v['operation']=='dispatch'])==1


@pytest.mark.parametrize('state',['unknown','running','blocked','capture_only','error','wrong_identity','missing_ledger','wrong_scope'])
def test_insufficient_or_uncertain_evidence_never_releases(channel,state):
    x=channel;jid,r=sent(x)
    original=x.remote.transport.call
    def call(*a):
        v=original(*a)
        if a[1]['operation']=='results':
            if state in ('unknown','running','blocked'):v['result']['technical_status']=state
            if state=='capture_only':v['result']['evidence'][0]['kind']='capture'
            if state=='wrong_identity':v['result']['dispatch_id']='another-dispatch'
        return v
    x.remote.transport.call=call
    if state=='error':x.remote.transport.drop=True
    if state=='missing_ledger':
        (x.work/'.git'/x.b.state_directory/'state.json').rename(x.work/'retained-ledger.json')
    if state=='wrong_scope':
        from dataclasses import replace
        x.m.remote_channels['demo']=replace(x.b,scope='coding')
    x.remote.refresh_job('machine',r['id'],'owner')
    assert any(v['job_id']==jid for v in x.db.reservations())
    assert not json.loads(x.db.job(jid)['result_json'] or '{}').get('execution')
    assert not x.db.dependency_succeeded(x.db.job(jid))


def test_corrupt_native_receipt_and_failed_without_receipt_hold_turn(channel,monkeypatch):
    x=channel;jid,r=sent(x)
    sync=x.remote._sync_queue_job;monkeypatch.setattr(x.remote,'_sync_queue_job',lambda v:None)
    x.remote.refresh_job('machine',r['id'],'owner')
    with sqlite3.connect(x.remote.cfg.data_dir/'remote-closure.sqlite') as c:
        c.execute("update remote_closure_receipts set body='{}'")
    monkeypatch.setattr(x.remote,'_sync_queue_job',sync)
    value=x.remote.store.job(r['id']);sync(value)
    value['status']='failed';sync(value)
    assert any(v['job_id']==jid for v in x.db.reservations())
    assert not json.loads(x.db.job(jid)['result_json']).get('execution')


def test_restart_reconciles_retained_result_without_network_then_preserves_successor(channel,monkeypatch):
    x=channel;jid,r=sent(x);sync=x.remote._sync_queue_job
    monkeypatch.setattr(x.remote,'_sync_queue_job',lambda v:None)
    x.remote.refresh_job('machine',r['id'],'owner') # native receipt persisted, projection response lost
    assert x.db.reservations();x.m.close()
    recovered=RemoteMachineManager(x.remote.cfg,transport=x.remote.transport,secret_provider=lambda _:b'x'*32,clock=x.remote.clock)
    recovered.bind_queue(x.db);m=BridgeManager(x.db,x.cfg,remotes=recovered,clock=lambda:x.clock[0]);x.m=m;x.remote=recovered
    before=len(recovered.transport.calls);recovered.refresh_due();assert len(recovered.transport.calls)==before
    assert x.db.job(jid)['status']=='succeeded' and not x.db.reservations()
    add(x,request('qa2'));tick(x);second=x.db.reserve_next();held=[tuple(v) for v in x.db.reservations()]
    assert second and second!=jid
    events=len(x.db.rows('select * from events'))
    for _ in range(2):recovered.refresh_due();recovered.dispatch_queued(jid)
    assert len(x.db.rows('select * from events'))==events
    assert [tuple(v) for v in x.db.reservations()]==held
    assert len([v for v in recovered.transport.calls if v['operation']=='dispatch'])==1


def test_stop_pause_and_scope_still_gate_next_test_after_completion(channel):
    x=channel;jid,r=sent(x);action(x,'disable')
    x.remote.refresh_job('machine',r['id'],'owner');assert not x.db.reservations()
    assert x.remote._closures().get(r['id'])['acceptance']=='NOT_REVIEWED'
    action(x,'enable');add(x,request('qa2'));tick(x)
    stop=x.work/'.git'/x.b.state_directory/'STOP';stop.write_text('operator stop')
    assert x.db.reserve_next() is None
    stop.unlink();x.db.set_paused(True,'owner');assert x.db.reserve_next() is None
