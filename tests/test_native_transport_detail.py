"""Safe diagnostics and same-turn recovery, using inert transports only."""
from copy import deepcopy
import errno
import json

import pytest
from websockets.exceptions import WebSocketException

from orchestrator.agent_inbox import (CodexConnectionError, codex_unix_connection,
    bounded_transport_diagnostic, transport_failure, transport_diagnostic_text)
from orchestrator.native_executor import NativeRPC, NativeTransportError, NativeExecutionError
from test_native_executor_independent import (SocketFixture, native_queue,
    one_criterion_turn)
from test_orchestrator import env
from test_local_agent_bridge import enqueue

SECRET = 'secret-private-path-token-never-retain'


@pytest.mark.parametrize('number,cause', [(errno.ENOENT,'not_found'),
    (errno.ECONNREFUSED,'connection_refused'), (errno.EACCES,'access_denied'),
    (errno.EPERM,'access_denied'), (errno.ETIMEDOUT,'timeout'),
    (errno.ECONNRESET,'connection_reset'), (errno.EPIPE,'broken_pipe')])
def test_path_failure_preserves_only_numeric_errno_and_known_phase(monkeypatch,number,cause):
    calls = []
    def missing(path):
        calls.append(path)
        raise OSError(number, SECRET, '/private/' + SECRET)
    monkeypatch.setattr('orchestrator.agent_inbox.verified_unix_socket_path', missing)
    with pytest.raises(NativeTransportError) as caught:
        with NativeRPC('unix:///fixture/native.sock').session():
            pytest.fail('must not open transport')
    assert caught.value.diagnostic == {'stage':'unix_path','cause':cause,'errno':number}
    assert len(calls) == 1
    assert SECRET not in str(caught.value) + json.dumps(caught.value.__dict__)
    assert caught.value.code == ('native_access_unavailable' if number in (1,13)
                                 else 'native_transport_unavailable')


def test_refused_connect_has_distinct_stage_and_closes_socket(monkeypatch):
    class Socket:
        closed = False
        def settimeout(self, timeout): pass
        def connect(self, path): raise ConnectionRefusedError(errno.ECONNREFUSED, SECRET)
        def close(self): self.closed = True
    sock = Socket()
    monkeypatch.setattr('orchestrator.agent_inbox.verified_unix_socket_path',
                        lambda path: ('/fixture/socket', (1,2)))
    monkeypatch.setattr('orchestrator.agent_inbox.socket.socket', lambda *a: sock)
    with pytest.raises(CodexConnectionError) as caught:
        codex_unix_connection('/fixture/alias', 1)
    assert caught.value.diagnostic == {'stage':'unix_connect','cause':'connection_refused','errno':errno.ECONNREFUSED}
    assert sock.closed


def test_tcp_connect_timeout_is_not_a_permission_failure(monkeypatch):
    def fail(*a, **kw): raise TimeoutError(SECRET)
    monkeypatch.setattr('orchestrator.native_executor.socket.create_connection', fail)
    with pytest.raises(NativeTransportError) as caught:
        with NativeRPC('ws://127.0.0.1:49522').session(): pytest.fail('no connection')
    assert caught.value.diagnostic == {'stage':'tcp_connect','cause':'timeout','errno':None}
    assert caught.value.code == 'native_transport_unavailable'


@pytest.mark.parametrize('stage', ['websocket_handshake','initialize','thread/read',
    'thread/turns/list','thread/items/list'])
def test_websocket_failure_retains_phase_not_server_message(stage):
    replies = [{'id':1,'result':{}},
        {'id':2,'result':{'thread':{'id':'thread','cwd':'/product'}}},
        {'id':3,'result':{'data':[{'id':'turn','status':'completed'}],'nextCursor':None}}]
    count = {'initialize':0,'thread/read':1,'thread/turns/list':2,'thread/items/list':3}
    if stage == 'websocket_handshake':
        def connect(*a, **kw): raise WebSocketException(SECRET)
        ws = None
    else:
        ws = SocketFixture(replies[:count[stage]] + [WebSocketException(SECRET)])
        connect = lambda *a, **kw: ws
    with pytest.raises(NativeTransportError) as caught:
        NativeRPC('ws://127.0.0.1:49522', connector=connect).turn('thread','/product','turn')
    assert caught.value.diagnostic == {'stage':stage,'cause':'websocket','errno':None}
    assert SECRET not in str(caught.value) + json.dumps(caught.value.__dict__)
    if ws: assert all(x['method'] != 'turn/start' for x in ws.sent)


@pytest.mark.parametrize('value', [None, SECRET,
    {'stage':SECRET,'cause':SECRET,'errno':SECRET,'payload':SECRET},
    {'stage':[],'cause':{},'errno':True},
    {'stage':'unknown','cause':'unknown','errno':10**50}])
def test_untrusted_diagnostic_never_passes_free_text_or_unbounded_number(value):
    assert bounded_transport_diagnostic(value) == {'stage':'unknown','cause':'unknown','errno':None}
    assert transport_diagnostic_text(value) == ''


