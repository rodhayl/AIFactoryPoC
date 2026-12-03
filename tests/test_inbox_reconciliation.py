"""Project-scoped recovery facts; only SQLite and inert source adapters."""
from dataclasses import replace
import re
from urllib.parse import urlencode

import pytest
from starlette.testclient import TestClient

from orchestrator.agent_inbox import Inbox, InboundError, InboundRefreshConflict
from orchestrator.db import DB
from orchestrator.web import create_app
from test_agent_inbox import inbox, source
from test_orchestrator import env  # noqa: F401
from test_workspace import HDR, InertDispatcher


def snapshot(box):
    return {t: [dict(r) for r in box.db.rows('SELECT * FROM ' + t)] for t in
            ('settings', 'inbound_sources', 'inbound_events', 'jobs', 'tasks', 'managed_bridges')}


def view(box, pid='demo', sid='read1'):
    return next(s for s in box.page(pid)['sources'] if s['id'] == sid)


def guarded(box, revision):
    return box.refresh('read1', expected_revision=revision)


@pytest.mark.parametrize('kind,fields', [
    ('herdr', {'herdr_name', 'pane_id', 'terminal_id', 'workspace_id', 'herdr_socket', 'project_path'}),
    ('codex', {'endpoint', 'thread_id', 'project_path'}),
    ('git', {'ref', 'receipt_path', 'project_path'}),
    ('bridge', {'state_path', 'expected_source', 'thread_id', 'project_path'}),
])
def test_identity_is_explicit_configuration_not_probe_or_confirmed_identity(env, kind, fields):
    box = inbox(env, source(kind))
    box._read = lambda *a: pytest.fail('GET never probes an identity')
    before = snapshot(box)
    item = view(box)
    assert item['identity_origin'] == 'active_configuration'
    assert set(item['identity']) == fields
    assert item['binding_fingerprint'] == source(kind).key(box.cfg)
    assert item['recovery']['code'] == 'NOT_READ'
    assert item['refresh_revision'] and item['failure_count'] == 0
    assert snapshot(box) == before


def test_original_binding_round_trip_recovers_same_cursor_evidence_and_preferences(env):
    box = inbox(env, clock=lambda: 1000)
    box.refresh('read1')
    original = box.cfg
    key = source().key(original)
    box.configure_interval('read1', 120, expected_revision=view(box)['interval_revision'])
    with box.db.tx() as c:
        c.execute('UPDATE inbound_sources SET checkpoint=? WHERE source_key=?', ('{"cursor":"retained-position"}', key))
    events = box.page('demo')['events']
    previous = snapshot(box)
    box.cfg = replace(box.cfg, inbound_sources={'read1': replace(source(), terminal_id='different')})
    page = box.page('demo')
    assert not page['events'] and len(page['retained_bindings']) == 1
    retained = page['retained_bindings'][0]
    assert retained['binding_fingerprint'] == key and retained['event_count'] == 1
    assert 'identity' not in retained and 'text' not in retained and 'checkpoint' not in retained
    assert view(box)['failure_count'] == 0 and view(box)['interval_origin'] == 'toml'
    assert snapshot(box) == previous
    box.cfg = original
    restored = Inbox(DB(box.db.path), original, box.herdr)
    assert restored.page('demo')['events'] == events
    assert restored.page('demo')['retained_bindings'] == []
    assert view(restored)['refresh_interval_s'] == 120
    assert snapshot(restored) == previous


def test_retired_binding_summary_stays_with_project_agent_and_assignment(env):
    box = inbox(env)
    other = replace(source(), id='other-secret', project_id='other', agent_id='secret-agent', assignment_id='secret-assignment')
    box.cfg = replace(box.cfg, inbound_sources={'read1': source(), other.id: other})
    box.refresh('read1'); box.refresh(other.id)
    box.cfg = replace(box.cfg, inbound_sources={})
    demo = box.page('demo')
    assert len(demo['retained_bindings']) == 1
    assert 'secret' not in str(demo)
    assert not box.page('demo', agent_id='missing')['retained_bindings']
    assert not box.page('demo', assignment_id='missing')['retained_bindings']
    assert len(box.page('other')['retained_bindings']) == 1


