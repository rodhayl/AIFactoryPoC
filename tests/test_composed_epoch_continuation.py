"""Composition boundary: published continuations survive Git epochs, never replay."""
from dataclasses import asdict, replace
import hashlib
import json
import subprocess

import pytest
from starlette.testclient import TestClient

from orchestrator import remote_bridge as rb
from orchestrator.bridge_manager import BridgeManager, BridgeError, GitChannel, digest
from orchestrator.control_delivery import GitPublisher
from orchestrator.remote_git import Ledger, request_key
from orchestrator.remote_git_migration import migrate_channel
from orchestrator.web import create_app
from test_continuation_integration import queued, continuation, channel, remote_owner, remote_manager, setup
from test_remote_git import add, action, tick, git, exported
from test_orchestrator import env
from test_workspace import HDR, InertDispatcher


def completed_continuation(x, owner, tmp_path, state):
    job, jid, svc, wire, calls = queued(x, owner, tmp_path)
    message = continuation(job)
    if state == 'BLOCKED':
        owner[2].text = 'The original human conversation changed before delivery.'
    add(x, message); tick(x)
    assert exported(x, message['request_id'])['continuation_message']['message_state'] == state
    original = owner[4].job(job['result']['local_job_id'])
    result = {'job_id': original['id'], 'nonce': original['nonce'], 'status': 'completed',
              'summary': 'Useful original task completed',
              'criteria': [{'id': 1, 'met': True, 'evidence': 'Existing original result'}]}
    (owner[3].result_dir / (original['id'] + '.json')).write_bytes(rb.canonical(result))
    x.remote.refresh_job('machine', job['id'], 'owner'); tick(x)
    assert x.db.job(jid)['status'] == 'succeeded' and not x.db.reservations()
    action(x, 'disable'); tick(x); x.m.close()
    wire.close()
    return message, job, calls, len(owner[2].prompts)


def epoch_target(x, tmp_path):
    target = tmp_path / 'coordinator-epoch.git'
    subprocess.run(['git', 'init', '--bare', str(target)], check=True, capture_output=True)
    git(x.work, 'remote', 'add', 'external', str(target))
    old = Ledger(GitChannel(x.b.project, x.b), x.b).data
    git(x.work, 'push', 'external', old['cursor'] + ':refs/heads/ingress')
    pub = GitPublisher(x.b.publisher_project()); tip = pub.tip()
    git(x.work, 'push', 'external', tip + ':refs/heads/return')
    x.cfg.data_dir = tmp_path; (tmp_path / 'orchestrator.lock').touch()
    return replace(x.b, remote='external', remote_url=str(target), branch='ingress', results_branch='return')


def cut(x, old, new):
    state = Ledger(GitChannel(old.project, old), old).data
    row = x.db.one("SELECT revision FROM managed_bridges WHERE project_id='demo'")
    return migrate_channel(x.db, x.cfg, old, asdict(new), revision=row['revision'],
                           old_ledger_sha256=digest(state), approval='Same authorized private audience', by='fixture')


def published(cfg, rid):
    pub = GitPublisher(cfg.publisher_project()); tip = pub.tip()
    index = json.loads(pub.blob(tip, cfg.results_dir + '/index.json'))
    return json.loads(pub.blob(tip, index['receipts'][rid]['path']))


