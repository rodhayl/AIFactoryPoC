from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
import pytest

from orchestrator import remote_bridge as rb
from orchestrator.config import Project, Agent
from orchestrator.db import DB

SECRET = b'x' * 32


def request(op='dispatch', cid='cmd1', **kw):
    value = {'schema': rb.SCHEMA, 'authority_id': 'central', 'machine_id': 'vm1', 'project_id': 'demo',
             'agent_id': 'worker', 'thread_id': 'thread1', 'command_id': cid, 'idempotency_key': cid,
             'operation': op, 'payload': {'title': 'Example', 'instructions': 'Do authorised work', 'criteria': ['Evidence']}}
    if op in ('capabilities', 'discover_agents'):
        value.update(agent_id='', thread_id='', payload={})
    elif op in ('status', 'results'):
        value['payload'] = {'dispatch_id': 'cmd1'}
    value.update(kw)
    return value


class Adapter:
    def __init__(self):
        self.calls = 0; self.fail = False; self.crash = False; self.completed = False
    def validate(self, binding): pass
    def binding_hash(self, binding): return hashlib.sha256(rb.canonical(rb.asdict(binding))).hexdigest()
    def preflight_dispatch(self, binding): pass
    def dispatch(self, binding, req):
        self.calls += 1
        if self.fail: raise RuntimeError('password=never expose')
        if self.crash: raise KeyboardInterrupt()
        return 'DELIVERED', {'dispatch_id': req['command_id'], 'technical_status': 'unknown'}
    def discover(self, binding): return {**binding.public(), 'observed': True, 'technical_status': 'unknown'}
    def observe(self, binding, req, retained):
        return {'dispatch_id': req['payload']['dispatch_id'], 'technical_status': 'succeeded' if self.completed else 'unknown',
                'evidence': [], 'acceptance': 'NOT_INFERRED'}, 'RECONCILED' if self.completed else None


@pytest.fixture
def setup(tmp_path):
    b = rb.Binding('demo', 'worker', 'thread1', 'herdr', ('dispatch', 'status', 'results'), True, True,
                   'existing', 'pane1', 'terminal1', 'workspace1')
    cfg = rb.BridgeConfig('vm1', 'central', tmp_path / 'local.toml', tmp_path, (b,), enabled=True)
    journal = rb.Journal(tmp_path / 'journal.sqlite', 'vm1', 'central')
    adapter = Adapter()
    return rb.BridgeService(cfg, journal, adapter, SECRET, clock=lambda: 1000), adapter, b


def wire(service, req, **headers):
    body = rb.canonical(req); stamp = '1000'; nonce = 'a' * 32
    h = {'X-AIO-Timestamp': stamp, 'X-AIO-Nonce': nonce, 'X-AIO-Signature': rb.sign_request(SECRET, stamp, nonce, body)}
    h.update(headers)
    return service.handle_wire(h, body)


def test_wire_authenticated_and_response_signed(setup):
    service, adapter, _ = setup
    raw, headers = wire(service, request())
    assert json.loads(raw)['status'] == 'DELIVERED'
    assert headers['X-AIO-Signature'] == rb.sign_response(SECRET, '1000', 'a' * 32, raw)
    assert adapter.calls == 1


@pytest.mark.parametrize('header,value', [('X-AIO-Timestamp', '0'), ('X-AIO-Timestamp', 'nan'),
    ('X-AIO-Nonce', 'x'), ('X-AIO-Signature', 'f' * 64)])
def test_auth_invalid_never_dispatch(setup, header, value):
    service, adapter, _ = setup
    with pytest.raises(rb.RemoteBridgeError): wire(service, request(), **{header: value})
    assert adapter.calls == 0


@pytest.mark.parametrize('change', [{'authority_id': 'other'}, {'machine_id': 'other'}, {'project_id': 'other'},
    {'agent_id': 'other'}, {'thread_id': 'other'}, {'operation': 'shell'}, {'operation': 'cancel'},
    {'payload': {'title': 'x', 'instructions': 'y', 'criteria': [], 'command': 'rm -rf'}}, {'unexpected': True}])
