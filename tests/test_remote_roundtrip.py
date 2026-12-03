"""Signed real-local-TLS roundtrip; synthetic VM/agent only, no live accounts.

Production DNS pin + certificate validation + HTTP handler + SQLite journals +
local adapter + closure are exercised together. Only the Tailscale address's TCP
route and CA are injected, because this runner is not enrolled in a tailnet.
"""
import hashlib
import json
import socket
import ssl
import subprocess
import threading
from http.server import HTTPServer
from types import SimpleNamespace

import pytest

from orchestrator.config import Project, Agent
from orchestrator.db import DB
from orchestrator import remote_bridge as rb
from orchestrator.remote_machines import RemoteMachineManager, BridgeTransport
from test_remote_bridge import Herdr


@pytest.fixture
def roundtrip(tmp_path, monkeypatch):
    cert,key=tmp_path/'tls.crt',tmp_path/'tls.key'
    subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1',
                    '-keyout',str(key),'-out',str(cert),'-subj','/CN=vm.tailtest.ts.net',
                    '-addext','subjectAltName=DNS:vm.tailtest.ts.net'],check=True,capture_output=True)
    real_context=ssl.create_default_context
    real_connect=socket.create_connection
    central=tmp_path/'central'; central.mkdir()
    vm=tmp_path/'vm';vm.mkdir()
    cfg=SimpleNamespace(data_dir=central,public_origin='https://hub.tailtest.ts.net:9443')
    resolver=lambda *a,**k:[(socket.AF_INET,socket.SOCK_STREAM,6,'',('100.64.12.34',a[1]))]
    transport=BridgeTransport(resolver=resolver)
    manager=RemoteMachineManager(cfg,transport=transport,secret_provider=lambda _:b'synthetic-test-key-0123456789abcdef')
    project=Project('remoteproj','Remote project',vm,'herdr')
    agent=Agent('worker','Worker','codex',(),{},('remoteproj',))
    local_cfg=SimpleNamespace(projects={'remoteproj':project},agents={'worker':agent},inbound_sources={},herdr_socket='/synthetic-only')
    db=DB(vm/'app.sqlite'); herdr=Herdr()
    binding=rb.Binding('remoteproj','worker','thread1','herdr',('dispatch','status','results'),True,True,'existing','pane1','terminal1','workspace1')
    bcfg=rb.BridgeConfig('remotevm',manager.authority_id,tmp_path/'local.toml',vm,(binding,),enabled=True)
    svc=rb.BridgeService(bcfg,rb.Journal(vm/'journal.sqlite','remotevm',manager.authority_id),rb.LocalAdapter(local_cfg,db,herdr,None),b'synthetic-test-key-0123456789abcdef')
    server=HTTPServer(('127.0.0.1',0),rb.handler_for(svc))
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(cert,key)
    server.socket=context.wrap_socket(server.socket,server_side=True)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    pinned=[]
    def connect(address,*args,**kwargs):
        pinned.append(address)
        assert address==('100.64.12.34',server.server_port)
        return real_connect(('127.0.0.1',server.server_port),*args,**kwargs)
    def trust_test_ca(*args,**kwargs):
        result=real_context(cafile=str(cert))
        assert result.check_hostname and result.verify_mode==ssl.CERT_REQUIRED
        return result
    monkeypatch.setattr(socket,'create_connection',connect)
    monkeypatch.setattr(ssl,'create_default_context',trust_test_ca)
    m=manager.register({'id':'remotevm','label':'VM test','address':'vm.tailtest.ts.net','port':server.server_port,
                        'projects':['remoteproj'],'agents':{'remoteproj':['worker']}},'register-key-00000001','owner')
    yield SimpleNamespace(manager=manager,machine=m,service=svc,db=db,herdr=herdr,project=project,pinned=pinned)
    server.shutdown();server.server_close();thread.join(timeout=3)


