"""Local Git/SQLite, anonymous owner receipts; no Trading, network or agents."""
import hashlib
import json
from dataclasses import replace

import pytest

from orchestrator.agent_inbox import Source
from orchestrator.control import canonical
from orchestrator.control_delivery import deliver
from orchestrator.control_followup import ControlFollowup, pin_source, read_followup
from test_orchestrator import env  # noqa: F401
from test_control_delivery import channel, job, git, CONTROL  # noqa: F401


def sha(body):
    return hashlib.sha256(body).hexdigest()


@pytest.fixture
def follow(channel):
    ch = channel
    ch.project = replace(ch.project, control_followup_source='owner-return', control_followup_owner='fixture-owner')
    ch.env.cfg.projects[ch.project.id] = ch.project
    source = Source('owner-return', ch.project.id, 'control', 'owner-context', 'bridge', True,
                    state_path='bridge.json', expected_source='fixture:control', thread_id='fixture-thread')
    ch.env.cfg.inbound_sources[source.id] = source
    ch.jid = job(ch)
    deliver(ch.env.db, ch.project, ch.jid, followup_binding=pin_source(ch.env.cfg, ch.project))
    ch.detail = ch.env.db.intent(ch.jid, 'send_prompt')['detail']
    ch.control = git(ch.repo, 'show', ch.detail['commit'] + ':' + CONTROL)
    ch.clock = [1000.0]
    ch.reader = ControlFollowup(ch.env.db, ch.env.cfg, clock=lambda: ch.clock[0])
    return ch


def retained(ch, status='FINISHED', *, receipt=b'Opaque owner report. Not a criteria validator.\n', owner='fixture-owner', source='fixture:control'):
    path = ch.project.control_state
    key = sha(ch.control)
    (path.parent / (key + '.snapshot')).write_bytes(ch.control)
    digest = sha(receipt)
    (path.parent / (digest + '.snapshot')).write_bytes(receipt)
    record = {'commit': 'a' * 40, 'blob': 'b' * 40, 'sha256': key, 'observed_at': '2026-11-14T08:00:00Z',
              'acceptance': None, 'completion': None}
    if status != 'OBSERVED':
        record['acceptance'] = {'id': 'c' * 32, 'executor_id': owner, 'accepted_at': '2026-11-14T08:01:00Z',
                                'control_commit': 'd' * 40, 'accepted_remote_commit': 'e' * 40}
    if status == 'FINISHED':
        record['completion'] = {'finished_at': '2026-11-14T08:02:00Z', 'declaration': 'whole-assignment-completed',
                                'receipt': {'sha256': digest, 'source': {'kind': 'local-retained', 'path': '/never-follow/report'}}}
    data = {'schema': 1, 'source': source, 'controls': {key: record}}
    save(ch, data)
    return data, key, digest


def save(ch, data):
    ch.project.control_state.write_bytes(canonical({'data': data, 'sha256': sha(canonical(data))}))


def read(ch):
    return read_followup(ch.env.db, ch.env.cfg, ch.jid)


def job_state(ch):
    return [dict(r) for r in ch.env.db.rows('SELECT * FROM jobs')], [dict(r) for r in ch.env.db.rows('SELECT * FROM intents')], ch.env.db.reservations()


def test_chain_exact_job_and_opaque_receipt_without_authority(follow):
    ch = follow
    before = job_state(ch)
    for state in ('OBSERVED', 'ACCEPTED_PENDING', 'FINISHED'):
        retained(ch, state)
        result = ch.reader.refresh(ch.jid)
        assert result['status'] == state and not result['stale']
        assert result['publication']['control_sha256'] == ch.detail['control_sha256']
        assert result['closure']['semantic_success'] == 'UNVERIFIED'
        assert result['closure']['acceptance'] == 'NOT_REVIEWED'
        ch.clock[0] += 60
    assert result['receipt']['text'].startswith('Opaque owner')
    assert result['receipt']['integrity'] and result['receipt']['exportable']
    assert result['closure']['declared_complete']
    assert len(result['history']) == 3
    assert job_state(ch) == before
    assert ch.env.db.job(ch.jid)['result_json'] is None
    assert ch.env.db.job(ch.jid)['status'] == 'control_published'
    assert not ch.env.herdr.prompts


