"""UI + real registry/closure stores with a strictly inert bridge transport."""
import hashlib
from copy import deepcopy
from dataclasses import replace

from starlette.testclient import TestClient

from orchestrator.remote_machines import RemoteMachineManager
from orchestrator.web import create_app
from test_orchestrator import env  # noqa: F401
from test_remote_web import Forms, fields
from test_workspace import HDR, InertDispatcher


class BridgeFixture:
    def __init__(self, project="demo", agent="a1"):
        self.calls = []; self.dispatches = {}; self.project = project; self.agent = agent
    def call(self, machine, envelope, secret):
        self.calls.append(deepcopy(envelope)); op = envelope['operation']
        if op == 'capabilities':
            result = {'protocol': 'aiorchestrator-remote/1', 'projects': [{'project_id': self.project, 'agents': [
                {'agent_id': self.agent, 'thread_id': 'thread-existing', 'backend': 'test-only',
                 'operations': ['dispatch', 'results', 'status'], 'dispatch_enabled': True}]}]}
        elif op == 'dispatch':
            self.dispatches[envelope['command_id']] = deepcopy(envelope)
            result = {'dispatch_id': envelope['command_id']}
        elif op == 'results':
            jid = envelope['payload']['dispatch_id']; dispatch = self.dispatches[jid]
            identity = {k: dispatch[k] for k in ('machine_id', 'project_id', 'agent_id', 'thread_id')}
            identity.update(task_id=jid, dispatch_id=jid)
            content = 'Synthetic test output, not native execution.'
            result = {'dispatch_id': jid, 'receipt': {'schema': 'aiorq-remote-receipt/1', 'receipt_id': 'receipt-1',
                      'sequence': 1, 'identity': identity, 'technical_status': 'succeeded', 'summary': 'Synthetic receipt',
                      'evidence': [{'id': 'tests-1', 'kind': 'tests', 'content': content,
                                    'sha256': hashlib.sha256(content.encode()).hexdigest()}], 'control': None}}
            result = {'dispatch_id': jid, **{k: v for k, v in result['receipt'].items() if k not in {'schema', 'identity'}}}
        else: raise AssertionError('No generic operation may reach the fixture: ' + op)
        return {**envelope, 'status': 'ok', 'result': result}


def setup(env):
    transport = BridgeFixture(); dispatcher = InertDispatcher()
    manager = RemoteMachineManager(env.cfg, transport=transport, secret_provider=lambda _: b'synthetic-test-key-never-real-12345')
    c = TestClient(create_app(env.cfg, env.db, dispatcher, env.herdr, b'q' * 32, remotes=manager), client=('127.0.0.1', 5000))
    form = fields(c.get('/machines', headers=HDR), '/machines')
    response = c.post('/machines', data={**form, 'id': 'linux', 'label': 'Linux synthetic', 'address': 'linux.tailtest.ts.net',
                      'port': '9444', 'projects': ['demo'], 'agents__demo': ['a1']}, headers=HDR)
    assert response.status_code == 200
    return c, manager, transport, dispatcher


def dispatch_next(env, manager):
    """Simulate the existing worker consuming exactly one reserved main-queue job."""
    jid = env.db.reserve_next()
    assert jid is not None
    manager.dispatch_queued(jid)
    return jid


def test_real_registry_readonly_get_onboarding_and_lifecycle_plans(env):
    c, manager, transport, dispatcher = setup(env)
    before = deepcopy(manager.get_machine('linux'))
    for path in ('/machines', '/machines/linux', '/machines/linux/jobs'):
        assert c.get(path, headers=HDR).status_code == 200
    assert manager.get_machine('linux') == before and transport.calls == []
    page = c.get('/machines/linux', headers=HDR)
    assert './scripts/remote-bridgectl enroll' in page.text
    assert 'config/remote-bridge-linux.json' in page.text and 'BatchMode=yes' in page.text and '--guided' in page.text
    assert c.post('/machines/linux/verify', data=fields(page, '/verify'), headers=HDR).status_code == 200
    assert manager.get_machine('linux')['status'] == 'probed' and len(transport.calls) == 1
    page = c.get('/machines/linux', headers=HDR)
    assert 'thread-existing' in page.text and 'aiorchestrator-remote/1' in page.text
    activate = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action') == 'activate')
    c.post('/machines/linux/action', data=activate, headers=HDR)
    assert manager.get_machine('linux')['status'] == 'ready'
    page = c.get('/machines/linux', headers=HDR)
    pause = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action') == 'pause')
    c.post('/machines/linux/action', data=pause, headers=HDR)
    assert manager.get_machine('linux')['status'] == 'paused'
    page = c.get('/machines/linux', headers=HDR)
    plan = next(f['fields'] for f in Forms(page.text).forms if f['action'].endswith('/action') and 'action' not in f['fields'])
    response = c.post('/machines/linux/action', data={**plan, 'action': 'prepare_uninstall', 'confirm_plan': 'yes'}, headers=HDR)
    assert response.status_code == 200 and 'Último comando de mantenimiento preparado' in response.text
    assert '--action uninstall' in response.text and manager.get_machine('linux')['last_plan']['applied'] is False
    assert len(transport.calls) == 1 and not dispatcher.wakes and not dispatcher.launches and not env.herdr.prompts


