"""Independent read-only causality checks on synthetic queue records."""
import json
import sqlite3
import pytest

from orchestrator.wait_explanation import explain
from orchestrator import scheduling
from orchestrator.scheduling import Scheduler
from orchestrator.timing import Spec
from test_orchestrator import env, submit
from test_scheduling import mk, L, TZ
from test_review_http_independent import app, H


def codes(view):
    return {r['code'] for r in view['reasons']}


def dependent(env):
    dep, _ = submit(env, key='dep' * 12)
    job, _ = submit(env, key='job' * 12)
    tid = env.db.job(dep)['task_id']; jtid = env.db.job(job)['task_id']
    env.db.conn().execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=? AND revision=1', (json.dumps([tid]), jtid))
    return job, dep, tid, jtid


def test_explanation_uses_selects_only_and_leaves_connection_outside_transaction(env):
    jid, _ = submit(env)
    c = env.db.conn(); before = list(c.iterdump()); observed = []
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_FUNCTION}
    def authorizer(op, a, b, database, trigger):
        observed.append(op)
        return sqlite3.SQLITE_OK if op in allowed else sqlite3.SQLITE_DENY
    c.set_authorizer(authorizer)
    try:
        view = explain(env.db, jid, at=1234)
    finally:
        c.set_authorizer(None)
    assert view['read_only'] is True and view['observed_at'] == 1234
    assert codes(view) == {'queue_ready'}
    assert not c.in_transaction and list(c.iterdump()) == before
    assert set(observed) <= allowed


@pytest.mark.parametrize('status', ['running', 'succeeded', 'failed', 'cancelled'])
def test_nonqueued_jobs_do_not_claim_pause_dependencies_or_reservation_as_wait(env, status):
    jid, dep, tid, jtid = dependent(env)
    env.db.set_paused(True, 'fixture')
    env.db.conn().execute('INSERT INTO reservations VALUES (?,?,?)', (env.db.resources(env.db.job(jid))[0], jid, 1))
    env.db.update_job(jid, status=status)
    view = explain(env.db, jid)
    assert not codes(view) & {'queue_paused', 'dependencies', 'reservations', 'queue_ready'}
    assert codes(view) == ({'running'} if status == 'running' else {'terminal'})
    assert view['reservations'][0]['job_id'] == jid


def test_dependencies_use_execution_revision_and_latest_rowid_tiebreak(env):
    jid, dep, tid, jtid = dependent(env)
    env.db.update_job(dep, status='succeeded', created_at=100)
    second, _ = env.db.create_job(dedup_key='later-dependency', project_id='demo', agent_id='a1', title='second',
        instructions='synthetic', criteria=['check'], created_by='qa', task_id=tid, task_revision=1)
    env.db.update_job(second, status='failed', created_at=100)
    with env.db.tx() as c:
        env.db.revise_task(c, jtid, {'title':'future revision', 'agent_id':'a1', 'instructions':'synthetic', 'criteria':['check'], 'depends_on':[]}, 'qa')
    view = explain(env.db, jid)
    assert view['task_revision'] == 1
    assert view['dependencies'] == [{'task_id':tid, 'last_job_id':second, 'last_status':'failed', 'satisfied':False}]
    assert 'dependencies' in codes(view)
    assert env.db._deps_pending(env.db.conn(), env.db.job(jid)) == [tid]


@pytest.mark.parametrize('corruption', ['missing', 'malformed'])
def test_unreconstructable_dependency_list_never_claims_ready(env, corruption):
    jid, _ = submit(env); tid = env.db.job(jid)['task_id']
    if corruption == 'missing':
        env.db.conn().execute('DELETE FROM task_revisions WHERE task_id=?', (tid,))
    else:
        env.db.conn().execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=?', ('not-json', tid))
    view = explain(env.db, jid)
    assert 'dependency_unknown' in codes(view) and 'queue_ready' not in codes(view)


@pytest.mark.parametrize('owner_status', ['failed', 'missing'])
def test_stale_or_unlocatable_reservation_still_explains_actual_queue_constraint(env, owner_status):
    jid, _ = submit(env); owner, _ = submit(env, key='owner' * 9)
    if owner_status == 'failed': env.db.update_job(owner, status='failed')
    else: owner = 'jmissingfixture'
    c = env.db.conn()
    # Inject a reproducible corrupt row only into this disposable synthetic database.
    c.execute('PRAGMA foreign_keys=OFF')
    c.execute('INSERT INTO reservations VALUES (?,?,?)', (env.db.resources(env.db.job(jid))[0], owner, 1))
    c.execute('PRAGMA foreign_keys=ON')
    before = list(c.iterdump()); view = explain(env.db, jid)
    assert 'reservations' in codes(view) and 'queue_ready' not in codes(view)
    assert view['reservations'][0]['job_id'] == owner
    assert view['reservations'][0]['owner_status'] == ('failed' if owner_status == 'failed' else None)
    assert list(c.iterdump()) == before


def test_paused_future_schedule_does_not_block_existing_occurrence(env):
    start = L('2026-11-20T10:00')
    sid = mk(env, Spec('interval', TZ, start, interval_s=3600), start - 100)
    Scheduler(env.db).tick(start)
    scheduling.pause(env.db, sid, 'qa')
    jid = env.db.one('SELECT job_id FROM occurrences WHERE schedule_id=?', (sid,))['job_id']
    before = list(env.db.conn().iterdump()); view = explain(env.db, jid, at=start + 1)
    assert view['schedule']['state'] == 'paused' and view['occurrence']
    assert codes(view) == {'queue_ready'}
    assert list(env.db.conn().iterdump()) == before


def test_uncertain_send_and_pending_cancellation_not_reinterpreted_as_no_work(env):
    jid, _ = submit(env)
    env.db.update_job(jid, status='running', cancel_requested=1)
    env.db.set_intent(jid, 'send_prompt', 'uncertain', {})
    view = explain(env.db, jid)
    assert codes(view) == {'uncertain', 'cancellation'}
    assert 'queue_ready' not in codes(view)


def test_job_http_panel_escapes_untrusted_block_reason_and_is_inert(app):
    env, client, jid, store = app
    env.db.update_job(jid, status='blocked', blocked_reason='<script>synthetic_injection</script>')
    before = list(env.db.conn().iterdump())
    response = client.get(f'/jobs/{jid}', headers=H)
    assert response.status_code == 200 and 'Por qué espera este encargo' in response.text
    assert '<script>synthetic_injection</script>' not in response.text
    assert '&lt;script&gt;synthetic_injection&lt;/script&gt;' in response.text
    assert list(env.db.conn().iterdump()) == before and store.history(jid) == []


def test_missing_job_returns_none_and_closes_read_transaction(env):
    assert explain(env.db, 'jnotfound') is None
    assert not env.db.conn().in_transaction
