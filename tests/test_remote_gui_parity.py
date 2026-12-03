"""Remote GUI parity, with disposable stores and an inert transport only."""
import json
import sqlite3

import pytest
from starlette.testclient import TestClient

from orchestrator.remote_machines import RemoteMachineManager
from orchestrator.web import create_app
from test_orchestrator import env  # noqa: F401
from test_remote_web import Forms, fields
from test_remote_web_service import BridgeFixture
from test_workspace import HDR, InertDispatcher


def setup(env):
    transport, dispatcher = BridgeFixture(), InertDispatcher()
    manager = RemoteMachineManager(env.cfg, transport=transport, secret_provider=lambda _: b'fixture-key-not-real-1234567890123')
    client = TestClient(create_app(env.cfg, env.db, dispatcher, env.herdr, b'q'*32, remotes=manager), client=('127.0.0.1',5000))
    machine = manager.register({'id':'vm','label':'Inert fixture','address':'vm.tailtest.ts.net','port':9444,
                               'projects':['demo'],'agents':{'demo':['a1']}}, 'register-fixture-12345','qa')
    machine = manager.verify('vm',machine['revision'],'qa','verify-fixture-12345')
    manager.action('vm','activate',machine['revision'],'activate-fixture-12345','qa')
    payload={'project_id':'demo','agent_id':'a1','thread_id':'thread-existing','title':'Retained fixture',
             'instructions':'Retained instructions <script>not executed</script>',
             'criteria':['Retained criterion <one>','Second criterion'], 'dependencies':[]}
    job=manager.enqueue('vm',payload,'enqueue-fixture-12345','qa')
    return client, manager, transport, dispatcher, job


def received(env, manager, queued):
    assert env.db.reserve_next()==queued['primary_job_id']
    manager.dispatch_queued(queued['primary_job_id'])
    remote=manager.list_jobs('vm')[0]
    manager.refresh_job('vm',remote['id'],'qa')
    return manager.list_jobs('vm')[0]


def rejection(client, remote):
    page=client.get('/machines/vm/jobs',headers=HDR)
    path='/machines/vm/jobs/'+remote['id']+'/reject'
    return path, {**fields(page,'/reject'),'evidence':'The retained evidence does not meet the criterion.','confirm_reject':'yes'}


@pytest.mark.parametrize('dispatched',[False,True])
def test_saved_request_exact_navigation_and_readonly_wait(env,dispatched):
    c,m,t,d,q=setup(env)
    if dispatched:
        received(env,m,q)
    else:
        env.db.set_paused(True,'fixture')
    before=list(env.db.conn().iterdump()); calls=len(t.calls)
    page=c.get('/machines/vm/jobs',headers=HDR)
    assert page.status_code==200
    assert 'Retained instructions &lt;script&gt;not executed&lt;/script&gt;' in page.text
    assert 'Retained criterion &lt;one&gt;' in page.text and 'Second criterion' in page.text
    assert '<script>not executed</script>' not in page.text
    jid,tid=q['primary_job_id'],q['identity']['task_id']
    for anchor in ('primary-job-'+jid, 'task-'+tid):
        assert page.text.count('id="'+anchor+'"')==1
    response=c.get('/jobs/'+jid,headers=HDR,follow_redirects=False)
    assert response.status_code==303 and response.headers['location']=='/machines/vm/jobs/'+jid
    direct=c.get(response.headers['location'],headers=HDR)
    assert direct.status_code == 200 and direct.text.count('id="ticket-summary"') == 1
    assert '?detail=1"' in direct.text and 'id="remote-job-form"' not in direct.text
    task=c.get('/tasks/'+tid,headers=HDR,follow_redirects=False)
    assert task.status_code==200 and 'id="task-schedules"' in task.text and 'Retained fixture' in task.text
    assert '/diagnostics/jobs/'+jid in page.text
    assert 'Estado y motivos de espera conservados' in page.text
    assert ('Los nuevos despachos están pausados.' in page.text) is not dispatched
    assert 'No consulta al ejecutor ni a un modelo' in page.text
    assert list(env.db.conn().iterdump())==before and len(t.calls)==calls
    assert not d.launches and not env.herdr.prompts


def test_task_anchor_is_unique_with_multiple_occurrences(env):
    c,m,t,d,q=setup(env)
    first=env.db.job(q['primary_job_id'])
    second,_=env.db.create_job(dedup_key='same-task-next-occurrence',project_id='demo',agent_id='a1',title='Second occurrence',
        instructions='Same task, distinct occurrence',criteria=['Second occurrence criterion'],created_by='qa',
        target=json.loads(first['target_json']),task_id=first['task_id'],task_revision=first['task_revision'])
    page=c.get('/machines/vm/jobs',headers=HDR)
    assert page.text.count('id="task-'+first['task_id']+'"')==1
    assert page.text.count('id="primary-job-'+second+'"')==1
    assert page.text.count('id="primary-job-'+first['id']+'"')==1


