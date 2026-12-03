"""Offline adversarial return-channel checks. No real agents, providers or services."""
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace

import pytest

from orchestrator.agent_inbox import (Source, Inbox, InboundError, CodexReader, parse_source,
                                     canonical, digest, scrub)
from orchestrator.config import ConfigError, load
from orchestrator.db import DB, SCHEMA_VERSION
from test_orchestrator import env  # noqa: F401


def source(kind='herdr', **overrides):
    args = dict(id='read1',project_id='demo',agent_id='existing',assignment_id='assignment1',kind=kind,enabled=True)
    args.update({'herdr':dict(herdr_name='existing',pane_id='pane1',terminal_id='terminal1',workspace_id='workspace1'),
                 'codex':dict(endpoint='ws://127.0.0.1:7788',thread_id='thread1'),
                 'git':dict(ref='refs/heads/returns',receipt_path='returns.json'),
                 'bridge':dict(state_path='bridge/state.json',expected_source='origin/private/branch',thread_id='thread1')}[kind])
    return Source(**{**args,**overrides})


def inbox(env, s=None, **kwargs):
    s = s or source()
    cfg = replace(env.cfg,inbound_sources={s.id:s})
    env.herdr.agents['existing'] = dict(name='existing',pane_id='pane1',terminal_id='terminal1',workspace_id='workspace1')
    env.herdr.agent_read_visible = lambda name,**kw:'Terminal actual'
    return Inbox(env.db,cfg,env.herdr,**kwargs)


def test_capture_not_message_no_job_mutation_and_durable_dedup(env):
    box = inbox(env)
    before = env.db.rows('SELECT * FROM jobs')
    assert box.refresh('read1')['added'] == 1
    assert box.refresh('read1')['added'] == 0
    data = box.page('demo')
    assert data['events'][0]['kind'] == 'capture' and data['acceptance'] == 'NOT_INFERRED'
    assert env.db.rows('SELECT * FROM jobs') == before and not env.herdr.prompts
    box2 = Inbox(DB(env.db.path),box.cfg,env.herdr)
    assert box2.refresh('read1')['added'] == 0
    assert not box2.page('demo',cursor=data['cursor'])['events']


def test_capture_change_creates_revision_and_identity_change_retains_nothing(env):
    box = inbox(env)
    box.refresh('read1')
    env.herdr.agent_read_visible = lambda name,**kw:'Respuesta distinta'
    assert box.refresh('read1')['added'] == 1
    def moved(name,**kw):
        env.herdr.agents[name]['terminal_id'] = 'new'
        return 'Do not retain wrong terminal'
    env.herdr.agent_read_visible = moved
    assert box.refresh('read1')['status'] == 'UNKNOWN'
    assert len(box.page('demo')['events']) == 2
    assert 'Do not retain' not in str(box.page('demo'))


def test_no_fallback_to_recent_read_or_conversation_files(env):
    box = inbox(env)
    env.herdr.agent_read = lambda *a,**k: pytest.fail('recent read moves terminal')
    env.herdr.conversation_of = lambda *a,**k: pytest.fail('no /proc inspection')
    env.herdr.agent_read_visible = lambda name,**kw: (_ for _ in ()).throw(ValueError('raw-secret'))
    assert box.refresh('read1')['status'] == 'UNKNOWN'
    assert 'raw-secret' not in str(box.page('demo'))


def test_scope_cursor_rejects_other_project_filters_and_rebinding(env):
    box = inbox(env)
    box.refresh('read1')
    cursor = box.page('demo')['cursor']
    for args in [('other',{}),('demo',{'agent_id':'another'}),('demo',{'assignment_id':'other'})]:
        with pytest.raises(InboundError):
            box.page(args[0],cursor=cursor,**args[1])
    box.cfg = replace(box.cfg,inbound_sources={'read1':replace(source(),assignment_id='changed')})
    with pytest.raises(InboundError):
        box.page('demo',cursor=cursor)
    assert not box.page('demo')['events']


