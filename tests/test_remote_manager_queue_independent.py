"""Independent primary queue integration checks; no model/network/process."""
from concurrent.futures import ThreadPoolExecutor
import threading
from orchestrator.db import DB
from test_remote_machines import manager,ready,job_payload


def queued(manager):
    manager.bind_queue(DB(manager.cfg.data_dir/'primary.sqlite'))
    ready(manager)
    item=manager.enqueue('machine',job_payload(),'enqueue-key-00001','owner')
    jid=item['primary_job_id']
    assert manager.db.reserve_next()==jid
    manager.dispatch_queued(jid)
    remote=next(x for x in manager.list_jobs('machine') if not x['id'].startswith('queued-'))
    return jid,remote


def test_technical_success_keeps_primary_reservation_until_explicit_acceptance(manager):
    jid,remote=queued(manager)
    manager.refresh_job('machine',remote['id'],'owner')
    assert manager.db.job(jid)['status']=='blocked'
    assert any(x['job_id']==jid for x in manager.db.reservations())
    closure=manager._closures().get(remote['id'])
    manager.accept_job('machine',remote['id'],closure['revision'],'owner','Reviewed evidence')
    assert manager.db.job(jid)['status']=='succeeded'
    assert not any(x['job_id']==jid for x in manager.db.reservations())


def test_new_receipt_invalidates_primary_success_for_dependencies(manager):
    jid,remote=queued(manager)
    manager.refresh_job('machine',remote['id'],'owner')
    closure=manager._closures().get(remote['id'])
    manager.accept_job('machine',remote['id'],closure['revision'],'owner','Reviewed evidence')
    manager.transport.sequence=2
    manager.transport.state='running'
    manager.refresh_job('machine',remote['id'],'owner')
    assert not manager._closures().dependencies_ready([remote['id']],'demo')
    assert manager.db.job(jid)['status']!='succeeded'


def test_unknown_dispatch_recovery_does_not_resend(manager):
    manager.bind_queue(DB(manager.cfg.data_dir/'primary.sqlite'))
    ready(manager)
    item=manager.enqueue('machine',job_payload(),'enqueue-key-00001','owner')
    jid=item['primary_job_id'];assert manager.db.reserve_next()==jid
    manager.transport.drop=True
    manager.dispatch_queued(jid)
    assert manager.db.job(jid)['status']=='uncertain'
    assert any(x['job_id']==jid for x in manager.db.reservations())
    manager.transport.drop=False
    manager.dispatch_queued(jid)
    manager.dispatch_queued(jid)
    assert len([x for x in manager.transport.calls if x['operation']=='dispatch'])==1
    assert manager.db.job(jid)['attempts']==1


def test_two_queue_recovery_calls_claim_only_one_send_attempt(manager):
    manager.bind_queue(DB(manager.cfg.data_dir/'primary.sqlite'))
    ready(manager)
    item=manager.enqueue('machine',job_payload(),'enqueue-key-00001','owner')
    jid=item['primary_job_id'];assert manager.db.reserve_next()==jid
    both=threading.Barrier(2)
    original=manager.db.job
    caller=threading.local()
    def job(job_id):
        value=original(job_id)
        # Force both callers to read the initial state before the serialized
        # claim. Never block inside the transaction being tested.
        if job_id==jid and getattr(caller,'wait_before_claim',False):
            assert not manager.db.conn().in_transaction
            caller.wait_before_claim=False
            both.wait(5)
        return value
    manager.db.job=job
    def run(_):
        caller.wait_before_claim=True
        return manager.dispatch_queued(jid)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(run,range(2)))
    assert len([x for x in manager.transport.calls if x['operation']=='dispatch'])==1
    assert manager.db.job(jid)['attempts']==1


def test_primary_dependency_gate_checks_current_closure_even_before_projection_sync(manager):
    jid,remote=queued(manager)
    manager.refresh_job('machine',remote['id'],'owner')
    closure=manager._closures().get(remote['id'])
    manager.accept_job('machine',remote['id'],closure['revision'],'owner','Reviewed evidence')
    primary=manager.db.job(jid)
    assert manager.db.dependency_succeeded(primary)
    with manager.db.tx() as c:
        tid=manager.db.create_task(c,project_id='demo',origin='adhoc',created_by='owner',rev={
            'title':'Dependent','agent_id':'worker','instructions':'Next step','criteria':['Verified'],
            'depends_on':[primary['task_id']], 'target':{'mode':'managed'}})
        dependent,_=manager.db.create_job(dedup_key='dependent',project_id='demo',agent_id='worker',
            title='Dependent',instructions='Next step',criteria=['Verified'],created_by='owner',
            task_id=tid,task_revision=1,c=c)
        assert manager.db._deps_pending(c,manager.db.job(dependent))==[]
    # Simulate closure write followed by a crash before projection sync.
    updated={**closure['receipt'],'receipt_id':'new-proof','sequence':2,'technical_status':'running'}
    manager._closures().record_receipt(closure['identity'],updated)
    assert manager.db.job(jid)['status']=='succeeded'  # stale historical projection deliberately preserved here
    assert not manager.db.dependency_succeeded(manager.db.job(jid))
    assert manager.db._deps_pending(manager.db.conn(),manager.db.job(dependent))==[primary['task_id']]
    assert manager.db.reserve_next() is None
    assert len([x for x in manager.transport.calls if x['operation']=='dispatch'])==1


def test_missing_completion_guard_fails_closed_for_remote_but_preserves_local_rule(manager):
    jid,remote=queued(manager)
    manager.refresh_job('machine',remote['id'],'owner')
    closure=manager._closures().get(remote['id'])
    manager.accept_job('machine',remote['id'],closure['revision'],'owner','Reviewed evidence')
    assert manager.db.dependency_succeeded(manager.db.job(jid))
    manager.db.remote_completion_valid=None
    assert not manager.db.dependency_succeeded(manager.db.job(jid))
    local,_=manager.db.create_job(dedup_key='local-success',project_id='demo',agent_id='worker',
        title='Local',instructions='Work',criteria=['Done'],created_by='owner')
    manager.db.update_job(local,status='succeeded')
    assert manager.db.dependency_succeeded(manager.db.job(local))
