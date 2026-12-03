"""Independent contract/integration tests: real SQLite, inert native RPC only.

These tests do not open sockets, create/resume agents, or mutate a real product.
"""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

import pytest

from orchestrator.control import canonical
from orchestrator.native_agent_contract import NativeContractError
from orchestrator.native_executor import OPEN_PROJECT_SESSION, NativeExecutor, NativeRPC, NativeExecutionError, NativePreflightRejected
from orchestrator.remote_bridge import Journal

ENDPOINT = 'ws://127.0.0.1:49522'
THREAD = 'native-thread'


def task(cid='command-native-0001'):
    return {'command_id': cid, 'payload': {'title': 'Functional request',
            'instructions': 'Perform the already authorized functional correction.',
            'criteria': ['Install correction', 'Preserve prior data']}}


def native_turn(status='completed', outcome='completed', met=True):
    report = {'outcome': outcome, 'summary': 'Functional work reported.',
              'criteria': [{'id': 1, 'met': met, 'evidence': 'Installation log'},
                           {'id': 2, 'met': True, 'evidence': 'Prior data manifest'}]}
    return {'id': 'turn-original', 'status': status, 'items': [
        {'turnId': 'turn-original', 'item': {'id': 'final-item', 'type': 'agentMessage',
                                           'phase': 'final_answer', 'text': json.dumps(report)}}]}


class FakeRPC:
    def __init__(self):
        self.starts = []
        self.reads = []
        self.identities = []
        self.turn_value = native_turn(status='inProgress')
        self.start_value = {'turn': {'id': 'turn-original', 'status': 'inProgress'}}
        self.start_error = None
        self.session = None
        self.recovered = None
        self.recoveries = []

    def identity(self, thread_id, cwd):
        self.identities.append((thread_id, str(cwd)))
        return {'agent_status': 'idle', 'latest_turn_id': None}

    def open_session(self, thread_id, cwd, excluded):
        if isinstance(self.session, Exception):
            raise self.session
        return self.session or thread_id

    def start(self, thread_id, cwd, prompt, schema, **options):
        self.starts.append((thread_id, str(cwd), prompt, deepcopy(schema)))
        if self.start_error:
            raise self.start_error
        return deepcopy(self.start_value)

    def turn(self, thread_id, cwd, turn_id):
        self.reads.append((thread_id, str(cwd), turn_id))
        return deepcopy(self.turn_value)

    def recover_turn(self, thread_id, cwd, prompt_sha256, sent_since):
        self.recoveries.append((thread_id, str(cwd), prompt_sha256, sent_since))
        return self.recovered


@pytest.fixture
def native(tmp_path):
    product = tmp_path/'product'; product.mkdir()
    state = tmp_path/'control'; state.mkdir()
    journal = Journal(state/'journal.sqlite', 'machine-native', 'authority-native')
    rpc = FakeRPC()
    executor = NativeExecutor(journal, rpc_factory=lambda endpoint: rpc)
    request = task()
    retained = {'command_id': request['command_id'], 'request_json': canonical(request).decode()}
    return SimpleNamespace(product=product, journal=journal, rpc=rpc, executor=executor,
                           request=request, retained=retained)


def send(x):
    return x.executor.dispatch(ENDPOINT, THREAD, x.product, x.request)


def observe(x):
    return x.executor.observe(ENDPOINT, THREAD, x.product, {}, x.retained)


def test_one_native_dispatch_has_generic_prompt_and_no_product_artifacts(native):
    x = native
    state, ack = send(x)
    assert state == 'DELIVERED' and ack['technical_status'] == 'unknown'
    assert ack['acceptance'] == 'NOT_INFERRED' and len(x.rpc.starts) == 1
    prompt = x.rpc.starts[0][2]
    for marker in ('AIOrchestrator', '.orq', 'job_id', 'nonce', '[ORQ'):
        assert marker not in prompt
    assert list(x.product.iterdir()) == []
    row = x.executor._row(x.request['command_id'])
    assert row['turn_id'] == 'turn-original'
    assert row['prompt_sha256'] == hashlib.sha256(prompt.encode()).hexdigest()


def test_retry_and_restart_return_ack_without_second_start(native):
    x = native; first = send(x)
    assert send(x) == first
    x.executor = NativeExecutor(x.journal, rpc_factory=lambda endpoint: x.rpc)
    assert send(x) == first and len(x.rpc.starts) == 1


@pytest.mark.parametrize('change', ['content', 'endpoint', 'thread', 'cwd'])
def test_same_dispatch_different_content_or_binding_never_resends(native, change):
    x = native; send(x)
    endpoint, thread, cwd = ENDPOINT, THREAD, x.product
    if change == 'content': x.request['payload']['instructions'] = 'Different work'
    if change == 'endpoint': endpoint = 'ws://127.0.0.1:49523'
    if change == 'thread': thread = 'different-thread'
    if change == 'cwd': cwd = x.product.parent/'different-product'; cwd.mkdir()
    with pytest.raises(NativeExecutionError):
        x.executor.dispatch(endpoint, thread, cwd, x.request)
    assert len(x.rpc.starts) == 1


def test_lost_native_ack_retained_across_restart_and_never_replayed(native):
    x = native; x.rpc.start_error = OSError('response lost after server accepted')
    with pytest.raises(OSError): send(x)
    x.rpc.start_error = None
    x.executor = NativeExecutor(x.journal, rpc_factory=lambda endpoint: x.rpc)
    state, ack = send(x)
    assert state == 'UNCERTAIN' and ack['phase'] == 'native_ack_unknown'
    result, terminal = observe(x)
    assert terminal is None and result['technical_status'] == 'unknown'
    assert len(x.rpc.starts) == 1 and not x.rpc.reads