def test_allowlist_rejects_before_effect(setup, change):
    service, adapter, _ = setup
    with pytest.raises(rb.RemoteBridgeError): service.handle(request(**change))
    assert adapter.calls == 0


def test_replay_restart_and_collision(setup):
    service, adapter, _ = setup
    first = service.handle(request())
    resumed = rb.BridgeService(service.cfg, rb.Journal(service.journal.path, 'vm1', 'central'), adapter, SECRET)
    assert resumed.handle(request()) == first
    assert adapter.calls == 1
    with pytest.raises(rb.RemoteBridgeError, match='contenido'):
        resumed.handle(request(payload={'title': 'different', 'instructions': 'x', 'criteria': ['Evidence']}))
    with pytest.raises(rb.RemoteBridgeError): resumed.handle(request(cid='different', idempotency_key='cmd1'))
    with pytest.raises(rb.RemoteBridgeError): rb.Journal(service.journal.path, 'other', 'central')


def test_concurrent_duplicates_at_most_one(setup):
    service, adapter, _ = setup
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: service.handle(request()), range(8)))
    assert adapter.calls == 1
    assert all(row['status'] in ('DELIVERED', 'UNCERTAIN') for row in results)


def test_timeout_and_crash_never_replayed_and_fence_project(setup):
    service, adapter, _ = setup
    adapter.fail = True
    assert service.handle(request())['status'] == 'UNCERTAIN'
    assert service.handle(request())['status'] == 'UNCERTAIN'
    with pytest.raises(rb.RemoteBridgeError, match='pendiente'): service.handle(request(cid='cmd2'))
    assert adapter.calls == 1
    assert 'password' not in json.dumps(service.journal.lookup('cmd1'))


def test_process_death_after_claim_is_uncertain_on_restart(setup):
    service, adapter, _ = setup; adapter.crash = True
    with pytest.raises(KeyboardInterrupt): service.handle(request())
    resumed = rb.BridgeService(service.cfg, rb.Journal(service.journal.path, 'vm1', 'central'), adapter, SECRET)
    assert resumed.handle(request())['status'] == 'UNCERTAIN'
    assert adapter.calls == 1


def test_result_identity_and_stable_sequence(setup):
    service, adapter, _ = setup; service.handle(request())
    before = service.handle(request('results', 'read1'))['result']
    after = service.handle(request('results', 'read2'))['result']
    assert before['receipt_id'] == after['receipt_id'] and before['sequence'] == after['sequence'] == 1
    adapter.completed = True
    done = service.handle(request('results', 'read3'))['result']
    assert done['sequence'] == 2
    assert service.handle(request(cid='cmd2'))['status'] == 'DELIVERED'
    assert adapter.calls == 2
    with pytest.raises(rb.RemoteBridgeError): service.handle(request('results', 'read4', thread_id='other'))


def test_capabilities_discovery_scoped_and_disabled_dispatch(setup):
    service, adapter, binding = setup
    assert service.handle(request('capabilities'))['result']['projects'][0]['agents'][0]['thread_id'] == 'thread1'
    assert service.handle(request('discover_agents'))['result']['agents'][0]['observed']
    denied = replace(binding, dispatch_enabled=False)
    svc = rb.BridgeService(replace(service.cfg, bindings=(denied,)), service.journal, adapter, SECRET)
    with pytest.raises(rb.RemoteBridgeError): svc.handle(request())
    assert adapter.calls == 0


def test_duplicate_json_keys_and_nonfinite_are_rejected():
    for raw in (b'{"x":1,"x":2}', b'{"x":NaN}', b'[]', b'\xff', b'{}' * 500001):
        with pytest.raises(rb.RemoteBridgeError): rb.decode(raw)


def test_config_enroll_safe_no_key_and_no_overwrite(tmp_path, capsys):
    path = tmp_path / 'bridge.json'
    assert rb.main(['enroll', '--config', str(path), '--machine-id', 'vm', '--authority-id', 'central']) == 0
    cfg = rb.load_config(path)
    assert not cfg.enabled and cfg.bindings == () and path.stat().st_mode & 0o777 == 0o600
    assert rb.main(['enroll', '--config', str(path), '--machine-id', 'other', '--authority-id', 'central']) == 2
    assert rb.load_config(path).machine_id == 'vm'
    assert rb.main(['plan', '--config', str(path), '--action', 'uninstall']) == 0
    assert path.exists()
    assert 'applied' in capsys.readouterr().out


