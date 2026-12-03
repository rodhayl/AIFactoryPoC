"""Full existing ingress/queue/signed wire + local owner; synthetic transports."""
from dataclasses import replace
import json

import httpx
import pytest

from orchestrator import continuation_messages as cm
from orchestrator import remote_bridge as rb
from orchestrator.local_agent_bridge import LocalAgentBridge
from orchestrator.remote_machines import BridgeTransport, RemoteMachineError, RemoteMachineManager
from orchestrator.remote_git import REQUEST_SCHEMA, requests
from test_remote_bridge import local as remote_owner, setup, SECRET
from test_local_agent_bridge import local as local_owner, enqueue, receipt
from test_orchestrator import env
from test_remote_git import channel, remote_manager, enable, add, tick, exported, request, action


def connect(x, owner, tmp_path, lost=False):
    m = x.remote
    original, adapter, native, _, _ = owner
    native.thread = '123abc-thread'
    cfg = replace(original.cfg, machine_id='machine', authority_id=m.authority_id,
                  bindings=(replace(original.cfg.bindings[0], thread_id=native.thread),))
    svc = rb.BridgeService(cfg, rb.Journal(tmp_path/'continuation-wire.sqlite', 'machine', m.authority_id), adapter, SECRET, clock=lambda:1000)
    calls, lose = [], [lost]
    def handler(req):
        op = json.loads(req.content)['operation']
        calls.append(op)
        body, headers = svc.handle_wire(req.headers, req.content)
        if op == 'continue_conversation' and lose[0]:
            lose[0] = False
            raise httpx.ReadTimeout('Synthetic loss after effect', request=req)
        return httpx.Response(200, content=body, headers=headers)
    wire = httpx.Client(transport=httpx.MockTransport(handler))
    m.transport = BridgeTransport(client=wire, resolver=lambda *a,**k:[(0,0,0,'',('100.64.0.8',9444))], clock=lambda:1000)
    machine = m.get_machine('machine')
    m.verify('machine', machine['revision'], 'owner', 'verify-message-wire')
    return svc, wire, calls


def queued(channel, remote_owner, tmp_path, lost=False):
    x = channel
    service, wire, calls = connect(x, remote_owner, tmp_path, lost)
    enable(x)
    add(x, request())
    tick(x)
    jid = x.db.reserve_next()
    x.remote.dispatch_queued(jid)
    j = x.remote.queued_remote_job('machine', jid)
    j = x.remote.refresh_job('machine', j['id'], 'owner')
    tick(x)
    return j, jid, service, wire, calls


def continuation(j, rid='followup-one', text='El destino privado y su audiencia actual están confirmados.'):
    return {'request_id':rid, 'kind':'continuation_message', 'original_request_id':'qa1', 'dispatch_id':j['id'],
            'expected_observation_sha256':j['result']['continuation']['observation_sha256'], 'message_text':text,
            'confirmation':'same_task_authorized_message'}


@pytest.mark.parametrize('lost', [False, True])
def test_git_full_roundtrip_same_job_and_independent_result(channel, remote_owner, tmp_path, lost):
    x = channel
    j, jid, svc, wire, calls = queued(x, remote_owner, tmp_path, lost)
    native_db, native_owner = remote_owner[4], remote_owner[2]
    native = native_db.job(j['result']['local_job_id'])
    saved = x.db.job(jid)
    reservations = x.db.reservations()
    item = continuation(j)
    add(x, item)
    tick(x)
    first = exported(x, item['request_id'])
    assert first['continuation_message']['message_state'] == ('UNCERTAIN' if lost else 'DELIVERED')
    assert first['continuation_message']['consumption'] == 'NOT_VERIFIED'
    assert first['job_id'] == jid and first['dispatch_id'] == j['id']
    assert len(x.db.jobs()) == len(native_db.jobs()) == calls.count('dispatch') == 1
    assert calls.count('continue_conversation') == 1 and len(native_owner.prompts) == 2
    assert x.db.reservations() == reservations and x.db.job(jid)['criteria_json'] == saved['criteria_json']
    x.remote.refresh_job('machine', j['id'], 'owner')
    tick(x)
    assert exported(x, item['request_id'])['continuation_message']['message_state'] == 'DELIVERED'
    tick(x)
    assert calls.count('continue_conversation') == 1
    assert item['message_text'] not in json.dumps(exported(x, item['request_id']))
    result = {'job_id':native['id'], 'nonce':native['nonce'], 'status':'completed', 'summary':'Original task completed',
              'criteria':[{'id':1,'met':True,'evidence':'Preserved result'}]}
    (remote_owner[3].result_dir/(native['id']+'.json')).write_bytes(rb.canonical(result))
    x.remote.refresh_job('machine', j['id'], 'owner')
    tick(x)
    for rid in ('qa1', item['request_id']):
        value = exported(x, rid)
        assert value['technical_status'] == 'succeeded' and value['execution']['turn_released']
        assert value['acceptance'] == 'NOT_REVIEWED' and native['nonce'] not in json.dumps(value)
    assert len(native_owner.prompts) == 2 and not x.db.reservations()
    assert not x.remote._closures().get(j['id'])['dependency_satisfied']
    wire.close()