def test_cross_thread_start_ack_is_uncertain_and_not_replayed(native):
    x = native; x.rpc.start_value['threadId'] = 'different-thread'
    with pytest.raises(NativeContractError): send(x)
    assert send(x)[0] == 'UNCERTAIN' and len(x.rpc.starts) == 1


def test_state_inside_product_refused_before_any_dispatch(native):
    x = native
    inside = x.product/'state'; inside.mkdir()
    executor = NativeExecutor(Journal(inside/'journal.sqlite', 'local', 'authority'), rpc_factory=lambda endpoint: x.rpc)
    with pytest.raises(NativeExecutionError, match='fuera'):
        executor.dispatch(ENDPOINT, THREAD, x.product, x.request)
    assert not x.rpc.starts


def test_active_native_turn_does_not_release_ownership(native):
    x = native; send(x)
    result, state = observe(x)
    assert result['technical_status'] == 'running' and state is None
    assert x.executor._row(x.request['command_id'])['state'] == 'DELIVERED'


def test_no_row_is_unknown_not_a_new_dispatch(native):
    result, state = observe(native)
    assert result['technical_status'] == 'unknown' and state is None
    assert not native.rpc.starts and not native.rpc.reads


def test_terminal_valid_report_is_technical_only_and_hash_matches(native):
    x = native; send(x); x.rpc.turn_value = native_turn()
    result, state = observe(x)
    assert state == 'RECONCILED' and result['technical_status'] == 'succeeded'
    assert result['acceptance'] == 'NOT_INFERRED'
    evidence = result['evidence'][0]
    assert hashlib.sha256(evidence['content'].encode()).hexdigest() == evidence['sha256']
    body = json.loads(evidence['content'])
    assert body['report']['verification'] == 'DECLARED_ONLY'
    assert body['report']['acceptance'] == 'NOT_REVIEWED'
    assert body['report']['dependency_satisfied'] is False
    assert body['criteria_verification'] == 'DECLARED_NOT_INDEPENDENTLY_VERIFIED'
    x.rpc.turn_value['status'] = 'failed'
    assert observe(x) == (result, state) and len(x.rpc.reads) == 1
    assert not list(x.product.iterdir())


@pytest.mark.parametrize('status,outcome,met', [
    ('failed', 'completed', True), ('interrupted', 'completed', True),
    ('completed', 'failed', True), ('completed', 'blocked', False),
    ('completed', 'completed', False)])
def test_native_and_business_failure_cannot_be_promoted(native, status, outcome, met):
    x = native; send(x); x.rpc.turn_value = native_turn(status, outcome, met)
    result, state = observe(x)
    assert state == 'RECONCILED' and result['technical_status'] == 'failed'
    assert json.loads(result['evidence'][0]['content'])['report']['declared_outcome'] == outcome


@pytest.mark.parametrize('status', ['completed', 'failed', 'interrupted'])
@pytest.mark.parametrize('output', ['absent', 'invalid-json', 'multiple-final'])
def test_terminal_without_valid_report_fails_without_fabricated_claims(native, status, output):
    x = native; send(x); x.rpc.turn_value = native_turn(status)
    if output == 'absent': x.rpc.turn_value['items'] = []
    elif output == 'invalid-json': x.rpc.turn_value['items'][0]['item']['text'] = 'no JSON'
    else:
        duplicate = deepcopy(x.rpc.turn_value['items'][0]); duplicate['item']['id'] = 'another-final'
        x.rpc.turn_value['items'].append(duplicate)
    result, state = observe(x)
    assert result['technical_status'] == 'failed' and state == 'RECONCILED'
    report = json.loads(result['evidence'][0]['content'])['report']
    assert report['criteria'] == [] and report['verification'] == 'NOT_AVAILABLE'
    assert report['declared_outcome'] is None and report['dependency_satisfied'] is False


@pytest.mark.parametrize('change', ['native-id', 'item-turn', 'duplicate-item'])
def test_invalid_correlation_never_releases_or_fabricates_terminal(native, change):
    x = native; send(x); x.rpc.turn_value = native_turn()
    if change == 'native-id': x.rpc.turn_value['id'] = 'different-turn'
    elif change == 'item-turn': x.rpc.turn_value['items'][0]['turnId'] = 'different-turn'
    else: x.rpc.turn_value['items'].append(deepcopy(x.rpc.turn_value['items'][0]))
    with pytest.raises(ValueError): observe(x)
    assert x.executor._row(x.request['command_id'])['state'] == 'DELIVERED'


def test_public_evidence_redacts_secrets_but_private_journal_keeps_exact_return(native):
    x = native; send(x); x.rpc.turn_value = native_turn()
    report = json.loads(x.rpc.turn_value['items'][0]['item']['text'])
    report['summary'] = 'password=secret-fixture-value'
    x.rpc.turn_value['items'][0]['item']['text'] = json.dumps(report)
    result, _ = observe(x)
    assert 'secret-fixture-value' not in canonical(result).decode()
    assert 'secret-fixture-value' in x.executor._row(x.request['command_id'])['native_json']


class ScriptRPC(NativeRPC):
    """Exercises pagination/preflight without any WebSocket."""
    def __init__(self, actions):
        self.actions = iter(actions); self.calls = []

    @contextmanager
    def session(self, *, read_only=False):
        def rpc(method, params):
            self.calls.append((method, params))
            expected, reply = next(self.actions)
            assert method == expected
            return deepcopy(reply)
        yield rpc


def identity_reply(cwd='/product'):
    return ('thread/read', {'thread': {'id': THREAD, 'cwd': cwd}})


def session_reply(thread, status, *, cwd='/product', source='vscode'):
    return ('thread/read', {'thread': {'id': thread, 'cwd': cwd, 'source': source, 'status': {'type': status}}})


