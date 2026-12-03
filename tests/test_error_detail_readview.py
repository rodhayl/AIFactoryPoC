"""Reproduce the existing recovery-diagnostic link failing on retained metadata."""
import pytest
from starlette.testclient import TestClient
from orchestrator.web import create_app
from test_orchestrator import env
from test_workspace import job,HDR,InertDispatcher

@pytest.mark.parametrize('field',['target','intent'])
def test_error_owner_detail_remains_available(env,field):
    j=job(env,'corrupt',status='error')
    if field=='target':
        env.db.update_job(j['id'],target_json='{PRIVATE_DIAGNOSTIC_MARKER')
    else:
        env.db.conn().execute("UPDATE intents SET detail_json=? WHERE job_id=? AND kind='send_prompt'", ('{PRIVATE_DIAGNOSTIC_MARKER',j['id']))
    app=create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b'q'*32)
    c=TestClient(app,client=('127.0.0.1',5000),raise_server_exceptions=False)
    before=list(env.db.conn().iterdump())
    diag=c.get('/diagnostics/jobs/'+j['id'],headers=HDR)
    assert diag.status_code==200
    page=c.get('/jobs/'+j['id'],headers=HDR)
    assert page.status_code==200
    assert 'PRIVATE_DIAGNOSTIC_MARKER' not in page.text
    assert list(env.db.conn().iterdump())==before

from orchestrator import execution_projection, wait_explanation
import json

RAW = ['[]', 'null', 'true', '7', '"PRIVATE_DIAGNOSTIC_MARKER"', '{PRIVATE_DIAGNOSTIC_MARKER', b'\xffPRIVATE_DIAGNOSTIC_MARKER']

@pytest.mark.parametrize('raw', RAW)
@pytest.mark.parametrize('field', ['target', 'intent'])
def test_unreadable_metadata_stays_read_only_and_never_becomes_managed(env, raw, field):
    j = job(env, 'corrupt')
    assert env.db.reserve_next() == j['id']
    env.db.update_job(j['id'], status='error')
    if field == 'target':
        env.db.update_job(j['id'], target_json=raw)
    else:
        env.db.conn().execute("UPDATE intents SET detail_json=? WHERE job_id=? AND kind='send_prompt'", (raw, j['id']))
    d = InertDispatcher()
    c = TestClient(create_app(env.cfg, env.db, d, env.herdr, b'q' * 32), client=('127.0.0.1', 5000))
    original = list(env.db.conn().iterdump())
    response = c.get('/jobs/' + j['id'], headers=HDR)
    assert response.status_code == 200
    assert 'Metadatos de ejecución no interpretables' in response.text
    assert 'PRIVATE_DIAGNOSTIC_MARKER' not in response.text
    assert 'action="/jobs/' + j['id'] + '/recover"' not in response.text
    assert 'Registro de envíos y referencias Herdr' in response.text
    assert 'Historial' in response.text and 'Reservas registradas' in response.text
    assert list(env.db.conn().iterdump()) == original
    assert not d.launches and not d.wakes and not env.herdr.prompts
    if field == 'target':
        assert 'Destino no interpretable; no se elige otro' in response.text
        view = wait_explanation.explain(env.db, j['id'])
        assert view['target'] == {'mode': 'unknown'} and view['target_unknown'] is True
        assert len(view['reservations']) == 3
        assert all(r['job_id'] == j['id'] for r in view['reservations'])


def test_unknown_target_does_not_infer_other_owners_or_queue_readiness(env):
    first = job(env, 'first')
    assert env.db.reserve_next() == first['id']
    second = job(env, 'second', target_json='[]')
    before = list(env.db.conn().iterdump())
    view = wait_explanation.explain(env.db, second['id'])
    assert view['target_unknown'] is True and view['reservations'] == []
    assert 'target_unknown' in [r['code'] for r in view['reasons']]
    assert 'queue_ready' not in [r['code'] for r in view['reasons']]
    assert list(env.db.conn().iterdump()) == before


@pytest.mark.parametrize('status', ['queued', 'needs_decision', 'control_uncertain'])
def test_invalid_metadata_exposes_no_mutating_forms_but_keeps_history(env, status):
    j = job(env, 'broken', status=status,
        decision_json=json.dumps({'kind':'uncertain_send','interrupt_id':'saved','question':'Saved question','choices':['resend']}))
    env.db.conn().execute("UPDATE intents SET detail_json='[]' WHERE job_id=? AND kind='send_prompt'", (j['id'],))
    if status == 'control_uncertain':
        env.db.update_job(j['id'], target_json='{"mode":"control"}')
    d = InertDispatcher()
    c = TestClient(create_app(env.cfg, env.db, d, env.herdr, b'q' * 32), client=('127.0.0.1', 5000))
    before = list(env.db.conn().iterdump())
    response = c.get('/jobs/' + j['id'], headers=HDR)
    assert response.status_code == 200
    assert '<form method="post" action="/jobs/' + j['id'] + '/' not in response.text
    assert 'esta ficha sólo permite consultar' in response.text
    assert list(env.db.conn().iterdump()) == before


