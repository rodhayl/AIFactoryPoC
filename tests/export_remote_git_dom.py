"""Synthetic Git GUI fixtures only; no Git/network/agents."""
from pathlib import Path
import sys,tempfile
import pytest
from test_orchestrator import env
from test_remote_git_settings import gui,form
from test_workspace import HDR

out=Path(sys.argv[1]);out.mkdir(parents=True,exist_ok=True)
with tempfile.TemporaryDirectory() as temporary,pytest.MonkeyPatch.context() as patch:
    e=env.__wrapped__(Path(temporary),patch);_,c=gui.__wrapped__(e)
    pages={'new':c.get('/bridges/git/new',headers=HDR)}
    raw=dict(project_id='sampleproject',path=str(e.cfg.data_dir/'mirror'),remote='origin',remote_url='https://github.com/owner/private.git',
        branch='coordination/requests',control_path='requests.json',results_branch='work/results',results_dir='results',
        machine_id='vm102',agent_id='codex',thread_id='existing-thread',baseline_commit='a'*40,scope='application_tests',poll_seconds='60',stop_path='')
    response=c.post('/bridges/git/new',headers=HDR,data={**form(c),**raw,'confirm_scope':'yes'},follow_redirects=False)
    assert response.status_code==303
    pages.update(edit=c.get('/bridges/git/sampleproject/edit',headers=HDR),channel=c.get('/bridges',headers=HDR))
    for name,response in pages.items():
        assert response.status_code==200
        (out/(name+'.html')).write_text(response.text)
    assert not e.db.jobs() and not e.herdr.prompts
