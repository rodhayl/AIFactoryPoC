"""GUI parity: remote-only scope/priority and corrupt-record isolation, inert ASGI+SQLite."""
import json
import sqlite3
from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from orchestrator.web import create_app
from orchestrator.remote_machines import RemoteMachineManager
from orchestrator import workspace_scope
from test_orchestrator import env  # noqa: F401
from test_remote_web_service import BridgeFixture
from test_remote_web import Forms
from test_workspace import HDR, InertDispatcher


def setup(env, *, remote_only=True):
    cfg = replace(env.cfg, projects={}, agents={}) if remote_only else env.cfg
    pid, aid = ('remoteproject', 'remoteagent') if remote_only else ('demo', 'a1')
    transport, dispatcher = BridgeFixture(pid, aid), InertDispatcher()
    manager = RemoteMachineManager(cfg, transport=transport, secret_provider=lambda _: b'inert-test-key-never-real-123456789')
    app = create_app(cfg, env.db, dispatcher, env.herdr, b'q' * 32, remotes=manager)
    client = TestClient(app, client=('127.0.0.1', 5000), raise_server_exceptions=False)
    machine = manager.register({'id': 'vm', 'label': 'Remote-only fixture', 'address': 'vm.tailtest.ts.net',
                                'port': 9444, 'projects': [pid], 'agents': {pid: [aid]}}, 'register-fixture-123', 'qa')
    machine = manager.verify('vm', machine['revision'], 'qa', 'verify-fixture-123')
    manager.action('vm', 'activate', machine['revision'], 'activate-fixture-123', 'qa')
    payload = {'project_id': pid, 'agent_id': aid, 'thread_id': 'thread-existing', 'title': 'Healthy fixture job',
               'instructions': 'Synthetic only', 'criteria': ['Synthetic criterion'], 'dependencies': []}
    queued = manager.enqueue('vm', payload, 'enqueue-fixture-123', 'qa')
    return cfg, client, manager, transport, dispatcher, queued


def fields(response, action):
    return next(f["fields"] for f in Forms(response.text).forms if f["action"] == action)


def token(c):
    return next(f['fields']['csrf'] for f in Forms(c.get('/', headers=HDR).text).forms if 'csrf' in f['fields'])


def test_remote_scope_catalog_filters_diagnostics_and_exact_identity(env):
    cfg, c, manager, transport, dispatcher, queued = setup(env)
    before, calls = list(env.db.conn().iterdump()), len(transport.calls)
    for path in ('/tasks', '/projects', '/agents', '/evidence', '/agenda', '/operation?project=remoteproject'):
        response = c.get(path, headers=HDR)
        assert response.status_code == 200, (path, response.text)
        assert '<option value="remoteproject"' in response.text
    page = c.get('/tasks?project=remoteproject&agent=remoteagent', headers=HDR)
    assert 'Healthy fixture job' in page.text
    assert '<option value="remoteagent" selected' in page.text
    assert '/tasks/' + queued['identity']['task_id'] + '/priority' in page.text
    projects = c.get('/projects', headers=HDR).text
    assert 'Ejecutor externo' in projects and '/machines/vm/jobs' in projects
    assert '<code>None</code>' not in projects
    agents = c.get('/agents?project=remoteproject&agent=remoteagent', headers=HDR).text
    assert 'data-external-destination="vm:remoteproject:remoteagent"' in agents and 'thread-existing' in agents
    assert c.get('/operation?project=unknown', headers=HDR).status_code == 400
    assert list(env.db.conn().iterdump()) == before and len(transport.calls) == calls
    assert not dispatcher.launches and not env.herdr.prompts


