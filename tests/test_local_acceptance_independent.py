"""Independent adversarial checks of acceptance and its assembled backup integration."""
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from orchestrator import local_acceptance as acceptance
from orchestrator.db import DB, SCHEMA_VERSION
from test_orchestrator import env
from test_local_acceptance import new, success, decide
from test_scheduling import rev


@pytest.mark.parametrize('mutation', ['missing_revision', 'null_target', 'boolean_id', 'false_ok', 'missing_hash', 'empty_criteria'])
def test_corrupt_or_unbound_evidence_cannot_gain_acceptance(env, mutation):
    jid = new(env.db); success(env.db, jid)
    if mutation == 'missing_revision':
        env.db.update_job(jid, task_revision=999)
    elif mutation == 'null_target': env.db.update_job(jid, target_json='null')
    elif mutation == 'empty_criteria': env.db.update_job(jid, criteria_json='[]')
    else:
        receipt=json.loads(env.db.job(jid)['result_json'])
        if mutation == 'boolean_id':receipt['data']['criteria'][0]['id']=True
        elif mutation == 'false_ok':receipt['ok']=1
        else:receipt.pop('sha256')
        env.db.update_job(jid,result_json=json.dumps(receipt))
    assert not acceptance.view(env.db,jid)['can_accept']
    assert not env.db.dependency_succeeded(env.db.job(jid))
    with pytest.raises(acceptance.AcceptanceError):decide(env.db,jid)
    assert not acceptance.view(env.db,jid)['history']


@pytest.mark.parametrize('new_state', ['queued', 'pending_acceptance', 'rejected'])
def test_newer_occurrence_between_reserve_and_claim_defers_same_child(env,new_state):
    parent=new(env.db);success(env.db,parent);decide(env.db,parent)
    tid=env.db.job(parent)['task_id']
    child=new(env.db,required=False,deps=[tid],key='child')
    assert env.db.reserve_next()==child
    env.herdr.agents['orq-a1-demo']={'name':'orq-a1-demo','agent_status':'idle','pane_id':'p','terminal_id':'t'}
    later=new(env.db,task_id=tid,key='newer-parent')
    if new_state!='queued':success(env.db,later)
    if new_state=='rejected':decide(env.db,later,choice='rejected',key='newer-parent-reject')
    assert env.engine.n_send({'job_id':child})['route']=='defer_dependencies'
    assert env.db.job(child)['status']=='queued'
    assert env.db.intent(child,'send_prompt')['state']=='planned'
    assert env.db.job(child)['attempts']==0 and not env.herdr.prompts
    assert not env.db.reservations()
    assert len(env.db.jobs())==3 and acceptance.view(env.db,parent)['state']=='accepted'


def test_last_acceptance_does_not_transitively_accept_its_unreviewed_dependency(env):
    grandparent=new(env.db,key='grandparent');success(env.db,grandparent)
    parent=new(env.db,deps=[env.db.job(grandparent)['task_id']],key='parent')
    success(env.db,parent);decide(env.db,parent)
    # Accepting an already completed historical parent does not backfill another
    # task's consent. Each queried dependency retains its own decision state.
    assert acceptance.view(env.db,grandparent)['state']=='pending'
    assert not env.db.dependency_succeeded(env.db.job(grandparent))
    assert env.db.dependency_succeeded(env.db.job(parent))


def test_later_reacceptance_does_not_allow_replayed_old_rejection(env):
    jid=new(env.db);success(env.db,jid)
    old=acceptance.view(env.db,jid)
    decide(env.db,jid,state=old,choice='rejected',key='original-rejection-1')
    decide(env.db,jid,key='later-acceptance-001')
    assert decide(env.db,jid,state=old,choice='rejected',key='original-rejection-1')['duplicate']
    assert acceptance.view(env.db,jid)['state']=='accepted'
    assert len(acceptance.view(env.db,jid)['history'])==2


def test_duplicate_key_cannot_cross_job_or_actor(env):
    one=new(env.db,key='one');success(env.db,one)
    two=new(env.db,key='two');success(env.db,two)
    old=acceptance.view(env.db,one);decide(env.db,one)
    with pytest.raises(acceptance.AcceptanceError):decide(env.db,two)
    with pytest.raises(acceptance.AcceptanceError):
        acceptance.decide(env.db,one,decision_id='decision-0000000001',fingerprint=old['fingerprint'],
            expected_sequence=old['sequence'],choice='accepted',checked_criteria=[1],
            note='He comprobado el artefacto y la prueba.',by='different@example.com')
    assert not acceptance.view(env.db,two)['history']


def test_revocation_serializes_after_durable_claim_without_requeue_or_new_intent(env):
    parent=new(env.db);success(env.db,parent);decide(env.db,parent)
    child=new(env.db,required=False,deps=[env.db.job(parent)['task_id']],key='child')
    assert env.db.reserve_next()==child
    waiting=threading.Event()
    def revoke():
        other=DB(env.db.path);waiting.set()
        return decide(other,parent,choice='revoked',key='concurrent-revoke-01')
    with ThreadPoolExecutor(1) as pool:
        with env.db.tx() as c:
            assert not env.db.defer_unaccepted_dependencies(child,c)
            env.db.set_intent(child,'send_prompt','in_flight',{'attempt':'same-attempt'},c)
            env.db.update_job(child,c,status='sending',attempts=1)
            future=pool.submit(revoke)
            assert waiting.wait(5)
        future.result(timeout=10)
    assert acceptance.view(env.db,parent)['state']=='revoked'
    assert not env.db.defer_unaccepted_dependencies(child)
    assert env.db.job(child)['status']=='sending' and env.db.job(child)['attempts']==1
    assert env.db.intent(child,'send_prompt')['detail']=={'attempt':'same-attempt'}


def test_schema4_acceptance_backup_restore_has_exact_append_only_rows(tmp_path):
    from langgraph.checkpoint.sqlite import SqliteSaver
    from orchestrator import backup as module
    data=tmp_path/'data';data.mkdir()
    db=DB(data/'app.sqlite')
    jid=new(db);success(db,jid);decide(db,jid)
    decide(db,jid,choice='revoked',key='backup-revoke-000001')
    with sqlite3.connect(data/'checkpoints.sqlite') as conn:SqliteSaver(conn).setup()
    original=[tuple(r) for r in db.rows('SELECT * FROM local_acceptance_decisions ORDER BY sequence')]
    original_dump=list(db.conn().iterdump())
    module.create_backup(data,tmp_path/'backup')
    module.restore_test(tmp_path/'backup',tmp_path/'trial')
    conn=sqlite3.connect((tmp_path/'trial/data/app.sqlite').as_uri()+'?mode=ro&immutable=1',uri=True)
    try:
        assert conn.execute('PRAGMA user_version').fetchone()[0]==SCHEMA_VERSION
        assert conn.execute('SELECT * FROM local_acceptance_decisions ORDER BY sequence').fetchall()==original
        assert list(conn.iterdump())==original_dump
    finally:conn.close()
    assert acceptance.view(db,jid)['state']=='revoked'