def test_get_only_reads_retention_and_config(follow, monkeypatch):
    ch = follow
    retained(ch); ch.reader.refresh(ch.jid)
    before = list(ch.env.db.conn().iterdump())
    import orchestrator.control_followup as mod
    monkeypatch.setattr(mod, 'read_state', lambda *_: pytest.fail('GET read source'))
    monkeypatch.setattr(mod, '_read', lambda *_: pytest.fail('GET read file'))
    assert read(ch)['status'] == 'FINISHED'
    assert list(ch.env.db.conn().iterdump()) == before


def test_tick_dedup_restart_and_interval(follow):
    ch = follow; retained(ch)
    assert ch.reader.refresh_due() == 1
    assert ch.reader.refresh_due() == 0
    assert len(read(ch)['history']) == 1
    ch.clock[0] += 60
    again = ControlFollowup(ch.env.db, ch.env.cfg, clock=lambda: ch.clock[0])
    assert again.refresh_due() == 1
    assert len(read(ch)['history']) == 1
    assert read(ch)['last_verified']['observed_at'] == ch.clock[0]


@pytest.mark.parametrize('change', ['disabled', 'missing', 'rebound', 'project', 'owner_config', 'channel'])
def test_configuration_change_is_unknown_and_retains_dated_evidence(follow, change):
    ch = follow; retained(ch); ch.reader.refresh(ch.jid)
    source = ch.env.cfg.inbound_sources['owner-return']
    if change == 'disabled': ch.env.cfg.inbound_sources[source.id] = replace(source, enabled=False)
    if change == 'missing': del ch.env.cfg.inbound_sources[source.id]
    if change == 'rebound': ch.env.cfg.inbound_sources[source.id] = replace(source, thread_id='other-thread')
    if change == 'project': ch.env.cfg.inbound_sources[source.id] = replace(source, project_id='demo')
    if change == 'owner_config': ch.env.cfg.projects[ch.project.id] = replace(ch.project, control_followup_owner='different-owner')
    if change == 'channel': ch.env.cfg.projects[ch.project.id] = replace(ch.project, control_delivery=replace(ch.cfg, branch='other'))
    observed = read(ch)
    assert observed['status'] == 'UNKNOWN' and observed['receipt'] is None
    assert observed['last_verified']['status'] == 'FINISHED'
    assert observed['last_verified']['observed_at'] == 1000
    ch.reader.refresh(ch.jid)
    assert read(ch)['status'] == 'UNKNOWN' and read(ch)['last_verified']['status'] == 'FINISHED'


@pytest.mark.parametrize('change', ['owner', 'source', 'receipt_corrupt', 'receipt_missing', 'snapshot_missing', 'acceptance', 'date', 'regression', 'receipt_replaced'])
def test_invalid_current_observation_preserves_last_valid(follow, change):
    ch = follow; data, key, digest = retained(ch); ch.reader.refresh(ch.jid)
    rec = data['controls'][key]
    if change == 'owner': rec['acceptance']['executor_id'] = 'other-owner'
    if change == 'source': data['source'] = 'other-origin'
    if change == 'receipt_corrupt': (ch.project.control_state.parent / (digest + '.snapshot')).write_bytes(b'corrupt')
    if change == 'receipt_missing': (ch.project.control_state.parent / (digest + '.snapshot')).unlink()
    if change == 'snapshot_missing': (ch.project.control_state.parent / (key + '.snapshot')).unlink()
    if change == 'acceptance': rec['acceptance']['id'] = 'f' * 32
    if change == 'date': rec['acceptance']['accepted_at'] = 'password=synthetic-secret'
    if change == 'regression': rec['completion'] = None
    if change == 'receipt_replaced':
        body = b'Changed report'; other = sha(body)
        (ch.project.control_state.parent / (other + '.snapshot')).write_bytes(body)
        rec['completion']['receipt']['sha256'] = other
    save(ch, data)
    ch.clock[0] += 60
    result = ch.reader.refresh(ch.jid)
    assert result['status'] == 'UNKNOWN'
    assert result['last_verified']['receipt']['sha256'] == digest
    assert result['last_verified']['observed_at'] == 1000
    assert 'synthetic-secret' not in json.dumps(result)


