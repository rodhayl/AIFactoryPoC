"""Real AF_UNIX + HTTP Upgrade fixtures, never a Codex process or model call."""
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

from orchestrator import agent_inbox as ai
from orchestrator.agent_inbox import CodexReader, Inbox, InboundError, Source
from orchestrator.db import DB

pytestmark = pytest.mark.skipif(not hasattr(socket, 'SO_PEERCRED'), reason='Linux Unix peer credentials required')


def source(endpoint, **kw):
    return Source(**dict(id='s1', project_id='demo', agent_id='agent1', assignment_id='assignment1',
                         kind='codex', enabled=True, thread_id='thread1', endpoint=endpoint, **kw))


def turn(text='hello', tid='turn1', phase='final_answer', status='completed'):
    return {'id':tid,'status':status,'items':[{'type':'agentMessage','id':'item1','phase':phase,'text':text}]}


@contextmanager
def unix_server(handler):
    # Short socket path is independent of pytest's (potentially long) --basetemp.
    with tempfile.TemporaryDirectory(prefix='aio-uds-') as directory:
        path = Path(directory)/'control.sock'
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(path)); path.chmod(0o600); sock.listen()
        with serve(handler, sock=sock, open_timeout=1, close_timeout=.1) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield path
            finally:
                server.shutdown(); worker.join(timeout=3)
                assert not worker.is_alive()


def history_handler(sent, *, thread='thread1', text='hello', page=None, fail=None):
    def handler(ws):
        try:
            while True:
                msg = json.loads(ws.recv(timeout=2)); sent.append(msg)
                method = msg['method']
                if method == 'initialized':
                    continue
                assert method in ('initialize', 'thread/read', 'thread/turns/list')
                if method == 'initialize':
                    if fail is not None:
                        fail(ws, msg)
                        continue
                    result = {'userAgent':'inert-unix-fixture'}
                elif method == 'thread/read':
                    result = {'thread':{'id':thread}}
                else:
                    result = page(msg) if page else {'data':[turn(text)],'nextCursor':None}
                ws.send(json.dumps({'id':msg['id'],'result':result}))
        except ConnectionClosed:
            pass
    return handler


def box(tmp_path, s):
    cfg = SimpleNamespace(projects={s.project_id: SimpleNamespace(path=tmp_path)}, inbound_sources={s.id:s})
    return Inbox(DB(tmp_path/'app.sqlite'), cfg, None)


@pytest.mark.parametrize('endpoint', [
    'unix://', 'unix://relative.sock', 'unix://host/a.sock', 'unix:////tmp/a.sock',
    'unix:///tmp/../a.sock', 'unix:///tmp/./a.sock', 'unix:///tmp//a.sock',
    'unix:///tmp/a.sock/', 'unix:///tmp/a%2fsock', 'unix:///tmp/a.sock?token=x',
    'unix:///tmp/a.sock#x', 'unix:///tmp/a\\sock', 'unix://\0abstract',
    'unix:///tmp/a\nsock', ' unix:///tmp/a.sock', 'ws://127.0.0.1:0',
    'ws://127.0.0.1:1\n', 'http://127.0.0.1:1', 'ws://localhost:1',
])
def test_unix_endpoint_rejects_ambiguous_or_unsafe_syntax(endpoint):
    with pytest.raises(InboundError):
        ai.codex_endpoint(endpoint)


def test_unix_parse_disabled_missing_endpoint_never_touches_files(tmp_path, monkeypatch):
    raw = dict(id='s1', project_id='demo', agent_id='a1', assignment_id='j1', kind='codex',
               enabled=False, endpoint='unix:///not-present/control.sock', thread_id='thread1')
    monkeypatch.setattr(Path, 'lstat', lambda *_: pytest.fail('config load must not touch endpoint'))
    s = ai.parse_source(raw, {'demo':SimpleNamespace(path=tmp_path)})
    assert not s.enabled and s.endpoint == raw['endpoint']


