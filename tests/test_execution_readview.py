"""Read-view containment only; original receipt/decision bytes remain authoritative."""
import json
import pytest
from orchestrator import presentation,execution_projection,scheduling
from test_orchestrator import env
from test_workspace import AT,HDR,client,job,schedule,accepted

RAW=['[]','null','true','7','"PRIVATE_EXECUTION_MARKER"','{PRIVATE_EXECUTION_MARKER',b'\xffPRIVATE_EXECUTION_MARKER']

@pytest.mark.parametrize('field,status',[('result_json','succeeded'),('decision_json','needs_decision'),('decision_json','resuming')])
@pytest.mark.parametrize('raw',RAW)
def test_unreadable_object_cannot_break_workspace_or_details_or_mutate(env,field,status,raw):
    bad=job(env,'bad',status=status,**{field:raw});good=job(env,'good',title='Healthy fixture')
    c,d=client(env);before=list(env.db.conn().iterdump())
    for path in ('/tasks','/tasks?view=list','/agenda','/',f"/tasks/{bad['task_id']}",f"/jobs/{bad['id']}"):
        response=c.get(path,headers=HDR)
        assert response.status_code==200,(path,response.text)
        assert 'interpretable' in response.text
        assert 'PRIVATE_EXECUTION_MARKER' not in response.text
        if path.startswith('/tasks') and path.count('/')==1: assert 'Healthy fixture' in response.text
        if path.startswith('/jobs/'):
            assert 'action="/jobs/'+bad['id']+'/decide"' not in response.text
            if field=='result_json': assert '<h2>Recibo no interpretable</h2>' in response.text
    assert list(env.db.conn().iterdump())==before and not d.wakes and not d.launches and not env.herdr.prompts


def test_bad_receipt_is_not_success_or_absence_and_filters_remain_local(env):
    bad=job(env,'bad',status='succeeded',title='Corrupt receipt',result_json='[]')
    good=job(env,'good',status='succeeded',title='Valid receipt',result_json=accepted())
    snap=presentation.snapshot(env.db,env.cfg,{},AT)
    by={t['id']:t for t in snap['cards']}
    assert by[bad['task_id']]['column']=='review'
    assert by[good['task_id']]['column']=='done'
    assert [j['id'] for j in snap['unreadable_executions']]==[bad['id']]
    snap=presentation.snapshot(env.db,env.cfg,{'q':'Valid receipt'},AT)
    assert not snap['unreadable_executions'] and len(snap['cards'])==1


def test_old_uncertain_execution_remains_visible_behind_new_unreadable_result(env):
    old=job(env,'old',status='uncertain')
    new=job(env,'new',status='succeeded',task_id=old['task_id'],result_json='[]')
    snap=presentation.snapshot(env.db,env.cfg,{},AT)
    card=snap['cards'][0]
    assert card['column']=='blocked' and card['job']['id']==old['id'] and card['last_job']['id']==new['id']
    assert snap['metrics']['uncertain']==1


def test_valid_decision_and_absence_are_not_classified_as_corruption(env):
    absent=job(env,'absent',status='needs_decision')
    valid=job(env,'valid',status='needs_decision',decision_json=json.dumps({'kind':'no_result','question':'Review synthetic receipt','choices':['keep_waiting'],'interrupt_id':'synthetic'}))
    c,d=client(env);snap=presentation.snapshot(env.db,env.cfg,{},AT)
    assert not snap['unreadable_executions']
    assert 'opciones aún no están registradas' in c.get(f"/jobs/{absent['id']}",headers=HDR).text
    html=c.get(f"/jobs/{valid['id']}",headers=HDR).text
    assert 'action="/jobs/'+valid['id']+'/decide"' in html and 'name="csrf"' in html
    assert not d.wakes


def test_schedule_history_keeps_bad_receipt_unknown_and_linked(env):
    s=schedule(env,key='s');scheduling.Scheduler(env.db).tick(AT+3600)
    j=env.db.one('SELECT j.* FROM jobs j JOIN occurrences o ON o.job_id=j.id WHERE o.schedule_id=?',(s['id'],))
    env.db.update_job(j['id'],status='succeeded',result_json='{PRIVATE_EXECUTION_MARKER')
    before=list(env.db.conn().iterdump());c,d=client(env)
    html=c.get(f"/schedules/{s['id']}",headers=HDR)
    assert html.status_code==200 and 'Recibo no interpretable' in html.text
    assert f'/jobs/{j["id"]}' in html.text and 'PRIVATE_EXECUTION_MARKER' not in html.text
    assert list(env.db.conn().iterdump())==before and not d.wakes


def test_unknown_receipt_does_not_bypass_existing_acceptance_gate(env):
    j=job(env,'required',status='succeeded',result_json='[]')
    env.db.conn().execute('UPDATE task_revisions SET acceptance_required=1 WHERE task_id=?',(j['task_id'],))
    c,d=client(env);before=list(env.db.conn().iterdump())
    r=c.get(f"/jobs/{j['id']}",headers=HDR)
    assert r.status_code==200 and 'Recibo no interpretable' in r.text
    assert 'data-acceptance-state="unavailable"' in r.text
    assert 'name="checked_criteria"' not in r.text
    assert not env.db.dependency_succeeded(env.db.job(j['id']))
    assert list(env.db.conn().iterdump())==before and not d.wakes


