import json
import os
from pathlib import Path
import subprocess

import pytest

from orchestrator.offline_maintenance import OfflineMaintenance,MaintenanceError,load_profile
from orchestrator import backup
from test_backup import state,contents


class System:
    def __init__(self,config):
        self.config=config;self.active=True;self.calls=[];self.lost_stop=False;self.fail_start=False;self.wrong_config=False
    def __call__(self,args):
        self.calls.append(args)
        if 'show' in args:
            path='/different/config.toml' if self.wrong_config else str(self.config)
            return '\n'.join(['Id=aiorchestrator.service','LoadState=loaded',
                'ActiveState='+('active' if self.active else 'inactive'),'SubState='+('running' if self.active else 'dead'),
                'MainPID='+('123' if self.active else '0'),'ControlGroup=/system.slice/aiorchestrator.service',
                'ExecStart={ path=/opt/aio/.venv/bin/python ; argv[]=/opt/aio/.venv/bin/python -m orchestrator --config '+path+' ; ignore_errors=no ; }'])
        if 'stop' in args:
            self.active=False
            if self.lost_stop:raise MaintenanceError('lost stop response')
        if 'start' in args:
            if self.fail_start:raise MaintenanceError('start failed')
            self.active=True
        return ''


@pytest.fixture
def worker(state):
    roots={}
    for name in ('backup_root','restore_root','state_dir'):
        path=state.tmp/name;path.mkdir(mode=0o700);roots[name]=str(path)
    p={'config':str(state.config),'data_dir':str(state.data),'unit':'aiorchestrator.service','scope':'system',**roots}
    system=System(state.config)
    worker=OfflineMaintenance(p,run=system,cgroup=lambda:'0::/user.slice/ssh.service')
    return state,worker,system


def apply(w,action='backup',rid='backup-request-00001',bid=None):
    plan=w.plan(action,rid,bid)
    return w.apply(action,rid,backup_id=bid,expected_plan=plan['plan_token'])


def test_plan_read_only_and_service_identity(worker):
    state,w,system=worker
    before=list(w.state_dir.iterdir());plan=w.plan('backup','backup-request-00001')
    assert plan['offline'] and not plan['production_restore'] and before==list(w.state_dir.iterdir())
    assert all('show' in call for call in system.calls)
    system.wrong_config=True
    with pytest.raises(MaintenanceError,match='otra configuración'):w.plan('backup','backup-request-00001')


def test_same_cgroup_refuses_to_stop_itself(worker):
    _,w,s=worker;w.cgroup=lambda:'0::/system.slice/aiorchestrator.service'
    with pytest.raises(MaintenanceError,match='fuera'):w.plan('backup','backup-request-00001')
    assert all('show' in call for call in s.calls)


def test_real_wal_backup_restart_verify_restore_inert_and_no_replay(worker):
    state,w,s=worker
    result=apply(w)
    assert result['phase']=='completed' and result['outcome']=='verified' and result['service_state']=='active'
    dest=w.backup_root/'backup-request-00001'
    assert contents(dest/'data/app.sqlite')==[('work-1','uncertain','same-nonce','/outside/receipt.json')]
    assert not (dest/'data/csrf.key').exists()
    before=len(s.calls)
    same=w.apply('backup','backup-request-00001',expected_plan='irrelevant replay')
    assert same==result and len(s.calls)==before
    verified=apply(w,'backup_verify','verify-request-00001','backup-request-00001')
    assert verified['outcome']=='verified' and len(s.calls)==before
    restored=apply(w,'restore_test','restore-request-0001','backup-request-00001')
    assert restored['runtime_blocked'] and not restored['dispatch_started'] and len(s.calls)==before
    with pytest.raises(backup.BackupError):backup.assert_runtime_allowed(w.restore_root/'restore-request-0001'/'data')
    assert len([c for c in s.calls if 'stop' in c])==1 and len([c for c in s.calls if 'start' in c])==1
    assert 'same-nonce' not in json.dumps(result)


def test_initially_stopped_not_started(worker):
    _,w,s=worker;s.active=False
    result=apply(w)
    assert result['outcome']=='verified' and result['service_state']=='inactive'
    assert all('show' in c for c in s.calls)


def test_lost_stop_response_never_copies_or_repeats_then_explicit_service_recovery(worker):
    _,w,s=worker;s.lost_stop=True
    result=apply(w)
    assert result['phase']=='uncertain' and result['recovery_required'] and not s.active
    assert not list(w.backup_root.iterdir())
    before=len(s.calls)
    assert w.apply('backup','backup-request-00001',expected_plan='same')==result and len(s.calls)==before
    review=w.review('backup-request-00001')
    assert review['service_state']=='inactive' and review['backup_observed']=='not_verified' and not s.active
    recovered=w.recover_service('backup-request-00001')
    assert s.active and recovered['outcome']=='no_verified_backup' and not list(w.backup_root.iterdir())
    assert len([c for c in s.calls if 'stop' in c])==1


def test_restart_failure_keeps_verified_backup_and_recovery_does_not_recopy(worker):
    _,w,s=worker;s.fail_start=True
    result=apply(w)
    assert result['phase']=='uncertain' and result['backup_manifest_id']
    manifest=backup.verify_backup(w.backup_root/'backup-request-00001')
    s.fail_start=False;recovered=w.recover_service('backup-request-00001')
    assert recovered['outcome']=='verified' and recovered['backup_manifest_id']==manifest['id'] and s.active
    assert len(list(w.backup_root.iterdir()))==1 and len([c for c in s.calls if 'stop' in c])==1


