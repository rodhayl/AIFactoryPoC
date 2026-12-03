"""F4.1 local state and HTTP checks. No external agent, provider or service."""
import json
import socket
import sqlite3

import pytest

from orchestrator import operational_diagnostics as diagnostics
from test_workspace import env, job, client, HDR, AT


def test_metrics_use_full_filtered_population_not_first_page(env):
    for n in range(31):
        job(env, f'queue{n}', created_at=AT-100-n)
    job(env, 'running', status='running', created_at=AT-500, started_at=AT-490, sent_at=AT-400)
    job(env, 'failed', status='failed', created_at=AT-500, sent_at=AT-300, finished_at=AT-200)
    job(env, 'badtime', status='failed', sent_at=AT-100, finished_at=AT-200)
    job(env, 'elsewhere', project='other', status='error')
    out = diagnostics.overview(env.db, project='demo', at=AT)
    assert out['metrics']['queued'] == 31 and out['total'] == 34
    assert out['metrics']['oldest_queue_seconds'] == 130
    assert out['metrics']['mean_execution_seconds'] == 100
    assert out['metrics']['errors'] == 0 and out['metrics']['failed'] == 2
    assert len(out['jobs']) == 25 and out['has_more']
    assert len(diagnostics.overview(env.db, project='demo', page=2, at=AT)['jobs']) == 9


def test_current_interventions_first_without_promising_liveness(env):
    job(env, 'old', status='succeeded', created_at=1)
    q = job(env, 'queue', created_at=2)
    u = job(env, 'uncertain', status='uncertain', created_at=3)
    e = job(env, 'error', status='error', created_at=4)
    out = diagnostics.overview(env.db, at=AT)
    assert [j['id'] for j in out['jobs'][:3]] == [u['id'], e['id'], q['id']]
    assert out['metrics']['uncertain'] == 1 and out['metrics']['errors'] == 1
    assert out['jobs'][0]['steps'][0]['code'] == 'uncertain'
    assert 'antes de repetir' not in out['jobs'][2]['steps'][0]['next_step']  # no false prior attempt


def test_prior_send_and_dependency_owners_are_actionable(env):
    owner = job(env, 'owner', status='running')
    dep = job(env, 'dep', status='failed')
    q = job(env, 'queue')
    env.db.conn().execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=?', (json.dumps([dep['task_id']]), q['task_id']))
    env.db.conn().execute('INSERT INTO reservations VALUES (?,?,?)', ('agent:a1', owner['id'], AT))
    out = diagnostics.trace(env.db, q['id'], at=AT)
    assert {s['code'] for s in out['job']['steps']} == {'dependencies', 'reservations'}
    assert out['job']['dependencies'][0]['href'] == '/jobs/' + dep['id']
    assert out['job']['reservations'][0]['href'] == '/jobs/' + owner['id']
    env.db.set_intent(q['id'], 'send_prompt', 'uncertain', {'private': 'secret'})
    out = diagnostics.trace(env.db, q['id'], at=AT)
    assert [s['code'] for s in out['job']['steps']] == ['prior_send']


def test_projection_is_select_only_and_never_releases_or_mutates(env):
    q = job(env, 'state', status='error')
    env.db.event(q['id'], 'recovery', 'private recovery message')
    env.db.set_paused(True, 'qa')
    before = list(env.db.conn().iterdump())
    writes = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_PRAGMA,
              sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE}
    env.db.conn().set_authorizer(lambda action, *args: sqlite3.SQLITE_DENY if action in writes else sqlite3.SQLITE_OK)
    try:
        assert diagnostics.overview(env.db, at=AT)['metrics']['recovery_events'] == 1
        assert diagnostics.trace(env.db, q['id'], at=AT)['read_only']
    finally:
        env.db.conn().set_authorizer(None)
    assert list(env.db.conn().iterdump()) == before


