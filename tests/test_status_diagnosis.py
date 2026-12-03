import json
import pytest
from test_remote_git import remote_manager, channel, exported, enable, add, tick, request, ledger
from orchestrator import status_diagnosis as sd
from orchestrator.bridge_manager import BridgeError
from orchestrator.remote_git import requests, REQUEST_SCHEMA

def q(key='q1',**kwargs):
    return dict(kind='status_query',request_id=key,original_request_id='qa1',**kwargs)

def test_real_git_query_linked_replay_no_job_or_model(channel,monkeypatch):
    x=channel;enable(x);add(x,request());tick(x)
    sd.set_mode(x.m,x.b,'facts')
    old=exported(x); add(x,q());tick(x)
    obs=exported(x,'q1');assert obs['job_id'] is None and obs['receipt'] is None and obs['admission']=='observed'
    assert obs['observation']['state']=='queued'
    def forbidden(*args,**kw):pytest.fail('diagnosis called executor/model')
    monkeypatch.setattr(x.remote,'enqueue',forbidden);monkeypatch.setattr(sd,'interpret',forbidden)
    add(x,q('q2',parent_query_id='q1',question='¿Llegó a empezar la prueba?'));tick(x)
    follow=exported(x,'q2')['observation']
    assert follow['root_query_id']=='q1' and follow['state']=='queued' and 'No hay una fuente' in follow['answer']
    assert follow['changed']==[] and len(x.db.jobs())==1
    tick(x); assert exported(x,'q2')['observation']==follow and exported(x)==old
    assert not ledger(x)['requests']['q2']['job_id']

def test_default_direct_and_cross_parent_terminal(channel):
    x=channel;enable(x);add(x,request(),q());tick(x)
    assert exported(x,'q1')['observation']['state']=='direct'
    sd.set_mode(x.m,x.b,'facts');add(x,q('q2',parent_query_id='missing',question='¿Estado?'));tick(x)
    assert exported(x,'q2')['observation']['state']=='rejected' and len(x.db.jobs())==1
    assert exported(x,'q1')['observation']['state']=='direct'

def test_deny_mutation_destination_sensitive_text_and_duplicate():
    for obj in (q(prompt='start'),q(endpoint='localhost'),q(parent_query_id='q1'),q(question='token=abcdef'),q(question='mira /tmp/f')):
        with pytest.raises(BridgeError):sd.validate(obj)
    with pytest.raises(BridgeError):requests(json.dumps({'schema':REQUEST_SCHEMA,'requests':[q(),q()]}))

def test_dispatch_terminal_and_attempt_change(channel):
    x=channel;x.remote.cfg.prepare_tickets=False;enable(x);add(x,request());tick(x);sd.set_mode(x.m,x.b,'facts');add(x,q());tick(x)
    jid=x.db.reserve_next();x.remote.dispatch_queued(jid)
    dispatch=x.remote.list_jobs('machine')[0]['id']
    add(x,q('bad',parent_query_id='q1',dispatch_id=dispatch,question='¿Qué cambió?'));tick(x)
    assert exported(x,'bad')['observation']['state']=='rejected'
    x.remote.refresh_job('machine',dispatch,'owner')
    add(x,q('final',dispatch_id=dispatch));tick(x)
    out=exported(x,'final')['observation']
    assert out['state']=='report' and any(r['source']=='receipt' for r in out['evidence'])
    assert len(x.db.jobs())==1