def test_open_session_uses_only_loaded_interactive_thread_in_bound_project():
    rpc = ScriptRPC([
        session_reply(THREAD, 'notLoaded'),
        ('thread/loaded/list', {'data': ['new', 'other', 'worker', 'excluded']}),
        session_reply('new', 'idle'),
        session_reply('other', 'idle', cwd='/other'),
        session_reply('worker', 'idle', source={'subagent': 'worker'}),
    ])
    assert rpc.open_session(THREAD, '/product', ('excluded',)) == 'new'
    assert [request['threadId'] for method, request in rpc.calls if method == 'thread/read'] == [
        THREAD, 'new', 'other', 'worker']
    pinned = ScriptRPC([session_reply(THREAD, 'idle')])
    assert pinned.open_session(THREAD, '/product') == THREAD


@pytest.mark.parametrize(('inventory', 'rows', 'reason'), [
    ({'data': []}, [], 'native_session_unloaded'),
    ({'data': ['one', 'two']}, [session_reply('one', 'idle'), session_reply('two', 'active')], 'native_session_ambiguous'),
    ({'data': ['one'], 'nextCursor': 'more'}, [], 'native_session_inventory_incomplete'),
])
def test_open_session_rejects_unsafe_selection(inventory, rows, reason):
    rpc = ScriptRPC([session_reply(THREAD, 'notLoaded'), ('thread/loaded/list', inventory), *rows])
    with pytest.raises(NativePreflightRejected) as failure:
        rpc.open_session(THREAD, '/product')
    assert failure.value.reason == reason


def test_session_unloaded_between_selection_and_start_never_starts_a_turn():
    rpc = ScriptRPC([session_reply('new', 'notLoaded')])
    with pytest.raises(NativePreflightRejected) as failure:
        rpc.start('new', '/product', 'Test', {}, require_loaded=True)
    assert failure.value.reason == 'native_session_unloaded'
    assert len(rpc.calls) == 1


def test_retirement_requires_unloaded_exact_thread_in_native_archive():
    _, original = session_reply(THREAD, 'notLoaded')
    original['thread']['path'] = '/sessions/record.jsonl'
    _, archived = session_reply(THREAD, 'notLoaded')
    archived['thread']['path'] = '/archived_sessions/record.jsonl'
    rpc = ScriptRPC([
        ('thread/read', original),
        ('thread/turns/list', {'data': [], 'nextCursor': None}),
        ('thread/archive', {}),
        ('thread/read', archived),
        ('thread/list', {'data': [{'id': THREAD, 'cwd': '/product'}], 'nextCursor': None}),
    ])
    assert rpc.retire_unloaded(THREAD, '/product', apply=True)
    assert rpc.calls[2] == ('thread/archive', {'threadId': THREAD})
    assert all(method != 'turn/start' for method, _ in rpc.calls)
    busy = ScriptRPC([session_reply(THREAD, 'active')])
    with pytest.raises(NativeExecutionError):
        busy.retire_unloaded(THREAD, '/product', apply=True)
    assert len(busy.calls) == 1


def test_retired_application_test_returns_signed_unknown_and_releases_only_remote_shadow(env, tmp_path, monkeypatch):
    from orchestrator import remote_bridge as rb
    from orchestrator.native_retirement import APPLICATION_TEST, PHASE, retire
    from test_remote_bridge import SECRET, request, wire

    rpc = FakeRPC()
    rpc.start_error = OSError('response lost')
    monkeypatch.setattr(NativeRPC, 'identity', lambda self, *a: rpc.identity(*a))
    monkeypatch.setattr(NativeRPC, 'start', lambda self, *a, **kw: rpc.start(*a, **kw))
    monkeypatch.setattr(NativeRPC, 'recover_turn', lambda *a: None)
    retired = []
    def retire_unloaded(self, thread, cwd, *, apply):
        if apply:
            retired.append(thread)
        return apply
    monkeypatch.setattr(NativeRPC, 'retire_unloaded', retire_unloaded)
    binding = rb.Binding('demo', 'a1', THREAD, 'codex', ('dispatch', 'results'), True, True, native_endpoint=ENDPOINT)
    config = rb.BridgeConfig('vm1', 'central', tmp_path/'bridge.json', tmp_path, (binding,), enabled=True)
    journal = Journal(tmp_path/'journal.sqlite', 'vm1', 'central')
    service = rb.BridgeService(config, journal, rb.LocalAdapter(env.cfg, env.db, env.herdr, None),
                               SECRET, clock=lambda: 1000)
    identity = {'project_id': 'demo', 'agent_id': 'a1', 'thread_id': THREAD}
    dispatch = request(**identity)
    dispatch['payload']['instructions'] = APPLICATION_TEST + ' Keep it read-only.'
    assert json.loads(wire(service, dispatch)[0])['status'] == 'UNCERTAIN'
    assert not retire(service, 'cmd1', THREAD)['applied']
    with pytest.raises(rb.RemoteBridgeError):
        retire(service, 'cmd1', 'wrong-thread', apply=True)
    assert not retired
    before = service.adapter.native._row('cmd1')
    result = retire(service, 'cmd1', THREAD, apply=True)
    assert retire(service, 'cmd1', THREAD, apply=True) == result
    assert retired == [THREAD] and service.adapter.native._row('cmd1') == before
    journal.finish('cmd1', 'DELIVERED', {'technical_status': 'succeeded'})
    raw, signature = wire(service, request('results', 'poll1', **identity))
    assert signature['X-AIO-Signature'] == rb.sign_response(SECRET, '1000', 'a' * 32, raw)
    response = json.loads(raw)['result']
    assert response['technical_status'] == 'unknown' and response['phase'] == PHASE
    assert env.db.one("SELECT status FROM jobs WHERE dedup_key='remote:vm1:cmd1'")[0] == 'cancelled'
    assert json.loads(wire(service, dispatch)[0])['status'] == 'WITHDRAWN'
    assert len(rpc.starts) == 1