@pytest.mark.parametrize('field,value', [('host', '0.0.0.0'), ('port', True), ('enabled', 'yes'), ('machine_id', '../x')])
def test_config_rejects_invalid(tmp_path, field, value):
    path = tmp_path / 'cfg.json'
    value = {'machine_id': 'vm', 'authority_id': 'central', 'local_config': str(tmp_path / 'x'), 'state_dir': str(tmp_path), field: value}
    path.write_bytes(rb.canonical(value))
    with pytest.raises(rb.RemoteBridgeError): rb.load_config(path)


def test_secret_reference_private_file_and_env(tmp_path, monkeypatch):
    cfg = rb.BridgeConfig('vm', 'central', tmp_path / 'x', tmp_path)
    monkeypatch.setenv(cfg.secret_env, 'z' * 32)
    assert rb.read_secret(cfg) == b'z' * 32
    key = tmp_path / 'key'; key.write_bytes(b'q' * 32); key.chmod(0o600)
    assert rb.read_secret(replace(cfg, secret_file=str(key))) == b'q' * 32
    key.chmod(0o644)
    with pytest.raises(rb.RemoteBridgeError): rb.read_secret(replace(cfg, secret_file=str(key)))


def test_one_process_owner_shares_existing_dispatcher_lock(tmp_path):
    cfg = SimpleNamespace(data_dir=tmp_path)
    with rb.local_authority_lock(cfg):
        with pytest.raises(rb.RemoteBridgeError, match='despachador'):
            with rb.local_authority_lock(cfg): pass
    with rb.local_authority_lock(cfg): pass


class Herdr:
    def __init__(self):
        self.prompts = []; self.phase = 'idle'; self.thread = 'thread1'; self.text = 'not a receipt'
    def agent_get(self, name):
        return {'pane_id': 'pane1', 'terminal_id': 'terminal1', 'workspace_id': 'workspace1', 'agent_status': self.phase}
    def conversation_of(self, pane, info): return {'id': self.thread}
    def agent_prompt(self, name, text): self.prompts.append(text)
    def agent_read_visible(self, name): return self.text


@pytest.fixture
def local(tmp_path, setup):
    service, _, binding = setup
    p = Project('demo', 'Demo', tmp_path, 'herdr')
    a = Agent('worker', 'Worker', 'codex', (), {}, ('demo',))
    cfg = SimpleNamespace(projects={'demo': p}, agents={'worker': a}, inbound_sources={}, herdr_socket='/local-only')
    db = DB(tmp_path / 'app.sqlite'); herdr = Herdr()
    adapter = rb.LocalAdapter(cfg, db, herdr, None)
    svc = rb.BridgeService(service.cfg, service.journal, adapter, SECRET)
    return svc, adapter, herdr, p, db


def test_native_identity_and_busy_are_enforced(local):
    svc, adapter, herdr, p, db = local
    herdr.thread = 'different'
    with pytest.raises(rb.RemoteBridgeError, match='Hilo'): svc.handle(request())
    herdr.thread = 'thread1'; herdr.phase = 'working'
    with pytest.raises(rb.RemoteBridgeError, match='disponible'): svc.handle(request())
    assert herdr.prompts == []