def test_pagination_and_retained_gets_are_passive(env):
    box = inbox(env)
    for text in ('one','two','three'):
        env.herdr.agent_read_visible = lambda _,text=text,**kw:text
        box.refresh('read1')
    env.herdr.agent_get = lambda *a: pytest.fail('GET must not consult external source')
    p = box.page('demo',limit=2)
    assert p['has_more'] and len(p['events']) == 2
    last = box.page('demo',cursor=p['cursor'],limit=2)
    assert [e['text'] for e in last['events']] == ['three'] and not last['has_more']


def test_redaction_before_storage(env):
    box = inbox(env)
    env.herdr.agent_read_visible = lambda _,**kw: 'api_key=super-private-value token: abcdef authorization: Bearer abc password=hello sk-proj-' + 'x'*32
    box.refresh('read1')
    saved = env.db.rows('SELECT text FROM inbound_events')[0]['text']
    assert all(secret not in saved for secret in ('super-private-value','abcdef','Bearer abc','hello','x'*32))
    assert 'REDACTADO' in saved


def test_concurrent_refresh_cas_no_duplicates(env):
    box = inbox(env)
    barrier = threading.Barrier(2)
    env.herdr.agent_read_visible = lambda _,**kw: (barrier.wait(), 'same')[1]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _,**kw:box.refresh('read1'),range(2)))
    assert sorted(r['status'] for r in results) == ['CONCURRENT_REFRESH','CURRENT_SNAPSHOT']
    assert len(box.page('demo')['events']) == 1


def test_disabled_and_unknown_source_do_not_read(env):
    box = inbox(env,replace(source(),enabled=False))
    env.herdr.agent_get = lambda *a: pytest.fail('disabled')
    for sid in ('read1','absent'):
        with pytest.raises(InboundError):box.refresh(sid)


class Socket:
    def __init__(self, replies):self.replies,self.sent = replies,[]
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def send(self,text):self.sent.append(json.loads(text))
    def recv(self,**kw):
        require_timeout = kw['timeout']
        assert require_timeout > 0
        return json.dumps(self.replies.pop(0))


def codex_reader(turns=None, next_cursor=None, *, thread='thread1', extra=None):
    replies = [{'id':1,'result':{'userAgent':'codex/test'}},
               {'id':2,'result':{'thread':{'id':thread}}},
               {'id':3,'result':{'data':turns or [],'nextCursor':next_cursor}},
               {'id':4,'result':{'data':turns or [],'nextCursor':None}}]
    if extra: replies.insert(0,extra)
    ws = Socket(replies)
    def connect(url, **kwargs):
        assert url == 'ws://127.0.0.1:7788' and kwargs['proxy'] is None
        assert kwargs['max_size'] == 1_000_000 and kwargs['sock'] is None
        return ws
    return CodexReader(connect), ws


def turn(text='hello', item_id='m1', status='completed', phase='final_answer'):
    return {'id':'turn1','status':status,'items':[{'type':'agentMessage','id':item_id,'text':text,'phase':phase}]}


def test_codex_official_read_only_method_allowlist_and_no_tool_content(env):
    t = turn()
    t['items'].append({'type':'reasoning','id':'reason','text':'PRIVATE CHAIN'})
    t['items'].append({'type':'commandExecution','id':'tool','command':'PRIVATE SECRET'})
    reader, ws = codex_reader([t])
    box = inbox(env,source('codex'),codex=reader)
    assert box.refresh('read1')['added'] == 1
    e = box.page('demo')['events'][0]
    assert e['kind'] == 'message' and e['text'] == 'hello' and e['phase'] == 'final_answer'
    assert [x['method'] for x in ws.sent] == ['initialize','initialized','thread/read','thread/turns/list']
    assert 'includeTurns' not in ws.sent[-2]['params']
    assert ws.sent[-1]['params']['itemsView'] == 'full'
    assert 'PRIVATE' not in str(box.page('demo'))


