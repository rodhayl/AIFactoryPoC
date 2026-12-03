"""Independent assembled F4.1 + F1C checks, local/inert only."""
import json
import socket
from urllib.parse import urlsplit
import pytest
from test_workspace import env, job, client, HDR, AT
from test_local_acceptance import new, success, decide
from orchestrator import operational_diagnostics as diag


def test_diagnostics_follows_current_local_acceptance_and_invalidates_after_change(env):
    parent = new(env.db)
    success(env.db, parent)
    child = job(env, 'diagnostic-dependent')
    env.db.conn().execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=?',
                          (json.dumps([env.db.job(parent)['task_id']]), child['task_id']))
    pending = diag.trace(env.db, parent, at=AT)
    assert pending['job']['acceptance']['state'] == 'pending'
    assert pending['job']['steps'][0]['code'] == 'acceptance'
    assert diag.trace(env.db, child['id'], at=AT)['job']['dependencies'][0]['satisfied'] is False
    decide(env.db, parent)
    assert diag.trace(env.db, child['id'], at=AT)['job']['dependencies'][0]['satisfied'] is True
    env.db.update_job(parent, output_text='new output evidence')
    before = list(env.db.conn().iterdump())
    view = diag.trace(env.db, child['id'], at=AT)
    assert view['job']['dependencies'][0]['satisfied'] is False
    assert 'dependencies' in [x['code'] for x in view['job']['steps']]
    assert diag.trace(env.db, parent, at=AT)['job']['acceptance']['state'] == 'stale'
    assert list(env.db.conn().iterdump()) == before


def test_reading_terminal_uncertainty_repeatedly_never_makes_it_resendable(env, monkeypatch):
    q = job(env, 'terminal-uncertain', status='succeeded')
    env.db.set_intent(q['id'], 'send_prompt', 'uncertain', {'secret': 'SECRET-READ-CANARY'})
    env.db.event(q['id'], 'engine_error', 'TimeoutError: SECRET-READ-CANARY')
    env.db.event(q['id'], 'SECRET-READ-CANARY', 'SECRET-READ-CANARY')
    c, dispatch = client(env)
    before = list(env.db.conn().iterdump())
    def deny(*a, **kw):
        raise AssertionError('diagnostics performed external work')
    for name in ('agent_get', 'agent_list', 'agent_prompt', 'agent_read'):
        monkeypatch.setattr(env.herdr, name, deny)
    monkeypatch.setattr(socket.socket, 'connect', deny)
    for _ in range(3):
        for path in ('/operation', '/diagnostics/jobs/'+q['id'], '/api/diagnostics/jobs/'+q['id']):
            response = c.get(path, headers=HDR)
            assert response.status_code == 200
            assert 'SECRET-READ-CANARY' not in response.text
        data = c.get('/api/diagnostics/jobs/'+q['id'], headers=HDR).json()
        assert data['job']['steps'][0]['code'] == 'inconsistent_send'
        assert 'sin repetir' in data['job']['steps'][0]['next_step']
    assert list(env.db.conn().iterdump()) == before
    assert dispatch.wakes == 0 and dispatch.launches == [] and env.herdr.prompts == []


def test_remote_queue_next_step_has_real_route_and_never_uses_local_herdr(env):
    q = job(env, 'remote-routing', target_json=json.dumps({'mode': 'remote_machine', 'machine_id': 'missing', 'dispatch_id': 'missing'}))
    data = diag.trace(env.db, q['id'], at=AT)
    step = next(x for x in data['job']['steps'] if x['code'] == 'remote_queue')
    assert step['href'] == '/machines'
    c, dispatch = client(env)
    assert any(getattr(route, 'path', None) == step['href'] for route in c.app.routes)
    assert 'no uses Herdr local' in step['next_step']
    assert dispatch.wakes == 0 and env.herdr.prompts == []
