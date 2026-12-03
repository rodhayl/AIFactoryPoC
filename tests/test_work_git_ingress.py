"""Git and SQLite are real; the private channel and worker are test fixtures."""
from dataclasses import replace
import hashlib
import json

import pytest

from orchestrator.bridge_manager import BridgeError
from orchestrator import work_git_ingress as wi
from test_remote_git import channel, remote_manager, git, tick, enable, exported, add, request, ledger


def work(n, **updates):
    return {'kind':'authorized_work','request_id':'work-'+f'{n:032x}','work_scopes':['research'],
            'title':f'Synthetic assignment {n}','instructions':f'Observe synthetic case {n}.','criteria':['Report observation'],**updates}


def setup(x, active=True):
    x.b=replace(x.b,allowed_work_scopes=('research',),authorization_revision=1)
    x.m.remote_channels['demo']=x.m.channels['demo']=x.cfg.remote_git_channels['demo']=x.b
    setting={'channel_fingerprint':x.b.fingerprint(),'authorization_revision':x.b.authorization_revision}
    x.cfg.individual_git_inputs=setting if active else None;enable(x)
    return setting


def submit(x,q,*,extra=False,path=None):
    rel=path or wi.directory(x.b)+'/'+q['request_id']+'.json'
    p=x.work/rel;p.parent.mkdir(exist_ok=True,parents=True);body=(json.dumps(q)+'\n').encode();p.write_bytes(body)
    if extra:(x.work/'mixed-file').write_text('changed')
    git(x.work,'add','-A');git(x.work,'commit','-m','synthetic operational candidate');git(x.work,'push','origin','coordination')
    sha=git(x.work,'rev-parse','HEAD');blob=git(x.work,'rev-parse','HEAD:'+rel)
    return sha,rel,blob,body


def test_one_new_file_real_queue_and_reread_terminal_receipt(channel):
    x=channel;a=setup(x);q=work(1)
    original_blob=git(x.work,'rev-parse','HEAD:requests.json')
    sha,path,blob,body=submit(x,q);tick(x)
    assert git(x.work,'rev-parse','HEAD:requests.json')==original_blob
    first=exported(x,q['request_id'])
    assert first['input_commit']==sha and first['request_sha256']==wi.digest(q)
    assert first['source']['path']==path and first['source']['blob']==blob and first['source']['transport']=='individual_work'
    assert first['input_body_sha256']==hashlib.sha256(body).hexdigest() and 'manifest_sha256' not in first
    assert first['source']['admission_basis']==wi.FILE_BASIS and 'actor_model' not in first['source'] and first['queue_status']=='queued'
    assert x.m.view()[0]['last_event']['id']==q['request_id']
    jid=x.db.reserve_next();assert jid==first['job_id']
    x.remote.dispatch_queued(jid);rem=x.remote.list_jobs('machine')[0];x.remote.refresh_job('machine',rem['id'],'owner');tick(x)
    final=exported(x,q['request_id']);assert final['job_id']==jid and final['dispatch_id']==rem['id'] and final['technical_status']=='succeeded'
    assert final['receipt_sha256'] and final['acceptance']=='NOT_REVIEWED' and len(x.db.jobs())==1
    add(x,request('ordinary'));tick(x);assert exported(x,'ordinary')['queue_status']=='queued' and len(x.db.jobs())==2


@pytest.mark.parametrize('bad',[{}, {'project':'*'}, {'authorization_revision':True,'channel_fingerprint':'0'*64},
    {'authorization_revision':1,'channel_fingerprint':'not-a-channel'}])
def test_invalid_profile(bad):
    from orchestrator.remote_git import individual_file_profile
    with pytest.raises(BridgeError):individual_file_profile(bad)

