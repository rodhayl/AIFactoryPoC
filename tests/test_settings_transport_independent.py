"""Independent SDK transport contracts. Fictional credentials; all network forbidden."""
import json
import socket
from importlib.metadata import version

import httpx
import pytest

from orchestrator import reviews as r
from test_review_context_independent import state


def profile(family, model, mode='completion', **extra):
    return r.profile_from_fields(dict(id='independent', label='Independent synthetic test',
        provider='litellm', mode=mode, model=f'{family}/{model}',
        key_env='AIORQ_MODEL_INDEPENDENT_SYNTHETIC', **extra))


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    def deny(*a, **kw):
        raise AssertionError('No external network is permitted in these tests')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setenv('LITELLM_OFFLINE_MODE', 'True')
    monkeypatch.setenv('LITELLM_LOCAL_MODEL_COST_MAP', 'True')


@pytest.mark.parametrize('family,model,endpoint,env_bases,env_keys', [
    ('anthropic', 'claude-sonnet-4-5', 'https://api.anthropic.com/v1/messages',
     ['ANTHROPIC_API_BASE', 'ANTHROPIC_BASE_URL'], ['ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN']),
    ('mistral', 'mistral-small-latest', 'https://api.mistral.ai/v1/chat/completions',
     ['MISTRAL_AZURE_API_BASE'], ['MISTRAL_API_KEY', 'MISTRAL_AZURE_API_KEY']),
    ('groq', 'llama-3.3-70b-versatile', 'https://api.groq.com/openai/v1/chat/completions',
     ['GROQ_API_BASE'], ['GROQ_API_KEY']),
])
def test_actual_sdk_explicit_destination_and_credential_override_ambient(
        state, monkeypatch, family, model, endpoint, env_bases, env_keys):
    assert version('litellm') == '1.111.0.dev4'
    import litellm
    chosen = 'fictional-chosen-credential-for-interception-only'
    ambient = 'fictional-unrelated-credential-must-not-be-used'
    monkeypatch.setenv('AIORQ_MODEL_INDEPENDENT_SYNTHETIC', chosen)
    for name in env_bases:
        monkeypatch.setenv(name, 'https://not-the-approved-destination.invalid/v1')
    for name in env_keys:
        monkeypatch.setenv(name, ambient)
    monkeypatch.delenv('USE_LITELLM_PROXY', raising=False)
    monkeypatch.setattr(litellm, 'use_litellm_proxy', False)
    seen = []
    result = {'criteria': {'1': 'unknown', '2': 'unknown', '3': 'unknown'}, 'extra_work': 'none'}
    def intercepted(client, request, *a, **kw):
        assert str(request.url) == endpoint
        assert request.method == 'POST'
        assert chosen in (request.headers.get('authorization', ''), request.headers.get('x-api-key', '')) or request.headers.get('authorization') == 'Bearer ' + chosen
        assert ambient not in str(request.headers)
        body = json.loads(request.content)
        assert not body.get('tools') and not body.get('tool_choice')
        assert body['model'] == model
        assert 'PRIVATE_INSTRUCTIONS_CANARY' not in request.content.decode()
        assert 'PRIVATE_TERMINAL_CANARY' not in request.content.decode()
        seen.append(body)
        if family == 'anthropic':
            response = {'id': 'msg_synthetic', 'type': 'message', 'role': 'assistant', 'model': model,
                        'content': [{'type': 'text', 'text': json.dumps(result)}], 'stop_reason': 'end_turn',
                        'stop_sequence': None, 'usage': {'input_tokens': 100, 'output_tokens': 25}}
        else:
            response = {'id': 'chatcmpl_synthetic', 'object': 'chat.completion', 'created': 1, 'model': model,
                        'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': json.dumps(result)}, 'finish_reason': 'stop'}],
                        'usage': {'prompt_tokens': 100, 'completion_tokens': 25, 'total_tokens': 125}}
            if family == 'groq':
                # The pinned SDK's Groq response transformer requires this provider field.
                response['service_tier'] = 'on_demand'
        return httpx.Response(200, json=response, request=request)
    monkeypatch.setattr(httpx.Client, 'send', intercepted)
    db, jid, _ = state
    before = list(db.conn().iterdump())
    snap = r.snapshot(db, jid)
    response, metadata = r.sdk_response(profile(family, model), snap)
    assert response == result
    assert metadata['effective_model'] == model
    assert len(seen) == 1
    assert list(db.conn().iterdump()) == before