@pytest.mark.parametrize('body', [b'password=synthetic-secret', b'\xff\xfe\x00', b'X' * 64001])
def test_opaque_unsafe_receipt_retains_integrity_without_exposure(follow, body):
    ch = follow; retained(ch, receipt=body)
    result = ch.reader.refresh(ch.jid)
    assert result['status'] == 'FINISHED'
    assert result['receipt']['sha256'] == sha(body)
    assert result['receipt']['integrity'] and not result['receipt']['exportable']
    assert result['receipt']['text'] is None
    assert 'synthetic-secret' not in json.dumps(result)


def test_different_control_and_latest_finished_never_attached(follow):
    ch = follow; data, key, _ = retained(ch)
    other = b'Other CONTROL for unrelated ACTION'; k = sha(other)
    (ch.project.control_state.parent / (k + '.snapshot')).write_bytes(other)
    record = data['controls'].pop(key); record['sha256'] = k
    data['controls'][k] = record; save(ch, data)
    result = ch.reader.refresh(ch.jid)
    assert result['status'] == 'UNKNOWN' and result['last_verified'] is None


def test_same_control_different_owner_commits_is_not_fabricated_execution(follow):
    ch = follow; retained(ch)
    result = ch.reader.refresh(ch.jid)
    assert result['status'] == 'FINISHED'  # exact bytes, not commit-equality fiction
    assert result['closure']['semantic_success'] == 'UNVERIFIED'
    assert result['closure']['acceptance'] == 'NOT_REVIEWED'
    assert ch.env.db.job(ch.jid)['status'] == 'control_published'


def test_unpinned_historical_job_cannot_acquire_current_source(follow):
    ch = follow; retained(ch)
    detail = dict(ch.detail); detail.pop('followup_binding')
    ch.env.db.set_intent(ch.jid, 'send_prompt', 'done', detail)
    result = ch.reader.refresh(ch.jid)
    assert result['status'] == 'UNKNOWN' and result['reason_code'] == 'UNPINNED_SOURCE'
    assert result['last_verified'] is None


def test_changed_job_content_not_correlated(follow):
    ch = follow; retained(ch); ch.reader.refresh(ch.jid)
    ch.env.db.update_job(ch.jid, instructions='Different ACTION not the published assignment')
    result = ch.reader.refresh(ch.jid)
    assert result['status'] == 'UNKNOWN' and result['last_verified']['status'] == 'FINISHED'
    assert result['reason_code'] == 'ASSIGNMENT_CHANGED'


def test_configuration_change_during_read_cannot_commit_valid(follow, monkeypatch):
    ch = follow; retained(ch)
    import orchestrator.control_followup as mod
    original = mod.read_state
    def race(path):
        observed = original(path)
        s = ch.env.cfg.inbound_sources['owner-return']
        ch.env.cfg.inbound_sources[s.id] = replace(s, enabled=False)
        return observed
    monkeypatch.setattr(mod, 'read_state', race)
    result = ch.reader.refresh(ch.jid)
    assert result['status'] == 'UNKNOWN' and result['last_verified'] is None


def test_late_read_cannot_overwrite_newer_record(follow, monkeypatch):
    ch = follow; retained(ch, 'OBSERVED')
    import orchestrator.control_followup as mod
    original = mod._observe
    fired = []
    def race(*args):
        observed = original(*args)
        if not fired:
            fired.append(True)
            retained(ch, 'FINISHED')
            ch.clock[0] += 1
            ch.reader.refresh(ch.jid)
        return observed
    monkeypatch.setattr(mod, '_observe', race)
    result = ch.reader.refresh(ch.jid)
    assert result['status'] == 'FINISHED' and len(result['history']) == 1


def test_source_not_configured_does_not_block_publication(channel):
    ch = channel; jid = job(ch)
    assert pin_source(ch.env.cfg, ch.project) is None
    deliver(ch.env.db, ch.project, jid, followup_binding=pin_source(ch.env.cfg, ch.project))
    assert ch.env.db.job(jid)['status'] == 'control_published'
    assert read_followup(ch.env.db, ch.env.cfg, jid)['status'] == 'UNKNOWN'


