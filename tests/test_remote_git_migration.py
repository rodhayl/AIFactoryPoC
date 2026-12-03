from dataclasses import asdict,replace
from pathlib import Path
from types import SimpleNamespace
import json,subprocess,fcntl

import pytest
from test_remote_git import channel,remote_manager,git,enable,add,request,tick,action,ledger
from orchestrator.bridge_manager import BridgeManager,GitChannel,BridgeError,Ownership,digest
from orchestrator.remote_git import Ledger,receipt
from orchestrator.remote_git_migration import migrate_channel


def prepared(x,tmp_path,*,finish=True):
    enable(x);add(x,request());tick(x)
    if finish:
        jid=x.db.reserve_next();x.remote.dispatch_queued(jid)
        remote=x.remote.list_jobs('machine')[0];x.remote.refresh_job('machine',remote['id'],'owner');tick(x)
    action(x,'disable');tick(x);x.m.close()
    target=tmp_path/'coordinator.git';subprocess.run(['git','init','--bare',str(target)],check=True,capture_output=True)
    git(x.work,'remote','add','external',str(target))
    git(x.work,'push','external',ledger(x)['cursor']+':refs/heads/ingress')
    results=git(x.work,'ls-remote',str(x.bare),'refs/heads/results').split()[0]
    git(x.work,'fetch','origin','results');git(x.work,'push','external',results+':refs/heads/return')
    new=replace(x.b,remote='external',remote_url=str(target),branch='ingress',results_branch='return')
    x.cfg.data_dir=tmp_path;(tmp_path/'orchestrator.lock').touch()
    row=x.db.one('SELECT * FROM managed_bridges WHERE project_id=?',('demo',))
    x.before=ledger(x);x.new=new;x.args=dict(revision=row['revision'],old_ledger_sha256=digest(x.before),approval='explicit existing private target and audience',by='fixture-operator')
    return x


def apply(x):return migrate_channel(x.db,x.cfg,x.b,asdict(x.new),**x.args)


def test_epoch_preserves_original_history_and_has_one_new_consumer(channel,tmp_path):
    x=prepared(channel,tmp_path);job=dict(x.db.jobs()[0]);record=apply(x)
    assert dict(x.db.job(job['id']))==job and ledger(x)==x.before
    target=Ledger(GitChannel(x.new.project,x.new),x.new)
    item=target.data['requests']['qa1'];old=x.before['requests']['qa1']
    assert {k:v for k,v in item.items() if k!='source_configuration'}==old
    assert item['source_configuration']==json.loads(json.dumps(asdict(x.b)))
    assert record['sha256']==digest({k:v for k,v in record.items() if k!='sha256'})
    assert apply(x)==record
    x.m=BridgeManager(x.db,x.cfg,clock=lambda:x.clock[0],remotes=x.remote)
    assert x.m.remote_channels['demo']==x.new
    assert x.m.remote_execution_test(x.db.job(job['id']),json.loads(job['target_json']))=='git_application_test'
    action(x,'enable');tick(x)
    assert len(x.db.jobs())==1 and len([c for c in x.remote.transport.calls if c['operation']=='dispatch'])==1
    out=receipt(x.m,x.new,'qa1',Ledger(GitChannel(x.new.project,x.new),x.new).data['requests']['qa1'])
    assert out['source']['repository']==x.b.remote_url and out['source']['channel_fingerprint']==x.b.fingerprint()
    assert out['execution']['turn_released'] and out['acceptance']=='NOT_REVIEWED'
    # A new authorized fixture request uses only the new epoch, once.
    git(x.work,'switch','-c','new-input',x.before['cursor'])
    (x.work/'requests.json').write_text(json.dumps({'schema':'aiorchestrator-git-requests/1','requests':[request(),request('qa2')]}))
    git(x.work,'add','requests.json');git(x.work,'commit','-m','new epoch request');git(x.work,'push','external','HEAD:refs/heads/ingress')
    tick(x);tick(x);assert len(x.db.jobs())==2
    latest=next(j for j in x.db.jobs() if j['id']!=job['id'])
    assert json.loads(latest['target_json'])['source_channel']['fingerprint']==x.new.fingerprint()
    # The exact old operator STOP remains effective after the new consumer starts.
    (x.work/'.git'/x.b.state_directory/'STOP').touch()
    assert Ledger(GitChannel(x.new.project,x.new),x.new).stopped()


@pytest.mark.parametrize('field,value',[('thread_id','other-thread'),('path','/tmp/other'),('scope','other'),('authorization_revision',2),('allowed_work_scopes',('research',)),('baseline_commit','1'*40),('stop_path','/tmp/other-stop')])
def test_epoch_rejects_identity_authority_or_baseline_changes(channel,tmp_path,field,value):
    x=prepared(channel,tmp_path);x.new=replace(x.new,**{field:value})
    with pytest.raises(BridgeError):apply(x)
    assert ledger(x)==x.before