def test_copy_failure_restores_prior_service_without_fake_success(worker,monkeypatch):
    _,w,s=worker
    def fail(*a,**k):raise backup.BackupError('source changed')
    monkeypatch.setattr(backup,'create_backup',fail)
    result=apply(w)
    assert s.active and result['phase']=='completed' and result['outcome']=='unconfirmed'
    assert result['backup_manifest_id'] is None and not list(w.backup_root.iterdir())


def test_changed_plan_or_unknown_action_has_no_effect(worker):
    _,w,s=worker
    with pytest.raises(MaintenanceError):w.apply('backup','backup-request-00001',expected_plan='wrong')
    with pytest.raises(MaintenanceError):w.plan('restore_production','backup-request-00001')
    assert all('show' in c for c in s.calls) and not list(w.backup_root.iterdir())


def test_conflicting_replay_rejected_and_unknown_backup_not_read(worker):
    _,w,s=worker;apply(w)
    with pytest.raises(MaintenanceError):w.apply('backup_verify','backup-request-00001',backup_id='backup-request-00001',expected_plan='x')
    with pytest.raises(MaintenanceError):w.plan('backup_verify','verify-request-00001','../../etc/passwd')


def test_changed_unit_not_recovered(worker):
    _,w,s=worker;s.fail_start=True;apply(w);s.wrong_config=True
    before=len([c for c in s.calls if 'start' in c])
    with pytest.raises(MaintenanceError):w.recover_service('backup-request-00001')
    assert len([c for c in s.calls if 'start' in c])==before


def test_profile_external_and_private_and_data_match(worker):
    state,w,s=worker
    for change in ({'state_dir':str(state.data)}, {'data_dir':str(state.tmp)}, {'unit':'other.service'}, {'shell':'anything'}):
        with pytest.raises((MaintenanceError,backup.BackupError)):OfflineMaintenance({**w.profile,**change},run=s)
    path=state.tmp/'profile.json';path.write_text(json.dumps(w.profile));path.chmod(0o600)
    assert load_profile(str(path))==w.profile
    path.chmod(0o666)
    with pytest.raises(MaintenanceError):load_profile(str(path))


def test_finished_operation_recovery_does_not_start_service_later_stopped(worker):
    _,w,s=worker;apply(w);s.active=False;before=len(s.calls)
    assert w.recover_service('backup-request-00001')['phase']=='completed'
    assert not s.active and len(s.calls)==before


def test_offline_lock_prevents_parallel_operation_and_real_owner_lock_prevents_copy(worker):
    import fcntl
    state,w,s=worker
    plan=w.plan('backup','backup-request-00001')
    with w.exclusive():
        with pytest.raises(MaintenanceError,match='curso'):
            w.apply('backup','backup-request-00001',expected_plan=plan['plan_token'])
    with (state.data/'orchestrator.lock').open('r+') as owner:
        fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
        result=w.apply('backup','backup-request-00001',expected_plan=plan['plan_token'])
        assert result['outcome']=='unconfirmed' and s.active and not list(w.backup_root.iterdir())


def test_stopped_unit_without_controlgroup_can_backup_without_start(worker):
    _,w,s=worker;s.active=False;original=w.run
    w.run=lambda args:original(args).replace('ControlGroup=/system.slice/aiorchestrator.service','ControlGroup=')
    assert apply(w)['outcome']=='verified' and not s.active


def adapter(worker,rid='backup-request-00001',recovery=None):
    from types import SimpleNamespace
    from orchestrator.offline_maintenance import OfflineLifecycle
    state,w,s=worker
    profile=state.tmp/'maintenance.json';profile.write_text(json.dumps(w.profile));profile.chmod(0o600)
    base=SimpleNamespace(cfg=SimpleNamespace(machine_id='central',authority_id='authority',local_config=str(state.config),bindings=[]),
        local=SimpleNamespace(data_dir=state.data),path=state.config,config_sha='a'*64,local_config_sha='b'*64,
        refresh=lambda:None,release_info=lambda path:{'path':'/opt/aio','sha':'c'*40})
    return OfflineLifecycle(str(state.config),profile_path=str(profile),scope='system',request_id=rid,
                            recovery=recovery,base=base,run=s,cgroup=w.cgroup)


def test_common_adapter_plan_and_apply_returns_separate_backup_outcome(worker):
    a=adapter(worker);plan=a.plan('offline_backup')
    assert plan['dry_run'] and not plan['applied'] and plan['component']=='offline_maintenance'
    assert a.local.data_dir==a.state and a.state!=a.worker.data
    result=a.execute('offline_backup',expected_sha='c'*40,expected_plan=plan['plan_token'],apply=True)
    assert result['verified'] and result['component_status']['outcome']=='verified'


def test_common_adapter_recovery_finds_original_through_previous_review(worker):
    _,w,s=worker;s.fail_start=True
    a=adapter(worker);plan=a.plan('offline_backup');result=a.execute('offline_backup',expected_plan=plan['plan_token'],apply=True)
    assert not result['verified'] and result['recovery_required']
    s.fail_start=False
    recovery={'id':'review-request-0001','action':'review','ancestors':[{'id':'backup-request-00001','action':'offline_backup'}]}
    r=adapter(worker,'review-request-0002',recovery)
    plan=r.plan('review');result=r.execute('review',expected_plan=plan['plan_token'],apply=True)
    assert result['verified'] and s.active and len([c for c in s.calls if 'stop' in c])==1
