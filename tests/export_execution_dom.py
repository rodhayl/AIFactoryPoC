"""Generate real HTTP responses from ephemeral fixtures for offline DOM QA."""
from pathlib import Path
import sys, tempfile, json
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from starlette.testclient import TestClient
from test_orchestrator import env, submit
from test_reviews import evidence, configured, run, obs, response
from test_workspace import InertDispatcher, schedule, job, HDR
from orchestrator.web import create_app


def main():
    out=Path(sys.argv[1]);out.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='ux-dom-') as temp, pytest.MonkeyPatch.context() as patch:
        state=env.__wrapped__(Path(temp),patch)
        jid,_=submit(state);evidence(state,jid)
        state.db.update_job(jid,title='Preparar informe de costes',output_text='Informe sintético listo. Total de ejemplo: 150 €.',output_at=1794488400)
        state.db.set_intent(jid,'send_prompt','done',{'final_output_capture':{'state':'settled','checked_at':1794488400}})
        store,reviewer=configured(state,Path(temp),lambda *args:response('met','met'),True)
        run(reviewer,jid,'jev',obs('unknown','unknown'))
        pending=job(state,'pending',status='queued',title='Preparar resumen semanal');state.db.set_paused(True,'synthetic')
        blocked=job(state,'blocked',status='needs_decision',title='Conciliar envío',decision_json=json.dumps({'kind':'uncertain_send','question':'No se ha confirmado si llegó el encargo.','choices':['recheck','confirm_sent','resend','cancel'],'interrupt_id':'synthetic'}))
        sched=schedule(state,active=False,title='Informe recurrente de ejemplo')
        dispatcher=InertDispatcher()
        c=TestClient(create_app(state.cfg,state.db,dispatcher,state.herdr,b'q'*32,reviewer=reviewer),client=('127.0.0.1',8000))
        routes={'done':f'/jobs/{jid}','review':f'/jobs/{jid}/reviews','task':f'/tasks/{state.db.job(jid)["task_id"]}','queued':f'/jobs/{pending["id"]}','decision':f'/jobs/{blocked["id"]}','schedule':f'/schedules/{sched["id"]}'}
        before=(list(state.db.conn().iterdump()),list(store.conn().iterdump()))
        for name,url in routes.items():
            r=c.get(url,headers=HDR);assert r.status_code==200
            (out/f'{name}.html').write_text(r.text)
        (out/'routes.json').write_text(json.dumps(routes))
        assert before==(list(state.db.conn().iterdump()),list(store.conn().iterdump()))
        assert not dispatcher.wakes and not dispatcher.launches and not state.herdr.prompts


if __name__=='__main__':main()
