"""Workflow UI contracts using real routes/stores with synthetic inert transports."""
import json
import pytest
from starlette.testclient import TestClient
from orchestrator.execution_view import job_view
from orchestrator.web import create_app
from orchestrator.reviews import compact, profile_from_fields
from test_orchestrator import env, submit
from test_workspace import InertDispatcher, schedule, job, HDR, AT
from test_reviews import configured, evidence, run, response, obs


def setup(env, tmp_path):
    store, reviewer = configured(env, tmp_path, lambda *a: response('met', 'met'), True)
    dispatcher = InertDispatcher()
    client = TestClient(create_app(env.cfg, env.db, dispatcher, env.herdr, b'x'*32, reviewer=reviewer),
                        client=('127.0.0.1',8000))
    return store, reviewer, dispatcher, client


@pytest.mark.parametrize('status', ['queued','reserved','preparing','waiting_agent','blocked','sending','running',
                                    'uncertain','needs_decision','resuming','error','succeeded','failed','cancelled'])
def test_every_execution_state_has_independent_facts_and_existing_destination(env, tmp_path, status):
    jid,_=submit(env); store,reviewer,dispatch,c=setup(env,tmp_path)
    env.db.update_job(jid,status=status,blocked_reason='Read the actual permission' if status=='blocked' else None)
    if status=='needs_decision':
        env.db.update_job(jid,decision_json=compact({'kind':'no_result','question':'No receipt','choices':['keep_waiting','mark_failed'],'interrupt_id':'test'}))
    before=(list(env.db.conn().iterdump()),list(store.conn().iterdump()))
    view=job_view(env.db,store,env.db.job(jid))
    assert [p['key'] for p in view['phases']]==['request','execution','result','evaluation']
    assert view['review']['category']=='pending'
    response_=c.get(f'/jobs/{jid}',headers=HDR)
    assert response_.status_code==200
    html=response_.text
    assert 'data-component-workflow' in html and 'data-component="next-step"' in html
    assert 'manual y opcional' in html and 'el mismo contenido se reutiliza' in html
    for p in view['phases']:
        if p['href'].split('#')[0]==f'/jobs/{jid}': assert f'id="{p["href"].split("#")[1]}"' in html
    assert f'id="{view["action"]["href"].split("#")[1]}"' in html
    assert before==(list(env.db.conn().iterdump()),list(store.conn().iterdump()))
    assert not dispatch.wakes and not dispatch.launches and not env.herdr.prompts


@pytest.mark.parametrize('capture,state,warning',[('waiting','running','en curso'),('timeout','succeeded','incompleta'),
                                                 ('read_error','succeeded','incompleta'),('settled','succeeded',None)])
def test_receipt_and_capture_never_finish_execution_or_accept_it(env,tmp_path,capture,state,warning):
    jid,_=submit(env);evidence(env,jid,status=state);store,*_=setup(env,tmp_path)
    env.db.set_intent(jid,'send_prompt','done',{'final_output_capture':{'state':capture}})
    v=job_view(env.db,store,env.db.job(jid))
    assert v['status']==state and v['phases'][2]['state']=='Comprobación técnica superada'
    if warning: assert any(warning in a for a in v['alerts'])
    else: assert not v['alerts']
    if capture=='waiting': assert v['action']['href'].endswith('#output') and not v['terminal']


def test_real_evaluation_is_not_hidden_by_newer_simulation_or_profile_change(env,tmp_path):
    jid,_=submit(env);evidence(env,jid);store,reviewer,_,c=setup(env,tmp_path)
    real=run(reviewer,jid,'jev',obs('met','met'));simulation=run(reviewer,jid,observations=obs('met','met'))
    p=store.profile('jev');p.pop('revision');p.update(provider='openai',mode='completion',model='fake',api_base='https://api.openai.com/v1')
    store.save_profile(profile_from_fields(p),1)
    v=job_view(env.db,store,env.db.job(jid))
    assert v['review']['review']['id']==real and v['review']['simulation']['id']==simulation
    assert v['review']['provider']=='Jev' and v['review']['profile_changed']
    assert v['review']['label']=='Completa según revisión'
    html=c.get(f'/jobs/{jid}/reviews',headers=HDR).text
    assert html.index('id="review-history"')<html.index('id="review-prepare"')
    assert 'distintos' in html and 'evitar llamadas duplicadas' in html
    env.db.update_job(jid,status='failed')
    v=job_view(env.db,store,env.db.job(jid))
    assert v['review']['category']=='stale' and v['phases'][3]['state']=='Desactualizada'


def test_uncertain_cancelled_and_resuming_do_not_offer_unsafe_decisions(env,tmp_path):
    jid,_=submit(env);store,_,_,c=setup(env,tmp_path)
    old={'kind':'uncertain_send','question':'Old decision','choices':['resend'],'interrupt_id':'old'}
    env.db.update_job(jid,status='resuming',decision_json=compact(old))
    html=c.get(f'/jobs/{jid}',headers=HDR).text
    assert f'action="/jobs/{jid}/decide"' not in html
    env.db.update_job(jid,status='cancelled',sent_at=123)
    env.db.set_intent(jid,'send_prompt','uncertain',{})
    v=job_view(env.db,store,env.db.job(jid))
    assert 'Concilia' in v['next_step'] and 'no ejecutada' not in v['next_step']


