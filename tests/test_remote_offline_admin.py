import json
from copy import deepcopy
import pytest
from orchestrator.remote_admin import handle, SCHEMA
from orchestrator.remote_machines import RemoteMachineError
from test_remote_admin_ssh import admin, prepare, apply
from test_offline_maintenance import worker, adapter
from test_backup import state


def offline_setup(admin, *, complete=True, outcome='verified'):
    p=admin.manager.cfg.remote_admin['machine'];p['actions'] += ['offline_backup','offline_verify','offline_restore_test'];p['maintenance_config']='/srv/offline.json'
    original=admin.transport.call
    def call(profile,request):
        result=original(profile,request)
        result.update(component='offline_maintenance',component_status={'action':'backup',
            'phase':'completed' if request['apply'] and complete else 'uncertain' if request['apply'] else 'planned',
            'outcome':outcome if request['apply'] else None,'service_state':'active','file_count':4 if outcome=='verified' else None,
            'recovery_required':not complete,'error':'PRIVATE MUST NOT DISPLAY','service':{'ExecStart':'SECRET'}},
            verified=request['apply'] and complete)
        return result
    admin.transport.call=call


def test_offline_failed_backup_is_not_rendered_as_success_and_raw_fields_stripped(admin):
    offline_setup(admin,outcome='unconfirmed')
    rec=apply(admin,prepare(admin,'offline_backup'))
    assert rec['phase']=='applied' and rec['result']['component_status']['outcome']=='unconfirmed'
    assert rec['result']['component_status']['file_count'] is None
    assert 'PRIVATE' not in str(rec) and 'SECRET' not in str(rec)


def test_offline_partial_result_stays_uncertain_and_retains_outcome(admin):
    offline_setup(admin,complete=False,outcome='unconfirmed')
    rec=apply(admin,prepare(admin,'offline_backup'))
    assert rec['phase']=='uncertain' and rec['result']['component_status']['recovery_required']
    assert rec['result']['component_status']['outcome']=='unconfirmed'
    with pytest.raises(RemoteMachineError):apply(admin,rec)


def test_backup_id_is_recorded_and_recovery_inherits_it(admin):
    offline_setup(admin)
    rec=admin.prepare('machine','offline_verify',admin.manager.get_machine('machine')['revision'],'verify-request-00001','owner',backup_id='backup-request-00001')
    assert rec['backup_id']=='backup-request-00001'
    admin.transport.fail=True
    assert apply(admin,rec)['phase']=='uncertain'
    admin.transport.fail=False
    recovery=prepare(admin,'review',key='review-request-00001')
    assert recovery['backup_id']=='backup-request-00001'
    assert admin.transport.calls[-1]['maintenance_config']=='/srv/offline.json'


def test_offline_common_protocol_lost_reply_and_review_never_repeats_backup(worker,monkeypatch):
    import orchestrator.offline_maintenance as module
    _,w,system=worker
    a=adapter(worker);original=module.OfflineLifecycle
    def factory(config,**kw):
        return original(config,**kw,base=a.base,run=system,cgroup=w.cgroup)
    monkeypatch.setattr(module,'OfflineLifecycle',factory)
    request={'schema':SCHEMA,'request_id':'backup-request-00001','machine_id':'central','authority_id':'authority',
        'config':str(a.path),'scope':'system','action':'offline_backup','release':'/opt/aio','apply':False,
        'maintenance_config':str(a.profile_path)}
    plan=handle(request)['result'];effect={**request,'apply':True,'expected_sha':'c'*40,'expected_plan':plan['plan_token']}
    result=handle(effect);calls=len(system.calls)
    assert result['result']['verified'] and result['result']['component_status']['outcome']=='verified'
    assert handle(effect)==result and len(system.calls)==calls
    recovery={**request,'request_id':'review-request-00001','action':'review','recovery':{'id':request['request_id'],
       'action':'offline_backup','expected_sha':'c'*40,'expected_plan':plan['plan_token']}}
    plan2=handle(recovery)['result']
    reconciled=handle({**recovery,'apply':True,'expected_sha':'c'*40,'expected_plan':plan2['plan_token']})
    assert reconciled['result']['verified'] and len([x for x in system.calls if 'stop' in x])==1
    assert len(list(w.backup_root.iterdir()))==1