def test_no_get_storage_creation_before_runtime_init(channel):
    ch = channel; jid = job(ch)
    before = list(ch.env.db.conn().iterdump())
    read_followup(ch.env.db, ch.env.cfg, jid)
    assert list(ch.env.db.conn().iterdump()) == before


def test_transient_initial_publication_damage_recovers_without_rebinding(follow):
    ch = follow; retained(ch)
    good = ch.env.db.intent(ch.jid, 'send_prompt')['detail']
    broken = dict(good, publication='unverified')
    ch.env.db.set_intent(ch.jid, 'send_prompt', 'done', broken)
    first = ch.reader.refresh(ch.jid)
    assert first['status'] == 'UNKNOWN' and first['last_verified'] is None
    ch.env.db.set_intent(ch.jid, 'send_prompt', 'done', good)
    second = ch.reader.refresh(ch.jid)
    assert second['status'] == 'FINISHED'
    assert second['closure']['semantic_success'] == 'UNVERIFIED'


@pytest.mark.parametrize('field', ['receipt', 'closure', 'job'])
def test_retained_payload_corruption_is_never_presented_as_verified(follow, field):
    ch = follow; retained(ch); ch.reader.refresh(ch.jid)
    row = ch.env.db.one('SELECT * FROM control_followup WHERE job_id=?', (ch.jid,))
    raw = json.loads(row['observation_json'])
    if field == 'receipt': raw['data']['payload']['receipt']['text'] = 'Foreign content'
    if field == 'closure': raw['data']['payload']['closure']['semantic_success'] = 'VERIFIED'
    if field == 'job': raw['data']['job_id'] = 'other-job'
    ch.env.db.conn().execute('UPDATE control_followup SET observation_json=? WHERE job_id=?', (json.dumps(raw), ch.jid))
    result = read(ch)
    assert result['status'] == 'UNKNOWN' and result['receipt'] is None
    assert result['closure']['semantic_success'] == 'UNVERIFIED'
    assert result['last_verified']['status'] == 'FINISHED'


def test_corrupt_source_retention_is_isolated_and_keeps_last_good(follow):
    ch = follow; retained(ch); ch.reader.refresh(ch.jid)
    ch.env.db.conn().execute('UPDATE control_followup SET source_json=? WHERE job_id=?', ('{', ch.jid))
    result = ch.reader.refresh(ch.jid)
    assert result['status'] == 'UNKNOWN' and result['last_verified']['status'] == 'FINISHED'
    assert ch.env.db.one('SELECT next_check_at FROM control_followup WHERE job_id=?', (ch.jid,))[0] > ch.clock[0]


def test_invalid_source_pin_text_never_leaks_in_unknown(follow):
    ch = follow; retained(ch)
    detail = json.loads(json.dumps(ch.detail))
    detail['followup_binding']['expected_source'] = 'token=synthetic-private-value'
    ch.env.db.set_intent(ch.jid, 'send_prompt', 'done', detail)
    assert 'synthetic-private-value' not in json.dumps(read(ch))
    assert 'synthetic-private-value' not in json.dumps(ch.reader.refresh(ch.jid))


def test_engine_records_pin_before_publication_integration(follow):
    ch = follow
    jid = job(ch, dedup_key='second-engine-publication')
    assert ch.env.db.reserve_next() == jid
    result = ch.env.engine.run(jid, 'new')
    assert result[0] == 'done'
    detail = ch.env.db.intent(jid, 'send_prompt')['detail']
    assert detail['followup_binding'] == pin_source(ch.env.cfg, ch.project)
    assert ch.env.db.job(jid)['status'] == 'control_published'
    assert not ch.env.herdr.prompts


@pytest.mark.parametrize('field', ['control_followup_owner', 'control_followup_source'])
def test_secret_shaped_config_identity_cannot_be_pinned(follow, field):
    ch = follow
    changed = replace(ch.project, **{field: 'ghp_' + 'X' * 24})
    if field == 'control_followup_source':
        source = ch.env.cfg.inbound_sources['owner-return']
        ch.env.cfg.inbound_sources['ghp_' + 'X' * 24] = replace(source, id='ghp_' + 'X' * 24)
    assert pin_source(ch.env.cfg, changed) is None
