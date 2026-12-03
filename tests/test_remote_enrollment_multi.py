"""Multi-destination enrollment with no VM, agents, SSH or systemd effects."""
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import subprocess
import pytest
from orchestrator import remote_bridge as rb
from orchestrator.config import Project, Agent
from test_remote_lifecycle import machine, apply, install


def addition(m, project='other', agent='a2'):
    path = m.tmp / project
    path.mkdir(exist_ok=True)
    m.local.projects[project] = Project(project, project, path, 'herdr')
    m.local.agents[agent] = Agent(agent, agent, 'codex', (), {}, (project,))
    return {'project_id': project, 'agent_id': agent, 'thread_id': 'thread-' + agent, 'backend': 'herdr',
            'herdr_name': 'existing-' + agent, 'pane_id': 'p-' + agent, 'terminal_id': 't-' + agent,
            'workspace_id': 'w-' + agent, 'operations': ['status', 'results'],
            'dispatch_enabled': False, 'handoff_confirmed': False}


def guided(m, monkeypatch):
    m.local.herdr_bin = '/existing/herdr'; m.local.herdr_timeout_s = 5
    seen = []
    class Herdr:
        def agent_get(self, name):
            seen.append(name)
            if name == 'existing':
                return {'pane_id': 'p1', 'terminal_id': 't1', 'workspace_id': 'w1'}
            agent = name.removeprefix('existing-')
            return {'pane_id': 'p-' + agent, 'terminal_id': 't-' + agent, 'workspace_id': 'w-' + agent}
        def conversation_of(self, pane, info):
            return {'id': 'thread1' if pane == 'p1' else 'thread-' + pane.removeprefix('p-')}
    monkeypatch.setattr('orchestrator.config.load', lambda _: m.local)
    monkeypatch.setattr('orchestrator.herdr.Herdr', lambda *a: Herdr())
    return seen


def test_guided_selects_two_projects_and_three_agents_without_writes(machine, monkeypatch):
    m = machine; addition(m); addition(m, 'other', 'a3'); seen = guided(m, monkeypatch)
    original = json.loads(m.initial); original['bindings'] = []
    answers = iter(['1,2,1', '1', 'existing', '1,2', 'existing-a2', 'existing-a3',
                    original['secret_file'], 'no', 'sí', 'sí', 'no'])
    before = m.config.read_bytes()
    proposal = rb.guided_enrollment(original, local_config=str(m.tmp / 'local.toml'), ask=lambda _: next(answers), secret_file_required=True)
    assert [(x['project_id'], x['agent_id']) for x in proposal['bindings']] == [('demo', 'a1'), ('other', 'a2'), ('other', 'a3')]
    assert [x['dispatch_enabled'] for x in proposal['bindings']] == [False, True, False]
    assert seen == ['existing', 'existing-a2', 'existing-a3']
    assert m.config.read_bytes() == before and not m.calls and not (m.tmp / 'state').exists()


def test_guided_add_preserves_existing_permissions_and_key_reference(machine, monkeypatch, capsys):
    m = machine; addition(m); guided(m, monkeypatch)
    original = json.loads(m.initial)
    original['bindings'][0].update(operations=['dispatch', 'status', 'results'], dispatch_enabled=True, handoff_confirmed=True)
    original['secret_env'] = 'ORIGINAL_REFERENCE'
    answers = iter(['1,2', '1', 'existing', '1', 'existing-a2', 'no'])
    proposal = rb.guided_enrollment(original, ask=lambda _: next(answers), preserve_config=True)
    assert proposal['bindings'][0] == original['bindings'][0]
    assert {k: v for k, v in proposal.items() if k != 'bindings'} == {k: v for k, v in original.items() if k != 'bindings'}
    assert len(proposal['bindings']) == 2 and 'x' * 32 not in capsys.readouterr().out


@pytest.mark.parametrize('selection', ['', '0', '9', '1,x', '1,', '-1'])
def test_bad_selection_never_writes(machine, monkeypatch, selection):
    m = machine; guided(m, monkeypatch)
    with pytest.raises(rb.RemoteBridgeError, match='Selección'):
        rb.guided_enrollment(json.loads(m.initial), preserve_config=True, ask=lambda _: selection)
    assert m.config.read_bytes() == m.initial and not m.calls


@pytest.mark.parametrize('change', [{'thread_id': 'new-thread'}, {'herdr_name': 'changed'},
                                    {'dispatch_enabled': True, 'handoff_confirmed': True, 'operations': ['dispatch', 'status', 'results']}])
def test_merge_refuses_replacing_identity_or_grants(machine, change):
    m = machine; raw = json.loads(m.initial); old = raw['bindings'][0]
    with pytest.raises(rb.RemoteBridgeError): rb.merge_bindings(raw, [{**old, **change}])
    assert m.config.read_bytes() == m.initial