def test_original_turn_recovers_after_transport_failure_without_replay(native_queue,monkeypatch):
    x = native_queue
    jid = enqueue(x)
    assert x.db.reserve_next() == jid
    x.m.dispatch_queued(jid)
    remote = x.m.queued_remote_job('local-primary',jid)
    remote = x.m.refresh_job('local-primary',remote['id'],'owner')
    original = x.rpc.turn
    reservations = [dict(row) for row in x.db.reservations()]
    native_before = deepcopy(x.m.local_bridge.adapter.native._row(remote['id']))
    closure_before = deepcopy(x.m._closures().get(remote['id']))
    def fail(*a,**kw):
        raise NativeTransportError(diagnostic=transport_failure(
            ConnectionRefusedError(errno.ECONNREFUSED, SECRET),'unix_connect'))
    monkeypatch.setattr(x.rpc,'turn',fail)
    failed = x.m.refresh_job('local-primary',remote['id'],'owner')
    assert failed['last_error'].endswith('[stage=unix_connect;cause=connection_refused;errno=111]')
    assert SECRET not in json.dumps(failed)
    assert failed['status'] == 'running' and failed.get('return_cursor','') == remote.get('return_cursor','')
    assert [dict(row) for row in x.db.reservations()] == reservations
    assert x.m.local_bridge.adapter.native._row(remote['id']) == native_before
    assert x.m._closures().get(remote['id']) == closure_before
    assert failed['return_failures'] == remote.get('return_failures',0) + 1
    assert failed['return_next_check'] >= failed['return_last_attempt'] + 60
    monkeypatch.setattr(x.rpc,'turn',original)
    x.rpc.turn_value = one_criterion_turn()
    recovered = x.m.refresh_job('local-primary',remote['id'],'owner')
    assert recovered['identity'] == remote['identity']
    assert recovered['last_error'] == '' and recovered['return_failures'] == 0
    assert x.db.job(jid)['status'] == 'succeeded' and not x.db.reservations()
    assert x.m._closures().get(remote['id'])['acceptance'] == 'NOT_REVIEWED'
    assert x.m.local_bridge.adapter.native._row(remote['id'])['turn_id'] == native_before['turn_id']
    assert len(x.rpc.starts) == 1 and not x.h.prompts and len(x.db.jobs()) == 1


def test_projection_revalidates_mutated_exception_diagnostic(native_queue,monkeypatch):
    x=native_queue; jid=enqueue(x); assert x.db.reserve_next()==jid
    x.m.dispatch_queued(jid); remote=x.m.queued_remote_job('local-primary',jid)
    error=NativeTransportError()
    error.diagnostic={'stage':SECRET,'cause':SECRET,'errno':SECRET}
    def fail(*a,**kw): raise error
    monkeypatch.setattr(x.rpc,'turn',fail)
    result=x.m.refresh_job('local-primary',remote['id'],'owner')
    assert SECRET not in json.dumps(result) and '[stage=' not in result['last_error']
    assert len(x.rpc.starts)==1 and x.db.reservations()


def test_rpc_rejection_has_safe_method_numeric_code_and_no_payload():
    replies=[{'id':1,'error':{'code':-32602,'message':SECRET,'data':SECRET}}]
    with pytest.raises(NativeExecutionError) as caught:
        NativeRPC('ws://127.0.0.1:49522',connector=lambda *a,**kw:SocketFixture(replies)).identity('thread','/product')
    from orchestrator.native_executor import native_error_detail
    assert native_error_detail(caught.value)=={'reason':'rpc_rejected','operation':'initialize','rpc_code':-32602}
    assert SECRET not in json.dumps(native_error_detail(caught.value))


@pytest.mark.parametrize('thread,cwd,reason',[('other','/product','thread_id_mismatch'),('thread','/other','thread_cwd_mismatch')])
def test_native_identity_error_names_only_mismatch_dimension(thread,cwd,reason):
    replies=[{'id':1,'result':{}},{'id':2,'result':{'thread':{'id':thread,'cwd':cwd}}}]
    with pytest.raises(NativeExecutionError) as caught:
        NativeRPC('ws://127.0.0.1:49522',connector=lambda *a,**kw:SocketFixture(replies)).identity('thread','/product')
    from orchestrator.native_executor import native_error_detail
    assert native_error_detail(caught.value)['reason']==reason
    assert '/other' not in json.dumps(native_error_detail(caught.value))


def test_native_protocol_detail_drops_forged_strings_and_nonstandard_code():
    from orchestrator.native_executor import NativeExecutionError,native_error_detail
    e=NativeExecutionError(SECRET,reason=SECRET,operation=SECRET,rpc_code=True)
    assert native_error_detail(e)=={'reason':'unspecified','operation':None,'rpc_code':None}


@pytest.mark.parametrize('fault,reason',[('root_owner','unix_directory_owner'),('directory_mode','unix_directory_mode'),('socket_mode','unix_socket_mode')])
def test_unix_policy_failure_names_invariant_without_weakening_it(monkeypatch,fault,reason):
    import stat
    from types import SimpleNamespace
    from pathlib import Path
    from orchestrator.native_executor import native_error_detail
    calls=[]
    def metadata(path):
        value=str(path);calls.append(value)
        if value=='/':return SimpleNamespace(st_mode=stat.S_IFDIR|0o755,st_uid=65534 if fault=='root_owner' else 0)
        if value=='/fixture':return SimpleNamespace(st_mode=stat.S_IFDIR|(0o777 if fault=='directory_mode' else 0o700),st_uid=1000)
        return SimpleNamespace(st_mode=stat.S_IFSOCK|(0o660 if fault=='socket_mode' else 0o600),st_uid=1000,st_dev=1,st_ino=2)
    monkeypatch.setattr('orchestrator.agent_inbox.os.geteuid',lambda:1000)
    monkeypatch.setattr(Path,'lstat',metadata)
    with pytest.raises(NativeExecutionError) as caught:
        NativeRPC('unix:///fixture/native.sock').identity('thread','/product')
    assert native_error_detail(caught.value)['reason']==reason
    assert '/fixture' not in json.dumps(native_error_detail(caught.value))
    if fault=='root_owner':assert calls==['/']
