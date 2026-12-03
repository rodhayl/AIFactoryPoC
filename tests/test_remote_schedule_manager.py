"""Remote editing uses existing schedule semantics and primary-transaction receipts."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from orchestrator import scheduling
from orchestrator.remote_machines import RemoteMachineError
from orchestrator.timing import Spec
from test_orchestrator import env
from test_remote_machines import manager, ready, job_payload


def schedule(manager,env,active=True):
    manager.bind_queue(env.db);ready(manager);manager.clock=lambda:990
    return manager.schedule('machine',job_payload(),Spec('interval','UTC',1000,2000,interval_s=300),active,'schedule-edit-source','owner')


def edit(manager,s,**kwargs):
    return manager.edit_schedule('machine',s['id'],kwargs.pop('payload',s['payload']),kwargs.pop('spec',Spec.from_json(s['spec_json'])),kwargs.pop('active',s['state']=='active'),kwargs.pop('revision',s['base_revision']),kwargs.pop('key','schedule-edit-key-01'),'owner')


def test_get_is_read_only_and_timing_only_preserves_task_occurrences(manager,env):
    s=schedule(manager,env); scheduling.Scheduler(env.db).tick(1000)
    s=manager.get_schedule('machine',s['id'])
    job=dict(env.db.jobs()[0]);before=list(env.db.conn().iterdump())
    assert manager.get_schedule('machine',s['id'])==s
    assert list(env.db.conn().iterdump())==before
    changed=edit(manager,s,spec=Spec('interval','UTC',1000,2200,interval_s=600))
    assert changed['base_revision']=='1.2' and changed['superseded']==[]
    assert dict(env.db.job(job['id']))==job
    assert changed['payload']==s['payload']
    assert not [x for x in manager.transport.calls if x['operation']=='dispatch']


def test_content_edit_supersedes_only_unsent_and_keeps_original_content(manager,env):
    s=schedule(manager,env);clock=scheduling.Scheduler(env.db);clock.tick(1000)
    pending=env.db.jobs()[0];changed=edit(manager,s,payload={**s['payload'],'instructions':'New explicit work'})
    assert changed['task_revision']==2 and changed['superseded']
    old=env.db.job(pending['id']);assert old['status']=='cancelled' and old['instructions']=='Haz la prueba'
    assert env.db.one('SELECT status FROM occurrences WHERE job_id=?',(old['id'],))[0]=='superseded'
    assert clock.tick(1300)['queued']==1
    new=next(x for x in env.db.jobs() if x['id']!=old['id']);assert new['instructions']=='New explicit work'
    assert new['task_revision']==2 and old['task_revision']==1


def test_sent_work_and_receipt_identity_untouched_by_edit(manager,env):
    s=schedule(manager,env);scheduling.Scheduler(env.db).tick(1000)
    jid=env.db.reserve_next();manager.dispatch_queued(jid)
    sent=dict(env.db.job(jid));remote=manager.list_jobs('machine')[0]
    changed=edit(manager,s,payload={**s['payload'],'instructions':'Only future occurrences'})
    assert changed['task_revision']==2 and not changed['superseded']
    assert dict(env.db.job(jid))==sent and manager.list_jobs('machine')[0]==remote
    assert len([x for x in manager.transport.calls if x['operation']=='dispatch'])==1


def test_composite_revision_and_action_conflicts_preserve_draft(manager,env):
    s=schedule(manager,env)
    changed=edit(manager,s,payload={**s['payload'],'title':'New title'})
    assert changed['base_revision']=='2.1'
    with pytest.raises(RemoteMachineError) as e:edit(manager,s,key='other-edit-key-01')
    assert e.value.code=='revision_conflict'
    manager.schedule_action('machine',s['id'],'pause',changed['revision'],'owner')
    with pytest.raises(RemoteMachineError) as e:edit(manager,changed,key='other-edit-key-02')
    assert e.value.code=='revision_conflict'


def test_edit_replay_after_remote_receipt_loss_uses_primary_atomic_receipt(manager,env):
    s=schedule(manager,env);spec=Spec('interval','UTC',1000,2200,interval_s=600)
    changed=edit(manager,s,spec=spec)
    assert edit(manager,s,spec=spec)==changed
    with manager.store.connect() as c:c.execute("DELETE FROM remote_requests WHERE scope LIKE 'edit-schedule:%'")
    # Crash after main SQLite COMMIT but before the registry committed its receipt.
    before=list(env.db.conn().iterdump());assert edit(manager,s,spec=spec)==changed
    assert list(env.db.conn().iterdump())==before
    with pytest.raises(RemoteMachineError):edit(manager,s,spec=spec,payload={**s['payload'],'title':'Different'})


def test_clone_fresh_ids_explicit_paused_and_no_history_copied(manager,env):
    s=schedule(manager,env);scheduling.Scheduler(env.db).tick(1000)
    before=manager.get_schedule('machine',s['id'])
    copy=manager.schedule('machine',s['payload'],Spec.from_json(s['spec_json']),False,'clone-schedule-key-01','owner')
    assert copy['id']!=s['id'] and copy['task_id']!=s['task_id'] and copy['state']=='paused'
    assert not env.db.rows('SELECT * FROM occurrences WHERE schedule_id=?',(copy['id'],))
    assert manager.get_schedule('machine',s['id'])==before
    assert manager.schedule('machine',s['payload'],Spec.from_json(s['spec_json']),False,'clone-schedule-key-01','owner')['id']==copy['id']


def test_failed_activation_rolls_back_all_revisions_and_supersession(manager,env):
    s=schedule(manager,env);scheduling.Scheduler(env.db).tick(1000);manager.clock=lambda:20000
    before=list(env.db.conn().iterdump())
    with pytest.raises(RemoteMachineError):edit(manager,s,spec=Spec('once','UTC',1100,grace_s=60),payload={**s['payload'],'title':'must rollback'},active=True)
    assert list(env.db.conn().iterdump())==before


def test_edit_rejects_wrong_machine_scope_and_forged_thread(manager,env):
    s=schedule(manager,env)
    with pytest.raises(RemoteMachineError):manager.get_schedule('wrong',s['id'])
    with pytest.raises(RemoteMachineError):edit(manager,s,payload={**s['payload'],'thread_id':'unobserved'})
    assert manager.get_schedule('machine',s['id'])==s


def test_concurrent_edits_have_one_winner_no_duplicate_revisions(manager,env):
    s=schedule(manager,env)
    def attempt(n):
        try:return edit(manager,s,key=f'concurrent-edit-key-{n}',payload={**s['payload'],'title':f'edit {n}'})['base_revision']
        except RemoteMachineError as e:return e.code
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(attempt,[1,2]))
    assert sorted(results)==['2.1','revision_conflict']
    assert len(env.db.rows('SELECT * FROM task_revisions WHERE task_id=?',(s['task_id'],)))==2


def test_paused_edit_stays_paused_and_skip_uses_existing_occurrence(manager,env):
    s=schedule(manager,env,False)
    changed=edit(manager,s,spec=Spec('interval','UTC',1100,2200,interval_s=300),active=False)
    assert changed['state']=='paused'
    skipped=manager.schedule_action('machine',s['id'],'skip',changed['revision'],'owner')
    assert skipped['next_fire_utc']==1400 and skipped['revision']==changed['revision']+1
    assert env.db.one('SELECT status FROM occurrences WHERE schedule_id=?',(s['id'],))[0]=='skipped'
    assert not env.db.jobs()


# Independent reviewer proposals, materialized and executed by integration.
def test_primary_receipt_failure_rolls_back_whole_edit(manager, env):
    import sqlite3
    s = schedule(manager, env)
    scheduling.Scheduler(env.db).tick(1000)
    s = manager.get_schedule('machine', s['id'])
    env.db.conn().execute("CREATE TRIGGER fail_edit_receipt BEFORE INSERT ON remote_schedule_edits BEGIN SELECT RAISE(ABORT, 'injected'); END")
    before = list(env.db.conn().iterdump())
    with pytest.raises(sqlite3.IntegrityError):
        edit(manager, s, payload={**s['payload'], 'instructions': 'must rollback'}, spec=Spec('interval', 'UTC', 1000, 2200, interval_s=600), active=False)
    assert list(env.db.conn().iterdump()) == before


def test_clone_replay_after_registry_loss_and_edit_keeps_same_identity(manager, env):
    s = schedule(manager, env)
    spec = Spec.from_json(s['spec_json'])
    copied = manager.schedule('machine', s['payload'], spec, False, 'clone-replay-key-01', 'owner')
    edit(manager, copied, payload={**copied['payload'], 'instructions': 'edited clone'}, active=False, key='edit-clone-key-01')
    with manager.store.connect() as c:
        c.execute("DELETE FROM remote_requests WHERE scope=? AND key=?", ('schedule:machine', 'clone-replay-key-01'))
    before = list(env.db.conn().iterdump())
    replay = manager.schedule('machine', s['payload'], spec, False, 'clone-replay-key-01', 'owner')
    assert replay['id'] == copied['id'] and replay['task_id'] == copied['task_id']
    assert list(env.db.conn().iterdump()) == before
