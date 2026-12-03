"""A stale decision must not mutate acceptance before rejecting mismatched identity."""
import json
import pytest

from test_orchestrator import env  # noqa: F401
from test_remote_gui_parity import setup, received, rejection
from test_workspace import HDR


def test_mismatched_retained_identity_rejects_before_decision_write(env):
    c,m,t,d,q=setup(env);remote=received(env,m,q);path,data=rejection(c,remote)
    before=m._closures().get(remote['id'])
    primary=env.db.job(q['primary_job_id']);target=json.loads(primary['target_json'])
    target['thread_id']='different-retained-thread'
    env.db.update_job(primary['id'],target_json=json.dumps(target))
    calls=len(t.calls)
    response=c.post(path,data=data,headers=HDR)
    assert response.status_code in (400,409)
    assert m._closures().get(remote['id'])==before
    assert len(t.calls)==calls and not d.launches and not env.herdr.prompts


def test_postdecision_projection_failure_is_reported_as_durable_not_rolled_back(env,monkeypatch):
    c,m,t,d,q=setup(env);remote=received(env,m,q);path,data=rejection(c,remote)
    original=m._sync_queue_job
    def unavailable_projection(job):
        raise ValueError('Injected read projection failure')
    monkeypatch.setattr(m,'_sync_queue_job',unavailable_projection)
    calls=len(t.calls)
    response=c.post(path,data=data,headers=HDR)
    closure=m._closures().get(remote['id'])
    assert closure['acceptance']=='REJECTED'
    assert 'La decisión de revisión quedó registrada' in response.text
    assert 'Los cambios no se han aplicado.' not in response.text
    monkeypatch.setattr(m,'_sync_queue_job',original)
    # Retrying the exact request repairs its projection without a second decision.
    replay=c.post(path,data=data,headers=HDR)
    assert replay.status_code==200 and m._closures().get(remote['id'])==closure
    with m._closures()._connection() as conn:
        assert conn.execute('SELECT count(*) FROM remote_closure_decisions WHERE dispatch_id=?',(remote['id'],)).fetchone()[0]==1
    assert len(t.calls)==calls and not d.launches and not env.herdr.prompts


@pytest.mark.parametrize('field',['machine_id','project_id','agent_id','thread_id','task_id','dispatch_id'])
def test_remote_record_identity_mismatch_cannot_reject_a_different_retained_identity(env,field):
    c,m,t,d,q=setup(env);remote=received(env,m,q);path,data=rejection(c,remote)
    before=m._closures().get(remote['id'])
    changed=m.store.job(remote['id']);changed['identity'][field]='unrelated-identity'
    with m.store.connect() as conn:
        m.store.put_job(changed,conn)
    calls=len(t.calls)
    response=c.post(path,data=data,headers=HDR)
    assert response.status_code in (400,409)
    assert m._closures().get(remote['id'])==before
    assert len(t.calls)==calls and not d.launches and not env.herdr.prompts
