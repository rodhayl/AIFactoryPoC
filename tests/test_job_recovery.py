"""Existing graph recovery: real SQLite/graph, synthetic agents, no native host."""
from concurrent.futures import ThreadPoolExecutor
import json
import re
import threading
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from orchestrator import job_recovery, operational_diagnostics
from orchestrator.db import DB
from orchestrator.dispatcher import Dispatcher
from orchestrator.web import create_app
from test_orchestrator import env, submit, until, SimulatedCrash  # noqa: F401
from test_workspace import HDR


def held_error(env):
    jid, _ = submit(env)
    assert env.db.reserve_next() == jid
    env.db.update_job(jid, status='error', status_detail='retained fault')
    return jid


def snapshot(env, jid):
    return {name: [dict(r) for r in env.db.rows(f'SELECT * FROM {name} WHERE job_id=?', (jid,))]
            for name in ('intents', 'reservations', 'decisions')}


def fp(env, jid):
    return job_recovery.view(env.db, env.cfg, jid)['fingerprint']


def inert(env, state=None):
    engine = SimpleNamespace(cfg=env.cfg, state=state or (lambda _: SimpleNamespace(created_at='fixture', interrupts=[], next=('monitor',))))
    d = Dispatcher(env.db, engine, 1)
    calls = []
    def launch(*args):
        calls.append(args)
        d._active.add(args[0])
        return True
    d.launch = launch
    return d, calls


def test_read_only_view_and_compatible_recovery_keep_original_identity(env):
    jid = held_error(env)
    d, calls = inert(env)
    before = snapshot(env, jid)
    raw = list(env.db.conn().iterdump())
    token = fp(env, jid)
    assert fp(env, jid) == token
    assert list(env.db.conn().iterdump()) == raw
    assert d.request_recovery(jid, 'key_' * 6, token, 'operator') is True
    assert calls == [(jid, 'recover')]
    assert snapshot(env, jid) == before
    assert len(env.db.jobs()) == 1
    assert env.db.job(jid)['nonce']
    assert not env.herdr.prompts
    assert d.request_recovery(jid, 'key_' * 6, token, 'operator') is False
    assert len(calls) == 1
    assert {'recovery_requested', 'recovery_request_result'} <= {r['kind'] for r in env.db.events(jid)}


def test_concurrent_double_post_and_distinct_stale_forms_launch_once(env):
    jid = held_error(env)
    d, calls = inert(env)
    token = fp(env, jid)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: d.request_recovery(jid, 'same_' * 5, token, 'qa'), range(8)))
    assert results.count(True) == 1 and results.count(False) == 7
    assert len(calls) == 1
    d._active.clear()
    with pytest.raises(job_recovery.RecoveryConflict, match='cambió'):
        d.request_recovery(jid, 'other_' * 5, token, 'qa')


@pytest.mark.parametrize('field,value', [('target_json', '{"mode":"pinned","terminal_id":"changed"}'),
    ('nonce', 'changed'), ('result_json', '{"new":"evidence"}'), ('instructions', 'changed')])
def test_stale_job_state_never_recovers(env, field, value):
    jid = held_error(env)
    d, calls = inert(env)
    token = fp(env, jid)
    env.db.update_job(jid, **{field: value})
    with pytest.raises(job_recovery.RecoveryConflict, match='cambió'):
        d.request_recovery(jid, 'key_' * 6, token, 'qa')
    assert not calls and not env.db.rows("SELECT * FROM settings WHERE key LIKE 'job_recovery:%'")


def test_missing_reservation_or_revoked_configuration_never_claims_owner(env):
    jid = held_error(env)
    env.db.conn().execute('DELETE FROM reservations WHERE job_id=? AND resource=?', (jid, 'agent:a1'))
    d, calls = inert(env)
    assert not job_recovery.view(env.db, env.cfg, jid)['available']
    with pytest.raises(job_recovery.RecoveryConflict, match='reservas'):
        d.request_recovery(jid, 'key_' * 6, fp(env, jid), 'qa')
    env.cfg.agents.clear()
    assert 'autorizados' in job_recovery.view(env.db, env.cfg, jid)['reason']
    assert not calls


@pytest.mark.parametrize('status', ['queued', 'running', 'uncertain', 'needs_decision', 'succeeded', 'failed', 'cancelled'])
def test_only_failed_graphs_are_eligible(env, status):
    jid = held_error(env)
    d, calls = inert(env)
    token = fp(env, jid)
    env.db.update_job(jid, status=status)
    assert job_recovery.view(env.db, env.cfg, jid) is None
    with pytest.raises(job_recovery.RecoveryConflict):
        d.request_recovery(jid, 'key_' * 6, token, 'qa')
    assert not calls


@pytest.mark.parametrize('mode', ['control', 'remote_machine', 'unknown'])
def test_other_transports_cannot_use_local_recovery(env, mode):
    jid = held_error(env)
    env.db.update_job(jid, target_json=json.dumps({'mode': mode}))
    d, calls = inert(env)
    with pytest.raises(job_recovery.RecoveryConflict, match='propio recorrido'):
        d.request_recovery(jid, 'key_' * 6, fp(env, jid), 'qa')
    assert not calls


