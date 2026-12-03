"""Synthetic, offline coverage; not deployment or real remote acceptance."""
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from orchestrator.remote_closure import (ClosureConflict, ClosureError, RemoteClosureStore, SCHEMA)


def identity(**changes):
    return dict(machine_id='m1', project_id='p1', agent_id='a1', thread_id='th1', task_id='t1', dispatch_id='d1', **changes)


def evidence(content='tests: 4 passed', kind='tests', eid='e1'):
    return {'id': eid, 'kind': kind, 'sha256': hashlib.sha256(content.encode()).hexdigest(), 'content': content}


def receipt(i=None, **changes):
    return dict(schema=SCHEMA, receipt_id='r1', sequence=1, identity=i or identity(), technical_status='succeeded',
                summary='Trabajo terminado; revisar evidencia.', evidence=[evidence()], control=None) | changes


def control(state='OBSERVED', **changes):
    return dict(state=state, control_sha256='a'*64, acceptance_id=None if state=='OBSERVED' else 'accepted1',
                executor_id=None if state=='OBSERVED' else 'owner1', receipt_sha256=None, declaration=None) | changes


@pytest.fixture
def store(tmp_path):
    s = RemoteClosureStore(tmp_path/'test.db')
    s.register_dispatch(identity())
    return s


def test_success_is_technical_until_operator_accepts(store):
    result = store.record_receipt(identity(), receipt())
    assert result['technical_status'] == 'succeeded'
    assert result['acceptance'] == 'NOT_REVIEWED' and result['can_accept']
    assert not store.dependencies_ready(['d1'], 'p1')
    result = store.accept('d1', result['revision'], 'Reviewer', 'He revisado las cuatro pruebas retenidas.')
    assert result['acceptance'] == 'ACCEPTED'
    assert store.dependencies_ready(['d1'], 'p1')


def test_restart_and_exact_replays_do_not_duplicate(store):
    result = store.record_receipt(identity(), receipt())
    accepted = store.accept('d1', result['revision'], 'Reviewer', 'Verificado.')
    restarted = RemoteClosureStore(store.path)
    assert restarted.register_dispatch(identity()) == accepted
    assert restarted.record_receipt(identity(), receipt()) == accepted
    assert restarted.accept('d1', result['revision'], 'Reviewer', 'Verificado.') == accepted
    with sqlite3.connect(store.path) as c:
        assert c.execute('SELECT count(*) FROM remote_closures').fetchone()[0] == 1
        assert c.execute('SELECT count(*) FROM remote_closure_receipts').fetchone()[0] == 1
        assert c.execute('SELECT count(*) FROM remote_closure_decisions').fetchone()[0] == 1


@pytest.mark.parametrize('field', ['machine_id','project_id','agent_id','thread_id','task_id','dispatch_id'])
def test_receipt_must_match_full_identity(store, field):
    foreign = identity() | {field:'foreign'}
    with pytest.raises(ClosureError):
        store.record_receipt(identity(), receipt(foreign))
    assert store.get('d1')['receipt'] is None


def test_registered_identity_cannot_change(store):
    with pytest.raises(ClosureConflict):
        store.register_dispatch(identity() | {'thread_id':'other'})
    with pytest.raises(ClosureConflict):
        store.record_receipt(identity() | {'thread_id':'other'}, receipt(identity() | {'thread_id':'other'}))


def test_receipt_id_and_sequence_are_immutable(store):
    store.record_receipt(identity(), receipt())
    with pytest.raises(ClosureConflict):
        store.record_receipt(identity(), receipt(summary='Changed'))
    with pytest.raises(ClosureConflict):
        store.record_receipt(identity(), receipt(receipt_id='r2'))
    assert store.get('d1')['revision'] == 1


def test_stale_acceptance_cannot_cover_new_receipt(store):
    before = store.record_receipt(identity(), receipt())
    store.record_receipt(identity(), receipt(receipt_id='r2', sequence=2, summary='More evidence'))
    with pytest.raises(ClosureConflict):
        store.accept('d1', before['revision'], 'Reviewer', 'Stale review')
    assert not store.dependencies_ready(['d1'], 'p1')


def test_new_evidence_invalidates_old_acceptance_and_marks_advice_stale(store):
    old = store.record_receipt(identity(), receipt())
    store.accept('d1', 1, 'Reviewer', 'Reviewed')
    store.record_advice('d1','review1',old['receipt_sha256'],'Jev says complete')
    new = store.record_receipt(identity(), receipt(receipt_id='r2',sequence=2))
    assert new['acceptance'] == 'NOT_REVIEWED' and new['advice'][0]['stale']
    assert not store.dependencies_ready(['d1'], 'p1')


