"""Managed bridge with isolated Git and inert notifications; no real sessions."""
from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace

import pytest

from orchestrator.bridge_manager import Bridge,BridgeManager,BridgeError,Ledger,GitChannel,parse_bridge,canonical,digest,SCHEMA
from orchestrator.db import DB

THREAD='f2a580ec-6483-5818-bdf1-f6538e00cb20'


def git(path,*args):
    return subprocess.run(['git','-C',str(path),*args],capture_output=True,check=True).stdout.decode().strip()


class Notifier:
    def __init__(self):self.sent=[];self.verified=0;self.outcome='QUEUE_CALL_RETURNED'
    def verify(self,cfg):self.verified+=1
    def send(self,cfg,message,**kwargs):
        self.sent.append((cfg.project_id,cfg.thread_id,message))
        return {'status':self.outcome,'returncode':0 if self.outcome=='QUEUE_CALL_RETURNED' else None}


@pytest.fixture
def env(tmp_path):
    work=tmp_path/'work';work.mkdir();bare=tmp_path/'remote.git'
    subprocess.run(['git','init','--bare',str(bare)],check=True,capture_output=True)
    git(work,'init','-b','coordination');git(work,'config','user.name','Fixture');git(work,'config','user.email','fixture@example.invalid')
    (work/'CONTROL.md').write_text('baseline already reconciled')
    git(work,'add','.');git(work,'commit','-m','base');git(work,'remote','add','origin',str(bare));git(work,'push','origin','coordination')
    base=git(work,'rev-parse','HEAD')
    b=Bridge('demo','origin',str(bare),'coordination','CONTROL.md','fixture:demo',THREAD,'/not-used/codex',
             'compatible.wait.lock','control-event-bridge-v1',base)
    cfg=SimpleNamespace(projects={'demo':SimpleNamespace(path=work,label='Demo')},bridges={'demo':b})
    db=DB(tmp_path/'app.sqlite');notifier=Notifier();clock=[1000]
    manager=BridgeManager(db,cfg,clock=lambda:clock[0],notifier=notifier)
    value=SimpleNamespace(work=work,bare=bare,base=base,b=b,cfg=cfg,db=db,notifier=notifier,clock=clock,manager=manager)
    yield value
    manager.close()


def action(env,op,interval=None):
    v=env.manager.view()[0]
    return env.manager.action('demo',op,v['revision'],v['fingerprint'],interval)


def change(env,text='new coordination'):
    (env.work/'CONTROL.md').write_text(text)
    git(env.work,'add','CONTROL.md');git(env.work,'commit','-m','new');git(env.work,'push','origin','coordination')
    return git(env.work,'rev-parse','HEAD')


def ledger(env):return env.work/'.git'/env.b.state_directory/'state.json'


def test_opt_in_start_60_seconds_new_commit_one_notice(env):
    env.manager.tick();assert not env.notifier.sent and env.manager.view()[0]['status']=='DISABLED'
    action(env,'enable');env.manager.tick()
    view=env.manager.view()[0]
    assert view['status']=='WAITING' and view['owner_held'] and view['cursor']==env.base
    assert not env.notifier.sent
    tip=change(env);env.manager.tick();assert not env.notifier.sent
    env.clock[0]+=60;env.manager.tick()
    assert len(env.notifier.sent)==1 and tip in env.notifier.sent[0][2]
    view=env.manager.view()[0]
    assert view['status']=='NOTIFIED_UNVERIFIED' and view['last_contact']==1060 and view['cursor']==tip
    env.clock[0]+=60;env.manager.tick();assert len(env.notifier.sent)==1
    assert len(json.loads(ledger(env).read_text())['data']['events'])==1


def test_external_owner_blocks_without_touching_ledger(env):
    path=env.work/'.git'/env.b.lock_name
    fd=os.open(path,os.O_CREAT|os.O_RDWR,0o600);fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    try:
        action(env,'enable');env.manager.tick()
        assert env.manager.view()[0]['status']=='WAIT_HANDOFF'
        assert not ledger(env).exists() and not env.notifier.sent
        action(env,'disable');env.manager.tick()
        # UI cannot release the external owner's lock.
        other=os.open(path,os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):fcntl.flock(other,fcntl.LOCK_EX|fcntl.LOCK_NB)
        finally:os.close(other)
    finally:os.close(fd)


