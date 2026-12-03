"""The wait explanation is a read-only projection, never another scheduler."""
import json
import socket
import sqlite3

import pytest

from orchestrator.wait_explanation import explain
from orchestrator import scheduling
from test_workspace import env, job, schedule, client, HDR, AT


def codes(view): return {r['code'] for r in view['reasons']}


def test_queue_ready_is_not_a_promise_or_dispatch(env):
    j = job(env, 'ready', priority=3)
    before = list(env.db.conn().iterdump())
    result = explain(env.db, j['id'], at=AT)
    assert codes(result) == {'queue_ready'} and result['read_only'] and result['priority'] == 3
    assert 'no se garantiza' in result['reasons'][0]['next_step']
    assert result['observed_at'] == AT and list(env.db.conn().iterdump()) == before


def test_multiple_recorded_blockers_and_occupant_preserved(env):
    owner = job(env, 'owner', status='running')
    dep = job(env, 'dep', status='failed')
    j = job(env, 'wait')
    env.db.conn().execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=? AND revision=1', (json.dumps([dep['task_id']]), j['task_id']))
    env.db.conn().execute('INSERT INTO reservations VALUES (?,?,?)', ('agent:a1', owner['id'], AT))
    env.db.set_paused(True, 'test')
    before = list(env.db.conn().iterdump())
    result = explain(env.db, j['id'])
    assert codes(result) == {'queue_paused','dependencies','reservations'}
    assert result['reservations'][0]['job_id'] == owner['id']
    assert result['reservations'][0]['owner_status'] == 'running'
    assert result['dependencies'][0]['last_job_id'] == dep['id']
    assert not result['dependencies'][0]['satisfied']
    assert list(env.db.conn().iterdump()) == before


def test_uses_job_revision_not_newer_task_revision_and_latest_dependency(env):
    dep = job(env, 'older-dependency', status='succeeded', created_at=10)
    j = job(env, 'waiting')
    env.db.conn().execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=? AND revision=1', (json.dumps([dep['task_id']]), j['task_id']))
    with env.db.tx() as c:
        env.db.revise_task(c, j['task_id'], {'title':'New task without dependency','agent_id':'a1', 'instructions':'synthetic', 'criteria':['criterion'], 'depends_on':[]}, 'qa')
    assert explain(env.db,j['id'])['dependencies'][0]['satisfied']
    later = job(env, 'newer-dependency', status='failed', task_id=dep['task_id'], created_at=10)
    result = explain(env.db,j['id'])
    assert result['task_revision'] == 1 and env.db.task(j['task_id'])['revision'] == 2
    assert result['dependencies'][0]['last_job_id'] == later['id']  # rowid breaks tied timestamps, like reserve_next
    assert codes(result) == {'dependencies'}


@pytest.mark.parametrize('state,expected', [('succeeded','terminal'),('failed','terminal'),('cancelled','terminal'),('running','running'),('reserved','preparing'),('preparing','preparing'),('sending','sending'),('waiting_agent','agent_wait'),('blocked','permission'),('needs_decision','decision'),('uncertain','uncertain'),('resuming','resuming'),('error','unknown')])
def test_explanation_matches_status_not_global_queue_pause(env,state,expected):
    j = job(env, 'state', status=state)
    env.db.set_paused(True, 'qa')
    result = explain(env.db,j['id'])
    assert codes(result) == {expected} and 'queue_paused' not in codes(result)


def test_missing_and_malformed_dependency_not_reported_ready(env):
    j = job(env,'missing-dep')
    env.db.conn().execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=?', ('["missing-task"]', j['task_id']))
    result = explain(env.db,j['id'])
    assert codes(result) == {'dependencies'} and result['dependencies'][0]['last_job_id'] is None
    env.db.conn().execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=?', ('{"bad":true}', j['task_id']))
    assert codes(explain(env.db,j['id'])) == {'dependency_unknown'}


def test_own_active_reservation_is_not_a_blocking_other_job(env):
    j = job(env,'own',status='running')
    env.db.conn().execute('INSERT INTO reservations VALUES (?,?,?)', ('agent:a1',j['id'],AT))
    result = explain(env.db,j['id'])
    assert codes(result) == {'running'} and result['reservations'][0]['job_id'] == j['id']


def test_paused_future_schedule_does_not_block_already_created_job(env):
    s = schedule(env)
    scheduling.Scheduler(env.db).tick(AT+3600)
    j = dict(env.db.one('SELECT * FROM jobs WHERE task_id=?',(s['task_id'],)))
    env.db.conn().execute("UPDATE schedules SET state='paused',next_fire_utc=? WHERE id=?", (AT+999999,s['id']))
    result = explain(env.db,j['id'])
    assert codes(result) == {'queue_ready'}
    assert result['occurrence']['schedule_id'] == s['id'] and result['schedule']['state'] == 'paused'
    assert result['schedule']['next_fire_utc'] == AT+999999


def test_sql_authorizer_forbids_any_mutation_during_explanation(env):
    j = job(env,'readonly')
    writes = {sqlite3.SQLITE_INSERT,sqlite3.SQLITE_UPDATE,sqlite3.SQLITE_DELETE,sqlite3.SQLITE_CREATE_TABLE,sqlite3.SQLITE_DROP_TABLE,sqlite3.SQLITE_PRAGMA}
    def authorize(action,*args): return sqlite3.SQLITE_DENY if action in writes else sqlite3.SQLITE_OK
    env.db.conn().set_authorizer(authorize)
    try:
        assert explain(env.db,j['id'])['read_only']
        assert explain(env.db,'missing') is None
    finally:
        env.db.conn().set_authorizer(None)


def test_http_panel_escaped_no_herdr_dispatch_sdk_or_network(env,monkeypatch):
    j = job(env,'http',status='waiting_agent',status_detail='<script>must remain text</script>')
    c, dispatch = client(env)
    def denied(*a,**kw): raise AssertionError('Explanation must be local and read-only')
    monkeypatch.setattr(env.herdr,'agent_get',denied)
    monkeypatch.setattr(env.herdr,'agent_list',denied)
    monkeypatch.setattr(socket.socket,'connect',denied)
    before = list(env.db.conn().iterdump())
    page = c.get(f"/jobs/{j['id']}",headers=HDR)
    assert page.status_code == 200 and 'Por qué espera este encargo' in page.text
    assert '&lt;script&gt;must remain text&lt;/script&gt;' in page.text
    assert '<script>must remain text</script>' not in page.text
    assert dispatch.wakes == 0 and not dispatch.launches and list(env.db.conn().iterdump()) == before


@pytest.mark.parametrize('intent', ['in_flight','uncertain','done'])
def test_queued_with_prior_send_does_not_claim_ready(env,intent):
    j=job(env,'prior-send')
    env.db.set_intent(j['id'],'send_prompt',intent,{})
    assert codes(explain(env.db,j['id'])) == {'prior_send'}
