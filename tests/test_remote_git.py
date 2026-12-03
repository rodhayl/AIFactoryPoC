"""Real isolated Git/SQLite round trip; remote transport inert, no models/VMs."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from orchestrator.bridge_manager import BridgeManager, BridgeError, GitChannel
from orchestrator.control_delivery import GitPublisher, DeliveryError
from orchestrator.db import DB
from orchestrator.remote_git import (RemoteGit, parse_config, requests, request_key, payload,
                                     REQUEST_SCHEMA, INDEX_SCHEMA, Ledger)
from test_remote_machines import manager as remote_manager, ready


def git(path,*args):
    return subprocess.run(['git','-C',str(path),*args],capture_output=True,check=True).stdout.decode().strip()


def request(rid='qa1',**changes):
    return dict(request_id=rid,kind='application_test',title='Read application',
                instructions='Observe the existing application without changes.',criteria=['Actual observation reported'],**changes)


@pytest.fixture
def channel(tmp_path,remote_manager):
    work=tmp_path/'work';work.mkdir();bare=tmp_path/'remote.git'
    subprocess.run(['git','init','--bare',str(bare)],check=True,capture_output=True)
    git(work,'init','-b','coordination');git(work,'config','user.name','Fixture');git(work,'config','user.email','fixture@example.invalid')
    (work/'requests.json').write_text(json.dumps({'schema':REQUEST_SCHEMA,'requests':[]}))
    git(work,'add','.');git(work,'commit','-m','baseline');git(work,'remote','add','origin',str(bare));git(work,'push','origin','coordination')
    base=git(work,'rev-parse','HEAD');git(work,'push','origin',base+':refs/heads/results')
    b=RemoteGit('demo',str(work),'origin',str(bare),'coordination','requests.json','results','results',
                'machine','worker','123abc-thread',base,'application_tests')
    cfg=SimpleNamespace(projects={},bridges={},remote_git_channels={'demo':b})
    db=DB(tmp_path/'queue.sqlite');remote_manager.bind_queue(db);ready(remote_manager)
    clock=[1000];m=BridgeManager(db,cfg,clock=lambda:clock[0],remotes=remote_manager)
    x=SimpleNamespace(work=work,bare=bare,base=base,b=b,cfg=cfg,db=db,m=m,remote=remote_manager,clock=clock,items=[])
    yield x
    x.m.close()


def action(x,op):
    row=x.m.view()[0]
    x.m.action('demo',op,row['revision'],row['fingerprint'])


def tick(x):
    x.clock[0]+=60;x.m.tick('demo')


def add(x,*items):
    x.items.extend(items)
    return commit_manifest(x)


def commit_manifest(x):
    (x.work/'requests.json').write_text(json.dumps({'schema':REQUEST_SCHEMA,'requests':x.items}))
    git(x.work,'add','requests.json');git(x.work,'commit','--allow-empty','-m','request');git(x.work,'push','origin','coordination')
    return git(x.work,'rev-parse','HEAD')


def exported(x,rid='qa1'):
    git(x.work,'fetch','origin','results')
    index=json.loads(git(x.work,'show','FETCH_HEAD:results/index.json'))
    return json.loads(git(x.work,'show','FETCH_HEAD:'+index['receipts'][rid]['path']))


def ledger(x):return json.loads((x.work/'.git'/x.b.state_directory/'state.json').read_text())['data']


def enable(x):action(x,'enable');tick(x)


def test_disabled_has_no_network_no_jobs(channel,monkeypatch):
    x=channel
    def no(*a,**k):raise AssertionError('network')
    monkeypatch.setattr(GitChannel,'snapshot',no)
    tick(x)
    assert not x.db.jobs() and x.m.view()[0]['status']=='DISABLED'


def test_git_queue_remote_result_git_roundtrip_no_autoaccept(channel):
    x=channel;enable(x);source=add(x,request());tick(x)
    assert len(x.db.jobs())==1
    first=exported(x);assert first['input_commit']==source and first['queue_status']=='queued'
    assert first['acceptance']=='NOT_REVIEWED' and first['receipt'] is None
    jid=x.db.reserve_next();assert jid==first['job_id']
    x.remote.dispatch_queued(jid)
    remote=x.remote.list_jobs('machine')[0]
    x.remote.refresh_job('machine',remote['id'],'owner')
    tick(x);result=exported(x)
    assert result['queue_status']=='succeeded' and result['technical_status']=='succeeded'
    assert result['execution']['turn_released'] and result['execution']['state']=='finished'
    assert not x.db.reservations()
    assert result['acceptance']=='NOT_REVIEWED' and result['integrity'] and result['receipt_sha256']
    assert result['request_sha256']==first['request_sha256']
    closure=x.remote._closures().get(remote['id'])
    x.remote.accept_job('machine',remote['id'],closure['revision'],'owner','Reviewed actual evidence')
    tick(x);assert exported(x)['acceptance']=='ACCEPTED'
    before=git(x.work,'ls-remote',str(x.bare),'refs/heads/results')
    tick(x);assert git(x.work,'ls-remote',str(x.bare),'refs/heads/results')==before
    assert len([v for v in x.remote.transport.calls if v['operation']=='dispatch'])==1
    assert len(x.db.jobs())==1


def test_all_intermediate_commits_admitted_and_same_bytes_new_commit_no_duplicate(channel):
    x=channel;enable(x)
    one=add(x,request('qa1'));two=add(x,request('qa2'));tick(x)
    assert len(x.db.jobs())==2 and exported(x,'qa1')['input_commit']==one and exported(x,'qa2')['input_commit']==two
    commit_manifest(x);tick(x);assert len(x.db.jobs())==2


def test_conflicting_id_rejected_without_altering_original(channel):
    x=channel;enable(x);add(x,request());tick(x)
    before=x.db.jobs()[0]['instructions'];x.items[0]['instructions']='Different work';commit_manifest(x);tick(x)
    assert len(x.db.jobs())==1 and x.db.jobs()[0]['instructions']==before
    assert 'otro contenido' in x.m.view()[0]['last_error']


def test_crash_after_enqueue_reconciles_even_when_machine_paused(channel,monkeypatch):
    x=channel;enable(x);add(x,request())
    original=x.remote.enqueue
    class Crash(BaseException):pass
    def crash(*a,**kw):original(*a,**kw);raise Crash()
    monkeypatch.setattr(x.remote,'enqueue',crash)
    with pytest.raises(Crash):tick(x)
    assert len(x.db.jobs())==1 and ledger(x)['requests']['qa1']['job_id'] is None
    m=x.remote.get_machine('machine');x.remote.action('machine','pause',m['revision'],'pause-machine-001','owner')
    monkeypatch.setattr(x.remote,'enqueue',original)
    tick(x);assert len(x.db.jobs())==1 and exported(x)['job_id']==x.db.jobs()[0]['id']


@pytest.mark.parametrize('stop',['pause','stop','removed'])
def test_pause_stop_removed_blocks_queued_dispatch_but_preserves_returns(channel,stop):
    x=channel;enable(x);add(x,request());tick(x);jid=x.db.jobs()[0]['id']
    if stop=='pause':action(x,'disable')
    elif stop=='stop':(x.work/'.git'/x.b.state_directory/'STOP').write_text('pause')
    else:x.remote.git_channel_guard=None
    assert x.db.reserve_next() is None
    assert x.db.job(jid)['status']=='queued'
    tick(x);assert exported(x)['job_id']==jid
    assert not [v for v in x.remote.transport.calls if v['operation']=='dispatch']


def test_stop_does_not_block_return_of_already_dispatched_work(channel):
    x=channel;enable(x);add(x,request());tick(x)
    jid=x.db.reserve_next();x.remote.dispatch_queued(jid)
    (x.work/'.git'/x.b.state_directory/'STOP').write_text('pause')
    remote=x.remote.list_jobs('machine')[0];x.remote.refresh_job('machine',remote['id'],'owner')
    tick(x);assert exported(x)['technical_status']=='succeeded'


def test_lost_push_response_is_reconciled_not_reexecuted(channel):
    x=channel;enable(x);add(x,request())
    class LostResponse(GitPublisher):
        lost=False
        def publish(self,commit):
            super().publish(commit)
            if not type(self).lost:
                type(self).lost=True;raise DeliveryError('response lost')
    x.m.git_publisher_factory=LostResponse;tick(x)
    assert ledger(x)['requests']['qa1']['publication']
    pushed=git(x.work,'ls-remote',str(x.bare),'refs/heads/results')
    tick(x)
    assert not ledger(x)['requests']['qa1']['publication'] and len(x.db.jobs())==1
    assert git(x.work,'ls-remote',str(x.bare),'refs/heads/results')==pushed


def test_failed_push_retries_same_commit_only_after_remote_reconciliation(channel):
    x=channel;enable(x);add(x,request())
    class Rejected(GitPublisher):
        rejected=False
        def publish(self,commit):
            if not type(self).rejected:
                type(self).rejected=True;raise DeliveryError('not sent')
            super().publish(commit)
    x.m.git_publisher_factory=Rejected;tick(x)
    retained=ledger(x)['requests']['qa1']['publication']['commit']
    tick(x)
    assert ledger(x)['requests']['qa1']['published_commit']==retained and len(x.db.jobs())==1


def test_lost_ledger_never_replays(channel):
    x=channel;enable(x);add(x,request());tick(x)
    (x.work/'.git'/x.b.state_directory/'state.json').unlink()
    tick(x);assert x.m.view()[0]['status']=='UNCERTAIN' and len(x.db.jobs())==1
    assert x.db.reserve_next() is None


def test_input_target_fields_and_nonapplication_kind_forbidden():
    for changes in ({'kind':'coding'},{'machine_id':'other'},{'request_id':'../unsafe'}):
        item=request();item.update(changes)
        with pytest.raises(BridgeError):requests(json.dumps({'schema':REQUEST_SCHEMA,'requests':[item]}))
    with pytest.raises(BridgeError):requests('{"schema":"x","schema":"y","requests":[]}')


def test_config_independent_of_local_herdr_project_and_protected_branches(channel):
    x=channel
    from dataclasses import asdict
    assert parse_config(asdict(x.b))==x.b and not x.cfg.projects
    for changes in ({'results_branch':'main'},{'branch':'master'},{'results_branch':'coordination'},{'scope':'arbitrary'}):
        with pytest.raises((BridgeError,ValueError)):parse_config(dict(asdict(x.b),**changes))


def test_restart_same_namespace_by_payload_and_provenance(channel):
    x=channel;enable(x);commit=add(x,request());tick(x)
    original=exported(x);x.m.close()
    x.m=BridgeManager(x.db,x.cfg,clock=lambda:x.clock[0],remotes=x.remote)
    tick(x);again=exported(x)
    assert again==original and len(x.db.jobs())==1
    assert again['source']['repository']==str(x.bare) and again['source']['path']=='requests.json'
    assert again['source']['blob']==git(x.work,'rev-parse',commit+':requests.json')
    assert again['technical_status'] is None and again['transport_status'] is None
    assert x.db.jobs()[0]['nonce'] not in json.dumps(again)


def test_unknown_transport_receipt_is_not_technical_success(channel):
    x=channel;enable(x);add(x,request());tick(x)
    jid=x.db.reserve_next();x.remote.transport.drop=True;x.remote.dispatch_queued(jid)
    tick(x);value=exported(x)
    assert value['queue_status']=='uncertain' and value['transport_status']=='unknown'
    assert value['technical_status'] is None and value['acceptance']=='NOT_REVIEWED'
    assert len([v for v in x.remote.transport.calls if v['operation']=='dispatch'])==1


def test_source_rewrite_rejected_without_new_dispatch(channel):
    x=channel;enable(x);add(x,request());tick(x)
    git(x.work,'push','--force','origin',x.base+':refs/heads/coordination')
    tick(x)
    assert x.m.view()[0]['last_error'] and len(x.db.jobs())==1


def test_normal_merge_keeps_all_manifest_requests(channel):
    x=channel;enable(x);first=add(x,request())
    git(x.work,'checkout','-b','side')
    (x.work/'note.txt').write_text('other work');git(x.work,'add','note.txt');git(x.work,'commit','-m','side')
    git(x.work,'checkout','coordination');add(x,request('qa2'))
    git(x.work,'merge','--no-ff','side','-m','merge');git(x.work,'push','origin','coordination')
    tick(x)
    assert len(x.db.jobs())==2 and exported(x)['input_commit']==first


def test_result_push_preserves_concurrent_other_writer(channel):
    x=channel;enable(x);add(x,request())
    class Concurrent(GitPublisher):
        once=False
        def publish(self,commit):
            if not type(self).once:
                type(self).once=True
                parent=self.tip()
                other=self.build(parent,'unrelated.json',b'{"owner":"other"}\n',b'{"schema":"aiorchestrator-git-receipts/1","channel":"git-application-tests:demo","receipts":{}}\n')
                super().publish(other)
            super().publish(commit)
    x.m.git_publisher_factory=Concurrent;tick(x);tick(x)
    assert exported(x)['queue_status']=='queued' and len(x.db.jobs())==1
    assert json.loads(git(x.work,'show','FETCH_HEAD:unrelated.json'))=={'owner':'other'}


def test_admission_failure_has_receipt_without_remote_call(channel):
    x=channel;enable(x);m=x.remote.get_machine('machine')
    x.remote.action('machine','pause',m['revision'],'pause-machine-001','owner')
    add(x,request());tick(x)
    value=exported(x)
    assert value['job_id'] is None and value['admission_error']
    assert x.m.view()[0]['last_error'] and x.m.view()[0]['status']!='GIT_QUEUE_OBSERVED'
    assert not x.db.jobs() and not [v for v in x.remote.transport.calls if v['operation']=='dispatch']


def test_invalid_manifest_retained_and_later_correction_recovers(channel):
    x=channel;enable(x);add(x,request());tick(x)
    (x.work/'requests.json').write_text('{"schema":"bad","requests":[]}')
    git(x.work,'add','.');git(x.work,'commit','-m','invalid');git(x.work,'push','origin','coordination')
    bad=git(x.work,'rev-parse','HEAD')
    add(x,request('qa2'));tick(x)
    assert len(x.db.jobs())==2 and bad in ledger(x)['rejections']
    diag=exported(x,'_channel')
    assert bad in diag['rejections'] and x.m.view()[0]['last_event']['rejected_manifests']==1


def test_mutated_id_rejected_then_restored_and_new_request_allowed(channel):
    x=channel;enable(x);add(x,request());tick(x)
    original=x.items[0]['instructions'];x.items[0]['instructions']='different';bad=commit_manifest(x)
    x.items[0]['instructions']=original;add(x,request('qa2'));tick(x)
    assert len(x.db.jobs())==2 and bad in ledger(x)['rejections']
    assert all('different' not in r['instructions'] for r in x.db.jobs())


def test_source_read_failure_preserves_cursor_and_blocks_queued_dispatch(channel,monkeypatch):
    x=channel;enable(x);add(x,request());tick(x);before=ledger(x)
    def unavailable(*args):raise BridgeError('ERROR','Git no disponible')
    monkeypatch.setattr(GitChannel,'snapshot',unavailable);tick(x)
    assert ledger(x)['cursor']==before['cursor'] and len(x.db.jobs())==1
    assert x.m.view()[0]['status']=='GIT_SOURCE_UNCERTAIN' and x.db.reserve_next() is None


def test_rejection_atomic_crash_recovers_without_payload_or_duplicate(channel,monkeypatch):
    x=channel;enable(x);add(x,request());tick(x)
    old=ledger(x)['cursor'];x.items[0]['title']='changed';bad=commit_manifest(x)
    original=Ledger.save
    def crash(self):
        if bad in self.data.get('rejections',{}):raise OSError('crash before replace')
        return original(self)
    monkeypatch.setattr(Ledger,'save',crash);tick(x)
    assert ledger(x)['cursor']==old and len(x.db.jobs())==1
    monkeypatch.setattr(Ledger,'save',original);x.items[0]['title']='Read application';add(x,request('qa2'));tick(x)
    assert bad in ledger(x)['rejections'] and len(x.db.jobs())==2


def test_two_projects_isolated_ledger_failure_does_not_block_other(channel):
    from dataclasses import asdict
    x=channel;enable(x);add(x,request());tick(x)
    second=x.work.parent/'second';git(x.work,'clone',str(x.bare),str(second));git(second,'checkout','coordination')
    m=x.remote.register({'id':'machine2','label':'Second','address':'second.tail123.ts.net','projects':['second'],'agents':{'second':['worker']}},'register-second-0001','owner')
    m=x.remote.verify(m['id'],m['revision'],'owner','verify-second-00001')
    x.remote.action(m['id'],'activate',m['revision'],'activate-second-001','owner')
    cfg=replace(x.b,project_id='second',path=str(second),machine_id='machine2',results_dir='second-results')
    x.m.configure_remote_git(asdict(cfg),'0','second-channel-00001','owner')
    row=next(r for r in x.m.view() if r['project_id']=='second')
    x.m.action('second','enable',row['revision'],row['fingerprint'])
    (x.work/'.git'/x.b.state_directory/'state.json').unlink()
    x.clock[0]+=60;x.m.tick('demo');x.m.tick('second')
    states={r['project_id']:r for r in x.m.view()}
    assert states['demo']['status']=='UNCERTAIN' and states['second']['status']=='GIT_QUEUE_OBSERVED', states
    assert len(x.db.jobs())==2
    selected=x.db.reserve_next();assert selected is not None
    assert json.loads(x.db.job(selected)['target_json'])['machine_id']=='machine2'
    assert not x.cfg.projects


def test_unchanged_verified_receipts_do_not_repeat_git_output_io(channel,monkeypatch):
    x=channel;enable(x);add(x,request());tick(x)
    def forbidden(*a,**k):raise AssertionError('unchanged receipt repeated Git I/O')
    monkeypatch.setattr(GitPublisher,'verify',forbidden)
    tick(x)
    assert not x.m.view()[0]['last_error'] and len(x.db.jobs())==1