def test_operator_can_reject_then_explicitly_accept_exact_receipt(env):
    c,m,t,d,q=setup(env); remote=received(env,m,q); calls=len(t.calls)
    path,data=rejection(c,remote)
    rejected=c.post(path,data=data,headers=HDR)
    assert rejected.status_code==200 and 'Rechazo registrado por' in rejected.text
    closure=m._closures().get(remote['id'])
    assert closure['acceptance']=='REJECTED' and closure['technical_status']=='succeeded'
    assert not closure['dependency_satisfied'] and closure['acceptance_note']==data['evidence']
    assert 'deshace trabajos ya enviados' in rejected.text
    assert not any(f['action'].endswith('/reject') for f in Forms(rejected.text).forms)
    accepted=c.post(path.removesuffix('reject')+'accept',headers=HDR,
                    data={**fields(rejected,'/accept'),'evidence':'Reviewed the same receipt and resolved the objection.','confirm_accept':'yes'})
    assert accepted.status_code==200 and m._closures().dependencies_ready([remote['id']],'demo')
    assert len(t.calls)==calls and not env.herdr.prompts and not d.launches


def test_withdrawal_preserves_history_and_successors_and_replay_is_idempotent(env):
    c,m,t,d,q=setup(env); remote=received(env,m,q)
    current=m._closures().get(remote['id']); m.accept_job('vm',remote['id'],current['revision'],'qa','Initial synthetic review')
    payload={k:remote[k] for k in ('title','instructions','criteria','dependencies')}
    payload.update(project_id='demo',agent_id='a1',thread_id='thread-existing')
    successor=m.enqueue('vm',payload,'successor-fixture-12345','qa')
    assert env.db.reserve_next()==successor['primary_job_id']
    held=[tuple(x) for x in env.db.reservations()]; next_before=dict(env.db.job(successor['primary_job_id']))
    calls=len(t.calls); path,data=rejection(c,remote)
    first=c.post(path,data=data,headers=HDR,follow_redirects=False)
    assert first.status_code==303 and first.headers['location'].endswith('#job-'+remote['id'])
    closure=m._closures().get(remote['id']); assert closure['acceptance']=='REJECTED'
    assert not m._closures().dependencies_ready([remote['id']],'demo')
    assert not env.db.dependency_succeeded(env.db.job(q['primary_job_id']))
    assert [tuple(x) for x in env.db.reservations()]==held
    assert dict(env.db.job(successor['primary_job_id']))==next_before
    replay=c.post(path,data=data,headers=HDR,follow_redirects=False)
    assert replay.status_code==303 and m._closures().get(remote['id'])==closure
    with m._closures()._connection() as conn:
        assert conn.execute('select count(*) from remote_closure_decisions where dispatch_id=?',(remote['id'],)).fetchone()[0]==2
    stale=c.post(path,data={**data,'evidence':'Different stale decision'},headers=HDR)
    assert stale.status_code==409 and 'Different stale decision' in stale.text
    assert m._closures().get(remote['id'])==closure and len(t.calls)==calls
    assert not env.herdr.prompts and not d.launches


@pytest.mark.parametrize('change,status',[
    ({'confirm_reject':''},400), ({'evidence':''},400), ({'evidence':'x'*4001},400),
    ({'revision':'not-a-revision'},400), ({'csrf':'invalid'},403),
    ({'confirm_reject':'','confirm_accept':'yes'},400),
])
def test_rejection_requires_own_confirmation_evidence_revision_and_csrf(env,change,status):
    c,m,t,d,q=setup(env); remote=received(env,m,q); path,data=rejection(c,remote)
    before=m._closures().get(remote['id']);calls=len(t.calls)
    response=c.post(path,data={**data,**change},headers=HDR)
    assert response.status_code==status and m._closures().get(remote['id'])==before
    assert len(t.calls)==calls and not d.launches and not env.herdr.prompts


def test_rejection_rejects_cross_machine_and_corrupt_receipt(env):
    c,m,t,d,q=setup(env); remote=received(env,m,q); path,data=rejection(c,remote)
    m.register({'id':'other','label':'Other inert fixture','address':'other.tailtest.ts.net','port':9444,
                'projects':['demo'],'agents':{'demo':['a1']}},'register-other-fixture','qa')
    before=m._closures().get(remote['id']); calls=len(t.calls)
    assert c.post(path.replace('/vm/','/other/'),data=data,headers=HDR).status_code==404
    assert m._closures().get(remote['id'])==before
    with sqlite3.connect(m._closures().path) as conn:
        conn.execute("UPDATE remote_closure_receipts SET body='{}' WHERE dispatch_id=?",(remote['id'],))
    page=c.get('/machines/vm/jobs',headers=HDR)
    assert not any(f['action'].endswith('/reject') for f in Forms(page.text).forms)
    assert c.post(path,data=data,headers=HDR).status_code==400
    assert m._closures().get(remote['id'])['acceptance']=='NOT_REVIEWED'
    assert len(t.calls)==calls and not d.launches and not env.herdr.prompts


