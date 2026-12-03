"""Post-receipt gate: actual retained SQLite state, inert local owner."""
from datetime import datetime,timezone,timedelta
import hashlib
import json

import pytest

from orchestrator.local_state_migration import StateMigrationError
from orchestrator.native_maintenance import maintenance_preflight
from test_local_agent_bridge import local,enqueue,receipt
from test_local_state_migration import inputs
from test_orchestrator import env


def arrange(x,tmp_path):
    jid=enqueue(x);assert x.db.reserve_next()==jid;x.m.dispatch_queued(jid)
    remote=x.m.queued_remote_job('local-primary',jid);receipt(x,jid)
    x.m.refresh_job('local-primary',remote['id'],'owner')
    execution=json.loads(x.db.job(jid)['result_json'])['execution']
    key,pin,lock,evidence,_=inputs(x,tmp_path)
    return dict(job_id=jid,dispatch_id=remote['id'],receipt_sha256=execution['receipt_sha256'],
                expected_owner_sha256=hashlib.sha256(pin.encode()).hexdigest(),evidence=evidence,
                now=datetime.fromisoformat(evidence['observed_at']))


def check(x,args):
    return maintenance_preflight(x.cfg,'local-primary',**args)


def test_gate_checks_same_terminal_unaccepted_job_without_effects(local,tmp_path):
    x=local;args=arrange(x,tmp_path)
    before=[dict(r) for r in x.db.jobs()];prompts=list(x.h.prompts)
    result=check(x,args)
    assert result['writes_performed'] is False and result['acceptance']=='NOT_INFERRED'
    assert [dict(r) for r in x.db.jobs()]==before and x.h.prompts==prompts
    assert x.m._closures().get(args['dispatch_id'])['acceptance']=='NOT_REVIEWED'


@pytest.mark.parametrize('change',['active-anchor','wrong-dispatch','wrong-receipt','wrong-owner',
                                  'stale-native','future-native','busy-native','wrong-thread',
                                  'next-job','stale-reservation','tampered-receipt','remote-error','unknown-journal'])
def test_gate_rejects_active_uncertain_changed_or_unreleased_state(local,tmp_path,change):
    x=local;args=arrange(x,tmp_path)
    if change=='active-anchor':x.db.update_job(args['job_id'],status='running')
    elif change=='wrong-dispatch':args['dispatch_id']='other'
    elif change=='wrong-receipt':args['receipt_sha256']='0'*64
    elif change=='wrong-owner':args['expected_owner_sha256']='0'*64
    elif change=='stale-native':args['now']+=timedelta(seconds=121)
    elif change=='future-native':args['now']-=timedelta(seconds=1)
    elif change=='busy-native':args['evidence']['native_identity']['agent_status']='working'
    elif change=='wrong-thread':args['evidence']['native_identity']['thread_id']='other'
    elif change=='next-job':enqueue(x,'request-local-00002')
    elif change=='stale-reservation':
        with x.db.tx() as c:c.execute('INSERT INTO reservations VALUES (?,?,?)',('project:aio',args['job_id'],1000))
    elif change=='tampered-receipt':
        with x.m._closures()._connection() as c:c.execute("UPDATE remote_closure_receipts SET body='{}'")
    elif change=='remote-error':
        with x.m.store.connect() as c:
            remote=x.m.store.job(args['dispatch_id'],c);remote['last_error']='inert retained error';x.m.store.put_job(remote,c)
    else:
        with x.m.local_bridge.journal.connection() as c:c.execute("UPDATE commands SET state='UNCERTAIN'")
    with pytest.raises(ValueError):check(x,args)
    assert len(x.h.prompts)==1
