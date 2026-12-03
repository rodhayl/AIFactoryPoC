"""Synthetic nonces only; no VM, private campaign data or model calls."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace

import pytest

from orchestrator import remote_git as rg
from orchestrator.control_delivery import GitPublisher
from orchestrator.receipt_redaction import git_receipt_export, redact_nonce_text
from orchestrator.remote_closure import digest
from test_remote_bridge import local, setup, request as bridge_request
from test_remote_git import channel, remote_manager, enable, add, request, tick, exported, ledger, git

NONCE = '0123456789abcdef'


def captured():
    text = '[ORQ test-job nonce=' + NONCE + ']\nEcho ' + NONCE
    sha = hashlib.sha256(text.encode()).hexdigest()
    return {'id': 'herdr:' + sha, 'kind': 'capture', 'sha256': sha, 'content': text}


def old_export():
    native = {'summary': 'Summary echo ' + NONCE, 'evidence': [captured()],
              'identity': {'dispatch_id': 'dispatch1'}, 'receipt_id': 'dispatch1:1',
              'sequence': 1, 'technical_status': 'failed', 'control': None}
    return {'schema': rg.RECEIPT_SCHEMA, 'receipt': native, 'receipt_sha256': digest(native),
            'integrity': True, 'acceptance': 'NOT_REVIEWED', 'technical_status': 'failed'}


@pytest.mark.parametrize('text', ['nonce=' + NONCE, '"nonce": "' + NONCE + '"',
                               "'nonce' = '" + NONCE + "'", 'NONCE=' + NONCE])
def test_labelled_historical_nonce_redacted(text):
    assert NONCE not in redact_nonce_text(text)


def test_native_export_redacts_capture_and_unlabelled_result_echo_without_changing_local_state(local):
    svc, adapter, herdr, project, db = local
    jid = svc.handle(bridge_request())['result']['local_job_id']; job = db.job(jid)
    nonce = job['nonce']; herdr.phase = 'done'; herdr.text = '[ORQ ' + jid + ' nonce=' + nonce + ']\nBare ' + nonce
    project.result_dir.mkdir(parents=True, exist_ok=True)
    data = {'job_id': jid, 'nonce': nonce, 'status': 'completed', 'summary': 'Echo ' + nonce,
            'criteria': [{'id': 1, 'met': True, 'evidence': 'Bare ' + nonce}]}
    path = project.result_dir / (jid + '.json'); path.write_text(json.dumps(data)); original = path.read_bytes()
    result = svc.handle(bridge_request('results', 'nonce-poll1'))['result']
    assert nonce not in json.dumps(result) and '[REDACTADO]' in json.dumps(result)
    assert nonce in herdr.prompts[0] and db.job(jid)['nonce'] == nonce and path.read_bytes() == original
    for row in result['evidence']:
        assert hashlib.sha256(row['content'].encode()).hexdigest() == row['sha256']
    again = svc.handle(bridge_request('results', 'nonce-poll2'))['result']
    assert again == result and len(herdr.prompts) == 1


def test_git_projection_preserves_native_hash_and_content_but_hashes_redacted_bytes():
    original = old_export(); before = deepcopy(original)
    public = git_receipt_export(original)
    assert original == before and NONCE not in json.dumps(public)
    assert public['receipt_sha256'] == digest(public['receipt']) != original['receipt_sha256']
    assert public['receipt_export']['native_receipt_sha256'] == original['receipt_sha256']
    assert public['receipt_export']['native_integrity'] is True
    assert public['receipt_export']['not_native_receipt'] is True
    assert public['receipt']['identity'] == original['receipt']['identity']
    assert public['receipt']['receipt_id'] == original['receipt']['receipt_id']
    assert public['acceptance'] == 'NOT_REVIEWED'
    row = public['receipt']['evidence'][0]
    assert row['id'] == 'herdr:' + row['sha256']
    assert row['sha256'] == hashlib.sha256(row['content'].encode()).hexdigest()
    assert git_receipt_export(public) == public


def test_unchanged_large_evidence_and_control_declaration_not_rewritten():
    original = old_export()
    original['receipt']['summary'] = 'Plain'
    content = 'a' * 128000
    original['receipt']['evidence'] = [{'id': 'result1', 'kind': 'result', 'content': content,
                                      'sha256': hashlib.sha256(content.encode()).hexdigest()}]
    original['receipt_sha256'] = digest(original['receipt'])
    assert git_receipt_export(original) == original
    original['receipt']['evidence'].append(captured())
    original['receipt']['control'] = {'receipt_sha256': 'c' * 64, 'state': 'FINISHED'}
    original['receipt_sha256'] = digest(original['receipt'])
    public = git_receipt_export(original)
    assert public['receipt']['control'] == original['receipt']['control']
    assert public['receipt_export']['not_native_receipt'] is True


@pytest.mark.parametrize('already_pushed', [False, True])
def test_old_unsafe_pending_is_reconciled_without_repush_or_dispatch(channel, monkeypatch, already_pushed):
    x = channel; enable(x); add(x, request()); tick(x)
    jid = x.db.reserve_next(); x.remote.dispatch_queued(jid)
    remote = x.remote.list_jobs('machine')[0]
    original_call = x.remote.transport.call
    def call(*args):
        response = original_call(*args)
        if args[1]['operation'] in ('results', 'status'):
            response['result']['evidence'].append(captured())
        return response
    x.remote.transport.call = call
    x.remote.refresh_job('machine', remote['id'], 'owner')
    native_before = x.remote._closures().get(remote['id'])
    sanitizer = rg.git_receipt_export
    monkeypatch.setattr(rg, 'git_receipt_export', lambda value: value)
    class Lost(GitPublisher):
        def publish(self, commit):
            if already_pushed: super().publish(commit)
            raise OSError('synthetic lost reply')
    x.m.git_publisher_factory = Lost
    tick(x)
    pending = ledger(x)['requests']['qa1']['publication']
    assert pending and NONCE in pending['body']
    monkeypatch.setattr(rg, 'git_receipt_export', sanitizer)
    pushed = []
    class Checked(GitPublisher):
        def publish(self, commit):
            pushed.append(commit)
            assert commit != pending['commit']
            return super().publish(commit)
    x.m.git_publisher_factory = Checked
    tick(x); public = exported(x)
    assert NONCE not in json.dumps(public) and public['receipt_export']['not_native_receipt']
    assert x.remote._closures().get(remote['id']) == native_before
    item = ledger(x)['requests']['qa1']
    assert item['publication'] is None and item['publication_history'][-1]['commit'] == pending['commit']
    assert item['publication_history'][-1]['disposition'] == ('published_before_redaction' if already_pushed else 'superseded_before_push')
    assert len(pushed) == 1
    before = git(x.work, 'ls-remote', str(x.bare), 'refs/heads/results'); tick(x)
    assert git(x.work, 'ls-remote', str(x.bare), 'refs/heads/results') == before
    assert len(x.db.jobs()) == 1 and len([r for r in x.remote.transport.calls if r['operation'] == 'dispatch']) == 1


def test_divergent_unsafe_pending_blocks_without_publication():
    value = old_export(); body = rg.canonical(value) + b'\n'
    pending = {'body': body.decode(), 'commit': 'a' * 40, 'parent': 'b' * 40, 'path': 'results/old.json', 'sha256': 'd' * 64}
    item = {'publication': deepcopy(pending)}
    class Divergent:
        def verify(self): pass
        def tip(self): return 'c' * 40
        def contains(self, ancestor, tip): return False
        def publish(self, commit): pytest.fail('must not publish divergent pending')
    manager = SimpleNamespace(git_publisher_factory=lambda project: Divergent())
    cfg = SimpleNamespace(publisher_project=lambda: None)
    state = SimpleNamespace(save=lambda: pytest.fail('must retain uncertain intent'))
    with pytest.raises(rg.BridgeError, match='divergente'):
        rg.publish(manager, cfg, state, 'qa1', item, body)
    assert item['publication'] == pending
