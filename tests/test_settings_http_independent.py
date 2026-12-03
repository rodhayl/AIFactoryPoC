"""Independent Settings HTTP checks, isolated database and inert dispatch/provider."""
import builtins
import html
import re
import pytest

from test_orchestrator import env
from test_review_http_independent import app, H, token


def fields(csrf, **changes):
    value = dict(csrf=csrf, revision='0', id='generic', label='Synthetic generic profile',
        provider='litellm', mode='completion', model='anthropic/claude-sonnet-4-5', api_base='',
        key_env='AIORQ_MODEL_SYNTHETIC_HTTP', timeout_s='30', max_tokens='2000')
    value.update(changes)
    return value


@pytest.mark.parametrize('path', ['/settings/models', '/review-profiles'])
def test_settings_and_legacy_route_remain_local(app, monkeypatch, path):
    env, client, jid, store = app
    before = list(env.db.conn().iterdump())
    real_import = builtins.__import__
    def guarded(name, *a, **kw):
        assert not name.startswith('litellm'), 'Settings imported SDK'
        return real_import(name, *a, **kw)
    monkeypatch.setattr(builtins, '__import__', guarded)
    response = client.get(path, headers=H)
    assert response.status_code == 200
    assert 'Modelos y proveedores' in response.text and 'Ajustes de agentes ejecutores' in response.text
    title = re.search(r'<title>(.*?)</title>', response.text, re.S).group(1)
    assert '<script' not in title
    assert response.text.count('src="/static/settings.js"') == 1
    assert list(env.db.conn().iterdump()) == before and store.history(jid) == []


@pytest.mark.parametrize('path', ['/settings/models', '/review-profiles'])
def test_save_and_edit_profile_preserves_execution_and_alias(app, path):
    env, client, jid, store = app
    before = list(env.db.conn().iterdump())
    page = client.get(path, headers=H)
    response = client.post(path, headers=H, data=fields(token(page.text)), follow_redirects=False)
    assert response.status_code == 303
    assert response.headers['location'].startswith(path + '?')
    p = store.profile('generic')
    assert p['api_base'] == 'https://api.anthropic.com' and p['revision'] == 1
    page = client.get(path + '?edit=generic', headers=H)
    response = client.post(path, headers=H, data=fields(token(page.text), revision='1', label='Updated profile'), follow_redirects=False)
    assert response.status_code == 303 and store.profile('generic')['revision'] == 2
    assert list(env.db.conn().iterdump()) == before and store.history(jid) == []


def test_validation_keeps_safe_input_not_accidental_key(app):
    env, client, jid, store = app
    page = client.get('/settings/models', headers=H)
    secret = 'sk-' + 'synthetic' * 6
    response = client.post('/settings/models', headers=H, data=fields(token(page.text), key_env=secret, label='Keep this operator label', timeout_s='18'))
    assert response.status_code == 400
    assert 'Keep this operator label' in response.text and 'value="18"' in response.text
    assert secret not in response.text
    assert re.search(r'name="key_env"[^>]*value=""', response.text)
    assert store.profile('generic') is None and store.history(jid) == []


def test_profile_conflict_does_not_overwrite_or_lose_proposed_fields(app):
    env, client, jid, store = app
    page = client.get('/settings/models', headers=H)
    csrf = token(page.text)
    assert client.post('/settings/models', headers=H, data=fields(csrf)).status_code == 200
    original = store.profile('generic')
    response = client.post('/settings/models', headers=H, data=fields(csrf, label='Keep conflicting proposed label'))
    assert response.status_code == 400
    assert 'Keep conflicting proposed label' in response.text
    assert store.profile('generic') == original and store.history(jid) == []


@pytest.mark.parametrize('fault', ['csrf', 'origin'])
def test_settings_posts_keep_csrf_origin_guards(app, fault):
    env, client, jid, store = app
    page = client.get('/settings/models', headers=H)
    values = fields(token(page.text)); headers = dict(H)
    if fault == 'csrf': values['csrf'] = 'invalid'
    else: headers['origin'] = 'https://attacker.invalid'
    response = client.post('/settings/models', headers=headers, data=values)
    assert response.status_code == 403
    assert store.profile('generic') is None and store.history(jid) == []


@pytest.mark.parametrize('family', ['nano-gpt', 'text-completion-openai'])
def test_hyphenated_sdk_identifiers_configurable_only_pending(app, family):
    env, client, jid, store = app
    page = client.get('/settings/models', headers=H)
    response = client.post('/settings/models', headers=H,
        data=fields(token(page.text), model=family + '/synthetic-model', mode='unavailable'), follow_redirects=False)
    assert response.status_code == 303
    p = store.profile('generic')
    assert p['mode'] == 'unavailable' and p['api_base'] == ''
    assert store.history(jid) == []