@pytest.mark.parametrize('duplicate', [False, True])
def test_ack_recovery_matches_exact_input_in_a_bounded_original_thread(duplicate):
    payload = 'Entregar resultado\nReferencia de entrega de esta solicitud: test-id'
    digest = hashlib.sha256(payload.encode()).hexdigest()
    turns = [{'id': 'unrelated', 'status': 'completed', 'startedAt': 104},
             {'id': 'turn-original', 'status': 'completed', 'startedAt': 103},
             {'id': 'older', 'status': 'completed', 'startedAt': 99}]
    def user_items(turn, *texts):
        data = [{'turnId': turn, 'item': {'type': 'userMessage', 'content': [{'type': 'text', 'text': text}]}}
                for text in texts]
        return ('thread/items/list', {'data': data, 'nextCursor': None})

    rpc = ScriptRPC([identity_reply(), ('thread/turns/list', {'data': turns, 'nextCursor': 'unused-older'}),
                     user_items('unrelated', payload if duplicate else payload + '.', payload),
                     user_items('turn-original', payload, 'Mensaje posterior')])
    assert rpc.recover_turn(THREAD, '/product', digest, 102.5) == (None if duplicate else 'turn-original')
    assert {method for method, _ in rpc.calls} == {'thread/read', 'thread/turns/list', 'thread/items/list'}


def test_rpc_start_preserves_scope_and_has_no_security_or_model_overrides():
    rpc = ScriptRPC([identity_reply(), ('thread/turns/list', {'data': [], 'nextCursor': None}),
                     ('turn/start', {'turn': {'id': 'turn-1', 'status': 'inProgress'}})])
    rpc.start(THREAD, '/product', 'Functional task', {'type': 'object'})
    params = rpc.calls[-1][1]
    assert set(params) == {'threadId', 'input', 'outputSchema'}
    assert params['input'] == [{'type': 'text', 'text': 'Functional task', 'text_elements': []}]
    assert not any(m in ('thread/start', 'thread/resume', 'turn/steer') for m, _ in rpc.calls)


def test_rpc_busy_thread_never_gets_second_turn():
    rpc = ScriptRPC([identity_reply(), ('thread/turns/list', {
        'data': [{'id': 'busy-turn', 'status': 'inProgress'}], 'nextCursor': None})])
    with pytest.raises(NativeExecutionError): rpc.start(THREAD, '/product', 'Task', {})
    assert not any(m == 'turn/start' for m, _ in rpc.calls)


def test_rpc_turn_paginates_own_turn_and_retains_only_own_final_answer():
    final = native_turn()['items'][0]
    rpc = ScriptRPC([identity_reply(),
        ('thread/turns/list', {'data': [{'id': 'newer-turn', 'status': 'completed'}], 'nextCursor': 'p2'}),
        ('thread/turns/list', {'data': [{'id': 'turn-original', 'status': 'completed'}], 'nextCursor': None}),
        ('thread/items/list', {'data': [{'turnId': 'turn-original', 'item': {'id': 'tool', 'type': 'commandExecution'}}], 'nextCursor': 'items2'}),
        ('thread/items/list', {'data': [final], 'nextCursor': None})])
    result = rpc.turn(THREAD, '/product', 'turn-original')
    assert result['items'] == [final] and result['id'] == 'turn-original'
    assert rpc.calls[2][1]['cursor'] == 'p2' and rpc.calls[4][1]['cursor'] == 'items2'


def test_rpc_refuses_wrong_thread_before_any_turn_read():
    rpc = ScriptRPC([('thread/read', {'thread': {'id': 'foreign', 'cwd': '/product'}})])
    with pytest.raises(NativeExecutionError): rpc.turn(THREAD, '/product', 'turn-original')
    assert len(rpc.calls) == 1


def test_rpc_rejects_foreign_tool_entry_not_just_foreign_final():
    rpc = ScriptRPC([identity_reply(),
        ('thread/turns/list', {'data': [{'id': 'turn-original', 'status': 'completed'}], 'nextCursor': None}),
        ('thread/items/list', {'data': [{'turnId': 'foreign', 'item': {'id': 'tool', 'type': 'commandExecution'}}], 'nextCursor': None})])
    with pytest.raises(NativeExecutionError): rpc.turn(THREAD, '/product', 'turn-original')

# End-to-end through the existing primary queue and closure store. A native turn
# replaces only delivery/result I/O, not reservations, authorization or acceptance.
from test_orchestrator import env
from test_local_agent_bridge import Native as HerdrFixture, enqueue
from orchestrator.local_agent_bridge import LocalAgentConfig, LocalAgentBridge
from orchestrator.remote_machines import RemoteMachineManager


@pytest.fixture
def native_queue(env, monkeypatch):
    rpc = FakeRPC()
    monkeypatch.setattr(NativeRPC, 'identity', lambda self, *a: rpc.identity(*a))
    monkeypatch.setattr(NativeRPC, 'open_session', lambda self, *a: rpc.open_session(*a))
    monkeypatch.setattr(NativeRPC, 'start', lambda self, *a, **kw: rpc.start(*a, **kw))
    monkeypatch.setattr(NativeRPC, 'turn', lambda self, *a: rpc.turn(*a))
    monkeypatch.setattr(NativeRPC, 'recover_turn', lambda self, *a: rpc.recover_turn(*a))
    setting = LocalAgentConfig('local-primary', 'aio', 'codex', THREAD, str(env.proj),
        'wOwn:p1', 'wOwn:p1', 'terminal-own', 'wOwn', True, True, True, ENDPOINT)
    cfg = replace(env.cfg, local_agent_bridge=setting)
    def forbidden(*a, **kw):
        pytest.fail('Native local integration must not request external network or secrets')
    manager = RemoteMachineManager(cfg, transport=SimpleNamespace(call=forbidden), secret_provider=forbidden)
    manager.bind_queue(env.db)
    h = HerdrFixture(env.proj)
    manager.local_bridge = LocalAgentBridge(manager, h); manager.local_bridge.register()
    machine = manager.get_machine('local-primary')
    machine = manager.verify(machine['id'], machine['revision'], 'owner', 'verify-native-00001')
    manager.action(machine['id'], 'activate', machine['revision'], 'activate-native-0001', 'owner')
    manager.git_channel_guard = lambda target: (True, '')
    manager.git_execution_test = lambda *args: 'git_authorized_work'
    return SimpleNamespace(m=manager, db=env.db, cfg=cfg, h=h, rpc=rpc)