def test_real_local_adapter_result_and_no_agent_start(local):
    svc, adapter, herdr, p, db = local
    delivery = svc.handle(request())
    jid = delivery['result']['local_job_id']; job = db.job(jid)
    assert len(herdr.prompts) == 1 and job['nonce'] in herdr.prompts[0]
    assert job['status'] == 'remote_delivered'
    herdr.phase = 'done'; herdr.text = '[AIORQ_REMOTE_RESULT:cmd1]'
    assert svc.handle(request('results', 'poll1'))['result']['technical_status'] == 'unknown'
    with pytest.raises(rb.RemoteBridgeError): svc.handle(request(cid='cmd2'))
    p.result_dir.mkdir(parents=True, exist_ok=True)
    data = {'job_id': jid, 'nonce': job['nonce'], 'status': 'completed', 'summary': 'Complete',
            'criteria': [{'id': 1, 'met': True, 'evidence': 'Measured output'}]}
    (p.result_dir / (jid + '.json')).write_text(json.dumps(data))
    returned = svc.handle(request('results', 'poll2'))['result']
    assert returned['technical_status'] == 'succeeded' and returned['acceptance'] == 'NOT_INFERRED'
    assert returned['evidence'][-1]['kind'] == 'result'
    assert job['nonce'] not in json.dumps(returned)
    assert db.job(jid)['status'] == 'succeeded'
    assert len(herdr.prompts) == 1
    again = svc.handle(request('results', 'poll3'))['result']
    assert again['receipt_id'] == returned['receipt_id']


def test_receipt_symlink_and_wrong_nonce_not_success(local, tmp_path):
    svc, adapter, herdr, p, db = local
    jid = svc.handle(request())['result']['local_job_id']; job = db.job(jid)
    p.result_dir.mkdir(parents=True, exist_ok=True)
    path = p.result_dir / (jid + '.json')
    data = {'job_id': jid, 'nonce': 'wrong', 'status': 'completed', 'summary': 'ok',
            'criteria': [{'id': 1, 'met': True, 'evidence': 'e'}]}
    path.write_text(json.dumps(data))
    assert rb.local_result(job, p)['technical_status'] == 'unknown'
    path.unlink(); other = tmp_path / 'not_result'; other.write_text(json.dumps(data)); path.symlink_to(other)
    assert rb.local_result(job, p)['technical_status'] == 'unknown'


def test_failed_receipt_is_correlated_and_terminal(local):
    svc, adapter, herdr, p, db = local
    jid = svc.handle(request())['result']['local_job_id']; job = db.job(jid)
    p.result_dir.mkdir(parents=True, exist_ok=True)
    (p.result_dir / (jid + '.json')).write_text(json.dumps({'job_id': jid, 'nonce': job['nonce'], 'status': 'failed',
        'summary': 'Did not work', 'criteria': [{'id': 1, 'met': False, 'evidence': 'Test failure'}]}))
    assert svc.handle(request('results', 'poll1'))['result']['technical_status'] == 'failed'
    assert db.job(jid)['status'] == 'failed'

# Reuse the established real-local-Git fixture; no network or production service.
from test_control_delivery import channel, remote_tip
from test_orchestrator import env
from orchestrator.agent_inbox import Source, Inbox


