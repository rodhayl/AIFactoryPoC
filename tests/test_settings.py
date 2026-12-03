"""Settings contracts on synthetic state, without credentials, network or dispatch."""
import builtins
import json
import re
import socket
import sys
from types import SimpleNamespace

import pytest

from orchestrator import reviews as r
from orchestrator.review_diagnostics import profile_diagnostics
from orchestrator.model_routes import GENERIC_ROUTES
from test_review_http_independent import app, env, H, hidden, token
from test_reviews import configured, run
from test_orchestrator import submit


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def denied(*a, **kw): raise AssertionError('No network in Settings tests')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(socket, 'getaddrinfo', denied)


def fields(**kw):
    return dict(id='newprofile', label='Synthetic profile', provider='litellm', mode='completion',
                model='anthropic/synthetic-model', key_env='AIORQ_MODEL_SYNTHETIC_KEY',
                timeout_s='30', max_tokens='2000', api_base='', revision='0', **kw)


@pytest.mark.parametrize('url', ['/settings/models', '/review-profiles'])
def test_settings_read_only_discoverable_and_no_sdk_import(app, monkeypatch, url):
    env, client, jid, store = app
    original_import = builtins.__import__
    def guarded(name, *a, **kw):
        if name == 'litellm' or name.startswith('litellm.'): raise AssertionError('SDK discovery/import')
        return original_import(name, *a, **kw)
    monkeypatch.setattr(builtins, '__import__', guarded)
    monkeypatch.setenv('AIORQ_MODEL_JEV_KEY', 'fictional-value-must-not-appear')
    before = list(env.db.conn().iterdump()), list(store.conn().iterdump())
    page = client.get(url, headers=H)
    assert page.status_code == 200
    assert 'Modelos y proveedores' in page.text and 'Otro proveedor / modelo LiteLLM' in page.text
    assert 'fictional-value-must-not-appear' not in page.text
    assert '<script' not in re.search(r'<title>(.*?)</title>', page.text, re.S)[1]
    assert page.text.count('<script src="/static/settings.js"') == 1
    assert 'href="/settings/models" aria-current="page"' in page.text
    assert before == (list(env.db.conn().iterdump()), list(store.conn().iterdump()))


def test_settings_create_edit_and_legacy_alias_share_store_without_execution(app):
    env, client, jid, store = app
    before = list(env.db.conn().iterdump())
    csrf = token(client.get('/settings/models', headers=H).text)
    data = {**fields(), 'csrf':csrf}
    saved = client.post('/settings/models', data=data, headers=H, follow_redirects=False)
    assert saved.status_code == 303 and saved.headers['location'] == '/settings/models?notice=saved'
    p = store.profile('newprofile')
    assert p['api_base'] == 'https://api.anthropic.com' and p['revision'] == 1
    assert p['key_env'] == data['key_env']
    page = client.get('/review-profiles?edit=newprofile', headers=H)
    assert 'synthetic-model' in page.text
    changed = client.post('/settings/models', data={**data, 'revision':'1', 'model':'anthropic/another-model'}, headers=H)
    assert changed.status_code == 200 and store.profile('newprofile')['revision'] == 2
    conflict = client.post('/settings/models', data={**data, 'revision':'1', 'label':'unsaved local label'}, headers=H)
    assert conflict.status_code == 400 and 'unsaved local label' in conflict.text
    assert 'name="revision" value="1"' in conflict.text
    assert store.profile('newprofile')['revision'] == 2
    assert before == list(env.db.conn().iterdump()) and not store.history(jid)