def one_criterion_turn(status='completed', outcome='completed', met=True):
    value = native_turn(status, outcome, met)
    body = json.loads(value['items'][0]['item']['text']); body['criteria'] = body['criteria'][:1]
    value['items'][0]['item']['text'] = json.dumps(body)
    return value


def test_withdrawal_projection_preserves_old_uncertainty_and_never_releases_successor(native_queue):
    from orchestrator.native_retirement import PHASE

    x = native_queue
    x.rpc.start_error = OSError('ack lost')
    first = enqueue(x)
    second = enqueue(x, 'next-after-retirement-01')
    assert x.db.reserve_next() == first
    x.m.dispatch_queued(first)
    remote = x.m.queued_remote_job('local-primary', first)
    identity = remote['identity']
    content = json.dumps({**identity, 'source': PHASE, 'archived_thread_id': identity['thread_id'],
                          'history_outcome': 'UNKNOWN', 'archived_and_unloaded': True})
    receipt = {'schema': 'aiorq-remote-receipt/1', 'identity': identity, 'receipt_id': 'withdrawal-1',
               'sequence': 1, 'technical_status': 'unknown', 'summary': 'Original thread archived.', 'control': None,
               'evidence': [{'id': 'withdrawal:' + remote['id'], 'kind': 'result', 'content': content,
                             'sha256': hashlib.sha256(content.encode()).hexdigest()}]}
    x.m._closures().record_receipt(identity, receipt)
    intent = x.db.intent(first, 'send_prompt')
    remote.update(result={**receipt, 'phase': PHASE}, status='unknown', last_error='')
    x.m._sync_queue_job(remote)
    assert x.db.job(first)['status'] == 'uncertain' and x.db.reserve_next() is None
    x.m.git_execution_test = lambda *args: 'git_application_test'
    x.m._sync_queue_job(remote)
    assert x.db.job(first)['status'] == 'cancelled' and x.db.intent(first, 'send_prompt') == intent
    assert json.loads(x.db.job(first)['result_json'])['technical_status'] == 'unknown'
    assert not x.m.queue_completion_valid(x.db.job(first))
    assert x.db.reserve_next() == second
    x.m._sync_queue_job(remote)
    assert {row['job_id'] for row in x.db.reservations()} == {second}
    assert len(x.rpc.starts) == 1


def test_queue_native_dispatch_final_receipt_no_duplicate_and_no_acceptance(native_queue):
    x = native_queue; jid = enqueue(x)
    assert x.db.reserve_next() == jid
    x.m.dispatch_queued(jid); x.m.dispatch_queued(jid)
    assert len(x.rpc.starts) == 1 and not x.h.prompts
    remote = x.m.queued_remote_job('local-primary', jid)
    x.m.refresh_job('local-primary', remote['id'], 'owner')
    assert x.db.reservations() and x.db.job(jid)['status'] != 'succeeded'
    x.rpc.turn_value = one_criterion_turn()
    x.m.refresh_job('local-primary', remote['id'], 'owner')
    assert x.db.job(jid)['status'] == 'succeeded' and not x.db.reservations()
    closure = x.m._closures().get(remote['id'])
    assert closure['acceptance'] == 'NOT_REVIEWED' and not closure['dependency_satisfied']
    assert not x.m.queue_completion_valid(x.db.job(jid))
    assert not (x.cfg.local_agent_bridge.project_path and __import__('pathlib').Path(x.cfg.local_agent_bridge.project_path).joinpath('.orq').exists())
    assert len(x.db.jobs()) == 1
    nextid = enqueue(x, 'next-native-request-0001'); assert x.db.reserve_next() == nextid
    x.m.refresh_job('local-primary', remote['id'], 'owner')
    assert {r['job_id'] for r in x.db.reservations()} == {nextid}
    assert len(x.rpc.starts) == 1


def test_queue_selects_open_thread_once_and_reads_the_same_thread_after_restart(native_queue):
    x = native_queue
    x.rpc.session = 'interactive-new'
    jid = enqueue(x)
    assert x.db.reserve_next() == jid
    x.m.dispatch_queued(jid)
    remote = x.m.queued_remote_job('local-primary', jid)
    assert remote['session_policy'] == OPEN_PROJECT_SESSION
    assert remote['identity']['thread_id'] == THREAD
    assert remote['result']['execution_thread_id'] == 'interactive-new'
    assert [start[0] for start in x.rpc.starts] == ['interactive-new']
    x.rpc.session = 'interactive-next'
    x.m.local_bridge = LocalAgentBridge(x.m, x.h)
    x.m.dispatch_queued(jid)
    x.rpc.turn_value = one_criterion_turn()
    x.m.refresh_job('local-primary', remote['id'], 'owner')
    receipt = x.m._closures().get(remote['id'])['receipt']
    content = json.loads(receipt['evidence'][0]['content'])
    assert content['execution_thread_id'] == 'interactive-new'
    assert [read[0] for read in x.rpc.reads] == ['interactive-new']
    assert [start[0] for start in x.rpc.starts] == ['interactive-new']
    assert not x.db.reservations()


