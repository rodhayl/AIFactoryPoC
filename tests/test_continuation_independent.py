"""Independent adversarial review: no host, model, or live channel effects."""
import json

import pytest

from orchestrator import continuation_messages as cm
from test_orchestrator import env
from test_local_agent_bridge import local, enqueue, receipt


def active(x):
    jid = enqueue(x)
    assert x.db.reserve_next() == jid
    x.m.dispatch_queued(jid)
    remote = x.m.queued_remote_job('local-primary', jid)
    remote = x.m.refresh_job('local-primary', remote['id'], 'owner')
    return remote, dict(machine_id='local-primary', job_id=remote['id'], revision=remote['revision'],
        expected_observation_sha256=remote['result']['continuation']['observation_sha256'],
        request_key='independent-followup-001', message_text='Continue the same authorized task.', by='owner')


def test_remote_pre_send_stale_capture_is_durable_blocked_not_zombie(local, monkeypatch):
    """A signed/owned pre-send refusal must remain reconcilable without replay."""
    x = local
    remote, args = active(x)
    original = x.m._call
    def race(machine, project, operation, **kwargs):
        if operation == 'continue_conversation':
            monkeypatch.setattr(x.h, 'agent_read_visible', lambda *a: 'Human has since answered this question.')
        return original(machine, project, operation, **kwargs)
    monkeypatch.setattr(x.m, '_call', race)
    result = x.m.continue_conversation(**args)
    assert len(x.h.prompts) == 1
    assert result['message_state'] == 'BLOCKED'
    assert x.m.continue_conversation(**args) == result
    assert len(x.h.prompts) == 1


def test_authenticated_ack_with_wrong_message_hash_cannot_infer_delivery(local, monkeypatch):
    x = local
    remote, args = active(x)
    original = x.m._call
    def tamper(machine, project, operation, **kwargs):
        response = original(machine, project, operation, **kwargs)
        if operation == 'continue_conversation':
            response['result'] = {**response['result'], 'message_sha256': '0'*64}
        return response
    monkeypatch.setattr(x.m, '_call', tamper)
    result = x.m.continue_conversation(**args)
    assert result['message_state'] == 'UNCERTAIN'
    assert len(x.h.prompts) == 2
    assert x.m.continue_conversation(**args)['message_state'] == 'UNCERTAIN'
    assert len(x.h.prompts) == 2
    monkeypatch.setattr(x.m, '_call', original)
    x.m.refresh_job('local-primary', remote['id'], 'owner')
    reconciled = cm.retained(x.m, remote['id'])
    assert len(reconciled) == 1 and reconciled[0]['message_state'] == 'DELIVERED'
    assert reconciled[0]['consumption'] == 'NOT_VERIFIED'
    assert len(x.h.prompts) == 2


def test_corrupt_central_side_history_fails_closed_without_new_prompt(local):
    x = local
    remote, args = active(x)
    x.m.continue_conversation(**args)
    with x.m.store.connect() as connection:
        row = connection.execute('SELECT data FROM remote_continuation_messages').fetchone()
        value = json.loads(row['data'])
        value['message_sha256'] = '0'*64
        connection.execute('UPDATE remote_continuation_messages SET data=?', (json.dumps(value),))
    with pytest.raises(ValueError):
        x.m.continue_conversation(**args)
    assert len(x.h.prompts) == 2


def test_pause_after_central_claim_is_blocked_before_transport(local, monkeypatch):
    x = local
    remote, args = active(x)
    original = cm.central_guard
    calls = []
    def pause_after_first(*guard_args):
        calls.append(True)
        original(*guard_args)
        if len(calls) == 1:
            x.db.set_paused(True, 'human')
    monkeypatch.setattr(cm, 'central_guard', pause_after_first)
    result = x.m.continue_conversation(**args)
    assert result['message_state'] == 'BLOCKED'
    assert len(x.h.prompts) == 1
    assert len(cm.retained(x.m, remote['id'])) == 1


def test_malformed_side_audit_cannot_suppress_valid_original_receipt(local):
    x = local
    remote, args = active(x)
    x.m.continue_conversation(**args)
    journal = x.m.local_bridge.journal
    with journal.connection() as connection:
        row = connection.execute('SELECT result_json FROM continuation_messages').fetchone()
        value = json.loads(row['result_json'])
        value['message_state'] = []
        connection.execute('UPDATE continuation_messages SET result_json=?', (json.dumps(value),))
    receipt(x, remote['primary_job_id'])
    observed = x.m.refresh_job('local-primary', remote['id'], 'owner')
    assert observed['status'] == 'succeeded'
    assert x.m._closures().get(remote['id'])['acceptance'] == 'NOT_REVIEWED'
    assert len(x.h.prompts) == 2
