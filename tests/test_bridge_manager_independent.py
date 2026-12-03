"""Independent bridge regression cases; inert/local Git fixtures only."""
import hashlib

import json

import os

from dataclasses import replace

from pathlib import Path

from types import SimpleNamespace

import pytest

from test_bridge_manager import env, action, change, ledger, git, THREAD

from orchestrator.bridge_manager import BridgeManager, Ledger, GitChannel, canonical, digest

from orchestrator.db import DB

def test_arbitrary_positive_cadence_is_not_administratively_rejected(env):
    action(env, 'interval', 10)
    assert env.manager.view()[0]['poll_seconds'] == 10

def test_interval_reduction_replans_next_check_without_waiting_old_hour(env):
    action(env, 'interval', 3600)
    action(env, 'enable')
    env.manager.tick()
    assert env.manager.view()[0]['next_check'] == 4600
    action(env, 'interval', 60)
    change(env)
    env.clock[0] += 60
    env.manager.tick()
    assert len(env.notifier.sent) == 1

def test_two_independent_projects_never_cross_deliver(env, tmp_path):
    # A separate Git common dir represents a second actual channel, not another
    # path alias of the first owner.
    other = tmp_path/'other'
    other.mkdir()
    import subprocess
    other_bare = tmp_path/'other.git'
    subprocess.run(['git','clone','--bare',str(env.bare),str(other_bare)],check=True,capture_output=True)
    subprocess.run(['git','clone',str(other_bare),str(other)], check=True, capture_output=True)
    git(other, 'checkout', 'coordination')
    second = replace(env.b, project_id='other', source='fixture:other',remote_url=str(other_bare),
                     thread_id='cf3b6dba-8856-5831-9323-733fd366aa56')
    cfg = SimpleNamespace(projects={**env.cfg.projects,'other':SimpleNamespace(path=other,label='Other')},
                          bridges={**env.cfg.bridges,'other':second})
    env.manager.close()
    env.manager = BridgeManager(env.db,cfg,clock=lambda:env.clock[0],notifier=env.notifier)
    for row in env.manager.view():
        env.manager.action(row['project_id'],'enable',row['revision'],row['fingerprint'])
    env.manager.tick();env.manager.tick()
    change(env)
    env.clock[0] += 60
    env.manager.tick();env.manager.tick()
    assert [(pid,thread) for pid,thread,msg in env.notifier.sent] == [('demo',THREAD)]
    git(other,'config','user.name','Fixture');git(other,'config','user.email','fixture@example.invalid')
    (other/'CONTROL.md').write_text('Independent second project')
    git(other,'add','CONTROL.md');git(other,'commit','-m','second project');git(other,'push','origin','coordination')
    env.clock[0]+=60
    env.manager.tick();env.manager.tick()
    assert {(pid,thread) for pid,thread,msg in env.notifier.sent} == {('demo',THREAD),('other',second.thread_id)}

def test_stop_after_intent_retains_known_unsent_event(env,monkeypatch):
    action(env,'enable');env.manager.tick();change(env)
    real_save=Ledger.save
    def stop_on_intent(value):
        real_save(value)
        if any(e['status']=='QUEUE_ATTEMPTED' for e in value.data['events'].values()):
            (value.directory/'STOP').write_text('synthetic stop before spawn')
    monkeypatch.setattr(Ledger,'save',stop_on_intent)
    env.clock[0]+=60;env.manager.tick()
    event=next(iter(json.loads(ledger(env).read_text())['data']['events'].values()))
    assert event['status']=='EVENT_RETAINED'
    assert event['attempts'][-1]['status']=='NOT_STARTED_STOP'
    assert not env.notifier.sent

def test_changed_lock_inode_never_notifies_in_that_cycle(env):
    action(env,'enable');env.manager.tick();change(env)
    path=env.work/'.git'/env.b.lock_name
    path.rename(path.with_suffix('.retained-old'))
    path.touch(mode=0o600)
    env.clock[0]+=60;env.manager.tick()
    assert env.manager.view()[0]['status']=='ERROR'
    assert not env.notifier.sent

def test_last_notice_follows_delivery_not_sorted_event_hash(env):
    action(env,'enable');env.manager.tick()
    # Seed two actual previously-delivered events whose lexicographic ID order
    # is deliberately the inverse of their observation chronology.
    for i in range(2):
        change(env, f'delivery {i}')
        env.clock[0]+=60;env.manager.tick()
    saved=json.loads(ledger(env).read_text())
    keys=sorted(saved['data']['events'])
    saved['data']['events'][keys[-1]].update(observed_at='2026-11-12T18:00:00Z',returned_at='2026-11-12T18:00:01Z')
    saved['data']['events'][keys[0]].update(observed_at='2026-11-12T19:00:00Z',returned_at='2026-11-12T19:00:01Z')
    saved['sha256']=digest(saved['data'])
    ledger(env).write_bytes(canonical(saved)+b'\n')
    env.clock[0]+=60;env.manager.tick()
    assert env.manager.view()[0]['last_event']['id']==keys[0]

