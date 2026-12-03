"""Inspect ONE rejected ACP dispatch. No turn, prompt, session creation, resume or login."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys
import time

def inspect(journal,command,backend,connect,*,deadline_seconds):
    db=sqlite3.connect(Path(journal).resolve(strict=True).as_uri()+'?mode=ro',uri=True)
    db.row_factory=sqlite3.Row
    try:
        row=db.execute('SELECT command_id,state,launcher,session,cwd,result_json FROM acp_executions WHERE command_id=?',(command,)).fetchone()
        if not row or row['state']!='PRE_SEND_REJECTED':
            return {'status':'not_a_proven_pre_send_rejection','probe_attempted':False}
        other=db.execute("""SELECT 1 FROM acp_executions WHERE session=? AND command_id!=? AND state IN ('IN_FLIGHT','WRITTEN','OBSERVED','UNCERTAIN') LIMIT 1""",(row['session'],command)).fetchone()
        reason=json.loads(row['result_json'] or '{}').get('reason')
        out={'original_state':row['state'],'journal_has_reason':bool(reason),'probe_attempted':False}
        if other:return dict(out,status='overlapping_or_uncertain_work')
        if not backend:return dict(out,status='journal_only')
        # Only the application's checked launcher/cwd/session may be used, never a CLI-supplied command.
        stage='launcher';out['probe_attempted']=True
        try:
            with connect(row['launcher'],row['cwd'],row['session']) as client:
                exchange=client.exchange
                def read_exchange(rid,method,params,deadline):
                    nonlocal stage
                    if method not in ('initialize','session/list'):
                        raise RuntimeError('non-read method refused')
                    stage=method
                    return exchange(rid,method,params,deadline)
                client.exchange=read_exchange
                method=client.verify_session(row['cwd'],time.monotonic()+deadline_seconds)
                if method not in ('session/resume','session/load'):raise ValueError('unknown resume method')
            return dict(out,status='inventory_matches_now',last_phase=stage,**{'resume_or_load_tested':False,'prompt_sent':False})
        except Exception as e:
            # The native exception class sometimes has a controlled code; never export stderr,
            # message text, profile names, paths, credentials or session identifiers.
            code=getattr(e,'code',None);code=code if code in {'acp_unavailable','acp_auth_required','acp_launcher_unavailable','acp_session_unverified'} else None
            return dict(out,status='probe_failed_now',phase=stage,code=code,exception_type=type(e).__name__,errno=e.errno if isinstance(e,OSError) else None,prompt_sent=False)
    finally:db.close()

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--journal',required=True);ap.add_argument('--command-id',required=True)
    ap.add_argument('--check-current-inventory',action='store_true',help='Starts the configured ACP process, permits initialize/session-list only.')
    a=ap.parse_args(); sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    from orchestrator.acp_executor import acp_process,START_TIMEOUT
    result=inspect(a.journal,a.command_id,a.check_current_inventory,acp_process,deadline_seconds=START_TIMEOUT)
    print(json.dumps(result,ensure_ascii=False))
if __name__=='__main__':main()
