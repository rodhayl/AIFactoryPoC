import json
import subprocess
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest

from orchestrator.remote_admin import handle, SCHEMA
from orchestrator.remote_admin_ssh import profiles, SSHTransport, RemoteAdmin
from orchestrator.remote_machines import RemoteMachineError, RemoteMachineManager
from test_remote_machines import register
from test_orchestrator import env  # noqa: F401
from test_remote_web_service import setup
from test_remote_web import fields, Forms
from test_workspace import HDR

def resolver(*args,**kwargs):
    return [(2,1,6,'',('100.64.1.2',22))]


def profile(tmp_path, **changes):
    hosts = tmp_path / 'known_hosts'; hosts.write_text('synthetic public host key fixture\n')
    return profiles([{'machine_id': 'machine', 'address': 'worker.tail123.ts.net', 'user': 'agent',
        'checkout': '/srv/aio', 'config': '/srv/config/bridge.json', 'known_hosts': str(hosts),
        'actions': ['install', 'review', 'update', 'rollback', 'uninstall'], 'update_release': '/srv/aio-next', **changes}])['machine']


class Remote:
    def __init__(self):
        self.calls = []; self.fail = False; self.wrong = None; self.pending = None
    def call(self, p, r):
        self.calls.append(deepcopy(r))
        if self.fail: raise RemoteMachineError('uncertain', 'Do not render sensitive stderr')
        result = {'machine_id': r['machine_id'], 'authority_id': r['authority_id'], 'scope': p['scope'],
            'action': r['action'], 'release': {'path': p['update_release'] if r['action'] == 'update' else p['checkout'],
                'sha': 'a'*40, 'python': 'Python 3.12.11'}, 'plan_token': 'b'*64,
            'bindings': [{'project_id': 'demo', 'agent_id': 'worker', 'thread_id': 'thread-1',
                          'backend': 'control', 'operations': ['status','results'], 'dispatch_enabled': False}],
            'unit': '/home/sample/.config/systemd/user/aiorchestrator-bridge-machine.service',
            'network_changes': False, 'dependency_installs': False, 'credential_creation': False,
            'pending_action': self.pending, 'dry_run': not r['apply'], 'applied': r['apply'], 'verified': r['apply'],
            'recovery_of':(r.get('recovery') or {}).get('id')}
        if self.wrong: result.update(self.wrong)
        return result


@pytest.fixture
def admin(tmp_path):
    cfg = SimpleNamespace(data_dir=tmp_path/'data', public_origin='https://hub.tail123.ts.net:9443',
                          remote_admin={'machine': profile(tmp_path)})
    m = RemoteMachineManager(cfg); register(m)
    m.admin.transport = Remote()
    return m.admin


def prepare(a, action='install', key='plan-request-key-000001'):
    return a.prepare('machine', action, a.manager.get_machine('machine')['revision'], key, 'owner')


def apply(a, rec):
    return a.apply('machine', rec['id'], rec['plan']['release']['sha'], rec['plan']['plan_token'], 'owner')


@pytest.mark.parametrize('change', [
    {'address':'example.org'}, {'user':'agent -oProxyCommand=bad'}, {'checkout':'/srv/aio;bad'},
    {'config':'/srv/../other'}, {'actions':['install']}, {'actions':['shell','review']},
    {'scope':'sudo'}, {'port':True}, {'extra':'ignored-is-dangerous'}])
def test_profiles_reject_expansion(tmp_path, change):
    with pytest.raises(RemoteMachineError): profile(tmp_path, **change)


def test_get_records_and_configuration_never_use_ssh(admin):
    assert admin.configured('machine') and admin.records('machine') == []
    assert admin.transport.calls == []


def test_prepare_apply_repeat_are_distinct_and_idempotent(admin):
    r = prepare(admin)
    assert r['phase'] == 'prepared' and not admin.transport.calls[0]['apply']
    assert prepare(admin) == r and len(admin.transport.calls) == 1
    done = apply(admin,r)
    assert done['phase'] == 'applied' and len(admin.transport.calls) == 2
    assert apply(admin,r) == done and len(admin.transport.calls) == 2
    assert admin.records('machine')[0] == done


@pytest.mark.parametrize('wrong', [
    {'machine_id':'other'}, {'authority_id':'other'}, {'action':'uninstall'}, {'scope':'system'},
    {'network_changes': True}, {'dry_run': False}, {'plan_token':'bad'},
    {'bindings':[{'project_id':'other','agent_id':'worker','thread_id':'thread'}]},
    {'release':{'path':'/other','sha':'a'*40}},
])
def test_wrong_plan_never_reaches_apply(admin, wrong):
    admin.transport.wrong = wrong
    r = prepare(admin)
    assert r['phase'] == 'failed' and len(admin.transport.calls) == 1
    with pytest.raises(RemoteMachineError): admin.apply('machine', r['id'], 'a'*40, 'b'*64, 'owner')
    assert len(admin.transport.calls) == 1