def test_codex_same_text_distinct_ids_and_revisions_not_lost(env):
    reader, _ = codex_reader([turn('same')])
    box = inbox(env,source('codex'),codex=reader)
    box.refresh('read1')
    reader2,_ = codex_reader([turn('same',item_id='m2')])
    box.codex = reader2
    assert box.refresh('read1')['added'] == 1
    box.codex,_ = codex_reader([turn('updated')])
    assert box.refresh('read1')['added'] == 1
    assert len(box.page('demo')['events']) == 3


def test_codex_cursor_durable_and_tail_revisited(env):
    reader, ws = codex_reader([turn()],next_cursor='opaque-p2')
    box = inbox(env,source('codex'),codex=reader)
    assert box.refresh('read1')['status'] == 'MORE'
    box.codex, ws2 = codex_reader([dict(turn('next'),id='turn2')])
    box.refresh('read1')
    assert ws2.sent[-1]['params']['cursor'] == 'opaque-p2'
    restored = Inbox(DB(env.db.path),box.cfg,env.herdr)
    restored.codex,ws3 = codex_reader([dict(turn('next'),id='turn2'),dict(turn('future'),id='turn3')])
    assert restored.refresh('read1')['added'] == 1
    assert ws3.sent[-1]['params']['cursor'] == 'opaque-p2'


def test_active_turn_does_not_advance_and_final_text_is_observed(env):
    reader,_ = codex_reader([turn('draft',status='inProgress',phase='commentary')],next_cursor='p2')
    box = inbox(env,source('codex'),codex=reader)
    assert box.refresh('read1')['status'] == 'CURRENT_SNAPSHOT'
    box.codex,ws = codex_reader([turn('final')],next_cursor='p2')
    assert box.refresh('read1')['added'] == 1
    assert 'cursor' not in ws.sent[-2]['params']


@pytest.mark.parametrize('payload', [
    {'id':1,'method':'approval/request','params':{}},
    {'id':1,'error':{'message':'secret'}},
])
def test_codex_approval_and_errors_fail_without_response_or_cursor(env,payload):
    reader,ws = codex_reader(extra=payload)
    box = inbox(env,source('codex'),codex=reader)
    assert box.refresh('read1')['status'] == 'UNKNOWN'
    assert len(ws.sent) == 1 and not box.page('demo')['events']
    assert 'secret' not in str(box.page('demo'))


def test_wrong_thread_and_malformed_batch_atomic(env):
    reader,_=codex_reader([turn()],thread='other')
    box=inbox(env,source('codex'),codex=reader)
    assert box.refresh('read1')['status'] == 'UNKNOWN'
    bad=turn('bad');bad['items'][0]['text']=None
    box.codex,_=codex_reader([turn(),dict(bad,id='turn2')],next_cursor='p2')
    assert box.refresh('read1')['status'] == 'UNKNOWN'
    assert not box.page('demo')['events']
    state=env.db.one('SELECT checkpoint FROM inbound_sources')['checkpoint']
    assert state == '{}'


@pytest.mark.parametrize('url',['ws://localhost:1','ws://example.org:1','wss://127.0.0.1:1','ws://127.0.0.1:1?token=x',
                              'ws://user:secret@127.0.0.1:1','ws://127.0.0.1:1/path','ws://127.0.0.1:bad'])
def test_codex_endpoint_restrictions(env,url):
    with pytest.raises(InboundError):parse_source({**source('codex').__dict__,'endpoint':url},env.cfg.projects)


def clean_source(s):return {k:v for k,v in s.__dict__.items() if v != ''}


def test_parse_each_adapter(env):
    for kind in ('codex','git','herdr','bridge'):
        assert parse_source(clean_source(source(kind)),env.cfg.projects).kind == kind