def test_settings_separates_active_catalog_and_simulation(app):
    _, client, _, store = app
    html = client.get('/settings/models', headers=H).text
    archive, tools, catalog = (html.index('id="' + value + '"')
                               for value in ('review-archive', 'review-tools', 'profile-form'))
    assert 'data-profile="jev"' in html[:archive]
    assert 'data-profile="simulation"' not in html[:tools]
    assert 'data-profile="simulation"' in html[tools:catalog]
    assert 'Configurar Google Gemini (generativo)' in html[:archive]
    assert html.index('id="model-catalog"') < archive
    provider_select = re.search('name="provider"[^>]*>(.*?)</select>', html, re.S)[1]
    assert 'value="gemini"' in provider_select and 'value="simulated"' not in provider_select
    simulated = client.get('/settings/models?tool=simulation', headers=H)
    assert 'name="provider" value="simulated"' in simulated.text
    assert 'name="api_key"' not in simulated.text
    saved = client.post('/settings/models', headers=H, follow_redirects=False, data={
        'csrf': token(simulated.text), 'id': 'simulation-new', 'label': 'Prueba nueva', 'revision': '0',
        'provider': 'simulated', 'mode': 'simulated', 'model': 'fixture-v1',
    })
    assert saved.status_code == 303 and store.profile('simulation-new')['provider'] == 'simulated'


def test_archive_blocks_old_confirmations_and_restores_profile_with_history(app):
    env, client, jid, store = app
    before = list(env.db.conn().iterdump())
    endpoint = '/settings/models/state'
    path = f'/jobs/{jid}/reviews'
    view = client.get(path, headers=H)
    data = {'csrf': token(view.text), 'profile_id': 'simulation'}
    preview = client.post(path + '/preview', data=data, headers=H)
    confirm = {**hidden(preview.text), 'csrf': token(preview.text), 'confirmed': 'yes'}
    assert client.post(path + '/evaluate', data=confirm, headers=H, follow_redirects=False).status_code == 303
    history = store.history(jid)
    change = {**data, 'id': 'simulation', 'revision': '1', 'action': 'archive'}
    assert client.post(endpoint, data={**change, 'csrf': 'bad'}, headers=H).status_code == 403
    assert client.post(endpoint, data=change, headers=H, follow_redirects=False).status_code == 303
    assert store.profile('simulation')['archived']
    assert 'option value="simulation"' not in client.get(path, headers=H).text
    assert client.post(path + '/preview', data=data, headers=H).status_code == 400
    assert client.post(path + '/evaluate', data=confirm, headers=H).status_code == 409
    forced = client.post(path + '/evaluate', data={**confirm, 'profile_revision': '2'}, headers=H)
    assert forced.status_code == 409 and 'El perfil está archivado' in forced.text
    for action, revision in (('restore', '1'), ('delete', '2')):
        rejected = client.post(endpoint, data={**change, 'action': action, 'revision': revision,
                                               'confirmed': 'yes'}, headers=H)
        assert rejected.status_code == 409
    restore = client.post(endpoint, data={**change, 'action': 'restore', 'revision': '2'},
                          headers=H, follow_redirects=False)
    assert restore.status_code == 303
    assert 'option value="simulation"' in client.get(path, headers=H).text
    assert client.post(path + '/evaluate', data=confirm, headers=H).status_code == 409
    assert store.history(jid) == history
    assert list(env.db.conn().iterdump()) == before