def test_web_controls_share_service_and_no_get_side_effects(channel,monkeypatch):
    x=channel;enable(x);add(x,request());tick(x)
    jid=exported(x)['job_id']
    assert sd.view(x.m,'machine',jid)['history']==[] and sd.mode(x.m,x.b)=='direct'
    with pytest.raises(BridgeError):sd.operate(x.m,'machine',jid,{'action':'mode','mode':'facts'})
    with pytest.raises(BridgeError):sd.operate(x.m,'machine',jid,{'action':'mode','mode':'facts','refs_verified':'yes'})
    assert sd.mode(x.m,x.b)=='direct'
    token='ui-'+'f'*32
    sd.operate(x.m,'machine',jid,{'action':'query','query_id':token})
    history=sd.view(x.m,'machine',jid)['history'];assert len(history)==1
    sd.operate(x.m,'machine',jid,{'action':'query','query_id':token})
    assert sd.view(x.m,'machine',jid)['history']==history
    with pytest.raises(BridgeError):sd.operate(x.m,'machine',jid,{'action':'query','query_id':token,'question':'¿Distinta?'})
    with pytest.raises(BridgeError):sd.operate(x.m,'other',jid,{'action':'query','query_id':token})
    assert len(x.db.jobs())==1

def test_native_visible_items_exact_turn_two_windows_and_no_mutation(channel,monkeypatch):
    from types import SimpleNamespace as NS
    from contextlib import contextmanager
    from orchestrator.native_executor import NativeRPC
    x=channel; enable(x);add(x,request());tick(x);cid='remote-'+'5'*32;turn='turn-42'
    x.db.conn().execute('CREATE TABLE native_turns(command_id,thread_id,cwd,endpoint,state,turn_id)')
    x.db.conn().execute('INSERT INTO native_turns VALUES(?,?,?,?,?,?)',(cid,x.b.thread_id,'/demo','ws://127.0.0.1:25555','DELIVERED',turn))
    @contextmanager
    def conn():yield x.db.conn()
    binding=NS(backend='codex',project_id=x.b.project_id,agent_id=x.b.agent_id,thread_id=x.b.thread_id,native_endpoint='ws://127.0.0.1:25555')
    monkeypatch.setattr(x.remote,'local_runtime',lambda mid:NS(binding=binding,config=NS(enabled=True,project_path='/demo'),journal=NS(path=x.db.path)))
    seen=[]
    @contextmanager
    def session(self,*,read_only):
        assert read_only is True
        def call(method,params):
            seen.append((method,dict(params)))
            if method=='thread/read':
                return {'thread':{'id':x.b.thread_id,'cwd':'/demo'}}
            if method=='thread/turns/list':
                assert params['threadId']==x.b.thread_id and params['itemsView']=='notLoaded'
                return {'data':[{'id':turn,'status':'inProgress'}],'nextCursor':None}
            assert method=='thread/items/list' and params['threadId']==x.b.thread_id and params['turnId']==turn
            if params.get('cursor')=='older':
                return {'data':[{'turnId':turn,'item':{'type':'agentMessage','id':'prior','text':'Anuncio de prueba anterior','phase':'commentary'}}],'nextCursor':None}
            return {'data':[{'turnId':turn,'item':{'type':'agentMessage','id':'m'+str(i),'text':'Declaración visible','phase':'commentary'}} for i in range(5)],'nextCursor':'older'}
        yield call
    monkeypatch.setattr(NativeRPC,'session',session)
    msgs,t,s=sd.local_messages(x.m,x.b,{'id':cid},q())
    assert t==turn and s=='current:inProgress' and len(msgs)==5
    follow,_,_=sd.local_messages(x.m,x.b,{'id':cid},q('q2',parent_query_id='q1',question='¿Qué dijo antes?'))
    assert any(row[0]=='prior' for row in follow) and set(m for m,_ in seen)=={'thread/read','thread/turns/list','thread/items/list'}
    assert sd.local_messages(x.m,x.b,{'id':'remote-other'},q())[2]=='turn_unavailable'

