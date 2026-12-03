"""Export HTTP fixtures with an inert dispatcher and synthetic local state only."""
import sys
import tempfile
from pathlib import Path

import pytest

root, out = map(Path, sys.argv[1:3])
sys.path[:0] = [str(root), str(root/'tests')]
from test_orchestrator import env
from test_workspace import client, job, HDR, AT
out.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix='diagnostics-dom-') as d, pytest.MonkeyPatch.context() as patch:
    state = env.__wrapped__(Path(d), patch)
    owner = job(state, 'owner', status='running', created_at=AT-7200, sent_at=AT-7000)
    job(state, 'waiting', created_at=AT-3600)
    error = job(state, 'error', status='error', created_at=AT-4000, sent_at=AT-3900)
    state.db.event(error['id'], 'engine_error', 'TimeoutError: private endpoint and secret must not leak')
    state.db.event(error['id'], 'engine_error', 'TimeoutError: another private error')
    state.db.event(error['id'], 'recovery', 'Private recovery details')
    job(state, 'uncertain', status='uncertain', created_at=AT-4000)
    state.db.conn().execute('INSERT INTO reservations VALUES (?,?,?)', ('agent:a1', owner['id'], AT-7000))
    c, dispatch = client(state)
    for name, path in [('operation', '/operation'), ('trace', '/diagnostics/jobs/'+error['id'])]:
        response = c.get(path, headers=HDR)
        assert response.status_code == 200
        html = response.text.replace('href="/static/', 'href="'+(root/'orchestrator/static').as_uri()+'/')
        html = html.replace('src="/static/', 'src="'+(root/'orchestrator/static').as_uri()+'/')
        assert 'private endpoint' not in html
        (out/(name+'.html')).write_text(html)
    assert dispatch.wakes == 0 and not dispatch.launches and not state.herdr.prompts