def test_unknown_metadata_keeps_remote_redirect_and_auth_guards(env):
    j=job(env,'remote',result_json='[]',decision_json='[]')
    env.db.update_job(j['id'],target_json=json.dumps({'mode':'remote_machine','machine_id':'linux'}))
    c,d=client(env);before=list(env.db.conn().iterdump())
    assert c.get(f"/jobs/{j['id']}",headers=HDR,follow_redirects=False).status_code==303
    assert c.get(f"/jobs/{j['id']}").status_code!=200
    assert list(env.db.conn().iterdump())==before and not d.wakes


def test_helper_does_not_rewrite_dictionary_or_treat_null_json_as_absence():
    assert execution_projection.read_object(None)==({},False)
    assert execution_projection.read_object('')==({},False)
    assert execution_projection.read_object('null')==({},True)
    assert execution_projection.read_object('{}')==({},False)
    assert execution_projection.read_object('{"a":1}')==({'a':1},False)
    assert execution_projection.read_object('['*1100+'0'+']'*1100)==({},True)


def test_unhashable_receipt_does_not_revalidate_a_previous_review(env,tmp_path):
    from test_orchestrator import submit
    from test_execution_view import setup
    from test_reviews import evidence,run,obs
    from orchestrator.execution_view import job_view
    jid,_=submit(env);evidence(env,jid);original=env.db.job(jid)['result_json']
    store,reviewer,d,c=setup(env,tmp_path);run(reviewer,jid,'jev',obs('met','met'))
    env.db.update_job(jid,result_json=b'\xffPRIVATE_EXECUTION_MARKER')
    before=(list(env.db.conn().iterdump()),list(store.conn().iterdump()))
    view=job_view(env.db,store,env.db.job(jid))
    assert view['review']['category']=='unverified'
    assert c.get(f'/jobs/{jid}',headers=HDR).status_code==200
    assert before==(list(env.db.conn().iterdump()),list(store.conn().iterdump()))
    env.db.update_job(jid,result_json=original)
    assert job_view(env.db,store,env.db.job(jid))['review']['category']=='available'
    assert not d.wakes


def test_extreme_json_nesting_with_acceptance_fails_closed_without_crashing_reads(env):
    j=job(env,'deep',status='succeeded',result_json='['*1100+'0'+']'*1100)
    env.db.conn().execute('UPDATE task_revisions SET acceptance_required=1 WHERE task_id=?',(j['task_id'],))
    c,d=client(env);before=list(env.db.conn().iterdump())
    for path in ('/tasks',f"/jobs/{j['id']}",f"/tasks/{j['task_id']}"):
        response=c.get(path,headers=HDR)
        assert response.status_code==200 and 'interpretable' in response.text
    assert not env.db.dependency_succeeded(env.db.job(j['id']))
    assert list(env.db.conn().iterdump())==before and not d.wakes


def test_recorded_resolution_keeps_uncertain_intent_when_decision_becomes_unreadable(env):
    pending={'kind':'uncertain_send','interrupt_id':'uncertain','choices':['confirm_sent'],'question':'Confirm'}
    j=job(env,'resuming',status='needs_decision',decision_json=json.dumps(pending))
    env.db.set_intent(j['id'],'send_prompt','uncertain',{})
    assert env.db.record_decision(decision_id='already-recorded-choice',job_id=j['id'],interrupt_id='uncertain',choice='confirm_sent',by='qa')=='ok'
    env.db.update_job(j['id'],decision_json='[]')
    before=list(env.db.conn().iterdump())
    snap=presentation.snapshot(env.db,env.cfg,{},AT)
    assert snap['cards'][0]['column']=='blocked' and snap['metrics']['uncertain']==1
    assert env.db.job(j['id'])['status']=='resuming'
    assert list(env.db.conn().iterdump())==before


@pytest.mark.parametrize('original',[None,''])
def test_empty_blob_receipt_cannot_reuse_absent_receipt_review_identity(env,tmp_path,original):
    from test_orchestrator import submit
    from test_execution_view import setup
    from test_reviews import run,obs
    from orchestrator.execution_view import job_view
    jid,_=submit(env);env.db.update_job(jid,result_json=original)
    store,reviewer,d,c=setup(env,tmp_path);run(reviewer,jid,'jev',obs('unknown','unknown'))
    assert job_view(env.db,store,env.db.job(jid))['review']['freshness']=='current'
    env.db.update_job(jid,result_json=b'')
    before=(list(env.db.conn().iterdump()),list(store.conn().iterdump()))
    v=job_view(env.db,store,env.db.job(jid))
    assert v['review']['category']=='unverified' and v['review']['freshness']=='unverified'
    assert v['phases'][2]['state']=='Recibo no interpretable'
    assert before==(list(env.db.conn().iterdump()),list(store.conn().iterdump()))
    assert not d.wakes


def test_strict_view_identity_check_and_receipt_share_a_read_snapshot(env,tmp_path,monkeypatch):
    from test_orchestrator import submit
    from test_execution_view import setup
    from test_reviews import run,obs
    from orchestrator.db import DB
    from orchestrator.execution_view import job_view
    jid,_=submit(env);store,reviewer,d,c=setup(env,tmp_path);run(reviewer,jid,'jev',obs('unknown','unknown'))
    second=DB(env.db.path);original=env.db.job
    def job_with_concurrent_change(key):
        row=original(key)
        second.update_job(jid,result_json=b'')
        return row
    monkeypatch.setattr(env.db,'job',job_with_concurrent_change)
    # The snapshot has a valid absent receipt before the concurrent write; the
    # next projection sees the BLOB and cannot use its normalized empty hash.
    before=dict(original(jid));view=job_view(env.db,store,before)
    assert view['review']['freshness']=='current'
    monkeypatch.setattr(env.db,'job',original)
    assert job_view(env.db,store,original(jid))['review']['category']=='unverified'