def test_real_registry_dispatch_return_and_operator_acceptance(env):
    c, manager, transport, dispatcher = setup(env)
    page = c.get('/machines/linux', headers=HDR)
    page = c.post('/machines/linux/verify', data=fields(page, '/verify'), headers=HDR)
    activate = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action') == 'activate')
    c.post('/machines/linux/action', data=activate, headers=HDR)
    page = c.get('/machines/linux/jobs', headers=HDR)
    data = {**fields(page, '/jobs'), 'target': 'demo|a1|thread-existing', 'title': 'Synthetic delivery',
            'instructions': 'No actual execution', 'criteria': 'Synthetic receipt preserved', 'confirm_send': 'yes'}
    response = c.post('/machines/linux/jobs', data=data, headers=HDR)
    assert response.status_code == 200 and 'cola principal; no acredita envío' in response.text
    c.post('/machines/linux/jobs', data=data, headers=HDR)
    assert [x['operation'] for x in transport.calls] == ['capabilities']
    assert len(manager.list_jobs('linux')) == 1
    dispatch_next(env, manager)
    response = c.get('/machines/linux/jobs', headers=HDR)
    assert 'Llamada enviada; ejecución no acreditada' in response.text
    assert [x['operation'] for x in transport.calls] == ['capabilities', 'dispatch']
    jid = manager.list_jobs('linux')[0]['id']
    response = c.post(f'/machines/linux/jobs/{jid}/refresh', data=fields(response, '/refresh'), headers=HDR)
    assert response.status_code == 200 and 'Synthetic test output' in response.text
    assert not manager.list_jobs('linux')[0]['closure']['dependency_satisfied']
    accepted = c.post(f'/machines/linux/jobs/{jid}/accept', data={**fields(response, '/accept'),
                      'evidence': 'Comprobé el recibo y la salida sintética, no una ejecución nativa.', 'confirm_accept': 'yes'}, headers=HDR)
    assert accepted.status_code == 200 and 'Aceptación registrada' in accepted.text
    assert manager.list_jobs('linux')[0]['closure']['dependency_satisfied']
    from orchestrator.presentation import snapshot
    primary = manager.list_jobs('linux')[0]['primary_job_id']
    primary_task = env.db.job(primary)['task_id']
    assert next(card for card in snapshot(env.db, env.cfg, {}, manager.clock())['cards'] if card['id'] == primary_task)['column'] == 'done'
    assert [x['operation'] for x in transport.calls] == ['capabilities', 'dispatch', 'results']
    assert dispatcher.wakes >= 1 and not dispatcher.launches and not env.herdr.prompts