def test_valid_and_absent_legacy_metadata_keep_the_original_form(env):
    from orchestrator.dispatcher import Dispatcher
    j = job(env, 'healthy')
    assert env.db.reserve_next() == j['id']
    env.db.update_job(j['id'], status='error', target_json=None)
    c = TestClient(create_app(env.cfg, env.db, Dispatcher(env.db, env.engine, 1), env.herdr, b'q' * 32), client=('127.0.0.1', 5000))
    before = list(env.db.conn().iterdump())
    response = c.get('/jobs/' + j['id'], headers=HDR)
    assert response.status_code == 200
    assert 'action="/jobs/' + j['id'] + '/recover"' in response.text
    assert 'Metadatos de ejecución no interpretables' not in response.text
    assert list(env.db.conn().iterdump()) == before
    assert execution_projection.read_target(None) == ({'mode': 'managed'}, False)
    assert execution_projection.read_target('') == ({'mode': 'managed'}, False)
    assert execution_projection.read_target(b'') == ({'mode': 'unknown'}, True)
    assert execution_projection.read_target('{"mode":[]}') == ({'mode': 'unknown'}, True)
    assert execution_projection.read_target('{"mode":"unknown-provider"}') == ({'mode': 'unknown'}, True)


def test_remote_redirect_and_private_access_guards_unchanged(env):
    j = job(env, 'remote', target_json='{"mode":"remote_machine","machine_id":"native-existing"}')
    env.db.conn().execute("UPDATE intents SET detail_json='[]' WHERE job_id=? AND kind='send_prompt'", (j['id'],))
    d = InertDispatcher()
    c = TestClient(create_app(env.cfg, env.db, d, env.herdr, b'q' * 32), client=('127.0.0.1', 5000))
    before = list(env.db.conn().iterdump())
    response = c.get('/jobs/' + j['id'], headers=HDR, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers['location'].startswith('/machines/native-existing/jobs')
    assert c.get('/jobs/' + j['id']).status_code == 403
    assert list(env.db.conn().iterdump()) == before


@pytest.mark.parametrize('missing', ['project', 'agent'])
def test_retained_identity_without_current_config_has_no_fabricated_herdr_command(env, missing):
    j = job(env, 'retained-context', status='blocked')
    field = 'project_id' if missing == 'project' else 'agent_id'
    env.db.update_job(j['id'], **{field: 'original-unconfigured-owner'},
        target_json='{bad', blocked_reason='Original permission question')
    d = InertDispatcher()
    c = TestClient(create_app(env.cfg, env.db, d, env.herdr, b'q' * 32), client=('127.0.0.1', 5000))
    before = list(env.db.conn().iterdump())
    response = c.get('/jobs/' + j['id'], headers=HDR)
    assert response.status_code == 200
    assert 'Original permission question' in response.text
    assert 'original-unconfigured-owner' in response.text
    assert 'herdr agent attach' not in response.text
    assert 'Propietario CONTROL existente' not in response.text
    assert '<form method="post" action="/jobs/' + j['id'] + '/' not in response.text
    assert list(env.db.conn().iterdump()) == before
    assert not d.launches and not d.wakes and not env.herdr.prompts


@pytest.mark.parametrize('variant', ['first_use', 'bound', 'wrong_machine', 'wrong_session', 'broken_intent'])
def test_supervised_acp_ticket_uses_only_correlated_metadata(env, variant):
    from orchestrator.goals import Goals
    from test_supervised_goals import qargs

    d = InertDispatcher()
    client = TestClient(create_app(env.cfg, env.db, d, env.herdr, b'q' * 32), client=('127.0.0.1', 5000))
    session = 'existing' if variant in ('bound', 'wrong_session') else ''
    goal = Goals(env.db).draft(**qargs(session=session))
    target = dict(mode='goal_acp', goal=goal, machine='m1', session=session)
    if variant == 'wrong_machine':
        target['machine'] = 'different'
    elif variant == 'wrong_session':
        target['session'] = 'different'
    j = job(env, 'acp', agent='agy7', status='uncertain', target_json=json.dumps(target))
    with env.db.tx() as conn:
        conn.execute("INSERT INTO goal_items(goal,name,state,task,job,attempt) VALUES(?,'T1','running',?,?,1)",
                     (goal, j['task_id'], j['id']))
        conn.execute("INSERT INTO goal_attempts VALUES(?,'T1',?,'')", (goal,j['id']))
        if variant == 'broken_intent':
            conn.execute("UPDATE intents SET detail_json='[]' WHERE job_id=? AND kind='send_prompt'", (j['id'],))
    before = list(env.db.conn().iterdump())
    for _ in range(2):
        response = client.get('/jobs/' + j['id'], headers=HDR)
        assert response.status_code == 200
        if variant in ('first_use', 'bound'):
            assert f'/goals/{goal}#goal-item-T1' in response.text
            assert 'Metadatos de ejecución no interpretables' not in response.text
            assert ('Falta el ID que debía devolver el proveedor' if not session else 'La sesión está vinculada') in response.text
        else:
            assert 'Metadatos de ejecución no interpretables' in response.text
        assert 'action="/jobs/' + j['id'] + '/recover"' not in response.text
    assert list(env.db.conn().iterdump()) == before
    assert not d.launches and not d.wakes and not env.herdr.prompts