def ready(r):
    m=r.manager.verify('remotevm',1,'owner','verify-key-00000001')
    assert m['status']=='probed',m
    return r.manager.action('remotevm','activate',m['revision'],'activate-key-000001','owner')


def payload(**extra):
    return {'project_id':'remoteproj','agent_id':'worker','thread_id':'thread1','title':'TLS E2E',
            'instructions':'Escribe sólo el resultado sintético solicitado','criteria':['Resultado correcto'],**extra}


def finish_local(r,job):
    local=r.db.job(job['result']['local_job_id'])
    r.project.result_dir.mkdir(parents=True,exist_ok=True)
    (r.project.result_dir/(local['id']+'.json')).write_text(json.dumps({'job_id':local['id'],'nonce':local['nonce'],
        'status':'completed','summary':'Trabajo sintético completado','criteria':[{'id':1,'met':True,'evidence':'Salida sintética comprobada'}]}))
    r.herdr.phase='done'


def test_full_real_local_tls_dispatch_result_accept_dependency_restart(roundtrip):
    r=roundtrip; ready(r)
    job=r.manager.dispatch('remotevm',payload(),'dispatch-key-000001','owner')
    assert job['status']=='sent',job
    assert len(r.herdr.prompts)==1
    # No result file: a finished turn or terminal text is not success.
    r.herdr.phase='done'
    pending=r.manager.refresh_job('remotevm',job['id'],'owner')
    assert pending['status']=='unknown' and not r.manager._closures().get(job['id'])['can_accept']
    finish_local(r,job)
    done=r.manager.refresh_job('remotevm',job['id'],'owner')
    assert done['status']=='succeeded',done
    saved=r.manager._closures().get(job['id'])
    assert saved['can_accept'] and not saved['dependency_satisfied']
    r.manager.accept_job('remotevm',job['id'],saved['revision'],'owner','Resultado y criterio comprobados')
    restarted=RemoteMachineManager(r.manager.cfg,transport=r.manager.transport,secret_provider=r.manager.secret_provider)
    assert restarted._closures().dependencies_ready([job['id']],'remoteproj')
    assert restarted.dispatch('remotevm',payload(),'dispatch-key-000001','owner')['id']==job['id']
    next_job=restarted.dispatch('remotevm',payload(dependencies=[job['id']]),'dispatch-key-000002','owner')
    assert next_job['status']=='sent' and len(r.herdr.prompts)==2
    assert len(r.pinned)>=5


def test_lost_signed_response_is_reconciled_not_resent(roundtrip):
    r=roundtrip;ready(r)
    original=r.service.handle_wire
    lost=[False]
    def lose_once(headers,body):
        raw,result_headers=original(headers,body)
        request=json.loads(body)
        if request['operation']=='dispatch' and not lost[0]:
            lost[0]=True
            raise ConnectionResetError('simulated lost response after durable send')
        return raw,result_headers
    r.service.handle_wire=lose_once
    job=r.manager.dispatch('remotevm',payload(),'dispatch-key-000001','owner')
    assert job['status']=='unknown' and len(r.herdr.prompts)==1
    # Retrieve existing native job identity from the durable VM journal, not rerun it.
    retained=r.service.journal.lookup(job['id'])
    job['result']=json.loads(retained['result_json'])
    finish_local(r,job)
    assert r.manager.refresh_job('remotevm',job['id'],'owner')['status']=='succeeded'
    assert r.manager.dispatch('remotevm',payload(),'dispatch-key-000001','owner')['id']==job['id']
    assert len(r.herdr.prompts)==1


def test_tls_hostname_mismatch_never_reaches_bridge(roundtrip):
    r=roundtrip
    with r.manager.store.connect() as c:
        m=r.manager.store.machine('remotevm',c);m['address']='wrong.tailtest.ts.net';r.manager.store.put(m,c)
    m=r.manager.verify('remotevm',1,'owner','verify-key-00000001')
    assert m['status']=='error'
    assert not r.herdr.prompts
    assert not r.service.journal.lookup('anything')
