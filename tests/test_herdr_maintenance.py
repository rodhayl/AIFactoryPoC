import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_remote_lifecycle import machine as bridge_machine
from orchestrator.herdr_maintenance import HerdrMaintenance, artifact_url
from orchestrator.remote_bridge import RemoteBridgeError


def sha(value): return hashlib.sha256(value).hexdigest()


@pytest.fixture
def runtime(bridge_machine):
    m = bridge_machine
    m.local.herdr_bin = str(m.tmp / 'herdr/bin/herdr')
    m.local.herdr_socket = str(m.tmp / 'herdr/socket')
    Path(m.local.herdr_bin).parent.mkdir(parents=True)
    Path(m.local.herdr_bin).write_bytes(b'old-binary')
    Path(m.local.herdr_bin).chmod(0o700)
    unit = m.tmp / 'units/herdr-managed.service'; unit.parent.mkdir(exist_ok=True)
    unit.write_text('[Unit]\nDescription=Herdr\n[Service]\nExecStart=' + m.local.herdr_bin + ' --session managed server\nEnvironment=HERDR_SOCKET_PATH=' + m.local.herdr_socket + '\n')
    p = {'schema': 'aiorchestrator-herdr-maintenance/1', 'machine_id': 'vm1', 'authority_id': 'central',
         'owner_uid': __import__('os').getuid(), 'scope': 'user', 'binary': m.local.herdr_bin,
         'socket': m.local.herdr_socket, 'unit': str(unit), 'unit_sha256': sha(unit.read_bytes()),
         'session': 'managed', 'method': 'direct', 'affected_projects': ['demo'],
         'asset': {'url': 'https://github.com/herdrdev/herdr/releases/download/v1.2.0/herdr-linux-x86_64',
                   'sha256': sha(b'new-binary'), 'version': '1.2.0'}}
    pp = m.tmp / 'herdr-profile.json'; pp.write_text(json.dumps(p)); pp.chmod(0o600)
    r = SimpleNamespace(m=m, profile=pp, unit=unit, calls=[], state='active', downloads=[], fail_start=False,
                        fail_after_start=False, agent_status='idle', native='thread1', extra=False,
                        malformed=False, server_version='1.1.0')
    def runner(argv, env):
        r.calls.append(argv)
        assert env['HERDR_SOCKET_PATH'] == m.local.herdr_socket
        if argv[0] == 'systemctl':
            op = argv[2]
            if op == 'show':
                return 0, f'LoadState={"loaded" if unit.exists() else "not-found"}\nActiveState={r.state}\nFragmentPath={unit if unit.exists() else ""}\n'
            if op == 'stop': r.state = 'inactive'
            if op == 'start':
                if r.fail_start: r.fail_start = False; return 1, 'secret diagnostic'
                r.state = 'active'
                if r.fail_after_start:
                    r.fail_after_start = False; raise RemoteBridgeError('timeout', 'UNCERTAIN')
            return 0, ''
        assert Path(argv[0]).is_file()
        if argv[1:] == ['--version']:
            return 0, 'herdr ' + ('1.2.0' if Path(argv[0]).read_bytes() == b'new-binary' else '1.1.0')
        if argv[1:] == ['--help']: return 0, 'server status agent --session'
        if r.malformed: return 0, 'invalid private raw content'
        if argv[1:3] == ['--session', 'managed']: argv = [argv[0], *argv[3:]]
        if argv[1:] == ['status', 'server', '--json']:
            if r.state != 'active': return 1, 'server not started'
            return 0, json.dumps({'status': 'running', 'running': True, 'version': r.server_version, 'socket': m.local.herdr_socket, 'session': 'managed', 'secret': 'NEVER DISPLAY'})
        if argv[1:] == ['agent', 'list']:
            values = [{'name': 'existing', 'pane_id': 'p1', 'terminal_id': 't1', 'workspace_id': 'w1',
                       'agent_status': r.agent_status, 'agent_session': {'value': r.native}, 'prompt': 'NEVER DISPLAY'}]
            if r.extra: values.append({'name': 'some-other-user-agent', 'agent_status': 'idle'})
            return 0, json.dumps({'result': {'agents': values}})
        raise AssertionError(argv)
    def fetch(url): r.downloads.append(url); return b'new-binary'
    r.new = lambda: HerdrMaintenance(m.config, profile_path=pp, base=m.lifecycle(), runner=runner, fetch=fetch)
    r.apply = lambda action: apply(r, action)
    return r


