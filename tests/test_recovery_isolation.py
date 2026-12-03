"""Retained-state recovery with real SQLite; no agent, provider or host calls."""
from concurrent.futures import ThreadPoolExecutor
import json
import threading
from types import SimpleNamespace

import pytest

from orchestrator.db import DB
from orchestrator.dispatcher import Dispatcher
from orchestrator import operational_diagnostics
from test_workspace import env, job, client, HDR  # noqa: F401


def fixtures(env, status='running'):
    # Higher priority/earlier row is the healthy job. Recovery's newest-first
    # traversal encounters the corrupt owner before the healthy peer.
    healthy = job(env, 'healthy', project='other', agent='a2')
    damaged = job(env, 'damaged', project='demo', agent='a1')
    assert {env.db.reserve_next(), env.db.reserve_next()} == {healthy['id'], damaged['id']}
    for item in (healthy, damaged):
        env.db.update_job(item['id'], status=status)
    env.db.set_intent(damaged['id'], 'send_prompt', 'uncertain', {'attempt': 'retained-fixture'})
    return healthy['id'], damaged['id']


def retained(db, jid):
    return {
        'job': dict(db.job(jid)),
        'intents': [dict(r) for r in db.rows('SELECT * FROM intents WHERE job_id=?', (jid,))],
        'reservations': [dict(r) for r in db.rows('SELECT * FROM reservations WHERE job_id=?', (jid,))],
        'decisions': [dict(r) for r in db.rows('SELECT * FROM decisions WHERE job_id=?', (jid,))],
    }


def missing_checkpoint():
    return SimpleNamespace(created_at=None)


def observing_dispatcher(db, state=None):
    dispatcher = Dispatcher(db, SimpleNamespace(state=state or (lambda jid: missing_checkpoint())), 1)
    calls = []
    dispatcher.launch = lambda *args: calls.append(args) or True
    return dispatcher, calls


@pytest.mark.parametrize('raw', ['{', '[1]', 'null', 'true', '42', '"private-target"'])
def test_bad_retained_target_does_not_abort_healthy_recovery_or_change_owner(env, raw, caplog):
    healthy, damaged = fixtures(env)
    env.db.update_job(damaged, target_json=raw, status_detail='original detail retained')
    before, events = retained(env.db, damaged), [dict(r) for r in env.db.events(damaged)]
    dispatcher, calls = observing_dispatcher(env.db)
    dispatcher.recover()
    assert calls == [(healthy, 'new')]
    assert retained(env.db, damaged) == before
    assert [dict(r) for r in env.db.events(damaged)[:-1]] == events
    error = dict(env.db.events(damaged)[-1])
    assert error['kind'] == 'recovery_error'
    assert 'reservas conservados' in error['message']
    assert 'no se repite el envío' in error['message']
    assert 'private-target' not in caplog.text
    assert not env.herdr.prompts


def test_restart_retains_one_failure_event_and_recovers_healthy_peer_again(env):
    healthy, damaged = fixtures(env, 'uncertain')
    env.db.update_job(damaged, target_json='{')
    before = retained(env.db, damaged)
    for _ in range(3):
        db = DB(env.db.path)
        dispatcher, calls = observing_dispatcher(db)
        dispatcher.recover()
        assert calls == [(healthy, 'new')]
        assert retained(db, damaged) == before
    assert len(env.db.rows("SELECT * FROM events WHERE job_id=? AND kind='recovery_error'", (damaged,))) == 1


def test_corrupt_owner_does_not_release_capacity_to_force_queued_work(env):
    healthy, damaged = fixtures(env)
    env.db.update_job(damaged, target_json='{')
    waiting = job(env, 'waiting', project='third', agent='third')
    db = DB(env.db.path, max_reserved_jobs=1)
    before = retained(db, damaged)
    dispatcher, calls = observing_dispatcher(db)
    dispatcher.recover()
    assert calls == [(healthy, 'new')]
    assert db.reserve_next() is None
    assert db.job(waiting['id'])['status'] == 'queued'
    assert retained(db, damaged) == before


def test_failed_recovery_preserves_real_pending_decision_receipt_and_nonce(env):
    healthy, damaged = fixtures(env)
    env.db.update_job(damaged, status='needs_decision',
                      decision_json=json.dumps({'interrupt_id': 'held-interrupt', 'kind': 'uncertain', 'choices': ['continue']}),
                      result_json='retained-evidence', sent_at=1)
    assert env.db.record_decision(decision_id='held-decision', job_id=damaged,
                                 interrupt_id='held-interrupt', choice='continue', by='fixture') == 'ok'
    env.db.update_job(damaged, target_json='{')
    before = retained(env.db, damaged)
    assert before['decisions']
    dispatcher, calls = observing_dispatcher(env.db)
    dispatcher.recover()
    assert calls == [(healthy, 'new')]
    assert retained(env.db, damaged) == before
    assert env.db.pending_decision(damaged)['id'] == 'held-decision'