def test_control_dispatch_uses_existing_git_publisher_and_replay_no_push(channel, tmp_path):
    ch = channel; cfg = ch.env.cfg
    source = Source('return', 'controltest', 'control', 'assignment1', 'git', True,
                    thread_id='controlthread', ref='refs/heads/' + ch.cfg.branch,
                    receipt_path='receipt.json', expected_source='origin/private/control')
    cfg.inbound_sources[source.id] = source
    binding = rb.Binding('controltest', 'control', 'controlthread', 'control', ('dispatch', 'status', 'results'),
                         True, True, source_id='return')
    bcfg = rb.BridgeConfig('vm1', 'central', tmp_path / 'cfg', tmp_path, (binding,), enabled=True)
    adapter = rb.LocalAdapter(cfg, ch.env.db, ch.env.herdr, Inbox(ch.env.db, cfg, ch.env.herdr))
    svc = rb.BridgeService(bcfg, rb.Journal(tmp_path / 'journal.sqlite', 'vm1', 'central'), adapter, SECRET)
    req = request(project_id='controltest', agent_id='control', thread_id='controlthread')
    before = remote_tip(ch)
    first = svc.handle(req)
    assert first['status'] == 'PUBLISHED'
    after = remote_tip(ch); assert before != after
    assert svc.handle(req) == first and remote_tip(ch) == after
    with pytest.raises(rb.RemoteBridgeError, match='pendiente'):
        svc.handle({**req, 'command_id': 'next', 'idempotency_key': 'next'})
    assert remote_tip(ch) == after
    status = svc.handle(request('status', 'status1', project_id='controltest', agent_id='control', thread_id='controlthread'))['result']
    assert status['technical_status'] == 'unknown' and len(status['control_sha256']) == 64
    assert 'control' not in status  # publication != reader observation
    assert not ch.env.herdr.prompts
    control_hash = status['control_sha256']
    from test_control_delivery import git, CONTROL
    control_bytes = git(ch.remote, 'show', after + ':' + CONTROL)
    assert hashlib.sha256(control_bytes).hexdigest() == control_hash
    (ch.project.control_state.parent / (control_hash + '.snapshot')).write_bytes(control_bytes)
    receipt = b'{"summary":"owner completed"}'
    receipt_hash = hashlib.sha256(receipt).hexdigest()
    (ch.project.control_state.parent / (receipt_hash + '.snapshot')).write_bytes(receipt)
    record = {'commit': after, 'blob': 'b' * 40, 'sha256': control_hash, 'observed_at': 'now',
              'acceptance': {'id': 'a' * 32, 'executor_id': 'owner1', 'accepted_at': 'now',
                             'control_commit': after, 'accepted_remote_commit': after},
              'completion': {'finished_at': 'later', 'receipt': {'sha256': receipt_hash,
                             'source': {'kind': 'local-retained', 'path': 'ignored'}},
                             'declaration': 'whole-assignment-completed'}}
    state = {'schema': 1, 'source': source.expected_source, 'controls': {control_hash: record}}
    ch.project.control_state.write_bytes(rb.canonical({'data': state, 'sha256': hashlib.sha256(rb.canonical(state)).hexdigest()}))
    pages = []
    def page(*args, cursor='', **kwargs):
        pages.append(cursor)
        return {'events': [{'id': 1 if not cursor else 2, 'source_id': 'return', 'text': 'first' if not cursor else 'last'}],
                'cursor': 'page2' if not cursor else 'end', 'has_more': not cursor}
    adapter.inbox = SimpleNamespace(refresh=lambda _: {'status': 'CURRENT_SNAPSHOT'}, page=page)
    completed = svc.handle(request('results', 'status2', project_id='controltest', agent_id='control', thread_id='controlthread'))['result']
    assert completed['technical_status'] == 'succeeded' and completed['control']['state'] == 'FINISHED'
    assert completed['has_more'] and completed['cursor'] == 'page2'
    with pytest.raises(rb.RemoteBridgeError): svc.handle({**req, 'command_id': 'next', 'idempotency_key': 'next'})
    final_page = svc.handle(request('results', 'status3', project_id='controltest', agent_id='control', thread_id='controlthread',
                                   payload={'dispatch_id': 'cmd1', 'cursor': 'page2'}))['result']
    assert pages == ['', 'page2'] and not final_page['has_more']
    assert final_page['control'] == completed['control']
    assert any(item['content'] == 'last' for item in final_page['evidence'])
    assert svc.handle({**req, 'command_id': 'next', 'idempotency_key': 'next'})['status'] == 'PUBLISHED'


def test_control_projection_only_matching_hash_and_exact_source(tmp_path):
    from orchestrator.control import canonical
    state = tmp_path / 'state.json'; control_hash = hashlib.sha256(b'CONTROL').hexdigest()
    (tmp_path / (control_hash + '.snapshot')).write_bytes(b'CONTROL')
    record = {'commit': 'c' * 40, 'blob': 'b' * 40, 'sha256': control_hash, 'observed_at': 'now',
              'acceptance': None, 'completion': None}
    data = {'schema': 1, 'source': 'pinned', 'controls': {control_hash: record}}
    state.write_bytes(canonical({'data': data, 'sha256': hashlib.sha256(canonical(data)).hexdigest()}))
    project = SimpleNamespace(control_state=state)
    source = SimpleNamespace(expected_source='wrong'); result = {'evidence': []}
    rb.add_control_projection(result, project, source, control_hash); assert 'control' not in result
    source.expected_source = 'pinned'
    rb.add_control_projection(result, project, source, 'f' * 64); assert 'control' not in result
    rb.add_control_projection(result, project, source, control_hash)
    assert result['control']['state'] == 'OBSERVED'
    assert not result['evidence']


