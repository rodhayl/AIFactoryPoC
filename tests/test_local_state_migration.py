"""Offline first relocation; real SQLite, no native server or product work."""
from dataclasses import replace
import fcntl
import hashlib
import json
import os

import pytest

from orchestrator import backup
from orchestrator.local_agent_bridge import LocalAgentBridge, parse_config
from orchestrator.local_state_migration import relocate_local_state, StateMigrationError
from orchestrator.remote_bridge import RemoteBridgeError
from test_local_agent_bridge import local
from test_orchestrator import env


def inputs(x, tmp_path):
    key = 'local_agent_bridge.owner:local-primary'
    pin = x.db.one('SELECT value FROM settings WHERE key=?',(key,))['value']
    lock = x.cfg.data_dir/'orchestrator.lock'
    lock.touch(mode=0o600,exist_ok=True)
    evidence = {'observed_at':'2026-11-16T12:00:00+00:00','owner':'isolated-fixture',
                'native_identity':{'thread_id':'native-thread','cwd':str(x.cfg.local_agent_bridge.project_path),
                                   'endpoint':'unix:///tmp/fixture-existing-native.sock','agent_status':'idle'}}
    return key,pin,lock,evidence,tmp_path/'external-owner'


def migrate(x, tmp_path):
    key,pin,lock,evidence,target=inputs(x,tmp_path)
    return relocate_local_state(x.db,x.cfg,'local-primary',target,
            expected_owner_sha256=hashlib.sha256(pin.encode()).hexdigest(),evidence=evidence)


def test_relocation_preserves_identity_rows_source_and_supports_same_runtime(local,tmp_path):
    x=local;source=x.m.local_bridge.state_dir
    data=source/'native-results';data.mkdir();(data/'retained.json').write_text('unique inert result')
    old_journal=x.m.local_bridge.journal.journal_id
    result=migrate(x,tmp_path);target=tmp_path/'external-owner'
    assert (source/'journal.sqlite').is_file() and (data/'retained.json').read_text()=='unique inert result'
    assert (target/'native-results/retained.json').read_text()=='unique inert result'
    assert result['journal_id']==old_journal
    newcfg=replace(x.cfg,local_agent_bridge=replace(x.cfg.local_agent_bridge,state_dir=str(target)))
    x.m.cfg=newcfg
    runtime=LocalAgentBridge(x.m,x.h)
    assert runtime.journal.journal_id==old_journal and runtime.state_dir==target
    assert runtime.adapter.binding_hash(runtime.binding)==x.m.local_bridge.adapter.binding_hash(x.m.local_bridge.binding)
    # The same record is read, even after an independent legitimate row advances.
    again=relocate_local_state(x.db,newcfg,'local-primary',target,
             expected_owner_sha256=result['old_pin_sha256'],evidence=result['evidence'])
    assert again==result


@pytest.mark.parametrize('change',['pin','active-job','reserved-terminal','active-native','working','inside','symlink'])
def test_refuses_unsafe_or_changed_owner_without_repin(local,tmp_path,change):
    x=local;key,pin,lock,evidence,target=inputs(x,tmp_path);expected=hashlib.sha256(pin.encode()).hexdigest()
    if change=='pin':expected='0'*64
    elif change=='active-job':
        from test_local_agent_bridge import enqueue
        enqueue(x)
    elif change=='reserved-terminal':
        from test_local_agent_bridge import enqueue
        job=enqueue(x);assert x.db.reserve_next()==job
        x.db.update_job(job,status='failed')
    elif change=='active-native':
        with x.m.local_bridge.journal.connection() as c:
            c.execute('CREATE TABLE native_turns(state TEXT)');c.execute("INSERT INTO native_turns VALUES('IN_FLIGHT')")
    elif change=='working':evidence['native_identity']['agent_status']='working'
    elif change=='inside':target=x.cfg.local_agent_bridge.project_path;target=__import__('pathlib').Path(target)/'state'
    else:target.symlink_to(x.m.local_bridge.state_dir,target_is_directory=True)
    with pytest.raises((StateMigrationError,ValueError)):
        relocate_local_state(x.db,x.cfg,'local-primary',target,expected_owner_sha256=expected,evidence=evidence)
    assert x.db.one('SELECT value FROM settings WHERE key=?',(key,))['value']==pin


def test_existing_controller_lock_is_respected(local,tmp_path):
    x=local;key,pin,lock,evidence,target=inputs(x,tmp_path)
    with lock.open('r+') as stream:
        fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with pytest.raises(backup.BackupError):migrate(x,tmp_path)
    assert not target.exists() and x.db.one('SELECT value FROM settings WHERE key=?',(key,))['value']==pin