def test_remote_only_projects_need_no_local_checkout_or_agent_configuration(env):
    cfg = replace(env.cfg, projects={}, agents={})
    transport = BridgeFixture("remoteproject", "remoteagent")
    manager = RemoteMachineManager(cfg, transport=transport, secret_provider=lambda _: b'synthetic-test-key-never-real-12345')
    c = TestClient(create_app(cfg, env.db, InertDispatcher(), env.herdr, b'q' * 32, remotes=manager), client=('127.0.0.1', 5000))
    page = c.get('/machines', headers=HDR)
    assert 'Otros proyectos remotos' in page.text
    page = c.post('/machines', data={**fields(page, '/machines'), 'id': 'vm', 'label': 'Separate VM',
                  'address': 'vm.tailtest.ts.net', 'port': '9444', 'remote_project_ids': 'remoteproject'}, headers=HDR)
    assert page.status_code == 200 and manager.get_machine('vm')['agents'] == {'remoteproject': []}
    page = c.post('/machines/vm/verify', data=fields(page, '/verify'), headers=HDR)
    assert 'name="agents__remoteproject" value="remoteagent"' in page.text
    assert 'name="agents__remoteproject" value="remoteagent" checked' not in page.text
    assert manager.get_machine('vm')['agents'] == {'remoteproject': []}
    page = c.post('/machines/vm/scope', data={**fields(page, '/scope'), 'projects': ['remoteproject'],
                  'agents__remoteproject': ['remoteagent']}, headers=HDR)
    assert page.status_code == 200 and manager.get_machine('vm')['agents'] == {'remoteproject': ['remoteagent']}
    assert manager.get_machine('vm')['status'] == 'unpaired'
    page = c.post('/machines/vm/verify', data=fields(page, '/verify'), headers=HDR)
    activate = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action') == 'activate')
    c.post('/machines/vm/action', data=activate, headers=HDR)
    page = c.get('/machines/vm/jobs', headers=HDR)
    assert 'value="remoteproject|remoteagent|thread-existing"' in page.text
    response = c.post('/machines/vm/jobs', data={**fields(page, '/jobs'), 'target': 'remoteproject|remoteagent|thread-existing',
                      'title': 'Remote-only work', 'instructions': 'No local checkout', 'criteria': 'Synthetic receipt', 'confirm_send': 'yes'}, headers=HDR)
    assert response.status_code == 200 and len(manager.list_jobs('vm')) == 1
    assert all(x['operation'] == 'capabilities' for x in transport.calls)
    dispatch_next(env, manager)
    assert transport.calls[-1]['project_id'] == 'remoteproject' and transport.calls[-1]['agent_id'] == 'remoteagent'


def test_remote_schedule_form_uses_same_tasks_schedules_occurrences_and_queue(env):
    import json
    from orchestrator.scheduling import Scheduler
    from orchestrator.timing import parse_local
    c, manager, transport, dispatcher = setup(env)
    page = c.get('/machines/linux', headers=HDR)
    page = c.post('/machines/linux/verify', data=fields(page, '/verify'), headers=HDR)
    activate = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action') == 'activate')
    c.post('/machines/linux/action', data=activate, headers=HDR)
    page = c.get('/machines/linux/jobs', headers=HDR)
    data = {**fields(page, '/jobs'), 'target': 'demo|a1|thread-existing', 'title': 'Shared agenda fixture',
            'instructions': 'Schedule without direct dispatch', 'criteria': 'Same occurrence table', 'confirm_send': 'yes',
            'delivery': 'schedule', 'kind': 'once', 'tz': 'UTC', 'run_at': '2030-11-20T10:00', 'grace_min': '15', 'activate': 'yes'}
    page = c.post('/machines/linux/jobs', data=data, headers=HDR)
    assert page.status_code == 200 and 'Activa' in page.text and '2030-11-20 10:00 UTC' in page.text
    assert len(env.db.rows('SELECT * FROM schedules')) == len(env.db.rows('SELECT * FROM tasks')) == 1
    assert env.db.rows('SELECT * FROM jobs') == [] and [x['operation'] for x in transport.calls] == ['capabilities']
    c.post('/machines/linux/jobs', data=data, headers=HDR)
    assert len(env.db.rows('SELECT * FROM schedules')) == 1
    at = parse_local('2030-11-20T10:00', 'UTC')
    Scheduler(env.db).tick(at)
    assert len(env.db.rows('SELECT * FROM jobs')) == len(env.db.rows('SELECT * FROM occurrences')) == 1
    job = env.db.rows('SELECT * FROM jobs')[0]
    assert json.loads(job['target_json'])['mode'] == 'remote_machine' and job['occurrence_id']
    assert [x['operation'] for x in transport.calls] == ['capabilities']
    dispatch_next(env, manager)
    assert [x['operation'] for x in transport.calls] == ['capabilities', 'dispatch']
    assert c.get('/agenda', headers=HDR).status_code == 200
    sid = env.db.rows('SELECT * FROM schedules')[0]['id']
    assert c.get('/schedules/'+sid, headers=HDR, follow_redirects=False).headers['location'] == '/machines/linux/jobs#schedule-'+sid
    assert not env.herdr.prompts and not dispatcher.launches


