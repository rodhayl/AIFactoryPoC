"""Read-only degradation of corrupt retained schedule arithmetic, not data repair."""
from __future__ import annotations

import json
import re

import pytest

from orchestrator import presentation, schedule_projection, scheduling
from orchestrator.timing import Spec
from test_orchestrator import env  # noqa: F401
from test_workspace import AT, HDR, accepted, client, job, schedule

SECRET = 'SECRET_SCHEDULE_JSON_NOT_FOR_RENDER'


def damaged_specs():
    valid = json.loads(Spec('interval', 'Europe/Madrid', AT+3600, interval_s=86400).to_json())
    return ['{'+SECRET, '[]', 'null', json.dumps(SECRET), json.dumps(True),
            *[json.dumps({**valid, **changes}) for changes in (
                {'kind': SECRET}, {'tz': SECRET}, {'start_utc': SECRET}, {'start_utc': float('nan')},
                {'start_utc': 1e100}, {'grace_s': True}, {'grace_s': -1}, {'interval_s': 0},
                {'interval_s': []}, {'times': SECRET}, {'weekdays': [True]},
                {'kind': 'daily', 'times': ['not-a-time']})]]


def corrupt(env, raw):
    bad = schedule(env, key='bad', title='Damaged schedule fixture')
    good = schedule(env, key='good', title='Healthy schedule fixture')
    env.db.conn().execute('UPDATE schedules SET spec_json=? WHERE id=?', (raw,bad['id']))
    return bad,good


@pytest.mark.parametrize('raw', damaged_specs())
def test_corrupt_spec_is_explicit_unknown_without_breaking_other_pages_or_writes(env, raw, monkeypatch):
    bad,good = corrupt(env,raw)
    def forbidden(*args,**kwargs):
        raise AssertionError('GET must not call Herdr')
    for name in ('agent_get','agent_list','agent_prompt','agent_read','workspace_create','conversation_of'):
        monkeypatch.setattr(env.herdr,name,forbidden)
    c,dispatch = client(env)
    before = list(env.db.conn().iterdump())
    for path in ('/schedules','/tasks','/tasks?view=list','/agenda'):
        response = c.get(path,headers=HDR)
        assert response.status_code == 200, (path,response.text)
        assert 'Healthy schedule fixture' in response.text and bad['id'] in response.text
        assert 'interpretable' in response.text and SECRET not in response.text
    for path in (f"/schedules/{bad['id']}",f"/tasks/{bad['task_id']}"):
        response = c.get(path,headers=HDR)
        assert response.status_code == 200 and 'interpretable' in response.text
        assert SECRET not in response.text
    response = c.get(f"/schedules/{bad['id']}/edit",headers=HDR)
    assert response.status_code == 409 and 'valores sustituidos' in response.text
    assert 'name="kind"' not in response.text
    assert c.get(f"/schedules/{good['id']}",headers=HDR).status_code == 200
    assert c.get(f"/schedules/{good['id']}/edit",headers=HDR).status_code == 200
    assert list(env.db.conn().iterdump()) == before and not dispatch.wakes and not dispatch.launches


def test_agenda_keeps_recorded_occurrences_and_healthy_plans_without_inventing_bad_future(env):
    bad = schedule(env,key='bad');good = schedule(env,key='good')
    scheduling.Scheduler(env.db).tick(AT+3600)
    env.db.conn().execute("UPDATE schedules SET spec_json='[]' WHERE id=?",(bad['id'],))
    before=list(env.db.conn().iterdump())
    snap=presentation.snapshot(env.db,env.cfg,{},AT)
    agenda=presentation.agenda(env.db,snap['cards'],snap['schedules'],{},AT,'Europe/Madrid')
    assert any(e['kind']=='recorded' and e['schedule_id']==bad['id'] for e in agenda['entries'])
    # Tomorrow still has the healthy recurring plan, but no prediction for unknown timing.
    tomorrow=presentation.agenda(env.db,snap['cards'],snap['schedules'],{},AT+86400,'Europe/Madrid')
    assert any(e['kind']=='planned' and e['schedule_id']==good['id'] for e in tomorrow['entries'])
    assert not any(e['kind']=='planned' and e['schedule_id']==bad['id'] for e in tomorrow['entries'])
    assert [s['id'] for s in snap['unreadable_schedules']]==[bad['id']]
    assert list(env.db.conn().iterdump())==before


