"""Inert HTTP export of retained receipt/decision projection."""
from pathlib import Path
import json,sys,tempfile
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from test_orchestrator import env
from test_workspace import client,HDR,job,schedule,AT
from orchestrator import scheduling

def main():
    out=Path(sys.argv[1]);out.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='aio-execution-readview-') as d,pytest.MonkeyPatch.context() as patch:
        state=env.__wrapped__(Path(d),patch)
        receipt=job(state,'badreceipt',status='succeeded',result_json='[]')
        decision=job(state,'baddecision',status='needs_decision',decision_json='null')
        healthy=job(state,'healthy',title='Healthy fixture')
        sch=schedule(state);scheduling.Scheduler(state.db).tick(AT+3600)
        occurrence=state.db.one('SELECT * FROM occurrences WHERE schedule_id=?',(sch['id'],))
        state.db.update_job(occurrence['job_id'],status='succeeded',result_json='{PRIVATE_EXECUTION_MARKER')
        c,dispatch=client(state);before=list(state.db.conn().iterdump())
        pages={'board':'/tasks','receipt':f"/jobs/{receipt['id']}",'decision':f"/jobs/{decision['id']}",
               'task':f"/tasks/{receipt['task_id']}",'schedule':f"/schedules/{sch['id']}"}
        for name,path in pages.items():
            response=c.get(path,headers=HDR);assert response.status_code==200
            (out/(name+'.html')).write_text(response.text)
        assert list(state.db.conn().iterdump())==before and not dispatch.wakes and not state.herdr.prompts
        (out/'identity.json').write_text(json.dumps({'receipt':receipt['id'],'decision':decision['id'],'pages':pages}))

if __name__=='__main__':main()