def test_gui_creates_replaces_and_removes_write_only_profile_keys(app, monkeypatch):
    import json
    from orchestrator.reviews import ReviewStore

    env, client, jid, store = app
    first = 'synthetic-review-credential-initial'
    replacement = 'synthetic-review-credential-replacement'
    fallback = 'synthetic-review-credential-environment'
    monkeypatch.setenv('AIORQ_MODEL_SYNTHETIC_HTTP', fallback)
    page = client.get('/settings/models', headers=H)
    csrf = token(page.text)
    assert 'type="password" name="api_key"' in page.text

    def save(revision, **values):
        p = client.post('/settings/models', headers=H,
                        data=fields(csrf, revision=str(revision), **values), follow_redirects=False)
        assert all(value not in p.text for value in (first, replacement, fallback))
        return p

    assert save(0, api_key=first).status_code == 303
    original = store.profile('generic')
    reference = original['credential_ref']
    assert store.resolve_credential(original) == first
    path = store.credentials.root / reference
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert first not in json.dumps(original)

    page = client.get('/settings/models?edit=generic', headers=H)
    assert 'Hay una clave guardada' in page.text and first not in page.text
    assert re.search(r'type="password" name="api_key"[^>]*>', page.text)
    assert not re.search(r'name="api_key"[^>]*\bvalue=', page.text)
    assert save(1, label='Rename without changing the credential').status_code == 303
    assert store.profile('generic')['credential_ref'] == reference

    assert save(1, api_key=replacement).status_code == 400
    assert list(store.credentials.root.iterdir()) == [path]
    assert save(2, model='openai/gpt-4.1-mini').status_code == 400
    assert store.resolve_credential(store.profile('generic')) == first

    assert save(2, api_key=replacement).status_code == 303
    assert not path.exists()
    reopened = ReviewStore(store.path)
    assert reopened.resolve_credential(reopened.profile('generic')) == replacement
    assert save(3, remove_key='yes').status_code == 303
    profile = store.profile('generic')
    assert 'credential_ref' not in profile and store.resolve_credential(profile) == fallback
    assert not list(store.credentials.root.iterdir())
    assert store.history(jid) == [] and len(env.db.jobs()) == 1
    assert all(value not in '\n'.join(store.conn().iterdump()) for value in (first, replacement, fallback))


def test_gui_does_not_reflect_key_in_validation_error(app):
    _, client, jid, store = app
    csrf = token(client.get('/settings/models', headers=H).text)
    submitted = 'fictional-provider-token-for-local-test'
    post = client.post('/settings/models', headers=H, data=fields(
        csrf, api_key=submitted, label=f'A label accidentally containing {submitted}'))
    assert post.status_code == 400 and submitted not in post.text
    assert store.profile('generic') is None and not store.credentials.root.exists()
    assert store.history(jid) == []


def test_settings_reports_real_evidence_only_for_current_profile_revision(app):
    import json
    _, client, jid, store = app
    profile = store.profile('jev')
    audit = dict(provider='jev', requested_model='jev-latest', mode='systemone')
    store.conn().execute('INSERT INTO reviews VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                         ('r-fixture', jid, 'jev', profile['revision'], 'f', 'finished',
                          'qa', 1700000000, json.dumps({'audit': audit}), None, 0))
    page = client.get('/settings/models', headers=H)
    assert 'Última revisión real · Respuesta válida' in page.text
    p = {k: v for k, v in profile.items() if k != 'revision'}
    store.save_profile({**p, 'label': 'Renamed Jev'}, profile['revision'], api_key='fixture-key-revision')
    page = client.get('/settings/models', headers=H)
    assert 'Última revisión real · Respuesta válida' not in page.text
    assert 'Última revisión real de una versión anterior · Respuesta válida' in page.text
    assert len(store.history(jid)) == 1


@pytest.mark.parametrize('provider,mode,model', [
    ('jev', 'systemone', 'jev-latest'),
    ('openai', 'completion', 'gpt-4.1-mini'),
    ('openrouter', 'completion', 'anthropic/claude-fixture'),
    ('ollama', 'completion', 'fixture'),
    ('local_openai', 'completion', 'fixture'),
    ('local_vllm', 'systemone', 'fixture'),
    ('gemini', 'completion', 'gemini-fixture'),
    ('google_decisions', 'systemone', 'gemini-decision-1'),
    ('litellm', 'unavailable', 'azure/fixture'),
    ('simulated', 'simulated', 'fixture-v1'),
])
def test_gui_key_storage_is_available_for_every_real_profile(app, provider, mode, model):
    _, client, jid, store = app
    csrf = token(client.get('/settings/models', headers=H).text)
    secret = 'synthetic-profile-specific-credential'
    response = client.post('/settings/models', headers=H, data=fields(
        csrf, provider=provider, mode=mode, model=model, key_env='', api_key=secret),
        follow_redirects=False)
    assert secret not in response.text and store.history(jid) == []
    if provider == 'simulated':
        assert response.status_code == 400 and store.profile('generic') is None
    else:
        assert response.status_code == 303
        assert store.resolve_credential(store.profile('generic')) == secret
