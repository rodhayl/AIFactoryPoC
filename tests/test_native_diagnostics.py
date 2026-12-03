"""Real temporary SQLite, inert RPC failures; never the host endpoint."""
import json
from copy import deepcopy
import pytest
from test_remote_machines import manager, ready, job_payload
from orchestrator.native_executor import NativeRPC, NativeExecutionError

SECRET = 'secret-private-endpoint-value'

@pytest.mark.parametrize('errno,code', [(13,'native_access_unavailable'),(111,'native_transport_unavailable')])
def test_transport_error_is_not_invalid_receipt(manager, monkeypatch, errno, code):
    m=ready(manager)
    job=manager.dispatch(m['id'],job_payload(),'dispatch-key-00001','owner')
    def connect(*args):
        raise OSError(errno,SECRET)
    monkeypatch.setattr('orchestrator.native_executor.codex_unix_connection',connect)
    with pytest.raises(NativeExecutionError) as caught:
        with NativeRPC('unix:///fixture/native.sock').session():
            pytest.fail('must not connect')
    before=deepcopy(manager.store.job(job['id']))
    def fail(*a,**kw): raise caught.value
    monkeypatch.setattr(manager,'_call',fail)
    result=manager.refresh_job(m['id'],job['id'],'owner')
    assert code in result['last_error']
    assert 'Recibo inválido' not in result['last_error']
    assert SECRET not in json.dumps(result)
    for key in before:
        if key not in ('last_error','return_failures','return_last_attempt','return_next_check','revision','updated_at'):
            assert result[key]==before[key],key
    assert result['return_failures']==before.get('return_failures',0)+1
    assert len(manager.transport.calls)==2  # capabilities, single dispatch

@pytest.mark.parametrize('kind,expected', [('native','native_protocol_identity'),('contract','native_protocol_identity'),('generic','observation_protocol'),('envelope','observation_protocol'),('receipt','Recibo inválido')])
def test_observation_protocol_and_receipt_phases(manager,monkeypatch,kind,expected):
    from orchestrator.native_agent_contract import NativeContractError
    m=ready(manager); job=manager.dispatch(m['id'],job_payload(),'dispatch-key-00001','owner')
    original=manager._call
    def answer(*a,**kw):
        if kind=='native': raise NativeExecutionError(SECRET)
        if kind=='contract': raise NativeContractError('TURN_MISMATCH',SECRET)
        if kind=='generic': raise ValueError(SECRET)
        if kind=='envelope': return {'result':[]}
        value=original(*a,**kw); value['result']['evidence'][0]['sha256']='0'*64; return value
    monkeypatch.setattr(manager,'_call',answer)
    before=deepcopy(manager.store.job(job['id']))
    result=manager.refresh_job(m['id'],job['id'],'owner')
    assert expected in result['last_error'] and SECRET not in json.dumps(result)
    for key in before:
        if key not in ('last_error','return_failures','return_last_attempt','return_next_check','revision','updated_at'):
            assert result[key]==before[key],key
    assert not manager._closures().dependencies_ready([job['id']],'demo')

@pytest.mark.parametrize('errno,code',[(13,'native_access_unavailable'),(1,'native_access_unavailable'),(111,'native_transport_unavailable')])
def test_unix_error_translation_retains_only_bounded_code(monkeypatch,errno,code):
    from orchestrator.agent_inbox import codex_unix_connection,CodexConnectionError
    def fail(*a): raise OSError(errno,SECRET)
    monkeypatch.setattr('orchestrator.agent_inbox.verified_unix_socket_path',fail)
    with pytest.raises(CodexConnectionError) as caught: codex_unix_connection('/fixture',1)
    assert caught.value.code==code and SECRET not in str(caught.value)

