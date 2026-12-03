"""Drained-owner migration tests, no config/network/agent effects."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace

import pytest

from orchestrator.control import canonical
from orchestrator.remote_bridge import Journal
from orchestrator.native_binding_migration import HandoverError, record_handover, historical_read_allowed


def binding(hash):
    return {'binding_hash': hash*64, 'project_id': 'product', 'agent_id': 'codex',
            'thread_id': 'same-thread', 'project_path': '/products/owned'}


def evidence():
    return {'observed_at': '2026-11-16T12:30:00+00:00', 'owner': 'authorized-local-owner',
            'native_identity': {'thread_id': 'same-thread', 'cwd': '/products/owned',
                'endpoint': 'unix:///tmp/native-owner/socket', 'agent_status': 'idle'}}


def request(cid='old-dispatch', project='product'):
    return dict(command_id=cid, idempotency_key=cid, project_id=project, agent_id='codex',
                thread_id='same-thread', machine_id='local', authority_id='authority',
                operation='dispatch', payload={'title': 'Old request', 'instructions': 'Scope', 'criteria': ['Criterion']})


def result():
    text = canonical({'summary': 'Retained result', 'status': 'completed'}).decode()
    return {'dispatch_id': 'old-dispatch', 'technical_status': 'succeeded', 'phase': 'validated_local_result',
            'has_more': False, 'acceptance': 'NOT_INFERRED',
            'evidence': [{'kind': 'result', 'content': text, 'sha256': hashlib.sha256(text.encode()).hexdigest()}]}


@pytest.fixture
def migration(tmp_path):
    journal = Journal(tmp_path/'journal.sqlite', 'local', 'authority')
    journal.claim(request(), 'a'*64)
    journal.finish('old-dispatch', 'RECONCILED', result())
    return SimpleNamespace(journal=journal, old=binding('a'), new=binding('b'), evidence=evidence())


def record(x): return record_handover(x.journal, x.old, x.new, x.evidence)


def read(x, hash='b'): return historical_read_allowed(x.journal, x.journal.lookup('old-dispatch'), hash*64)


def test_explicit_handover_preserves_commands_exact_and_allows_cached_read(migration):
    x=migration; before=x.journal.lookup('old-dispatch')
    assert not read(x)
    value=record(x)
    assert x.journal.lookup('old-dispatch')==before
    assert value['old_hash']=='a'*64 and value['new_hash']=='b'*64
    assert read(x) and not historical_read_allowed(x.journal, before, 'a'*64)
    assert json.loads(before['result_json'])['acceptance']=='NOT_INFERRED'


def test_identical_record_is_idempotent_and_changed_metadata_never_overwrites(migration):
    x=migration; first=record(x); assert record(x)==first
    x.evidence['owner']='different-author'
    with pytest.raises(HandoverError): record(x)
    assert read(x)


def test_handover_keeps_prior_history_across_two_explicit_changes_and_rejects_cycle(migration):
    x=migration; record(x)
    record_handover(x.journal, x.new, binding('c'), x.evidence)
    assert read(x, 'c') and read(x, 'b')
    with pytest.raises(HandoverError): record_handover(x.journal, binding('c'), x.old, x.evidence)
    assert not read(x, 'd')


@pytest.mark.parametrize('state', ['IN_FLIGHT','UNCERTAIN','DELIVERED','PUBLISHED','BLOCKED'])
def test_nonterminal_old_effect_prevents_handover_without_rewrite(migration, state):
    x=migration
    with x.journal.connection() as c: c.execute('UPDATE commands SET state=?',(state,))
    before=x.journal.lookup('old-dispatch')
    with pytest.raises(HandoverError): record(x)
    assert x.journal.lookup('old-dispatch')==before and not read(x)


@pytest.mark.parametrize('change', ['running','has-more','unknown-binding','other-authority','other-thread'])
def test_uncorrelated_history_blocks_handover(migration, change):
    x=migration
    row=x.journal.lookup('old-dispatch'); body=json.loads(row['result_json']); req=json.loads(row['request_json'])
    if change=='running': body['technical_status']='running'
    elif change=='has-more': body['has_more']=True
    elif change=='unknown-binding':
        with x.journal.connection() as c: c.execute("UPDATE commands SET binding_hash=?",('d'*64,))
    elif change=='other-authority': req['authority_id']='foreign'
    else: req['thread_id']='foreign'
    with x.journal.connection() as c:
        c.execute('UPDATE commands SET result_json=?,request_json=?',(canonical(body).decode(),canonical(req).decode()))
    with pytest.raises(HandoverError): record(x)
    assert not read(x)


@pytest.mark.parametrize('field,value', [('project_id','different'),('agent_id','different'),
    ('thread_id','different'),('project_path','/different')])
def test_handover_never_reassigns_product_agent_or_thread(migration, field, value):
    x=migration; x.new[field]=value
    with pytest.raises(HandoverError): record(x)


@pytest.mark.parametrize('field,value', [('thread_id','different'),('cwd','/different'),
    ('agent_status','working'),('endpoint','wss://remote.example')])
def test_native_identity_evidence_must_match_idle_existing_destination(migration, field, value):
    x=migration; x.evidence['native_identity'][field]=value
    with pytest.raises(HandoverError): record(x)


def test_missing_or_naive_observation_time_is_not_invented(migration):
    x=migration; x.evidence['observed_at']='2026-11-16T12:30:00'
    with pytest.raises(HandoverError): record(x)


def test_other_project_active_work_is_preserved_not_stopped_by_this_handover(migration):
    x=migration
    x.journal.claim(request('other-dispatch','other-product'),'d'*64)
    before=x.journal.lookup('other-dispatch')
    record(x)
    assert read(x) and x.journal.lookup('other-dispatch')==before


def test_empty_owner_can_prepare_mapping_without_inventing_jobs(tmp_path):
    journal=Journal(tmp_path/'journal.sqlite','local','authority')
    record_handover(journal,binding('a'),binding('b'),evidence())
    with journal.connection() as c: assert c.execute('SELECT COUNT(*) FROM commands').fetchone()[0]==0
    assert not historical_read_allowed(journal,{'command_id':'missing'},'b'*64)


def test_missing_mapping_read_is_nonmutating_and_fail_closed(migration):
    x=migration; assert not read(x)
    with x.journal.connection() as c:
        assert c.execute("SELECT name FROM sqlite_master WHERE name='native_binding_handovers'").fetchone() is None


@pytest.mark.parametrize('change',['state','request_json','binding_hash','result_json','missing-command'])
def test_forged_retained_snapshot_cannot_use_compatibility(migration,change):
    x=migration; record(x); retained=x.journal.lookup('old-dispatch')
    if change=='missing-command': retained['command_id']='missing'
    else: retained[change]='changed'
    assert not historical_read_allowed(x.journal,retained,'b'*64)


def test_replaced_journal_identity_never_adopts_mapping(migration):
    x=migration; record(x)
    with x.journal.connection() as c: c.execute("UPDATE owner SET value='other-journal' WHERE key='journal_id'")
    assert not read(x)
    with pytest.raises(HandoverError): record(x)


def add_correction(x,state='DELIVERED',correlated=True):
    original=b'original receipt bytes'; sha=hashlib.sha256(original).hexdigest()
    with x.journal.connection() as c:
        c.execute('INSERT INTO result_corrections VALUES (?,?,?,?,?,?,?,?)',
                  ('correction-1','old-dispatch',sha,'a'*64,'f'*64,state,original,'{}'))
    body=result()
    if correlated:
        body['result_correction_request']={'correction_id':'correction-1','source_sha256':sha,'correction_state':state}
    x.journal.finish('old-dispatch','RECONCILED',body)


def test_delivered_correction_is_resolved_by_exact_terminal_proof_not_its_old_label(migration):
    x=migration;add_correction(x)
    before=x.journal.correction('correction-1');record(x)
    assert read(x) and x.journal.correction('correction-1')==before


@pytest.mark.parametrize('state,correlated',[('IN_FLIGHT',True),('UNCERTAIN',True),('DELIVERED',False)])
def test_pending_or_uncorrelated_correction_blocks_migration(migration,state,correlated):
    x=migration;add_correction(x,state,correlated)
    with pytest.raises(HandoverError): record(x)


def test_correction_evidence_digest_must_verify(migration):
    x=migration;add_correction(x)
    body=json.loads(x.journal.lookup('old-dispatch')['result_json']);body['evidence'][0]['sha256']='0'*64
    x.journal.finish('old-dispatch','RECONCILED',body)
    with pytest.raises(HandoverError): record(x)


@pytest.mark.parametrize('state',['IN_FLIGHT','UNCERTAIN'])
def test_uncertain_clarification_prevents_handover(migration,state):
    x=migration
    with x.journal.connection() as c:
        c.execute('INSERT INTO clarification_answers VALUES (?,?,?,?,?,?,?,?)',
                  ('answer-1','old-dispatch','question-1','0'*64,'f'*64,'a'*64,state,'{}'))
    with pytest.raises(HandoverError): record(x)


def test_handover_record_digest_is_checked_before_compatibility(migration):
    x=migration;record(x)
    with x.journal.connection() as c: c.execute("UPDATE native_binding_handovers SET new_hash=?",('d'*64,))
    assert not read(x,'d') and not read(x)