def apply(r, action):
    lc = r.new()
    plan = lc.execute(action, release=r.m.tmp / 'release1')
    return lc.execute(action, release=r.m.tmp / 'release1', expected_sha='1' * 40,
                      expected_plan=plan['plan_token'], apply=True)


def test_status_distinguishes_cli_server_and_omits_private_output(runtime):
    r = runtime; r.server_version = '1.0.0'
    result = r.new().plan('herdr_status', release=r.m.tmp / 'release1')
    assert result['component_status']['cli_version'] == '1.1.0'
    assert result['component_status']['server_version'] == '1.0.0'
    assert 'NEVER DISPLAY' not in str(result) and not r.downloads
    assert not r.new().state.exists()
    assert all(x[2] == 'show' for x in r.calls if x[0] == 'systemctl')


def test_unknown_runtime_does_not_claim_healthy_or_stop(runtime):
    r = runtime; r.malformed = True
    result = r.new().plan('herdr_status', release=r.m.tmp / 'release1')
    assert result['component_status']['runtime_status'] == 'unknown'
    with pytest.raises(ValueError): r.apply('herdr_stop')
    assert r.state == 'active' and not r.new().state.exists()


@pytest.mark.parametrize('case', ['busy', 'foreign', 'changed_thread'])
def test_shared_runtime_busy_or_unbound_agent_prevents_stop(runtime, case):
    r = runtime
    if case == 'busy': r.agent_status = 'working'
    if case == 'foreign': r.extra = True
    if case == 'changed_thread': r.native = 'different-thread'
    with pytest.raises(RemoteBridgeError): r.apply('herdr_stop')
    assert r.state == 'active' and not [x for x in r.calls if x[0] == 'systemctl' and x[2] == 'stop']


def test_update_and_rollback_binary_do_not_restart_shared_server(runtime):
    r = runtime; result = r.apply('herdr_update')
    assert result['verified'] and Path(r.m.local.herdr_bin).read_bytes() == b'new-binary'
    assert result['component_status']['cli_version'] == '1.2.0' and result['component_status']['server_version'] == '1.1.0'
    assert r.apply('herdr_rollback')['verified']
    assert Path(r.m.local.herdr_bin).read_bytes() == b'old-binary'
    assert not [x for x in r.calls if x[0] == 'systemctl' and x[2] != 'show']
    assert len(r.downloads) == 1


def test_restart_lost_start_response_reconciles_without_second_stop_or_start(runtime):
    r = runtime; r.fail_after_start = True
    with pytest.raises(RemoteBridgeError): r.apply('herdr_restart')
    assert r.new().ledger['phase'] == 'prepared' and r.state == 'active'
    assert r.apply('review')['verified']
    assert len([x for x in r.calls if x[0] == 'systemctl' and x[2] == 'stop']) == 1
    assert len([x for x in r.calls if x[0] == 'systemctl' and x[2] == 'start']) == 1


