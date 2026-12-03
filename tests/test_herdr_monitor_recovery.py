"""Passive Herdr recovery; no native agent/provider calls."""
from dataclasses import replace

import pytest

from orchestrator import engine as engine_mod
from orchestrator.herdr import HerdrTimeout
from test_orchestrator import env, submit


def test_persistent_errors_back_off_without_resending_or_releasing(env, monkeypatch):
    jid, _ = submit(env)
    assert env.db.reserve_next() == jid
    env.db.update_job(jid, status='running', sent_at=1000)
    clock = [1000.0]
    calls = []
    env.engine.cfg = replace(env.cfg, poll_interval_s=1)
    monkeypatch.setattr(engine_mod, 'SLICE_S', 20)
    monkeypatch.setattr(engine_mod.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(engine_mod, 'now', lambda: clock[0])
    env.engine.sleep = lambda duration: clock.__setitem__(0, clock[0] + duration)
    def unavailable(name):
        calls.append(clock[0])
        raise HerdrTimeout('timeout', 'private raw provider text must not be retained')
    env.herdr.agent_get = unavailable
    assert env.engine.n_monitor({'job_id': jid}) == {'route': 'monitor'}
    assert calls == [1000.0, 1003.0, 1009.0]
    assert env.herdr.prompts == []
    assert env.db.rows('SELECT * FROM reservations WHERE job_id=?', (jid,))
    assert env.db.job(jid)['status'] == 'running'
    events = env.db.events(jid)
    assert len([e for e in events if e['kind'] == 'herdr_monitor_error']) == 1
    assert 'private raw provider text' not in str([dict(e) for e in events])

from orchestrator import herdr_recovery as recovery
from orchestrator.db import DB
from orchestrator.herdr import HerdrError, HerdrUnavailable
from test_orchestrator import write_result
import json


def monitor_env(env, monkeypatch, *, slice_s=20, start=1000.0):
    jid, _ = submit(env)
    assert env.db.reserve_next() == jid
    env.db.update_job(jid, status='running', sent_at=start)
    clock = [start]
    env.engine.cfg = replace(env.cfg, poll_interval_s=1)
    monkeypatch.setattr(engine_mod, 'SLICE_S', slice_s)
    monkeypatch.setattr(engine_mod.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(engine_mod, 'now', lambda: clock[0])
    env.engine.sleep = lambda duration: clock.__setitem__(0, clock[0] + duration)
    return jid, clock


def test_restart_keeps_deadline_and_failure_streak(env, monkeypatch):
    jid, clock = monitor_env(env, monkeypatch, slice_s=2)
    calls = []
    def read(name):
        calls.append(clock[0])
        raise HerdrUnavailable('socket_not_found', 'unavailable')
    env.herdr.agent_get = read
    assert env.engine.n_monitor({'job_id': jid}) == {'route': 'monitor'}
    saved = recovery.observe(env.db, jid)
    assert (saved.failures, saved.next_check) == (1, 1003)
    env.engine = env.new_engine()
    env.engine.db = DB(env.cfg.data_dir / 'app.sqlite')
    env.engine.cfg = replace(env.cfg, poll_interval_s=1)
    env.engine.sleep = lambda duration: clock.__setitem__(0, clock[0] + duration)
    assert env.engine.n_monitor({'job_id': jid}) == {'route': 'monitor'}
    assert calls == [1000, 1003]
    saved = recovery.observe(env.db, jid)
    assert (saved.failures, saved.next_check) == (2, 1009)


def test_first_valid_read_resets_normal_poll_cadence(env, monkeypatch):
    jid, clock = monitor_env(env, monkeypatch, slice_s=7)
    calls = []
    def read(name):
        calls.append(clock[0])
        if len(calls) == 1:
            raise HerdrTimeout('timeout', 'unavailable')
        return {'agent_status': 'working', 'terminal_id': 't1'}
    env.herdr.agent_get = read
    assert env.engine.n_monitor({'job_id': jid}) == {'route': 'monitor'}
    assert calls == [1000, 1003, 1004, 1005, 1006]
    assert recovery.observe(env.db, jid).failures == 0
    assert recovery.observe(env.db, jid).next_check == 0
    assert len([e for e in env.db.events(jid) if e['kind'] == 'herdr_monitor_recovered']) == 1


def test_bound_local_result_is_processed_during_delayed_read(env, monkeypatch):
    jid, clock = monitor_env(env, monkeypatch)
    recovery.failed(env.db, jid, recovery.observe(env.db, jid), HerdrTimeout('timeout', 'x'), at=1000, interval=10)
    calls = []
    def never_read(name):
        calls.append(name)
        pytest.fail('passive transport should remain delayed')
    env.herdr.agent_get = never_read
    def sleep(duration):
        clock[0] += duration
        write_result(env, jid)
    env.engine.sleep = sleep
    result = env.engine.n_monitor({'job_id': jid})
    assert result['route'] == 'finalize' and result['outcome'] == 'succeeded'
    assert clock[0] == 1001
    assert calls == []
    assert env.herdr.prompts == []


@pytest.mark.parametrize('error', [HerdrUnavailable('connection_failed','x'), HerdrTimeout('timeout','x'), HerdrError('unknown_error','x')])
def test_failures_reach_existing_64_interval_ceiling_without_stopping(env, error):
    jid, _ = submit(env)
    at = 1000
    expected = [6, 12, 24, 48, 96, 128, 128, 128]
    for delay in expected:
        prior = recovery.observe(env.db, jid)
        assert recovery.failed(env.db, jid, prior, error, at=at, interval=2)
        current = recovery.observe(env.db, jid)
        assert current.next_check == at + delay
        at = current.next_check
    assert current.failures == len(expected)
    assert env.db.job(jid)['status'] == 'queued'


def test_late_failure_cannot_overwrite_success_from_other_connection(env):
    jid, _ = submit(env)
    old = recovery.observe(env.db, jid)
    other = DB(env.cfg.data_dir / 'app.sqlite')
    assert recovery.succeeded(other, jid, old, at=1002)
    saved = recovery.observe(env.db, jid)
    assert not recovery.failed(env.db, jid, old, HerdrTimeout('timeout','late'), at=1003, interval=1)
    assert recovery.observe(env.db, jid) == saved


def test_two_concurrent_failures_advance_once(env):
    jid, _ = submit(env)
    old = recovery.observe(env.db, jid)
    assert recovery.failed(env.db, jid, old, HerdrError('x','x'), at=1001, interval=1)
    assert not recovery.failed(env.db, jid, old, HerdrError('x','x'), at=1002, interval=1)
    assert recovery.observe(env.db, jid).failures == 1


def test_other_job_remains_independent(env):
    a, _ = submit(env)
    b, _ = submit(env, 'b'*20)
    recovery.failed(env.db, a, recovery.observe(env.db,a), HerdrTimeout('timeout','x'), at=1000, interval=1)
    assert recovery.observe(env.db, a).next_check == 1003
    assert recovery.observe(env.db, b).next_check == 0


@pytest.mark.parametrize('raw', ['broken', '[]', '{"version":true}', '{"version":1,"failures":false}',
    '{"version":1,"failures":1,"next_check":NaN,"last_attempt":1,"error":"timeout","generation":"a"}',
    '{"version":1,"failures":-1,"next_check":1,"last_attempt":1,"error":"timeout","generation":"a"}',
    '{"version":1,"failures":0,"next_check":2,"last_attempt":1,"error":null,"generation":"a"}'])
def test_corrupt_state_preserved_without_transport_or_log_storm(env, monkeypatch, raw):
    jid, clock = monitor_env(env, monkeypatch, slice_s=4)
    key = 'herdr_monitor:'+jid
    env.db.conn().execute('INSERT INTO settings(key,value) VALUES(?,?)', (key,raw))
    env.herdr.agent_get = lambda name: pytest.fail('corrupt state must not reach transport')
    assert env.engine.n_monitor({'job_id':jid}) == {'route':'monitor'}
    assert env.db.one('SELECT value FROM settings WHERE key=?',(key,))['value'] == raw
    assert len([e for e in env.db.events(jid) if e['kind']=='herdr_monitor_invalid']) == 1
    assert env.db.rows('SELECT * FROM reservations WHERE job_id=?',(jid,))
    write_result(env,jid)
    assert env.engine.n_monitor({'job_id':jid})['outcome']=='succeeded'


def test_terminal_transition_does_not_get_mutated_by_late_failure(env):
    jid,_=submit(env)
    prior=recovery.observe(env.db,jid)
    env.db.update_job(jid,status='succeeded',status_detail='done')
    assert not recovery.failed(env.db,jid,prior,HerdrTimeout('timeout','x'),at=1000,interval=1)
    assert recovery.observe(env.db,jid).raw is None
    assert env.db.job(jid)['status_detail']=='done'


def test_missing_agent_is_not_a_transport_error(env, monkeypatch):
    jid,clock=monitor_env(env,monkeypatch)
    env.herdr.agent_get=lambda name:None
    assert env.engine.n_monitor({'job_id':jid})=={'route':'resolve_stuck','reason':'agent_lost'}
    assert recovery.observe(env.db,jid).failures==0


def test_permission_block_is_not_quota_failure_or_retry_prompt(env, monkeypatch):
    jid,clock=monitor_env(env,monkeypatch,slice_s=2)
    env.herdr.agent_get=lambda name:{'agent_status':'blocked','terminal_id':'t1'}
    assert env.engine.n_monitor({'job_id':jid})=={'route':'monitor'}
    assert env.db.job(jid)['status']=='blocked'
    assert recovery.observe(env.db,jid).failures==0
    assert env.herdr.prompts==[]


def test_recovery_never_erases_blocked_reason_or_pause(env, monkeypatch):
    jid,clock=monitor_env(env,monkeypatch,slice_s=4)
    env.db.set_paused(True,'test')
    env.db.update_job(jid,status='blocked',blocked_reason='permission')
    calls=[]
    def read(name):
        calls.append(clock[0])
        if len(calls)==1:raise HerdrTimeout('timeout','x')
        return {'agent_status':'blocked','terminal_id':'t1'}
    env.herdr.agent_get=read
    env.engine.n_monitor({'job_id':jid})
    assert env.db.job(jid)['status']=='blocked'
    assert env.db.job(jid)['blocked_reason']
    assert env.db.paused()


def test_success_heals_concurrent_failure_but_not_newer_success(env):
    jid,_=submit(env)
    old=recovery.observe(env.db,jid)
    recovery.failed(env.db,jid,old,HerdrTimeout('timeout','x'),at=1001,interval=1)
    assert recovery.succeeded(env.db,jid,old,at=1002)
    saved=recovery.observe(env.db,jid)
    assert saved.failures==0
    assert not recovery.succeeded(env.db,jid,old,at=1003)
    assert recovery.observe(env.db,jid)==saved
    assert len([e for e in env.db.events(jid) if e['kind']=='herdr_monitor_recovered'])==1


def test_success_does_not_overwrite_concurrently_corrupted_state(env):
    jid,_=submit(env)
    old=recovery.observe(env.db,jid)
    env.db.conn().execute('INSERT INTO settings(key,value) VALUES (?,?)',('herdr_monitor:'+jid,'broken'))
    assert not recovery.succeeded(env.db,jid,old,at=1000)
    assert env.db.one('SELECT value FROM settings WHERE key=?',('herdr_monitor:'+jid,))['value']=='broken'


def test_observed_idle_does_not_mark_job_succeeded(env,monkeypatch):
    jid,clock=monitor_env(env,monkeypatch,slice_s=2)
    env.herdr.agent_get=lambda name:{'agent_status':'idle','terminal_id':'t1'}
    result=env.engine.n_monitor({'job_id':jid})
    assert result=={'route':'resolve_stuck','reason':'no_result'}
    assert env.db.job(jid)['status']=='running'
    assert env.db.rows('SELECT * FROM reservations WHERE job_id=?',(jid,))


@pytest.mark.parametrize('status', ['succeeded','failed','cancelled'])
def test_invalid_notice_preserves_terminal_detail(env,status):
    jid,_=submit(env)
    env.db.update_job(jid,status=status,status_detail='terminal evidence')
    recovery.invalid_notice(env.db,jid)
    assert env.db.job(jid)['status_detail']=='terminal evidence'
    assert not [e for e in env.db.events(jid) if e['kind']=='herdr_monitor_invalid']


def test_valid_state_clears_corruption_notice_in_transaction(env):
    jid,_=submit(env)
    recovery.invalid_notice(env.db,jid)
    assert env.db.job(jid)['status_detail']==recovery.INVALID_DETAIL
    assert recovery.succeeded(env.db,jid,recovery.observe(env.db,jid),at=1000)
    assert env.db.job(jid)['status_detail']!=recovery.INVALID_DETAIL
    assert len([e for e in env.db.events(jid) if e['kind']=='herdr_monitor_recovered'])==1