@pytest.mark.parametrize('broken', ['interval', 'failures', 'checkpoint'])
def test_bad_source_is_observable_and_does_not_starve_another_project(env, broken):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    bad = source()
    good = replace(source(), id='healthy', project_id='other')
    box.cfg = replace(box.cfg, inbound_sources={bad.id: bad, good.id: good})
    box.refresh('read1')
    key = bad.key(box.cfg)
    with box.db.tx() as c:
        c.execute('UPDATE inbound_sources SET next_refresh_at=0 WHERE source_key=?', (key,))
        if broken == 'checkpoint':
            c.execute('UPDATE inbound_sources SET checkpoint=? WHERE source_key=?', ('{"cursor":"pending","cursor":"other"}', key))
        else:
            c.execute('INSERT INTO settings(key,value) VALUES (?,?)', ('inbound.' + broken + '.' + key, 'PRIVATE-malformed'))
    retained = dict(box.db.one('SELECT * FROM inbound_sources WHERE source_key=?', (key,)))
    before = snapshot(box)
    current = view(box)
    assert current['recovery']['code'] == 'LOCAL_STATE_INVALID'
    assert current['status'] == 'CURRENT_SNAPSHOT'  # earlier evidence is not rewritten
    assert not current['refresh_revision'] and current['local_state_error']
    assert 'PRIVATE-malformed' not in str(box.page('demo'))
    assert snapshot(box) == before
    calls = []
    def read(s, cp):
        calls.append(s.id)
        return [], {'cursor': 'healthy-only'}, False
    box._read = read
    for _ in range(3):
        assert box.refresh_due()['status'] == 'CURRENT_SNAPSHOT'
        now[0] += 60
    assert calls == [good.id] * 3
    assert dict(box.db.one('SELECT * FROM inbound_sources WHERE source_key=?', (key,))) == retained
    assert len(box.page('demo')['events']) == 1
    assert view(box, 'other', 'healthy')['recovery']['code'] == 'RETAINED_SNAPSHOT'
    now[0] -= 60
    with pytest.raises(InboundError):
        box.refresh_due()  # no healthy source due does not disguise the error as NO_CHANGE


@pytest.mark.parametrize('change', ['binding', 'failure', 'observation', 'frequency', 'socket'])
def test_stale_manual_recheck_does_not_read_or_change_anything(env, change):
    box = inbox(env, clock=lambda: 1000)
    old = view(box)['refresh_revision']
    if change == 'binding':
        box.cfg = replace(box.cfg, inbound_sources={'read1': replace(source(), terminal_id='other')})
    elif change == 'socket':
        box.cfg = replace(box.cfg, herdr_socket='/different/socket')
    elif change == 'frequency':
        box.configure_interval('read1', 120, expected_revision=view(box)['interval_revision'])
    elif change == 'failure':
        def fail(*args):
            raise InboundError('Identidad no verificada')
        box._read = fail
        box.refresh('read1')
    else:
        box.refresh('read1')
    before = snapshot(box)
    box._read = lambda *a: pytest.fail('must not read a stale source')
    with pytest.raises(InboundRefreshConflict):
        guarded(box, old)
    assert snapshot(box) == before


def test_failure_changes_guard_without_advancing_cursor_version_and_backoff_is_visible(env):
    box = inbox(env, clock=lambda: 1000)
    box.refresh('read1')
    def fail(*args):
        raise InboundError('Identidad Herdr cambiada o ausente')
    box._read = fail
    row = dict(box.db.one('SELECT * FROM inbound_sources'))
    for _ in range(3):
        previous = view(box)['refresh_revision']
        guarded(box, previous)
        assert view(box)['refresh_revision'] != previous
    current = view(box)
    assert current['failure_count'] == 3 and current['backoff_multiplier'] == 4
    assert current['next_refresh_at'] == 1240 and current['recovery']['code'] == 'READ_FAILED'
    after = dict(box.db.one('SELECT * FROM inbound_sources'))
    assert after['version'] == row['version'] and after['checkpoint'] == row['checkpoint']
    seen = []
    def recover(s, cp):
        seen.append(cp)
        return [], cp, False
    box._read = recover
    assert guarded(box, current['refresh_revision'])['status'] == 'CURRENT_SNAPSHOT'
    assert seen == [{}] and view(box)['failure_count'] == 0
    assert len(box.page('demo')['events']) == 1


