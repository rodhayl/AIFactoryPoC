"""Actual signed bridge, native SQLite/files/helper, GUI and bare Git.
No network, provider, native session, installation or live project is accessed.
"""
from dataclasses import replace
import json
import subprocess
import sys

import httpx
from starlette.testclient import TestClient
from orchestrator import clarification_io as ci, remote_bridge as rb
from orchestrator.clarification_manager import retained
from orchestrator.remote_machines import BridgeTransport, RemoteMachineManager
from orchestrator.web import create_app
from test_remote_bridge import local, setup, SECRET
from test_remote_git import channel, remote_manager, enable, add, tick, exported, request
from test_orchestrator import env
from test_remote_web import fields
from test_workspace import HDR, InertDispatcher


def connect(m,local,tmp_path,mid='machine',thread='123abc-thread',lost=False):
    old,adapter,owner,project,db=local;owner.thread=thread
    binding=replace(old.cfg.bindings[0],thread_id=thread)
    cfg=replace(old.cfg,machine_id=mid,authority_id=m.authority_id,bindings=(binding,))
    journal=rb.Journal(tmp_path/'clarification-wire.sqlite',mid,m.authority_id)
    service=rb.BridgeService(cfg,journal,adapter,SECRET,clock=lambda:1000);calls=[];loss=[lost]
    def handler(req):
        operation=json.loads(req.content)['operation'];calls.append(operation)
        body,headers=service.handle_wire(req.headers,req.content)
        if operation=='answer_clarification' and loss[0]:
            loss[0]=False;raise httpx.ReadTimeout('Synthetic response loss after deposit',request=req)
        return httpx.Response(200,content=body,headers=headers)
    wire=httpx.Client(transport=httpx.MockTransport(handler))
    m.transport=BridgeTransport(client=wire,resolver=lambda *a,**k:[(0,0,0,'',('100.64.0.8',9444))],clock=lambda:1000)
    return service,wire,calls


def helper_read(path,qid):
    proc=subprocess.run([sys.executable,'-I','-B',ci.__file__,'--context',str(path),'read','--question-id',qid],
                        capture_output=True,text=True,timeout=5)
    assert proc.returncode==0 and not proc.stderr
    return json.loads(proc.stdout)


def test_gui_signed_wire_real_helper_read_ack_no_extra_prompt(env,local,tmp_path):
    m=RemoteMachineManager(env.cfg,secret_provider=lambda _:SECRET,clock=lambda:1000)
    svc,wire,calls=connect(m,local,tmp_path)
    machine=m.register({'id':'machine','label':'Fixture','address':'fixture.tailtest.ts.net','projects':['demo'],
                        'agents':{'demo':['worker']}},'register-clarify-wire','owner')
    machine=m.verify('machine',machine['revision'],'owner','verify-clarify-wire')
    m.action('machine','activate',machine['revision'],'activate-clarify-wire','owner')
    j=m.dispatch('machine',{'project_id':'demo','agent_id':'worker','thread_id':'123abc-thread',
        'title':'Existing work','instructions':'Keep this exact original task','criteria':['Evidence']},'dispatch-clarify-wire','owner')
    native=local[4].job(j['result']['local_job_id']);path=ci.context_path(local[3],native['id'])
    q=ci.submit(path,'source-revision','Which existing revision is the source?')
    j=m.refresh_job('machine',j['id'],'owner')
    client=TestClient(create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b'w'*32,remotes=m),client=('127.0.0.1',5000))
    page=client.get('/machines/machine/jobs',headers=HDR)
    assert q['question_sha256'] in page.text and native['nonce'] not in page.text
    form={**fields(page,'/answer-clarification'),'answer_text':'  Revisión B.\nDato factual.  ','confirm_factual':'yes'}
    url=f"/machines/machine/jobs/{j['id']}/answer-clarification"
    page=client.post(url,data=form,headers=HDR)
    assert page.status_code==200 and 'Respuesta disponible' in page.text
    assert helper_read(path,q['question_id'])['answer_text']==form['answer_text']
    page=client.post(f"/machines/machine/jobs/{j['id']}/refresh",data=fields(page,'/refresh'),headers=HDR)
    assert page.status_code==200 and 'El helper ha leído la respuesta' in page.text
    assert client.post(url,data=form,headers=HDR).status_code==200
    assert calls.count('dispatch')==calls.count('answer_clarification')==len(local[2].prompts)==1
    assert retained(m,j['id'])[0]['answer_state']=='READ'
    assert local[4].job(native['id'])['status']=='remote_delivered' and not m._closures().get(j['id'])['dependency_satisfied']
    wire.close()


def test_git_signed_wire_lost_ack_next_question_history_and_original_terminal(channel,local,tmp_path):
    x=channel;svc,wire,calls=connect(x.remote,local,tmp_path,lost=True)
    machine=x.remote.get_machine('machine');x.remote.verify('machine',machine['revision'],'owner','verify-git-clarify')
    enable(x);add(x,request());tick(x);jid=x.db.reserve_next();x.remote.dispatch_queued(jid)
    j=x.remote.queued_remote_job('machine',jid);native=local[4].job(j['result']['local_job_id'])
    path=ci.context_path(local[3],native['id']);q=ci.submit(path,'question-one','Which existing source?')
    x.remote.refresh_job('machine',j['id'],'owner');tick(x)
    reservations=list(x.db.reservations())
    def response(q,rid,text):
        return {'request_id':rid,'kind':'clarification_answer','original_request_id':'qa1','dispatch_id':j['id'],
                'question_id':q['question_id'],'expected_question_sha256':q['question_sha256'],
                'answer_text':text,'confirmation':'factual_within_authorized_scope'}
    add(x,response(q,'answer-one','Existing revision B.'));tick(x)
    assert exported(x,'answer-one')['clarification_answer']['answer_state']=='UNCERTAIN'
    assert helper_read(path,q['question_id'])['answer_text']=='Existing revision B.'
    q2=ci.submit(path,'question-two','Which existing report?')
    x.remote.refresh_job('machine',j['id'],'owner');tick(x)
    assert exported(x,'answer-one')['clarification_answer']['answer_state']=='READ'
    assert x.db.reservations()==reservations
    add(x,response(q2,'answer-two','Existing report C.'));tick(x)
    assert helper_read(path,q2['question_id'])['answer_text']=='Existing report C.'
    x.remote.refresh_job('machine',j['id'],'owner');tick(x)
    assert exported(x,'answer-two')['clarification_answer']['answer_state']=='READ'
    result={'job_id':native['id'],'nonce':native['nonce'],'status':'completed','summary':'Original finding',
            'criteria':[{'id':1,'met':True,'evidence':'Original finding preserved.'}]}
    (local[3].result_dir/(native['id']+'.json')).write_bytes(rb.canonical(result))
    x.remote.refresh_job('machine',j['id'],'owner');tick(x)
    for rid in ('qa1','answer-one','answer-two'):
        out=exported(x,rid)
        assert out['technical_status']=='succeeded' and out['execution']['turn_released']
        assert out['acceptance']=='NOT_REVIEWED' and native['nonce'] not in json.dumps(out)
        assert 'Existing report C.' not in json.dumps(out)
    assert len(x.db.jobs())==len(local[4].jobs())==len(local[2].prompts)==calls.count('dispatch')==1
    assert not x.db.reservations() and calls.count('answer_clarification')==2
    assert not x.remote._closures().get(j['id'])['dependency_satisfied']
    wire.close()