def test_stale_machine_or_profile_rejects_apply_without_ssh(admin):
    r = prepare(admin)
    admin.manager.cfg.remote_admin['machine']['user'] = 'other'
    with pytest.raises(RemoteMachineError): apply(admin,r)
    assert len(admin.transport.calls) == 1


def test_wrong_confirmation_and_owner_do_not_apply(admin):
    r = prepare(admin)
    for sha, token, by in [('c'*40,'b'*64,'owner'), ('a'*40,'c'*64,'owner'), ('a'*40,'b'*64,'other')]:
        with pytest.raises(RemoteMachineError): admin.apply('machine',r['id'],sha,token,by)
    assert len(admin.transport.calls) == 1


def test_lost_apply_remains_uncertain_without_retry_and_review_reconciles(admin):
    r = prepare(admin); admin.transport.fail = True
    assert apply(admin,r)['phase'] == 'uncertain'
    assert 'sensitive stderr' not in json.dumps(admin.records('machine'))
    with pytest.raises(RemoteMachineError): apply(admin,r)
    with pytest.raises(RemoteMachineError): prepare(admin,key='new-request-key-000001')
    assert len(admin.transport.calls) == 2
    admin.transport.fail = False; admin.transport.pending = 'install'
    review = prepare(admin,'review','review-request-key-001')
    assert review['phase'] == 'prepared' and len(admin.transport.calls) == 3
    assert apply(admin,review)['phase'] == 'applied'
    assert admin.records('machine')[1]['phase'] == 'reconciled'


def test_review_does_not_expand_allowed_actions(admin):
    admin.manager.cfg.remote_admin['machine']['actions'] = ['review']
    admin.transport.pending = 'uninstall'
    assert prepare(admin,'review')['phase'] == 'failed'
    assert len(admin.transport.calls) == 1


def test_concurrent_apply_calls_only_one_ssh(admin):
    r = prepare(admin)
    def attempt(_):
        try: return apply(admin,r)['phase']
        except RemoteMachineError: return 'blocked'
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt,[1,2]))
    assert 'applied' in outcomes and len(admin.transport.calls) == 2


def test_prepare_ready_machine_requires_pause(admin):
    with admin.store.connect() as c:
        m=admin.store.machine('machine',c);m['status']='ready';admin.store.put(m,c)
    with pytest.raises(RemoteMachineError): prepare(admin)
    assert not admin.transport.calls


def test_unresolved_maintenance_blocks_resuming_dispatch(admin):
    r=prepare(admin);admin.transport.fail=True;apply(admin,r)
    with admin.store.connect() as c:
        m=admin.store.machine('machine',c);m['status']='paused';m['capabilities']={'demo':{}};admin.store.put(m,c)
    with pytest.raises(RemoteMachineError,match='mantenimiento'):
        admin.manager.action('machine','resume',m['revision'],'resume-request-000001','owner')


def test_ssh_uses_existing_host_and_fixed_quoted_command(tmp_path):
    p=profile(tmp_path); calls=[]
    req={'schema':SCHEMA,'request_id':'ssh-request-key-001'}
    def runner(argv,**kw):
        calls.append((argv,kw))
        return SimpleNamespace(returncode=0,stdout=json.dumps({**req,'result':{}}).encode())
    assert SSHTransport(runner,resolver=resolver).call(p,req)=={}
    argv,kw=calls[0]
    for item in ['StrictHostKeyChecking=yes','BatchMode=yes','ForwardAgent=no','UpdateHostKeys=no','ProxyCommand=none','ProxyJump=none']:
        assert item in argv
    assert argv[0]=='/usr/bin/ssh' and argv[1:3]==['-F','/dev/null'] and not kw.get('shell')
    assert argv[-2]==p['address'] and argv[-1]=='cd -- /srv/aio && if [ -e /srv/aio/.aio-install.json ] || [ -L /srv/aio/.aio-install.json ]; then exec /srv/aio/python.sh -m orchestrator.remote_admin; else exec /srv/aio/.venv/bin/python -m orchestrator.remote_admin; fi'
    assert json.loads(kw['input'])==req


@pytest.mark.parametrize('kind',['timeout','exit','wrong-id','oversize'])
def test_ssh_failure_has_no_retry_or_stderr_leak(tmp_path,kind):
    calls=[];p=profile(tmp_path);req={'schema':SCHEMA,'request_id':'ssh-request-key-001'}
    def runner(argv,**kw):
        calls.append(argv)
        if kind=='timeout':raise subprocess.TimeoutExpired(argv,180,output=b'secret',stderr=b'secret')
        value={**req,'result':{}}
        if kind=='wrong-id':value['request_id']='other'
        out=json.dumps(value).encode() if kind!='oversize' else b'x'*65537
        return SimpleNamespace(returncode=1 if kind=='exit' else 0,stdout=out,stderr=b'secret')
    with pytest.raises(RemoteMachineError) as exc: SSHTransport(runner,resolver=resolver).call(p,req)
    assert len(calls)==1 and 'secret' not in str(exc.value)


