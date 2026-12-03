"""A malformed due row must not starve independent schedules or lose wakeups."""
from __future__ import annotations

import json
import threading

import pytest

from orchestrator.db import DB
from orchestrator.scheduling import Scheduler, ScheduleTickError
from orchestrator.timing import Spec
from test_orchestrator import env  # noqa: F401
from test_scheduling import mk, sched, occs, TZ, L

START = L('2026-11-20T09:00')
DUE = L('2026-11-20T10:00')
TICK = DUE + 120


def pair(env, bad_first=True, recurring=False):
    def make(key, when):
        spec = Spec('interval' if recurring else 'once', TZ, when, interval_s=600 if recurring else None,
                    grace_s=600)
        return mk(env, spec, START, key=key * 20)
    bad = make('b', DUE if bad_first else DUE + 60)
    good = make('g', DUE + 60 if bad_first else DUE)
    return bad, good


def errors(env, sid):
    return env.db.rows("SELECT * FROM events WHERE schedule_id=? AND kind='schedule_error'", (sid,))


@pytest.mark.parametrize('bad_first', [True, False])
@pytest.mark.parametrize('field,value', [('spec_json', 'not json SECRET_VALUE'), ('spec_json', '[]'),
                                        ('target_json', '{SECRET_VALUE'), ('criteria_json', 'broken SECRET_VALUE')])
def test_failed_schedule_does_not_starve_healthy_or_drop_wake(env, bad_first, field, value, caplog):
    bad, good = pair(env, bad_first)
    if field == 'spec_json':
        env.db.conn().execute('UPDATE schedules SET spec_json=? WHERE id=?', (value, bad))
    else:
        env.db.conn().execute(f'UPDATE task_revisions SET {field}=? WHERE task_id=?',
                              (value, sched(env, bad)['task_id']))
    before = dict(sched(env, bad)); wakes = []
    scheduler = Scheduler(env.db, clock=lambda: TICK, on_enqueue=lambda: wakes.append(True))
    scheduler._safe_tick(); scheduler._safe_tick()
    assert len(occs(env, good)) == 1 and occs(env, good)[0]['status'] == 'queued'
    assert occs(env, bad) == [] and dict(sched(env, bad)) == before
    assert len(env.db.jobs()) == 1 and len(wakes) == 1
    assert scheduler.last_tick == TICK and scheduler.last_error
    assert len(errors(env, bad)) == 1
    visible = scheduler.last_error + errors(env, bad)[0]['message'] + caplog.text
    assert 'SECRET_VALUE' not in visible and 'Traceback' not in caplog.text
    assert env.herdr.prompts == []


def test_partial_work_committed_before_explicit_tick_error(env):
    bad, good = pair(env)
    env.db.conn().execute("UPDATE schedules SET spec_json='broken' WHERE id=?", (bad,))
    wakes = []
    scheduler = Scheduler(env.db, on_enqueue=lambda: wakes.append(True))
    with pytest.raises(ScheduleTickError, match='1 programación'):
        scheduler.tick(TICK)
    assert len(occs(env, good)) == 1 and len(wakes) == 1


def test_mid_transaction_failure_rolls_back_only_that_schedule_and_can_recover(env, monkeypatch):
    bad, good = pair(env)
    tid = sched(env, bad)['task_id']; before = dict(sched(env, bad))
    real = env.db.create_job
    def fail_after_write(**kw):
        result = real(**kw)
        if kw['task_id'] == tid:
            raise RuntimeError('SECRET_VALUE')
        return result
    monkeypatch.setattr(env.db, 'create_job', fail_after_write)
    scheduler = Scheduler(env.db, clock=lambda: TICK)
    scheduler._safe_tick()
    assert len(occs(env, good)) == 1 and not occs(env, bad)
    assert len(env.db.jobs()) == 1 and dict(sched(env, bad)) == before
    monkeypatch.setattr(env.db, 'create_job', real)
    scheduler._safe_tick(); scheduler._safe_tick()
    assert scheduler.last_error is None
    assert len(occs(env, bad)) == 1 and len(env.db.jobs()) == 2
    assert len(env.db.rows('SELECT * FROM intents')) == 4


def test_notice_failure_does_not_starve_healthy_schedule(env, monkeypatch, caplog):
    bad, good = pair(env)
    env.db.conn().execute("UPDATE schedules SET spec_json='broken' WHERE id=?", (bad,))
    event = env.db.event
    def fail_notice(job_id, kind, *args, **kwargs):
        if kind == 'schedule_error':
            raise OSError('SECRET_VALUE')
        return event(job_id, kind, *args, **kwargs)
    monkeypatch.setattr(env.db, 'event', fail_notice)
    scheduler = Scheduler(env.db, clock=lambda: TICK)
    scheduler._safe_tick()
    assert len(occs(env, good)) == 1 and scheduler.last_error
    assert not errors(env, bad) and 'SECRET_VALUE' not in caplog.text


