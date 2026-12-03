"""Read-only retained ACP projection and bounded native pagination, no live agent."""
import json
from contextlib import contextmanager
from types import SimpleNamespace as NS

from orchestrator import status_diagnosis as sd
from orchestrator.native_executor import NativeRPC
from orchestrator.remote_closure import digest, SCHEMA
from test_remote_git import channel, remote_manager, enable, add, tick, request
from test_status_diagnosis import q


def test_first_window_stays_five_and_keeps_unread_cursor(channel, monkeypatch):
    x=channel;enable(x);add(x,request());tick(x)
    cid='remote-'+'5'*32;turn='turn-070'
    x.db.conn().execute('CREATE TABLE native_turns(command_id,thread_id,cwd,endpoint,state,turn_id)')
    x.db.conn().execute('INSERT INTO native_turns VALUES(?,?,?,?,?,?)',
        (cid,x.b.thread_id,'/demo','ws://127.0.0.1:25555','DELIVERED',turn))
    binding=NS(backend='codex',project_id=x.b.project_id,agent_id=x.b.agent_id,
               thread_id=x.b.thread_id,native_endpoint='ws://127.0.0.1:25555')
    monkeypatch.setattr(x.remote,'local_runtime',lambda mid:NS(binding=binding,
        config=NS(enabled=True,project_path='/demo'),journal=NS(path=x.db.path)))
    seen=[]
    @contextmanager
    def session(self,*,read_only):
        assert read_only
        def call(method,p):
            seen.append(method)
            if method=='thread/read':return {'thread':{'id':x.b.thread_id,'cwd':'/demo'}}
            if method=='thread/turns/list':return {'data':[{'id':turn,'status':'inProgress'}],'nextCursor':None}
            assert method=='thread/items/list'
            def message(i):return {'turnId':turn,'item':{'type':'agentMessage','id':'m'+str(i),'text':'Señal registrada','phase':'commentary'}}
            if p.get('cursor') is None:
                assert p['limit']==5
                return {'data':[message(i) for i in range(4)]+[{'turnId':turn,'item':{'type':'toolCall'}}], 'nextCursor':'p2'}
            if p['cursor']=='p2':
                assert p['limit']==1
                return {'data':[message(4)],'nextCursor':'p3'}
            assert p['cursor']=='p3'
            return {'data':[message(5)],'nextCursor':None}
        yield call
    monkeypatch.setattr(NativeRPC,'session',session)
    first,_,_=sd.local_messages(x.m,x.b,{'id':cid},q())
    assert len(first)==5
    second,_,_=sd.local_messages(x.m,x.b,{'id':cid},q('child',parent_query_id='q1',question='¿Qué dijo antes?'))
    assert any(v[0]=='m5' for v in second)
    assert set(seen)=={'thread/read','thread/turns/list','thread/items/list'}


def test_acp_retained_summary_is_declaration_not_test(channel, monkeypatch):
    x=channel;enable(x);add(x,request());tick(x)
    job=x.db.jobs()[0]; did='remote-'+'7'*32
    identity=dict(machine_id=x.b.machine_id,project_id=x.b.project_id,agent_id=x.b.agent_id,
                  thread_id=x.b.thread_id,task_id=job['task_id'],dispatch_id=did)
    text='Se terminó la revisión solicitada.'
    body=json.dumps(dict(source='acp_agent_report',dispatch_id=did,session_id=x.b.thread_id,
                         report={'summary':text}))
    receipt=dict(schema=SCHEMA,receipt_id='r070',sequence=1,identity=identity,
                 technical_status='succeeded',summary=text,control=None,
                 evidence=[dict(id='acp:'+did,kind='result',content=body,sha256=sd.fingerprint(body))])
    remote=dict(id=did,status='succeeded',identity=identity,
                closure=dict(receipt=receipt,receipt_sha256=digest(receipt),integrity=True))
    def forbidden(*a,**kw):raise AssertionError('A retained final report must not open a session')
    monkeypatch.setattr(sd,'local_messages',forbidden)
    refs,gaps,_,_,final=sd.collect(x.m,x.b,job,remote,q())
    declaration=next(r for r in refs if r['source']=='message')
    assert final and declaration['excerpt']==text and declaration['basis']=='retained_acp_declaration'
    assert 'test_evidence' not in sd.route_options('¿La prueba se ejecutó?',refs)[0]
    assert any('Sin resultado de prueba' in g for g in gaps)
    assert next(r for r in refs if r['source']=='artifact')['id']=='artifact:acp:'+did
    wrong=json.loads(body);wrong['session_id']='other-session'
    receipt['evidence'][0]['content']=json.dumps(wrong)
    receipt['evidence'][0]['sha256']=sd.fingerprint(json.dumps(wrong))
    remote['closure']['receipt_sha256']=digest(receipt)
    refs,*_=sd.collect(x.m,x.b,job,remote,q())
    assert not any(r['source']=='message' for r in refs)

    receipt['evidence'][0].update(id='private-label', content=body, sha256=sd.fingerprint(body))
    remote['closure']['receipt_sha256']=digest(receipt)
    refs,*_=sd.collect(x.m,x.b,job,remote,q())
    assert not any(r['source']=='message' for r in refs)
    assert next(r for r in refs if r['source']=='artifact')['id']=='artifact:0'