def test_schedule_paused_machine_saves_inactive_only_then_revision_guarded_resume(env):
    c, manager, transport, dispatcher = setup(env)
    page = c.get('/machines/linux', headers=HDR)
    page = c.post('/machines/linux/verify', data=fields(page, '/verify'), headers=HDR)
    activate = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action') == 'activate')
    page = c.post('/machines/linux/action', data=activate, headers=HDR)
    pause = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action') == 'pause')
    c.post('/machines/linux/action', data=pause, headers=HDR)
    page = c.get('/machines/linux/jobs', headers=HDR)
    data = {**fields(page, '/jobs'), 'target': 'demo|a1|thread-existing', 'title': 'Paused schedule',
            'instructions': 'Prepare only', 'criteria': 'No send', 'confirm_send': 'yes',
            'delivery': 'schedule', 'kind': 'interval', 'tz': 'UTC', 'interval_n': '2', 'interval_unit': 'h', 'grace_min': '15'}
    page = c.post('/machines/linux/jobs', data=data, headers=HDR)
    assert page.status_code == 200 and len(manager.list_schedules('linux')) == 1
    saved = manager.list_schedules('linux')[0]
    assert saved['state'] == 'paused' and not env.db.rows('SELECT * FROM jobs')
    changed = {**data, 'request_key': 'active-paused-machine-12345', 'activate': 'yes'}
    assert c.post('/machines/linux/jobs', data=changed, headers=HDR).status_code == 400
    assert len(manager.list_schedules('linux')) == 1
    action = fields(page, '/schedules/'+saved['id']+'/action')
    assert c.post('/machines/linux/schedules/'+saved['id']+'/action', data=action, headers=HDR).status_code == 400
    machine_page = c.get('/machines/linux', headers=HDR)
    resume = next(f['fields'] for f in Forms(machine_page.text).forms if f['fields'].get('action') == 'resume')
    c.post('/machines/linux/action', data=resume, headers=HDR)
    resumed = c.post('/machines/linux/schedules/'+saved['id']+'/action', data=action, headers=HDR)
    assert resumed.status_code == 200 and manager.list_schedules('linux')[0]['state'] == 'active'
    assert c.post('/machines/linux/schedules/'+saved['id']+'/action', data=action, headers=HDR).status_code == 409
    assert [x['operation'] for x in transport.calls] == ['capabilities'] and not env.db.rows('SELECT * FROM jobs')


def test_queued_remote_job_cancel_uses_existing_endpoint_without_transport(env):
    c, manager, transport, dispatcher = setup(env)
    page = c.get('/machines/linux', headers=HDR)
    page = c.post('/machines/linux/verify', data=fields(page, '/verify'), headers=HDR)
    activate = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action') == 'activate')
    c.post('/machines/linux/action', data=activate, headers=HDR)
    page = c.get('/machines/linux/jobs', headers=HDR)
    data = {**fields(page, '/jobs'), 'target': 'demo|a1|thread-existing', 'title': 'Cancel queued fixture',
            'instructions': 'No dispatch', 'criteria': 'No transport', 'confirm_send': 'yes'}
    page = c.post('/machines/linux/jobs', data=data, headers=HDR)
    job = manager.list_jobs('linux')[0]; primary = job['primary_job_id']
    assert job['id'].startswith('queued-') and env.db.job(primary)['status'] == 'queued'
    cancel = fields(page, '/jobs/'+primary+'/cancel')
    assert c.post('/jobs/'+primary+'/cancel', data={**cancel, 'csrf': 'bad'}, headers=HDR).status_code == 403
    assert env.db.job(primary)['status'] == 'queued'
    page = c.post('/jobs/'+primary+'/cancel', data=cancel, headers=HDR)
    assert page.status_code == 200 and env.db.job(primary)['status'] == 'cancelled'
    assert '/jobs/'+primary+'/cancel' not in page.text
    assert env.db.reserve_next() is None and [x['operation'] for x in transport.calls] == ['capabilities']
    assert not dispatcher.launches and not env.herdr.prompts


def test_sent_remote_job_never_offers_cancellation(env):
    c, manager, transport, dispatcher = setup(env)
    page = c.get('/machines/linux', headers=HDR)
    page = c.post('/machines/linux/verify', data=fields(page, '/verify'), headers=HDR)
    activate = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action') == 'activate')
    c.post('/machines/linux/action', data=activate, headers=HDR)
    page = c.get('/machines/linux/jobs', headers=HDR)
    c.post('/machines/linux/jobs', data={**fields(page, '/jobs'), 'target': 'demo|a1|thread-existing', 'title': 'Sent fixture',
           'instructions': 'Synthetic only', 'criteria': 'Receipt', 'confirm_send': 'yes'}, headers=HDR)
    primary = dispatch_next(env, manager)
    page = c.get('/machines/linux/jobs', headers=HDR)
    assert '/jobs/'+primary+'/cancel' not in page.text and 'Cancelar antes del envío' not in page.text
    assert [x['operation'] for x in transport.calls] == ['capabilities', 'dispatch']
