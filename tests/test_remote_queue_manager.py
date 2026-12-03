"""Remote tasks reuse the established queue and schedule records."""
import json

import pytest
from orchestrator import scheduling
from orchestrator.remote_machines import RemoteMachineError
from orchestrator.timing import Spec
from test_orchestrator import env
from test_remote_machines import manager, ready, job_payload


def bound(manager,env):
    wakes=[]
    manager.bind_queue(env.db,lambda:wakes.append(True))
    ready(manager)
    return wakes


def test_enqueue_persists_only_in_existing_queue_and_no_immediate_network(manager,env):
    wakes=bound(manager,env)
    result=manager.enqueue('machine',job_payload(),'queue-submit-key-01','owner')
    assert result['status']=='queued' and result['primary_job_id']
    main=env.db.job(result['primary_job_id'])
    assert json.loads(main['target_json'])['mode']=='remote_machine'
    assert env.db.task(main['task_id'])
    assert not [x for x in manager.transport.calls if x['operation']=='dispatch']
    assert manager.list_jobs('machine')[0]['id']=='queued-'+main['id']
    assert wakes
    assert manager.enqueue('machine',job_payload(),'queue-submit-key-01','owner')['primary_job_id']==main['id']
    assert len(env.db.jobs())==1
    with pytest.raises(RemoteMachineError,match='diferentes|otro'):
        manager.enqueue('machine',job_payload(title='Changed'),'queue-submit-key-01','owner')


def test_queue_send_only_once_and_technical_success_keeps_reservation_until_accept(manager,env):
    bound(manager,env)
    pending=manager.enqueue('machine',job_payload(),'queue-submit-key-01','owner')
    jid=env.db.reserve_next();assert jid==pending['primary_job_id']
    manager.dispatch_queued(jid)
    assert env.db.job(jid)['status']=='running'
    remote=manager.list_jobs('machine')[0]
    assert remote['primary_job_id']==jid and remote['identity']['task_id']==env.db.job(jid)['task_id']
    manager.dispatch_queued(jid)
    assert len([x for x in manager.transport.calls if x['operation']=='dispatch'])==1
    manager.refresh_job('machine',remote['id'],'owner')
    assert env.db.job(jid)['status']=='blocked' and env.db.reservations()
    closure=manager._closures().get(remote['id'])
    manager.accept_job('machine',remote['id'],closure['revision'],'owner','He comprobado evidencia y criterio')
    assert env.db.job(jid)['status']=='succeeded' and not env.db.reservations()
    assert manager.queue_completion_valid(env.db.job(jid))


def test_scheduling_materializes_same_jobs_once_and_reuses_gate(manager,env):
    bound(manager,env)
    manager.clock=lambda:990
    spec=Spec('interval','UTC',1000,1600,interval_s=300)
    item=manager.schedule('machine',job_payload(),spec,True,'schedule-key-00001','owner')
    assert item['state']=='active' and env.db.one('SELECT id FROM schedules')[0]==item['id']
    assert not env.db.jobs()
    clock=scheduling.Scheduler(env.db)
    assert clock.tick(1000)['queued']==1
    assert clock.tick(1000)['queued']==0
    jid=env.db.reserve_next();manager.dispatch_queued(jid)
    assert clock.tick(1300)['queued']==1
    assert env.db.reserve_next() is None  # same destination still reserved
    remote=next(x for x in manager.list_jobs('machine') if not x['id'].startswith('queued-'))
    manager.refresh_job('machine',remote['id'],'owner')
    assert env.db.reserve_next() is None  # technical success is not acceptance
    closure=manager._closures().get(remote['id'])
    manager.accept_job('machine',remote['id'],closure['revision'],'owner','Resultado comprobado')
    next_jid=env.db.reserve_next();assert next_jid and next_jid!=jid
    manager.dispatch_queued(next_jid)
    assert len([x for x in manager.transport.calls if x['operation']=='dispatch'])==2


def test_schedule_pause_resume_cas_and_replay_payload_conflict(manager,env):
    bound(manager,env)
    manager.clock=lambda:990
    spec=Spec('once','UTC',1100)
    item=manager.schedule('machine',job_payload(),spec,False,'schedule-key-00001','owner')
    assert item['state']=='paused'
    current=manager.schedule_action('machine',item['id'],'resume',item['revision'],'owner')
    assert current['state']=='active' and current['revision']==item['revision']+1
    with pytest.raises(RemoteMachineError,match='cambió'):
        manager.schedule_action('machine',item['id'],'pause',item['revision'],'owner')
    assert manager.schedule_action('machine',item['id'],'pause',current['revision'],'owner')['state']=='paused'
    with pytest.raises(RemoteMachineError):
        manager.schedule('machine',job_payload(),Spec('once','UTC',1200),False,'schedule-key-00001','owner')
    assert len(env.db.rows('SELECT * FROM schedules'))==1


def test_queue_recovery_unknown_never_resends(manager,env):
    bound(manager,env)
    pending=manager.enqueue('machine',job_payload(),'queue-submit-key-01','owner')
    jid=env.db.reserve_next()
    manager.transport.drop=True
    manager.dispatch_queued(jid)
    assert env.db.job(jid)['status']=='uncertain'
    manager.transport.drop=False
    manager.dispatch_queued(jid)
    assert env.db.job(jid)['status']=='uncertain'
    assert len([x for x in manager.transport.calls if x['operation']=='dispatch'])==1
    remote=manager.list_jobs('machine')[0]
    manager.refresh_job('machine',remote['id'],'owner')
    assert env.db.job(jid)['status']=='blocked'  # result arrived, operator review pending


def test_queue_submission_requires_binding_no_alternative_sender(manager,env):
    ready(manager)
    with pytest.raises(RemoteMachineError,match='cola principal'):
        manager.enqueue('machine',job_payload(),'queue-submit-key-01','owner')
    assert not [x for x in manager.transport.calls if x['operation']=='dispatch']