def test_queue_releases_ambiguous_open_selection_only_with_no_send_receipt(native_queue):
    x = native_queue
    x.rpc.session = NativePreflightRejected('Varias sesiones', reason='native_session_ambiguous')
    jid = enqueue(x)
    assert x.db.reserve_next() == jid
    x.m.dispatch_queued(jid)
    remote = x.m.queued_remote_job('local-primary', jid)
    assert not x.rpc.starts and x.db.reservations()
    x.m.refresh_job('local-primary', remote['id'], 'owner')
    closure = x.m._closures().get(remote['id'])
    proof = json.loads(closure['receipt']['evidence'][0]['content'])
    assert proof['turn_start_sent'] is False
    assert x.db.job(jid)['status'] == 'failed' and not x.db.reservations()


@pytest.mark.parametrize('lost_ack', [False, True])
def test_remote_bridge_keeps_configured_authority_and_reuses_resolved_session(env, tmp_path, monkeypatch, lost_ack):
    from orchestrator import remote_bridge as rb
    from test_remote_bridge import SECRET, request, wire

    rpc = FakeRPC()
    rpc.session = 'vscode-remote'
    if lost_ack:
        rpc.start_error = OSError('response lost after accepting the input')
    def former_thread_unavailable(*args):
        raise NativeExecutionError('The former thread cannot answer the history call')
    monkeypatch.setattr(NativeRPC, 'identity', former_thread_unavailable)
    monkeypatch.setattr(NativeRPC, 'open_session', lambda self, *a: rpc.open_session(*a))
    monkeypatch.setattr(NativeRPC, 'start', lambda self, *a, **kw: rpc.start(*a, **kw))
    monkeypatch.setattr(NativeRPC, 'turn', lambda self, *a: rpc.turn(*a))
    monkeypatch.setattr(NativeRPC, 'recover_turn', lambda self, *a: rpc.recover_turn(*a))
    binding = rb.Binding('demo', 'a1', THREAD, 'codex', ('dispatch', 'status', 'results'), True, True,
                         native_endpoint=ENDPOINT)
    config = rb.BridgeConfig('vm1', 'central', tmp_path/'bridge.json', tmp_path, (binding,), enabled=True)
    service = rb.BridgeService(config, Journal(tmp_path/'journal.sqlite', 'vm1', 'central'),
                               rb.LocalAdapter(env.cfg, env.db, env.herdr, None), SECRET, clock=lambda: 1000)
    identity = {'project_id': 'demo', 'agent_id': 'a1', 'thread_id': THREAD}
    cap_bytes, _ = wire(service, request('capabilities', 'probe', project_id='demo'))
    assert json.loads(cap_bytes)['result']['projects'][0]['agents'][0]['session_policy'] == OPEN_PROJECT_SESSION
    dispatch = request(**identity)
    dispatch['payload']['session_policy'] = OPEN_PROJECT_SESSION
    raw, headers = wire(service, dispatch)
    reply = json.loads(raw)
    assert headers['X-AIO-Signature'] == rb.sign_response(SECRET, '1000', 'a' * 32, raw)
    assert reply['status'] == ('UNCERTAIN' if lost_ack else 'DELIVERED') and reply['thread_id'] == THREAD
    if not lost_ack:
        assert reply['result']['execution_thread_id'] == rpc.session
    rpc.session = 'another-window'
    assert json.loads(wire(service, dispatch)[0]) == reply
    if lost_ack:
        rpc.recovered = 'turn-original'
    rpc.turn_value = one_criterion_turn()
    returned = json.loads(wire(service, request('results', 'poll1', **identity))[0])
    assert returned['result']['technical_status'] == 'succeeded'
    assert returned['result']['execution_thread_id'] == 'vscode-remote'
    assert bool(returned['result'].get('ack_recovered')) is lost_ack
    assert [entry[0] for entry in rpc.starts] == ['vscode-remote']
    assert [entry[0] for entry in rpc.reads] == ['vscode-remote']


def test_remote_ambiguous_codex_session_yields_signed_no_send_and_unblocks_next(env, tmp_path, monkeypatch):
    from orchestrator import remote_bridge as rb
    from test_remote_bridge import SECRET, request, wire

    def ambiguous(*args):
        raise NativePreflightRejected('Ambiguous', reason='native_session_ambiguous')
    monkeypatch.setattr(NativeRPC, 'open_session', ambiguous)
    monkeypatch.setattr(NativeRPC, 'start', lambda *a, **kw: pytest.fail('must not start a turn'))
    binding = rb.Binding('demo', 'a1', THREAD, 'codex', ('dispatch', 'status', 'results'), True, True,
                         native_endpoint=ENDPOINT)
    config = rb.BridgeConfig('vm1', 'central', tmp_path/'bridge.json', tmp_path, (binding,), enabled=True)
    journal = Journal(tmp_path/'journal.sqlite', 'vm1', 'central')
    service = rb.BridgeService(config, journal, rb.LocalAdapter(env.cfg, env.db, env.herdr, None),
                               SECRET, clock=lambda: 1000)
    identity = {'project_id': 'demo', 'agent_id': 'a1', 'thread_id': THREAD}
    for command, probe in [('write1', 'poll1'), ('write2', 'poll2')]:
        dispatch = request('dispatch', command, **identity)
        dispatch['payload']['session_policy'] = OPEN_PROJECT_SESSION
        denied = json.loads(wire(service, dispatch)[0])
        assert denied['status'] == 'BLOCKED'
        assert denied['result']['phase'] == 'native_pre_send_rejected'
        fetch = request('results', probe, **identity)
        fetch['payload']['dispatch_id'] = command
        raw, headers = wire(service, fetch)
        assert headers['X-AIO-Signature'] == rb.sign_response(SECRET, '1000', 'a' * 32, raw)
        result = json.loads(raw)['result']
        assert result['technical_status'] == 'failed'
        assert json.loads(result['evidence'][0]['content'])['turn_start_sent'] is False
        assert journal.lookup(command)['state'] == 'RECONCILED'