def test_trace_groups_repeated_events_and_paginates_without_loss(env):
    q = job(env, 'trace')
    for n in range(120):
        env.db.event(q['id'], 'engine_error', f'secret exception {n}')
    first = diagnostics.trace(env.db, q['id'], at=AT)
    assert first['event_count'] == 100 and first['has_more']
    assert len(first['events']) == 1 and first['events'][0]['count'] == 100
    second = diagnostics.trace(env.db, q['id'], before=first['next_before'], at=AT)
    assert second['event_count'] == 21 and not second['has_more']  # includes submitted
    assert second['events'][-1]['last_id'] < first['events'][0]['first_id']
    assert first['events'][0]['phase'] == 'error'


def test_raw_text_exception_url_prompt_receipt_secret_never_exported(env):
    secret = 'sentinel-secret-DO-NOT-EXPORT'
    q = job(env, 'private', title=secret, status='blocked', blocked_reason=secret, blocked_excerpt=secret,
            status_detail=secret, output_text=secret, result_json=json.dumps({'url': 'https://x/?token='+secret}),
            decision_json=json.dumps({'question': secret}))
    env.db.conn().execute('UPDATE jobs SET instructions=?,nonce=? WHERE id=?', (secret, secret, q['id']))
    env.db.set_intent(q['id'], 'send_prompt', 'uncertain', {'secret': secret})
    env.db.event(q['id'], 'engine_error', secret)
    env.db.event(q['id'], secret, secret)
    payload = json.dumps(diagnostics.trace(env.db, q['id'], at=AT))
    assert secret not in payload and 'https://x' not in payload
    assert 'other' in payload
    assert secret not in json.dumps(diagnostics.overview(env.db, at=AT))


def test_http_operation_reuses_controls_no_herdr_or_network(env, monkeypatch):
    q = job(env, 'http', status='needs_decision', status_detail='<script>secret</script>')
    c, dispatcher = client(env)
    def deny(*a, **kw):
        raise AssertionError('Diagnostics must never contact services')
    for name in ('agent_get', 'agent_list', 'agent_prompt', 'agent_read'):
        monkeypatch.setattr(env.herdr, name, deny)
    monkeypatch.setattr(socket.socket, 'connect', deny)
    before = list(env.db.conn().iterdump())
    for path in ('/operation', '/diagnostics', f'/diagnostics/jobs/{q["id"]}', f'/api/diagnostics/jobs/{q["id"]}'):
        res = c.get(path, headers=HDR)
        assert res.status_code == 200
        assert '<script>secret</script>' not in res.text
        assert 'no-store' in res.headers['cache-control']
    html = c.get('/operation', headers=HDR).text
    assert '/queue/pause' in html  # native action retained
    assert 'Reconstruir esta ejecución' in html and '#wait-explanation' in html
    assert dispatcher.wakes == 0 and dispatcher.launches == []
    assert before == list(env.db.conn().iterdump())


@pytest.mark.parametrize('query', ['page=0', 'page=-1', 'page=1000001', 'page=x', 'page=1&page=2', 'project=unknown', 'project=demo&project=other'])
def test_bad_filters_rejected(env, query):
    c, _ = client(env)
    assert c.get('/operation?'+query, headers=HDR).status_code == 400


@pytest.mark.parametrize('query', ['before=0', 'before=-1', 'before=1&before=2', 'before=9223372036854775808', 'before=abc'])
def test_bad_trace_cursor_rejected(env, query):
    q = job(env, 'cursor')
    c, _ = client(env)
    assert c.get('/api/diagnostics/jobs/'+q['id']+'?'+query, headers=HDR).status_code == 400


def test_missing_trace_guard_and_no_mutating_routes(env):
    c, _ = client(env)
    assert c.get('/diagnostics/jobs/missing', headers=HDR).status_code == 404
    assert c.get('/operation').status_code == 403
    assert c.get('/api/diagnostics/jobs/missing').status_code == 403
    assert c.post('/operation', headers=HDR).status_code == 405
    assert c.post('/api/diagnostics/jobs/missing', headers=HDR).status_code == 405