def test_restart_missing_identity_stays_pending_without_creating_agent(runtime):
    r = runtime
    old_runner = r.new().runner
    def runner(argv, env):
        result = old_runner(argv, env)
        if argv[:3] == ['systemctl', '--user', 'start']: r.native = 'lost'
        return result
    r.new = lambda: HerdrMaintenance(r.m.config, profile_path=r.profile, base=r.m.lifecycle(), runner=runner, fetch=lambda _: b'new-binary')
    with pytest.raises(RemoteBridgeError): r.apply('herdr_restart')
    assert r.new().ledger['step'] == 'verify_runtime'
    r.native = 'thread1'
    assert r.apply('review')['verified']
    assert len([x for x in r.calls if x[0] == 'systemctl' and x[2] == 'start']) == 1
    assert not [x for x in r.calls if 'prompt' in x or x[1:3] == ['agent', 'start']]


def test_profile_or_binary_change_invalidates_confirmation(runtime):
    r = runtime; lc = r.new(); plan = lc.plan('herdr_update', release=r.m.tmp / 'release1')
    Path(r.m.local.herdr_bin).write_bytes(b'external-update')
    with pytest.raises(RemoteBridgeError): lc.execute('herdr_update', release=r.m.tmp / 'release1', expected_sha='1'*40, expected_plan=plan['plan_token'], apply=True)
    assert not r.downloads


def test_bad_artifact_hash_is_retained_pending_without_replacing_binary(runtime):
    r = runtime; p = json.loads(r.profile.read_text()); p['asset']['sha256'] = 'a'*64; r.profile.write_text(json.dumps(p))
    with pytest.raises(RemoteBridgeError): r.apply('herdr_update')
    assert Path(r.m.local.herdr_bin).read_bytes() == b'old-binary'
    assert r.new().ledger['phase'] == 'prepared'


def test_package_manager_binary_never_runs_generic_self_update(runtime):
    r = runtime; p = json.loads(r.profile.read_text()); p['method'] = 'nix'; r.profile.write_text(json.dumps(p))
    with pytest.raises(RemoteBridgeError): r.apply('herdr_update')
    assert not r.downloads and not r.new().state.exists()


def test_install_prepares_owned_service_without_starting_agents(runtime):
    r = runtime; Path(r.m.local.herdr_bin).unlink(); r.unit.unlink(); r.state = 'inactive'
    result = r.apply('herdr_install')
    assert result['verified'] and r.unit.exists() and r.state == 'inactive'
    assert b'--session managed server' in r.unit.read_bytes()
    assert not [x for x in r.calls if x[0] == 'systemctl' and x[2] == 'start']


@pytest.mark.parametrize('url', ['http://github.com/herdrdev/herdr/releases/download/v1.2.0/herdr-linux-x86_64',
    'https://evil.example/herdr', 'https://github.com/herdrdev/herdr/releases/latest/download/herdr-linux-x86_64',
    'https://github.com/attacker/herdr/releases/download/v1.2.0/herdr-linux-x86_64'])
def test_artifact_source_must_be_pinned_official_linux_binary(url):
    with pytest.raises(RemoteBridgeError): artifact_url(url)


def test_matching_unit_hash_does_not_authorize_a_different_runtime(runtime):
    r = runtime
    r.unit.write_text(r.unit.read_text().replace(' --session managed server', ' --session different server'))
    p = json.loads(r.profile.read_text()); p['unit_sha256'] = sha(r.unit.read_bytes()); r.profile.write_text(json.dumps(p))
    with pytest.raises(RemoteBridgeError): r.apply('herdr_stop')
    assert r.state == 'active'


def test_rollback_rejects_new_package_manager_ownership(runtime):
    r = runtime; r.apply('herdr_update')
    p = json.loads(r.profile.read_text()); p['method'] = 'mise'; r.profile.write_text(json.dumps(p))
    with pytest.raises(RemoteBridgeError): r.apply('herdr_rollback')
    assert Path(r.m.local.herdr_bin).read_bytes() == b'new-binary'


