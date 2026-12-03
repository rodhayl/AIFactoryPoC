"""Real SQLite/journal, inert owner. No real prompt, host or permission change."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import copy
import hashlib
import json

import pytest

from orchestrator import continuation_messages as cm
from orchestrator import remote_bridge as rb
from test_remote_bridge import local, setup, request, SECRET


def prepared(local):
    svc, adapter, owner, project, db = local
    delivered = svc.handle(request())
    job = db.job(delivered['result']['local_job_id'])
    result = svc.handle(request('results', 'observe-message'))['result']
    q = result['continuation']
    assert q['can_send'] and not q['native_response_supported']
    return job, q


def message(q, key='continue-message-0001', text='Reviewer confirms the existing destination and current audience.'):
    return request('continue_conversation', key, payload={'dispatch_id': 'cmd1', 'message_id': key,
        'expected_observation_sha256': q['observation_sha256'], 'message_text': text})


def test_same_job_text_is_supported_without_new_job_or_acceptance(local):
    job, q = prepared(local)
    svc, adapter, owner, project, db = local
    before = list(db.conn().iterdump())
    original = svc.journal.lookup('cmd1')
    out = svc.handle(message(q))['result']
    assert out['message_state'] == 'DELIVERED'
    assert out['consumption'] == 'NOT_VERIFIED' and out['acceptance'] == 'NOT_INFERRED'
    assert len(owner.prompts) == 2 and message(q)['payload']['message_text'] in owner.prompts[-1]
    assert job['id'] in owner.prompts[-1] and job['nonce'] not in owner.prompts[-1]
    assert list(db.conn().iterdump()) == before and svc.journal.lookup('cmd1') == original
    assert len(db.jobs()) == 1 and job['criteria_json'] == db.job(job['id'])['criteria_json']
    history = svc.handle(request('results', 'message-history'))['result']['continuation_messages']
    assert history == [out] and message(q)['payload']['message_text'] not in json.dumps(history)


def test_restart_and_concurrent_same_message_only_one_prompt(local):
    _, q = prepared(local)
    svc, adapter, owner, _, _ = local
    with ThreadPoolExecutor(6) as pool:
        values = list(pool.map(lambda _: svc.handle(message(q)), range(6)))
    assert len(owner.prompts) == 2
    assert all(v['result']['message_state'] in ('DELIVERED', 'UNCERTAIN') for v in values)
    restarted = rb.BridgeService(svc.cfg, rb.Journal(svc.journal.path, 'vm1', 'central'), adapter, SECRET)
    assert restarted.handle(message(q))['result']['message_state'] == 'DELIVERED'
    assert len(owner.prompts) == 2
    with pytest.raises(rb.RemoteBridgeError): restarted.handle(message(q, text='Different'))
    with pytest.raises(rb.RemoteBridgeError): restarted.handle(message(q, key='continue-other-0001'))
    assert len(owner.prompts) == 2


@pytest.mark.parametrize('change', ['blocked', 'working', 'unknown', 'thread', 'pause', 'cancel', 'terminal', 'result', 'capture', 'criteria'])
def test_stale_or_unsafe_boundary_never_sends(local, change):
    job, q = prepared(local)
    svc, adapter, owner, project, db = local
    if change in ('blocked', 'working', 'unknown'): owner.phase = change
    elif change == 'thread': owner.thread = 'someone-else'
    elif change == 'pause': db.set_paused(True, 'fixture')
    elif change == 'cancel': db.update_job(job['id'], cancel_requested=1)
    elif change == 'terminal': db.update_job(job['id'], status='succeeded')
    elif change == 'result': (project.result_dir/(job['id']+'.json')).write_text('{}')
    elif change == 'capture': owner.text = 'Human already answered; do not duplicate.'
    elif change == 'criteria': db.update_job(job['id'], criteria_json='["different"]')
    assert svc.handle(message(q))['result']['message_state'] == 'BLOCKED'
    assert cm.journal_get(svc.journal, 'continue-message-0001')['state'] == 'BLOCKED' and len(owner.prompts) == 1


@pytest.mark.parametrize('mutation', ['approval', 'key', 'rpc', 'secret', 'control', 'hash', 'identity', 'nonce'])
def test_native_responses_and_invalid_payloads_are_not_disguised(local, mutation):
    job, q = prepared(local)
    svc = local[0]
    req = message(q)
    if mutation == 'approval': req['payload']['approval'] = 'accept'
    elif mutation == 'key': req['payload']['key'] = 'Enter'
    elif mutation == 'rpc': req['payload']['requestId'] = 19
    elif mutation == 'secret': req['payload']['message_text'] = 'api_key=fictional-secret-value'
    elif mutation == 'control': req['payload']['message_text'] = 'yes\x1b[1m'
    elif mutation == 'hash': req['payload']['expected_observation_sha256'] = 'b'*64
    elif mutation == 'identity': req['thread_id'] = 'other'
    else: req['payload']['message_text'] = job['nonce']
    if mutation in ('hash', 'nonce'):
        assert svc.handle(req)['result']['message_state'] == 'BLOCKED'
    else:
        with pytest.raises(rb.RemoteBridgeError): svc.handle(req)
    assert len(local[2].prompts) == 1


@pytest.mark.parametrize('crash', [False, True])
def test_persist_before_send_lost_ack_or_crash_never_replayed(local, monkeypatch, crash):
    _, q = prepared(local)
    svc, adapter, owner, _, _ = local
    original = owner.agent_prompt
    class ProcessDeath(BaseException): pass
    def lose(*a):
        assert cm.journal_get(svc.journal, 'continue-message-0001')['state'] == 'UNCERTAIN'
        original(*a)
        if crash: raise ProcessDeath()
        raise OSError('synthetic lost response')
    monkeypatch.setattr(owner, 'agent_prompt', lose)
    if crash:
        with pytest.raises(ProcessDeath): svc.handle(message(q))
    else:
        assert svc.handle(message(q))['result']['message_state'] == 'UNCERTAIN'
    monkeypatch.setattr(owner, 'agent_prompt', original)
    assert svc.handle(message(q))['result']['message_state'] == 'UNCERTAIN'
    owner.text = 'different later observation'
    newer = svc.handle(request('results', 'later-observe'))['result']['continuation']
    # Direct authenticated bridge caller also must not bypass the old uncertainty.
    with pytest.raises(rb.RemoteBridgeError): svc.handle(message(newer, key='continue-later-0002'))
    assert len(owner.prompts) == 2


def test_change_after_durable_claim_is_proved_no_effect(local, monkeypatch):
    _, q = prepared(local)
    svc = local[0]
    original = cm.bridge_guard
    count = [0]
    def race(*a):
        count[0] += 1
        if count[0] == 2: local[2].text = 'Human answered after the first preflight'
        return original(*a)
    monkeypatch.setattr(cm, 'bridge_guard', race)
    assert svc.handle(message(q))['result']['message_state'] == 'BLOCKED'
    assert svc.handle(message(q))['result']['message_state'] == 'BLOCKED'
    assert len(local[2].prompts) == 1


def test_capability_does_not_change_binding_hash_or_allow_native_backend(local):
    svc, adapter, owner, _, _ = local
    b = svc.cfg.bindings[0]
    before = adapter.binding_hash(b)
    public = svc.handle(request('capabilities'))['result']['projects'][0]['agents'][0]
    assert public['continuation_supported'] and public['continuation_schema'] == cm.SCHEMA
    assert adapter.binding_hash(b) == before
    assert 'continuation_supported' not in replace(b, backend='codex').public(continuation_supported=True)
    assert 'continuation_supported' not in replace(b, dispatch_enabled=False).public(continuation_supported=True)


def test_plain_text_cannot_be_new_job_or_formal_approval(local):
    job, q = prepared(local)
    svc = local[0]
    # A conversational confirmation is allowed; no structured control is clicked.
    svc.handle(message(q, text='Sí, usa ese repositorio privado con la audiencia actual.'))
    assert len(local[4].jobs()) == 1 and local[4].job(job['id'])['status'] == 'remote_delivered'
    assert 'no es' in local[2].prompts[-1].lower()


def test_unsupported_native_response_has_no_effect(local):
    _, q = prepared(local)
    req = message(q)
    req['operation'] = 'answer_native_request'
    with pytest.raises(rb.RemoteBridgeError): local[0].handle(req)
    assert len(local[2].prompts) == 1