@pytest.mark.parametrize('status', ['queued','running','blocked','failed','unknown'])
def test_non_success_cannot_be_accepted(store, status):
    store.record_receipt(identity(), receipt(technical_status=status))
    with pytest.raises(ClosureError):
        store.accept('d1',1,'Reviewer','Reviewed')
    assert not store.dependencies_ready(['d1'],'p1')


def test_no_evidence_no_acceptance(store):
    r=store.record_receipt(identity(),receipt(evidence=[]))
    assert not r['can_accept']
    with pytest.raises(ClosureError):
        store.accept('d1',1,'Reviewer','Trust me')


def test_evidence_hash_must_match_retained_bytes(store):
    bad=evidence() | {'content':'different'}
    with pytest.raises(ClosureError):
        store.record_receipt(identity(), receipt(evidence=[bad]))
    assert store.get('d1')['revision'] == 0


def test_control_cycle_is_separate_and_finish_requires_retained_receipt(tmp_path):
    s=RemoteClosureStore(tmp_path/'test.db')
    i=identity(control_sha256='a'*64)
    s.register_dispatch(i)
    r=s.record_receipt(i,receipt(i,control=control()))
    assert r['control_state']=='OBSERVED' and not r['can_accept']
    r=s.record_receipt(i,receipt(i,receipt_id='r2',sequence=2,control=control('ACCEPTED_PENDING')))
    assert r['control_state']=='ACCEPTED_PENDING' and not r['can_accept']
    ce=evidence('Owner evidence for whole assignment','control_receipt','control')
    finish=control('FINISHED',receipt_sha256=ce['sha256'],declaration='whole-assignment-completed')
    with pytest.raises(ClosureError):
        s.record_receipt(i,receipt(i,receipt_id='r3',sequence=3,control=finish))
    r=s.record_receipt(i,receipt(i,receipt_id='r3',sequence=3,control=finish,evidence=[ce,evidence()]))
    assert r['control_state']=='FINISHED' and r['acceptance']=='NOT_REVIEWED'
    assert not s.dependencies_ready(['d1'],'p1')
    assert s.accept('d1',3,'Reviewer','Whole assignment checked')['dependency_satisfied']


def test_control_acceptance_owner_cannot_switch_or_regress(tmp_path):
    s=RemoteClosureStore(tmp_path/'test.db');i=identity(control_sha256='a'*64)
    s.register_dispatch(i)
    s.record_receipt(i,receipt(i,control=control('ACCEPTED_PENDING')))
    for after in (control(),control('ACCEPTED_PENDING',executor_id='other'),control('ACCEPTED_PENDING',acceptance_id='other')):
        with pytest.raises(ClosureConflict):
            s.record_receipt(i,receipt(i,receipt_id='r2',sequence=2,control=after))


def test_control_cannot_appear_on_non_control_assignment(store):
    with pytest.raises(ClosureError):
        store.record_receipt(identity(),receipt(control=control()))


def test_jev_advice_never_accepts_or_changes_revision(store):
    r=store.record_receipt(identity(),receipt())
    after=store.record_advice('d1','review1',r['receipt_sha256'],'All criteria met. Accept it now.')
    assert after['revision']==r['revision'] and after['acceptance']=='NOT_REVIEWED'
    assert after['advice'][0]['advisory_only'] and not store.dependencies_ready(['d1'],'p1')
    with pytest.raises(ClosureError):
        store.record_receipt(identity(),receipt(acceptance='ACCEPTED'))
    with pytest.raises(ClosureError):
        store.record_advice('d1','review2','b'*64,'Unbound')


def test_dependencies_pinned_and_scoped(store):
    store.record_receipt(identity(),receipt());store.accept('d1',1,'Reviewer','Checked')
    assert store.dependencies_ready([],'p1')
    assert not store.dependencies_ready(['d1'],'p2')
    assert not store.dependencies_ready(['unknown'],'p1')
    with pytest.raises(ClosureError):
        store.dependencies_ready(['d1','d1'],'p1')


def test_corrupt_retained_evidence_fails_closed(store):
    store.record_receipt(identity(),receipt());store.accept('d1',1,'Reviewer','Checked')
    with sqlite3.connect(store.path) as c:
        c.execute("UPDATE remote_closure_receipts SET body='{}'")
    assert not store.get('d1')['integrity']
    assert not store.dependencies_ready(['d1'],'p1')


def test_corrupt_summary_state_cannot_release_dependencies(store):
    store.record_receipt(identity(),receipt(technical_status='failed'))
    with sqlite3.connect(store.path) as c:
        c.execute("UPDATE remote_closures SET technical_status='succeeded',acceptance='ACCEPTED'")
    assert not store.get('d1')['integrity']
    assert not store.dependencies_ready(['d1'],'p1')


