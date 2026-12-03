"""Export actual rendered fixture pages. No network, agents or provider calls."""
from pathlib import Path
import sys, tempfile, json, shutil
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from test_orchestrator import env
from test_workspace import HDR
from test_history_resolution import remote_case

out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix='aio-history-dom-') as temp, pytest.MonkeyPatch.context() as patch:
    state = env.__wrapped__(Path(temp), patch)
    c, manager, transport, dispatch, queued, remote, record = remote_case(state, 'partial')
    before, calls = list(state.db.conn().iterdump()), len(transport.calls)
    for name, path in [('board','/tasks'), ('remote','/machines/vm/jobs'), ('home','/'), ('evidence','/evidence')]:
        response = c.get(path, headers=HDR); assert response.status_code == 200
        (out/(name+'.html')).write_text(response.text)
    assert list(state.db.conn().iterdump()) == before and len(transport.calls) == calls
shutil.copytree(Path(__file__).resolve().parents[1]/'orchestrator/static', out/'static', dirs_exist_ok=True)
print(out)