def git_repo(env):
    path=env.cfg.projects['demo'].path
    def git(*args):return subprocess.run(['git','-C',str(path),*args],check=True,capture_output=True).stdout.decode().strip()
    git('init','-b','returns')
    git('config','user.name','Test');git('config','user.email','test@example.invalid')
    return path,git


def receipt(events=None, **kw):
    return {'schema':'aiorchestrator-return/1','project_id':'demo','agent_id':'existing','assignment_id':'assignment1',
            'events':events if events is not None else [{'id':'event1','phase':'completed','text':'Result declared'}],**kw}


def test_git_receipt_end_to_end_local_no_network_and_isolation(env):
    path,git=git_repo(env)
    (path/'returns.json').write_text(json.dumps(receipt()))
    git('add','returns.json');git('commit','-m','receipt')
    box=inbox(env,source('git'))
    assert box.refresh('read1')['added'] == 1
    e=box.page('demo')['events'][0]
    assert e['kind']=='receipt' and e['phase']=='completed' and e['origin']['verification']=='reported_only'
    assert box.refresh('read1')['added'] == 0
    (path/'returns.json').write_text(json.dumps(receipt(project_id='other')))
    git('add','returns.json');git('commit','-m','wrong project')
    assert box.refresh('read1')['status']=='UNKNOWN' and len(box.page('demo')['events'])==1


def test_git_symlink_and_accepted_receipt_rejected(env):
    path,git=git_repo(env)
    (path/'private').write_text('do not read')
    (path/'returns.json').symlink_to('private')
    git('add','returns.json');git('commit','-m','link')
    box=inbox(env,source('git'))
    assert box.refresh('read1')['status']=='UNKNOWN'
    (path/'returns.json').unlink()
    (path/'returns.json').write_text(json.dumps(receipt([{'id':'e1','phase':'accepted','text':'accept'}])))
    git('add','returns.json');git('commit','-m','untrusted acceptance')
    assert box.refresh('read1')['status']=='UNKNOWN' and not box.page('demo')['events']


def bridge_state():
    eid='b'*64
    return {'schema':'control-event-bridge/1','source':'origin/private/branch','initial_commit':'a'*40,'cursor':'c'*40,
            'thread_uuid':'thread1','resume_requested':False,'events':{eid:{'id':eid,'thread_uuid':'thread1','commit':'c'*40,
            'control_sha256':'d'*64,'status':'QUEUE_CALL_RETURNED','observed_at':'2026-11-12T00:00:00Z',
            'diagnostics':'SECRET-PATH','stdout':'SECRET-TEXT'}}}


def test_existing_bridge_state_observed_without_watcher_or_receipt_claim(env):
    path=env.cfg.projects['demo'].path/'bridge';path.mkdir()
    data=bridge_state()
    (path/'state.json').write_bytes(canonical({'data':data,'sha256':digest(data)}))
    box=inbox(env,source('bridge'))
    assert box.refresh('read1')['added']==1
    e=box.page('demo')['events'][0]
    assert e['kind']=='bridge' and e['phase']=='QUEUE_CALL_RETURNED'
    assert 'no verificadas' in e['text'] and 'SECRET' not in str(box.page('demo'))
    data['thread_uuid']='other'
    (path/'state.json').write_bytes(canonical({'data':data,'sha256':digest(data)}))
    assert box.refresh('read1')['status']=='UNKNOWN'


def test_bridge_ancestor_symlink_rejected(env,tmp_path):
    path=env.cfg.projects['demo'].path/'bridge'
    path.symlink_to(tmp_path,target_is_directory=True)
    data=bridge_state();(tmp_path/'state.json').write_bytes(canonical({'data':data,'sha256':digest(data)}))
    box=inbox(env,source('bridge'))
    assert box.refresh('read1')['status']=='UNKNOWN' and not box.page('demo')['events']


