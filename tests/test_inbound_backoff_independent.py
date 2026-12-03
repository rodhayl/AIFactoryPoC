"""Independent contract probes. Synthetic data only; source tree remains read-only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import threading

import pytest
from orchestrator.agent_inbox import Inbox, InboundError, event
from orchestrator.db import DB
from orchestrator.scheduling import Scheduler
from test_orchestrator import env  # noqa: F401
from test_agent_inbox import inbox, source
from test_inbox_interval import save


def ok(*args):
    return [event('e1', 'receipt', 'progress', 'independent synthetic evidence')], {'cursor': 'opaque'}, False


def fail(*args):
    raise TimeoutError('SECRET do not expose')


def state(box, sid='read1'):
    key = box.cfg.inbound_sources[sid].key(box.cfg)
    return dict(box.db.one('SELECT * FROM inbound_sources WHERE source_key=?', (key,)))


def count(box, sid='read1'):
    key = 'inbound.failures.' + box.cfg.inbound_sources[sid].key(box.cfg)
    row = box.db.one('SELECT value FROM settings WHERE key=?', (key,))
    return int(row['value']) if row else 0


def preferences(box):
    return [dict(row) for row in box.db.rows("SELECT * FROM settings WHERE key LIKE 'inbound.interval.%'")]


@pytest.mark.parametrize('interval', [30, 60, 3600])
@pytest.mark.parametrize('recover', [False, True])
def test_current_preference_change_reset_and_repeat_during_io(env, interval, recover):
    now = [1000]
    box = inbox(env, source(refresh_interval_s=interval), clock=lambda: now[0])
    save(box, 120)
    box._read = fail
    for _ in range(7):
        assert box.refresh('read1')['status'] == 'UNKNOWN'
    entered, release = threading.Event(), threading.Event()
    def pending(*args):
        entered.set()
        assert release.wait(5)
        return ok() if recover else fail()
    box._read = pending
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(box.refresh, 'read1')
        try:
            assert entered.wait(2)
            now[0] = 1010
            save(box, None)
            schedule = state(box)['next_refresh_at']
            now[0] = 1011
            save(box, None)
            assert state(box)['next_refresh_at'] == schedule
            original_preferences = preferences(box)
            now[0] = 1020
        finally:
            release.set()
        assert future.result(2)['status'] == ('CURRENT_SNAPSHOT' if recover else 'UNKNOWN')
    assert preferences(box) == original_preferences
    assert count(box) == (0 if recover else 8)
    assert state(box)['next_refresh_at'] == 1020 + interval * (1 if recover else 64)


@pytest.mark.parametrize('local', [None, 30, 3600])
def test_no_error_cadence_uses_initial_claim_with_slow_success(env, local):
    now = [1000]
    box = inbox(env, source(refresh_interval_s=120), clock=lambda: now[0])
    if local is not None:
        save(box, local)
        now[0] += local
    start = now[0]
    def slow(*args):
        now[0] += 20
        return ok()
    box._read = slow
    assert box.refresh_due()['status'] == 'CURRENT_SNAPSHOT'
    assert state(box)['next_refresh_at'] == start + (local or 120)
    assert count(box) == 0


def test_two_inflight_failures_are_counted_atomically_without_cursor_change(env):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    box._read = ok
    box.refresh('read1')
    before = state(box)
    barrier = threading.Barrier(2)
    def synchronized_failure(*args):
        barrier.wait(timeout=3)
        return fail()
    box._read = synchronized_failure
    other = Inbox(DB(box.db.path), box.cfg, box.herdr, clock=box.clock)
    other._read = synchronized_failure
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(b.refresh, 'read1') for b in (box, other)]
        assert [f.result(4)['status'] for f in futures] == ['UNKNOWN', 'UNKNOWN']
    assert count(box) == 2 and state(box)['next_refresh_at'] == 1120
    assert state(box)['checkpoint'] == before['checkpoint']
    assert state(box)['version'] == before['version']
    assert len(box.db.rows('SELECT * FROM inbound_events')) == 1


@pytest.mark.parametrize('late', ['success', 'failure'])
def test_two_readers_success_commits_first_late_result_cannot_mutate(env, late):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    save(box, 300)
    box._read = fail
    box.refresh('read1')
    entered, release = threading.Event(), threading.Event()
    def pending(*args):
        entered.set()
        assert release.wait(5)
        return ok() if late == 'success' else fail()
    box._read = pending
    other = Inbox(DB(box.db.path), box.cfg, box.herdr, clock=box.clock)
    other._read = ok
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(box.refresh, 'read1')
        try:
            assert entered.wait(2)
            now[0] = 1001
            other.refresh('read1')
            saved = state(box)
            saved_settings = [dict(r) for r in box.db.rows('SELECT * FROM settings ORDER BY key')]
        finally:
            release.set()
        assert future.result(2)['status'] == 'CONCURRENT_REFRESH'
    assert state(box) == saved
    assert [dict(r) for r in box.db.rows('SELECT * FROM settings ORDER BY key')] == saved_settings
    assert count(box) == 0 and saved['next_refresh_at'] == 1301


@pytest.mark.parametrize('kind', ['project_path', 'herdr_socket', 'assignment_id', 'agent_id'])
def test_counter_identity_isolates_every_full_binding_dimension(env, kind):
    box = inbox(env, clock=lambda: 1000)
    box._read = fail
    for _ in range(4):
        box.refresh('read1')
    old_key = source().key(box.cfg)
    if kind == 'project_path':
        project = replace(box.cfg.projects['demo'], path=box.cfg.projects['demo'].path/'another')
        box.cfg = replace(box.cfg, projects={'demo': project})
    elif kind == 'herdr_socket':
        box.cfg = replace(box.cfg, herdr_socket='/synthetic/other/socket')
    else:
        box.cfg = replace(box.cfg, inbound_sources={'read1': replace(source(), **{kind: 'newidentity'})})
    box._read = ok
    assert box.refresh_due()['status'] == 'CURRENT_SNAPSHOT'
    assert count(box) == 0 and state(box)['next_refresh_at'] == 1060
    assert box.db.one('SELECT value FROM settings WHERE key=?', ('inbound.failures.'+old_key,))['value'] == '4'


def test_success_transaction_rolls_back_failure_reset_if_event_commit_fails(env):
    box = inbox(env, clock=lambda: 1000)
    box._read = fail
    for _ in range(3):
        box.refresh('read1')
    before = state(box)
    def invalid_event(*args):
        events, cp, more = ok()
        del events[0]['kind']
        return events, cp, more
    box._read = invalid_event
    with pytest.raises(KeyError):
        box.refresh('read1')
    assert count(box) == 3
    assert state(box) == before
    assert not box.db.rows('SELECT * FROM inbound_events')


@pytest.mark.parametrize('corrupt', [False, True])
def test_one_corrupt_counter_does_not_starve_healthy_due_sources(env, corrupt):
    """Corrupt state must fail closed for its own binding, not the entire inbox."""
    now = [1000]
    broken = source(id='a_broken')
    healthy = source(id='z_healthy', assignment_id='other_assignment')
    box = inbox(env, broken, clock=lambda: now[0])
    box.cfg = replace(box.cfg, inbound_sources={broken.id: broken, healthy.id: healthy})
    box._read = ok
    for sid in (broken.id, healthy.id):
        box.refresh(sid)
    key = broken.key(box.cfg)
    with box.db.tx() as c:
        c.execute('UPDATE inbound_sources SET next_refresh_at=0')
        if corrupt:
            c.execute('INSERT INTO settings(key,value) VALUES (?,?)', ('inbound.failures.'+key, 'corrupt'))
    broken_before = state(box, broken.id)
    calls = []
    def observe(s, checkpoint):
        calls.append(s.id)
        if corrupt and s.id == broken.id:
            pytest.fail('Corrupt binding must not perform I/O')
        return ok()
    box._read = observe
    scheduler = Scheduler(box.db, clock=box.clock, on_tick=box.refresh_due)
    for _ in range(4):
        scheduler._safe_passive_tick()
        now[0] += 5
    if corrupt:
        assert state(box, broken.id) == broken_before
        assert box.db.one('SELECT value FROM settings WHERE key=?', ('inbound.failures.'+key,))['value'] == 'corrupt'
    assert healthy.id in calls, f'Healthy source starved: calls={calls}, healthy={state(box, healthy.id)}'
    assert not box.db.rows('SELECT * FROM jobs') and not box.herdr.prompts