@pytest.mark.parametrize('status', ['reserved', 'sending', 'running', 'uncertain', 'needs_decision', 'resuming', 'error'])
def test_checkpoint_read_failure_stays_local_without_clearing_uncertainty(env, status, caplog):
    healthy, damaged = fixtures(env, status)
    before = retained(env.db, damaged)
    def state(jid):
        if jid == damaged:
            raise ValueError('secret=must-not-be-logged /private/checkpoint')
        return missing_checkpoint()
    dispatcher, calls = observing_dispatcher(env.db, state)
    dispatcher.recover()
    assert calls == [(healthy, 'new')]
    assert retained(env.db, damaged) == before
    assert 'must-not-be-logged' not in caplog.text
    assert '/private/checkpoint' not in caplog.text
    assert 'must-not-be-logged' not in env.db.events(damaged)[-1]['message']


def test_start_survives_one_bad_owner_and_starts_normal_dispatcher_loop(env, monkeypatch):
    healthy, damaged = fixtures(env)
    env.db.update_job(damaged, target_json='{')
    dispatcher, calls = observing_dispatcher(env.db)
    loop_started = threading.Event()
    monkeypatch.setattr(dispatcher, '_loop', loop_started.set)
    dispatcher.start()
    assert loop_started.wait(2)
    assert calls == [(healthy, 'new')]
    dispatcher.stop()


def test_concurrent_recovery_deduplicates_failure_and_does_not_double_launch_live_peer(env):
    healthy, damaged = fixtures(env)
    env.db.update_job(damaged, target_json='{')
    before = retained(env.db, damaged)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []
    def run(jid, mode, resume):
        calls.append((jid, mode, resume))
        started.set()
        assert release.wait(5)
        return 'done', None, None
    engine = SimpleNamespace(state=lambda jid: missing_checkpoint(), run=run)
    dispatcher = Dispatcher(env.db, engine, 1)
    original_run = dispatcher._run
    def wrapped(*args):
        try:
            original_run(*args)
        finally:
            finished.set()
    dispatcher._run = wrapped
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: dispatcher.recover(), range(8)))
        assert started.wait(2)
        assert calls == [(healthy, 'new', None)]
        assert dispatcher.busy(healthy)
        assert retained(env.db, damaged) == before
        assert len(env.db.rows("SELECT * FROM events WHERE job_id=? AND kind='recovery_error'", (damaged,))) == 1
    finally:
        release.set()
        assert finished.wait(2)
    assert not dispatcher.busy(healthy)


def test_current_resumptions_continue_past_corrupt_owner(env):
    healthy, damaged = fixtures(env, 'resuming')
    env.db.update_job(damaged, target_json='{')
    before = retained(env.db, damaged)
    dispatcher, calls = observing_dispatcher(env.db, lambda jid: SimpleNamespace(interrupts=[object()]))
    env.db.pending_decision = lambda jid: {'choice': 'continue', 'decided_by': 'fixture', 'id': 'retained-decision'}
    dispatcher._wake = SimpleNamespace(wait=lambda _: dispatcher.stop(), clear=lambda: None, set=lambda: None)
    dispatcher._loop()
    assert calls == [(healthy, 'answer', {'choice': 'continue', 'by': 'fixture', 'decision_id': 'retained-decision'})]
    assert retained(env.db, damaged) == before


def test_recover_does_not_read_checkpoint_of_an_already_active_job(env):
    healthy, damaged = fixtures(env)
    dispatcher, calls = observing_dispatcher(env.db, lambda jid: (_ for _ in ()).throw(AssertionError('must not read')))
    dispatcher._active.update((healthy, damaged))
    dispatcher.recover()
    assert calls == []
    assert not env.db.rows("SELECT * FROM events WHERE kind='recovery_error'")


def test_global_database_failure_is_not_hidden_as_a_per_job_warning(env):
    dispatcher, calls = observing_dispatcher(env.db)
    env.db.jobs = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('database unavailable'))
    with pytest.raises(RuntimeError, match='database unavailable'):
        dispatcher.recover()
    assert calls == []


def test_process_cancellation_is_not_swallowed(env):
    fixtures(env)
    dispatcher, calls = observing_dispatcher(env.db, lambda jid: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        dispatcher.recover()
    assert calls == []


def test_diagnostic_warning_is_visible_read_only_even_for_invalid_target(env):
    healthy, damaged = fixtures(env)
    env.db.update_job(damaged, target_json='{')
    dispatcher, calls = observing_dispatcher(env.db)
    dispatcher.recover()
    before = list(env.db.conn().iterdump())
    trace = operational_diagnostics.trace(env.db, damaged)
    assert any(group['kind'] == 'recovery_error' for group in trace['events'])
    c, inert = client(env)
    response = c.get('/diagnostics/jobs/' + damaged, headers=HDR)
    assert response.status_code == 200
    assert 'Recuperación bloqueada' in response.text
    assert 'sin liberar reservas ni repetir envíos' in response.text
    assert list(env.db.conn().iterdump()) == before
    assert inert.launches == [] and not env.herdr.prompts