def test_http_guard_required_stale_rejected_and_current_recheck_is_passive(env):
    box = inbox(env)
    dispatcher = InertDispatcher()
    client = TestClient(create_app(box.cfg, box.db, dispatcher, box.herdr, b'x' * 32, inbox=box), client=('127.0.0.1', 5000))
    page = client.get('/inbox?project=demo', headers=HDR)
    assert page.status_code == 200 and 'Identidad configurada y origen' in page.text
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    revision = re.search(r'name="refresh_revision" value="([^"]+)"', page.text).group(1)
    form = {'csrf': token, 'refresh_revision': revision}
    before = snapshot(box)
    for extra in [{'refresh_revision': ''}, {'enabled': 'true'}, {'refresh_revision': 'invalid'}]:
        assert client.post('/inbox/read1/refresh', headers=HDR, data={**form, **extra}).status_code == 400
    duplicate = urlencode(list(form.items()) + [('refresh_revision', revision)])
    assert client.post('/inbox/read1/refresh', headers={**HDR, 'content-type': 'application/x-www-form-urlencoded'}, content=duplicate).status_code == 400
    assert snapshot(box) == before
    box.refresh('read1')
    before = snapshot(box)
    assert client.post('/inbox/read1/refresh', headers=HDR, data=form).status_code == 409
    assert snapshot(box) == before
    form['refresh_revision'] = view(box)['refresh_revision']
    assert client.post('/inbox/read1/refresh', headers=HDR, data=form, follow_redirects=False).status_code == 303
    assert not env.herdr.prompts and not dispatcher.wakes and not dispatcher.launches
    assert not box.db.rows('SELECT * FROM jobs')


@pytest.mark.parametrize('bad_due', ['corrupt', 'NaN', float('inf'), float('-inf'), 1e300])
def test_invalid_due_time_preserved_isolated_and_safe_in_http(env, bad_due):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    healthy = replace(source(), id='healthy', project_id='other')
    box.cfg = replace(box.cfg, inbound_sources={'read1': source(), healthy.id: healthy})
    box.refresh('read1')
    key = source().key(box.cfg)
    with box.db.tx() as c:
        c.execute('UPDATE inbound_sources SET next_refresh_at=? WHERE source_key=?', (bad_due, key))
    original = dict(box.db.one('SELECT * FROM inbound_sources WHERE source_key=?', (key,)))
    status = view(box)
    assert status['recovery']['code'] == 'LOCAL_STATE_INVALID'
    assert status['next_refresh_at'] is None and not status['refresh_revision']
    client = TestClient(create_app(box.cfg, box.db, InertDispatcher(), box.herdr, b'x' * 32, inbox=box), client=('127.0.0.1', 5000))
    assert client.get('/inbox?project=demo', headers=HDR).status_code == 200
    api = client.get('/api/inbox?project=demo', headers=HDR)
    assert api.status_code == 200 and api.json()['sources'][0]['local_state_error']
    with pytest.raises(InboundError, match='Próximo intento conservado inválido'):
        box.refresh('read1')
    with pytest.raises(InboundError, match='Próximo intento conservado inválido'):
        box.configure_interval('read1', 120, expected_revision=status['interval_revision'])
    assert box.refresh_due()['status'] == 'CURRENT_SNAPSHOT'
    assert box.page('other')['events'][0]['source_id'] == healthy.id
    assert dict(box.db.one('SELECT * FROM inbound_sources WHERE source_key=?', (key,))) == original
    with pytest.raises(InboundError, match='Próximo intento conservado inválido'):
        box.refresh_due()