def test_busy_model_and_semantic_cache_by_question(channel,monkeypatch):
    x=channel;x.remote.cfg.prepare_tickets=False;enable(x);add(x,request());tick(x)
    jid=x.db.reserve_next();x.remote.dispatch_queued(jid);sd.set_mode(x.m,x.b,'gemma')
    remote=x.remote.list_jobs('machine')[0]
    monkeypatch.setattr(sd,'local_messages',lambda *args:([('m1','Se anunció una comprobación','commentary')],'turn-1','current'))
    calls=[]
    def busy(_,question,refs,prior=None,project=None):calls.append(question);return None
    monkeypatch.setattr(sd,'interpret',busy)
    for i,question in enumerate(('¿Qué dijo el agente?','¿Qué dijo el agente?','¿Qué anunció antes?')):
        add(x,q('n'+str(i),dispatch_id=remote['id'],question=question));tick(x)
        result=exported(x,'n'+str(i))['observation']
        assert result['model']=='local_unavailable' and result['state']=='signal'
    assert calls==['¿Qué dijo el agente?','¿Qué anunció antes?'] and len(x.db.jobs())==1

def test_secret_suppression_and_control_ref_aliases(channel):
    from types import SimpleNamespace as N
    from dataclasses import replace
    x=channel;alias=replace(x.b,remote_url='https://github.com/ORG/R.git')
    x.cfg.bridges['notifier']=N(remote_url='git@github.com:org/r',branch=alias.results_branch)
    assert not sd.independent(x.m,alias)
    with pytest.raises(BridgeError):sd.set_mode(x.m,alias,'facts')
    for text in ('token=bad','/private/other','see https://host/path','execute `command`','A\nB','contact a@b.org'):
        assert sd.short(text)==''

def test_shadow_does_not_infer_live_benefit_or_promote():
    from scripts.status_diagnosis_shadow import compare
    row={'ordinal':1,'case':'c1','holdout':True,'modes':{k:{'rating':r,'elapsed_ms':1,'model_calls':int(k=='gemma')} for k,r in [('direct','abstained'),('facts','abstained'),('gemma','correct')]}}
    report=compare([row])
    assert report['actual_cases']==1 and report['short_of_10']==9 and report['additional_correct_in_holdout']==1 and report['modes']['facts']['p95_ms'] is None and report['promotion'].startswith('manual')
    with pytest.raises(ValueError):compare([row,row])

from test_orchestrator import env  # HTTP fixture uses a separate no-dispatch application config.
def test_actual_http_fiche_csrf_and_idempotent_followup(channel,env):
    from orchestrator.web import create_app
    from starlette.testclient import TestClient
    from test_workspace import InertDispatcher,HDR
    from test_remote_web import Forms
    x=channel;enable(x);add(x,request());tick(x)
    jid=exported(x)['job_id']
    app=create_app(env.cfg,x.db,InertDispatcher(),env.herdr,b's'*32,bridges=x.m,remotes=x.remote)
    client=TestClient(app,client=('127.0.0.1',5000))
    url='/machines/machine/jobs/'+jid
    page=client.get(url,headers=HDR)
    assert page.status_code==200 and 'Consultar sin interrumpir' in page.text
    get_form=lambda response,kind:next(f for f in Forms(response.text).forms if f['fields'].get('action')==kind)
    form=get_form(page,'mode');endpoint=form['action']
    assert client.post(endpoint,headers=HDR,data={'action':'query'}).status_code==403
    form=get_form(page,'query'); first=client.post(endpoint,headers=HDR,data=form['fields'])
    assert sd.mode(x.m,x.b)=='direct'
    assert first.status_code==200 and 'En cola' in first.text and 'Preguntar sobre este diagnóstico' in first.text
    second=get_form(first,'query')
    response=client.post(endpoint,headers=HDR,data={**second['fields'],'parent':form['fields']['query_id'],'question':'¿Hay una prueba?'})
    assert response.status_code==200 and 'se reexaminó la misma evidencia' in response.text and len(x.db.jobs())==1

