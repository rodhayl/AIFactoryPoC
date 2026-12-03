"""F4.3 bounded passive recovery. No network, agent sends, services or real data."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import threading

import pytest

from orchestrator.agent_inbox import Inbox, InboundError, event
from orchestrator.db import DB
from test_agent_inbox import inbox, source
from test_inbox_interval import save
from test_orchestrator import env  # noqa: F401


def failed(*args):
    raise OSError('unsafe transport text must not leak')


def valid(*args):
    return [event('event1', 'receipt', 'progress', 'Retained evidence')], {'cursor': 'saved'}, False


def row(box, sid='read1'):
    key = box.cfg.inbound_sources[sid].key(box.cfg)
    return dict(box.db.one('SELECT * FROM inbound_sources WHERE source_key=?', (key,)))


def failures(box, sid='read1'):
    key = 'inbound.failures.' + box.cfg.inbound_sources[sid].key(box.cfg)
    saved = box.db.one('SELECT value FROM settings WHERE key=?', (key,))
    return int(saved['value']) if saved else 0


def preferences(box):
    return [dict(r) for r in box.db.rows("SELECT * FROM settings WHERE key LIKE 'inbound.interval.%' ORDER BY key")]


def test_failed_read_keeps_cursor_evidence_and_version_not_no_change(env):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    box._read = valid
    assert box.refresh_due()['added'] == 1
    before = row(box)
    events = [dict(r) for r in env.db.rows('SELECT * FROM inbound_events')]
    box._read = failed
    now[0] = 1060
    assert box.refresh_due()['status'] == 'UNKNOWN'
    after = row(box)
    assert after['checkpoint'] == before['checkpoint'] and after['version'] == before['version']
    assert [dict(r) for r in env.db.rows('SELECT * FROM inbound_events')] == events
    assert 'unsafe transport' not in after['error']
    assert after['next_refresh_at'] == 1120 and failures(box) == 1
    assert not env.db.rows('SELECT * FROM jobs') and not env.herdr.prompts


def test_backoff_is_durable_capped_and_respects_configured_interval(env):
    now = [1000]
    box = inbox(env, replace(source(), refresh_interval_s=120), clock=lambda: now[0])
    box._read = failed
    for count in range(1, 10):
        assert box.refresh_due()['status'] == 'UNKNOWN'
        expected = now[0] + 120 * 2 ** min(count - 1, 6)
        assert row(box)['next_refresh_at'] == expected and failures(box) == count
        # Restart and the next scheduler tick must not perform any new read.
        box = Inbox(DB(env.db.path), box.cfg, env.herdr, clock=lambda: now[0])
        box._read = lambda *args: pytest.fail('persisted cooldown must survive restart')
        assert box.refresh_due()['status'] == 'NOT_DUE'
        now[0] = expected
        box._read = failed
    assert not env.herdr.prompts


def test_manual_recovery_clears_backoff_immediately_without_duplicate_events(env):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    box._read = valid
    box.refresh('read1')
    box._read = failed
    for count in range(1, 4):
        box.refresh('read1')
    assert row(box)['next_refresh_at'] == 1240
    now[0] = 1001
    box._read = valid
    assert box.refresh('read1') == {'status': 'CURRENT_SNAPSHOT', 'added': 0, 'error': None}
    assert row(box)['next_refresh_at'] == 1061 and failures(box) == 0
    assert row(box)['error'] is None
    assert len(env.db.rows('SELECT * FROM inbound_events')) == 1
    box._read = failed
    assert box.refresh('read1')['status'] == 'UNKNOWN'
    assert row(box)['next_refresh_at'] == 1061 and failures(box) == 1


def test_successful_reads_keep_normal_sixty_second_cadence(env):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    def read(*args):
        now[0] += 10
        return valid()
    box._read = read
    assert box.refresh_due()['status'] == 'CURRENT_SNAPSHOT'
    assert row(box)['next_refresh_at'] == 1060  # original scheduler claim, not 1070
    assert not env.db.rows("SELECT * FROM settings WHERE key LIKE 'inbound.failures.%'")
    now[0] = 1060
    assert box.refresh_due()['status'] == 'CURRENT_SNAPSHOT'
    assert row(box)['next_refresh_at'] == 1120


@pytest.mark.parametrize('recover', [False, True])
def test_local_frequency_change_during_read_uses_latest_value_without_overwrite(env, recover):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    box._read = failed
    box.refresh('read1')
    entered, release = threading.Event(), threading.Event()
    def pending(*args):
        entered.set()
        assert release.wait(5)
        return valid() if recover else failed()
    box._read = pending
    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(box.refresh, 'read1')
        try:
            assert entered.wait(2)
            now[0] = 1010
            save(box, 300)
            stored_preferences = preferences(box)
        finally:
            release.set()
        result = reading.result(timeout=2)
    assert result['status'] == ('CURRENT_SNAPSHOT' if recover else 'UNKNOWN')
    assert row(box)['next_refresh_at'] == 1010 + (300 if recover else 600)
    assert failures(box) == (0 if recover else 2)
    assert preferences(box) == stored_preferences
    assert json.loads(stored_preferences[0]['value'])['interval'] == 300


def test_manual_interval_change_reschedules_without_erasing_failure_history(env):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    box._read = failed
    for _ in range(3):
        box.refresh('read1')
    assert row(box)['next_refresh_at'] == 1240 and failures(box) == 3
    save(box, 30)
    assert row(box)['next_refresh_at'] == 1030 and failures(box) == 3
    now[0] = 1030
    box.refresh_due()
    assert row(box)['next_refresh_at'] == 1270 and failures(box) == 4
    save(box, None)
    assert row(box)['next_refresh_at'] == 1090
    box._read = valid
    box.refresh('read1')
    assert row(box)['next_refresh_at'] == 1090 and failures(box) == 0
    assert json.loads(preferences(box)[0]['value'])['interval'] is None


def test_older_failure_cannot_overwrite_newer_success_or_its_schedule(env):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    entered, release = threading.Event(), threading.Event()
    def pending_failure(*args):
        entered.set()
        assert release.wait(5)
        return failed()
    box._read = pending_failure
    other = Inbox(DB(env.db.path), box.cfg, env.herdr, clock=lambda: now[0])
    other._read = valid
    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(box.refresh, 'read1')
        try:
            assert entered.wait(2)
            now[0] = 1001
            assert other.refresh('read1')['added'] == 1
            after_success = row(other)
        finally:
            release.set()
        assert reading.result(timeout=2)['status'] == 'CONCURRENT_REFRESH'
    assert row(box) == after_success and failures(box) == 0
    assert len(env.db.rows('SELECT * FROM inbound_events')) == 1


def test_inflight_success_clears_a_concurrent_failure_without_losing_cursor(env):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    box._read = failed
    box.refresh('read1')
    entered, release = threading.Event(), threading.Event()
    def pending_success(*args):
        entered.set()
        assert release.wait(5)
        return valid()
    box._read = pending_success
    other = Inbox(DB(env.db.path), box.cfg, env.herdr, clock=lambda: now[0])
    other._read = failed
    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(box.refresh, 'read1')
        try:
            assert entered.wait(2)
            now[0] = 1001
            assert other.refresh('read1')['status'] == 'UNKNOWN'
            assert failures(other) == 2 and row(other)['next_refresh_at'] == 1121
        finally:
            release.set()
        assert reading.result(timeout=2)['status'] == 'CURRENT_SNAPSHOT'
    assert failures(box) == 0 and row(box)['next_refresh_at'] == 1061
    assert json.loads(row(box)['checkpoint']) == {'cursor': 'saved'}
    assert row(box)['error'] is None


def test_sources_and_rebound_id_do_not_inherit_each_others_failures(env):
    box = inbox(env, clock=lambda: 1000)
    other = replace(source(), id='other', assignment_id='other_assignment')
    box.cfg = replace(box.cfg, inbound_sources={'read1': source(), 'other': other})
    box._read = lambda s, cp: valid() if s.id == 'other' else failed()
    for _ in range(3):
        box.refresh('read1')
    assert box.refresh_due()['status'] == 'CURRENT_SNAPSHOT'
    assert failures(box, 'other') == 0 and row(box, 'other')['next_refresh_at'] == 1060
    old_key = source().key(box.cfg)
    rebound = replace(source(), assignment_id='new_assignment')
    box.cfg = replace(box.cfg, inbound_sources={'read1': rebound})
    assert box.refresh_due()['status'] == 'UNKNOWN'
    assert failures(box) == 1 and row(box)['next_refresh_at'] == 1060
    assert env.db.one('SELECT value FROM settings WHERE key=?', ('inbound.failures.' + old_key,))['value'] == '3'


@pytest.mark.parametrize('invalid', ['-1', 'true', '1.5', '{"interval":300}', ''])
def test_invalid_failure_counter_is_preserved_and_blocks_before_io_or_claim(env, invalid):
    box = inbox(env, clock=lambda: 1000)
    box._read = valid
    box.refresh('read1')
    key = 'inbound.failures.' + source().key(box.cfg)
    with env.db.tx() as c:
        c.execute('INSERT INTO settings(key,value) VALUES (?,?)', (key, invalid))
        c.execute('UPDATE inbound_sources SET next_refresh_at=0')
    before = row(box)
    box._read = lambda *args: pytest.fail('invalid durable state must fail before I/O')
    for action in (box.refresh_due, lambda: box.refresh('read1')):
        with pytest.raises(InboundError, match='recuperación inválido'):
            action()
        assert row(box) == before
        assert env.db.one('SELECT value FROM settings WHERE key=?', (key,))['value'] == invalid


def test_disabled_source_does_not_read_or_reset_failure_history(env):
    box = inbox(env, clock=lambda: 1000)
    box._read = failed
    box.refresh('read1')
    before = row(box)
    box.cfg = replace(box.cfg, inbound_sources={'read1': replace(source(), enabled=False)})
    box._read = lambda *args: pytest.fail('disabled source must not read')
    assert box.refresh_due()['status'] == 'NOT_DUE'
    with pytest.raises(InboundError, match='desactivada'):
        box.refresh('read1')
    assert row(box) == before and failures(box) == 1


def test_valid_paginated_result_resets_backoff_but_preserves_more_status(env):
    box = inbox(env, clock=lambda: 1000)
    box._read = failed
    for _ in range(3):
        box.refresh('read1')
    box._read = lambda *args: (valid()[0], {'cursor': 'page2'}, True)
    assert box.refresh('read1')['status'] == 'MORE'
    assert failures(box) == 0 and row(box)['next_refresh_at'] == 1060
    assert row(box)['status'] == 'MORE' and row(box)['error'] is None
    assert json.loads(row(box)['checkpoint']) == {'cursor': 'page2'}


@pytest.mark.parametrize('existing_row', [False, True])
def test_corrupt_due_source_is_isolated_without_writes_while_healthy_source_reads(env, existing_row):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    broken, healthy = replace(source(), id='a_broken'), replace(source(), id='z_healthy', assignment_id='healthy')
    box.cfg = replace(box.cfg, inbound_sources={broken.id: broken, healthy.id: healthy})
    key = broken.key(box.cfg)
    with env.db.tx() as c:
        c.execute('INSERT INTO settings(key,value) VALUES (?,?)', ('inbound.failures.' + key, 'corrupt'))
        if existing_row:
            c.execute('INSERT INTO inbound_sources(source_key,next_refresh_at) VALUES (?,?)', (key, 0))
    previous = row(box, broken.id) if existing_row else None
    calls = []
    def read(s, cp):
        calls.append(s.id)
        return valid()
    box._read = read
    for tick in range(3):
        assert box.refresh_due()['status'] == 'CURRENT_SNAPSHOT'
        now[0] += 60
    assert calls == [healthy.id] * 3
    assert env.db.one('SELECT value FROM settings WHERE key=?', ('inbound.failures.' + key,))['value'] == 'corrupt'
    if existing_row:
        assert row(box, broken.id) == previous
    else:
        assert env.db.one('SELECT * FROM inbound_sources WHERE source_key=?', (key,)) is None
    now[0] -= 60  # healthy source is not due: still report the broken source, no silent success
    with pytest.raises(InboundError, match='recuperación inválido'):
        box.refresh_due()