def test_unknown_timing_does_not_turn_last_success_into_finished_task(env):
    bad,good=corrupt(env,'[]')
    job(env,'done',status='succeeded',task_id=bad['task_id'],result_json=accepted())
    env.db.conn().execute("UPDATE schedules SET state='finished',next_fire_utc=NULL WHERE id=?",(bad['id'],))
    snap=presentation.snapshot(env.db,env.cfg,{},AT)
    card=next(t for t in snap['cards'] if t['id']==bad['task_id'])
    assert card['column']=='review'
    assert card['schedules'][0]['spec'] is None


def test_unknown_timing_does_not_hide_active_or_uncertain_job(env):
    bad,_=corrupt(env,'[]')
    running=job(env,'active',status='uncertain',task_id=bad['task_id'])
    snap=presentation.snapshot(env.db,env.cfg,{},AT)
    card=next(t for t in snap['cards'] if t['id']==bad['task_id'])
    assert card['column']=='blocked' and card['job']['id']==running['id']


def test_fallback_exposes_no_default_edit_resume_skip_and_keeps_pause_csrf(env):
    bad,_=corrupt(env,'[]')
    c,dispatch=client(env)
    path=f"/schedules/{bad['id']}"
    html=c.get(path,headers=HDR).text
    assert '/action/pause' in html
    assert '/action/resume' not in html and '/action/skip' not in html
    assert f'href="{path}/edit"' not in html
    assert 'name="kind"' not in html and 'name="target_mode"' not in html
    before=list(env.db.conn().iterdump())
    assert c.post(path+'/action/pause',headers=HDR,data={'csrf':'wrong'}).status_code==403
    assert list(env.db.conn().iterdump())==before
    token=re.search(r'name="csrf" value="([^"]+)"',html).group(1)
    response=c.post(path+'/action/pause',headers=HDR,data={'csrf':token},follow_redirects=False)
    assert response.status_code==303
    row=env.db.one('SELECT * FROM schedules WHERE id=?',(bad['id'],))
    assert row['state']=='paused' and row['spec_json']=='[]'
    assert not env.db.jobs() and not dispatch.wakes and not env.herdr.prompts
    assert '/action/pause' not in c.get(path,headers=HDR).text


def test_fallback_retains_occurrence_links_and_escapes_text_without_raw_spec_or_event_message(env):
    bad=schedule(env,key='bad',title='<script>title-not-code</script>')
    scheduling.Scheduler(env.db).tick(AT+3600)
    occurrence=env.db.one('SELECT * FROM occurrences WHERE schedule_id=?',(bad['id'],))
    env.db.conn().execute('UPDATE schedules SET spec_json=? WHERE id=?',('{'+SECRET,bad['id']))
    env.db.event(None,'schedule_error',SECRET,schedule_id=bad['id'])
    c,_=client(env);html=c.get(f"/schedules/{bad['id']}",headers=HDR).text
    assert SECRET not in html and '<script>title-not-code' not in html
    assert '&lt;script&gt;title-not-code' in html
    assert occurrence['id'] in html and f"/jobs/{occurrence['job_id']}" in html
    assert 'schedule_error' in html


def test_filtering_does_not_report_unrelated_unreadable_schedule(env):
    bad,good=corrupt(env,'[]')
    snap=presentation.snapshot(env.db,env.cfg,{'q':'Healthy schedule fixture'},AT)
    assert len(snap['cards'])==1 and snap['cards'][0]['id']==good['task_id']
    assert snap['unreadable_schedules']==[]
    c,_=client(env)
    html=c.get('/tasks?q=Healthy',headers=HDR).text
    assert bad['id'] not in html and 'horarios no interpretables' not in html


@pytest.mark.parametrize('kind', ['once','interval','daily'])
def test_valid_specs_keep_exact_arithmetic_without_new_form_limits(kind):
    spec=Spec(kind,'Europe/Madrid',AT+1,interval_s=60 if kind=='interval' else None,
              times=('09:00','18:00') if kind=='daily' else (),grace_s=0)
    assert schedule_projection.read_spec(spec.to_json())==spec


def test_access_guard_still_applies_to_corrupt_schedule_pages(env):
    bad,_=corrupt(env,'[]');c,_=client(env);before=list(env.db.conn().iterdump())
    for path in ('/schedules','/tasks',f"/schedules/{bad['id']}",f"/schedules/{bad['id']}/edit"):
        response=c.get(path,headers={**HDR,'tailscale-user-login':'unknown@example.com'})
        assert response.status_code==403 and bad['id'] not in response.text
    assert list(env.db.conn().iterdump())==before


