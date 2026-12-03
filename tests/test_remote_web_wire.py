"""Browser forms -> central transport -> signed bridge -> journal -> closure.

HTTP is in-process httpx.MockTransport. The local adapter is inert. No socket,
SSH, installed service, real agent, model API or host access is exercised.
"""
import hashlib
import httpx

from starlette.testclient import TestClient
from orchestrator import remote_bridge as rb
from orchestrator.remote_machines import BridgeTransport, RemoteMachineManager
from orchestrator.web import create_app
from test_orchestrator import env  # noqa: F401
from test_remote_web import Forms, fields
from test_workspace import HDR, InertDispatcher
from test_remote_web_service import dispatch_next


class InertExecution:
    def __init__(self): self.dispatch_count = 0
    def validate(self, binding): pass
    def binding_hash(self, binding): return hashlib.sha256(rb.canonical(rb.asdict(binding))).hexdigest()
    def preflight_dispatch(self, binding): pass
    def dispatch(self, binding, req):
        self.dispatch_count += 1
        return 'DELIVERED', {'dispatch_id': req['command_id'], 'technical_status': 'unknown'}
    def observe(self, binding, req, retained):
        content = 'Synthetic execution output retained for UI integration; no native test.'
        return {'dispatch_id': req['payload']['dispatch_id'], 'technical_status': 'succeeded',
                'summary': 'Wire integration fixture', 'control': None,
                'evidence': [{'id': 'evidence-1', 'kind': 'tests', 'content': content,
                              'sha256': hashlib.sha256(content.encode()).hexdigest()}]}, 'RECONCILED'


def test_forms_wire_bridge_receipt_acceptance_and_dependent_dispatch(env, tmp_path):
    secret = b'synthetic-wire-test-secret-32-bytes-only'
    manager = RemoteMachineManager(env.cfg, secret_provider=lambda _: secret, clock=lambda: 1000)
    binding = rb.Binding('demo', 'a1', 'thread-existing', 'herdr', ('dispatch', 'status', 'results'), True, True,
                         'synthetic', 'pane1', 'terminal1', 'workspace1')
    cfg = rb.BridgeConfig('linux', manager.authority_id, tmp_path / 'local.toml', tmp_path,
                          (binding,), enabled=True)
    adapter = InertExecution()
    journal = rb.Journal(tmp_path / 'journal.sqlite', 'linux', manager.authority_id)
    service = rb.BridgeService(cfg, journal, adapter, secret, clock=lambda: 1000)
    wire_calls = []
    def handler(request):
        assert request.url.host == 'linux.tailtest.ts.net' and request.url.path == '/v1/bridge'
        wire_calls.append(request)
        response, headers = service.handle_wire(request.headers, request.content)
        return httpx.Response(200, content=response, headers=headers)
    wire = httpx.Client(transport=httpx.MockTransport(handler))
    manager.transport = BridgeTransport(client=wire, resolver=lambda *a, **k: [(0, 0, 0, '', ('100.64.0.8', 9444))], clock=lambda: 1000)
    dispatcher = InertDispatcher()
    c = TestClient(create_app(env.cfg, env.db, dispatcher, env.herdr, b'q' * 32, remotes=manager), client=('127.0.0.1', 5000))
    page = c.get('/machines', headers=HDR)
    page = c.post('/machines', data={**fields(page, '/machines'), 'id': 'linux', 'label': 'Wire fixture',
                  'address': 'linux.tailtest.ts.net', 'port': '9444', 'projects': ['demo'], 'agents__demo': ['a1']}, headers=HDR)
    assert len(wire_calls) == 0
    page = c.post('/machines/linux/verify', data=fields(page, '/verify'), headers=HDR)
    assert manager.get_machine('linux')['status'] == 'probed'
    activate = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action') == 'activate')
    c.post('/machines/linux/action', data=activate, headers=HDR)
    page = c.get('/machines/linux/jobs', headers=HDR)
    payload = {**fields(page, '/jobs'), 'target': 'demo|a1|thread-existing', 'title': 'Wire task',
               'instructions': 'Synthetic only', 'criteria': 'Evidence retained', 'confirm_send': 'yes'}
    page = c.post('/machines/linux/jobs', data=payload, headers=HDR)
    c.post('/machines/linux/jobs', data=payload, headers=HDR)
    assert adapter.dispatch_count == 0 and len(manager.list_jobs('linux')) == 1
    dispatch_next(env, manager)
    page = c.get('/machines/linux/jobs', headers=HDR)
    assert adapter.dispatch_count == 1
    job = manager.list_jobs('linux')[0]
    assert job['status'] == 'sent' and not job['closure']['dependency_satisfied']
    page = c.post('/machines/linux/jobs/'+job['id']+'/refresh', data=fields(page, '/refresh'), headers=HDR)
    assert page.status_code == 200 and 'Synthetic execution output retained' in page.text
    page = c.post('/machines/linux/jobs/'+job['id']+'/accept', data={**fields(page, '/accept'),
                  'evidence': 'Comprobé bytes retenidos y el recibo sintético.', 'confirm_accept': 'yes'}, headers=HDR)
    assert page.status_code == 200 and manager.list_jobs('linux')[0]['closure']['dependency_satisfied']
    second = {**fields(page, '/jobs'), 'target': 'demo|a1|thread-existing', 'title': 'Dependent wire task',
              'instructions': 'Synthetic continuation', 'criteria': 'Pinned predecessor', 'confirm_send': 'yes', 'dependencies': [job['id']]}
    page = c.post('/machines/linux/jobs', data=second, headers=HDR)
    assert page.status_code == 200 and adapter.dispatch_count == 1
    dispatch_next(env, manager)
    assert adapter.dispatch_count == 2 and len(wire_calls) == 4
    assert manager.list_jobs('linux')[0]['dependencies'] == [job['id']]
    assert dispatcher.wakes >= 2 and not dispatcher.launches and not env.herdr.prompts
    wire.close()