def test_staged_copy_reconciles_after_cas_failure_and_rejects_tampering(local,tmp_path,monkeypatch):
    x=local;key,pin,lock,evidence,target=inputs(x,tmp_path)
    original=x.db.tx
    from contextlib import contextmanager
    @contextmanager
    def failed():
        raise RuntimeError('inert simulated DB interruption')
        yield
    monkeypatch.setattr(x.db,'tx',failed)
    with pytest.raises(RuntimeError):migrate(x,tmp_path)
    assert target.is_dir() and x.db.one('SELECT value FROM settings WHERE key=?',(key,))['value']==pin
    monkeypatch.setattr(x.db,'tx',original)
    result=migrate(x,tmp_path)
    assert result['configuration_delta']=={'state_dir':str(target)}


@pytest.mark.parametrize('tamper',['omit-result','replace-result'])
def test_partial_or_relabelled_staged_copy_cannot_repin(local,tmp_path,monkeypatch,tamper):
    x=local;key,pin,lock,evidence,target=inputs(x,tmp_path)
    source=x.m.local_bridge.state_dir
    (source/'unique.txt').write_text('retained original')
    original=x.db.tx
    from contextlib import contextmanager
    @contextmanager
    def failed():
        raise RuntimeError('inert interruption')
        yield
    monkeypatch.setattr(x.db,'tx',failed)
    with pytest.raises(RuntimeError):migrate(x,tmp_path)
    monkeypatch.setattr(x.db,'tx',original)
    marker=target/'native-state-transfer.json';staged=json.loads(marker.read_text())
    if tamper=='omit-result':
        (target/'unique.txt').unlink();staged['files']=[f for f in staged['files'] if f['path']!='unique.txt']
    else:
        (target/'unique.txt').write_text('different');next(f for f in staged['files'] if f['path']=='unique.txt')['sha256']=backup.sha256(target/'unique.txt')
    marker.write_text(json.dumps(staged))
    with pytest.raises(StateMigrationError):migrate(x,tmp_path)
    assert x.db.one('SELECT value FROM settings WHERE key=?',(key,))['value']==pin
    assert (source/'unique.txt').read_text()=='retained original'


def test_parser_keeps_legacy_default_and_rejects_state_inside_product(local,tmp_path):
    from dataclasses import asdict
    x=local;raw=asdict(x.cfg.local_agent_bridge);raw.pop('state_dir')
    assert parse_config(raw,__import__('pathlib').Path(x.cfg.local_agent_bridge.project_path)).state_dir==''
    raw['state_dir']=str(__import__('pathlib').Path(x.cfg.local_agent_bridge.project_path)/'state')
    with pytest.raises(RemoteBridgeError):parse_config(raw,__import__('pathlib').Path(x.cfg.local_agent_bridge.project_path))


def test_self_checkout_journal_rejected_then_external_state_allows_native_adapter(env,tmp_path):
    from types import SimpleNamespace
    from orchestrator.local_agent_bridge import LocalAgentConfig
    from orchestrator.remote_machines import RemoteMachineManager
    from orchestrator.native_executor import NativeExecutor,NativeExecutionError
    from test_local_agent_bridge import Native
    product=env.cfg.data_dir.parent
    setting=LocalAgentConfig('local-primary','aio','codex','native-thread',str(product),
                            'wOwn:p1','wOwn:p1','terminal-own','wOwn',True,True,True)
    cfg=replace(env.cfg,local_agent_bridge=setting)
    manager=RemoteMachineManager(cfg);manager.bind_queue(env.db)
    runtime=LocalAgentBridge(manager,Native(product));manager.local_bridge=runtime
    x=SimpleNamespace(cfg=cfg,db=env.db,m=manager)
    class RPC:
        starts=0
        def start(self,*a):
            self.starts+=1
            return {'turn':{'id':'inert-turn','status':'inProgress'}}
    rpc=RPC();request={'command_id':'inert-native-fixture','payload':{'instructions':'Inert contract only','criteria':['Inert criterion']}}
    executor=NativeExecutor(runtime.journal,rpc_factory=lambda endpoint:rpc)
    with pytest.raises(NativeExecutionError):executor.dispatch('unix:///tmp/inert.sock','native-thread',product,request)
    assert rpc.starts==0
    key,pin,lock,evidence,_=inputs(x,tmp_path)
    result=relocate_local_state(x.db,x.cfg,'local-primary',tmp_path.parent/(tmp_path.name+'-external-owner'),
                               expected_owner_sha256=hashlib.sha256(pin.encode()).hexdigest(),evidence=evidence)
    manager.cfg=replace(cfg,local_agent_bridge=replace(setting,state_dir=result['target']))
    moved=LocalAgentBridge(manager,Native(product))
    executor=NativeExecutor(moved.journal,rpc_factory=lambda endpoint:rpc)
    executor.dispatch('unix:///tmp/inert.sock','native-thread',product,request)
    assert rpc.starts==1