@pytest.mark.parametrize('state', ['DELIVERED', 'BLOCKED'])
def test_resolved_continuation_survives_two_epochs_and_gui_without_extra_prompt(channel, remote_owner, tmp_path, env, state):
    x = channel
    msg, job, calls, prompts = completed_continuation(x, remote_owner, tmp_path, state)
    original = exported(x, msg['request_id']); first = epoch_target(x, tmp_path)
    before_jobs = [dict(j) for j in x.db.jobs()]
    cut(x, x.b, first)
    x.m = BridgeManager(x.db, x.cfg, clock=lambda: x.clock[0], remotes=x.remote)
    action(x, 'enable'); tick(x)
    assert published(first, msg['request_id']) == original
    cfg = replace(env.cfg, remote_git_channels={'demo': first})
    client = TestClient(create_app(cfg, x.db, InertDispatcher(), env.herdr, b'q' * 32,
                                  bridges=x.m, remotes=x.remote), client=('127.0.0.1', 5000))
    page = client.get('/bridges', headers=HDR)
    assert page.status_code == 200 and 'Buzones y conexiones' in page.text
    assert 'ingress' in page.text and 'return' in page.text and 'requests.json' in page.text
    assert str(x.work) not in page.text  # local repository paths are not exposed
    action(x, 'disable'); tick(x); x.m.close()
    current = Ledger(GitChannel(first.project, first), first).data
    git(x.work, 'push', 'external', current['cursor'] + ':refs/heads/ingress2')
    tip = GitPublisher(first.publisher_project()).tip()
    git(x.work, 'push', 'external', tip + ':refs/heads/return2')
    second = replace(first, branch='ingress2', results_branch='return2')
    cut(x, first, second)
    x.m = BridgeManager(x.db, x.cfg, clock=lambda: x.clock[0], remotes=x.remote)
    action(x, 'enable'); tick(x); tick(x)
    final = Ledger(GitChannel(second.project, second), second).data
    assert len(final['source_epochs']) == 2
    assert published(second, msg['request_id']) == original
    assert final['requests'][msg['request_id']]['source_configuration']['branch'] == x.b.branch
    assert request_key(x.b, msg['request_id']) == request_key(second, msg['request_id'])
    assert [dict(j) for j in x.db.jobs()] == before_jobs
    assert len(remote_owner[2].prompts) == prompts and calls.count('continue_conversation') == 1
    assert original['acceptance'] == 'NOT_REVIEWED'  # migration never requires human acceptance


@pytest.mark.parametrize('fault', ['uncertain', 'malformed', 'foreign-observation', 'missing-index', 'wrong-body-hash', 'wrong-published-commit'])
def test_epoch_rejects_unresolved_or_mismatched_continuation_publication(channel, remote_owner, tmp_path, fault):
    x = channel
    msg, job, calls, prompts = completed_continuation(x, remote_owner, tmp_path, 'DELIVERED')
    ledger = Ledger(GitChannel(x.b.project, x.b), x.b)
    item = ledger.data['requests'][msg['request_id']]
    body = exported(x, msg['request_id'])
    if fault == 'uncertain': body['continuation_message']['message_state'] = 'UNCERTAIN'
    if fault == 'malformed': body['continuation_message']['consumption'] = 'invented-read'
    if fault == 'foreign-observation': body['continuation_message']['observation_sha256'] = 'a' * 64
    if fault in ('uncertain', 'malformed', 'foreign-observation'):
        # Deliberately publish an internally consistent but semantically invalid
        # synthetic snapshot. A hash alone must not permit migration.
        raw = rb.canonical(body) + b'\n'; sha = hashlib.sha256(raw).hexdigest()
        pub = GitPublisher(x.b.publisher_project()); tip = pub.tip()
        index = json.loads(pub.blob(tip, x.b.results_dir + '/index.json'))
        path = x.b.results_dir + '/' + msg['request_id'] + '/' + sha + '.json'
        index['receipts'][msg['request_id']] = {'sha256': sha, 'path': path, 'request_sha256': item['sha256']}
        commit = pub.build(tip, path, raw, rb.canonical(index) + b'\n'); pub.publish(commit)
        item['published_sha256'] = sha; item['published_commit'] = commit
    elif fault == 'missing-index':
        item['request']['request_id'] = 'foreign-id'
        item['sha256'] = digest(item['request'])
        ledger.data['requests']['foreign-id'] = ledger.data['requests'].pop(msg['request_id'])
    elif fault == 'wrong-published-commit':
        item['published_commit'] = x.base
    else:
        item['published_sha256'] = 'b' * 64
    ledger.save()
    before = ledger.data
    new = epoch_target(x, tmp_path)
    with pytest.raises((BridgeError, ValueError)):
        cut(x, x.b, new)
    assert Ledger(GitChannel(x.b.project, x.b), x.b).data == before
    assert x.db.one("SELECT fingerprint FROM managed_bridges WHERE project_id='demo'")[0] == x.b.fingerprint()
    assert not (x.work / '.git' / new.state_directory).exists()
    assert len(remote_owner[2].prompts) == prompts and calls.count('continue_conversation') == 1