def test_restart_and_concurrent_ticks_deduplicate_notice_and_good_occurrence(env):
    bad, good = pair(env)
    env.db.conn().execute("UPDATE schedules SET spec_json='broken' WHERE id=?", (bad,))
    def tick():
        Scheduler(DB(env.db.path), clock=lambda: TICK)._safe_tick()
    threads = [threading.Thread(target=tick) for _ in range(4)]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    tick()
    assert len(errors(env, bad)) == 1 and len(occs(env, good)) == 1
    assert not occs(env, bad) and len(env.db.jobs()) == 1


def test_new_failure_episode_after_success_gets_new_notice(env):
    bad, good = pair(env, recurring=True)
    original = sched(env, bad)['spec_json']
    scheduler = Scheduler(env.db, clock=lambda: TICK)
    env.db.conn().execute("UPDATE schedules SET spec_json='broken' WHERE id=?", (bad,))
    scheduler._safe_tick()
    env.db.conn().execute('UPDATE schedules SET spec_json=? WHERE id=?', (original, bad))
    scheduler._safe_tick()
    assert scheduler.last_error is None
    env.db.conn().execute("UPDATE schedules SET spec_json='broken' WHERE id=?", (bad,))
    scheduler.clock = lambda: TICK + 600
    scheduler._safe_tick()
    assert len(errors(env, bad)) == 2 and scheduler.last_error
    # Healthy pending occurrence is consolidated, not duplicated/sent.
    assert len(occs(env, good)) == 1 and occs(env, good)[0]['coalesced'] == 1


def test_expired_good_schedule_is_missed_while_bad_is_retained(env):
    bad, good = pair(env)
    env.db.conn().execute("UPDATE schedules SET spec_json='broken' WHERE id=?", (bad,))
    Scheduler(env.db, clock=lambda: TICK + 3600)._safe_tick()
    assert occs(env, good)[0]['status'] == 'missed' and not env.db.jobs()
    assert sched(env, bad)['next_fire_utc'] == DUE and not occs(env, bad)


def test_failed_schedule_does_not_clear_existing_jobs_or_reservations(env):
    bad, good = pair(env, recurring=True)
    scheduler = Scheduler(env.db, clock=lambda: TICK)
    scheduler._safe_tick()
    jid = occs(env, bad)[0]['job_id']
    assert env.db.reserve_next() is not None
    jobs = [dict(x) for x in env.db.rows('SELECT * FROM jobs ORDER BY id')]
    reservations = [dict(x) for x in env.db.rows('SELECT * FROM reservations ORDER BY resource')]
    env.db.conn().execute("UPDATE schedules SET spec_json='broken' WHERE id=?", (bad,))
    scheduler.clock = lambda: TICK + 600
    scheduler._safe_tick()
    assert [dict(x) for x in env.db.rows('SELECT * FROM jobs ORDER BY id')] == jobs
    assert [dict(x) for x in env.db.rows('SELECT * FROM reservations ORDER BY resource')] == reservations
    assert env.db.job(jid) and env.herdr.prompts == []


def test_base_exception_is_not_swallowed(env, monkeypatch):
    pair(env)
    scheduler = Scheduler(env.db, clock=lambda: TICK)
    def stop(*args): raise KeyboardInterrupt()
    monkeypatch.setattr(scheduler, '_fire', stop)
    with pytest.raises(KeyboardInterrupt): scheduler._safe_tick()
    assert env.db.jobs() == []


def test_every_failed_schedule_remains_due_and_gets_its_own_notice(env):
    bad, good = pair(env)
    env.db.conn().execute("UPDATE schedules SET spec_json='broken'")
    scheduler = Scheduler(env.db, clock=lambda: TICK)
    scheduler._safe_tick()
    assert '2 programación' in scheduler.last_error
    assert len(errors(env, bad)) == len(errors(env, good)) == 1
    assert not env.db.jobs() and not occs(env, bad) and not occs(env, good)
    assert sched(env, bad)['next_fire_utc'] == DUE
    assert sched(env, good)['next_fire_utc'] == DUE + 60


def test_global_due_query_failure_is_still_reported(env, monkeypatch):
    pair(env)
    scheduler = Scheduler(env.db, clock=lambda: TICK)
    def fail_query(*args): raise RuntimeError('database unavailable')
    monkeypatch.setattr(env.db, 'rows', fail_query)
    scheduler._safe_tick()
    assert scheduler.last_error and scheduler.last_tick is None
    assert env.db.one('SELECT count(*) n FROM jobs')['n'] == 0
