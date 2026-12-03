"""Native same-dispatch correction: synthetic owner/DB, no live host or model."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import os
import pytest

from orchestrator import remote_bridge as rb
from orchestrator.engine import build_prompt
from test_remote_bridge import local, setup, request, SECRET


def invalid_receipt(local, *, evidence=18756, summary='Native result', met=True):
    svc, adapter, herdr, project, db = local
    jid = svc.handle(request())['result']['local_job_id']
    job = db.job(jid)
    data = {'job_id': jid, 'nonce': job['nonce'], 'status': 'completed', 'summary': summary,
            'criteria': [{'id': 1, 'met': met, 'evidence': 'é' * evidence}]}
    path = project.result_dir / (jid + '.json')
    path.write_bytes(rb.canonical(data))
    return job, path, data


def correction(path, cid='fix1', **extra):
    req = request('request_result_correction', cid=cid,
                  payload={'dispatch_id': 'cmd1', 'correction_id': cid,
                           'expected_result_sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    req.update(extra)
    return req


def test_producer_states_actual_receipt_limits(local):
    job, _, _ = invalid_receipt(local)
    prompt = build_prompt(job, local[3])
    assert all(x in prompt for x in ('8000', '16000', '200000', 'artefactos extensos'))


def test_length_diagnostic_is_correlated_safe_and_not_completion(local):
    svc, _, _, project, _ = local
    job, path, _ = invalid_receipt(local)
    value = svc.handle(request('results', 'read1'))['result']
    diag = value['result_correction']
    assert value['technical_status'] == 'unknown' and svc.journal.lookup('cmd1')['state'] == 'DELIVERED'
    assert diag == {'schema': rb.CORRECTION_SCHEMA, 'eligible': True,
                    'source_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                    'issues': [{'code': 'criterion_evidence_too_long', 'criterion_id': 1, 'actual': 18756, 'limit': 16000}]}
    assert job['nonce'] not in json.dumps(value) and 'é' * 5 not in json.dumps(value, ensure_ascii=False)
    assert rb.local_result(job, project)['phase'] == 'invalid_local_result'


def test_exact_boundaries_remain_strict(local):
    job, path, data = invalid_receipt(local, evidence=16000, summary='s' * 8000)
    assert rb.local_result(job, local[3])['technical_status'] == 'succeeded'
    data['summary'] += 's'; data['criteria'][0]['evidence'] += 'é'
    path.write_bytes(rb.canonical(data))
    value = rb.local_result(job, local[3])
    assert value['technical_status'] == 'unknown'
    assert [x['code'] for x in value['result_correction']['issues']] == ['summary_too_long', 'criterion_evidence_too_long']


@pytest.mark.parametrize('kind', ['nonce', 'job', 'status', 'empty_summary', 'empty_evidence', 'duplicate_id', 'met_type', 'extra_key', 'old', 'symlink', 'hardlink'])
def test_uncorrelated_or_malformed_data_is_never_correction_eligible(local, kind, tmp_path):
    svc, _, herdr, project, _ = local
    job, path, data = invalid_receipt(local)
    if kind == 'nonce': data['nonce'] = 'foreign'
    if kind == 'job': data['job_id'] = 'foreign'
    if kind == 'status': data['status'] = 'running'
    if kind == 'empty_summary': data['summary'] = ''
    if kind == 'empty_evidence': data['criteria'][0]['evidence'] = ''
    if kind == 'duplicate_id': data['criteria'][0]['id'] = 2
    if kind == 'met_type': data['criteria'][0]['met'] = 'true'
    if kind == 'extra_key': data['other'] = 'x'
    path.write_bytes(rb.canonical(data))
    if kind == 'old': os.utime(path, (1, 1))
    if kind in ('symlink', 'hardlink'):
        target = tmp_path / 'outside'; target.write_bytes(path.read_bytes()); path.unlink()
        path.symlink_to(target) if kind == 'symlink' else os.link(target, path)
    value = rb.local_result(job, project)
    assert value['technical_status'] == 'unknown' and 'result_correction' not in value
    with pytest.raises((rb.RemoteBridgeError, OSError)):
        svc.handle(correction(path))
    assert len(herdr.prompts) == 1 and svc.journal.latest_correction('cmd1') is None


def test_request_preserves_original_job_and_bytes_then_owner_result_closes_normally(local):
    svc, _, herdr, project, db = local
    job, path, data = invalid_receipt(local)
    raw = path.read_bytes(); before = dict(db.job(job['id'])); original = dict(svc.journal.lookup('cmd1'))
    req = correction(path)
    ack = svc.handle(req)['result']
    assert ack['correction_state'] == 'DELIVERED' and ack['technical_status'] == 'unknown'
    assert len(herdr.prompts) == 2 and 'Do authorised work' not in herdr.prompts[-1]
    assert 'No repitas su tarea' in herdr.prompts[-1] and job['nonce'] in herdr.prompts[-1]
    assert path.read_bytes() == raw and dict(db.job(job['id'])) == before
    assert dict(svc.journal.lookup('cmd1')) == original
    assert svc.journal.correction('fix1')['original_bytes'] == raw
    assert len(db.rows('SELECT * FROM jobs')) == 1
    assert job['nonce'] not in json.dumps(ack)
    assert svc.handle(req)['result'] == ack and len(herdr.prompts) == 2
    pending = svc.handle(request('results', 'read2'))['result']
    assert pending['technical_status'] == 'unknown' and pending['result_correction_request'] == ack
    data['criteria'][0]['evidence'] = 'See retained original evidence; original outcome preserved.'
    path.write_bytes(rb.canonical(data))
    done = svc.handle(request('results', 'read3'))['result']
    assert done['technical_status'] == 'succeeded' and done['acceptance'] == 'NOT_INFERRED'
    assert svc.journal.lookup('cmd1')['state'] == 'RECONCILED' and len(herdr.prompts) == 2
    assert db.job(job['id'])['status'] == 'succeeded'


def test_failed_outcome_is_not_changed_by_format_correction(local):
    svc, _, _, _, _ = local
    _, path, data = invalid_receipt(local, met=False)
    svc.handle(correction(path))
    data['criteria'][0]['evidence'] = 'Original criterion failed, still failed.'
    path.write_bytes(rb.canonical(data))
    assert svc.handle(request('results', 'read1'))['result']['technical_status'] == 'failed'


def test_concurrent_correction_and_new_key_cannot_send_twice(local):
    svc, _, herdr, _, _ = local
    _, path, _ = invalid_receipt(local)
    req = correction(path)
    with ThreadPoolExecutor(max_workers=6) as pool:
        rows = list(pool.map(lambda _: svc.handle(req), range(6)))
    assert len(herdr.prompts) == 2
    assert all(x['result']['correction_state'] in ('DELIVERED', 'UNCERTAIN') for x in rows)
    with pytest.raises(rb.RemoteBridgeError, match='Corrección repetida'):
        svc.handle(correction(path, 'other-key'))
    assert len(herdr.prompts) == 2


@pytest.mark.parametrize('crash', [False, True])
def test_lost_reply_or_process_death_is_retained_never_resent(local, crash):
    svc, adapter, herdr, _, _ = local
    _, path, _ = invalid_receipt(local)
    req = correction(path); original = herdr.agent_prompt
    def lost(name, text):
        original(name, text)
        if crash: raise KeyboardInterrupt()
        raise ConnectionError('secret=do-not-export')
    herdr.agent_prompt = lost
    if crash:
        with pytest.raises(KeyboardInterrupt): svc.handle(req)
    else:
        assert svc.handle(req)['result']['correction_state'] == 'UNCERTAIN'
    resumed = rb.BridgeService(svc.cfg, rb.Journal(svc.journal.path, 'vm1', 'central'), adapter, SECRET)
    value = resumed.handle(req)['result']
    assert value['correction_state'] == 'UNCERTAIN' and len(herdr.prompts) == 2
    assert 'do-not-export' not in json.dumps(value)


def test_hash_change_or_busy_before_intent_never_sends(local):
    svc, _, herdr, _, _ = local
    _, path, data = invalid_receipt(local)
    req = correction(path); data['summary'] = 'Changed by owner'; path.write_bytes(rb.canonical(data))
    with pytest.raises(rb.RemoteBridgeError, match='cambió'): svc.handle(req)
    herdr.phase = 'working'
    with pytest.raises(rb.RemoteBridgeError, match='ocupado'): svc.handle(correction(path))
    assert len(herdr.prompts) == 1 and svc.journal.latest_correction('cmd1') is None


def test_race_after_intent_proves_no_send_and_requires_same_key(local):
    svc, adapter, herdr, _, _ = local
    _, path, data = invalid_receipt(local)
    req = correction(path); raw = path.read_bytes(); original = adapter.correction_source; calls = 0
    def race(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            data['summary'] = 'Owner changed before send'; path.write_bytes(rb.canonical(data))
        return original(*args)
    adapter.correction_source = race
    assert svc.handle(req)['result']['correction_state'] == 'BLOCKED' and len(herdr.prompts) == 1
    path.write_bytes(raw); adapter.correction_source = original
    assert svc.handle(req)['result']['correction_state'] == 'DELIVERED' and len(herdr.prompts) == 2


@pytest.mark.parametrize('change', ['disabled', 'read_only', 'handoff', 'thread', 'free_text', 'different_key'])
def test_existing_authority_and_closed_payload_fence_correction(local, change):
    svc, adapter, herdr, _, _ = local
    _, path, _ = invalid_receipt(local)
    req = correction(path); binding = svc.cfg.bindings[0]
    if change == 'disabled': binding = replace(binding, dispatch_enabled=False)
    if change == 'read_only': binding = replace(binding, operations=('status', 'results'))
    if change == 'handoff': binding = replace(binding, handoff_confirmed=False)
    if change == 'thread': req['thread_id'] = 'other'
    if change == 'free_text': req['payload']['instructions'] = 'Do something else'
    if change == 'different_key': req['idempotency_key'] = 'other'
    svc = rb.BridgeService(replace(svc.cfg, bindings=(binding,)), svc.journal, adapter, SECRET)
    with pytest.raises(rb.RemoteBridgeError): svc.handle(req)
    assert len(herdr.prompts) == 1


def test_capability_does_not_modify_retained_binding_hash(local):
    svc, adapter, _, _, _ = local
    binding = svc.cfg.bindings[0]; before = adapter.binding_hash(binding)
    value = svc.handle(request('capabilities'))['result']['projects'][0]['agents'][0]
    assert value['result_correction_supported'] is True and value['result_correction_schema'] == rb.CORRECTION_SCHEMA
    assert binding.operations == ('dispatch', 'status', 'results') and adapter.binding_hash(binding) == before


def test_native_pause_before_claim_and_after_claim_never_sends(local):
    svc, adapter, herdr, _, db = local
    _, path, _ = invalid_receipt(local); req = correction(path)
    db.set_paused(True, 'test')
    with pytest.raises(rb.RemoteBridgeError, match='pausada'): svc.handle(req)
    assert svc.journal.latest_correction('cmd1') is None
    db.set_paused(False, 'test')
    original = adapter.correction_source; calls = 0
    def pause_before_second(*args):
        nonlocal calls
        calls += 1
        if calls == 2: db.set_paused(True, 'test')
        return original(*args)
    adapter.correction_source = pause_before_second
    assert svc.handle(req)['result']['correction_state'] == 'BLOCKED'
    assert len(herdr.prompts) == 1 and db.paused()


@pytest.mark.parametrize('change', ['status', 'met', 'ids', 'nonce'])
def test_corrected_receipt_cannot_change_original_outcome_or_identity(local, change):
    svc, _, herdr, _, db = local
    job, path, data = invalid_receipt(local, met=False)
    svc.handle(correction(path))
    data['criteria'][0]['evidence'] = 'Short original evidence.'
    if change == 'status': data['status'] = 'failed'
    if change == 'met': data['criteria'][0]['met'] = True
    if change == 'ids': data['criteria'][0]['id'] = 2
    if change == 'nonce': data['nonce'] = 'other'
    path.write_bytes(rb.canonical(data))
    value = svc.handle(request('results', 'read'))['result']
    assert value['technical_status'] == 'unknown' and value['phase'] == 'invalid_local_result'
    assert db.job(job['id'])['status'] == 'remote_delivered'
    assert svc.journal.lookup('cmd1')['state'] == 'DELIVERED' and len(herdr.prompts) == 2


def test_changed_native_target_is_fenced_before_effect(local):
    svc, _, herdr, _, db = local
    job, path, _ = invalid_receipt(local)
    with db.tx() as c:
        c.execute('UPDATE jobs SET target_json=? WHERE id=?',
                  (json.dumps({'mode': 'remote_bridge', 'thread_id': 'different'}), job['id']))
    with pytest.raises(rb.RemoteBridgeError, match='Destino nativo'): svc.handle(correction(path))
    assert len(herdr.prompts) == 1


def test_unsupported_adapter_never_advertises_or_accepts_correction(local):
    from orchestrator.local_agent_bridge import SameQueueAdapter
    assert SameQueueAdapter.result_correction_supported is False
    svc, adapter, herdr, _, _ = local
    _, path, _ = invalid_receipt(local)
    adapter.result_correction_supported = False
    for op in ('capabilities', 'discover_agents'):
        value = svc.handle(request(op))['result']
        rows = value['projects'][0]['agents'] if op == 'capabilities' else value['agents']
        assert 'result_correction_supported' not in rows[0]
    with pytest.raises(rb.RemoteBridgeError, match='adaptador'): svc.handle(correction(path))
    assert len(herdr.prompts) == 1


def test_blocked_key_cannot_rearm_behind_another_pending_correction(local):
    svc, adapter, herdr, _, _ = local
    _, path, data = invalid_receipt(local); raw = path.read_bytes(); first = correction(path)
    source = adapter.correction_source; calls = 0
    def race(*args):
        nonlocal calls
        calls += 1
        if calls == 2: raise rb.RemoteBridgeError('Before send', 'BLOCKED')
        return source(*args)
    adapter.correction_source = race
    assert svc.handle(first)['result']['correction_state'] == 'BLOCKED'
    adapter.correction_source = source
    data['summary'] = 'Different observed bytes'; path.write_bytes(rb.canonical(data))
    assert svc.handle(correction(path, 'second'))['result']['correction_state'] == 'DELIVERED'
    path.write_bytes(raw)
    with pytest.raises(rb.RemoteBridgeError, match='pendiente'): svc.handle(first)
    assert len(herdr.prompts) == 2 and svc.journal.correction('fix1')['state'] == 'BLOCKED'


def test_rearmed_earlier_key_keeps_its_own_outcome_not_later_blocked_source(local):
    svc, adapter, herdr, _, db = local
    job, path, data = invalid_receipt(local, met=False); raw = path.read_bytes(); first = correction(path)
    source = adapter.correction_source; calls = 0
    def race(*args):
        nonlocal calls
        calls += 1
        if calls % 2 == 0: raise rb.RemoteBridgeError('Before send', 'BLOCKED')
        return source(*args)
    adapter.correction_source = race
    assert svc.handle(first)['result']['correction_state'] == 'BLOCKED'
    data['criteria'][0]['met'] = True; path.write_bytes(rb.canonical(data))
    assert svc.handle(correction(path, 'second'))['result']['correction_state'] == 'BLOCKED'
    path.write_bytes(raw); adapter.correction_source = source
    assert svc.handle(first)['result']['correction_state'] == 'DELIVERED'
    data['criteria'][0]['evidence'] = 'Short evidence'
    path.write_bytes(rb.canonical(data))  # unrelated BLOCKED source had met=True
    wrong = svc.handle(request('results', 'read1'))['result']
    assert wrong['technical_status'] == 'unknown' and db.job(job['id'])['status'] == 'remote_delivered'
    data['criteria'][0]['met'] = False; path.write_bytes(rb.canonical(data))
    right = svc.handle(request('results', 'read2'))['result']
    assert right['technical_status'] == 'failed'
    assert right['result_correction_request']['correction_id'] == 'fix1' and len(herdr.prompts) == 2
