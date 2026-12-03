"""Independent adversarial checks. All transports/state are synthetic."""
from dataclasses import replace
from types import SimpleNamespace
import json
import pytest

from orchestrator.agent_inbox import CodexReader, Source, Inbox, InboundError, git_read
from orchestrator.db import DB


class WS:
    def __init__(self, responses):
        self.responses = list(responses)
        self.sent = []
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def send(self, value): self.sent.append(json.loads(value))
    def recv(self, **kw): return json.dumps(self.responses.pop(0))


def source(**kw):
    return Source(id='c1', project_id='demo', agent_id='agent1', assignment_id='job1',
                  kind='codex', enabled=True, thread_id='thread1', endpoint='ws://127.0.0.1:4500', **kw)


def envelope(phase='final_answer', text='hello'):
    return [{'id':1,'result':{}}, {'id':2,'result':{'thread':{'id':'thread1'}}},
            {'id':3,'result':{'data':[{'id':'turn1','status':'completed','items':[
                {'id':'item1','type':'agentMessage','phase':phase,'text':text}]}],
                'nextCursor':None}}]


def test_official_partial_answer_is_accepted():
    ws = WS(envelope(phase='partial_answer'))
    rows, checkpoint, more = CodexReader(lambda *a,**k: ws).read(source(), {})
    assert len(rows) == 1 and rows[0]['phase'] == 'partial_answer'


def test_server_request_with_response_id_is_never_accepted():
    responses = envelope()
    responses[0]['method'] = 'item/commandExecution/requestApproval'
    ws = WS(responses)
    with pytest.raises(InboundError):
        CodexReader(lambda *a,**k: ws).read(source(), {})
    assert not any(v.get('method','') in ('thread/read','thread/turns/list') for v in ws.sent)


def test_terminal_identity_namespace_changes_with_socket(tmp_path):
    s = Source(id='h1', project_id='demo', agent_id='a1', assignment_id='j1', kind='herdr',enabled=True,
               herdr_name='orq-a1-demo',pane_id='w1:p1',terminal_id='t1',workspace_id='w1')
    cfg = SimpleNamespace(projects={'demo': SimpleNamespace(path=tmp_path)}, herdr_socket='/socket/one')
    key1 = s.key(cfg)
    cfg.herdr_socket = '/socket/two'
    assert key1 != s.key(cfg)


def test_codex_stable_ids_do_not_drop_same_text(tmp_path):
    s = source()
    cfg = SimpleNamespace(projects={'demo': SimpleNamespace(path=tmp_path)}, inbound_sources={'c1':s})
    responses = envelope()
    items = responses[-1]['result']['data'][0]['items']
    items.append(dict(items[0], id='item2'))
    ws = WS(responses)
    db = DB(tmp_path/'app.sqlite')
    inbox = Inbox(db,cfg,None,codex=CodexReader(lambda *a,**k:ws))
    assert inbox.refresh('c1')['added'] == 2
    assert len(inbox.page('demo')['events']) == 2


def test_codex_updates_preserve_revision(tmp_path):
    s = source()
    cfg = SimpleNamespace(projects={'demo': SimpleNamespace(path=tmp_path)}, inbound_sources={'c1':s})
    streams = iter([WS(envelope(phase='commentary')),WS(envelope(phase='final_answer'))])
    db = DB(tmp_path/'app.sqlite')
    inbox = Inbox(db,cfg,None,codex=CodexReader(lambda *a,**k:next(streams)))
    assert inbox.refresh('c1')['added'] == 1
    assert inbox.refresh('c1')['added'] == 1
    assert [e['phase'] for e in inbox.page('demo')['events']] == ['commentary','final_answer']


def test_foreign_thread_never_advances_or_retains(tmp_path):
    s=source(); cfg=SimpleNamespace(projects={'demo':SimpleNamespace(path=tmp_path)},inbound_sources={'c1':s})
    replies=envelope(text='foreign-private-text'); replies[1]['result']['thread']['id']='foreign'
    db=DB(tmp_path/'app.sqlite'); inbox=Inbox(db,cfg,None,codex=CodexReader(lambda *a,**k:WS(replies)))
    assert inbox.refresh('c1')['status']=='UNKNOWN'
    assert inbox.page('demo')['events']==[]
    row=db.one('SELECT checkpoint,version FROM inbound_sources')
    assert json.loads(row['checkpoint'])=={} and row['version']==0


