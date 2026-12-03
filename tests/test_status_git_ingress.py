"""Two real temporary Git repositories/refs and SQLite; no network or operator host."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from orchestrator.bridge_manager import BridgeError
from orchestrator import status_diagnosis as sd, status_git_ingress as ingress
from test_remote_git import channel, remote_manager, enable, add, tick, request, exported, git

def query(n,**extra):
    return dict(kind='status_query',original_request_id='qa1',request_id='obs-'+str(n).zfill(32),**extra)

def source(x,q):
    return x.work/ingress.directory(x.b)/(q['request_id']+'.json')

def submit(x,q,*,other=None,raw=None):
    path=source(x,q);path.parent.mkdir(exist_ok=True,parents=True)
    path.write_bytes(raw if raw is not None else (json.dumps(q,ensure_ascii=False)+'\n').encode())
    if other:(x.work/other).write_text('not an observation')
    git(x.work,'add','--all');git(x.work,'commit','-m','observation');git(x.work,'push','origin','coordination')
    sha=git(x.work,'rev-parse','HEAD');blob=git(x.work,'rev-parse','HEAD:'+str(path.relative_to(x.work)))
    return sha,blob,path.read_bytes()

def setup(x,mode='facts'):
    enable(x);add(x,request());tick(x)
    x.cfg.individual_git_inputs={'channel_fingerprint':x.b.fingerprint(),'authorization_revision':x.b.authorization_revision}
    sd.set_mode(x.m,x.b,mode);tick(x)

def readback(x,q,ref,verified_parent=None):
    # The requesting side reads the actual return ref and index, not process memory.
    git(x.work,'fetch','origin','results')
    idx=(git(x.work,'show','FETCH_HEAD:results/index.json')+'\n').encode()
    row=json.loads(idx)['receipts'][ingress.PREFIX+q['request_id']]
    raw=(git(x.work,'show','FETCH_HEAD:'+row['path'])+'\n').encode()
    return ingress.verify_reply(x.b,q,idx,raw,input_commit=ref[0],input_parent=git(x.work,'rev-parse',ref[0]+'^'),input_blob=ref[1],input_bytes=ref[2],verified_parent=verified_parent),idx,raw

def test_two_readbacks_immutable_input_and_zero_additional_dispatch(channel,monkeypatch):
    x=channel;setup(x);original=exported(x);base=git(x.work,'rev-parse','HEAD:requests.json')
    monkeypatch.setattr(x.remote,'enqueue',lambda *_a,**_k:pytest.fail('observation enqueued a job'))
    root=query(1);a=submit(x,root);tick(x)
    first,_,_=readback(x,root,a)
    assert first['state']=='queued' and first['mode']=='facts' and first['identity']['job_id']==original['job_id']
    sub=query(2,parent_query_id=root['request_id'],question='¿Qué cambió?');b=submit(x,sub);tick(x)
    second,idx,raw=readback(x,sub,b,first)
    assert second['parent_query_id']==root['request_id']==second['root_query_id'] and second['changed']==[]
    assert git(x.work,'rev-parse','HEAD:requests.json')==base and len(x.db.jobs())==1 and exported(x)==original
    tip=git(x.work,'rev-parse','FETCH_HEAD');tick(x);assert readback(x,sub,b,first)[2]==raw and git(x.work,'rev-parse','FETCH_HEAD')==tip
    with pytest.raises(BridgeError):readback(x,sub,b)
    with pytest.raises(BridgeError):readback(x,sub,b,{**first,'identity':{}})
    with pytest.raises(BridgeError):ingress.verify_reply(x.b,sub,idx,raw,input_commit=b[0],input_parent=x.base,input_blob=b[1],input_bytes=b[2],verified_parent=first)
    with pytest.raises(BridgeError):ingress.verify_reply(x.b,sub,idx,raw+b' ',input_commit=b[0],input_parent=a[0],input_blob=b[1],input_bytes=b[2])
    with pytest.raises(BridgeError):ingress.verify_reply(x.b,sub,idx,raw,input_commit=a[0],input_parent=a[0],input_blob=b[1],input_bytes=b[2])

def test_disabled_no_data_no_replay_and_no_work_envelope(channel):
    x=channel;setup(x);policy=x.cfg.individual_git_inputs;x.cfg.individual_git_inputs=None;tick(x)
    denied=query(3);a=submit(x,denied);tick(x);x.cfg.individual_git_inputs=policy;tick(x)
    with pytest.raises(KeyError):readback(x,denied,a)
    bad=dict(query(4),kind='authorized_work',instructions='new work',work_scopes=['deployment']);b=submit(x,bad);tick(x)
    mixed=query(5);m=submit(x,mixed,other='unrelated');tick(x)
    spoof=dict(query(6),actor='Astra');c=submit(x,spoof);tick(x)
    for q,r in ((bad,b),(mixed,m),(spoof,c)):
        with pytest.raises(KeyError):readback(x,q,r)
    assert len(x.db.jobs())==1

def test_modes_direct_stop_and_parent_binding(channel):
    x=channel;setup(x,'direct');root=query(7);a=submit(x,root);tick(x)
    sd.set_mode(x.m,x.b,'facts');tick(x)
    with pytest.raises(KeyError):readback(x,root,a)
    sub=query(8,parent_query_id=root['request_id'],question='¿Estado?');b=submit(x,sub);tick(x)
    assert readback(x,sub,b)[0]['state']=='rejected'
    q=query(9);c=submit(x,q)
    stop=x.work/'.git'/x.b.state_directory/'STOP';stop.write_text('pause');tick(x)
    with pytest.raises(KeyError):readback(x,q,c)
    stop.unlink();tick(x);assert readback(x,q,c)[0]['state']=='queued'

def test_read_active_exact_turn_selective_gemma_and_terminal_fallback(channel,monkeypatch):
    x=channel;setup(x,'gemma')
    jid=x.db.reserve_next();x.remote.dispatch_queued(jid);remote=x.remote.list_jobs('machine')[0]
    # Transport test uses an explicitly marked fake provider, not a real native turn or Gemma call.
    reads=[];calls=[]
    def observe(_m,_cfg,_rem,req):
        reads.append(req['request_id']);return ([('live','Prueba anunciada','commentary')]+([('old','Segunda evidencia anterior','commentary')] if req.get('parent_query_id') else []),'turn-exact','current:inProgress')
    def model(_m,q,refs,prior=None,project=None):
        calls.append(q);return {'stance':'compatible','reference':'message:live','quote':'Prueba anunciada','authority':'model_interpretation_not_fact'}
    monkeypatch.setattr(sd,'local_messages',observe);monkeypatch.setattr(sd,'interpret',model)
    root=query(10,dispatch_id=remote['id'],question='¿Qué dijo el agente?');a=submit(x,root);tick(x)
    first=readback(x,root,a)[0];assert first['model']=='local_advisory' and first['native_turn_status']=='inProgress'
    child=query(11,parent_query_id=root['request_id'],dispatch_id=remote['id'],question='¿Qué dijo antes?');b=submit(x,child);tick(x)
    second=readback(x,child,b,first)[0];assert 'message:old' in second['changed'] and second['turn_id']=='turn-exact'
    x.remote.refresh_job('machine',remote['id'],'owner');final=query(12,parent_query_id=child['request_id'],dispatch_id=remote['id'],question='¿Hay un recibo final?')
    c=submit(x,final);tick(x);assert readback(x,final,c,second)[0]['state']=='report' and len(reads)==len(calls)==2
    assert len(x.db.jobs())==1

def test_tampered_parent_does_not_revive(channel):
    x=channel;setup(x);root=query(13);a=submit(x,root);tick(x)
    before=readback(x,root,a)[2]
    root['question']='¿Qué cambió antes?'
    altered=submit(x,root);tick(x)
    follow=query(14,parent_query_id=root['request_id'],question='¿Qué cambió?');b=submit(x,follow);tick(x)
    assert readback(x,follow,b)[0]['state']=='rejected'
    states=x.m._owners['demo'][2].data['passive_observations'];assert states[root['request_id']]['input_conflict']==altered[0]
    assert readback(x,query(13),a)[2]==before
def test_optional_read_fault_does_not_stall_ordinary_work_and_cursor_recovers(channel,monkeypatch):
    x=channel;setup(x)
    original_inspect=ingress.inspect_commit
    def fail(*args,**kwargs):raise OSError('fixture')
    monkeypatch.setattr(ingress,'inspect_commit',fail)
    ask=query(15);a=submit(x,ask)
    add(x,request('qa2'));tick(x)
    assert exported(x,'qa2')['queue_status']=='queued' and len(x.db.jobs())==2
    with pytest.raises(KeyError):readback(x,ask,a)
    assert x.m._owners['demo'][2].data['passive_problem']
    monkeypatch.setattr(ingress,'inspect_commit',original_inspect);tick(x)
    assert readback(x,ask,a)[0]['state']=='queued' and not x.m._owners['demo'][2].data.get('passive_problem')

def test_lost_reply_after_push_with_manager_restart(channel,monkeypatch):
    from orchestrator.control_delivery import GitPublisher
    from orchestrator.remote_git import Ledger
    x=channel;setup(x);q=query(16);a=submit(x,q)
    pub=GitPublisher.publish;did=[]
    def lose(self,commit):
        r=pub(self,commit)
        if not did:did.append(commit);raise TimeoutError('lost ack')
        return r
    monkeypatch.setattr(GitPublisher,'publish',lose);tick(x)
    body=readback(x,q,a)[2];stored=x.m._owners['demo'][2].data['passive_observations'][q['request_id']]
    assert did and stored['publication'] and not stored['published_sha256']
    owner,channel_obj,_=x.m._owners.pop('demo');owner.close()
    monkeypatch.setattr(GitPublisher,'publish',lambda *_:pytest.fail('already published'))
    tick(x);second,_,raw=readback(x,q,a)
    assert second['state']=='queued' and body==raw and len(x.db.jobs())==1
    assert x.m._owners['demo'][2].data['passive_observations'][q['request_id']]['publication'] is None

def test_policy_revision_change_does_not_replay_or_reclassify(channel):
    x=channel;setup(x);q=query(17);a=submit(x,q);tick(x);saved=readback(x,q,a)[2]
    x.cfg.individual_git_inputs['authorization_revision']+=1;tick(x)
    late=query(18);b=submit(x,late);tick(x)
    x.cfg.individual_git_inputs['authorization_revision']-=1;tick(x)
    with pytest.raises(KeyError):readback(x,late,b)
    assert readback(x,q,a)[2]==saved and len(x.db.jobs())==1
