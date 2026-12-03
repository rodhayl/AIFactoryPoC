"""HTTP contract for the passive inbox. Inert adapter, never external services."""
from types import SimpleNamespace

import pytest

from orchestrator import web
from test_orchestrator import env  # noqa: F401
from test_workspace import HDR, client


@pytest.fixture
def inbox(env, monkeypatch):
    source = SimpleNamespace(id='return1', project_id='demo', agent_id='a1',
                             assignment_id='j1', kind='herdr', enabled=True, refresh_interval_s=60)
    env.cfg = SimpleNamespace(**{**vars(env.cfg), 'inbound_sources': {'return1': source}})
    state = SimpleNamespace(reads=[], refreshes=[], fail_page=False, fail_refresh=False)
    data = {'events': [], 'sources': [dict(vars(source), status='UNKNOWN', error=None, refreshed_at=None, refresh_revision='a' * 64)],
            'cursor': 'cursor-1', 'has_more': False}
    state.data = data

    class FakeInbox:
        def __init__(self, db, cfg, herdr):
            pass

        def page(self, **kwargs):
            state.reads.append(kwargs)
            if state.fail_page:
                raise web.agent_inbox.InboundError('secret-diagnostic-never-serve')
            return data

        def refresh(self, sid, *, expected_revision):
            assert expected_revision == 'a' * 64
            state.refreshes.append(sid)
            if state.fail_refresh:
                raise web.agent_inbox.InboundError('secret-diagnostic-never-serve')
            return {'status': 'OK'}

    monkeypatch.setattr(web.agent_inbox, 'Inbox', FakeInbox)
    c, dispatch = client(env)
    state.client, state.dispatch = c, dispatch
    return state


def csrf(response):
    import re
    return re.search(r'name="csrf" value="([^"]+)"', response.text).group(1)


def test_html_reads_retained_copy_without_refresh_or_dispatch(inbox):
    response = inbox.client.get('/inbox', headers=HDR)
    assert response.status_code == 200
    assert inbox.reads == [dict(project_id='demo', agent_id='', assignment_id='', cursor='', limit=50, latest=True)]
    assert not inbox.refreshes and not inbox.dispatch.wakes and not inbox.dispatch.launches
    assert 'Recepción no es ejecución; ejecución no es aceptación' in response.text
    assert 'data-refresh=' not in response.text
    assert 'Consultar return1' in response.text


def test_api_scope_required_and_cursor_forwarded_without_source_reads(inbox):
    response = inbox.client.get('/api/inbox?project=demo&agent=a1&assignment=j1&cursor=opaque&limit=7', headers=HDR)
    assert response.status_code == 200 and response.json()['cursor'] == 'cursor-1'
    assert inbox.reads[-1] == dict(project_id='demo', agent_id='a1', assignment_id='j1', cursor='opaque', limit=7)
    assert not inbox.refreshes
    assert inbox.client.get('/api/inbox', headers=HDR).status_code == 400


@pytest.mark.parametrize('query', ['project=missing', 'project=demo&project=other', 'project=demo&limit=0',
    'project=demo&limit=101', 'project=demo&limit=-1', 'project=demo&limit=' + '9' * 5000, 'project=demo&limit=NaN', 'project=demo&limit=1&limit=2',
    'project=demo&agent=x&agent=y', 'project=demo&assignment=x&assignment=y',
    'project=demo&cursor=x&cursor=y', 'project=demo&cursor=' + 'x' * 4097])
def test_invalid_scope_never_reaches_inbox(inbox, query):
    assert inbox.client.get('/api/inbox?' + query, headers=HDR).status_code == 400
    assert not inbox.reads and not inbox.refreshes


