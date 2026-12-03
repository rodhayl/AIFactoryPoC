import json
from copy import deepcopy
from types import SimpleNamespace
import pytest
from orchestrator.remote_admin import handle, SCHEMA
from orchestrator.remote_admin_ssh import SSHTransport
from orchestrator.remote_machines import RemoteMachineError
from test_remote_admin_ssh import admin, profile, resolver, prepare, apply
from test_remote_preparation import preparation


def prep_setup(admin):
    p=admin.manager.cfg.remote_admin['machine'];p['actions'] += ['prepare_release'];p['release_config']='/srv/release.json'
    original=admin.transport.call
    def call(profile,request):
        value=original(profile,request)
        value.update(component='release_preparation',dependency_installs=request['action']=='prepare_release',
                     bindings=[],diagnostics=[],progress=[],observed={'preparation_status':'requirements_checked'})
        return value
    admin.transport.call=call
    with admin.store.connect() as c:
        m=admin.store.machine('machine',c);m['status']='ready';admin.store.put(m,c)
    return p


def test_prepare_release_does_not_pause_running_machine_and_sha_is_bound(admin):
    prep_setup(admin)
    rec=admin.prepare('machine','prepare_release',admin.manager.get_machine('machine')['revision'],'release-request-0001','owner',release_sha='a'*40)
    assert rec['phase']=='prepared' and rec['release_sha']=='a'*40
    assert apply(admin,rec)['phase']=='applied'
    assert admin.manager.get_machine('machine')['status']=='ready'
    assert all(r['release_sha']=='a'*40 and r['release_config']=='/srv/release.json' for r in admin.transport.calls)
    with pytest.raises(RemoteMachineError):
        admin.prepare('machine','prepare_release',admin.manager.get_machine('machine')['revision'],rec['id'],'owner',release_sha='c'*40)


def test_release_recovery_keeps_selected_sha_and_uses_same_component(admin):
    prep_setup(admin)
    rec=admin.prepare('machine','prepare_release',admin.manager.get_machine('machine')['revision'],'release-request-0001','owner',release_sha='a'*40)
    admin.transport.fail=True
    assert apply(admin,rec)['phase']=='uncertain'
    admin.transport.fail=False; admin.transport.pending='prepare_release'
    recovery=prepare(admin,'review',key='release-recovery-001')
    assert recovery['release_sha']=='a'*40 and recovery['phase']=='prepared'
    assert apply(admin,recovery)['phase']=='applied'
    assert admin.manager.get_machine('machine')['status']=='ready'


@pytest.mark.parametrize('before,code', [(True,'bootstrap_python'),(False,'uncertain')])
def test_bootstrap_no_effect_errors_are_correlated_and_after_handler_is_uncertain(tmp_path,before,code):
    p=profile(tmp_path,actions=['prepare_release','review'],release_config='/srv/release.json')
    req={'schema':SCHEMA,'request_id':'release-request-0001','action':'prepare_release','release_config':p['release_config']}
    calls=[]
    def runner(argv,**kw):
        calls.append((argv,kw));return SimpleNamespace(returncode=1,stdout=json.dumps({**req,'error':'BOOTSTRAP_PYTHON_REQUIRED','before_handler':before,'message':'PRIVATE'}).encode())
    with pytest.raises(RemoteMachineError) as exc:SSHTransport(runner,resolver=resolver).call(p,req)
    assert exc.value.code==code and 'PRIVATE' not in str(exc.value)
    assert calls[0][1]['timeout']==900 and '-I' in calls[0][0][-1]
    assert json.loads(calls[0][1]['input'])['request']==req


def test_release_protocol_once_and_recovery_share_real_preparer(preparation,monkeypatch):
    import orchestrator.remote_preparation as module
    preparer,runner,_,_=preparation
    factory=module.ReleasePreparation
    monkeypatch.setattr(module,'ReleasePreparation',lambda config,**kw:factory(config,runner=runner,**kw))
    req={'schema':SCHEMA,'request_id':'release-request-0001','machine_id':'vm','authority_id':'central',
         'config':str(preparer.path.parent/'not-yet-bridge.json'),'scope':'user','action':'prepare_release',
         'release_config':str(preparer.path),'release_sha':preparer.sha,'release':'/not-installed','apply':False}
    plan=handle(req)['result'];request={**req,'apply':True,'expected_sha':plan['release']['sha'],'expected_plan':plan['plan_token']}
    result=handle(request)
    assert result['result']['verified'] and result['result']['observed']['preparation_status']=='prepared'
    calls=len(runner.calls);assert handle(request)==result and len(runner.calls)==calls
