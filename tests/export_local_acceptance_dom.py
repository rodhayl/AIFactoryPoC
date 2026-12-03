"""Synthetic real HTTP fixtures. No dispatch, provider or live project access."""
import sys
import tempfile
from pathlib import Path
import pytest
root, out = map(Path, sys.argv[1:3])
sys.path[:0] = [str(root), str(root/'tests')]
from test_orchestrator import env
from test_workspace import client, HDR
from test_windows_report_regressions import draft
from test_local_acceptance import new, success, decide
out.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix='local-acceptance-dom-') as d, pytest.MonkeyPatch.context() as patch:
    state = env.__wrapped__(Path(d), patch)
    c, dispatch = client(state)
    fields = {**draft(c), 'acceptance_required': '1'}
    pages = {'new':c.get('/schedules/new', headers=HDR),
             'returned':c.post('/schedules/form', headers=HDR, data=fields),
             'preview':c.post('/schedules/preview', headers=HDR, data=fields)}
    jid=new(state.db); success(state.db,jid)
    pages['pending']=c.get('/jobs/'+jid,headers=HDR)
    decide(state.db,jid,note='Comprobado <script>alert(1)</script> sin ejecutarlo')
    pages['accepted']=c.get('/jobs/'+jid,headers=HDR)
    state.db.update_job(jid,output_text='Nueva evidencia no aceptada')
    pages['stale']=c.get('/jobs/'+jid,headers=HDR)
    for name,response in pages.items():
        assert response.status_code==200,(name,response.status_code)
        (out/(name+'.html')).write_text(response.text)
    assert dispatch.wakes==0 and not dispatch.launches and not state.herdr.prompts