def test_disabled_no_replay_mixed_file_scope_and_manifest_namespace(channel):
    x=channel;a=setup(x,False);q=work(3);submit(x,q);tick(x)
    x.cfg.individual_git_inputs=a;tick(x);assert not x.db.jobs()
    submit(x,work(4),extra=True);submit(x,work(5,work_scopes=['deployment']));tick(x);assert not x.db.jobs()
    forbidden=work(6);add(x,forbidden);tick(x);assert not x.db.jobs() and ledger(x)['rejections']
    assert forbidden['request_id'] not in ledger(x)['requests']


def test_stop_revoke_and_file_replacement_block_the_same_pending_job(channel):
    x=channel;a=setup(x);q=work(7);submit(x,q);stop=x.work/'.git'/x.b.state_directory/'STOP'
    stop.write_text('pause');tick(x);assert not x.db.jobs();stop.unlink();tick(x)
    assert len(x.db.jobs())==1
    x.cfg.individual_git_inputs=None;assert x.db.reserve_next() is None
    x.cfg.individual_git_inputs=a;stop.write_text('pause');assert x.db.reserve_next() is None;stop.unlink()
    submit(x,{**q,'title':'cannot replace an earlier request'});tick(x)
    assert len(x.db.jobs())==1 and x.db.reserve_next() is None and ledger(x)['requests'][q['request_id']]['work_file']['conflict']


def test_job_commit_lost_and_profile_disabled_do_not_duplicate(channel,monkeypatch):
    x=channel;a=setup(x);q=work(8);submit(x,q)
    original=x.remote.enqueue
    class Crash(BaseException):pass
    def lose(*args,**kw):original(*args,**kw);raise Crash()
    monkeypatch.setattr(x.remote,'enqueue',lose)
    with pytest.raises(Crash):tick(x)
    assert len(x.db.jobs())==1 and ledger(x)['requests'][q['request_id']]['job_id'] is None
    owner,*_=x.m._owners.pop('demo');owner.close()
    monkeypatch.setattr(x.remote,'enqueue',lambda *_a,**_k:pytest.fail('second enqueue'))
    x.cfg.individual_git_inputs=None;tick(x)
    assert exported(x,q['request_id'])['job_id']==x.db.jobs()[0]['id'] and x.db.reserve_next() is None


def test_cross_id_exact_replay(channel):
    x=channel;a=setup(x);q=work(9);submit(x,q);tick(x)
    submit(x,{**q,'request_id':work(10)['request_id']})
    tick(x);assert len(x.db.jobs())==1

def test_receiving_side_verifies_index_blob_and_identity(channel):
    x=channel;a=setup(x);q=work(13);sha,path,blob,body=submit(x,q);tick(x)
    git(x.work,'fetch','origin','results');idx=(git(x.work,'show','FETCH_HEAD:results/index.json')+'\n').encode()
    row=json.loads(idx)['receipts'][q['request_id']]
    raw=(git(x.work,'show','FETCH_HEAD:'+row['path'])+'\n').encode()
    args=dict(path=path,commit=sha,parent_commit=git(x.work,'rev-parse',sha+'^'),blob=blob,input_bytes=body,index_bytes=idx,receipt_bytes=raw)
    assert wi.verify_return(x.b,**args)['job_id']==x.db.jobs()[0]['id']
    for k,v in (('blob','0'*40),('commit','1'*40),('parent_commit','2'*40),('path','requests.json'),('input_bytes',body+b'\n'),('receipt_bytes',raw+b' ')):
        with pytest.raises(BridgeError):wi.verify_return(x.b,**{**args,k:v})


def test_legacy_duplicate_and_revocation_immediately_before_dispatch(channel):
    x=channel;a=setup(x);previous=work(14,request_id='older-conventional-id')
    add(x,previous);tick(x);submit(x,{**previous,'request_id':work(14)['request_id']});tick(x)
    assert len(x.db.jobs())==1
    old=x.db.reserve_next();x.remote.dispatch_queued(old)
    rem=x.remote.list_jobs('machine')[0];x.remote.refresh_job('machine',rem['id'],'owner');tick(x)
    q=work(15);submit(x,q);tick(x);new=x.db.reserve_next();assert new
    oldcalls=len([c for c in x.remote.transport.calls if c['operation']=='dispatch'])
    x.cfg.individual_git_inputs=None
    try:x.remote.dispatch_queued(new)
    except Exception:pass
    assert len([c for c in x.remote.transport.calls if c['operation']=='dispatch'])==oldcalls