def test_git_local_read_disables_implicit_network_fetch(tmp_path, monkeypatch):
    from orchestrator import agent_inbox as ai
    commit='a'*40; blob='b'*40
    body=json.dumps({'schema':'aiorchestrator-return/1','project_id':'demo','agent_id':'a1',
                     'assignment_id':'j1','events':[]}).encode()
    calls=[]
    outputs=iter([commit.encode(),b'100644 blob '+blob.encode()+b'\treceipt.json\0',str(len(body)).encode(),body])
    def fake(args, **kw):
        calls.append((args,kw)); return SimpleNamespace(returncode=0,stdout=next(outputs))
    monkeypatch.setattr(ai.subprocess,'run',fake)
    s=Source(id='g1',project_id='demo',agent_id='a1',assignment_id='j1',kind='git',enabled=True,
             ref='refs/heads/return',receipt_path='receipt.json')
    git_read(SimpleNamespace(path=tmp_path),s)
    assert all(kw['env'].get('GIT_NO_LAZY_FETCH')=='1' for _,kw in calls)


def test_unsigned_feed_cursor_integer_is_bounded(tmp_path):
    import base64
    from orchestrator.agent_inbox import canonical
    s=source(); cfg=SimpleNamespace(projects={'demo':SimpleNamespace(path=tmp_path)},inbound_sources={'c1':s})
    inbox=Inbox(DB(tmp_path/'app.sqlite'),cfg,None)
    page=inbox.page('demo')
    value=json.loads(base64.urlsafe_b64decode(page['cursor']))
    value['after']=10**100
    cursor=base64.urlsafe_b64encode(canonical(value)).decode()
    with pytest.raises(InboundError):
        inbox.page('demo',cursor=cursor)


def test_cadence_and_disable_do_not_rebind_retained_identity(tmp_path):
    s=source(); cfg=SimpleNamespace(projects={'demo':SimpleNamespace(path=tmp_path)},inbound_sources={'c1':s})
    assert s.key(cfg)==replace(s,enabled=False).key(cfg)
    assert s.key(cfg)==replace(s,refresh_interval_s=300).key(cfg)


def test_latest_preview_keeps_item_order_within_each_turn():
    replies=envelope(text='old')
    replies[-1]['result']['nextCursor']='opaque-new-page'
    latest={'id':'new-turn','status':'completed','items':[
        {'type':'agentMessage','id':'new-c','phase':'commentary','text':'first commentary'},
        {'type':'agentMessage','id':'new-f','phase':'final_answer','text':'then final'}]}
    replies.append({'id':4,'result':{'data':[latest],'nextCursor':None}})
    ws=WS(replies)
    rows,_,_=CodexReader(lambda *a,**kw:ws).read(source(),{})
    assert [r['text'] for r in rows]==['old','first commentary','then final']


def test_default_transport_end_to_end_synthetic_websocket(monkeypatch):
    import threading
    from websockets.sync.server import serve
    sent=[]
    def handler(ws):
        for _ in range(4):
            msg=json.loads(ws.recv(timeout=2));sent.append(msg)
            method=msg['method']
            if method=='initialized': continue
            assert method in ('initialize','thread/read','thread/turns/list')
            result={} if method=='initialize' else ({'thread':{'id':'thread1'}} if method=='thread/read'
                else envelope()[-1]['result'])
            ws.send(json.dumps({'id':msg['id'],'result':result}))
    monkeypatch.setenv('HTTP_PROXY','http://192.0.2.1:9')
    monkeypatch.setenv('ALL_PROXY','socks5://192.0.2.1:9')
    with serve(handler,'127.0.0.1',0) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            s=replace(source(),endpoint='ws://127.0.0.1:'+str(server.socket.getsockname()[1]))
            rows,checkpoint,more=CodexReader().read(s,{})
            assert [r['text'] for r in rows]==['hello'] and not more
        finally:
            server.shutdown();thread.join(timeout=3)
    assert [m['method'] for m in sent]==['initialize','initialized','thread/read','thread/turns/list']