def test_auto_refresh_uses_existing_tick_interval_and_persists_due_time(env):
    from orchestrator.scheduling import Scheduler
    now=[1000]
    box=inbox(env,clock=lambda:now[0])
    scheduler=Scheduler(env.db,clock=lambda:now[0],on_tick=box.refresh_due)
    scheduler._safe_passive_tick()
    assert len(box.page('demo')['events'])==1
    env.herdr.agent_read_visible=lambda _,**kw:'future response'
    scheduler._safe_passive_tick()
    assert len(box.page('demo')['events'])==1
    restored=Inbox(DB(env.db.path),box.cfg,env.herdr,clock=lambda:now[0])
    assert restored.refresh_due()['status']=='NOT_DUE'
    now[0]+=60
    scheduler._safe_passive_tick()
    assert len(box.page('demo')['events'])==2
    assert not env.herdr.prompts and not env.db.rows('SELECT * FROM jobs')


def test_auto_multiple_sources_fair_and_errors_do_not_stop_clock(env):
    box=inbox(env)
    other=replace(source(),id='other',agent_id='missing',herdr_name='missing')
    box.cfg=replace(box.cfg,inbound_sources={'read1':source(),'other':other})
    assert box.refresh_due()['status']=='UNKNOWN'
    assert box.refresh_due()['status']=='CURRENT_SNAPSHOT'
    assert box.refresh_due()['status']=='NOT_DUE'


def test_enable_and_interval_changes_preserve_cursor_identity(env):
    box=inbox(env)
    box.refresh('read1')
    old=source().key(box.cfg)
    changed=replace(source(),enabled=False,refresh_interval_s=300)
    assert changed.key(box.cfg)==old


def test_extreme_cursor_rejected_before_sqlite(env):
    box=inbox(env)
    cur=json.loads(base64.urlsafe_b64decode(box.page('demo')['cursor']))
    cur['after']=10**100
    with pytest.raises(InboundError):box.page('demo',cursor=base64.urlsafe_b64encode(canonical(cur)).decode())


def test_git_same_event_unchanged_in_new_commit_not_duplicated(env):
    path,git=git_repo(env)
    (path/'returns.json').write_text(json.dumps(receipt()))
    git('add','returns.json');git('commit','-m','receipt')
    box=inbox(env,source('git'));box.refresh('read1')
    (path/'elsewhere.txt').write_text('other change')
    git('add','elsewhere.txt');git('commit','-m','other')
    assert box.refresh('read1')['added']==0


def test_codex_latest_preview_while_backfilling_history(env):
    reader,ws=codex_reader([turn('old')],next_cursor='p2')
    ws.replies[-1]['result']['data']=[dict(turn('latest'),id='turn-latest')]
    box=inbox(env,source('codex'),codex=reader)
    assert box.refresh('read1')['added']==2
    assert [e['text'] for e in box.page('demo')['events']]==['old','latest']
    assert ws.sent[-1]['params']['sortDirection']=='desc'


def test_existing_scheduler_separate_passive_job_not_queue_clock(env,monkeypatch):
    from orchestrator.scheduling import Scheduler
    from apscheduler.schedulers import background
    calls=[]
    class FakeClock:
        def __init__(self,**kwargs):self.defaults=kwargs['job_defaults'];self.jobs=[]
        def add_job(self,callback,*args,**kw):self.jobs.append((callback,kw))
        def start(self):pass
    monkeypatch.setattr(background,'BackgroundScheduler',FakeClock)
    scheduler=Scheduler(env.db,on_tick=lambda:calls.append('read'))
    scheduler.start()
    assert scheduler._aps.defaults['max_instances']==1
    assert {opts['id'] for _,opts in scheduler._aps.jobs}=={'orq-tick','orq-return-read'}
    scheduler._safe_tick()
    assert not calls  # slow source I/O cannot block due-time calculation
    scheduler._safe_passive_tick()
    assert calls==['read']