@pytest.mark.parametrize('alias', [False, True, 'directory'])
def test_real_unix_upgrade_read_allowlist_no_tcp_dns_proxy(tmp_path, monkeypatch, alias):
    sent = []
    monkeypatch.setenv('ALL_PROXY','socks5://192.0.2.1:9')
    monkeypatch.setenv('HTTP_PROXY','http://192.0.2.1:9')
    monkeypatch.setattr(socket,'create_connection',lambda *a,**kw: pytest.fail('no TCP fallback'))
    monkeypatch.setattr(socket,'getaddrinfo',lambda *a,**kw: pytest.fail('no DNS'))
    with unix_server(history_handler(sent, text='Retorno único')) as physical:
        target = physical
        if alias == 'directory':
            alias_dir = physical.parent/'linked-dir'
            alias_dir.symlink_to(physical.parent, target_is_directory=True)
            target = alias_dir/'control.sock'
        elif alias:
            target = physical.parent/'advertised.sock'; target.symlink_to(physical)
        s = source('unix://'+str(target))
        b = box(tmp_path, s)
        before = b.db.rows('SELECT * FROM jobs')
        assert b.refresh(s.id)['added'] == 1
        assert b.refresh(s.id)['added'] == 0
        assert [e['text'] for e in b.page('demo')['events']] == ['Retorno único']
        assert b.db.rows('SELECT * FROM jobs') == before
        assert target.exists() and physical.stat().st_mode & 0o777 == 0o600
    assert [m['method'] for m in sent] == ['initialize','initialized','thread/read','thread/turns/list']*2
    assert all(m.get('params',{}).get('threadId','thread1') == 'thread1' for m in sent)


def test_unix_cursor_restart_and_projects_are_isolated(tmp_path):
    sent = []
    def page(msg):
        params = msg['params']
        if params['sortDirection'] == 'desc' or params.get('cursor') == 'p2':
            return {'data':[turn('latest', tid='turn2')],'nextCursor':None}
        return {'data':[turn('first')],'nextCursor':'p2'}
    with unix_server(history_handler(sent, page=page)) as path:
        s = source('unix://'+str(path)); b=box(tmp_path,s)
        assert b.refresh(s.id)['status'] == 'MORE'
        cursor = b.page('demo')['cursor']
        other = replace(s, id='s2', project_id='other', thread_id='other-thread')
        b.cfg.projects['other'] = SimpleNamespace(path=tmp_path/'other')
        b.cfg.inbound_sources['s2'] = other
        assert b.page('other')['events'] == []
        assert b.refresh('s2')['status'] == 'UNKNOWN'
        assert b.page('other')['events'] == []
        restored = Inbox(DB(b.db.path),b.cfg,None)
        assert restored.refresh(s.id)['added'] == 0
        assert sent[-1]['params']['cursor'] == 'p2'
        assert not restored.page('demo',cursor=cursor)['events']
        with pytest.raises(InboundError): restored.page('other',cursor=cursor)
        assert len(restored.page('demo')['events']) == 2


@pytest.mark.parametrize('kind',['file','fifo','missing','public','bad-directory','alias-loop'])
def test_unix_invalid_target_before_connect_and_no_modification(tmp_path, monkeypatch, kind):
    with tempfile.TemporaryDirectory(prefix='aio-bad-') as directory:
        root=Path(directory); target=root/'endpoint'; listener=None
        if kind=='file': target.write_text('not a socket')
        elif kind=='fifo': os.mkfifo(target,0o600)
        elif kind=='alias-loop': target.symlink_to(target)
        elif kind!='missing':
            listener=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM); listener.bind(str(target))
            target.chmod(0o600)
            if kind=='public': target.chmod(0o666)
            if kind=='bad-directory': root.chmod(0o777)
        before = target.lstat() if kind!='missing' else None
        monkeypatch.setattr(socket, 'socket', lambda *a,**kw: pytest.fail('must reject before socket creation'))
        try:
            b=box(tmp_path,source('unix://'+str(target)))
            assert b.refresh('s1')['status']=='UNKNOWN'
            assert b.page('demo')['events']==[]
            if before:
                after=target.lstat()
                assert (after.st_mode,after.st_uid,after.st_ino)==(before.st_mode,before.st_uid,before.st_ino)
            else: assert not target.exists()
        finally:
            if listener: listener.close()


def test_unix_stale_socket_no_server_created(tmp_path):
    with tempfile.TemporaryDirectory(prefix='aio-stale-') as directory:
        path=Path(directory)/'control.sock'
        listener=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        listener.bind(str(path));path.chmod(0o600);listener.close()
        identity=path.stat()
        b=box(tmp_path,source('unix://'+str(path)))
        assert b.refresh('s1')['status']=='UNKNOWN'
        assert path.stat()==identity


