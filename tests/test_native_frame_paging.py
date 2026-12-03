"""Synthetic API pages through an inert WebSocket; no host endpoint or model."""
import json
import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close
from websockets.frames import Frame, Opcode
from websockets.protocol import CLIENT, Protocol
from orchestrator.agent_inbox import MAX_BYTES
from orchestrator.native_executor import NativeRPC,NativeTransportError
REAL_TURN=NativeRPC.turn

SECRET='fixture-private-close-reason'
ENDPOINT='ws://127.0.0.1:49522';THREAD='fixture-thread';TURN='fixture-original-turn'

def local_payload_overflow(body):
    """Real parser origin, not a hand-authored 1009 with an unknown cause."""
    protocol=Protocol(CLIENT,max_size=MAX_BYTES)
    protocol.receive_data(Frame(Opcode.TEXT,body.encode()).serialize(mask=False))
    protocol.receive_eof()
    return protocol.close_exc

class PagedSocket:
    def __init__(self,owner):self.owner=owner;self.sent=[]
    def __enter__(self):return self
    def __exit__(self,*exc):return False
    def send(self,body):self.sent.append(json.loads(body));self.owner.sent.append(self.sent[-1])
    def recv(self,**kw):
        q=self.sent[-1];method=q['method'];p=q.get('params',{})
        if method=='initialize':value={}
        elif method=='thread/read':value={'thread':{'id':self.owner.thread,'cwd':self.owner.cwd}}
        elif method=='thread/turns/list':value={'data':[{'id':self.owner.turn,'status':'completed'}],'nextCursor':None}
        elif method=='thread/items/list':
            self.owner.limits.append(p['limit'])
            if self.owner.failure=='remote':raise ConnectionClosedError(Close(1009,SECRET),Close(1009,SECRET),True)
            if self.owner.failure=='ordinary':raise ConnectionClosedError(None,None)
            start=int(p.get('cursor','0'));end=start+p['limit']
            value={'data':self.owner.items[start:end],'nextCursor':str(end) if end<len(self.owner.items) else None}
        else:pytest.fail('unexpected RPC: '+method)
        body=json.dumps({'id':q['id'],'result':value})
        if len(body.encode())>MAX_BYTES:
            if self.owner.clock is not None:self.owner.clock.now+=self.owner.elapsed_overflow
            self.owner.oversize_bytes.append(len(body.encode()))
            raise local_payload_overflow(body)
        return body

class Pages:
    def __init__(self,*,failure=None,huge_item=False,thread=THREAD,turn=TURN,cwd='/product'):
        self.thread=thread;self.turn=turn;self.cwd=cwd;self.clock=None;self.elapsed_overflow=0
        self.failure=failure;self.limits=[];self.sent=[];self.connections=[];self.oversize_bytes=[]
        size=MAX_BYTES+10 if huge_item else 30_000
        self.items=[{'turnId':self.turn,'item':{'id':'tool-'+str(i),'type':'commandExecution','output':'x'*size}} for i in range(40 if not huge_item else 1)]
        self.items.append({'turnId':self.turn,'item':{'id':'final','type':'agentMessage','phase':'final_answer','text':'retained fixture final'}})
    def connect(self,uri,**kw):
        assert uri==ENDPOINT and kw['max_size']==MAX_BYTES and kw['proxy'] is None
        self.connections.append(kw);return PagedSocket(self)

def test_large_items_page_recovers_same_turn_with_unchanged_message_cap():
    p=Pages();rpc=NativeRPC(ENDPOINT,connector=p.connect)
    result=rpc.turn(THREAD,'/product',TURN)
    assert result['id']==TURN and result['status']=='completed'
    assert [x['item']['id'] for x in result['items']]==['final']
    assert p.oversize_bytes and p.oversize_bytes[0]>MAX_BYTES
    assert p.limits==[50,25,25] and len(p.connections)==2
    assert not any(q['method']=='turn/start' for q in p.sent)
    assert getattr(rpc,'_observation_deadline',None) is None

@pytest.mark.parametrize('failure',['remote','ordinary'])
def test_peer_close_or_other_websocket_failure_never_retries(failure):
    p=Pages(failure=failure)
    with pytest.raises(NativeTransportError) as caught:NativeRPC(ENDPOINT,connector=p.connect).turn(THREAD,'/product',TURN)
    assert caught.value.diagnostic['cause']=='websocket'
    assert len(p.connections)==1 and SECRET not in str(caught.value)+json.dumps(caught.value.__dict__)

def test_indivisible_item_stays_unknown_at_limit_one_without_truncating():
    p=Pages(huge_item=True)
    with pytest.raises(NativeTransportError) as caught:NativeRPC(ENDPOINT,connector=p.connect).turn(THREAD,'/product',TURN)
    assert p.limits==[50,25,12,6,3,1] and len(p.connections)==6
    assert caught.value.diagnostic=={'stage':'thread/items/list','cause':'local_frame_too_large','errno':None}
    assert not any(q['method']=='turn/start' for q in p.sent)