@pytest.mark.parametrize('status,output', [('completed', 'absent'), ('failed', 'absent'), ('completed', 'unmet')])
def test_queue_terminal_without_valid_success_fails_and_releases_only_own_turn(native_queue, status, output):
    x = native_queue; jid = enqueue(x); assert x.db.reserve_next() == jid
    x.m.dispatch_queued(jid); remote = x.m.queued_remote_job('local-primary', jid)
    x.rpc.turn_value = one_criterion_turn(status=status, met=False)
    if output == 'absent': x.rpc.turn_value['items'] = []
    x.m.refresh_job('local-primary', remote['id'], 'owner')
    assert x.db.job(jid)['status'] == 'failed' and not x.db.reservations()
    assert x.m._closures().get(remote['id'])['acceptance'] == 'NOT_REVIEWED'


def test_queue_lost_start_ack_restart_does_not_create_second_turn(native_queue):
    x = native_queue; jid = enqueue(x); assert x.db.reserve_next() == jid
    x.rpc.session = 'open-before-lost-ack'
    x.rpc.start_error = OSError('Lost start reply')
    x.m.dispatch_queued(jid)
    assert len(x.rpc.starts) == 1 and x.db.reservations()
    x.rpc.start_error = None
    x.rpc.session = 'open-after-lost-ack'
    x.m.local_bridge = LocalAgentBridge(x.m, x.h); x.m.local_bridge.register()
    x.m.dispatch_queued(jid)
    remote = x.m.queued_remote_job('local-primary', jid)
    x.m.refresh_job('local-primary', remote['id'], 'owner')
    assert len(x.rpc.starts) == 1 and x.db.reservations()
    assert x.rpc.starts[0][0] == 'open-before-lost-ack'
    assert x.db.job(jid)['status'] != 'succeeded' and len(x.db.jobs()) == 1


def test_lost_ack_recovers_original_and_lets_next_job_dispatch(native_queue):
    x = native_queue
    first = enqueue(x)
    second = enqueue(x, 'next-session-recovery-0001')
    assert x.db.reserve_next() == first
    x.rpc.session = 'original-open'
    x.rpc.start_error = OSError('lost acknowledged response')
    x.m.dispatch_queued(first)
    remote = x.m.queued_remote_job('local-primary', first)
    assert x.db.reserve_next() is None
    assert first in x.db.job(second)['status_detail']
    x.rpc.session = 'new-open'
    x.rpc.start_error = None
    x.rpc.recovered = 'turn-original'
    x.rpc.turn_value = one_criterion_turn()
    x.m.clock = lambda: remote['updated_at'] + 120
    x.m.refresh_due()
    record = x.m.queued_remote_job('local-primary', first)
    assert record['result']['ack_recovered'] is True
    assert record['result']['execution_thread_id'] == 'original-open'
    assert x.db.job(first)['status'] == 'succeeded'
    digest = hashlib.sha256(x.rpc.starts[0][2].encode()).hexdigest()
    assert x.rpc.recoveries[0][0] == 'original-open' and x.rpc.recoveries[0][2] == digest
    assert x.db.reserve_next() == second
    x.m.dispatch_queued(second)
    assert [call[0] for call in x.rpc.starts] == ['original-open', 'new-open']
    assert x.rpc.starts[0][2] != x.rpc.starts[1][2]


def test_remote_late_dispatch_state_does_not_reopen_reconciled_receipt(native):
    j = native.journal
    request = {**native.request, 'idempotency_key': native.request['command_id'], 'project_id': 'demo'}
    row, _ = j.claim(request, 'binding')
    j.finish(row['command_id'], 'RECONCILED', {'technical_status': 'succeeded'})
    j.finish(row['command_id'], 'UNCERTAIN', {'technical_status': 'unknown'})
    result = j.lookup(row['command_id'])
    assert result['state'] == 'RECONCILED' and json.loads(result['result_json'])['technical_status'] == 'succeeded'


def test_queue_stop_or_permission_revoke_preserves_old_result_but_blocks_new(native_queue):
    x = native_queue; jid = enqueue(x); assert x.db.reserve_next() == jid
    x.m.dispatch_queued(jid); remote = x.m.queued_remote_job('local-primary', jid)
    x.db.set_paused(True, 'owner')
    config = replace(x.cfg.local_agent_bridge, dispatch_enabled=False, handoff_confirmed=False)
    x.m.cfg = replace(x.cfg, local_agent_bridge=config)
    x.m.local_bridge = LocalAgentBridge(x.m, x.h)
    x.rpc.turn_value = one_criterion_turn()
    x.m.refresh_job('local-primary', remote['id'], 'owner')
    assert x.db.job(jid)['status'] == 'succeeded' and x.db.paused() and not x.db.reservations()
    x.db.set_paused(False, 'owner'); nextid = enqueue(x, 'revoked-native-request-1')
    assert x.db.reserve_next() is None and x.db.job(nextid)['attempts'] == 0
    assert len(x.rpc.starts) == 1

class SocketFixture:
    def __init__(self, replies):
        self.replies = iter(replies); self.sent = []
    def __enter__(self): return self
    def __exit__(self, *exc): return False
    def send(self, text): self.sent.append(json.loads(text))
    def recv(self, **kwargs):
        value = next(self.replies)
        if isinstance(value, Exception): raise value
        return json.dumps(value)


