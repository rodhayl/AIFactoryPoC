"""Durable passive-read frequency settings. Synthetic sources, no external I/O."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import re
import threading
from urllib.parse import urlencode

import pytest
from starlette.testclient import TestClient

from orchestrator.agent_inbox import Inbox, InboundError, InboundSettingsConflict
from orchestrator.db import DB
from orchestrator.web import create_app
from test_agent_inbox import inbox, source
from test_orchestrator import env  # noqa: F401
from test_workspace import HDR, InertDispatcher


def settings(box, sid='read1'):
    return next(s for s in box.page('demo')['sources'] if s['id'] == sid)


def save(box, interval, sid='read1'):
    return box.configure_interval(sid, interval, expected_revision=settings(box, sid)['interval_revision'])


def test_setting_is_durable_preserves_identity_cursor_and_observations(env):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    box.refresh('read1')
    previous = dict(env.db.one('SELECT * FROM inbound_sources'))
    page = box.page('demo')
    assert settings(box)['interval_origin'] == 'toml'
    result = save(box, 300)
    assert result['refresh_interval_s'] == 300 and result['interval_origin'] == 'local'
    after = dict(env.db.one('SELECT * FROM inbound_sources'))
    assert after.pop('next_refresh_at') == 1300
    previous.pop('next_refresh_at')
    assert after == previous
    assert box.page('demo')['events'] == page['events']
    assert not box.page('demo', cursor=page['cursor'])['events']
    assert box.cfg.inbound_sources['read1'].refresh_interval_s == 60
    restored = Inbox(DB(env.db.path), box.cfg, env.herdr, clock=lambda: now[0])
    assert settings(restored)['refresh_interval_s'] == 300
    assert restored.refresh_due()['status'] == 'NOT_DUE'
    now[0] = 1300
    assert restored.refresh_due()['status'] == 'CURRENT_SNAPSHOT'
    assert settings(restored)['next_refresh_at'] == 1600
    assert not env.db.rows('SELECT * FROM jobs') and not env.herdr.prompts


def test_shortening_reset_and_repeated_save_do_not_erase_data_or_postpone_same_value(env):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    box.refresh('read1')
    old = save(box, 300)
    now[0] = 1010
    save(box, 30)
    assert settings(box)['next_refresh_at'] == 1040
    now[0] = 1020
    save(box, 30)
    assert settings(box)['next_refresh_at'] == 1040
    result = save(box, None)
    assert result['refresh_interval_s'] == 60 and result['interval_origin'] == 'toml'
    assert settings(box)['next_refresh_at'] == 1080
    with pytest.raises(InboundSettingsConflict):
        box.configure_interval('read1', 300, expected_revision=old['interval_revision'])
    assert len(box.page('demo')['events']) == 1


@pytest.mark.parametrize('invalid', [True, False, 0, 29, 3601, -1, 30.0, '60', float('nan'), float('inf'), {}, []])
def test_core_rejects_invalid_values_without_writes(env, invalid):
    box = inbox(env)
    with pytest.raises(InboundError):
        save(box, invalid)
    assert not env.db.rows('SELECT * FROM settings')
    assert not env.db.rows('SELECT * FROM inbound_sources')


def test_stale_forms_rebinding_and_toml_change_fail_closed(env):
    box = inbox(env)
    before = settings(box)
    save(box, 300)
    with pytest.raises(InboundSettingsConflict):
        box.configure_interval('read1', 30, expected_revision=before['interval_revision'])
    current = settings(box)
    changed = replace(source(), refresh_interval_s=120)
    box.cfg = replace(box.cfg, inbound_sources={'read1': changed})
    assert settings(box)['refresh_interval_s'] == 300
    with pytest.raises(InboundSettingsConflict):
        box.configure_interval('read1', 30, expected_revision=current['interval_revision'])
    save(box, None)
    assert settings(box)['refresh_interval_s'] == 120
    current = settings(box)
    changed = replace(changed, assignment_id='another-assignment')
    box.cfg = replace(box.cfg, inbound_sources={'read1': changed})
    assert settings(box)['refresh_interval_s'] == 120
    assert settings(box)['interval_origin'] == 'toml'
    with pytest.raises(InboundSettingsConflict):
        box.configure_interval('read1', 30, expected_revision=current['interval_revision'])


def test_disabled_sources_stay_disabled_and_other_sources_keep_their_interval(env):
    box = inbox(env, replace(source(), enabled=False))
    other = replace(source(), id='other')
    box.cfg = replace(box.cfg, inbound_sources={**box.cfg.inbound_sources, 'other': other})
    save(box, 30)
    assert settings(box)['enabled'] is False
    assert settings(box, 'other')['refresh_interval_s'] == 60
    with pytest.raises(InboundError):
        box.refresh('read1')
    assert box.refresh_due()['status'] == 'CURRENT_SNAPSHOT'
    assert {e['source_id'] for e in box.page('demo')['events']} == {'other'}


def test_configuration_during_read_is_nonblocking_and_retains_inflight_result(env):
    box = inbox(env, clock=lambda: 1000)
    entered, release = threading.Event(), threading.Event()
    def slow_read(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return 'In-flight evidence'
    env.herdr.agent_read_visible = slow_read
    with ThreadPoolExecutor(max_workers=2) as pool:
        reading = pool.submit(box.refresh, 'read1')
        try:
            assert entered.wait(2)
            changed = pool.submit(save, box, 300)
            assert changed.result(timeout=2)['refresh_interval_s'] == 300
        finally:
            release.set()
        assert reading.result(timeout=2)['added'] == 1
    assert settings(box)['next_refresh_at'] == 1300
    assert box.page('demo')['events'][0]['text'] == 'In-flight evidence'


def test_corrupt_local_override_fails_closed(env):
    box = inbox(env)
    key = 'inbound.interval.' + source().key(box.cfg)
    with env.db.tx() as c:
        c.execute('INSERT INTO settings(key,value) VALUES (?,?)', (key, '{"interval":true,"revision":1}'))
    env.herdr.agent_read_visible = lambda *a, **k: pytest.fail('must not read malformed settings')
    with pytest.raises(InboundError):
        box.refresh('read1')
    assert not env.db.rows('SELECT * FROM inbound_sources')


@pytest.fixture
def http(env):
    now = [1000]
    box = inbox(env, clock=lambda: now[0])
    dispatcher = InertDispatcher()
    app = create_app(box.cfg, env.db, dispatcher, env.herdr, b'q' * 32, inbox=box)
    return TestClient(app, client=('127.0.0.1', 5000)), box, dispatcher


def form(http, **overrides):
    c, box, _ = http
    html = c.get('/inbox?project=demo', headers=HDR).text
    token = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    return {'csrf': token, 'action': 'save', 'refresh_interval_s': '300',
            'interval_revision': settings(box)['interval_revision'], **overrides}


def test_ui_form_and_api_expose_effective_cadence_not_git_or_task_clocks(http, env):
    c, box, dispatcher = http
    html = c.get('/inbox?project=demo', headers=HDR).text
    assert 'action="/inbox/read1/interval"' in html
    assert 'min="30" max="3600" step="1" required' in html
    assert 'no cambia la vigilancia Git, las tareas' in html
    tables = ['jobs', 'tasks', 'task_revisions', 'schedules', 'schedule_revisions', 'occurrences', 'managed_bridges']
    before = {table: [dict(r) for r in env.db.rows('SELECT * FROM ' + table)] for table in tables}
    response = c.post('/inbox/read1/interval', headers=HDR, data=form(http), follow_redirects=False)
    assert response.status_code == 303
    assert response.headers['location'] == '/inbox?project=demo&agent=existing&assignment=assignment1&notice=interval_saved'
    html = c.get(response.headers['location'], headers=HDR).text
    assert 'Frecuencia de lectura guardada' in html and 'intervalo mínimo 300 s' in html
    assert 'ajuste web guardado' in html
    payload = c.get('/api/inbox?project=demo', headers=HDR).json()
    assert payload['sources'][0]['refresh_interval_s'] == 300
    assert payload['sources'][0]['configured_refresh_interval_s'] == 60
    assert not payload['events'] and not dispatcher.wakes and not dispatcher.launches
    assert {table: [dict(r) for r in env.db.rows('SELECT * FROM ' + table)] for table in tables} == before
    assert not env.herdr.prompts


@pytest.mark.parametrize('route', ['/inbox/read1/interval', '/api/inbox/read1/interval'])
@pytest.mark.parametrize('value', ['', '0', '29', '3601', '-30', '30.0', 'NaN', 'Inf', '6e1', '６０', ' 60', '+60', '9'*5000])
def test_http_invalid_frequency_rejected_without_writes(http, env, route, value):
    c, _, _ = http
    response = c.post(route, headers=HDR, data=form(http, refresh_interval_s=value))
    assert response.status_code == 400
    assert not env.db.rows('SELECT * FROM settings')
    assert not env.db.rows('SELECT * FROM inbound_sources')


@pytest.mark.parametrize('value', ['30', '3600'])
def test_api_boundaries_reset_restart_and_stale(http, env, value):
    c, box, _ = http
    submitted = form(http, refresh_interval_s=value)
    response = c.post('/api/inbox/read1/interval', headers=HDR, data=submitted)
    assert response.status_code == 200 and response.json()['refresh_interval_s'] == int(value)
    stale = c.post('/api/inbox/read1/interval', headers=HDR, data=submitted)
    assert stale.status_code == 409 and stale.json()['error'] == 'stale_interval'
    assert settings(Inbox(DB(env.db.path), box.cfg, env.herdr))['refresh_interval_s'] == int(value)
    reset = c.post('/api/inbox/read1/interval', headers=HDR, data=form(http, action='reset', refresh_interval_s='invalid-ignored'))
    assert reset.status_code == 200 and reset.json()['refresh_interval_s'] == 60
    assert reset.json()['interval_origin'] == 'toml'


def test_frequency_auth_csrf_origin_method_and_scope_guards(http, env):
    c, _, _ = http
    submitted = form(http)
    for route in ['/inbox/read1/interval', '/api/inbox/read1/interval']:
        assert c.get(route, headers=HDR).status_code == 405
        assert c.post(route, data=submitted).status_code == 403
        assert c.post(route, headers=HDR, data={**submitted, 'csrf': 'wrong'}).status_code == 403
        assert c.post(route, headers={**HDR, 'origin': 'https://other.example'}, data=submitted).status_code == 403
    assert c.post('/inbox/absent/interval', headers=HDR, data=submitted).status_code == 404
    for extra in [{'enabled': 'true'}, {'project': 'other'}, {'state_path': '/etc/passwd'}, {'action': 'enable'}, {'interval_revision': 'garbage'}]:
        assert c.post('/inbox/read1/interval', headers=HDR, data={**submitted, **extra}).status_code == 400
    duplicate = urlencode(list(submitted.items()) + [('refresh_interval_s', '60')])
    assert c.post('/inbox/read1/interval', headers={**HDR, 'content-type': 'application/x-www-form-urlencoded'}, content=duplicate).status_code == 400
    assert not env.db.rows('SELECT * FROM settings')


def test_http_does_not_expose_settings_diagnostic(http, monkeypatch):
    c, box, _ = http
    submitted = form(http)
    def broken(*args, **kwargs):
        raise InboundError('secret-diagnostic-do-not-serve')
    monkeypatch.setattr(box, 'configure_interval', broken)
    for route in ['/inbox/read1/interval', '/api/inbox/read1/interval']:
        response = c.post(route, headers=HDR, data=submitted)
        assert response.status_code == 400 and 'secret-diagnostic' not in response.text