def test_transition_live_timeout_report_and_grounded_model(channel,monkeypatch):
    from types import SimpleNamespace as N
    from orchestrator import ticket_preparation as prep
    x=channel;enable(x);add(x,request());tick(x);jid=x.db.reserve_next();x.remote.dispatch_queued(jid)
    remote=x.remote.list_jobs('machine')[0];sd.set_mode(x.m,x.b,'gemma')
    x.m.status_reviewer=N(allow_calls=True,store=N(profile=lambda _:{'id':prep.MODEL,'provider':'local_openai','mode':'completion','model':prep.MODEL,'api_base':prep.BASE+'/v1'},resolve_credential=lambda _:'fixture-local-secret-018'))
    seen=[]
    def inference(key,data,*,system,on_outcome=None):
        seen.append(data);return {'stance':'compatible','reference':'message:m7','quote':'prueba anunciada'}
    monkeypatch.setattr(prep,'local_completion',inference)
    monkeypatch.setattr(sd,'local_messages',lambda *_:([('m7','prueba anunciada','commentary')],'turn','current'))
    def query(rid,**kw):add(x,q(rid,dispatch_id=remote['id'],**kw));tick(x);return exported(x,rid)['observation']
    first=query('r1',question='¿Qué dijo?')
    assert first['model']=='local_advisory' and first['interpretation']['quote']=='prueba anunciada'
    def timeout(*_):raise TimeoutError()
    monkeypatch.setattr(sd,'local_messages',timeout)
    later=query('r2',parent_query_id='r1',question='¿Qué dijo antes?')
    assert later['source_status']=='reader_unavailable' and later['state']=='retained_signal' and later['changed']==[]
    assert seen[-1]['previous_context_not_evidence']['question']==first['question'] and 'fallo al agente' in later['answer']
    x.remote.refresh_job('machine',remote['id'],'owner')
    terminal=query('r3',parent_query_id='r2',question='¿Ya hay recibo final?')
    assert terminal['state']=='report' and terminal['model']=='not_needed' and len(seen)==2 and len(x.db.jobs())==1

def test_status_query_stop_and_lost_push_reconcile_exact_observation(channel, monkeypatch):
    from test_remote_git import GitPublisher, DeliveryError, git
    x=channel;enable(x);add(x,request());tick(x);sd.set_mode(x.m,x.b,'facts')
    before=exported(x)
    stop=x.work/'.git'/x.b.state_directory/'STOP'
    stop.write_text('paused')
    add(x,q());tick(x)
    assert 'q1' not in ledger(x)['requests']
    stop.unlink()
    original=sd.diagnose
    calls=[]
    def observe(*args,**kwargs):
        calls.append(1)
        return original(*args,**kwargs)
    monkeypatch.setattr(sd,'diagnose',observe)
    def forbidden(*args,**kwargs):pytest.fail('status query enqueued work')
    monkeypatch.setattr(x.remote,'enqueue',forbidden)
    class LostResponse(GitPublisher):
        lost=False
        def publish(self,commit):
            super().publish(commit)
            if not type(self).lost:
                type(self).lost=True
                raise DeliveryError('response lost')
    x.m.git_publisher_factory=LostResponse
    tick(x)
    saved=ledger(x)['requests']['q1']
    assert saved['publication'] and saved['admission']=='observed'
    tip=git(x.work,'ls-remote',str(x.bare),'refs/heads/results')
    x.m._release(x.b.project_id)
    tick(x)
    assert not ledger(x)['requests']['q1']['publication']
    assert git(x.work,'ls-remote',str(x.bare),'refs/heads/results')==tip
    assert calls==[1] and len(x.db.jobs())==1 and exported(x)==before


def test_model_can_only_cite_evidence_exported_in_observation(channel,monkeypatch):
    x=channel;enable(x);add(x,request());tick(x)
    x.remote.cfg.prepare_tickets=False
    jid=x.db.reserve_next();x.remote.dispatch_queued(jid);sd.set_mode(x.m,x.b,'gemma')
    monkeypatch.setattr(sd,'local_messages',lambda *_: ([(f'm{i}',f'Declaración concreta {i}','commentary') for i in range(3)],'turn','current'))
    def model(_,question,refs,prior,project=None):
        assert [r['id'] for r in refs if r['source']=='message' and r.get('excerpt')]==['message:m0','message:m1']
        return None
    monkeypatch.setattr(sd,'interpret',model)
    add(x,q(question='¿Qué dijo el agente?'));tick(x)
    obs=exported(x,'q1')['observation']
    assert obs['state']=='signal' and obs['model']=='local_unavailable'
    assert len(x.db.jobs())==1