@pytest.mark.parametrize('family', ['azure', 'vertex_ai', 'bedrock', 'chatgpt', 'github_copilot', 'new_future_provider'])
def test_pending_families_guarded_before_sdk_and_review_reservation(state, tmp_path, family):
    p = profile(family, 'synthetic-model', 'unavailable')
    assert p['api_base'] == ''
    class ForbiddenSDK:
        def __getattr__(self, name):
            raise AssertionError('Pending profile reached SDK')
    db, jid, _ = state
    snap = r.snapshot(db, jid)
    with pytest.raises(r.ReviewError):
        r.sdk_response(p, snap, sdk=ForbiddenSDK())
    store = r.ReviewStore(tmp_path / 'reviews.sqlite')
    store.save_profile(p, 0)
    def forbidden_transport(*a):
        raise AssertionError('Pending profile reached transport')
    reviewer = r.Reviewer(db, store, allow_calls=True, transport=forbidden_transport)
    before = list(db.conn().iterdump())
    with pytest.raises(r.ReviewError):
        reviewer.evaluate(jid, p['id'], {}, fingerprint=r.digest(snap), profile_revision=1, by='qa', confirmed=True)
    assert store.history(jid) == []
    assert list(db.conn().iterdump()) == before


@pytest.mark.parametrize('family', ['anthropic', 'mistral', 'groq'])
def test_whitespace_credential_cannot_trigger_ambient_fallback(state, monkeypatch, family):
    monkeypatch.setenv('AIORQ_MODEL_INDEPENDENT_SYNTHETIC', ' \t\n')
    class ForbiddenSDK:
        def __getattr__(self, name):
            raise AssertionError('Whitespace credential reached SDK')
    db, jid, _ = state
    with pytest.raises(r.ReviewError):
        r.sdk_response(profile(family, 'synthetic-model'), r.snapshot(db, jid), sdk=ForbiddenSDK())


@pytest.mark.parametrize('base', ['https://attacker.invalid', 'http://127.0.0.1:9000', 'https://api.anthropic.com.evil.invalid', 'https://api.anthropic.com/v1?x=y'])
def test_generic_endpoint_cannot_change_recipient(base):
    with pytest.raises(r.ReviewError):
        profile('anthropic', 'synthetic-model', api_base=base)


@pytest.mark.parametrize('source', ['environment', 'sdk_global'])
def test_ambient_proxy_blocks_before_claim(state, tmp_path, monkeypatch, source):
    import litellm
    monkeypatch.setenv('AIORQ_MODEL_INDEPENDENT_SYNTHETIC', 'fictional-selected-key')
    monkeypatch.setenv('USE_LITELLM_PROXY', 'true' if source == 'environment' else 'false')
    monkeypatch.setattr(litellm, 'use_litellm_proxy', source == 'sdk_global')
    db, jid, _ = state
    snap = r.snapshot(db, jid)
    p = profile('anthropic', 'claude-sonnet-4-5')
    store = r.ReviewStore(tmp_path / 'reviews.sqlite'); store.save_profile(p, 0)
    reviewer = r.Reviewer(db, store, allow_calls=True)
    before = list(db.conn().iterdump())
    with pytest.raises(r.ReviewError, match='proxy'):
        reviewer.evaluate(jid, p['id'], {}, fingerprint=r.digest(snap), profile_revision=1, by='qa', confirmed=True)
    assert store.history(jid) == [] and list(db.conn().iterdump()) == before


@pytest.mark.parametrize('family,model,mode,url', [
    ('typesafe', 'jev-latest', 'systemone', 'https://api.typesafe.ai/v1/systemone'),
    ('openrouter', 'anthropic/claude-fixture', 'completion', 'https://openrouter.ai/api/v1/chat/completions'),
])
def test_generic_route_preserves_native_jev_and_nested_openrouter_model(state, monkeypatch, family, model, mode, url):
    import litellm
    monkeypatch.delenv('USE_LITELLM_PROXY', raising=False)
    monkeypatch.setattr(litellm, 'use_litellm_proxy', False)
    monkeypatch.setenv('AIORQ_MODEL_INDEPENDENT_SYNTHETIC', 'fictional-only-key')
    seen = []
    def intercepted(client, request, *a, **kw):
        assert str(request.url) == url
        body = json.loads(request.content); seen.append(body)
        assert body['model'] == model
        if mode == 'systemone':
            assert 'state' in body and 'questions' in body and 'messages' not in body
            answers = {name: {'type': 'choice', 'choice': 'none' if name == 'extra_work' else 'unknown',
                             'confidence': 1.0, 'probabilities': {key: 1.0 if key == ('none' if name == 'extra_work' else 'unknown') else 0.0 for key in question['criteria']}}
                       for name, question in body['questions'].items()}
            response = {'model': 'jev-fictional', 'answers': answers}
        else:
            response = {'id': 'chatcmpl_fixture', 'object': 'chat.completion', 'created': 1, 'model': model,
                        'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': json.dumps({'criteria': {'1': 'unknown', '2': 'unknown', '3': 'unknown'}, 'extra_work': 'none'})}, 'finish_reason': 'stop'}]}
        return httpx.Response(200, json=response, request=request)
    monkeypatch.setattr(httpx.Client, 'send', intercepted)
    db, jid, _ = state
    out, metadata = r.sdk_response(profile(family, model, mode), r.snapshot(db, jid))
    assert out['criteria'] == {'1': 'unknown', '2': 'unknown', '3': 'unknown'} and len(seen) == 1