def test_running_worker_and_service_stop_block_before_record(env):
    jid = held_error(env)
    d, calls = inert(env)
    token = fp(env, jid)
    d._active.add(jid)
    with pytest.raises(job_recovery.RecoveryConflict, match='activo'):
        d.request_recovery(jid, 'key_' * 6, token, 'qa')
    d._active.clear()
    d.stop()
    with pytest.raises(job_recovery.RecoveryConflict, match='deteniendo'):
        d.request_recovery(jid, 'key_' * 6, token, 'qa')
    assert not calls


def test_corrupt_checkpoint_failure_is_retained_and_sanitized(env):
    jid = held_error(env)
    def broken(_):
        raise ValueError('secret=private-runtime-content')
    d, calls = inert(env, broken)
    original = dict(env.db.job(jid)), snapshot(env, jid)
    token = fp(env, jid)
    assert d.request_recovery(jid, 'key_' * 6, token, 'qa')
    assert original == (dict(env.db.job(jid)), snapshot(env, jid))
    assert 'private-runtime-content' not in '\n'.join(r['message'] for r in env.db.events(jid))
    assert not calls
    assert d.request_recovery(jid, 'key_' * 6, token, 'qa') is False
    assert fp(env, jid) != token  # only a newly reviewed explicit request can try again


def test_crash_after_record_is_not_replayed_by_post_and_boot_keeps_same_job(env):
    jid = held_error(env)
    d, calls = inert(env)
    token = fp(env, jid)
    d._recover_job = lambda *a, **kw: (_ for _ in ()).throw(SimulatedCrash())
    with pytest.raises(SimulatedCrash):
        d.request_recovery(jid, 'key_' * 6, token, 'qa')
    assert not calls
    assert d.request_recovery(jid, 'key_' * 6, token, 'qa') is False
    restarted, calls = inert(env)
    restarted.recover()
    assert calls == [(jid, 'recover')]
    assert len(env.db.jobs()) == 1


def test_request_is_committed_before_recovery_starts(env):
    jid = held_error(env)
    d, calls = inert(env)
    original = d._recover_job
    def check(job, **kw):
        independent = DB(env.db.path)
        assert independent.one('SELECT value FROM settings WHERE key=?', ('job_recovery:' + 'key_' * 6,))
        assert not env.db.conn().in_transaction
        original(job, **kw)
    d._recover_job = check
    d.request_recovery(jid, 'key_' * 6, fp(env, jid), 'qa')
    assert calls


@pytest.mark.parametrize('matching', [True, False])
def test_only_the_original_pending_answer_can_resume_an_interrupt(env, matching):
    jid = held_error(env)
    env.db.update_job(jid, status='needs_decision', decision_json=json.dumps({
        'interrupt_id': 'original', 'kind': 'uncertain_send', 'choices': ['recheck']}))
    assert env.db.record_decision(decision_id='original-answer', job_id=jid, interrupt_id='original', choice='recheck', by='qa') == 'ok'
    env.db.update_job(jid, status='error')
    interruption = SimpleNamespace(id='original' if matching else 'new-interrupt', value={'choices': ['recheck'], 'question': 'Concilia'})
    d, calls = inert(env, lambda _: SimpleNamespace(created_at='fixture', interrupts=[interruption], next=('resolve_uncertain',)))
    d.request_recovery(jid, 'key_' * 6, fp(env, jid), 'qa')
    if matching:
        assert calls == [(jid, 'answer', {'choice': 'recheck', 'by': 'qa', 'decision_id': 'original-answer'})]
    else:
        assert not calls and env.db.job(jid)['status'] == 'needs_decision'
        assert env.db.pending_decision(jid)['id'] == 'original-answer'


def test_real_graph_error_recovers_uncertainty_without_a_second_prompt(env):
    jid = held_error(env)
    env.db.set_intent(jid, 'send_prompt', 'uncertain', {'at': 1, 'attempt': 1})
    env.db.update_job(jid, attempts=1, sent_at=1)
    before = [dict(r) for r in env.db.rows('SELECT * FROM reservations WHERE job_id=?', (jid,))]
    # No checkpoint is not proof of no send. Existing engine starts, consults
    # the retained attempt, and parks at its ordinary uncertainty interrupt.
    d = Dispatcher(env.db, env.engine, 0.01)
    env.db.set_paused(True, 'qa')  # already-owned recovery remains possible
    d.request_recovery(jid, 'key_' * 6, fp(env, jid), 'qa')
    assert until(lambda: not d.busy(jid))
    assert env.db.job(jid)['status'] == 'needs_decision'
    assert env.db.job(jid)['attempts'] == 1
    assert env.db.intent(jid, 'send_prompt')['state'] == 'uncertain'
    assert not env.herdr.prompts
    assert [dict(r) for r in env.db.rows('SELECT * FROM reservations WHERE job_id=?', (jid,))] == before
    assert len(env.db.jobs()) == 1


