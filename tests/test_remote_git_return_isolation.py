"""Git receipts stay isolated from corrupt retained peer records."""
import pytest
from orchestrator.remote_machines import RemoteMachineError, RETURN_POLL_SECONDS
from test_remote_git import channel, remote_manager, enable, add, request, tick, exported
from test_remote_git_summary import restart, latest
from test_remote_machines import job_payload

@pytest.mark.parametrize('corruption',['local_target','remote_journal'])
def test_healthy_return_keeps_latest_summary_after_corrupt_peer_and_reload(channel,corruption):
    x=channel
    x.remote.clock=lambda:x.clock[0]
    enable(x)
    add(x,request('z-old-003'));tick(x)
    add(x,request('a-new-006'));tick(x)
    # Finish each admitted task using the existing inert transport.
    for _ in range(2):
        jid=x.db.reserve_next();assert jid
        x.remote.dispatch_queued(jid)
        record=next(r for r in x.remote.list_jobs('machine') if r.get('primary_job_id')==jid)
        if _==0:
            x.remote.refresh_job('machine',record['id'],'owner');tick(x)
    if corruption=='local_target':
        bad,_=x.db.create_job(dedup_key='isolated-local-corruption',project_id='other',agent_id='local',title='Retained',instructions='Keep',criteria=['Keep'],created_by='owner')
        x.db.update_job(bad,target_json='{retained-private')
        before=dict(x.db.job(bad))
    else:
        bad=x.remote.dispatch('machine',job_payload(),'assembly-bad-record-01','owner')['id']
        with x.remote.store.connect() as c:
            c.execute('UPDATE remote_jobs SET data=? WHERE id=?',('{retained-private',bad))
    x.clock[0]+=RETURN_POLL_SECONDS
    if corruption=='remote_journal':
        with pytest.raises(RemoteMachineError,match='Retorno parcial'):
            x.remote.refresh_due()
    else:
        x.remote.refresh_due()
    tick(x)
    expected=exported(x,'a-new-006')
    restart(x);tick(x)
    last=latest(x)
    assert last['id']=='a-new-006'
    assert last['status']=='queued'
    assert last['technical_status']==last['queue_status']=='succeeded'
    assert last['acceptance']=='NOT_REVIEWED' and last['turn_released'] is True
    assert exported(x,'a-new-006')==expected
    assert len([c for c in x.remote.transport.calls if c['operation']=='dispatch'])==(2 if corruption=='local_target' else 3)
    if corruption=='local_target':
        assert dict(x.db.job(bad))==before
    else:
        with x.remote.store.connect() as c:
            assert c.execute('SELECT data FROM remote_jobs WHERE id=?',(bad,)).fetchone()[0]=='{retained-private'

@pytest.mark.parametrize('corruption',['invalid_json','array','wrong_primary','wrong_row_id','duplicate_link','wrong_dispatch_id','missing_dispatch_id','invalid_identity'])
def test_selected_corruption_never_becomes_a_successful_receipt(channel,corruption):
    import json
    x=channel;enable(x);add(x,request());tick(x)
    jid=x.db.reserve_next();x.remote.dispatch_queued(jid)
    remote=x.remote.queued_remote_job('machine',jid)
    assert remote is not None
    reservations=[dict(r) for r in x.db.reservations()]
    calls=len(x.remote.transport.calls)
    with x.remote.store.connect() as c:
        row=c.execute('SELECT * FROM remote_jobs WHERE id=?',(remote['id'],)).fetchone()
        value=json.loads(row['data'])
        if corruption=='duplicate_link':
            value['id']='remote-duplicate-link'
            c.execute('INSERT INTO remote_jobs VALUES(?,?,?,?,?)',(value['id'],'machine','different-request-key',row['digest'],json.dumps(value)))
        else:
            if corruption=='invalid_json': body='{retained-private'
            elif corruption=='array': body='[]'
            else:
                if corruption=='wrong_dispatch_id': value['identity']['dispatch_id']='remote-other'
                elif corruption=='missing_dispatch_id': value['identity'].pop('dispatch_id')
                elif corruption=='invalid_identity': value['identity']=[]
                else: value['primary_job_id' if corruption=='wrong_primary' else 'id']='other'
                body=json.dumps(value)
            c.execute('UPDATE remote_jobs SET data=? WHERE id=?',(body,remote['id']))
    with pytest.raises(RemoteMachineError):
        x.remote.queued_remote_job('machine',jid)
    tick(x)
    assert x.m.view()[0]['status']=='GIT_RETURN_PENDING'
    assert exported(x)['technical_status'] is None
    assert [dict(r) for r in x.db.reservations()]==reservations
    assert len(x.remote.transport.calls)==calls
