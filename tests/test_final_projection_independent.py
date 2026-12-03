"""Independent boundary checks for finite recurrence presentation; synthetic DB only."""
import sqlite3
import pytest
from test_orchestrator import env  # noqa: F401
from test_workspace import schedule, job, accepted, card, snap, client, HDR
from orchestrator import presentation


def closed(env, key='closed'):
    s=schedule(env,key)
    env.db.conn().execute("UPDATE schedules SET state='finished',next_fire_utc=NULL WHERE id=?", (s['id'],))
    return s


def label(c):
    return dict(presentation.COLUMNS)[c['column']]


def test_finished_recurrence_without_execution_is_closed_not_accepted(env):
    s=closed(env)
    before=list(env.db.conn().iterdump())
    c=card(env,s['task_id'])
    assert label(c)=='Horario finalizado'
    assert c['column']!='done' and c['last_job'] is None
    assert list(env.db.conn().iterdump())==before


@pytest.mark.parametrize('other_state,expected',[('active','scheduled'),('paused','pending')])
def test_one_finished_schedule_does_not_hide_another_unfinished_schedule(env,other_state,expected):
    a=closed(env,'ended'); b=schedule(env,'other',active=other_state=='active')
    env.db.conn().execute('UPDATE schedules SET task_id=? WHERE id=?',(a['task_id'],b['id']))
    job(env,'ok',status='succeeded',task_id=a['task_id'],result_json=accepted())
    assert card(env,a['task_id'])['column']==expected


@pytest.mark.parametrize('status,expected',[('queued','ready'),('running','running'),('uncertain','blocked'),('needs_decision','review')])
def test_finished_schedule_does_not_hide_an_open_older_execution(env,status,expected):
    s=closed(env)
    old=job(env,'open',status=status,task_id=s['task_id'])
    if status=='needs_decision':
        env.db.update_job(old['id'],decision_json='{"kind":"no_result"}')
    job(env,'new-success',status='succeeded',task_id=s['task_id'],result_json=accepted())
    c=card(env,s['task_id'])
    assert c['column']==expected
    assert c['job']['id']==old['id']


def test_failed_latest_run_keeps_failure_priority_over_closed_schedule(env):
    s=closed(env)
    job(env,'ok',status='succeeded',task_id=s['task_id'],result_json=accepted())
    failed=job(env,'failed',status='failed',task_id=s['task_id'])
    c=card(env,s['task_id'])
    assert c['column']=='blocked' and c['job']['id']==failed['id']


def test_closed_recurrence_http_and_snapshot_do_not_mutate_or_dispatch(env):
    s=closed(env)
    job(env,'ok',status='succeeded',task_id=s['task_id'],result_json=accepted())
    c,dispatch=client(env)
    conn=env.db.conn();before=list(conn.iterdump())
    allowed={sqlite3.SQLITE_SELECT,sqlite3.SQLITE_READ,sqlite3.SQLITE_FUNCTION,sqlite3.SQLITE_TRANSACTION}
    conn.set_authorizer(lambda op,*args: sqlite3.SQLITE_OK if op in allowed else sqlite3.SQLITE_DENY)
    try:
        projected=snap(env)
    finally:
        conn.set_authorizer(None)
    assert sum(projected['counts'].values())==len(projected['cards'])
    r=c.get('/tasks?view=board',headers=HDR)
    assert r.status_code==200 and 'Horario finalizado' in r.text
    assert list(conn.iterdump())==before
    assert not dispatch.launches and not dispatch.wakes and not env.herdr.prompts
