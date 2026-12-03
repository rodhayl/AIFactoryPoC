"""Independent G4 edge probes. Only disposable stores and inert ASGI transport."""
import json
import pytest
from test_orchestrator import env
from test_remote_gui_parity import setup, received
from test_workspace import HDR


def db_state(env, manager):
    with manager.store.connect() as conn:
        remote = list(conn.iterdump())
    with manager._closures()._connection() as conn:
        closures = list(conn.iterdump())
    return list(env.db.conn().iterdump()), remote, closures


@pytest.mark.parametrize('value', [1e300, 'not-a-date'])
def test_queued_timestamp_does_not_hide_healthy_dispatched_job(env, value):
    c, m, t, d, q = setup(env)
    remote = received(env, m, q)
    payload = dict(project_id='demo', agent_id='a1', thread_id='thread-existing',
                   title='Unreadable queued timestamp', instructions='Synthetic only', criteria=['Read isolation'], dependencies=[])
    bad = m.enqueue('vm', payload, 'timestamp-probe-other-queue', 'qa')
    with env.db.tx() as conn:
        conn.execute('UPDATE jobs SET updated_at=? WHERE id=?', (value, bad['primary_job_id']))
    assert env.db.job(bad['primary_job_id'])['updated_at'] == value
    before, calls = db_state(env, m), len(t.calls)
    try:
        page = c.get('/machines/vm/jobs', headers=HDR)
    except Exception as exc:
        pytest.fail(f'Per-record queue timestamp escaped to HTTP route: {type(exc).__name__}: {exc}')
    assert page.status_code == 200
    assert 'Retained instructions' in page.text
    assert 'Registro no interpretable' in page.text
    assert db_state(env, m) == before and len(t.calls) == calls
    assert not d.launches and not env.herdr.prompts


def test_finite_but_unrenderable_remote_timestamp_is_record_local(env):
    c, m, t, d, q = setup(env)
    remote = received(env, m, q)
    with m.store.connect() as conn:
        value = m.store.job(remote['id'], conn)
        value['updated_at'] = 1e300
        m.store.put_job(value, conn)
    before, calls = db_state(env, m), len(t.calls)
    try:
        page = c.get('/machines/vm/jobs', headers=HDR)
    except Exception as exc:
        pytest.fail(f'Finite timestamp escaped to HTTP route: {type(exc).__name__}: {exc}')
    assert page.status_code == 200
    assert 'Registro no interpretable' in page.text
    assert db_state(env, m) == before and len(t.calls) == calls
    assert not d.launches and not env.herdr.prompts


def test_accepted_closure_timestamp_remains_record_local(env):
    c, m, t, d, q = setup(env)
    remote = received(env, m, q)
    closure = m._closures().get(remote['id'])
    m.accept_job('vm', remote['id'], closure['revision'], 'qa', 'Synthetic review')
    with m._closures()._connection() as conn:
        conn.execute("UPDATE remote_closures SET accepted_at='not-a-date' WHERE dispatch_id=?", (remote['id'],))
        conn.commit()
    before, calls = db_state(env, m), len(t.calls)
    try:
        page = c.get('/machines/vm/jobs', headers=HDR)
    except Exception as exc:
        pytest.fail(f'Closure timestamp escaped to HTTP route: {type(exc).__name__}: {exc}')
    assert page.status_code == 200
    assert db_state(env, m) == before and len(t.calls) == calls
    assert not d.launches and not env.herdr.prompts
