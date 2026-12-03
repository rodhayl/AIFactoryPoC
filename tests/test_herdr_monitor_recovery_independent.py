"""Independent review regressions retained with the corrected candidate.

The first freeze failed the two corruption-notice races; preserve their oracles.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import subprocess
import sys
import threading

import pytest
from orchestrator import engine as engine_mod
from orchestrator import herdr_recovery as recovery
from orchestrator.db import DB
from orchestrator.herdr import HerdrError, HerdrTimeout
from test_orchestrator import env, submit, write_result
from test_herdr_monitor_recovery import monitor_env


def test_genuine_concurrent_failures_commit_once(env):
    jid, _ = submit(env)
    assert env.db.reserve_next() == jid
    env.db.update_job(jid, status='running')
    barrier = threading.Barrier(12)
    def worker(i):
        prior = recovery.observe(env.db, jid)
        barrier.wait(timeout=10)
        return recovery.failed(env.db, jid, prior, HerdrTimeout('timeout','private'), at=1000+i, interval=1)
    with ThreadPoolExecutor(max_workers=12) as pool:
        accepted = list(pool.map(worker, range(12)))
    assert sum(accepted) == 1
    assert recovery.observe(env.db, jid).failures == 1
    assert len([e for e in env.db.events(jid) if e['kind']=='herdr_monitor_error']) == 1
    assert env.db.job(jid)['status'] == 'running'
    assert env.db.rows('SELECT * FROM reservations WHERE job_id=?',(jid,))


def test_real_process_reopen_preserves_recovery_state(env):
    jid, _ = submit(env)
    prior = recovery.observe(env.db, jid)
    for n in range(10):
        recovery.failed(env.db, jid, prior, HerdrTimeout('timeout','secret'), at=1000+100*n, interval=1)
        prior = recovery.observe(env.db, jid)
    code = '''import json, sys
from pathlib import Path
from orchestrator.db import DB
from orchestrator import herdr_recovery as r
x=r.observe(DB(Path(sys.argv[1])),sys.argv[2])
print(json.dumps({'failures':x.failures,'next_check':x.next_check,'error':x.error}))
'''
    observed=json.loads(subprocess.check_output([sys.executable,'-c',code,str(env.db.path),jid],text=True))
    assert observed == {'failures':10,'next_check':1964,'error':'timeout'}


@pytest.mark.parametrize('valid', [True,False])
def test_ceiling_backoff_still_reconciles_receipt_next_poll_with_pause(env,monkeypatch,valid):
    jid,clock=monitor_env(env,monkeypatch,slice_s=4)
    env.db.set_paused(True,'test')
    for n in range(8):
        recovery.failed(env.db,jid,recovery.observe(env.db,jid),HerdrTimeout('timeout','x'),at=1000,interval=1)
    calls=[]
    env.herdr.agent_get=lambda name:calls.append(name)
    def sleep(duration):
        clock[0]+=duration
        write_result(env,jid,nonce=None if valid else 'wrong-nonce')
    env.engine.sleep=sleep
    result=env.engine.n_monitor({'job_id':jid})
    assert result['route']=='finalize'
    assert result['outcome']==('succeeded' if valid else 'failed')
    assert clock[0]==1001
    assert calls==[] and env.herdr.prompts==[]
    assert env.db.rows('SELECT * FROM reservations WHERE job_id=?',(jid,))
    assert env.db.paused()


def test_non_herdr_programming_error_not_hidden(env,monkeypatch):
    jid,_=monitor_env(env,monkeypatch)
    def broken(name):raise RuntimeError('programming defect')
    env.herdr.agent_get=broken
    with pytest.raises(RuntimeError,match='programming defect'):
        env.engine.n_monitor({'job_id':jid})
    assert recovery.observe(env.db,jid).raw is None


def test_corruption_notice_cannot_overwrite_concurrent_terminal_detail(env,monkeypatch):
    jid,clock=monitor_env(env,monkeypatch,slice_s=1)
    env.db.conn().execute('INSERT INTO settings(key,value) VALUES(?,?)',('herdr_monitor:'+jid,'broken'))
    original=recovery.observe
    def observe_after_concurrent_finalize(db,j):
        # A different worker finalized after n_monitor fetched its job snapshot.
        with db.tx() as c:
            db.update_job(j,c,status='succeeded',status_detail='Criterios cumplidos',finished_at=1000)
            db.release(j,c)
        return original(db,j)
    monkeypatch.setattr(recovery,'observe',observe_after_concurrent_finalize)
    env.engine.n_monitor({'job_id':jid})
    assert env.db.job(jid)['status']=='succeeded'
    assert env.db.job(jid)['status_detail']=='Criterios cumplidos'
    assert not [e for e in env.db.events(jid) if e['kind']=='herdr_monitor_invalid']


def test_corruption_notice_deduplicated_with_concurrent_monitors(env,monkeypatch):
    jid,_=submit(env)
    assert env.db.reserve_next()==jid
    env.db.update_job(jid,status='running')
    env.db.conn().execute('INSERT INTO settings(key,value) VALUES(?,?)',('herdr_monitor:'+jid,'broken'))
    barrier=threading.Barrier(2)
    original=recovery.observe
    def both_read_snapshot_first(db,j):
        barrier.wait(timeout=10)
        return original(db,j)
    monkeypatch.setattr(recovery,'observe',both_read_snapshot_first)
    class EndPoll(BaseException):pass
    def sleep(_):raise EndPoll()
    env.engine.sleep=sleep
    def worker(_):
        try:env.engine.n_monitor({'job_id':jid})
        except EndPoll:return
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(worker,range(2)))
    assert len([e for e in env.db.events(jid) if e['kind']=='herdr_monitor_invalid'])==1