def test_unix_other_uid_peer_is_rejected_before_handshake(tmp_path,monkeypatch):
    class WrongPeer(socket.socket):
        def getsockopt(self,level,opt,*args):
            if (level,opt)==(socket.SOL_SOCKET,socket.SO_PEERCRED):
                return struct.pack('3i',1,os.geteuid()+1,1)
            return super().getsockopt(level,opt,*args)
    # A raw listener can prove no HTTP/RPC bytes were sent.
    with tempfile.TemporaryDirectory(prefix='aio-peer-') as directory:
        path=Path(directory)/'control.sock'
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
            listener.bind(str(path));path.chmod(0o600);listener.listen();listener.settimeout(2)
            monkeypatch.setattr(socket,'socket',WrongPeer)
            b=box(tmp_path,source('unix://'+str(path)))
            assert b.refresh('s1')['status']=='UNKNOWN'
            conn,_=listener.accept()
            with conn: assert conn.recv(1)==b''


def test_unix_changed_alias_is_rejected_before_handshake(tmp_path,monkeypatch):
    real=ai.verified_unix_socket_path; calls=[]
    def changed(path):
        physical,identity=real(path);calls.append(1)
        return (physical,identity if len(calls)==1 else (identity[0],identity[1]+1))
    with tempfile.TemporaryDirectory(prefix='aio-race-') as directory:
        path=Path(directory)/'control.sock'
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
            listener.bind(str(path));path.chmod(0o600);listener.listen();listener.settimeout(2)
            monkeypatch.setattr(ai,'verified_unix_socket_path',changed)
            b=box(tmp_path,source('unix://'+str(path)))
            assert b.refresh('s1')['status']=='UNKNOWN'
            conn,_=listener.accept()
            with conn: assert conn.recv(1)==b''


@pytest.mark.parametrize('failure',['approval','error','binary','oversize','invalid-json','notifications','fragmented'])
def test_unix_protocol_fail_closed_or_fragmented_valid(tmp_path,failure):
    sent=[]
    def fail(ws,msg):
        response=json.dumps({'id':msg['id'],'result':{}})
        if failure=='approval': ws.send(json.dumps({'id':msg['id'],'method':'item/commandExecution/requestApproval','params':{}}))
        elif failure=='error': ws.send(json.dumps({'id':msg['id'],'error':{'message':'DO-NOT-RETAIN-SECRET'}}))
        elif failure=='binary': ws.send(response.encode())
        elif failure=='oversize': ws.send('x'*(ai.MAX_BYTES+1))
        elif failure=='invalid-json': ws.send('{broken')
        elif failure=='notifications':
            for _ in range(100): ws.send(json.dumps({'method':'anything','params':{}}))
        elif failure=='fragmented': ws.send([response[:10],response[10:]])
    with unix_server(history_handler(sent,fail=fail)) as path:
        b=box(tmp_path,source('unix://'+str(path)))
        result=b.refresh('s1')
        if failure=='fragmented':
            assert result['added']==1
        else:
            assert result['status']=='UNKNOWN' and result['added']==0
            assert dict(b.db.one('SELECT checkpoint,version FROM inbound_sources'))=={'checkpoint':'{}','version':0}
            assert [m['method'] for m in sent]==['initialize']
            assert 'DO-NOT-RETAIN-SECRET' not in str(b.page('demo'))


def test_unix_read_timeout_is_bounded(tmp_path,monkeypatch):
    monkeypatch.setattr(ai,'CODEX_READ_TIMEOUT_S',.1)
    monkeypatch.setattr(ai,'CODEX_CONNECT_TIMEOUT_S',.1)
    release=threading.Event();sent=[]
    def fail(ws,msg): release.wait(.3)
    with unix_server(history_handler(sent,fail=fail)) as path:
        b=box(tmp_path,source('unix://'+str(path)))
        started=time.monotonic()
        assert b.refresh('s1')['status']=='UNKNOWN'
        assert time.monotonic()-started<1.5
        release.set()
    assert [m['method'] for m in sent]==['initialize']