def test_remote_priority_updates_only_queue_revision_with_csrf_and_cas(env):
    cfg, c, manager, transport, dispatcher, queued = setup(env)
    jid, tid = queued['primary_job_id'], queued['identity']['task_id']
    before = dict(env.db.job(jid)); calls = len(transport.calls)
    path = '/tasks/' + tid + '/priority'
    form = fields(c.get('/tasks?view=list&project=remoteproject', headers=HDR), path)
    bad = c.post(path, data={**form, 'csrf': 'bad', 'priority': '4'}, headers=HDR)
    assert bad.status_code == 403 and dict(env.db.job(jid)) == before
    result = c.post(path, data={**form, 'priority': '4'}, headers=HDR, follow_redirects=False)
    assert result.status_code == 303 and 'project=remoteproject' in result.headers['location']
    after = dict(env.db.job(jid))
    assert after['priority'] == 4 and after['task_revision'] == 2
    for key in ('id', 'task_id', 'nonce', 'target_json', 'instructions', 'criteria_json', 'status', 'sent_at', 'attempts'):
        assert after[key] == before[key], key
    assert c.post(path, data={**form, 'priority': '2'}, headers=HDR).status_code == 409
    assert dict(env.db.job(jid)) == after and len(transport.calls) == calls
    assert not dispatcher.launches and not env.herdr.prompts


@pytest.mark.parametrize('state', ['reserved', 'sending', 'running', 'uncertain'])
def test_remote_priority_does_not_touch_reserved_sent_or_uncertain_job(env, state):
    cfg, c, manager, transport, dispatcher, queued = setup(env)
    jid, tid = queued['primary_job_id'], queued['identity']['task_id']
    form = fields(c.get('/tasks', headers=HDR), '/tasks/' + tid + '/priority')
    env.db.update_job(jid, status=state)
    before = list(env.db.conn().iterdump())
    result = c.post('/tasks/' + tid + '/priority', data={**form, 'priority': '4'}, headers=HDR)
    assert result.status_code == 409 and list(env.db.conn().iterdump()) == before
    assert '/tasks/' + tid + '/priority' not in c.get('/tasks', headers=HDR).text


@pytest.mark.parametrize('change', ['scope', 'disabled', 'unknown_machine', 'wrong_thread', 'wrong_agent', 'duplicate_binding'])
def test_remote_priority_requires_current_exact_authorized_binding(env, change):
    cfg, c, manager, transport, dispatcher, queued = setup(env)
    jid, tid = queued['primary_job_id'], queued['identity']['task_id']
    path = '/tasks/' + tid + '/priority'
    form = fields(c.get('/tasks', headers=HDR), path)
    machine = manager.get_machine('vm')
    if change == 'scope':
        manager.configure('vm', {'projects': ['remoteproject'], 'agents': {'remoteproject': []}},
                          machine['revision'], 'qa', 'scope-change-key-123')
    elif change == 'disabled':
        manager.action('vm', 'disable', machine['revision'], 'disable-fixture-123', 'qa')
    elif change == 'duplicate_binding':
        with manager.store.connect() as con:
            raw = manager.store.machine('vm', con)
            agents = raw['capabilities']['remoteproject']['projects'][0]['agents']
            agents.append(dict(agents[0])); manager.store.put(raw, con)
    else:
        target = json.loads(env.db.task_revision(tid)['target_json'])
        target[{'unknown_machine': 'machine_id', 'wrong_thread': 'thread_id', 'wrong_agent': 'agent_id'}[change]] = 'unverified'
        with env.db.tx() as con:
            con.execute('UPDATE task_revisions SET target_json=? WHERE task_id=?', (json.dumps(target), tid))
    before = list(env.db.conn().iterdump())
    response = c.post(path, data={**form, 'priority': '4'}, headers=HDR)
    assert response.status_code == 403 and list(env.db.conn().iterdump()) == before
    assert path not in c.get('/tasks', headers=HDR).text