def test_home_also_warns_when_its_agenda_cannot_predict_one_schedule(env):
    bad,good=corrupt(env,'[]');c,dispatch=client(env)
    before=list(env.db.conn().iterdump())
    response=c.get('/',headers=HDR)
    assert response.status_code==200
    assert 'Hay horarios no interpretables' in response.text and bad['id'] in response.text
    assert 'Healthy schedule fixture' in response.text
    assert list(env.db.conn().iterdump())==before and not dispatch.wakes and not env.herdr.prompts


@pytest.mark.parametrize('changes', [
    {'interval_s': 1e308},
    {'start_utc': AT-3600, 'interval_s': 5e-324},
    {'kind': 'daily', 'tz': 'UTC', 'start_utc': 253402214400.0, 'times': ['12:00']},
])
def test_finite_extreme_spec_isolates_failed_projection_without_writes(env, changes):
    bad = schedule(env,key='bad'); good = schedule(env,key='good',title='Healthy future')
    raw=json.dumps({**json.loads(bad['spec_json']), **changes})
    env.db.conn().execute('UPDATE schedules SET spec_json=? WHERE id=?',(raw,bad['id']))
    c,d=client(env); before=list(env.db.conn().iterdump())
    detail=c.get(f"/schedules/{bad['id']}",headers=HDR)
    assert detail.status_code==200 and 'interpretable' in detail.text
    for path in ('/agenda','/'):
        response=c.get(path,headers=HDR)
        assert response.status_code==200 and 'Healthy future' in response.text
    snap=presentation.snapshot(env.db,env.cfg,{},AT)
    agenda=presentation.agenda(env.db,snap['cards'],snap['schedules'],{},AT,'Europe/Madrid')
    assert any(e['kind']=='planned' and e['schedule_id']==good['id'] for e in agenda['entries'])
    if changes.get('kind')!='daily':
        assert [s['id'] for s in agenda['projection_unknown']]==[bad['id']]
        assert not any(e['kind']=='planned' and e['schedule_id']==bad['id'] for e in agenda['entries'])
    else:
        # The ordinary calendar window ends before year 9999. It is not corrupt
        # user input and need not declare that outside-window projection unknown.
        assert not agenda['projection_unknown']
    assert list(env.db.conn().iterdump())==before and not d.wakes and not d.launches and not env.herdr.prompts


@pytest.mark.parametrize('after,start,iv', [(AT,AT,5e-324),(AT-1,AT,5e-324),(AT,AT-3600,5e-324)])
def test_unrepresentable_interval_progress_is_unknown_not_hang(after,start,iv):
    spec=Spec('interval','UTC',start,interval_s=iv)
    assert schedule_projection.project(spec,after,limit=5)==([],False,True)


def test_projection_preserves_existing_limits_window_and_fine_representable_intervals():
    spec=Spec('interval','UTC',AT+1,interval_s=0.01)
    out,truncated,unknown=schedule_projection.project(spec,AT,limit=5)
    assert len(out)==5 and not truncated and not unknown
    out,truncated,unknown=schedule_projection.project(spec,AT,limit=300,until=AT+10)
    assert len(out)==300 and truncated and not unknown
    out,truncated,unknown=schedule_projection.project(spec,AT,limit=300,until=AT+1.02)
    assert len(out)==2 and not truncated and not unknown


def test_projection_preserves_recorded_occurrences_when_future_arithmetic_fails(env):
    bad=schedule(env,key='bad');good=schedule(env,key='good')
    scheduling.Scheduler(env.db).tick(AT+3600)
    raw=json.dumps({**json.loads(bad['spec_json']), 'interval_s':1e308})
    env.db.conn().execute('UPDATE schedules SET spec_json=? WHERE id=?',(raw,bad['id']))
    snap=presentation.snapshot(env.db,env.cfg,{},AT)
    agenda=presentation.agenda(env.db,snap['cards'],snap['schedules'],{},AT,'Europe/Madrid')
    assert any(e['kind']=='recorded' and e['schedule_id']==bad['id'] for e in agenda['entries'])
    assert [s['id'] for s in agenda['projection_unknown']]==[bad['id']]