def test_plan_for_additions_leaves_active_config_and_services_unchanged(machine):
    m = machine; install(m); row = addition(m); before = m.config.read_bytes(); m.calls.clear()
    plan = m.lifecycle().execute('update', release=m.tmp / 'release1', add_bindings=[row])
    assert len(plan['bindings']) == 2 and plan['configuration_sha256'] != plan['config_sha256']
    assert m.config.read_bytes() == before and not any(c[0] == 'systemctl' and c[2] != 'show' for c in m.calls)


def test_add_same_release_backs_up_original_and_restarts_once_with_all_bindings(machine):
    m = machine; install(m); row = addition(m); before = m.config.read_bytes(); m.calls.clear()
    result = apply(m.lifecycle(), 'update', release=m.tmp / 'release1', expected_sha='1' * 40, add_bindings=[row])
    assert result['applied'] and result['verified']
    assert (Path(result['backup']) / 'bridge-config.json').read_bytes() == before
    after = json.loads(m.config.read_bytes()); old = json.loads(before)
    assert after['bindings'] == old['bindings'] + [row]
    assert {k:v for k,v in after.items() if k != 'bindings'} == {k:v for k,v in old.items() if k != 'bindings'}
    assert [c[2] for c in m.calls if c[0] == 'systemctl' and c[2] in ('stop','start')] == ['stop','start']
    m.calls.clear(); replay = apply(m.lifecycle(), 'update', release=m.tmp / 'release1', expected_sha='1' * 40, add_bindings=[row])
    assert not replay['applied'] and not any(c[0] == 'systemctl' and c[2] in ('stop','start') for c in m.calls)


def test_new_install_can_add_from_empty_existing_configuration(machine):
    m = machine; row = addition(m); raw = json.loads(m.initial); raw['bindings'] = []; m.config.write_bytes(rb.canonical(raw))
    result = apply(m.lifecycle(), 'install', release=m.tmp / 'release1', expected_sha='1' * 40, add_bindings=[row])
    assert result['verified'] and rb.load_config(m.config).bindings[0].agent_id == 'a2'


def test_proposal_or_live_config_change_invalidates_confirmed_plan(machine):
    m = machine; install(m); row = addition(m); lc=m.lifecycle()
    plan=lc.plan('update', m.tmp/'release1', add_bindings=[row]); m.calls.clear()
    changed={**row,'thread_id':'another-thread'}
    with pytest.raises(rb.RemoteBridgeError, match='expected-plan'):
        lc.execute('update', release=m.tmp/'release1', expected_sha='1'*40, expected_plan=plan['plan_token'], add_bindings=[changed], apply=True)
    raw=json.loads(m.config.read_bytes());raw['secret_env']='OTHER_REFERENCE';m.config.write_bytes(rb.canonical(raw))
    with pytest.raises(rb.RemoteBridgeError, match='expected-plan'):
        lc.execute('update', release=m.tmp/'release1', expected_sha='1'*40, expected_plan=plan['plan_token'], add_bindings=[row], apply=True)
    assert not any(c[0]=='systemctl' and c[2] in ('stop','start') for c in m.calls)


@pytest.mark.parametrize('point', ['stop', 'config', 'start'])
def test_failed_addition_recovers_exact_retained_proposal(machine, monkeypatch, point):
    from orchestrator import remote_lifecycle as lifecycle
    m=machine;install(m);row=addition(m);before=m.config.read_bytes();real_run=m.run; failed=[]
    def run(argv):
        result=real_run(argv)
        if point=='stop' and argv[0]=='systemctl' and argv[2]=='stop' and not failed:
            failed.append(True); raise rb.RemoteBridgeError('interrupted after stop')
        return result
    m.run=run
    original_atomic=lifecycle.atomic
    def atomic(path, body):
        if point=='config' and Path(path)==m.config and not failed:
            failed.append(True); raise OSError('config not written')
        return original_atomic(path, body)
    monkeypatch.setattr(lifecycle,'atomic',atomic)
    if point=='start':m.fail_start=True
    with pytest.raises((rb.RemoteBridgeError,OSError)):
        apply(m.lifecycle(),'update',release=m.tmp/'release1',expected_sha='1'*40,add_bindings=[row])
    assert m.lifecycle().ledger['phase']=='prepared'
    with pytest.raises(rb.RemoteBridgeError):
        m.lifecycle().plan('update',m.tmp/'release1',add_bindings=[row])
    result=apply(m.lifecycle(),'review',expected_sha='1'*40)
    assert result['verified'] and len(rb.load_config(m.config).bindings)==2
    assert (Path(result['backup'])/'bridge-config.json').read_bytes()==before