def test_auth_and_csrf_protect_consulting_source(inbox):
    c = inbox.client
    assert c.get('/api/inbox?project=demo').status_code == 403
    assert c.post('/inbox/return1/refresh', headers=HDR).status_code == 403
    token = csrf(c.get('/inbox', headers=HDR))
    assert c.post('/inbox/return1/refresh', headers={**HDR, 'origin': 'https://other.example'}, data={'csrf': token, 'refresh_revision': 'a' * 64}).status_code == 403
    assert not inbox.refreshes
    response = c.post('/inbox/return1/refresh', headers=HDR, data={'csrf': token, 'refresh_revision': 'a' * 64}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers['location'] == '/inbox?project=demo&agent=a1&assignment=j1'
    assert inbox.refreshes == ['return1']
    assert not inbox.dispatch.wakes and not inbox.dispatch.launches


def test_only_explicit_configured_source_can_refresh(inbox):
    token = csrf(inbox.client.get('/inbox', headers=HDR))
    response = inbox.client.post('/inbox/foreign/refresh', headers=HDR, data={'csrf': token, 'refresh_revision': 'a' * 64})
    assert response.status_code == 404 and not inbox.refreshes
    assert inbox.client.get('/inbox/return1/refresh', headers=HDR).status_code == 405


def test_read_and_refresh_errors_do_not_expose_raw_diagnostics(inbox):
    token = csrf(inbox.client.get('/inbox', headers=HDR))
    inbox.fail_page = True
    for route in ['/inbox?project=demo', '/api/inbox?project=demo']:
        response = inbox.client.get(route, headers=HDR)
        assert response.status_code == 400 and 'secret-diagnostic' not in response.text
    inbox.fail_refresh = True
    response = inbox.client.post('/inbox/return1/refresh', headers=HDR, data={'csrf': token, 'refresh_revision': 'a' * 64})
    assert response.status_code == 409 and 'secret-diagnostic' not in response.text


def test_event_types_remain_distinct_and_text_escaped(inbox):
    for kind in ['message', 'capture', 'receipt', 'bridge']:
        inbox.data['events'].append(dict(id=1, source_id='return1', agent_id='a1', assignment_id='j1',
            kind=kind, phase='declared_complete', observed_at=1, source_event_id='event1',
            text='<script>alert(1)</script>', origin={'kind': '<img src=x onerror=alert(2)>'}))
    response = inbox.client.get('/inbox?project=demo', headers=HDR)
    assert response.status_code == 200
    for kind in ['message', 'capture', 'receipt', 'bridge']:
        assert 'data-inbound-kind="' + kind + '"' in response.text
    assert 'Captura de terminal (no es un mensaje; contexto sin pertenencia causal al encargo)' in response.text
    assert 'Respuesta Codex' in response.text
    assert '<script>alert(1)</script>' not in response.text
    assert '<img src=x' not in response.text
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in response.text


def test_no_sources_and_pagination_keep_scope(inbox):
    inbox.data.update(sources=[], has_more=True, cursor='opaque&x=<a>')
    response = inbox.client.get('/inbox?project=demo&agent=a1&assignment=j1&limit=4', headers=HDR)
    assert 'Configura una fuente de lectura para consultar mensajes' in response.text
    assert 'project=demo&amp;agent=a1&amp;assignment=j1&amp;cursor=opaque%26x%3D%3Ca%3E&amp;limit=4' in response.text
    assert 'data-refresh=' not in response.text


def test_clock_off_does_not_claim_automatic_updates_active(inbox):
    response = inbox.client.get('/inbox', headers=HDR)
    assert 'Configuración de lectura automática: habilitada, intervalo mínimo 60 s' in response.text
    assert 'no está en marcha; no hay actualización automática desde este proceso' in response.text
    assert not inbox.refreshes


def test_html_cursor_reads_incrementally_not_latest(inbox):
    response = inbox.client.get('/inbox?project=demo&cursor=cursor-1', headers=HDR)
    assert response.status_code == 200
    assert inbox.reads[-1]['latest'] is False
    assert inbox.reads[-1]['cursor'] == 'cursor-1'


def test_disabled_source_not_presented_as_consultable(inbox):
    inbox.data['sources'][0]['enabled'] = False
    response = inbox.client.get('/inbox', headers=HDR)
    assert 'Configuración de lectura automática: desactivada' in response.text
    assert '<button type="submit" disabled>Consultar return1</button>' in response.text