def test_queue_pause_is_visible_and_not_a_guaranteed_start(env,tmp_path):
    jid,_=submit(env);store,*_=setup(env,tmp_path);env.db.set_paused(True,'test')
    v=job_view(env.db,store,env.db.job(jid));assert 'pausados' in v['next_step']


def test_finished_schedule_and_newer_task_do_not_hide_active_old_execution(env,tmp_path):
    s=schedule(env);j=job(env,'active-old',status='running',task_id=s['task_id'])
    # An occurrence relation is needed to show this exact schedule's execution.
    env.db.conn().execute("INSERT INTO occurrences(id,schedule_id,schedule_revision,task_id,task_revision,scheduled_for,local_label,status,job_id,created_at) VALUES ('occ',?,1,?,1,?,'local','queued',?,?)",(s['id'],s['task_id'],AT,j['id'],AT))
    env.db.update_job(j['id'],occurrence_id='occ')
    env.db.conn().execute("UPDATE schedules SET state='finished',next_fire_utc=NULL WHERE id=?",(s['id'],))
    store,_,dispatch,c=setup(env,tmp_path)
    before=(list(env.db.conn().iterdump()),list(store.conn().iterdump()))
    html=c.get(f'/schedules/{s["id"]}',headers=HDR).text
    assert f'data-job-id="{j["id"]}"' in html and 'En ejecución' in html and 'Sin próximos disparos' in html
    assert before==(list(env.db.conn().iterdump()),list(store.conn().iterdump()))
    assert not dispatch.wakes


def test_warning_and_history_text_is_escaped_in_every_workflow_page(env,tmp_path):
    jid,_=submit(env);evidence(env,jid);store,reviewer,_,c=setup(env,tmp_path)
    run(reviewer,jid,'jev',obs('met','met'))
    env.db.update_job(jid,blocked_reason='<script>bad()</script>',status='blocked')
    for path in (f'/jobs/{jid}',f'/tasks/{env.db.job(jid)["task_id"]}',f'/jobs/{jid}/reviews'):
        html=c.get(path,headers=HDR).text
        assert 'data-component-workflow' in html and '<script>bad()' not in html


@pytest.mark.parametrize('raw', ['null', '[]', '5', '"bad"'])
def test_non_object_receipt_keeps_execution_accessible(env,tmp_path,raw):
    jid,_=submit(env);env.db.update_job(jid,status='running',result_json=raw)
    store,_,_,c=setup(env,tmp_path)
    v=job_view(env.db,store,env.db.job(jid))
    assert v['phases'][2]['state']=='Recibo no interpretable'
    r=c.get(f'/jobs/{jid}',headers=HDR)
    assert r.status_code==200 and 'formato interpretable' in r.text


@pytest.mark.parametrize('detail', [None, [], 'bad', {'final_output_capture': []}, {'final_output_capture': 'bad'}])
def test_non_object_capture_metadata_keeps_original_intent_and_access(env,tmp_path,detail):
    jid,_=submit(env);env.db.update_job(jid,status='running')
    env.db.conn().execute("UPDATE intents SET detail_json=? WHERE job_id=? AND kind='send_prompt'",(compact(detail),jid))
    store,_,_,c=setup(env,tmp_path)
    before=list(env.db.conn().iterdump())
    r=c.get(f'/jobs/{jid}',headers=HDR)
    assert r.status_code==200 and 'metadatos de captura' in r.text
    assert before==list(env.db.conn().iterdump())


@pytest.mark.parametrize('field,value', [('progress',['complete']),('provider',{})])
def test_malformed_historical_review_cannot_break_execution(env,tmp_path,field,value):
    jid,_=submit(env);evidence(env,jid);store,reviewer,_,c=setup(env,tmp_path)
    rid=run(reviewer,jid,'jev',obs('met','met'))
    saved=store.history(jid)[0]['result']
    if field=='provider':saved['audit']['provider']=value
    else:saved[field]=value
    store.conn().execute('UPDATE reviews SET result=? WHERE id=?',(compact(saved),rid))
    before=(list(env.db.conn().iterdump()),list(store.conn().iterdump()))
    view=job_view(env.db,store,env.db.job(jid));assert view['review']['label']=='Evaluación no interpretable'
    assert c.get(f'/jobs/{jid}',headers=HDR).status_code==200
    assert before==(list(env.db.conn().iterdump()),list(store.conn().iterdump()))


def test_decision_state_before_options_does_not_link_missing_panel(env,tmp_path):
    jid,_=submit(env);env.db.update_job(jid,status='needs_decision',decision_json=None)
    store,_,_,c=setup(env,tmp_path);view=job_view(env.db,store,env.db.job(jid))
    assert view['action']['href'].endswith('#wait-explanation')
    assert 'aún no están registradas' in view['next_step']
    assert 'id="wait-explanation"' in c.get(f'/jobs/{jid}',headers=HDR).text