def test_remote_catalog_preserves_machine_identity_when_labels_and_ids_overlap(env):
    cfg, c, manager, transport, dispatcher, queued = setup(env)
    first = manager.get_machine('vm')
    second = {**first, 'id': 'other', 'label': first['label']}
    scope = workspace_scope.catalog(cfg, [first, second])
    assert len(scope['scope_projects']) == 1 and len(scope['scope_agents']) == 1
    assert {x['machine_id'] for x in scope['remote_agents']} == {'vm', 'other'}
    assert len(scope['scope_projects'][0]['machines']) == 2
    # No authority for a merely similar/missing machine even though labels match.
    target = json.loads(env.db.job(queued['primary_job_id'])['target_json'])
    target['machine_id'] = 'unknown'
    assert not workspace_scope.priority_allowed(cfg, 'remoteproject', 'remoteagent', target, scope['remote_agents'])


def dispatch(env, manager, queued):
    jid = env.db.reserve_next()
    assert jid == queued['primary_job_id']
    manager.dispatch_queued(jid)
    return manager.queued_remote_job('vm', jid)


@pytest.mark.parametrize('raw', ['{PRIVATE_SECRET_SENTINEL', '[]', 'null', '"PRIVATE_SECRET_SENTINEL"'])
def test_foreign_corrupt_queue_target_is_visible_without_losing_healthy_remote_job(env, raw):
    cfg, c, manager, transport, dispatcher, queued = setup(env, remote_only=False)
    healthy = dispatch(env, manager, queued)
    other, _ = env.db.create_job(dedup_key='other-fixture', project_id='other', agent_id='a1',
                                title='Foreign fixture', instructions='inert', criteria=['inert'], created_by='qa')
    env.db.update_job(other, target_json=raw)
    before, calls = list(env.db.conn().iterdump()), len(transport.calls)
    response = c.get('/machines/vm/jobs', headers=HDR)
    assert response.status_code == 200 and healthy['id'] in response.text
    assert 'Registros retenidos no interpretables' in response.text and other in response.text
    assert 'máquina no determinable' in response.text and 'PRIVATE_SECRET_SENTINEL' not in response.text
    assert list(env.db.conn().iterdump()) == before and len(transport.calls) == calls
    assert not dispatcher.launches and not env.herdr.prompts


@pytest.mark.parametrize('damage', ['json', 'shape', 'identity', 'criteria', 'timestamp'])
def test_corrupt_remote_record_is_skipped_with_warning_and_no_fake_queued_duplicate(env, damage):
    cfg, c, manager, transport, dispatcher, queued = setup(env)
    remote = dispatch(env, manager, queued)
    payload = {'project_id': 'remoteproject', 'agent_id': 'remoteagent', 'thread_id': 'thread-existing',
               'title': 'Second healthy job', 'instructions': 'inert', 'criteria': ['inert'], 'dependencies': []}
    second = manager.enqueue('vm', payload, 'enqueue-second-123', 'qa')
    raw = dict(remote)
    if damage == 'json': raw = '{PRIVATE_SECRET_SENTINEL'
    elif damage == 'shape': raw = json.dumps([])
    else:
        if damage == 'identity': raw['identity'] = []
        if damage == 'criteria': raw['criteria'] = 'not-a-list'
        if damage == 'timestamp': raw['created_at'] = 'not-a-timestamp'
        raw = json.dumps(raw)
    with manager.store.connect() as con:
        con.execute('UPDATE remote_jobs SET data=? WHERE id=?', (raw, remote['id']))
    before, calls = list(env.db.conn().iterdump()), len(transport.calls)
    response = c.get('/machines/vm/jobs', headers=HDR)
    assert response.status_code == 200 and 'Second healthy job' in response.text
    assert remote['id'] in response.text and 'Registros retenidos no interpretables' in response.text
    assert 'job-queued-' + queued['primary_job_id'] not in response.text
    assert 'PRIVATE_SECRET_SENTINEL' not in response.text
    assert list(env.db.conn().iterdump()) == before and len(transport.calls) == calls
    with manager.store.connect() as con:
        assert con.execute('SELECT data FROM remote_jobs WHERE id=?', (remote['id'],)).fetchone()[0] == raw


