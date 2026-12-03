"""Recovery is an offline admin action; SQLite/journal real, Herdr inert."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import pytest
from orchestrator import local_queue_recovery as rec
from orchestrator.local_agent_bridge import LocalAgentBridge
from orchestrator.remote_machines import RemoteMachineError
from orchestrator.remote_bridge import RemoteBridgeError
from test_orchestrator import env
from test_local_agent_bridge import local,enqueue,receipt


def rejected(x):
    jid=enqueue(x,'recovery-original-001')
    peers=[enqueue(x,'recovery-peer-00001'),enqueue(x,'recovery-peer-00002')]
    assert x.db.reserve_next()==jid
    call=x.m._call
    def reject(machine,project,operation,**kw):
        if operation=='dispatch':raise RemoteMachineError('blocked','Synthetic preflight rejection before journal claim')
        return call(machine,project,operation,**kw)
    x.m._call=reject;x.m.dispatch_queued(jid);x.m._call=call
    remote=x.m.queued_remote_job('local-primary',jid)
    assert x.db.job(jid)['status']=='uncertain' and not x.h.prompts
    (x.cfg.data_dir/'orchestrator.lock').touch(mode=0o600,exist_ok=True)
    return jid,peers,remote


def recover(x,jid):return rec.recover(x.m,jid,rec.digest(rec.proof(x.m,jid)),'authorized-test-owner')


def test_recovery_same_ids_history_first_delivery_and_two_existing_peers(local):
    x=local;jid,peers,remote=rejected(x);before=dict(x.db.job(jid));sha=rec.digest(rec.proof(x.m,jid))
    # Administrative reconciliation is allowed while the owner works; dispatch is not.
    x.h.phase='working';r=rec.recover(x.m,jid,sha,'owner')
    assert r['state']=='queued' and r['owner_phase']=='working' and not r['prompt_sent']
    assert not x.db.reservations() and x.db.job(jid)['attempts']==1
    assert x.db.reserve_next() is None and not x.h.prompts
    plan=rec.plan(x.m,x.db.job(jid));assert plan['history'][0]['snapshot']['sent_at']==before['sent_at']
    assert plan['history'][0]['snapshot']['previous_send_intent']['state']=='uncertain'
    assert x.m.local_bridge.journal.lookup(remote['id']) is None
    x.h.phase='idle'
    for index,job in enumerate([jid,*peers]):
        assert x.db.reserve_next()==job;x.m.dispatch_queued(job)
        linked=x.m.queued_remote_job('local-primary',job)
        if job==jid:assert linked['id']==remote['id'] and x.db.job(job)['attempts']==2
        assert len(x.h.prompts)==index+1
        receipt(x,job);x.m.refresh_job('local-primary',linked['id'],'owner')
        assert x.db.job(job)['status']=='succeeded'
        assert x.m._closures().get(linked['id'])['acceptance']=='NOT_REVIEWED'
        assert not x.m._closures().get(linked['id'])['dependency_satisfied']
    assert len(x.db.jobs())==3 and not x.db.reservations()
    assert rec.recover(x.m,jid,sha,'owner')['already_applied']
    assert len(x.h.prompts)==3 and x.db.job(jid)['status']=='succeeded'


def test_replay_after_restart_passive_reads_do_not_undo_recovery_or_release_next_job(local):
    x=local;jid,peers,remote=rejected(x);sha=rec.digest(rec.proof(x.m,jid));rec.recover(x.m,jid,sha,'owner')
    x.m.local_bridge=LocalAgentBridge(x.m,x.h)
    before=list(x.db.conn().iterdump())
    assert x.m.refresh_job('local-primary',remote['id'],'observer')['status']=='queued'
    x.m._sync_queue_job(remote)
    assert x.db.job(jid)['status']=='queued' and x.db.intent(jid,'send_prompt')['state']=='planned'
    assert rec.recover(x.m,jid,sha,'owner')['already_applied']
    assert list(x.db.conn().iterdump())==before
    assert x.db.reserve_next()==jid;x.h.lose_response=True;x.m.dispatch_queued(jid)
    assert len(x.h.prompts)==1 and x.db.job(jid)['status']=='uncertain'
    x.m.dispatch_queued(jid);assert len(x.h.prompts)==1
    with pytest.raises((RemoteMachineError,RemoteBridgeError)):recover(x,jid)
    receipt(x,jid);x.m.refresh_job('local-primary',remote['id'],'owner')
    x.h.lose_response=False
    assert x.db.reserve_next()==peers[0];held=list(x.db.reservations())
    assert rec.recover(x.m,jid,sha,'owner')['already_applied'];assert x.db.reservations()==held
    assert x.db.job(jid)['status']=='succeeded' and len(x.h.prompts)==1


@pytest.mark.parametrize('problem',['native','invalid-native','archive','effect','claim','owner','journal-id',
                                   'content','intent','reservations','counter','cancel','wrong-thread','stale'])
def test_unsafe_or_changed_attempt_cannot_be_recovered(local,problem):
    x=local;jid,peers,remote=rejected(x);sha=rec.digest(rec.proof(x.m,jid))
    if problem in ('native','invalid-native'):
        if problem=='native':receipt(x,jid)
        else:
            p=Path(x.cfg.local_agent_bridge.project_path)/'.orq/results'/f'{jid}.json';p.parent.mkdir(parents=True);p.write_text('invalid')
    if problem=='archive':
        p=x.cfg.data_dir/'local-agent-bridge/native-results'/f'{jid}.json';p.parent.mkdir(exist_ok=True);p.write_text('unreadable evidence')
    if problem=='effect':x.db.conn().execute('INSERT INTO intents VALUES(?,?,?,?,?)',(jid,'local_service_action','uncertain','{}',0))
    if problem=='claim':
        with x.m.local_bridge.journal.connection() as c:c.execute('INSERT INTO commands(command_id,idempotency_key,project_id,fingerprint,binding_hash,request_json,state) VALUES(?,?,?,?,?,?,?)',(remote['id'],'claim-key','aio','f','b','{}','UNCERTAIN'))
    if problem=='owner':x.db.conn().execute("UPDATE settings SET value='{}' WHERE key='local_agent_bridge.owner:local-primary'")
    if problem=='journal-id':
        with x.m.local_bridge.journal.connection() as c:c.execute("UPDATE owner SET value='changed' WHERE key='journal_id'")
    if problem=='content':x.db.update_job(jid,instructions='changed')
    if problem=='intent':x.db.set_intent(jid,'send_prompt','done',{'remote_dispatch_id':remote['id']})
    if problem=='reservations':x.db.release(jid)
    if problem=='counter':x.db.update_job(jid,attempts=2)
    if problem=='cancel':x.db.update_job(jid,cancel_requested=1)
    if problem=='wrong-thread':x.h.thread='unrelated'
    if problem=='stale':sha='0'*64
    before=list(x.db.conn().iterdump())
    with pytest.raises((RemoteMachineError,RemoteBridgeError)):rec.recover(x.m,jid,sha,'owner')
    assert list(x.db.conn().iterdump())==before and not x.h.prompts


def test_live_controller_lock_forbids_recovery(local):
    x=local;jid,_,_=rejected(x);sha=rec.digest(rec.proof(x.m,jid))
    with rec.controller_stopped(x.cfg):
        with pytest.raises(RemoteMachineError,match='Controlador activo'):rec.recover(x.m,jid,sha,'owner')
    assert x.db.job(jid)['status']=='uncertain' and len(x.db.reservations())==3


def test_pause_preserved_and_future_preflight_still_checks_identity(local):
    x=local;jid,_,_=rejected(x);x.db.set_paused(True,'owner');recover(x,jid)
    assert x.db.paused() and x.db.reserve_next() is None
    x.db.set_paused(False,'owner');x.h.thread='wrong'
    assert x.db.reserve_next() is None and not x.h.prompts


def test_atomic_failure_keeps_original_intent_reservations_and_counter(local,monkeypatch):
    x=local;jid,_,_=rejected(x);sha=rec.digest(rec.proof(x.m,jid));before=list(x.db.conn().iterdump())
    def fail(*args,**kwargs):raise RuntimeError('Synthetic transaction interruption')
    monkeypatch.setattr(x.db,'event',fail)
    with pytest.raises(RuntimeError):rec.recover(x.m,jid,sha,'owner')
    assert list(x.db.conn().iterdump())==before and len(x.db.reservations())==3 and not x.h.prompts


def test_explicit_recovery_does_not_weaken_peer_check_or_dispatch_without_claimed_queue(local):
    x=local;jid,peers,remote=rejected(x);recover(x,jid)
    # A direct call of the retained dispatch cannot send without the queue claim.
    x.m.dispatch_queued(jid)
    assert not x.h.prompts and x.db.job(jid)['attempts']==1
    # A higher priority independent peer may take a turn, without veto by the
    # demonstrably never-delivered recovered waiting job.
    x.db.update_job(peers[0],priority=10)
    assert x.db.reserve_next()==peers[0];x.m.dispatch_queued(peers[0]);assert len(x.h.prompts)==1
    assert x.db.job(jid)['status']=='queued' and x.db.job(jid)['attempts']==1


def test_recovered_history_tamper_fails_closed(local):
    x=local;jid,_,_=rejected(x);recover(x,jid)
    row=x.db.intent(jid,rec.KIND);row['detail']['history'][0]['snapshot']['attempt']=999
    x.db.set_intent(jid,rec.KIND,'done',row['detail'])
    with pytest.raises(RemoteMachineError):rec.pending(x.m,x.db.job(jid))
    assert not x.h.prompts


def test_completed_recovery_remains_readable_after_binding_change(local, monkeypatch):
    x = local
    jid, _, remote = rejected(x)
    recover(x, jid)
    assert x.db.reserve_next() == jid
    x.m.dispatch_queued(jid)
    receipt(x, jid)
    x.m.refresh_job('local-primary', remote['id'], 'observer')
    assert x.db.job(jid)['status'] == 'succeeded'
    history = x.db.intent(jid, rec.KIND)
    current_owner = rec.owner(x.m)
    monkeypatch.setattr(rec, 'owner', lambda manager: {**current_owner, 'binding_sha256': '0' * 64})

    warnings = []
    jobs = x.m.list_jobs('local-primary', warnings=warnings)
    result = next(job for job in jobs if job['id'] == remote['id'])
    assert result['status'] == 'succeeded'
    assert result['closure']['acceptance'] == 'NOT_REVIEWED'
    assert not warnings
    assert x.db.intent(jid, rec.KIND) == history
    assert len(x.h.prompts) == 1


def test_offline_cli_preview_apply_and_replay_use_existing_state(local,monkeypatch,capsys):
    import sys
    from orchestrator import config,herdr
    x=local;jid,_,_=rejected(x)
    monkeypatch.setattr(config,'load',lambda p:x.cfg)
    monkeypatch.setattr(herdr,'Herdr',lambda *a,**kw:x.h)
    args=['local_queue_recovery','--config',str(x.cfg.data_dir/'original.toml'),'--job-id',jid]
    monkeypatch.setattr(sys,'argv',args);assert rec.main()==0
    preview=json.loads(capsys.readouterr().out)
    monkeypatch.setattr(sys,'argv',args+['--recover','--expected-sha',preview['snapshot_sha256']]);assert rec.main()==0
    applied=json.loads(capsys.readouterr().out);assert applied['state']=='queued' and not applied['prompt_sent']
    assert rec.main()==0;again=json.loads(capsys.readouterr().out);assert again['already_applied']
    assert len(x.db.jobs())==3 and not x.h.prompts and x.db.job(jid)['attempts']==1






@pytest.mark.parametrize('bad_history',['not-a-list',[None]])
def test_unreadable_recovery_history_is_rejected_without_mutation(local,bad_history):
    x=local;jid,_,_=rejected(x);recover(x,jid);row=x.db.intent(jid,rec.KIND)
    row['detail']['history']=bad_history;x.db.set_intent(jid,rec.KIND,'done',row['detail'])
    with pytest.raises(RemoteMachineError):rec.pending(x.m,x.db.job(jid))
    assert not x.h.prompts and x.db.job(jid)['status']=='queued'


def test_second_distinct_preclaim_rejection_requires_new_explicit_snapshot(local):
    x=local;jid,_,remote=rejected(x);first=rec.digest(rec.proof(x.m,jid));rec.recover(x.m,jid,first,'owner')
    assert x.db.reserve_next()==jid;original=x.m._call
    def reject_again(machine,project,operation,**kw):
        if operation=='dispatch':raise RemoteMachineError('blocked','Another verified rejection before claim')
        return original(machine,project,operation,**kw)
    x.m._call=reject_again;x.m.dispatch_queued(jid);x.m._call=original
    assert not x.h.prompts and x.db.job(jid)['attempts']==2
    assert rec.recover(x.m,jid,first,'owner')['already_applied']
    assert x.db.job(jid)['status']=='uncertain' and len(x.db.reservations())==3
    second=rec.digest(rec.proof(x.m,jid));assert second!=first
    rec.recover(x.m,jid,second,'owner');assert len(rec.plan(x.m,x.db.job(jid))['history'])==2
    assert x.db.reserve_next()==jid;x.m.dispatch_queued(jid)
    assert len(x.h.prompts)==1 and x.db.job(jid)['attempts']==3
    assert x.m.queued_remote_job('local-primary',jid)['id']==remote['id']


def test_original_dispatch_digest_cannot_be_rebound(local):
    x=local;jid,_,remote=rejected(x);sha=rec.digest(rec.proof(x.m,jid))
    with x.m.store.connect() as c:c.execute('UPDATE remote_jobs SET digest=? WHERE id=?',('0'*64,remote['id']))
    before=list(x.db.conn().iterdump())
    with pytest.raises(RemoteMachineError):rec.recover(x.m,jid,sha,'owner')
    assert list(x.db.conn().iterdump())==before and len(x.db.reservations())==3 and not x.h.prompts