def test_advisory_rejects_oversized_invented_or_withheld_citations(monkeypatch, caplog):
    from types import SimpleNamespace as NS
    from orchestrator import ticket_preparation as prep
    profile = {'id': prep.MODEL, 'provider': 'local_openai', 'mode': 'completion',
               'model': prep.MODEL, 'api_base': prep.BASE + '/v1'}
    store = NS(profile=lambda _: profile, resolve_credential=lambda _: 'local-fixture-value')
    m = NS(status_reviewer=NS(allow_calls=True, store=store), cfg=NS())
    phrase = 'El servicio respondió correctamente. '
    text = (phrase * 6)[:sd.EXCERPT_LIMIT-1].strip() + '.'
    assert len(text) == 180
    refs = [{'id': 'message:older', 'excerpt': text}, {'id': 'message:newer'}]
    caplog.set_level('INFO', logger=sd.__name__)
    for reference, quotation, expected in (
        ('message:older', text + 'x', 'quote_length_invalid'),
        ('message:newer', phrase.strip(), 'reference_not_citable'),
        ('message:fake', phrase.strip(), 'reference_not_citable'),
        ('message:older', 'Una cita inventada', 'quote_not_literal_or_unsafe'),
    ):
        def complete(key, data, *, system, on_outcome):
            assert data['evidence'] == [refs[0]]
            assert str(sd.EXCERPT_LIMIT) in system
            return {'stance': 'compatible', 'reference': reference, 'quote': quotation}
        monkeypatch.setattr(prep, 'local_completion', complete)
        assert sd.interpret(m, '¿Respondió el servicio?', refs) is None
        assert expected in caplog.messages[-1]
        assert quotation not in caplog.text
    for size in (4, 120, 121, 164, 180):
        # Use an exact, uncut substring with no trailing whitespace.
        start = next(i for i in range(len(text)-size+1) if text[i:i+size].strip() == text[i:i+size])
        quote = text[start:start+size]
        def accepted(key, data, **kwargs):
            return {'stance': 'compatible', 'reference': 'message:older', 'quote': quote}
        monkeypatch.setattr(prep, 'local_completion', accepted)
        assert sd.interpret(m, '¿Respondió el servicio?', refs)['quote'] == quote


def test_advisory_reports_busy_and_http_fallback_without_inference(monkeypatch, caplog):
    from types import SimpleNamespace as NS
    from urllib.error import HTTPError
    from orchestrator import ticket_preparation as prep
    profile = {'id': prep.MODEL, 'provider': 'local_openai', 'mode': 'completion',
               'model': prep.MODEL, 'api_base': prep.BASE + '/v1'}
    store = NS(profile=lambda _: profile, resolve_credential=lambda _: 'local-fixture-value')
    m = NS(status_reviewer=NS(allow_calls=True, store=store), cfg=NS())
    caplog.set_level('INFO', logger=sd.__name__)
    calls = []
    class Response:
        def __enter__(self):return self
        def __exit__(self, *_):pass
        def read(self, *_):return b'[{"is_processing":true}]'
    def busy(req, **kwargs):
        calls.append(req.full_url)
        return Response()
    monkeypatch.setattr(prep, 'build_opener', lambda *_: NS(open=busy))
    refs = [{'id': 'message:one', 'excerpt': 'El servicio respondió.'}]
    assert sd.interpret(m, '¿Respondió?', refs) is None
    assert calls == [prep.BASE + '/slots'] and caplog.messages[-1].endswith('slot_busy')
    def error(req, **kwargs):
        raise HTTPError(req.full_url, 500, 'texto-privado', None, None)
    monkeypatch.setattr(prep, 'build_opener', lambda *_: NS(open=error))
    assert sd.interpret(m, '¿Respondió?', refs) is None
    assert caplog.messages[-1].endswith('http_error') and 'texto-privado' not in caplog.text