def test_running_review_blocks_profile_withdrawal(app):
    _, _, jid, store = app
    store.conn().execute('INSERT INTO reviews VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                         ('r-running', jid, 'jev', 1, 'f-running', 'running', 'qa', 1700000000, None, None, 0))
    with pytest.raises(r.ReviewError, match='revisión en curso'):
        store.change_profile_state('jev', 1, 'archive')
    assert store.profile('jev')['revision'] == 1
    assert store.history(jid)[0]['state'] == 'running'


def test_delete_unused_profile_requires_confirmation_and_stays_deleted_after_restart(app):
    _, client, _, store = app
    csrf = token(client.get('/settings/models', headers=H).text)
    p = r.profile_from_fields({k: v for k, v in fields().items() if k != 'revision'})
    store.save_profile(p, 0, api_key='fictional-standalone-credential')
    ref = store.profile(p['id'])['credential_ref']
    endpoint = '/settings/models/state'
    form = {'csrf': csrf, 'id': p['id'], 'revision': '1', 'action': 'delete'}
    assert client.post(endpoint, data=form, headers=H).status_code == 409
    assert store.credentials.present(ref)
    assert client.post(endpoint, data={**form, 'confirmed': 'yes'}, headers=H).status_code == 200
    assert store.profile(p['id']) is None and not store.credentials.present(ref)
    assert client.post(endpoint, data={**form, 'id': 'simulation', 'confirmed': 'yes'}, headers=H).status_code == 200
    reopened = r.ReviewStore(store.path)
    assert reopened.profile('simulation') is None
    assert {profile['id'] for profile in reopened.profiles()} == {'jev'}
    with pytest.raises(r.ReviewError):
        reopened.save_profile(p, 0)


@pytest.mark.parametrize('case', ['csrf', 'origin', 'identity'])
def test_settings_permissions_unchanged(app, case):
    _, client, _, store = app
    data = {**fields(), 'csrf':token(client.get('/settings/models', headers=H).text)}
    headers = dict(H)
    if case == 'csrf': data['csrf'] = 'bad'
    if case == 'origin': headers['origin'] = 'https://untrusted.invalid'
    if case == 'identity': headers['tailscale-user-login'] = 'untrusted@example.invalid'
    assert client.post('/settings/models', data=data, headers=headers).status_code == 403
    assert store.profile('newprofile') is None


def test_validation_keeps_safe_input_and_never_echoes_accidental_key(app):
    _, client, _, store = app
    data = {**fields(), 'csrf':token(client.get('/settings/models', headers=H).text),
            'label':'Keep this name', 'key_env':'sk-' + 'synthetic' * 6,
            'callbacks':'FORBIDDEN_CALLBACK_CANARY'}
    response = client.post('/settings/models', data=data, headers=H)
    assert response.status_code == 400 and 'Keep this name' in response.text
    assert data['key_env'] not in response.text and 'FORBIDDEN_CALLBACK_CANARY' not in response.text
    assert 'name="key_env" maxlength="72" value=""' in response.text
    assert store.profile('newprofile') is None


@pytest.mark.parametrize('model', ['azure/model', 'vertex_ai/model', 'bedrock/model', 'github_copilot/model', 'nano-gpt/model', 'text-completion-openai/model'])
def test_any_family_can_be_saved_pending_with_credential_reference_without_call(model):
    p = r.profile_from_fields({k:v for k,v in {**fields(), 'mode':'unavailable', 'model':model}.items() if k != 'revision'})
    assert p['model'] == model and p['api_base'] == ''
    d = profile_diagnostics(p, True)
    assert d['status'] == 'unsupported' and not d['call_ready'] and not d['network_checked']


def test_google_decisions_configurable_not_a_global_unsupported_claim(app):
    _, client, _, store = app
    p = r.profile_from_fields(dict(id='google', label='Google Decisions', provider='google_decisions',
                                  mode='unavailable', model='chosen-model', key_env='AIORQ_MODEL_GOOGLE_KEY'))
    store.save_profile(p, 0)
    page = client.get('/settings/models?edit=google', headers=H)
    assert 'AIORQ_MODEL_GOOGLE_KEY' in page.text and 'contrato' in page.text
    assert 'El SDK fijado no incluye Google Decisions' not in page.text


@pytest.mark.parametrize('flag', ['True', '1', 'yes'])
def test_proxy_env_rejected_before_reservation(env, tmp_path, monkeypatch, flag):
    jid, _ = submit(env)
    store, reviewer = configured(env, tmp_path, allow=True)
    monkeypatch.setenv('USE_LITELLM_PROXY', flag)
    monkeypatch.setenv('AIORQ_MODEL_JEV_KEY', 'fictional-key-never-sent')
    diagnostic = profile_diagnostics(store.profile('jev'), True)
    assert diagnostic['status'] == 'proxy_blocked' and diagnostic['call_ready'] is False
    before = list(env.db.conn().iterdump())
    with pytest.raises(r.ReviewError, match='proxy'): run(reviewer, jid, 'jev')
    assert store.history(jid) == [] and before == list(env.db.conn().iterdump())


def test_loaded_sdk_proxy_flag_rejected_without_import(env, tmp_path, monkeypatch):
    jid, _ = submit(env)
    store, reviewer = configured(env, tmp_path, allow=True)
    monkeypatch.delenv('USE_LITELLM_PROXY', raising=False)
    monkeypatch.setitem(sys.modules, 'litellm', SimpleNamespace(use_litellm_proxy=True))
    with pytest.raises(r.ReviewError, match='proxy'): run(reviewer, jid, 'jev')
    assert store.history(jid) == []
