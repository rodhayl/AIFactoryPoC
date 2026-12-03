"""Real GUI -> signed transport -> strict native owner -> corrected receipt.

All HTTP is MockTransport, owner and result bytes are synthetic fixtures.
No socket, real VM, model, installation or user's computer is accessed.
"""
from dataclasses import replace
import hashlib
import json
import httpx
from starlette.testclient import TestClient

from orchestrator import remote_bridge as rb
from orchestrator.remote_machines import BridgeTransport, RemoteMachineManager
from orchestrator.web import create_app
from test_remote_bridge import local, setup, SECRET
from test_orchestrator import env
from test_remote_web import Forms, fields
from test_workspace import HDR, InertDispatcher


def test_gui_recovery_signed_wire_same_owner_then_valid_return(env,local,tmp_path):
    old,adapter,owner,project,native_db=local
    m=RemoteMachineManager(env.cfg,secret_provider=lambda _:SECRET,clock=lambda:1000)
    cfg=replace(old.cfg,authority_id=m.authority_id)
    journal=rb.Journal(tmp_path/'recovery-wire.sqlite','vm1',m.authority_id)
    service=rb.BridgeService(cfg,journal,adapter,SECRET,clock=lambda:1000)
    calls=[]
    def handler(req):
        calls.append(json.loads(req.content)['operation'])
        body,headers=service.handle_wire(req.headers,req.content)
        return httpx.Response(200,content=body,headers=headers)
    wire=httpx.Client(transport=httpx.MockTransport(handler))
    m.transport=BridgeTransport(client=wire,resolver=lambda *a,**kw:[(0,0,0,'',('100.64.0.8',9444))],clock=lambda:1000)
    machine=m.register({'id':'vm1','label':'Synthetic owner','address':'owner.tailtest.ts.net',
        'projects':['demo'],'agents':{'demo':['worker']}},'register-recovery-wire','owner')
    machine=m.verify('vm1',machine['revision'],'owner','verify-recovery-wire')
    m.action('vm1','activate',machine['revision'],'activate-recovery-wire','owner')
    job=m.dispatch('vm1',{'project_id':'demo','agent_id':'worker','thread_id':'thread1',
        'title':'Original synthetic task','instructions':'Original task must not be resent','criteria':['Preserved finding']},
        'dispatch-recovery-wire','owner')
    native=native_db.job(job['result']['local_job_id'])
    data={'job_id':native['id'],'nonce':native['nonce'],'status':'completed','summary':'Same original outcome',
          'criteria':[{'id':1,'met':True,'evidence':'z'*18756}]}
    path=project.result_dir/(native['id']+'.json');path.write_bytes(rb.canonical(data))
    raw=path.read_bytes();sha=hashlib.sha256(raw).hexdigest()
    job=m.refresh_job('vm1',job['id'],'owner')
    assert job['status']=='unknown' and job['result']['result_correction']['source_sha256']==sha
    client=TestClient(create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b'w'*32,remotes=m),client=('127.0.0.1',5000))
    page=client.get('/machines/vm1/jobs',headers=HDR)
    assert 'Pedir corrección del recibo' in page.text and sha in page.text and native['nonce'] not in page.text
    form={**fields(page,'/correct-result'),'confirm_correction':'yes'}
    url=f"/machines/vm1/jobs/{job['id']}/correct-result"
    page=client.post(url,data=form,headers=HDR)
    assert page.status_code==200 and 'Petición entregada al agente' in page.text
    assert len(owner.prompts)==2 and 'Original task must not be resent' not in owner.prompts[-1]
    assert path.read_bytes()==raw and native_db.job(native['id'])['status']=='remote_delivered'
    assert service.journal.lookup(job['id'])['state']=='DELIVERED'
    page=client.post(url,data=form,headers=HDR)
    assert page.status_code==200 and len(owner.prompts)==2 and calls.count('request_result_correction')==1
    assert not any(f['action'].endswith('/correct-result') for f in Forms(page.text).forms)
    data['criteria'][0]['evidence']='Same original finding; full evidence preserved in the archived original.'
    path.write_bytes(rb.canonical(data))  # synthetic owner correction, not central rewriting
    page=client.post(f"/machines/vm1/jobs/{job['id']}/refresh",data=fields(page,'/refresh'),headers=HDR)
    assert page.status_code==200 and 'Éxito técnico' in page.text and 'Pendiente de aceptación' in page.text
    assert m._closures().get(job['id'])['acceptance']=='NOT_REVIEWED'
    assert not m._closures().get(job['id'])['dependency_satisfied']
    assert len(native_db.rows('SELECT * FROM jobs'))==1 and len(owner.prompts)==2
    assert calls.count('dispatch')==1 and calls.count('request_result_correction')==1
    assert native['nonce'] not in page.text
    wire.close()