def test_same_process_local_original_reservation_and_restart(local_owner):
    x = local_owner
    jid = enqueue(x)
    assert x.db.reserve_next() == jid
    x.m.dispatch_queued(jid)
    j = x.m.queued_remote_job('local-primary', jid)
    j = x.m.refresh_job('local-primary', j['id'], 'owner')
    before = x.db.reservations()
    args = ('local-primary', j['id'], j['revision'], j['result']['continuation']['observation_sha256'],
            'local-followup-0001', 'Continúa el mismo encargo con mi respuesta.', 'owner')
    result = x.m.continue_conversation(*args)
    assert result['message_state'] == 'DELIVERED' and len(x.h.prompts) == 2
    x.m.local_bridge = LocalAgentBridge(x.m, x.h)
    assert x.m.continue_conversation(*args) == result and len(x.h.prompts) == 2
    assert len(x.db.jobs()) == 1 and x.db.reservations() == before
    receipt(x, jid)
    x.m.refresh_job('local-primary', j['id'], 'owner')
    assert not x.db.reservations() and x.m._closures().get(j['id'])['acceptance'] == 'NOT_REVIEWED'


@pytest.mark.parametrize('change', ['stale', 'pause', 'source_stop', 'cancel', 'capability', 'terminal', 'text'])
def test_central_guards_precede_transport(local_owner, change):
    x = local_owner
    jid = enqueue(x)
    x.db.reserve_next()
    x.m.dispatch_queued(jid)
    j = x.m.refresh_job('local-primary', x.m.queued_remote_job('local-primary', jid)['id'], 'owner')
    args = dict(machine_id='local-primary', job_id=j['id'], revision=j['revision'],
                expected_observation_sha256=j['result']['continuation']['observation_sha256'],
                request_key='central-followup-001', message_text='Respuesta autorizada.', by='owner')
    if change == 'stale': args['revision'] -= 1
    elif change == 'pause': x.db.set_paused(True, 'fixture')
    elif change == 'source_stop': x.m.git_channel_guard = lambda target:(False,'STOP')
    elif change == 'cancel': x.db.update_job(jid, cancel_requested=1)
    elif change == 'terminal': x.db.update_job(jid, status='failed')
    elif change == 'text': args['message_text'] = 'password=fictional-secret'
    else:
        with x.m.store.connect() as c:
            m = x.m.store.machine('local-primary', c)
            m['capabilities']['aio']['projects'][0]['agents'][0]['continuation_supported'] = False
            x.m.store.put(m, c)
    with pytest.raises(RemoteMachineError): x.m.continue_conversation(**args)
    assert len(x.h.prompts) == 1 and not cm.retained(x.m, j['id'])


def test_git_paused_ingress_retains_without_sending(channel, remote_owner, tmp_path):
    x = channel
    j, _, svc, wire, calls = queued(x, remote_owner, tmp_path)
    action(x, 'disable')
    add(x, continuation(j))
    tick(x)
    assert calls.count('continue_conversation') == 0 and len(remote_owner[2].prompts) == 1
    wire.close()


@pytest.mark.parametrize('change', ['extra', 'kind', 'confirmation', 'dispatch', 'hash', 'original', 'secret'])
def test_git_cannot_misclassify_approval_or_change_original(change):
    item = {'request_id':'message-one', 'kind':'continuation_message', 'original_request_id':'original-one',
            'dispatch_id':'remote-'+'a'*32, 'expected_observation_sha256':'b'*64,
            'message_text':'User conversational answer.', 'confirmation':'same_task_authorized_message'}
    if change == 'extra': item['approvalPolicy'] = 'never'
    elif change == 'kind': item['kind'] = 'native_approval'
    elif change == 'confirmation': item['confirmation'] = 'factual_within_authorized_scope'
    elif change == 'dispatch': item['dispatch_id'] = 'other'
    elif change == 'hash': item['expected_observation_sha256'] = 'not-a-hash'
    elif change == 'original': item['original_request_id'] = item['request_id']
    else: item['message_text'] = 'token=fictional-secret'
    with pytest.raises(ValueError): requests(rb.canonical({'schema':REQUEST_SCHEMA, 'requests':[item]}))