def test_journal_replacement_and_authority_change_blocked(local, tmp_path):
    svc, adapter, herdr, p, db = local
    rb.pin_local_owner(db, svc.cfg, svc.journal)
    rb.pin_local_owner(db, svc.cfg, svc.journal)
    other = rb.Journal(tmp_path / 'new-journal.sqlite', 'vm1', 'central')
    with pytest.raises(rb.RemoteBridgeError, match='journal'):
        rb.pin_local_owner(db, svc.cfg, other)
    with pytest.raises(rb.RemoteBridgeError, match='journal'):
        rb.pin_local_owner(db, replace(svc.cfg, authority_id='other'), svc.journal)


def test_finished_control_requires_retained_unredacted_receipt(tmp_path):
    control_hash = hashlib.sha256(b'CONTROL').hexdigest()
    (tmp_path / (control_hash + '.snapshot')).write_bytes(b'CONTROL')
    receipt = b'{"outcome":"verified evidence"}'
    digest = hashlib.sha256(receipt).hexdigest()
    (tmp_path / (digest + '.snapshot')).write_bytes(receipt)
    state = tmp_path / 'state.json'
    acceptance = {'id': 'a' * 32, 'executor_id': 'owner1', 'accepted_at': 'now',
                  'control_commit': 'c' * 40, 'accepted_remote_commit': 'c' * 40}
    completion = {'finished_at': 'later', 'receipt': {'sha256': digest, 'source': {'kind': 'local-retained', 'path': 'ignored'}},
                  'declaration': 'whole-assignment-completed'}
    record = {'commit': 'c' * 40, 'blob': 'b' * 40, 'sha256': control_hash, 'observed_at': 'now',
              'acceptance': acceptance, 'completion': completion}
    data = {'schema': 1, 'source': 'pinned', 'controls': {control_hash: record}}
    state.write_bytes(rb.canonical({'data': data, 'sha256': hashlib.sha256(rb.canonical(data)).hexdigest()}))
    result = {'evidence': [], 'technical_status': 'unknown', 'acceptance': 'NOT_INFERRED'}
    rb.add_control_projection(result, SimpleNamespace(control_state=state), SimpleNamespace(expected_source='pinned'), control_hash)
    assert result['control']['state'] == 'FINISHED' and result['technical_status'] == 'succeeded'
    assert result['evidence'][0]['sha256'] == hashlib.sha256(result['evidence'][0]['content'].encode()).hexdigest()
    assert result['acceptance'] == 'NOT_INFERRED'
    (tmp_path / (digest + '.snapshot')).write_bytes(b'changed')
    result = {'evidence': []}
    rb.add_control_projection(result, SimpleNamespace(control_state=state), SimpleNamespace(expected_source='pinned'), control_hash)
    assert 'control' not in result


def test_guided_enrollment_discovers_existing_identity_no_dispatch(local, tmp_path, monkeypatch, capsys):
    svc, adapter, herdr, project, db = local
    local_cfg = tmp_path / 'orchestrator.toml'; local_cfg.write_text('local fixture')
    adapter.cfg.herdr_bin = '/existing/herdr'; adapter.cfg.herdr_timeout_s = 5
    monkeypatch.setattr('orchestrator.config.load', lambda _: adapter.cfg)
    monkeypatch.setattr('orchestrator.herdr.Herdr', lambda *a: herdr)
    monkeypatch.setenv('EXISTING_PRIVATE_KEY', 'z' * 32)
    answers = iter(['1', '1', 'existing', '', 'sí', 'sí'])
    value = {'machine_id': 'vm1', 'authority_id': 'central', 'local_config': str(local_cfg),
             'state_dir': str(tmp_path / 'private-state'), 'secret_env': 'EXISTING_PRIVATE_KEY', 'enabled': False, 'bindings': []}
    result = rb.guided_enrollment(value, local_config=str(local_cfg), ask=lambda _: next(answers))
    assert not result['enabled'] and result['bindings'][0]['thread_id'] == 'thread1'
    assert result['bindings'][0]['dispatch_enabled'] and not herdr.prompts
    assert 'z' * 32 not in json.dumps(result) + capsys.readouterr().out
    assert not (tmp_path / 'private-state').exists()