@pytest.mark.parametrize('elapsed,success',[(8,True),(13,False)])
def test_adaptation_shares_one_original_read_deadline(monkeypatch,elapsed,success):
    from types import SimpleNamespace
    clock=SimpleNamespace(now=0);p=Pages();p.clock=clock;p.elapsed_overflow=elapsed
    monkeypatch.setattr('orchestrator.native_executor.time.monotonic',lambda:clock.now)
    rpc=NativeRPC(ENDPOINT,connector=p.connect)
    if success:
        assert rpc.turn(THREAD,'/product',TURN)['id']==TURN
        assert p.connections[1]['open_timeout']==4
    else:
        with pytest.raises(NativeTransportError) as caught:rpc.turn(THREAD,'/product',TURN)
        assert caught.value.diagnostic['cause']=='timeout' and len(p.connections)==1
    assert getattr(rpc,'_observation_deadline',None) is None

from test_orchestrator import env
from test_native_executor_independent import native_queue,one_criterion_turn
from test_local_agent_bridge import enqueue

def test_queue_same_original_turn_recovers_pages_without_second_start_or_acceptance(native_queue,monkeypatch):
    x=native_queue;jid=enqueue(x);assert x.db.reserve_next()==jid;x.m.dispatch_queued(jid)
    remote=x.m.queued_remote_job('local-primary',jid);native=x.m.local_bridge.adapter.native
    before=native._row(remote['id']);assert x.db.reservations()
    p=Pages(thread='native-thread',turn=before['turn_id'],cwd=str(x.cfg.local_agent_bridge.project_path))
    p.items[-1]['item']['text']=one_criterion_turn()['items'][0]['item']['text']
    peer=NativeRPC(ENDPOINT,connector=p.connect)
    monkeypatch.setattr(x.rpc,'turn',lambda *args:REAL_TURN(peer,*args))
    # NativeRPC.turn is patched by the existing inert queue fixture; preserve
    # its routing and call the captured real method only inside that fixture.
    native.rpc_factory=lambda endpoint:peer
    value=x.m.refresh_job('local-primary',remote['id'],'owner')
    after=native._row(remote['id'])
    assert value['status']=='succeeded' and after['state']=='RECONCILED'
    assert after['turn_id']==before['turn_id'] and after['start_json']==before['start_json']
    assert len(x.rpc.starts)==1 and not x.db.reservations()
    assert x.m._closures().get(remote['id'])['acceptance']=='NOT_REVIEWED'
    assert not x.m.queue_completion_valid(x.db.job(jid))

def test_smaller_page_never_accepts_another_thread_after_reconnect():
    from orchestrator.native_executor import NativeExecutionError
    class Swapped(Pages):
        def connect(self,uri,**kw):
            if self.connections:self.thread='different-thread'
            return super().connect(uri,**kw)
    p=Swapped();rpc=NativeRPC(ENDPOINT,connector=p.connect)
    with pytest.raises(NativeExecutionError) as caught:rpc.turn(THREAD,'/product',TURN)
    assert caught.value.code=='native_protocol_identity' and len(p.connections)==2
    assert p.limits==[50] and not any(q['method']=='turn/start' for q in p.sent)

def test_permission_failure_after_local_overflow_is_not_retried_again():
    p=Pages();attempts=[]
    def connect(uri,**kw):
        attempts.append(uri)
        if len(attempts)>1:raise PermissionError(13,SECRET)
        return p.connect(uri,**kw)
    with pytest.raises(NativeTransportError) as caught:NativeRPC(ENDPOINT,connector=connect).turn(THREAD,'/product',TURN)
    assert len(attempts)==2 and caught.value.diagnostic['cause']=='access_denied'
    assert caught.value.code=='native_access_unavailable'
    assert SECRET not in str(caught.value)+json.dumps(caught.value.__dict__)

def test_local_frame_limit_after_start_never_replays_the_write():
    from test_native_executor_independent import SocketFixture
    ws=SocketFixture([{'id':1,'result':{}},
        {'id':2,'result':{'thread':{'id':THREAD,'cwd':'/product'}}},
        {'id':3,'result':{'data':[],'nextCursor':None}},
        local_payload_overflow(json.dumps({'id':4,'result':{'padding':'x'*MAX_BYTES}}))])
    calls=[]
    def connect(*args,**kwargs):calls.append(1);return ws
    with pytest.raises(NativeTransportError) as caught:
        NativeRPC(ENDPOINT,connector=connect).start(THREAD,'/product','fixture authorized work',{'type':'object'})
    assert caught.value.diagnostic['cause']=='local_frame_too_large'
    assert len(calls)==1 and sum(x['method']=='turn/start' for x in ws.sent)==1