def test_pending_addition_refuses_unrelated_live_config_edits(machine):
    m=machine;install(m);row=addition(m);m.fail_start=True
    with pytest.raises(rb.RemoteBridgeError):
        apply(m.lifecycle(),'update',release=m.tmp/'release1',expected_sha='1'*40,add_bindings=[row])
    raw=json.loads(m.config.read_bytes());raw['secret_env']='OUTSIDE_CHANGE';m.config.write_bytes(rb.canonical(raw));m.calls.clear()
    with pytest.raises(rb.RemoteBridgeError,match='fuera'):
        m.lifecycle().plan('review')
    assert not any(c[0]=='systemctl' and c[2] in ('stop','start') for c in m.calls)


def test_adding_bindings_keeps_previous_code_rollback(machine):
    m=machine;install(m);apply(m.lifecycle(),'update',release=m.tmp/'release2',expected_sha='2'*40)
    previous=m.lifecycle().ledger['previous'];row=addition(m)
    apply(m.lifecycle(),'update',release=m.tmp/'release2',expected_sha='2'*40,add_bindings=[row])
    assert m.lifecycle().ledger['previous']==previous
    result=apply(m.lifecycle(),'rollback',expected_sha='1'*40)
    assert result['verified'] and len(rb.load_config(m.config).bindings)==2


def test_enroll_add_cancel_keeps_file_bytes_and_running_service(machine, monkeypatch, capsys):
    m=machine;install(m);addition(m);guided(m,monkeypatch)
    monkeypatch.setattr('orchestrator.remote_lifecycle.Lifecycle',lambda *a,**kw:m.lifecycle())
    answers=iter(['2','1','existing-a2','no',''])
    monkeypatch.setattr('builtins.input',lambda _:next(answers));before=m.config.read_bytes();m.calls.clear()
    assert rb.main(['enroll','--config',str(m.config),'--machine-id','vm1','--authority-id','central',
                    '--guided','--install-service','--add-bindings','--release-dir',str(m.tmp/'release1')])==0
    assert m.config.read_bytes()==before
    assert not any(c[0]=='systemctl' and c[2] in ('stop','start') for c in m.calls)
    assert 'x'*32 not in capsys.readouterr().out


def test_existing_cli_without_add_flag_keeps_review_behavior(machine, monkeypatch):
    m=machine;install(m)
    monkeypatch.setattr('orchestrator.remote_lifecycle.Lifecycle',lambda *a,**kw:m.lifecycle())
    answers=iter(['1'*40]);monkeypatch.setattr('builtins.input',lambda _:next(answers));before=m.config.read_bytes();m.calls.clear()
    assert rb.main(['enroll','--config',str(m.config),'--machine-id','vm1','--authority-id','central',
                    '--guided','--install-service','--release-dir',str(m.tmp/'release1')])==0
    assert m.config.read_bytes()==before and not any(c[0]=='systemctl' and c[2] in ('stop','start') for c in m.calls)


def test_wrapper_missing_venv_gives_official_preparation_without_installing(tmp_path):
    root=tmp_path/'checkout with spaces';(root/'scripts').mkdir(parents=True)
    script=root/'scripts/remote-bridgectl';script.write_bytes((Path(__file__).parents[1]/'scripts/remote-bridgectl').read_bytes())
    result=subprocess.run(['sh',str(script),'--help'],cwd=tmp_path,capture_output=True,text=True)
    assert result.returncode==2 and 'uv sync --frozen' in result.stderr
    assert not (root/'.venv').exists()

from test_orchestrator import env


def test_machine_page_exposes_copyable_add_command_and_only_key_name(env, monkeypatch):
    from test_remote_web_service import setup
    from test_workspace import HDR
    c, manager, transport, dispatcher = setup(env)
    key = manager.key_environment('linux')
    monkeypatch.setenv(key, 'PRIVATE_EXISTING_KEY_VALUE_NOT_FOR_BROWSER')
    before = list(env.db.conn().iterdump()); calls = list(transport.calls)
    page = c.get('/machines/linux', headers=HDR)
    assert page.status_code == 200 and key in page.text
    assert 'data-add-bindings-command' in page.text and '--add-bindings' in page.text
    assert 'PRIVATE_EXISTING_KEY_VALUE_NOT_FOR_BROWSER' not in page.text
    assert before == list(env.db.conn().iterdump()) and transport.calls == calls
    assert not dispatcher.launches and not env.herdr.prompts


def test_wrapper_uses_own_checkout_when_started_elsewhere(tmp_path):
    root = tmp_path / 'checkout with spaces'; (root / 'scripts').mkdir(parents=True)
    script = root / 'scripts/remote-bridgectl'
    script.write_bytes((Path(__file__).parents[1] / 'scripts/remote-bridgectl').read_bytes())
    (root / '.venv/bin').mkdir(parents=True)
    interpreter = root / '.venv/bin/python'
    interpreter.write_text('#!/bin/sh\nprintf "%s\\n" "$PWD" "$@"\n'); interpreter.chmod(0o700)
    result = subprocess.run(['sh', str(script), '--help'], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0 and result.stdout.splitlines() == [str(root), '-m', 'orchestrator.remote_bridge', '--help']
