"""Corrupt retained records must not stop passive returns for healthy jobs."""
import json
import sqlite3

import pytest

from orchestrator.db import DB
from orchestrator.remote_machines import RETURN_POLL_SECONDS, RemoteMachineError
from test_remote_machines import manager, ready, job_payload


@pytest.mark.parametrize('corrupt',['{broken-private-retained-json','[]','17','null'])
def test_unrelated_local_target_does_not_block_remote_return(manager,tmp_path,corrupt):
    db=DB(tmp_path/'queue.sqlite');manager.bind_queue(db)
    now=[1000.0];manager.clock=lambda:now[0];ready(manager)
    healthy=manager.dispatch('machine',job_payload(),'return-isolation-key-01','owner')
    jid,_=db.create_job(dedup_key='other-local',project_id='other',agent_id='local',title='Local',
                        instructions='Retained local work',criteria=['Evidence'],created_by='owner')
    db.update_job(jid,target_json=corrupt)
    before=dict(db.job(jid));intents=[dict(r) for r in db.rows('SELECT * FROM intents WHERE job_id=?',(jid,))]
    now[0]+=RETURN_POLL_SECONDS
    manager.refresh_due()
    assert manager.store.job(healthy['id'])['status']=='succeeded'
    assert dict(db.job(jid))==before
    assert [dict(r) for r in db.rows('SELECT * FROM intents WHERE job_id=?',(jid,))]==intents
    assert len([c for c in manager.transport.calls if c['operation']=='dispatch'])==1


@pytest.mark.parametrize('corrupt',['{secret-retained-json','[]','{}','null'])
def test_bad_remote_record_isolated_and_byte_preserved(manager,tmp_path,corrupt):
    db=DB(tmp_path/'queue.sqlite');manager.bind_queue(db)
    now=[1000.0];manager.clock=lambda:now[0];ready(manager)
    healthy=manager.dispatch('machine',job_payload(),'return-isolation-key-01','owner')
    bad=manager.dispatch('machine',job_payload(),'return-isolation-key-02','owner')
    with manager.store.connect() as c:
        c.execute('UPDATE remote_jobs SET data=? WHERE id=?',(corrupt,bad['id']))
    now[0]+=RETURN_POLL_SECONDS
    for _ in range(2):
        with pytest.raises(RemoteMachineError,match='Retorno parcial'):
            manager.refresh_due()
    assert manager.store.job(healthy['id'])['status']=='succeeded'
    with manager.store.connect() as c:
        assert c.execute('SELECT data FROM remote_jobs WHERE id=?',(bad['id'],)).fetchone()[0]==corrupt
    events=db.rows("SELECT * FROM events WHERE kind='remote_return_error'")
    assert len(events)==1 and bad['id'] in events[0]['message']
    assert 'secret-retained-json' not in events[0]['message']
    assert not [c for c in manager.transport.calls if c['operation']=='results' and c['payload']['dispatch_id']==bad['id']]
    assert len([c for c in manager.transport.calls if c['operation']=='dispatch'])==2


@pytest.mark.parametrize('field,corrupt',[('target_json','{private-retained'),('result_json','[]')])
def test_bad_queue_link_keeps_reservations_but_other_return_completes(manager,tmp_path,field,corrupt):
    db=DB(tmp_path/'queue.sqlite');manager.bind_queue(db)
    now=[1000.0];manager.clock=lambda:now[0];ready(manager)
    pending=manager.enqueue('machine',job_payload(),'return-queued-key-0001','owner')
    jid=db.reserve_next();assert jid==pending['primary_job_id']
    manager.dispatch_queued(jid)
    bad=manager.list_jobs('machine')[0]
    healthy=manager.dispatch('machine',job_payload(),'return-isolation-key-01','owner')
    # Make the bad record newest so it is encountered before the healthy one.
    with manager.store.connect() as c:
        c.execute('UPDATE remote_jobs SET rowid=rowid+100 WHERE id=?',(bad['id'],))
    db.update_job(jid,**{field:corrupt})
    before=dict(db.job(jid));reservations=[dict(r) for r in db.reservations()]
    now[0]+=RETURN_POLL_SECONDS
    with pytest.raises(RemoteMachineError,match='Retorno parcial'):
        manager.refresh_due()
    assert manager.store.job(healthy['id'])['status']=='succeeded'
    assert manager.store.job(bad['id'])['status']=='succeeded'  # authentic evidence retained, queue not invented
    assert dict(db.job(jid))==before
    assert [dict(r) for r in db.reservations()]==reservations
    assert manager._closures().get(bad['id'])['acceptance']=='NOT_REVIEWED'
    calls=len(manager.transport.calls)
    with pytest.raises(RemoteMachineError,match='Retorno parcial'):
        manager.refresh_due()
    assert len(manager.transport.calls)==calls  # no terminal replay or second send
    assert len(db.rows("SELECT * FROM events WHERE kind='remote_return_error'"))==1
    assert not manager._refresh_lock.locked()


def test_disabled_machine_is_not_read_even_if_its_job_is_corrupt(manager,tmp_path):
    ready(manager)
    bad=manager.dispatch('machine',job_payload(),'return-isolation-key-01','owner')
    machine=manager.get_machine('machine')
    manager.action('machine','disable',machine['revision'],'disable-isolation-key-01','owner')
    with manager.store.connect() as c:
        c.execute("UPDATE remote_jobs SET data='{' WHERE id=?",(bad['id'],))
    before=len(manager.transport.calls)
    manager.clock=lambda:1060
    manager.refresh_due()
    assert len(manager.transport.calls)==before


def test_diagnostic_write_failure_does_not_prevent_healthy_result(manager,tmp_path,monkeypatch):
    db=DB(tmp_path/'queue.sqlite');manager.bind_queue(db)
    now=[1000.0];manager.clock=lambda:now[0];ready(manager)
    healthy=manager.dispatch('machine',job_payload(),'return-isolation-key-01','owner')
    bad=manager.dispatch('machine',job_payload(),'return-isolation-key-02','owner')
    with manager.store.connect() as c:
        c.execute("UPDATE remote_jobs SET data='{' WHERE id=?",(bad['id'],))
    def failure(*args,**kwargs):
        raise sqlite3.OperationalError('diagnostic storage unavailable')
    monkeypatch.setattr(db,'event',failure)
    now[0]+=RETURN_POLL_SECONDS
    with pytest.raises(sqlite3.OperationalError,match='diagnostic storage unavailable'):
        manager.refresh_due()
    assert manager.store.job(healthy['id'])['status']=='succeeded'
    assert not manager._refresh_lock.locked()