@pytest.mark.parametrize('after_send',[False,True])
def test_pre_send_vs_uncertain_never_replays(tmp_path,after_send):
    from test_native_executor_independent import SocketFixture
    from orchestrator.native_executor import NativeExecutor
    from orchestrator.remote_bridge import Journal
    product=tmp_path/'product'; product.mkdir(); state=tmp_path/'state'; state.mkdir()
    replies=[{'id':1,'result':{}},{'id':2,'result':{'thread':{'id':'native-thread','cwd':str(product)}}},{'id':3,'result':{'data':[],'nextCursor':None}},PermissionError(13,SECRET)] if after_send else [PermissionError(13,SECRET)]
    ws=SocketFixture(replies)
    rpc=NativeRPC('ws://127.0.0.1:49522',connector=lambda *a,**kw:ws)
    journal=Journal(state/'journal.sqlite','fixture','authority')
    ex=NativeExecutor(journal,rpc_factory=lambda endpoint:rpc)
    request={'command_id':'command-fixture','payload':{'instructions':'existing authorized fixture','criteria':['preserve']}}
    if after_send:
        with pytest.raises(NativeExecutionError): ex.dispatch('ws://127.0.0.1:49522','native-thread',product,request)
    else: assert ex.dispatch('ws://127.0.0.1:49522','native-thread',product,request)[0]=='BLOCKED'
    retained=ex._row('command-fixture')
    assert retained['state']==('IN_FLIGHT' if after_send else 'PRE_SEND_REJECTED')
    ex.dispatch('ws://127.0.0.1:49522','native-thread',product,request)
    assert sum(x.get('method')=='turn/start' for x in ws.sent)==int(after_send)
    assert ex._row('command-fixture')==retained

def test_failed_observation_keeps_previous_valid_result_and_cursors(manager,monkeypatch):
    from orchestrator.native_executor import NativeTransportError
    m=ready(manager); job=manager.dispatch(m['id'],job_payload(),'dispatch-key-00001','owner')
    valid=manager.refresh_job(m['id'],job['id'],'owner')
    valid['return_cursor']='retained-cursor'; valid['clarification_cursor']='retained-clarification'
    with manager.store.lock,manager.store.connect() as c: manager.store.put_job(valid,c)
    def fail(*a,**kw): raise NativeTransportError(access=True)
    monkeypatch.setattr(manager,'_call',fail)
    result=manager.refresh_job(m['id'],job['id'],'owner')
    for k in ['result','status','identity','return_cursor','clarification_cursor']:
        assert result[k]==valid[k]
    assert not manager._closures().dependencies_ready([job['id']],'demo')

from test_orchestrator import env
from test_native_executor_independent import native_queue
from test_local_agent_bridge import enqueue

@pytest.mark.parametrize('kind',['transport','identity'])
def test_local_native_observation_preserves_real_queue_reservations_journal(native_queue,monkeypatch,kind):
    from orchestrator.native_executor import NativeTransportError
    x=native_queue; jid=enqueue(x)
    assert x.db.reserve_next()==jid
    x.m.dispatch_queued(jid)
    remote=x.m.queued_remote_job('local-primary',jid)
    reservations=[dict(r) for r in x.db.reservations()]
    row=deepcopy(x.m.local_bridge.adapter.native._row(remote['id']))
    closure=deepcopy(x.m._closures().get(remote['id']))
    intent=deepcopy(x.db.intent(jid,'send_prompt'))
    def fail(*a,**kw):
        if kind=='transport': raise NativeTransportError(access=True)
        raise NativeExecutionError(SECRET)
    monkeypatch.setattr(x.rpc,'turn',fail)
    result=x.m.refresh_job('local-primary',remote['id'],'owner')
    assert ('native_access_unavailable' if kind=='transport' else 'native_protocol_identity') in result['last_error']
    assert [dict(r) for r in x.db.reservations()]==reservations
    assert x.m.local_bridge.adapter.native._row(remote['id'])==row
    assert x.m._closures().get(remote['id'])==closure
    current_intent=x.db.intent(jid,'send_prompt')
    assert {k:v for k,v in current_intent.items() if k!='updated_at'}=={k:v for k,v in intent.items() if k!='updated_at'}
    assert current_intent['updated_at']>=intent['updated_at']
    assert x.db.job(jid)['status']=='running' and len(x.rpc.starts)==1
    assert SECRET not in json.dumps(result)

def test_malformed_transport_envelope_is_protocol_not_server_error(manager,monkeypatch):
    m=ready(manager);job=manager.dispatch(m['id'],job_payload(),'dispatch-key-00001','owner')
    monkeypatch.setattr(manager.transport,'call',lambda *a,**kw:[])
    result=manager.refresh_job(m['id'],job['id'],'owner')
    assert result['last_error']=='Respuesta remota no válida'
    assert result['status']==job['status'] and result.get('result')==job.get('result')
    assert not manager._closures().dependencies_ready([job['id']],'demo')
