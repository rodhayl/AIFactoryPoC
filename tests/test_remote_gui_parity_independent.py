"""Independent focused parity probes. Temporary SQLite and inert transport only."""
import json
from urllib.parse import urlsplit

import pytest

from orchestrator.timing import Spec
from test_orchestrator import env  # noqa: F401
from test_remote_gui_parity import setup, received, rejection
from test_workspace import HDR


def schedule(m):
    return m.schedule('vm', {'project_id':'demo','agent_id':'a1','thread_id':'thread-existing',
        'title':'Paused independent schedule','instructions':'Retained schedule instructions',
        'criteria':['Retained schedule criterion'],'dependencies':[]},
        Spec('once','UTC',2000000000),False,'independent-schedule-0001','qa')


def test_clone_redirect_keeps_path_outside_fragment(env):
    c,m,t,d,q=setup(env)
    s=schedule(m); before=list(env.db.conn().iterdump()); calls=len(t.calls)
    r=c.get('/schedules/'+s['id']+'/clone',headers=HDR,follow_redirects=False)
    assert r.status_code==303
    location=urlsplit(r.headers['location'])
    assert location.path=='/machines/vm/schedules/'+s['id']+'/clone'
    assert not location.fragment
    assert list(env.db.conn().iterdump())==before and len(t.calls)==calls


def test_task_anchor_exists_for_remote_schedule_before_first_occurrence(env):
    c,m,t,d,q=setup(env)
    s=schedule(m); calls=len(t.calls)
    assert not env.db.rows('SELECT * FROM jobs WHERE task_id=?',(s['task_id'],))
    r=c.get('/tasks/'+s['task_id'],headers=HDR,follow_redirects=False)
    location=urlsplit(r.headers['location'])
    page=c.get(location.path,headers=HDR)
    assert page.status_code==200 and location.fragment
    assert page.text.count('id="'+location.fragment+'"')==1
    assert len(t.calls)==calls and not d.launches and not env.herdr.prompts


def test_git_finished_rejection_preserves_execution_and_successor_turn(env):
    c,m,t,d,q=setup(env)
    m.git_execution_test=lambda job,target:'git_authorized_work'
    remote=received(env,m,q)
    before=json.loads(env.db.job(q['primary_job_id'])['result_json'])['execution']
    assert before['state']=='finished' and before['turn_released']
    close=m._closures().get(remote['id']);m.accept_job('vm',remote['id'],close['revision'],'qa','Initial test acceptance')
    successor=m.enqueue('vm',{'project_id':'demo','agent_id':'a1','thread_id':'thread-existing',
        'title':'Independent successor','instructions':'No native execution','criteria':['inert'],'dependencies':[]},
        'independent-successor-0001','qa')
    assert env.db.reserve_next()==successor['primary_job_id']
    held=[dict(r) for r in env.db.reservations()]
    successor_before=dict(env.db.job(successor['primary_job_id']));calls=len(t.calls)
    path,data=rejection(c,remote)
    response=c.post(path,data=data,headers=HDR)
    assert response.status_code==200
    job=env.db.job(q['primary_job_id']);after=json.loads(job['result_json'])
    assert job['status']=='succeeded' and after['execution']==before
    assert after['acceptance']=='REJECTED' and after['ok'] is False
    assert not env.db.dependency_succeeded(job)
    assert [dict(r) for r in env.db.reservations()]==held
    assert dict(env.db.job(successor['primary_job_id']))==successor_before
    assert len(t.calls)==calls and not env.herdr.prompts and not d.launches


def test_git_finished_rejected_header_is_not_pending_review(env):
    c,m,t,d,q=setup(env)
    m.git_execution_test=lambda job,target:'git_authorized_work'
    remote=received(env,m,q);path,data=rejection(c,remote)
    response=c.post(path,data=data,headers=HDR)
    assert response.status_code==200
    assert '<strong>Ejecución terminada; turno libre.</strong> Entrega pendiente de revisión' not in response.text
    assert 'Rechazo registrado por' in response.text


def test_rejection_stale_newer_receipt_keeps_old_revision_and_escaped_draft(env):
    c,m,t,d,q=setup(env);remote=received(env,m,q);path,data=rejection(c,remote)
    closure=m._closures();old=closure.get(remote['id'])
    newer=dict(old['receipt'],receipt_id='independent-newer-receipt',sequence=2,summary='New evidence after open form')
    current=closure.record_receipt(old['identity'],newer)
    calls=len(t.calls)
    response=c.post(path,data={**data,'evidence':'<script>independent-reject-draft</script>'},headers=HDR)
    assert response.status_code==409 and closure.get(remote['id'])==current
    assert '&lt;script&gt;independent-reject-draft&lt;/script&gt;' in response.text
    assert '<script>independent-reject-draft</script>' not in response.text
    assert len(t.calls)==calls and not d.launches and not env.herdr.prompts


@pytest.mark.parametrize('headers',[dict(HDR, **{'tailscale-user-login':'foreign@example.com'}),dict(HDR,origin='https://foreign.example')])
def test_rejection_rejects_foreign_identity_or_origin_before_effect(env,headers):
    c,m,t,d,q=setup(env);remote=received(env,m,q);path,data=rejection(c,remote)
    before=m._closures().get(remote['id']);calls=len(t.calls)
    response=c.post(path,data=data,headers=headers)
    assert response.status_code==403 and m._closures().get(remote['id'])==before
    assert len(t.calls)==calls and not d.launches and not env.herdr.prompts
