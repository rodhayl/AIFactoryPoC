"""Native per-job return with anonymous local Git/SQLite evidence only."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from orchestrator.agent_inbox import Source
from orchestrator.control_followup import ControlFollowup, pin_source, read_followup
from orchestrator.control_delivery import assignment, deliver
from orchestrator.control_job_result import ControlJobReturn, ControlJobResults, parse_config, pin_return, read_job_result
from orchestrator.control_job_protocol import ProtocolError, canonical, produce, sha, write_result
from test_orchestrator import env  # noqa: F401
from test_control_delivery import channel, job, git, CONTROL  # noqa: F401
from test_control_followup import retained


@pytest.fixture
def native(channel):
    ch = channel
    ch.project = replace(ch.project, control_followup_source='owner-return', control_followup_owner='fixture-owner',
                         control_job_return=ControlJobReturn('refs/heads/work/owner-results', 'docs/job-results'))
    ch.env.cfg.projects[ch.project.id] = ch.project
    ch.source = Source('owner-return', ch.project.id, 'control', 'owner-context', 'bridge', True,
                       state_path='bridge.json', expected_source='fixture:control', thread_id='fixture-thread')
    ch.env.cfg.inbound_sources[ch.source.id] = ch.source
    ch.jid = job(ch)
    ch.binding = pin_return(ch.env.cfg, ch.project, ch.jid)
    assert ch.binding
    deliver(ch.env.db, ch.project, ch.jid, followup_binding=pin_source(ch.env.cfg, ch.project), job_result_binding=ch.binding)
    ch.detail = ch.env.db.intent(ch.jid, 'send_prompt')['detail']
    ch.control = git(ch.repo, 'show', ch.detail['commit'] + ':' + CONTROL)
    git(ch.repo, 'checkout', '-b', 'work/owner-results', ch.detail['commit'])
    (ch.repo/'docs/report.txt').write_text('Existing genuine fixture report. This is not project evidence.\n')
    git(ch.repo, 'add', 'docs/report.txt'); git(ch.repo, 'commit', '-m', 'fixture evidence')
    ch.evidence_commit = git(ch.repo, 'rev-parse', 'HEAD').decode().strip()
    ch.producer_args = dict(repo=ch.repo, publication_commit=ch.detail['commit'], assignment_path=ch.detail['assignment_path'],
                            evidence_commit=ch.evidence_commit, receipt_path='docs/report.txt', executor_id='fixture-owner',
                            thread_id='fixture-thread', completed_at='2026-11-14T10:00:00Z')
    ch.raw = produce(**ch.producer_args)
    ch.result_file = ch.repo / ch.binding['result_path']
    ch.result_file.parent.mkdir(parents=True)
    ch.result_file.write_bytes(ch.raw)
    git(ch.repo, 'add', ch.binding['result_path']); git(ch.repo, 'commit', '-m', 'fixture finite result')
    ch.clock = [1000.0]
    ch.reader = ControlJobResults(ch.env.db, ch.env.cfg, clock=lambda: ch.clock[0])
    return ch


def view(ch):
    return read_job_result(ch.env.db, ch.env.cfg, ch.jid)


def effects(ch):
    return tuple([dict(r) for r in ch.env.db.rows('SELECT * FROM ' + table)]
                 for table in ('jobs', 'intents', 'reservations', 'decisions'))


def test_finite_result_independent_of_global_pending_and_unknown(native):
    ch = native
    before = effects(ch)
    result = ch.reader.refresh(ch.jid)
    assert result['status'] == 'REPORTED_COMPLETE'
    assert result['closure'] == {'declared_complete': True, 'declaration': 'job-completed',
                                 'semantic_success': 'UNVERIFIED', 'acceptance': 'NOT_REVIEWED'}
    assert read_followup(ch.env.db, ch.env.cfg, ch.jid)['status'] == 'UNKNOWN'
    retained(ch, 'ACCEPTED_PENDING')
    state_before = ch.project.control_state.read_bytes()
    global_result = ControlFollowup(ch.env.db, ch.env.cfg).refresh(ch.jid)
    assert global_result['status'] == 'ACCEPTED_PENDING'
    assert ch.reader.refresh(ch.jid)['status'] == 'REPORTED_COMPLETE'
    assert ch.project.control_state.read_bytes() == state_before
    assert effects(ch) == before
    assert not ch.env.herdr.prompts
    assert ch.env.db.job(ch.jid)['result_json'] is None
    assert 'source_key' not in json.dumps(result)
    assert 'remote_url' not in json.dumps(result)


def test_get_retention_only_and_idempotent_tip_advance(native, monkeypatch):
    ch = native
    assert ch.reader.refresh_due() == 1
    assert ch.reader.refresh_due() == 0
    (ch.repo/'unrelated.txt').write_text('Other work')
    git(ch.repo, 'add', 'unrelated.txt'); git(ch.repo, 'commit', '-m', 'Unrelated advance')
    ch.clock[0] += 60
    assert ch.reader.refresh_due() == 1
    result = view(ch)
    assert len(result['history']) == 1
    before = list(ch.env.db.conn().iterdump())
    import orchestrator.control_job_result as mod
    monkeypatch.setattr(mod, 'LocalGit', lambda *_: pytest.fail('GET started Git'))
    assert view(ch)['status'] == 'REPORTED_COMPLETE'
    assert list(ch.env.db.conn().iterdump()) == before


@pytest.mark.parametrize('field', ['job', 'occurrence', 'revision_bool', 'owner', 'thread', 'publication', 'receipt', 'extra'])
def test_foreign_invalid_native_receipt_rejected(native, field):
    ch = native
    data = json.loads(ch.raw)['data']
    if field == 'job': data['identity']['job_id'] = 'other'
    if field == 'occurrence': data['identity']['occurrence_id'] = 'other'
    if field == 'revision_bool': data['identity']['task_revision'] = True
    if field == 'owner': data['binding']['expected_owner'] = 'other'
    if field == 'thread': data['binding']['thread_id'] = 'other'
    if field == 'publication': data['publication']['commit'] = 'a' * 40
    if field == 'receipt': data['receipt']['sha256'] = 'f' * 64
    if field == 'extra': data['untrusted'] = 'extra'
    ch.result_file.write_bytes(canonical({'data': data, 'sha256': sha(canonical(data))}))
    git(ch.repo, 'add', ch.binding['result_path']); git(ch.repo, 'commit', '-m', 'invalid fixture')
    assert ch.reader.refresh(ch.jid)['status'] == 'UNKNOWN'
    assert view(ch)['last_verified'] is None


@pytest.mark.parametrize('field', ['disabled', 'source', 'owner', 'ref', 'remote', 'result', 'evidence', 'deleted', 'symlink'])
def test_prior_good_retained_after_source_or_receipt_changes(native, field):
    ch = native
    ch.reader.refresh(ch.jid)
    if field == 'disabled': ch.env.cfg.inbound_sources[ch.source.id] = replace(ch.source, enabled=False)
    elif field == 'source': ch.env.cfg.inbound_sources[ch.source.id] = replace(ch.source, thread_id='other')
    elif field == 'owner': ch.env.cfg.projects[ch.project.id] = replace(ch.project, control_followup_owner='other')
    elif field == 'ref': ch.env.cfg.projects[ch.project.id] = replace(ch.project, control_job_return=ControlJobReturn('refs/heads/other', 'docs/job-results'))
    elif field == 'remote': git(ch.repo, 'remote', 'set-url', 'origin', str(ch.repo/'unrelated'))
    else:
        if field == 'result':
            data = json.loads(ch.raw)['data']; data['completed_at'] = '2026-11-14T11:00:00Z'
            ch.result_file.write_bytes(canonical({'data': data, 'sha256': sha(canonical(data))}))
        if field == 'evidence': (ch.repo/'docs/report.txt').write_text('Replaced report')
        if field == 'deleted': ch.result_file.unlink()
        if field == 'symlink':
            ch.result_file.unlink(); ch.result_file.symlink_to('../report.txt')
        git(ch.repo, 'add', '-A'); git(ch.repo, 'commit', '-m', 'changed fixture')
    result = ch.reader.refresh(ch.jid)
    assert result['status'] == 'UNKNOWN'
    assert result['last_verified']['status'] == 'REPORTED_COMPLETE'
    assert result['last_verified']['observed_at'] == 1000


def test_historical_job_not_rebound(native):
    ch = native
    detail = dict(ch.detail); detail.pop('job_result_binding')
    ch.env.db.set_intent(ch.jid, 'send_prompt', 'done', detail)
    assert ch.reader.refresh(ch.jid)['status'] == 'UNKNOWN'
    assert ch.reader.refresh_due() == 0


def test_native_pin_precedes_engine_publication_and_recovery(native):
    ch = native
    jid = job(ch, dedup_key='engine-finite')
    assert ch.env.db.reserve_next() == jid
    ch.env.engine.run(jid, 'new')
    detail = ch.env.db.intent(jid, 'send_prompt')['detail']
    assert detail['job_result_binding'] == pin_return(ch.env.cfg, ch.project, jid)
    body = git(ch.repo, 'show', detail['commit'] + ':' + detail['assignment_path'])
    assert json.loads(body)['schema'] == 'aiorchestrator-control-assignment/2'
    assert sha(body) == detail['assignment_sha256']
    assert ch.env.db.job(jid)['status'] == 'control_published'


@pytest.mark.parametrize('ref', ['refs/heads/coordination/test-control', 'refs/remotes/origin/coordination/test-control',
                                'refs/heads/main', 'refs/remotes/other/return', 'refs/heads/x/../return'])
def test_unsafe_or_delivery_return_ref_rejected(native, ref):
    with pytest.raises(ValueError):
        parse_config({'ref': ref, 'receipts_dir': 'docs/results'}, native.cfg)


def test_producer_standalone_existing_evidence_and_exclusive_output(native, tmp_path):
    ch = native
    # Producer retries against the now-current return tip, not a stale branch guess.
    args = dict(ch.producer_args, evidence_commit=git(ch.repo, 'rev-parse', 'HEAD').decode().strip())
    import orchestrator.control_job_protocol as mod
    script = tmp_path/'producer.py'; shutil.copyfile(mod.__file__, script)
    output = tmp_path/'result.json'
    cmd = [sys.executable, '-I', '-B', str(script)]
    for key, value in args.items(): cmd.extend(['--' + key.replace('_', '-'), str(value)])
    cmd.extend(['--output', str(output), '--job-completed'])
    before = git(ch.repo, 'status', '--porcelain'), git(ch.repo, 'rev-parse', 'HEAD'), git(ch.repo, 'write-tree')
    for _ in range(2):
        done = subprocess.run(cmd, cwd=tmp_path, capture_output=True)
        assert done.returncode == 0, done.stderr
    assert output.read_bytes() == ch.raw
    assert before == (git(ch.repo, 'status', '--porcelain'), git(ch.repo, 'rev-parse', 'HEAD'), git(ch.repo, 'write-tree'))
    output.write_bytes(b'preserve conflicting output')
    assert subprocess.run(cmd, cwd=tmp_path, capture_output=True).returncode == 2
    assert output.read_bytes() == b'preserve conflicting output'


def test_late_read_and_config_race_do_not_overwrite(native, monkeypatch):
    ch = native
    import orchestrator.control_job_result as mod
    original = mod._observe
    def disabled(*args):
        observed = original(*args)
        ch.env.cfg.inbound_sources[ch.source.id] = replace(ch.source, enabled=False)
        return observed
    monkeypatch.setattr(mod, '_observe', disabled)
    assert ch.reader.refresh(ch.jid)['status'] == 'UNKNOWN'
    assert view(ch)['last_verified'] is None
    ch.env.cfg.inbound_sources[ch.source.id] = ch.source
    fired = []
    def late(*args):
        observed = original(*args)
        if not fired:
            fired.append(True)
            ch.clock[0] += 1
            ch.reader.refresh(ch.jid)
            return mod._unknown()
        return observed
    monkeypatch.setattr(mod, '_observe', late)
    assert ch.reader.refresh(ch.jid)['status'] == 'REPORTED_COMPLETE'
    assert len(view(ch)['history']) == 2  # initial UNKNOWN then one completed observation


def test_retained_recomputed_checksum_other_publication_never_rebound(native):
    ch = native
    ch.reader.refresh(ch.jid)
    row = ch.env.db.one('SELECT * FROM control_job_results WHERE job_id=?', (ch.jid,))
    env = json.loads(row['observation_json'])
    data = env['data']; payload = data['payload']; n = payload['native']
    n['publication']['commit'] = 'a' * 40
    from orchestrator.control_job_protocol import event_id
    n['event_id'] = event_id(n['identity'], n['publication'], n['binding'])
    env['sha256'] = sha(canonical(data))
    ch.env.db.conn().execute('UPDATE control_job_results SET observation_json=? WHERE job_id=?', (json.dumps(env), ch.jid))
    result = view(ch)
    assert result['status'] == 'UNKNOWN'
    assert result['last_verified']['status'] == 'REPORTED_COMPLETE'


def test_uncertain_publication_recovery_uses_original_native_pin(native):
    ch = native
    from orchestrator.control_delivery import GitPublisher
    from test_control_delivery import Crash, remote_tip
    jid = job(ch, dedup_key='native-crash-recovery')
    original = pin_return(ch.env.cfg, ch.project, jid)
    class CrashAfterPush(GitPublisher):
        def publish(self, commit):
            super().publish(commit)
            raise Crash()
    with pytest.raises(Crash):
        deliver(ch.env.db, ch.project, jid, publisher_factory=CrashAfterPush,
                followup_binding=pin_source(ch.env.cfg, ch.project), job_result_binding=original)
    saved = ch.env.db.intent(jid, 'send_prompt')['detail']
    tip = remote_tip(ch)
    class ReadOnlyRecovery(GitPublisher):
        def publish(self, _):
            pytest.fail('Recovery must not publish again')
    changed = dict(original, expected_owner='other-owner')
    deliver(ch.env.db, ch.project, jid, publisher_factory=ReadOnlyRecovery, job_result_binding=changed)
    recovered = ch.env.db.intent(jid, 'send_prompt')['detail']
    assert recovered['job_result_binding'] == original
    assert recovered['commit'] == saved['commit'] == tip
    assert ch.env.db.job(jid)['status'] == 'control_published'
    assert ch.env.db.job(jid)['attempts'] == 1


@pytest.mark.parametrize('change', ['', 'missing_source', 'wrong_project', 'missing_thread', 'delivery_alias'])
def test_config_native_contract_requires_existing_source_and_separate_return(native, tmp_path, change):
    ch = native
    from orchestrator.config import ConfigError, load
    source = 'absent' if change == 'missing_source' else 'owner-return'
    source_project = 'other' if change == 'wrong_project' else ch.project.id
    thread = '' if change == 'missing_thread' else 'fixture-thread'
    return_ref = 'refs/remotes/origin/' + ch.cfg.branch if change == 'delivery_alias' else ch.project.control_job_return.ref
    path = tmp_path/'native.toml'
    path.write_text(f'''
[server]
host="127.0.0.1"
port=1
public_origin="https://fixture.invalid"
allowed_hosts=["fixture.invalid"]
[auth]
allowed_logins=["fixture@example.invalid"]
[[projects]]
id="other"
path={json.dumps(str(ch.repo))}
[[projects]]
id={json.dumps(ch.project.id)}
path={json.dumps(str(ch.repo))}
mode="control"
control_state="state.json"
control_followup_source={json.dumps(source)}
control_followup_owner="fixture-owner"
[projects.control_delivery]
remote="origin"
remote_url={json.dumps(ch.cfg.remote_url)}
branch={json.dumps(ch.cfg.branch)}
control_path={json.dumps(ch.cfg.control_path)}
assignments_dir={json.dumps(ch.cfg.assignments_dir)}
enabled=true
[projects.control_job_return]
ref={json.dumps(return_ref)}
receipts_dir="docs/job-results"
[[inbound_sources]]
id="owner-return"
project_id={json.dumps(source_project)}
agent_id="control"
assignment_id="owner-context"
kind="bridge"
enabled=true
state_path="bridge.json"
expected_source="fixture:control"
thread_id={json.dumps(thread)}
''')
    if change:
        with pytest.raises(ConfigError): load(path)
    else:
        cfg = load(path)
        assert cfg.projects[ch.project.id].control_job_return == ch.project.control_job_return
        assert pin_return(cfg, cfg.projects[ch.project.id], ch.jid)


@pytest.mark.parametrize('attempted', [False, True])
def test_invalid_native_pin_blocks_or_retains_uncertain_without_throw_or_repush(native, attempted):
    ch = native
    from orchestrator.control_delivery import GitPublisher
    from test_control_delivery import Crash, remote_tip
    jid = job(ch, dedup_key='invalid-native-recovery-' + str(attempted))
    original = pin_return(ch.env.cfg, ch.project, jid)
    before = remote_tip(ch)
    saved = None
    if attempted:
        class CrashAfterPush(GitPublisher):
            def publish(self, commit):
                super().publish(commit)
                raise Crash()
        with pytest.raises(Crash):
            deliver(ch.env.db, ch.project, jid, publisher_factory=CrashAfterPush,
                    followup_binding=pin_source(ch.env.cfg, ch.project), job_result_binding=original)
        saved = ch.env.db.intent(jid, 'send_prompt')['detail']
        broken = dict(saved, job_result_binding={'schema': 'unsupported'})
        ch.env.db.set_intent(jid, 'send_prompt', 'in_flight', broken)
        before = remote_tip(ch)
    class NoPush(GitPublisher):
        def publish(self, _): pytest.fail('Invalid contract cannot push')
    deliver(ch.env.db, ch.project, jid, publisher_factory=NoPush, job_result_binding={'schema': 'unsupported'})
    assert ch.env.db.job(jid)['status'] == ('control_uncertain' if attempted else 'control_blocked')
    assert remote_tip(ch) == before
    if saved:
        detail = ch.env.db.intent(jid, 'send_prompt')['detail']
        assert detail['attempt_id'] == saved['attempt_id'] and detail['commit'] == saved['commit']


def test_unreadable_retention_returns_safe_unknown(native, monkeypatch):
    import sqlite3
    import orchestrator.control_job_result as mod
    def unavailable(*_):
        raise sqlite3.OperationalError('private-storage-diagnostic')
    monkeypatch.setattr(mod, '_record', unavailable)
    result = view(native)
    assert result['status'] == 'UNKNOWN'
    assert 'private-storage-diagnostic' not in json.dumps(result)
