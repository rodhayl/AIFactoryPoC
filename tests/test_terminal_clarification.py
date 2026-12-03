"""Terminal factual-wait reconciliation: real retained files/SQLite, no sends."""
import hashlib
import json
import fcntl

import pytest

from orchestrator import clarification_io as ci, backup
from orchestrator.terminal_clarification import record_terminal_absence, answer_drained
from orchestrator.native_binding_migration import record_handover, HandoverError
from test_clarification_io import pending, answer, ANSWER_ID
from test_remote_bridge import local, setup


def arrange(local, monkeypatch):
    svc,adapter,owner,p,db = local
    job,path,q = pending(local)
    original = adapter.answer_clarification
    monkeypatch.setattr(adapter,'answer_clarification',lambda *a,**k: (_ for _ in ()).throw(OSError('inert pre-deposit failure')))
    assert svc.handle(answer(q))['result']['answer_state'] == 'UNCERTAIN'
    monkeypatch.setattr(adapter,'answer_clarification',original)
    db.update_job(job['id'],status='failed')
    svc.journal.finish('cmd1','RECONCILED',{'technical_status':'failed','has_more':False,
                       'summary':'Retained partial result','acceptance':'NOT_REVIEWED'})
    lock = db.path.parent/'orchestrator.lock'
    lock.touch(mode=0o600)
    return job,path,q,lock


def close(local,path,lock):
    return record_terminal_absence(local[0].journal,ANSWER_ID,path,controller_lock=lock,
               observed_at='2026-11-16T16:00:00+00:00',operator='fixture-owner')


def drained(local):
    journal = local[0].journal
    with journal.connection() as c:
        a = dict(c.execute('SELECT * FROM clarification_answers WHERE answer_id=?',(ANSWER_ID,)).fetchone())
        command = dict(c.execute('SELECT * FROM commands WHERE command_id=?',(a['dispatch_id'],)).fetchone())
        return answer_drained(c,command,a)


def test_terminal_absence_preserves_uncertain_answer_and_original_command(local,monkeypatch):
    job,path,q,lock = arrange(local,monkeypatch)
    journal = local[0].journal
    before = ci.journal_get(journal,ANSWER_ID); command = journal.lookup('cmd1')
    assert not drained(local)
    record = close(local,path,lock)
    assert record['delivery']=='UNKNOWN' and record['consumption']=='NOT_PROVEN'
    assert record['closure']=='TERMINAL_WITHOUT_DELIVERY_PROOF'
    assert ci.journal_get(journal,ANSWER_ID)==before and journal.lookup('cmd1')==command
    assert drained(local) and close(local,path,lock)==record
    assert not list(path.parent.glob('*.answer.json')) and not list(path.parent.glob('*.read.json'))
    assert len(local[2].prompts)==1
    with pytest.raises(ci.ClarificationError): ci.consume(path,q['question_id'])


@pytest.mark.parametrize('change',['job-running','job-cancelled','job-identity','command-running','binding','question','db-identity','active-lock','wrong-lock','owner-identity','agent-identity','command-fingerprint','terminal-mismatch','delivered'])
def test_cannot_close_uncertain_wait_without_exact_terminal_absence(local,monkeypatch,change):
    job,path,q,lock = arrange(local,monkeypatch);svc,adapter,owner,p,db=local
    stream=None
    if change=='job-running':db.update_job(job['id'],status='running')
    elif change=='job-cancelled':db.update_job(job['id'],status='cancelled')
    elif change=='job-identity':db.update_job(job['id'],nonce='different')
    elif change=='command-running':svc.journal.finish('cmd1','DELIVERED',{'technical_status':'running'})
    elif change=='binding':
        with svc.journal.connection() as c:c.execute('UPDATE clarification_answers SET binding_hash=?',('f'*64,))
    elif change=='question':
        with svc.journal.connection() as c:c.execute('UPDATE clarification_answers SET question_sha256=?',('f'*64,))
    elif change=='db-identity':
        ctx=ci._read(path);ctx['db_identity'][1]+=1;path.write_bytes(ci.canonical(ctx))
    elif change=='active-lock':
        stream=lock.open('rb');fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
    elif change=='wrong-lock':
        lock=lock.parent/'other.lock';lock.touch()
    elif change=='owner-identity':
        with svc.journal.connection() as c:
            c.execute("UPDATE owner SET value=? WHERE key='identity'",(json.dumps({'machine_id':'other','authority_id':'central'}),))
    elif change=='agent-identity':
        with svc.journal.connection() as c:
            req=json.loads(c.execute('SELECT request_json FROM commands').fetchone()[0]);req['agent_id']='other'
            c.execute('UPDATE commands SET request_json=?',(json.dumps(req),))
    elif change=='command-fingerprint':
        with svc.journal.connection() as c:c.execute('UPDATE commands SET fingerprint=?',('0'*64,))
    elif change=='terminal-mismatch':db.update_job(job['id'],status='succeeded')
    else:
        db.update_job(job['id'],status='running')
        ci.deposit(path,ci.load_context(path),answer(q)['payload'])
        db.update_job(job['id'],status='failed')
    try:
        with pytest.raises((ci.ClarificationError,backup.BackupError)):close(local,path,lock)
        assert not drained(local)
    finally:
        if stream:stream.close()


@pytest.mark.parametrize('change',['answer','command','audit','owner'])
def test_stale_closure_is_not_a_permanent_bypass(local,monkeypatch,change):
    _,path,_,lock=arrange(local,monkeypatch);close(local,path,lock)
    with local[0].journal.connection() as c:
        if change=='answer':c.execute('UPDATE clarification_answers SET fingerprint=?',('1'*64,))
        elif change=='command':c.execute("UPDATE commands SET result_json='{}'")
        elif change=='audit':c.execute("UPDATE terminal_clarification_closures SET record_json='{}'")
        else:c.execute("UPDATE owner SET value='different' WHERE key='journal_id'")
    assert not drained(local)


def test_handover_accepts_only_audited_terminal_absence(local,monkeypatch):
    _,path,_,lock=arrange(local,monkeypatch)
    journal=local[0].journal;command=journal.lookup('cmd1');req=json.loads(command['request_json'])
    old={k:req[k] for k in ('project_id','agent_id','thread_id')}
    old.update(project_path=str(local[3].path),binding_hash=command['binding_hash'])
    new={**old,'binding_hash':'f'*64}
    observed={'observed_at':'2026-11-16T16:00:00+00:00','owner':'fixture',
              'native_identity':{'thread_id':req['thread_id'],'cwd':str(local[3].path),
                                 'endpoint':'unix:///tmp/inert.sock','agent_status':'idle'}}
    with pytest.raises(HandoverError):record_handover(journal,old,new,observed)
    close(local,path,lock)
    record_handover(journal,old,new,observed)
    assert ci.journal_get(journal,ANSWER_ID)['state']=='UNCERTAIN'