def test_existing_cursor_and_attempts_shared_restart_no_resend(env):
    action(env,'enable');env.manager.tick();change(env);env.clock[0]+=60;env.manager.tick()
    saved=ledger(env).read_bytes();env.manager.close()
    env.manager=BridgeManager(env.db,env.cfg,clock=lambda:env.clock[0],notifier=env.notifier)
    env.clock[0]+=60;env.manager.tick()
    assert len(env.notifier.sent)==1 and ledger(env).read_bytes()==saved
    data=json.loads(saved)['data']
    assert set(data)=={'schema','source','initial_commit','cursor','thread_uuid','resume_requested','events'}
    assert data['resume_requested'] is False


def test_unknown_effect_blocks_restart_without_replay(env):
    env.notifier.outcome='QUEUE_UNCERTAIN'
    action(env,'enable');env.manager.tick();change(env);env.clock[0]+=60;env.manager.tick()
    assert env.manager.view()[0]['status']=='UNCERTAIN' and len(env.notifier.sent)==1
    env.manager.close();env.manager=BridgeManager(env.db,env.cfg,clock=lambda:env.clock[0],notifier=env.notifier)
    env.clock[0]+=60;env.manager.tick()
    assert env.manager.view()[0]['status']=='UNCERTAIN' and len(env.notifier.sent)==1


def test_crash_after_intent_no_second_delivery(env):
    action(env,'enable');env.manager.tick();change(env)
    class Crash(BaseException):pass
    def crash(*args,**kwargs):raise Crash()
    env.notifier.send=crash;env.clock[0]+=60
    with pytest.raises(Crash):env.manager.tick()
    assert next(iter(json.loads(ledger(env).read_text())['data']['events'].values()))['status']=='QUEUE_ATTEMPTED'
    env.manager.close();env.manager=BridgeManager(env.db,env.cfg,clock=lambda:env.clock[0],notifier=env.notifier)
    env.clock[0]+=60;env.manager.tick();assert env.manager.view()[0]['status']=='UNCERTAIN'


def test_stop_preserved_does_not_notify_or_reset(env):
    action(env,'enable');env.manager.tick()
    stop=ledger(env).parent/'STOP';stop.write_text('user STOP')
    change(env);env.clock[0]+=60;env.manager.tick()
    assert env.manager.view()[0]['status']=='STOPPED' and not env.notifier.sent
    assert stop.read_text()=='user STOP'