def test_socket_rpc_correlates_ids_and_does_not_turn_notification_into_ack():
    ws = SocketFixture([
        {'method': 'notice', 'params': {'unrelated': True}},
        {'id': 1, 'result': {'userAgent': 'fixture'}},
        {'id': 2, 'result': {'thread': {'id': THREAD, 'cwd': '/product'}}},
        {'id': 3, 'result': {'data': [], 'nextCursor': None}},
        {'method': 'turn/started', 'params': {'turn': {'id': 'not-an-ack', 'status': 'inProgress'}}},
        {'id': 4, 'result': {'turn': {'id': 'turn-acked', 'status': 'inProgress'}}},
    ])
    calls = []
    def connector(uri, **kwargs): calls.append((uri, kwargs)); return ws
    result = NativeRPC(ENDPOINT, connector=connector).start(THREAD, '/product', 'task', {'type': 'object'})
    assert result['turn']['id'] == 'turn-acked'
    assert len(calls) == 1 and calls[0][1]['proxy'] is None
    assert [m['method'] for m in ws.sent] == ['initialize', 'initialized', 'thread/read', 'thread/turns/list', 'turn/start']


@pytest.mark.parametrize(('operation', 'status', 'error_thread', 'code', 'allowed'), [
    ('identity', 'idle', THREAD, -32600, True),
    ('start', 'idle', THREAD, -32600, True),
    ('start', 'idle', 'another-thread', -32600, False),
    ('start', 'idle', THREAD, -32603, False),
    ('start', 'active', THREAD, -32600, False),
])
def test_fresh_native_thread_requires_its_exact_idle_and_unmaterialized_reply(operation, status, error_thread, code, allowed):
    _, metadata = session_reply(THREAD, status)
    ws = SocketFixture([
        {'id': 1, 'result': {}},
        {'id': 2, 'result': metadata},
        {'id': 3, 'error': {'code': code, 'message':
            f'thread {error_thread} is not materialized yet; thread/turns/list is unavailable before first user message'}},
        {'id': 4, 'result': {'turn': {'id': 'first-turn', 'status': 'inProgress'}}},
    ])
    rpc = NativeRPC(ENDPOINT, connector=lambda *a, **k: ws)
    if operation == 'identity':
        assert rpc.identity(THREAD, '/product') == {'agent_status': 'idle', 'latest_turn_id': None}
    elif allowed:
        assert rpc.start(THREAD, '/product', 'task', {}, require_loaded=True)['turn']['id'] == 'first-turn'
    else:
        with pytest.raises(NativePreflightRejected):
            rpc.start(THREAD, '/product', 'task', {})
    assert sum(message['method'] == 'turn/start' for message in ws.sent) == (operation == 'start' and allowed)


def test_socket_rpc_never_answers_approval_or_tool_request():
    ws = SocketFixture([{'id': 1, 'result': {}},
                        {'id': 98, 'method': 'item/commandExecution/requestApproval', 'params': {'command': 'not authorized'}}])
    with pytest.raises(NativeExecutionError):
        NativeRPC(ENDPOINT, connector=lambda *a, **k: ws).identity(THREAD, '/product')
    assert not any('result' in message or 'error' in message for message in ws.sent)
    assert not any(message['method'] == 'turn/start' for message in ws.sent)


def test_socket_rpc_error_is_sanitized_not_interpreted_as_output():
    ws = SocketFixture([{'id': 1, 'result': {}}, {'id': 2, 'error': {'message': 'password=secret-native-error'}}])
    with pytest.raises(NativeExecutionError) as caught:
        NativeRPC(ENDPOINT, connector=lambda *a, **k: ws).identity(THREAD, '/product')
    assert 'secret-native-error' not in str(caught.value)


@pytest.mark.parametrize('endpoint', ['wss://remote.example/', 'ws://localhost:49522',
    'ws://user:secret@127.0.0.1:49522', 'ws://127.0.0.1:49522/?token=private'])
def test_socket_transport_never_widens_configured_local_access(endpoint):
    with pytest.raises(ValueError): NativeRPC(endpoint, connector=lambda *a, **k: pytest.fail('must not connect'))


def test_maximum_unicode_report_completes_without_sanitizer_budget_error(native):
    x=native
    x.request['payload']['criteria']=['Functional criterion']*100
    x.retained['request_json']=canonical(x.request).decode()
    send(x)
    body={'outcome':'completed','summary':'\U0001f600'*2000,
          'criteria':[{'id':i,'met':True,'evidence':'\U0001f600'*70} for i in range(1,101)]}
    x.rpc.turn_value=native_turn()
    x.rpc.turn_value['items'][0]['item']['text']=json.dumps(body)
    result,state=observe(x)
    assert state=='RECONCILED' and result['technical_status']=='succeeded'
    assert len(canonical(result))<200000 and len(result['evidence'][0]['content'].encode())<128000


def test_pre_send_refusal_reconciles_no_effects_without_replaying(native):
    from orchestrator.native_executor import NativePreflightRejected
    x=native;x.rpc.start_error=NativePreflightRejected('preflight failed before send')
    status,ack=send(x)
    assert status=='BLOCKED'
    assert x.executor._row(x.request['command_id'])['state']=='PRE_SEND_REJECTED'
    x.rpc.start_error=None
    assert send(x)[0]=='BLOCKED' and len(x.rpc.starts)==1
    result,state=observe(x)
    assert state=='RECONCILED' and result['technical_status']=='failed'
    assert not x.rpc.reads
    assert 'no se envió' in result['summary']


@pytest.mark.parametrize('row',[{}, {'id':'bad-turn','status':'unknown'}, {'id':123,'status':'completed'},'malformed'])
def test_malformed_preflight_turns_never_send(row):
    from orchestrator.native_executor import NativePreflightRejected
    rpc=ScriptRPC([identity_reply(),('thread/turns/list',{'data':[row],'nextCursor':None})])
    with pytest.raises(NativePreflightRejected): rpc.start(THREAD,'/product','Task',{})
    assert not any(method=='turn/start' for method,_ in rpc.calls)