@pytest.mark.parametrize('change',['active-job','enabled','source-advanced','digest','controller-lock','owner-lock','stop','reservation','policy'])
def test_epoch_guards_and_retains_original(channel,tmp_path,change):
    x=prepared(channel,tmp_path,finish=change!='active-job');lock=None;owner=None
    if change=='enabled':
        # Fixture only: exercise the API precondition through normal manager action.
        x.m=BridgeManager(x.db,x.cfg,clock=lambda:x.clock[0],remotes=x.remote);action(x,'enable');x.m.close()
    elif change=='source-advanced':
        git(x.work,'commit','--allow-empty','-m','later');git(x.work,'push','origin','coordination')
    elif change=='digest':x.args['old_ledger_sha256']='0'*64
    elif change=='controller-lock':
        lock=(tmp_path/'orchestrator.lock').open('r+');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    elif change=='owner-lock':owner=Ownership(x.work/'.git',x.b)
    elif change=='stop':(x.work/'.git'/x.b.state_directory/'STOP').touch()
    elif change=='policy':x.cfg.remote_git_channels={'demo':replace(x.b,allowed_work_scopes=('research',),authorization_revision=1)}
    elif change=='reservation':
        with x.db.tx() as c:c.execute('INSERT INTO reservations(resource,job_id,at) VALUES (?,?,?)',('fixture-retained',x.db.jobs()[0]['id'],1000))
    try:
        with pytest.raises((BridgeError,ValueError)):apply(x)
        assert ledger(x)==x.before
        assert x.db.one("SELECT fingerprint FROM managed_bridges WHERE project_id='demo'")[0]==x.b.fingerprint()
    finally:
        if lock:lock.close()
        if owner:owner.close()


def test_altered_staged_copy_fails_closed_without_pin_change(channel,tmp_path,monkeypatch):
    x=prepared(channel,tmp_path)
    # Interrupt before the maintained CAS, then corrupt only the synthetic stage.
    original=x.db.tx
    def interrupted():raise RuntimeError('fixture interruption')
    monkeypatch.setattr(x.db,'tx',interrupted)
    with pytest.raises(RuntimeError):apply(x)
    monkeypatch.setattr(x.db,'tx',original)
    p=x.work/'.git'/x.new.state_directory/'state.json';data=json.loads(p.read_text());data['data']['requests']['qa1']['job_id']='another';data['sha256']=digest(data['data']);p.write_text(json.dumps(data))
    with pytest.raises(BridgeError):apply(x)
    assert ledger(x)==x.before


def test_same_verified_stage_reconciles_after_interruption(channel,tmp_path,monkeypatch):
    x=prepared(channel,tmp_path);original=x.db.tx
    def interrupted():raise RuntimeError('fixture interruption')
    monkeypatch.setattr(x.db,'tx',interrupted)
    with pytest.raises(RuntimeError):apply(x)
    monkeypatch.setattr(x.db,'tx',original)
    result=apply(x);assert result==apply(x) and ledger(x)==x.before


def test_empty_own_stage_after_interruption_is_repaired(channel,tmp_path,monkeypatch):
    x=prepared(channel,tmp_path);original=x.db.tx
    def interrupted():raise RuntimeError('fixture interruption')
    monkeypatch.setattr(x.db,'tx',interrupted)
    with pytest.raises(RuntimeError):apply(x)
    monkeypatch.setattr(x.db,'tx',original)
    p=x.work/'.git'/x.new.state_directory/'state.json';p.unlink()
    assert apply(x)==apply(x) and ledger(x)==x.before


def test_origin_tampering_is_rejected(channel,tmp_path):
    x=prepared(channel,tmp_path);apply(x);p=x.work/'.git'/x.new.state_directory/'state.json';d=json.loads(p.read_text())
    d['data']['requests']['qa1']['source_configuration']['thread_id']='other-thread';d['sha256']=digest(d['data']);p.write_text(json.dumps(d))
    with pytest.raises(BridgeError):Ledger(GitChannel(x.new.project,x.new),x.new)


def test_second_epoch_retains_original_provenance(channel,tmp_path):
    x=prepared(channel,tmp_path);apply(x);first=x.new;state=Ledger(GitChannel(first.project,first),first).data
    git(x.work,'push','external',state['cursor']+':refs/heads/ingress2')
    tip=git(x.work,'ls-remote',first.remote_url,'refs/heads/return').split()[0];git(x.work,'push','external',tip+':refs/heads/return2')
    second=replace(first,branch='ingress2',results_branch='return2');row=x.db.one("SELECT revision FROM managed_bridges WHERE project_id='demo'")
    result=migrate_channel(x.db,x.cfg,first,asdict(second),revision=row['revision'],old_ledger_sha256=digest(state),approval=x.args['approval'],by=x.args['by'])
    final=Ledger(GitChannel(second.project,second),second).data
    assert len(final['source_epochs'])==2
    assert final['requests']['qa1']['source_configuration']['remote_url']==x.b.remote_url
    assert result['old_configuration']['branch']=='ingress'