def test_default_transport_never_follows_redirect(monkeypatch,tmp_path):
    import socket,threading
    listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(1);listener.settimeout(3)
    def handler():
        conn,_=listener.accept()
        with conn:
            conn.recv(8192)
            conn.sendall(b'HTTP/1.1 307 Temporary Redirect\r\nLocation: ws://192.0.2.1:9/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
    thread=threading.Thread(target=handler,daemon=True);thread.start()
    original=socket.create_connection; calls=[]
    def guarded(address,*args,**kwargs):
        calls.append(address)
        assert address[0]=='127.0.0.1', 'must not connect to redirect target'
        return original(address,*args,**kwargs)
    monkeypatch.setattr(socket,'create_connection',guarded)
    try:
        s=replace(source(),endpoint='ws://127.0.0.1:'+str(listener.getsockname()[1]))
        cfg=SimpleNamespace(projects={'demo':SimpleNamespace(path=tmp_path)},inbound_sources={'c1':s})
        inbox=Inbox(DB(tmp_path/'app.sqlite'),cfg,None)
        result=inbox.refresh('c1')
        assert result['status']=='UNKNOWN' and len(calls)==1
        assert '192.0.2.1' not in str(inbox.page('demo'))
    finally:
        listener.close();thread.join(timeout=3)


def test_passive_read_does_not_block_existing_schedule_clock(tmp_path):
    import threading
    from orchestrator.scheduling import Scheduler
    started=threading.Event(); release=threading.Event(); clock_progress=threading.Event()
    count=[]
    def passive():
        started.set(); release.wait(2)
    scheduler=Scheduler(DB(tmp_path/'app.sqlite'),tick_s=0.05,on_tick=passive)
    def tick():
        count.append(1)
        if started.is_set(): clock_progress.set()
    scheduler.tick=tick
    scheduler.start()
    try:
        assert started.wait(1)
        assert clock_progress.wait(1), 'passive read blocked scheduling'
        assert not release.is_set()
        jobs={j.id for j in scheduler._aps.get_jobs()}
        assert jobs=={'orq-tick','orq-return-read'}
    finally:
        release.set();scheduler.shutdown()


def test_bridge_explicit_common_directory_outside_worktree_is_supported(tmp_path):
    from orchestrator.agent_inbox import canonical,digest,parse_source
    work=tmp_path/'work';work.mkdir();common=tmp_path/'common';common.mkdir()
    (work/'.git').write_text('gitdir: '+str(common))
    state=common/'state.json';eid='e'*64
    data={'schema':'control-event-bridge/1','source':'local:test','initial_commit':'a'*40,'cursor':'b'*40,
          'thread_uuid':'thread1','resume_requested':False,'events':{eid:{'id':eid,'thread_uuid':'thread1',
          'commit':'b'*40,'previous_commit':'a'*40,'control_sha256':'c'*64,'status':'QUEUE_CALL_RETURNED',
          'observed_at':'2026-11-12T00:00:00Z'}}}
    state.write_bytes(canonical({'data':data,'sha256':digest(data)}))
    project=SimpleNamespace(path=work)
    s=parse_source(dict(id='bridge1',project_id='demo',agent_id='a1',assignment_id='j1',kind='bridge',
        enabled=True,state_path=str(state),expected_source='local:test',thread_id='thread1'),{'demo':project})
    cfg=SimpleNamespace(projects={'demo':project},inbound_sources={'bridge1':s})
    inbox=Inbox(DB(tmp_path/'app.sqlite'),cfg,None)
    assert inbox.refresh('bridge1')['added']==1
    event=inbox.page('demo')['events'][0]
    assert event['kind']=='bridge' and event['phase']=='QUEUE_CALL_RETURNED'
    assert event['text'].endswith('no verificadas.')


@pytest.mark.parametrize('active',[False,True])
def test_activity_retained_from_same_reads_without_extra_rpc(active):
    responses=envelope();responses[2]['result']['data'][0]['status']='inProgress' if active else 'completed'
    if active:responses.append({'id':4,'result':responses[2]['result']})
    ws=WS(responses);rows,checkpoint,more=CodexReader(lambda *a,**k:ws).read(source(),{})
    assert checkpoint['activity']['phase']==('working' if active else 'idle')
    assert [v['method'] for v in ws.sent]==['initialize','initialized','thread/read','thread/turns/list']+(['thread/turns/list'] if active else [])
    assert not any(v.get('method')=='turn/start' for v in ws.sent)