def test_task_navigation_resolves_before_first_scheduled_occurrence(env):
    from orchestrator.timing import Spec
    c,m,t,d,q=setup(env)
    payload={k:q[k] for k in ('title','instructions','criteria','dependencies')}
    payload.update(project_id='demo',agent_id='a1',thread_id='thread-existing')
    schedule=m.schedule('vm',payload,Spec('once','UTC',m.clock()+3600),False,'paused-schedule-fixture','qa')
    page=c.get('/machines/vm/jobs',headers=HDR)
    assert page.status_code==200
    tid=schedule['task_id']; sid=schedule['id']
    assert not env.db.rows('SELECT * FROM jobs WHERE task_id=?',(tid,))
    assert page.text.count('id="task-'+tid+'"')==1
    assert page.text.count('id="schedule-'+sid+'"')==1
    task = c.get('/tasks/'+tid,headers=HDR,follow_redirects=False)
    assert task.status_code == 200 and '/schedules/'+sid in task.text
    assert c.get('/schedules/'+sid,headers=HDR,follow_redirects=False).headers['location']=='/machines/vm/jobs#schedule-'+sid
    assert c.get('/schedules/'+sid+'/clone',headers=HDR,follow_redirects=False).headers['location']=='/machines/vm/schedules/'+sid+'/clone'


def test_durable_rejection_reports_projection_failure_without_claiming_rollback(env,monkeypatch):
    c,m,t,d,q=setup(env); remote=received(env,m,q); path,data=rejection(c,remote)
    sync=m._sync_queue_job
    def broken_projection(job):
        raise ValueError('Synthetic unreadable queue result')
    monkeypatch.setattr(m,'_sync_queue_job',broken_projection)
    response=c.post(path,data=data,headers=HDR)
    assert response.status_code==503 and 'La decisión de revisión quedó registrada' in response.text
    assert 'Los cambios no se han aplicado' not in response.text and 'Borrador de rechazo no aplicado' not in response.text
    before=m._closures().get(remote['id'])
    assert before['acceptance']=='REJECTED' and before['technical_status']=='succeeded'
    calls=len(t.calls)
    monkeypatch.setattr(m,'_sync_queue_job',sync)
    assert c.post(path,data=data,headers=HDR).status_code==200
    assert m._closures().get(remote['id'])==before and len(t.calls)==calls
    with m._closures()._connection() as conn:
        assert conn.execute('select count(*) from remote_closure_decisions where dispatch_id=?',(remote['id'],)).fetchone()[0]==1


def test_known_primary_identity_mismatch_prevents_decision(env):
    c,m,t,d,q=setup(env); remote=received(env,m,q); path,data=rejection(c,remote)
    before=m._closures().get(remote['id']); calls=len(t.calls)
    target=json.loads(env.db.job(q['primary_job_id'])['target_json']); target['thread_id']='different-thread'
    env.db.update_job(q['primary_job_id'],target_json=json.dumps(target))
    response=c.post(path,data=data,headers=HDR)
    assert response.status_code==400 and 'no se registró la decisión' in response.text
    assert m._closures().get(remote['id'])==before and len(t.calls)==calls


@pytest.mark.parametrize('execution',[{}, {'state':'running'}, {'state':'finished','turn_released':True}, []])
def test_incomplete_execution_metadata_never_asserts_finished_turn(env,execution):
    c,m,t,d,q=setup(env); remote=received(env,m,q)
    env.db.update_job(q['primary_job_id'],result_json=json.dumps({'execution':execution}))
    before=list(env.db.conn().iterdump()); calls=len(t.calls)
    page=c.get('/machines/vm/jobs',headers=HDR)
    assert page.status_code==200 and 'resultado de cola' in page.text
    assert 'Ejecución terminada; turno libre.' not in page.text
    assert list(env.db.conn().iterdump())==before and len(t.calls)==calls


def test_linked_nonobject_target_does_not_break_wait_projection(env):
    c,m,t,d,q=setup(env); remote=received(env,m,q)
    env.db.update_job(q['primary_job_id'],target_json='[]')
    before=list(env.db.conn().iterdump()); calls=len(t.calls)
    page=c.get('/machines/vm/jobs',headers=HDR)
    assert page.status_code==200 and 'Retained instructions' in page.text
    assert 'No se puede interpretar el diagnóstico conservado' in page.text
    assert list(env.db.conn().iterdump())==before and len(t.calls)==calls


def test_foreign_closure_identity_is_not_projected_as_this_job_acceptance(env):
    c,m,t,d,q=setup(env); remote=received(env,m,q)
    closure=m._closures().get(remote['id']);m.accept_job('vm',remote['id'],closure['revision'],'qa','Synthetic review')
    with m.store.connect() as conn:
        value=m.store.job(remote['id'],conn); value['identity']['project_id']='different-project';m.store.put_job(value,conn)
    page=c.get('/machines/vm/jobs',headers=HDR)
    assert page.status_code==200 and 'remote_closures' in page.text
    assert 'Aceptación registrada' not in page.text and 'Puede desbloquear dependencias:</strong> sí' not in page.text