def test_foreign_unloaded_unit_is_never_adopted(runtime):
    r = runtime; p = json.loads(r.profile.read_text()); p.pop('unit_sha256'); r.profile.write_text(json.dumps(p))
    original = r.new().runner
    def runner(argv, env):
        if argv[:3] == ['systemctl', '--user', 'show']:
            return 0, 'LoadState=not-found\nActiveState=inactive\nFragmentPath=\n'
        return original(argv, env)
    lc = HerdrMaintenance(r.m.config, profile_path=r.profile, base=r.m.lifecycle(), runner=runner)
    before = r.unit.read_bytes()
    with pytest.raises(RemoteBridgeError): lc.plan('herdr_install', release=r.m.tmp / 'release1')
    assert r.unit.read_bytes() == before and not lc.state.exists()


def request_for(r, action, rid='a'*24):
    return {'schema': 'aiorchestrator-remote-admin/1', 'request_id': rid, 'machine_id': 'vm1',
            'authority_id': 'central', 'config': str(r.m.config), 'scope': 'user', 'action': action,
            'release': str(r.m.tmp/'release1'), 'apply': False, 'component_config': str(r.profile)}


def test_existing_ssh_protocol_applies_once_and_recovers_lost_herdr_reply(runtime, monkeypatch):
    from orchestrator.remote_admin import handle
    r = runtime; monkeypatch.setattr('orchestrator.herdr_maintenance.HerdrMaintenance', lambda *a, **kw: r.new())
    request = request_for(r, 'herdr_update')
    plan = handle(request)['result']
    applied = {**request, 'apply': True, 'expected_sha': plan['release']['sha'], 'expected_plan': plan['plan_token']}
    first = handle(applied)
    assert handle(applied) == first and len(r.downloads) == 1
    review = request_for(r, 'review', 'b'*24)
    review['recovery'] = {'id': request['request_id'], 'action': request['action'], 'expected_sha': plan['release']['sha'], 'expected_plan': plan['plan_token']}
    rp = handle(review)['result']
    result = handle({**review, 'apply': True, 'expected_sha': rp['release']['sha'], 'expected_plan': rp['plan_token']})
    assert result['result']['verified'] and len(r.downloads) == 1
    with pytest.raises(RemoteBridgeError): handle(applied)


def test_unreceived_herdr_operation_can_be_fenced_without_starting_runtime(runtime, monkeypatch):
    from orchestrator.remote_admin import handle
    r = runtime; monkeypatch.setattr('orchestrator.herdr_maintenance.HerdrMaintenance', lambda *a, **kw: r.new())
    request = request_for(r, 'herdr_restart')
    plan = handle(request)['result']
    review = request_for(r, 'review', 'b'*24)
    review['recovery'] = {'id': request['request_id'], 'action': request['action'], 'expected_sha': plan['release']['sha'], 'expected_plan': plan['plan_token']}
    rp = handle(review)['result']; assert rp['recovery_no_effect']
    done = handle({**review, 'apply': True, 'expected_sha': rp['release']['sha'], 'expected_plan': rp['plan_token']})
    assert done['result']['verified'] and not [x for x in r.calls if x[0]=='systemctl' and x[2] in ('stop','start')]
    with pytest.raises(RemoteBridgeError): handle({**request, 'apply': True, 'expected_sha': plan['release']['sha'], 'expected_plan': plan['plan_token']})


@pytest.mark.parametrize('field', ['session', 'config', 'local_config'])
def test_pending_recovery_cannot_switch_runtime_contract(runtime, field):
    r = runtime; r.fail_after_start = True
    with pytest.raises(RemoteBridgeError): r.apply('herdr_restart')
    calls = len(r.calls)
    if field == 'session':
        p = json.loads(r.profile.read_text()); p['session'] = 'another'; r.profile.write_text(json.dumps(p))
    else:
        p = r.m.config if field == 'config' else Path(r.new().cfg.local_config)
        p.write_bytes(p.read_bytes() + b' ')
    with pytest.raises(RemoteBridgeError, match='contrato Herdr'):
        r.new()
    assert len(r.calls) == calls