def test_empty_capture_does_not_discard_valid_native_result(local):
    from orchestrator.remote_closure import receipt_payload, SCHEMA
    svc, adapter, herdr, p, db = local
    jid = svc.handle(request())['result']['local_job_id']; job = db.job(jid)
    (p.result_dir / (jid + '.json')).write_text(json.dumps({'job_id': jid, 'nonce': job['nonce'], 'status': 'completed',
        'summary': 'Complete', 'criteria': [{'id': 1, 'met': True, 'evidence': 'Measured output'}]}))
    herdr.phase = 'done'; herdr.text = ''
    result = svc.handle(request('results', 'poll1'))['result']
    assert result['technical_status'] == 'succeeded'
    assert [item['kind'] for item in result['evidence']] == ['result']
    identity = {'machine_id': 'vm1', 'project_id': 'demo', 'agent_id': 'worker', 'thread_id': 'thread1',
                'task_id': 'task1', 'dispatch_id': 'cmd1'}
    receipt = {'schema': SCHEMA, 'identity': identity, 'control': None,
               **{key: result[key] for key in ('receipt_id', 'sequence', 'technical_status', 'summary', 'evidence')}}
    assert json.loads(receipt_payload(identity, receipt))['technical_status'] == 'succeeded'

@pytest.mark.parametrize('access,number,cause', [(False,2,'not_found'),(True,13,'access_denied')])
def test_wire_native_preflight_preserves_safe_cause_without_claim(setup,access,number,cause):
    from orchestrator.native_executor import NativeTransportError
    service,adapter,_=setup
    def failed(binding):
        raise NativeTransportError(access=access,diagnostic={'stage':'unix_path','cause':cause,'errno':number,'raw':'token-private-endpoint'})
    adapter.preflight_dispatch=failed
    raw,headers=wire(service,request())
    value=json.loads(raw)
    assert value['status']=='ERROR'
    assert value['result']['code']==('native_access_unavailable' if access else 'native_transport_unavailable')
    assert value['result']['diagnostic']=={'stage':'unix_path','cause':cause,'errno':number}
    assert value['result']['phase']=='native_preflight_failed'
    assert service.journal.lookup('cmd1') is None and adapter.calls==0
    assert b'token-private-endpoint' not in raw
    assert headers['X-AIO-Signature']==rb.sign_response(SECRET,'1000','a'*32,raw)


def test_wire_native_protocol_error_does_not_expose_exception_text(setup):
    from orchestrator.native_executor import NativeExecutionError
    service,adapter,_=setup
    def failed(binding):raise NativeExecutionError('token-private-endpoint')
    adapter.preflight_dispatch=failed
    raw,_=wire(service,request());value=json.loads(raw)
    assert value['result']['code']=='native_protocol_identity'
    assert value['result']['phase']=='native_preflight_failed'
    assert 'token-private-endpoint' not in raw.decode()
    assert service.journal.lookup('cmd1') is None and adapter.calls==0


def test_wire_native_observation_error_never_changes_original_delivery(setup):
    from orchestrator.native_executor import NativeTransportError
    service,adapter,_=setup
    service.handle(request());before=service.journal.lookup('cmd1')
    def failed(*args):raise NativeTransportError(diagnostic={'stage':'thread/items/list','cause':'websocket','errno':None})
    adapter.observe=failed
    raw,_=wire(service,request('results',cid='read1'));value=json.loads(raw)
    assert value['result']['code']=='native_transport_unavailable'
    assert value['result']['phase']=='native_observation_failed'
    assert service.journal.lookup('cmd1')==before and adapter.calls==1
    assert value['result']['acceptance']=='NOT_INFERRED'