def test_unix_redirect_never_connects_tcp_or_changes_endpoint(tmp_path,monkeypatch):
    monkeypatch.setattr(socket,'create_connection',lambda *a,**kw: pytest.fail('redirect TCP fallback'))
    with tempfile.TemporaryDirectory(prefix='aio-redir-') as directory:
        path=Path(directory)/'control.sock'
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
            listener.bind(str(path));path.chmod(0o600);listener.listen();listener.settimeout(2)
            requests=[]
            def serve_redirect():
                conn,_=listener.accept()
                with conn:
                    requests.append(conn.recv(8192))
                    conn.sendall(b'HTTP/1.1 307 Temporary Redirect\r\nLocation: ws://192.0.2.1:9/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            worker=threading.Thread(target=serve_redirect,daemon=True);worker.start()
            b=box(tmp_path,source('unix://'+str(path)))
            assert b.refresh('s1')['status']=='UNKNOWN'
            worker.join(2)
            assert len(requests)==1 and requests[0].startswith(b'GET / HTTP/1.1\r\n')
            assert b'Host: localhost\r\n' in requests[0]
            assert '192.0.2.1' not in str(b.page('demo'))


def test_existing_source_keys_and_seven_events_survive_upgrade(tmp_path):
    # Exact 8f728cc fields/defaults. This guards accidental asdict key migration.
    defaults={'id':'s1','project_id':'demo','agent_id':'agent1','assignment_id':'assignment1',
              'kind':'codex','herdr_name':'','pane_id':'','terminal_id':'','workspace_id':'',
              'thread_id':'thread1','endpoint':'ws://127.0.0.1:4500','ref':'',
              'receipt_path':'','state_path':'','expected_source':''}
    s=source(defaults['endpoint']); b=box(tmp_path,s)
    for kind in ('codex','herdr','git','bridge'):
        old_binding={**defaults,'kind':kind}
        sample=replace(s,kind=kind)
        b.cfg.herdr_socket='/explicit/herdr.sock'
        expected=ai.digest({'binding':old_binding,'project_path':str(tmp_path),
                            'herdr_socket':b.cfg.herdr_socket if kind=='herdr' else None})
        assert sample.key(b.cfg)==expected
    def retained(_source,checkpoint):
        assert checkpoint in ({},{'cursor':'old-opaque'})
        return [ai.event(f'e{i}','message','final_answer',f'old{i}') for i in range(7)], {'cursor':'old-opaque'},False
    b._read=retained
    assert b.refresh('s1')['added']==7
    cursor=b.page('demo')['cursor']; rows=b.db.rows('SELECT * FROM inbound_events')
    restored=Inbox(DB(b.db.path),b.cfg,None);restored._read=retained
    assert restored.refresh('s1')['added']==0
    assert restored.db.rows('SELECT * FROM inbound_events')==rows
    assert not restored.page('demo',cursor=cursor)['events']
    assert len(restored.page('demo')['events'])==7


# These checks exercise the security gates even in CI environments where creating
# a Unix socket is denied. They do NOT replace the real AF_UNIX fixtures above.
class FakeUnixSocket:
    def __init__(self, *, uid=None, fail_connect=False):
        self.uid=os.geteuid() if uid is None else uid
        self.fail_connect=fail_connect; self.closed=False; self.connected=None
    def settimeout(self,timeout): self.timeout=timeout
    def connect(self,path):
        self.connected=path
        if self.fail_connect: raise PermissionError('raw-private-diagnostic')
    def getsockopt(self,level,opt,size):
        assert (level,opt,size)==(socket.SOL_SOCKET,socket.SO_PEERCRED,12)
        return struct.pack('3i',123,self.uid,456)
    def close(self): self.closed=True


@pytest.mark.parametrize('failure', [None,'peer','race','access'])
def test_unix_connection_security_gates_with_inert_socket(monkeypatch,failure):
    fake=FakeUnixSocket(uid=os.geteuid()+1 if failure=='peer' else None,fail_connect=failure=='access')
    checks=[]
    def verified(path):
        checks.append(path)
        return '/private/control.sock', (1,3 if failure=='race' and len(checks)>1 else 2)
    monkeypatch.setattr(ai,'verified_unix_socket_path',verified)
    monkeypatch.setattr(socket,'socket',lambda *a: fake)
    if failure:
        with pytest.raises(InboundError) as caught:
            ai.codex_unix_connection('/advertised.sock',2)
        assert fake.closed and 'raw-private' not in str(caught.value)
    else:
        assert ai.codex_unix_connection('/advertised.sock',2) is fake
        assert not fake.closed and len(checks)==2
    assert fake.connected=='/private/control.sock' and fake.timeout==2


def test_unix_endpoint_existing_lib_and_socket_cleanup_with_inert_transport(monkeypatch):
    from test_agent_inbox import Socket
    import websockets.sync.client
    fake=FakeUnixSocket()
    ws=Socket([{'id':1,'result':{}},{'id':2,'result':{'thread':{'id':'thread1'}}},
               {'id':3,'result':{'data':[turn('inert')],'nextCursor':None}}])
    def connect(uri,**kwargs):
        assert uri=='ws://localhost/' and kwargs['sock'] is fake
        assert kwargs['proxy'] is None and kwargs['compression'] is None
        assert kwargs['max_size']==ai.MAX_BYTES and kwargs['max_queue']==4
        return ws
    monkeypatch.setattr(ai,'codex_unix_connection',lambda *args: fake)
    monkeypatch.setattr(websockets.sync.client,'connect',connect)
    rows,checkpoint,more=CodexReader().read(source('unix:///private/control.sock'),{})
    assert rows[0]['text']=='inert' and not more and checkpoint=={'cursor':None}
    assert fake.closed
    assert [m['method'] for m in ws.sent]==['initialize','initialized','thread/read','thread/turns/list']


def test_unix_socket_closed_when_upgrade_fails_with_inert_transport(monkeypatch):
    import websockets.sync.client
    fake=FakeUnixSocket()
    monkeypatch.setattr(ai,'codex_unix_connection',lambda *args:fake)
    def fail(*args,**kwargs): raise ValueError('handshake rejected')
    monkeypatch.setattr(websockets.sync.client,'connect',fail)
    with pytest.raises(ValueError): CodexReader().read(source('unix:///private/control.sock'),{})
    assert fake.closed


@pytest.mark.parametrize('kind', ['alias','relative-alias','directory-alias','foreign-socket','public-socket',
                                  'foreign-alias','foreign-directory','writable-directory','alias-loop'])
def test_unix_path_resolution_and_ownership_with_inert_metadata(monkeypatch,kind):
    import stat
    uid=os.geteuid()
    def directory(owner=uid,mode=0o700):
        return SimpleNamespace(st_mode=stat.S_IFDIR|mode,st_uid=owner)
    def sock(owner=uid,mode=0o600):
        return SimpleNamespace(st_mode=stat.S_IFSOCK|mode,st_uid=owner,st_dev=1,st_ino=2)
    def link(owner=uid):
        return SimpleNamespace(st_mode=stat.S_IFLNK|0o777,st_uid=owner)
    tree={'/':directory(0,0o755),'/private':directory(),'/private/physical.sock':sock()}
    links={'/private/advertised.sock':'/private/physical.sock'}
    tree['/private/advertised.sock']=link()
    if kind=='relative-alias': links['/private/advertised.sock']='physical.sock'
    elif kind=='directory-alias':
        tree['/alias']=link(0);links['/alias']='/private'
    elif kind=='foreign-socket': tree['/private/physical.sock']=sock(uid+1)
    elif kind=='public-socket': tree['/private/physical.sock']=sock(mode=0o660)
    elif kind=='foreign-alias': tree['/private/advertised.sock']=link(uid+1)
    elif kind=='foreign-directory': tree['/private']=directory(uid+1)
    elif kind=='writable-directory': tree['/private']=directory(mode=0o777)
    elif kind=='alias-loop': links['/private/advertised.sock']='/private/advertised.sock'
    monkeypatch.setattr(Path,'lstat',lambda path:tree[str(path)])
    monkeypatch.setattr(os,'readlink',lambda path:links[str(path)])
    path='/alias/advertised.sock' if kind=='directory-alias' else '/private/advertised.sock'
    if kind in ('alias','relative-alias','directory-alias'):
        assert ai.verified_unix_socket_path(path)==('/private/physical.sock',(1,2))
    else:
        with pytest.raises(InboundError): ai.verified_unix_socket_path(path)


def test_unix_handshake_timeout_sends_no_rpc(tmp_path,monkeypatch):
    monkeypatch.setattr(ai,'CODEX_READ_TIMEOUT_S',.1)
    monkeypatch.setattr(ai,'CODEX_CONNECT_TIMEOUT_S',.1)
    with tempfile.TemporaryDirectory(prefix='aio-stall-') as directory:
        path=Path(directory)/'control.sock'
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
            listener.bind(str(path));path.chmod(0o600);listener.listen();listener.settimeout(2)
            b=box(tmp_path,source('unix://'+str(path)))
            started=time.monotonic()
            assert b.refresh('s1')['status']=='UNKNOWN'
            assert time.monotonic()-started<1.5
            conn,_=listener.accept()
            with conn:
                request=conn.recv(8192)
                assert request.startswith(b'GET / HTTP/1.1\r\n')
                assert b'initialize' not in request and conn.recv(1)==b''