def test_previously_rejected_manifest_not_evaded_with_new_file(channel):
    x=channel;a=setup(x);add(x,work(17));tick(x)
    q=work(18);submit(x,q);tick(x)
    assert not x.db.jobs() and q['request_id'] not in ledger(x)['requests']


def test_profile_removed_and_reanchored_does_not_rearm_old_queue_item(channel):
    x=channel;a=setup(x);q=work(19);submit(x,q);tick(x)
    assert len(x.db.jobs())==1
    x.cfg.individual_git_inputs=None;tick(x);x.cfg.individual_git_inputs=a;tick(x)
    assert x.db.reserve_next() is None and len(x.db.jobs())==1


def test_wrong_channel_and_self_asserted_fields_never_admit(channel):
    x=channel;profile=setup(x);x.cfg.individual_git_inputs={**profile,'channel_fingerprint':'0'*64}
    q=work(20);submit(x,q);tick(x);assert not x.db.jobs()
    x.cfg.individual_git_inputs=profile;tick(x);assert not x.db.jobs()
    for n,extra in ((21,{'actor':'Astra'}),(22,{'destination':'another-machine'})):
        submit(x,work(n,**extra));tick(x)
    assert not x.db.jobs()

def test_single_real_order_and_explicit_followup_do_not_add_jobs(channel):
    from test_status_git_ingress import query,submit as observe,readback
    from orchestrator.status_diagnosis import set_mode
    x=channel;setup(x);set_mode(x.m,x.b,'facts');tick(x)
    q=work(25);submit(x,q);tick(x);job=exported(x,q['request_id'])['job_id']
    first={**query(26),'original_request_id':q['request_id']}
    a=observe(x,first);tick(x);r=readback(x,first,a)[0];assert r['identity']['job_id']==job
    sub={**query(27,parent_query_id=first['request_id'],question='¿Qué ha cambiado?'),'original_request_id':q['request_id']}
    b=observe(x,sub);tick(x);assert readback(x,sub,b,r)[0]['root_query_id']==first['request_id']
    assert len(x.db.jobs())==1 and git(x.work,'rev-parse','HEAD:requests.json')==git(x.work,'rev-parse',x.base+':requests.json')

def test_preexisting_individual_record_not_reclassified_or_dispatched(channel):
    x=channel;setup(x);q=work(30);sha,path,blob,data=submit(x,q);tick(x)
    owner,chan,ld=x.m._owners['demo']
    key=q['request_id'];entry=ld.data['requests'][key];proof=entry['work_file']
    # A genuine prior-release ledger record has no new policy marker.
    proof.pop('basis');proof['decision_id']='a'*64;ld.save()
    assert x.db.reserve_next() is None
    tick(x);history=exported(x,key)
    assert 'admission_basis' not in history['source'] and history['source']['decision_sha256']=='a'*64
    idx=(git(x.work,'show','FETCH_HEAD:results/index.json')+'\n').encode();row=json.loads(idx)['receipts'][key]
    raw=(git(x.work,'show','FETCH_HEAD:'+row['path'])+'\n').encode()
    kw=dict(path=path,commit=sha,parent_commit=git(x.work,'rev-parse',sha+'^'),blob=blob,input_bytes=data,index_bytes=idx,receipt_bytes=raw)
    with pytest.raises(BridgeError):wi.verify_return(x.b,**kw)
    assert wi.verify_return(x.b,**kw,historical=True)==history
    before=git(x.work,'rev-parse','FETCH_HEAD');tick(x);assert exported(x,key)==history and before==git(x.work,'rev-parse','FETCH_HEAD')