def test_pause_during_queue_retains_lock_until_outcome(env):
    action(env,'enable');env.manager.tick();change(env)
    entered,finish=threading.Event(),threading.Event()
    def slow(cfg,message,**kwargs):
        entered.set();assert finish.wait(3)
        return {'status':'QUEUE_CALL_RETURNED','returncode':0}
    env.notifier.send=slow;env.clock[0]+=60
    thread=threading.Thread(target=env.manager.tick);thread.start();assert entered.wait(2)
    action(env,'disable')
    assert env.manager.view()[0]['status']=='PAUSE_REQUESTED' and env.manager.view()[0]['owner_held']
    fd=os.open(env.work/'.git'/env.b.lock_name,os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    finally:os.close(fd)
    finish.set();thread.join(3);assert not thread.is_alive()
    assert not env.manager.view()[0]['owner_held']
    assert next(iter(json.loads(ledger(env).read_text())['data']['events'].values()))['status']=='QUEUE_CALL_RETURNED'


def test_stale_forms_and_invalid_cadence_no_effect(env):
    old=env.manager.view()[0];action(env,'interval',120)
    with pytest.raises(BridgeError):env.manager.action('demo','enable',old['revision'],old['fingerprint'])
    for interval in (0,-1,float("nan"),float("inf"),1e100,True):
        with pytest.raises(BridgeError):action(env,'interval',interval)
    assert env.manager.view()[0]['poll_seconds']==120 and not env.manager.view()[0]['enabled']
    assert not env.notifier.sent


def test_persisted_interval_survives_restart(env):
    action(env,'interval',60);action(env,'enable');env.manager.tick();env.manager.close()
    env.manager=BridgeManager(env.db,env.cfg,clock=lambda:env.clock[0],notifier=env.notifier)
    assert env.manager.view()[0]['poll_seconds']==60 and env.manager.view()[0]['enabled']


def test_retarget_config_does_not_reuse_or_send(env):
    action(env,'enable');env.manager.tick();env.manager.close()
    changed=replace(env.b,thread_id='cf3b6dba-8856-5831-9323-733fd366aa56')
    env.cfg=SimpleNamespace(projects=env.cfg.projects,bridges={'demo':changed})
    env.manager=BridgeManager(env.db,env.cfg,clock=lambda:env.clock[0],notifier=env.notifier)
    assert env.manager.view()[0]['status']=='CONFIG_CHANGED' and not env.manager.view()[0]['enabled']
    with pytest.raises(BridgeError):action(env,'enable')
    assert not env.notifier.sent


def test_missing_state_with_marker_never_bootstraps_new_cursor(env):
    action(env,'enable');env.manager.tick();env.manager.close()
    ledger(env).unlink()
    env.manager=BridgeManager(env.db,env.cfg,clock=lambda:env.clock[0],notifier=env.notifier)
    env.clock[0]+=60;env.manager.tick()
    assert env.manager.view()[0]['status']=='ERROR' and not ledger(env).exists() and not env.notifier.sent


def test_both_lock_names_cannot_allow_double_manager(env):
    action(env,'enable');env.manager.tick()
    b2=replace(env.b,lock_name='different.wait.lock')
    cfg2=SimpleNamespace(projects=env.cfg.projects,bridges={'demo':b2})
    db2=DB(env.work.parent/'other.sqlite');other=BridgeManager(db2,cfg2,clock=lambda:1000,notifier=env.notifier)
    v=other.view()[0];other.action('demo','enable',v['revision'],v['fingerprint']);other.tick()
    assert other.view()[0]['status']=='WAIT_HANDOFF' and not env.notifier.sent
    other.close()


def test_baseline_explicit_no_silent_current_control_acceptance(env):
    env.manager.close();env.cfg.bridges['demo']=replace(env.b,baseline_commit='')
    env.db=DB(env.work.parent/'fresh.sqlite');env.manager=BridgeManager(env.db,env.cfg,notifier=env.notifier)
    action(env,'enable');env.manager.tick()
    assert env.manager.view()[0]['status']=='ERROR' and not ledger(env).exists()


def test_config_validation_for_unbound_and_secret_destinations(env):
    assert parse_bridge(env.b.__dict__,env.cfg.projects)==env.b
    for field,value in [('remote_url','https://user:secret@host/repo'),('control_path','../outside'),
                        ('thread_id','--last'),('lock_name','../other'),('poll_seconds',0)]:
        with pytest.raises(BridgeError):parse_bridge({**env.b.__dict__,field:value},env.cfg.projects)


def test_cadence_finite_positive_not_artificially_capped_and_replans(env):
    for interval in (0.5,10,60,7200):
        action(env,'interval',interval)
        assert env.manager.view()[0]['poll_seconds']==interval
    action(env,'enable');env.manager.tick();assert env.manager.view()[0]['next_check']==8200
    action(env,'interval',60);assert env.manager.view()[0]['next_check']==1060
    change(env);env.clock[0]+=60;env.manager.tick();assert len(env.notifier.sent)==1


def test_error_backoff_never_shortens_requested_interval(env):
    action(env,'interval',7200);action(env,'enable')
    env.notifier.verify=lambda cfg:(_ for _ in ()).throw(ValueError('private error'))
    env.manager.tick();v=env.manager.view()[0]
    assert v['next_check']==8200 and 'private error' not in v['last_error']
    env.clock[0]=8200;env.manager.tick();assert env.manager.view()[0]['next_check']==22600
    action(env,'interval',60);assert env.manager.view()[0]['next_check']==8320


def test_retained_event_mismatched_content_cannot_notify(env):
    action(env,'enable');env.manager.tick()
    data=json.loads(ledger(env).read_text())['data'];key=digest({'source':env.b.source,'commit':env.base,'control_sha256':'b'*64})
    data['events'][key]={'id':key,'commit':env.base,'previous_commit':env.base,'control_sha256':'b'*64,
                         'status':'EVENT_RETAINED','thread_uuid':THREAD}
    ledger(env).write_bytes(canonical({'data':data,'sha256':digest(data)}))
    env.clock[0]+=60;env.manager.tick()
    assert env.manager.view()[0]['status']=='UNCERTAIN' and not env.notifier.sent


def test_rewind_rejected_before_new_or_retained_notice(env):
    action(env,'enable');env.manager.tick();change(env);env.clock[0]+=60;env.manager.tick()
    git(env.work,'push','--force','origin',env.base+':coordination')
    saved=ledger(env).read_bytes();env.clock[0]+=60;env.manager.tick()
    assert env.manager.view()[0]['status']=='ERROR' and len(env.notifier.sent)==1 and ledger(env).read_bytes()==saved


def test_real_inert_queue_spool_no_timeout_no_resume_and_stop(env,tmp_path,monkeypatch):
    from orchestrator.bridge_manager import QueueNotifier
    calls=[]
    def run(argv,**kw):
        calls.append((argv,kw));kw['stdout'].write(b'result\n'*200000);kw['stderr'].write(b'')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr('orchestrator.bridge_manager.subprocess.run',run)
    directory=tmp_path/'spool';directory.mkdir(mode=0o700)
    result=QueueNotifier().send(env.b,'fixed notice',directory=directory,before_start=lambda:True)
    assert result['status']=='QUEUE_CALL_RETURNED' and (directory/'queue.stdout').stat().st_size>1_000_000
    assert calls[0][0]==[env.b.codex_bin,'queue','--thread',THREAD,'--message','fixed notice']
    assert 'timeout' not in calls[0][1] and (directory/'queue.stdout').stat().st_mode&0o777==0o600
    stopped=tmp_path/'stopped';stopped.mkdir(mode=0o700)
    assert QueueNotifier().send(env.b,'none',directory=stopped,before_start=lambda:False)['status']=='NOT_STARTED_STOP'
    assert len(calls)==1


def test_single_clock_dispatch_does_not_block_other_project(env,tmp_path):
    other=tmp_path/'other';subprocess.run(['git','clone',str(env.bare),str(other)],capture_output=True,check=True)
    git(other,'checkout','coordination')
    second=replace(env.b,project_id='other',source='fixture:other',thread_id='cf3b6dba-8856-5831-9323-733fd366aa56')
    cfg=SimpleNamespace(projects={**env.cfg.projects,'other':SimpleNamespace(path=other,label='Other')},bridges={**env.cfg.bridges,'other':second})
    env.manager.close();env.manager=BridgeManager(env.db,cfg,clock=lambda:env.clock[0],notifier=env.notifier)
    for v in env.manager.view():env.manager.action(v['project_id'],'enable',v['revision'],v['fingerprint'])
    env.manager.tick();env.manager.tick();change(env);env.clock[0]+=60
    entered,finish,other_done=threading.Event(),threading.Event(),threading.Event()
    def slow(cfg,message,**kwargs):
        if cfg.project_id=='demo':entered.set();assert finish.wait(4)
        else:other_done.set()
        return {'status':'QUEUE_CALL_RETURNED','returncode':0}
    env.notifier.send=slow
    try:
        env.manager.dispatch_due();assert entered.wait(2);assert other_done.wait(2)
        env.manager.dispatch_due()
        assert len(env.manager._futures)==2
    finally:finish.set();env.manager.close()


def test_notice_three_lines_references_file_not_task_body(env):
    from orchestrator.bridge_manager import notice
    value=notice({'commit':'a'*40,'id':'b'*64,'control_sha256':'c'*64,'private_prompt':'SECRET TASK BODY'},'docs/CONTROL.md')
    assert len(value.splitlines())==3 and len(value)<500
    assert 'docs/CONTROL.md' in value and 'archivo del encargo' in value
    assert 'SECRET TASK BODY' not in value


def test_async_pause_before_owner_finishes_without_claiming_inflight(env):
    action(env,'disable');env.manager.dispatch_due()
    env.manager._futures['demo'].result(timeout=2)
    assert env.manager.view()[0]['status']=='DISABLED' and not env.manager.view()[0]['owner_held']
    assert not ledger(env).exists() and not env.notifier.sent