def test_thread_start_failure_does_not_leave_phantom_worker(env, monkeypatch):
    jid = held_error(env)
    d = Dispatcher(env.db, env.engine, 1)
    monkeypatch.setattr(threading.Thread, 'start', lambda _: (_ for _ in ()).throw(RuntimeError('no thread')))
    d.request_recovery(jid, 'key_' * 6, fp(env, jid), 'qa')
    assert not d.busy(jid) and env.db.job(jid)['status'] == 'error'


def test_gui_get_form_post_double_post_stale_form_and_csrf(env):
    jid = held_error(env)
    d, calls = inert(env)
    app = create_app(env.cfg, env.db, d, env.herdr, b'q' * 32)
    c = TestClient(app, client=('127.0.0.1', 5000))
    before = list(env.db.conn().iterdump())
    page = c.get('/jobs/' + jid, headers=HDR)
    assert page.status_code == 200 and 'Recuperar el mismo grafo' in page.text
    assert 'No se relanza desde esta pantalla' not in page.text
    assert 'continúa el mismo grafo sin crear otro encargo' in page.text
    assert list(env.db.conn().iterdump()) == before
    form = re.search(r'<form method="post" action="/jobs/' + jid + '/recover">(.*?)</form>', page.text, re.S).group(1)
    values = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', form))
    path = '/jobs/' + jid + '/recover'
    assert c.post(path, headers=HDR, data={**values, 'csrf': 'bad'}, follow_redirects=False).status_code == 403
    assert c.post(path, headers=HDR, data=values, follow_redirects=False).status_code == 303
    assert c.post(path, headers=HDR, data=values, follow_redirects=False).status_code == 303
    assert len(calls) == 1
    d._active.clear()
    assert c.post(path, headers=HDR, data={**values, 'request_key': 'new_' * 6}, follow_redirects=False).status_code == 409
    trace = operational_diagnostics.trace(env.db, jid)
    assert any(row['kind'] == 'recovery_requested' for row in trace['events'])
    assert len(env.db.jobs()) == 1 and not env.herdr.prompts


def test_exhausted_real_graph_recovers_checkpoint_and_finishes_without_resending(env, monkeypatch):
    from test_orchestrator import write_result
    jid = held_error(env)
    d = Dispatcher(env.db, env.engine, 0.01)
    capture = env.engine._capture
    def broken_capture(*args, **kwargs):
        raise RuntimeError('synthetic capture failure')
    monkeypatch.setattr(env.engine, '_capture', broken_capture)
    monkeypatch.setattr(d._stop, 'wait', lambda _: False)  # skip retry delays, not graph transitions
    d._active.add(jid)
    d._run(jid, 'new', None)
    assert env.db.job(jid)['status'] == 'error'
    assert len(env.db.rows("SELECT * FROM events WHERE job_id=? AND kind='engine_error'", (jid,))) == 5
    assert len(env.herdr.prompts) == 1 and env.db.job(jid)['attempts'] == 1
    assert env.engine.state(jid).next == ('monitor',)
    original_nonce = env.db.job(jid)['nonce']
    original_intent = env.db.intent(jid, 'send_prompt')
    original_reservations = snapshot(env, jid)['reservations']
    assert original_reservations
    monkeypatch.setattr(env.engine, '_capture', capture)
    write_result(env, jid)
    env.herdr.agents['orq-a1-demo']['agent_status'] = 'idle'
    assert d.request_recovery(jid, 'recover_' * 4, fp(env, jid), 'qa')
    assert until(lambda: not d.busy(jid))
    assert env.db.job(jid)['status'] == 'succeeded'
    assert env.db.job(jid)['nonce'] == original_nonce
    assert env.db.job(jid)['attempts'] == 1 and len(env.herdr.prompts) == 1
    after_intent = env.db.intent(jid, 'send_prompt')
    assert after_intent['state'] == original_intent['state']
    assert {k: v for k, v in after_intent['detail'].items() if k != 'final_output_capture'} == original_intent['detail']
    assert 'final_output_capture' in after_intent['detail']
    assert not snapshot(env, jid)['reservations']  # only normal finalization released them
    assert len(env.db.jobs()) == 1
    assert not env.db.rows('SELECT * FROM decisions')


def test_deduplication_survives_new_dispatcher_and_database_connection(env):
    jid = held_error(env)
    first, calls = inert(env)
    token = fp(env, jid)
    first.request_recovery(jid, 'key_' * 6, token, 'qa')
    other = Dispatcher(DB(env.db.path), first.engine, 1)
    other.launch = lambda *a: pytest.fail('duplicate launched after reconnect')
    assert other.request_recovery(jid, 'key_' * 6, token, 'qa') is False
    with pytest.raises(job_recovery.RecoveryConflict, match='otra recuperación'):
        other.request_recovery(jid, 'key_' * 6, 'a' * 64, 'qa')