def test_invalid_clock_not_negative_or_false_zero(env):
    q = job(env, 'dates', status='running', created_at=AT+1, sent_at=AT+1, updated_at=float('inf'))
    env.db.conn().execute('UPDATE jobs SET updated_at=? WHERE id=?', (float('inf'), q['id']))
    out = diagnostics.trace(env.db, q['id'], at=AT)
    assert out['job']['status_at'] is None and out['job']['execution_seconds'] is None
    assert diagnostics.duration(None) == 'No disponible'
    assert diagnostics.duration(3601) == '1 h 0 min'
    with pytest.raises(ValueError):
        diagnostics.overview(env.db, at=float('nan'))



def test_safe_error_category_and_historical_herdr_binding(env):
    q = job(env, 'bound', status='error')
    env.db.set_intent(q['id'], 'send_prompt', 'uncertain', {
        'herdr_name': 'orq-a1-demo', 'herdr_socket': '/private/path', 'terminal_id': 'private-terminal'})
    env.db.event(q['id'], 'engine_error', 'TimeoutError: do not disclose this body')
    env.db.event(q['id'], 'engine_error', 'ValueError: do not disclose this body')
    out = diagnostics.trace(env.db, q['id'], at=AT)
    assert out['job']['herdr_reference']['name'] == 'orq-a1-demo'
    assert out['events'][-1]['error_category'] == 'invalid_data'
    assert out['events'][-2]['error_category'] == 'timeout'
    assert 'private' not in json.dumps(out) and 'disclose' not in json.dumps(out)
    env.db.set_intent(q['id'], 'send_prompt', 'uncertain', {'herdr_name': 'private-secret'})
    assert diagnostics.trace(env.db, q['id'], at=AT)['job']['herdr_reference'] is None



def test_terminal_with_uncertain_send_never_hidden_as_finished(env):
    q = job(env, 'contradiction', status='succeeded')
    env.db.set_intent(q['id'], 'send_prompt', 'uncertain')
    out = diagnostics.trace(env.db, q['id'], at=AT)
    assert out['job']['steps'][0]['code'] == 'inconsistent_send'
    assert diagnostics.overview(env.db, at=AT)['metrics']['uncertain'] == 1



def test_remote_wait_links_to_real_machine_route_without_probing(env, monkeypatch):
    q = job(env, 'remote')
    env.db.update_job(q['id'], target_json=json.dumps({'mode': 'remote_machine', 'machine_id': 'linux',
        'project_id': 'demo', 'agent_id': 'a1', 'thread_id': 'existing-thread'}))
    c, dispatcher = client(env)
    def deny(*a, **kw):
        raise AssertionError('Local diagnostic link must not probe services')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    out = diagnostics.trace(env.db, q['id'], at=AT)
    step = next(s for s in out['job']['steps'] if s['code'] == 'remote_queue')
    assert step['href'] == '/machines'
    assert c.get(step['href'], headers=HDR).status_code == 200
    assert dispatcher.wakes == 0 and not dispatcher.launches


@pytest.mark.parametrize('status,fields', [
    ('blocked', {}), ('uncertain', {}), ('needs_decision', {}), ('resuming', {}),
    ('blocked', {'blocked_reason': 'Permiso pendiente'}),
    ('needs_decision', {'decision_json': json.dumps({'question': 'Pregunta', 'choices': ['recheck'], 'interrupt_id': 'i'})}),
])
def test_next_step_fragments_exist_in_real_job_html(env, status, fields):
    from urllib.parse import urlsplit
    q = job(env, 'fragment', status=status, **fields)
    c, _ = client(env)
    out = diagnostics.trace(env.db, q['id'], at=AT)
    for step in out['job']['steps']:
        url = urlsplit(step['href'])
        page = c.get(url.path, headers=HDR)
        assert page.status_code == 200
        if url.fragment:
            assert 'id="'+url.fragment+'"' in page.text


@pytest.mark.parametrize('target', ['[]', 'null', '"invalid"', '{'])
def test_malformed_retained_target_is_unknown_not_unusable(env, target):
    q = job(env, 'malformed', status='error', target_json=target)
    out = diagnostics.trace(env.db, q['id'], at=AT)
    assert out['job']['steps'][0]['code'] == 'unknown'
    assert out['job']['mode'] == 'unknown'
    assert diagnostics.overview(env.db, at=AT)['jobs'][0]['id'] == q['id']