def test_bridge_absolute_private_state_for_linked_worktree(env,tmp_path):
    # Common Git directory can live outside project.path in an existing linked worktree.
    data=bridge_state();path=tmp_path/'common'/'state.json';path.parent.mkdir()
    path.write_bytes(canonical({'data':data,'sha256':digest(data)}))
    s=source('bridge',state_path=str(path))
    assert parse_source(clean_source(s),env.cfg.projects).state_path==str(path)
    box=inbox(env,s)
    assert box.refresh('read1')['added']==1


def test_latest_retained_view_and_incremental_cursor(env):
    box=inbox(env)
    for i in range(5):
        env.herdr.agent_read_visible=lambda _,i=i,**kw:str(i)
        box.refresh('read1')
    data=box.page('demo',limit=2,latest=True)
    assert [x['text'] for x in data['events']]==['3','4']
    assert not data['has_more']
    env.herdr.agent_read_visible=lambda _,**kw:'5';box.refresh('read1')
    assert [x['text'] for x in box.page('demo',cursor=data['cursor'])['events']]==['5']


def test_codex_real_loopback_websocket_transport_without_agent(env):
    from websockets.sync.server import serve
    seen=[]
    def handler(ws):
        for frame in ws:
            request=json.loads(frame);seen.append(request['method'])
            if request['method']=='initialized':continue
            if request['method']=='initialize':result={'userAgent':'test-not-codex'}
            elif request['method']=='thread/read':result={'thread':{'id':'thread1'}}
            elif request['method']=='thread/turns/list':result={'data':[turn('wire response')],'nextCursor':None}
            else:pytest.fail('mutating RPC')
            ws.send(json.dumps({'id':request['id'],'result':result}))
    with serve(handler,'127.0.0.1',0) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        port=server.socket.getsockname()[1]
        s=source('codex',endpoint=f'ws://127.0.0.1:{port}')
        box=inbox(env,s)
        assert box.refresh('read1')['added']==1
        assert box.page('demo')['events'][0]['text']=='wire response'
        server.shutdown();thread.join(5)
    assert seen==['initialize','initialized','thread/read','thread/turns/list']


def test_same_item_text_reverts_without_losing_latest_observation(env):
    reader,_=codex_reader([turn('A')]);box=inbox(env,source('codex'),codex=reader)
    box.refresh('read1')
    for text in ('B','A'):
        box.codex,_=codex_reader([turn(text)])
        assert box.refresh('read1')['added']==1
    assert [e['text'] for e in box.page('demo')['events']]==['A','B','A']
    box.codex,_=codex_reader([turn('A')])
    assert box.refresh('read1')['added']==0


def test_v1_migration_backups_and_preserves_existing_jobs(env):
    import sqlite3
    jid,_=env.db.create_job(dedup_key='migration-key',project_id='demo',agent_id='a1',title='kept',
                          instructions='keep me',criteria=['criterion'],created_by='test@example.invalid')
    # Reconstruct an otherwise identical synthetic v1 database, before inbox tables.
    env.db.conn().execute('DROP TABLE inbound_events')
    env.db.conn().execute('DROP TABLE inbound_sources')
    env.db.conn().execute('PRAGMA user_version=1')
    migrated=DB(env.db.path)
    assert migrated.one('PRAGMA user_version')[0]==SCHEMA_VERSION
    assert migrated.job(jid)['instructions']=='keep me'
    backups=list((env.db.path.parent/'backups').glob('app-v1-*.sqlite'))
    assert len(backups)==1
    with sqlite3.connect(backups[0]) as c:
        assert c.execute('PRAGMA user_version').fetchone()[0]==1
        assert c.execute('SELECT instructions FROM jobs WHERE id=?',(jid,)).fetchone()[0]=='keep me'
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='inbound_events'").fetchone()
    before=list(migrated.conn().iterdump())
    Inbox(migrated,env.cfg,env.herdr).page('demo')
    assert list(migrated.conn().iterdump())==before