def test_missing_known_host_file_blocks_before_ssh(tmp_path):
    p=profile(tmp_path);p['known_hosts']=str(tmp_path/'absent')
    with pytest.raises(RemoteMachineError): SSHTransport(lambda *a,**k:pytest.fail('must not connect')).call(p,{})


def test_public_dns_and_changed_host_identity_fail_closed(admin,tmp_path):
    p=profile(tmp_path)
    public=lambda *a,**k:[(2,1,6,'',('8.8.8.8',22))]
    with pytest.raises(RemoteMachineError):
        SSHTransport(lambda *a,**k:pytest.fail('must not connect'),resolver=public).call(p,{})
    r=prepare(admin)
    from pathlib import Path
    Path(admin.configured('machine')['known_hosts']).write_text('different public key\n')
    with pytest.raises(RemoteMachineError):apply(admin,r)
    assert len(admin.transport.calls)==1


def test_target_adapter_checks_identity_before_lifecycle(tmp_path):
    calls=[]
    class Local:
        def __init__(self,*a,**k):
            self.cfg=SimpleNamespace(machine_id='machine',authority_id='authority');self.state=tmp_path;self.ledger=None
            self.local=SimpleNamespace(data_dir=tmp_path/'data');self.path=tmp_path/'bridge.json'
        def plan(self,*a,**k):calls.append((a,k));return {'synthetic':True,'plan_token':'b'*64}
        def execute(self,*a,**k):calls.append((a,k));return {'synthetic':True}
    req={'schema':SCHEMA,'request_id':'target-request-key-001','machine_id':'wrong','authority_id':'authority',
         'config':'/srv/bridge.json','action':'install','apply':False}
    with pytest.raises(ValueError):handle(req,Local)
    assert not calls
    req['machine_id']='machine'
    assert handle(req,Local)['result']['synthetic'] is True and calls[0][0]==('install',)


def test_http_gui_has_real_plan_apply_flow_and_readonly_get(env,tmp_path):
    c,m,bridge,dispatcher=setup(env)
    p=profile(tmp_path,address='linux.tailtest.ts.net')
    m.cfg=replace(env.cfg,remote_admin={'linux':p});m.admin.transport=Remote()
    # Match configured fixture agent without weakening production scope checks.
    original=m.admin.transport.call
    def call(p,r):
        result=original(p,r);result['bindings'][0]['agent_id']='a1';return result
    m.admin.transport.call=call
    before=list(env.db.conn().iterdump())
    page=c.get('/machines/linux',headers=HDR)
    assert 'Consultar plan remoto' in page.text and not m.admin.transport.calls
    form=fields(page,'/maintenance/prepare')
    assert c.post('/machines/linux/maintenance/prepare',data={**form,'action':'install'},headers=HDR).status_code==400
    assert not m.admin.transport.calls
    page=c.post('/machines/linux/maintenance/prepare',data={**form,'action':'install','confirm_ssh':'yes'},headers=HDR)
    assert page.status_code==200 and 'Plan preparado, no aplicado' in page.text
    apply_form=next(f for f in Forms(page.text).forms if f['action'].endswith('/apply'))
    page=c.post(apply_form['action'],data={**apply_form['fields'],'expected_sha':'a'*40,'confirm_ssh':'yes','confirm_effect':'yes'},headers=HDR)
    assert page.status_code==200 and 'Operación verificada' in page.text
    assert len(m.admin.transport.calls)==2 and bridge.calls==[] and not dispatcher.launches
    assert list(env.db.conn().iterdump())==before
    assert c.get(apply_form['action'],headers=HDR).status_code==405



@pytest.mark.parametrize('status', ['dispatching', 'unknown'])
def test_herdr_stop_waits_for_existing_delivery_before_ssh(admin, status):
    admin.manager.cfg.remote_admin['machine']['actions'] += ['herdr_stop']
    admin.manager.cfg.remote_admin['machine']['component_config'] = '/srv/herdr.json'
    with admin.store.connect() as c:
        c.execute('INSERT INTO remote_jobs VALUES(?,?,?,?,?)', ('remote-active', 'machine', 'key1', 'digest', json.dumps({'status': status})))
    with pytest.raises(RemoteMachineError, match='entrega en vuelo'):
        prepare(admin, 'herdr_stop')
    assert not admin.transport.calls


def test_herdr_apply_rechecks_delivery_drain(admin):
    admin.manager.cfg.remote_admin['machine']['actions'] += ['herdr_restart']
    admin.manager.cfg.remote_admin['machine']['component_config'] = '/srv/herdr.json'
    rec = prepare(admin, 'herdr_restart')
    assert rec['phase'] == 'prepared'
    with admin.store.connect() as c:
        c.execute('INSERT INTO remote_jobs VALUES(?,?,?,?,?)', ('remote-active', 'machine', 'key1', 'digest', json.dumps({'status': 'unknown'})))
    with pytest.raises(RemoteMachineError, match='entrega en vuelo'):
        apply(admin, rec)
    assert len(admin.transport.calls) == 1