def test_real_inert_cli_retains_full_private_diagnostics_without_kill_timeout(env,tmp_path,monkeypatch):
    import sys, subprocess
    from orchestrator.bridge_manager import QueueNotifier
    script=tmp_path/'fake-cli'
    script.write_text(f'#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(b"x"*1100000)\nsys.stderr.write("fixture warning\\n")\n')
    script.chmod(0o700)
    b=replace(env.b,codex_bin=str(script))
    directory=tmp_path/'private-diagnostics';directory.mkdir(mode=0o700)
    real_run=subprocess.run;calls=[]
    def spy(argv,**kw):
        calls.append((argv,kw))
        return real_run(argv,**kw)
    monkeypatch.setattr(subprocess,'run',spy)
    outcome=QueueNotifier().send(b,'fixture message',directory=directory,before_start=lambda:True)
    assert outcome['status']=='QUEUE_UNCERTAIN' and outcome['returncode']==0
    assert calls[0][0]==[str(script),'queue','--thread',THREAD,'--message','fixture message']
    assert 'timeout' not in calls[0][1]
    assert (directory/'queue.stdout').stat().st_size==1100000
    assert (directory/'queue.stderr').read_text()=='fixture warning\n'
    for suffix in ('stdout','stderr'):
        path=directory/('queue.'+suffix)
        assert path.stat().st_mode&0o777==0o600
        assert hashlib.sha256(path.read_bytes()).hexdigest()==outcome[suffix+'_sha256']

def test_last_before_start_guard_does_not_invoke_cli(env,tmp_path,monkeypatch):
    import subprocess
    from orchestrator.bridge_manager import QueueNotifier
    def forbidden(*args,**kwargs):
        raise AssertionError('A stopped attempt must not reach the process launcher')
    monkeypatch.setattr(subprocess,'run',forbidden)
    directory=tmp_path/'never-started';directory.mkdir(mode=0o700)
    outcome=QueueNotifier().send(env.b,'no send',directory=directory,before_start=lambda:False)
    assert outcome['status']=='NOT_STARTED_STOP'

def test_large_control_only_sends_short_reference_not_content_or_history(env):
    action(env,'enable');env.manager.tick()
    payload='PRIVATE_SYNTHETIC_ASSIGNMENT_BODY_NOT_FOR_QUEUE\n'*25000
    tip=change(env,payload)
    env.clock[0]+=60;env.manager.tick()
    message=env.notifier.sent[0][2]
    assert 'CONTROL.md' in message and tip in message
    assert 'PRIVATE_SYNTHETIC_ASSIGNMENT_BODY_NOT_FOR_QUEUE' not in message
    assert len(message)<1500

def test_production_dispatch_finishes_pause_without_owned_lock(env):
    action(env,'enable');action(env,'disable')
    assert not env.manager.view()[0]['owner_held']
    env.manager.dispatch_due()
    for future in env.manager._futures.values():future.result(timeout=2)
    assert env.manager.view()[0]['status']=='DISABLED'

def test_production_dispatch_isolates_blocked_queue_and_keeps_its_lock(env,tmp_path):
    import subprocess, threading, fcntl
    other=tmp_path/'other'
    subprocess.run(['git','clone',str(env.bare),str(other)],check=True,capture_output=True)
    git(other,'checkout','coordination')
    b2=replace(env.b,project_id='other',source='fixture:other',thread_id='cf3b6dba-8856-5831-9323-733fd366aa56')
    cfg=SimpleNamespace(projects={**env.cfg.projects,'other':SimpleNamespace(path=other,label='Other')},
                        bridges={**env.cfg.bridges,'other':b2})
    env.manager.close();env.manager=BridgeManager(env.db,cfg,clock=lambda:env.clock[0],notifier=env.notifier)
    for row in env.manager.view():
        env.manager.action(row['project_id'],'enable',row['revision'],row['fingerprint'])
    env.manager.tick();env.manager.tick();change(env);env.clock[0]+=60
    started,release,second_done=threading.Event(),threading.Event(),threading.Event()
    calls=[]
    def send(b,message,**kwargs):
        assert kwargs['before_start']()
        calls.append(b.project_id)
        if b.project_id=='demo':
            started.set();assert release.wait(4)
        else:second_done.set()
        return {'status':'QUEUE_CALL_RETURNED','returncode':0}
    env.notifier.send=send
    try:
        env.manager.dispatch_due()
        assert started.wait(2) and second_done.wait(2)
        for _ in range(3):env.manager.dispatch_due()
        assert sorted(calls)==['demo','other']
        action(env,'disable')
        assert env.manager.view()[0]['owner_held']
        fd=os.open(env.work/'.git'/env.b.lock_name,os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        finally:os.close(fd)
    finally:
        release.set()
        for future in env.manager._futures.values():future.result(timeout=3)
    first=next(row for row in env.manager.view() if row['project_id']=='demo')
    assert first['status']=='DISABLED' and not first['owner_held']