def test_corrupt_queue_criteria_and_linked_result_are_isolated_and_preserved(env):
    cfg, c, manager, transport, dispatcher, queued = setup(env)
    remote = dispatch(env, manager, queued)
    env.db.update_job(queued['primary_job_id'], result_json='{PRIVATE_SECRET_SENTINEL')
    other, _ = env.db.create_job(dedup_key='other-fixture', project_id='remoteproject', agent_id='remoteagent',
                                title='Bad criteria fixture', instructions='inert', criteria=['inert'], created_by='qa',
                                target=json.loads(env.db.job(queued['primary_job_id'])['target_json']))
    env.db.update_job(other, criteria_json='null')
    before = list(env.db.conn().iterdump())
    response = c.get('/machines/vm/jobs', headers=HDR)
    assert response.status_code == 200 and 'Healthy fixture job' in response.text
    assert 'resultado de cola' in response.text and 'encargo de cola' in response.text
    assert 'PRIVATE_SECRET_SENTINEL' not in response.text
    assert 'Ejecución terminada; turno libre.' not in response.text
    assert list(env.db.conn().iterdump()) == before


def test_global_sql_failure_is_not_hidden_as_empty_healthy_list(env):
    cfg, c, manager, transport, dispatcher, queued = setup(env)
    with manager.store.connect() as con:
        con.execute('DROP TABLE remote_jobs')
    with pytest.raises(sqlite3.OperationalError):
        manager.list_jobs('vm', warnings=[])
    assert c.get('/machines/vm/jobs', headers=HDR).status_code == 500


@pytest.mark.parametrize('raw', ['{PRIVATE_SECRET_SENTINEL', '[]'])
def test_missing_closure_is_not_corruption_but_corrupt_closure_is_warned(env, raw):
    cfg, c, manager, transport, dispatcher, queued = setup(env)
    remote = dispatch(env, manager, queued)
    store = manager._closures()
    with store._connection() as con:
        con.execute('UPDATE remote_closures SET identity_json=? WHERE dispatch_id=?', (raw, remote['id']))
    page = c.get('/machines/vm/jobs', headers=HDR)
    assert page.status_code == 200 and 'Healthy fixture job' in page.text
    assert 'remote_closures' in page.text and 'PRIVATE_SECRET_SENTINEL' not in page.text
    assert remote['id'] + '/accept' not in page.text
    with store._connection() as con:
        con.execute('DELETE FROM remote_closures WHERE dispatch_id=?', (remote['id'],))
    warnings = []
    result = manager.list_jobs('vm', warnings=warnings)
    assert not warnings and result[0]['closure'] is None
    with pytest.raises(ValueError):
        store.get(remote['id'])  # mutating consumers still fail closed by default


def test_corrupt_other_machine_dependency_cannot_take_down_current_list(env):
    cfg, c, manager, transport, dispatcher, queued = setup(env)
    foreign = manager.register({'id': 'foreign', 'label': 'Foreign fixture', 'address': 'foreign.tailtest.ts.net',
                                'port': 9444, 'projects': ['remoteproject'], 'agents': {'remoteproject': ['remoteagent']}},
                               'foreign-register-123', 'qa')
    foreign = manager.verify('foreign', foreign['revision'], 'qa', 'foreign-verify-123')
    manager.action('foreign', 'activate', foreign['revision'], 'foreign-activate-123', 'qa')
    bad_id = 'remote-foreign-fixture'
    with manager.store.connect() as con:
        con.execute('INSERT INTO remote_jobs VALUES(?,?,?,?,?)', (bad_id, 'foreign', 'foreign-bad-key', 'digest', '{PRIVATE_SECRET_SENTINEL'))
    response = c.get('/machines/vm/jobs', headers=HDR)
    assert response.status_code == 200 and 'Healthy fixture job' in response.text
    assert bad_id in response.text and 'PRIVATE_SECRET_SENTINEL' not in response.text
    assert not any(bad_id in f['fields'].get('dependencies', '') for f in Forms(response.text).forms)