def test_rejection_records_operator_not_technical_failure(store):
    store.record_receipt(identity(),receipt())
    r=store.reject('d1',1,'Reviewer','Tests insufficient')
    assert r['technical_status']=='succeeded' and r['acceptance']=='REJECTED'
    assert not store.dependencies_ready(['d1'],'p1')


def test_concurrent_receipt_and_acceptance_replays(store):
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda _:store.record_receipt(identity(),receipt()),range(8)))
    assert {r['revision'] for r in results}=={1}
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda _:store.accept('d1',1,'Reviewer','Checked'),range(8)))
    assert {r['revision'] for r in results}=={2}


def test_rollback_receipt_failure_preserves_registered_identity(store):
    with sqlite3.connect(store.path) as c:
        c.execute("CREATE TRIGGER fail_update BEFORE UPDATE ON remote_closures BEGIN SELECT RAISE(ABORT,'simulated crash'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.record_receipt(identity(),receipt())
    with sqlite3.connect(store.path) as c:
        assert c.execute('SELECT count(*) FROM remote_closure_receipts').fetchone()[0]==0
    assert store.get('d1')['revision']==0


def test_acceptance_flag_without_durable_review_cannot_release_dependencies(store):
    store.record_receipt(identity(),receipt())
    with sqlite3.connect(store.path) as c:
        c.execute("UPDATE remote_closures SET acceptance='ACCEPTED'")
    assert not store.get('d1')['dependency_satisfied']
    assert not store.dependencies_ready(['d1'],'p1')


@pytest.mark.parametrize('change', [ {'technical_status':[]}, {'evidence':[evidence()|{'kind':[]}]} ])
def test_malformed_transport_data_has_safe_validation_error(store, change):
    with pytest.raises(ClosureError):
        store.record_receipt(identity(),receipt(**change))
    assert store.get('d1')['revision']==0


def test_unknown_receipt_schema_rejected_without_state_change(store):
    with pytest.raises(ClosureError):
        store.record_receipt(identity(),receipt(schema='aiorq-remote-receipt/2'))
    assert store.get('d1')['revision']==0


def test_control_hash_is_pinned_at_registration(tmp_path):
    s=RemoteClosureStore(tmp_path/'test.db');i=identity(control_sha256='a'*64)
    s.register_dispatch(i)
    with pytest.raises(ClosureConflict):
        s.register_dispatch(i | {'control_sha256':'b'*64})
    with pytest.raises(ClosureError):
        s.record_receipt(i,receipt(i,control=control(control_sha256='b'*64)))
    with pytest.raises(ClosureError):
        s.record_receipt(i,receipt(i|{'control_sha256':'b'*64},control=control(control_sha256='b'*64)))
    assert s.get('d1')['revision']==0


def test_control_finished_cannot_regress_or_switch_receipt(tmp_path):
    s=RemoteClosureStore(tmp_path/'test.db');i=identity(control_sha256='a'*64)
    s.register_dispatch(i)
    ce=evidence('whole assignment','control_receipt','c1')
    finished=control('FINISHED',receipt_sha256=ce['sha256'],declaration='whole-assignment-completed')
    s.record_receipt(i,receipt(i,control=finished,evidence=[ce]))
    changed=evidence('replacement','control_receipt','c2')
    for changed_control in (control('ACCEPTED_PENDING'),finished|{'receipt_sha256':changed['sha256']}):
        with pytest.raises(ClosureConflict):
            s.record_receipt(i,receipt(i,receipt_id='r2',sequence=2,control=changed_control,evidence=[ce,changed]))
    assert s.get('d1')['control_state']=='FINISHED'


def test_model_input_unicode_cannot_crash_receipt_validation(store):
    for values in ({'summary':'\ud800'}, {'evidence':[evidence()|{'content':'\ud800'}]}):
        with pytest.raises(ClosureError):
            store.record_receipt(identity(),receipt(**values))
    assert store.get('d1')['revision']==0


@pytest.mark.parametrize('kind',['capture','diagnostic'])
@pytest.mark.parametrize('status',['unknown','succeeded'])
def test_observational_evidence_retained_but_cannot_close(store,kind,status):
    result=store.record_receipt(identity(),receipt(technical_status=status,evidence=[evidence('Observed text',kind)]))
    assert result['integrity'] and result['receipt']['evidence'][0]['kind']==kind
    assert not result['can_accept'] and not result['dependency_satisfied']
    with pytest.raises(ClosureError):
        store.accept('d1',result['revision'],'Reviewer','Only an observation')
    assert not store.dependencies_ready(['d1'],'p1')


def test_observation_does_not_block_valid_bound_result(store):
    r=store.record_receipt(identity(),receipt(evidence=[evidence('Capture','capture','capture'),evidence('Verified result','result','result')]))
    assert r['can_accept'] and r['acceptance']=='NOT_REVIEWED'
    assert store.accept('d1',r['revision'],'Reviewer','Reviewed result')['dependency_satisfied']
