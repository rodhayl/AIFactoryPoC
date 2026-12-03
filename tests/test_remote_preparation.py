"""Release preparation with real isolated local Git and inert dependency commands."""
from copy import deepcopy
import json
from pathlib import Path
import os
import subprocess
import sys

import pytest

from orchestrator.remote_bridge import RemoteBridgeError
from orchestrator.remote_preparation import ReleasePreparation, SCHEMA, repository


class Runner:
    def __init__(self): self.calls = []; self.uv_fail = False; self.missing = set()
    def __call__(self, argv, *, cwd=None, env=None):
        self.calls.append((list(argv), str(cwd) if cwd else None, dict(env)))
        if argv[0] == 'git':
            if 'git' in self.missing: return 1, 'secret git error'
            completed = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, check=False)
            return completed.returncode, completed.stdout.decode()
        if argv[0].endswith('/uv'):
            if 'uv' in self.missing: return 1, 'secret uv error'
            if '--version' in argv: return 0, 'uv 0.9.0'
            if 'lock' in argv: return 0, ''
            if self.uv_fail: return 1, 'secret dependency error'
            target = Path(cwd) / '.venv'
            (target / 'bin').mkdir(parents=True, exist_ok=True)
            (target / 'pyvenv.cfg').write_text('version=3.12\n')
            (target / 'bin/python').write_text('synthetic-python-not-executed')
            return 0, ''
        if 'python' in self.missing: return 1, 'secret python error'
        if '--version' in argv: return 0, 'Python 3.12.12'
        if '-I' in argv: return 0, ''
        raise AssertionError('Unexpected command: ' + repr(argv))


def git(*args, cwd):
    result = subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, check=True)
    return result.stdout.strip()


@pytest.fixture
def preparation(tmp_path, monkeypatch):
    home = tmp_path / 'home'; home.mkdir(); monkeypatch.setenv('HOME', str(home))
    source = tmp_path / 'source'; source.mkdir()
    git('init', '-b', 'fixture', cwd=source)
    git('config', 'user.email', 'test@example.invalid', cwd=source); git('config', 'user.name', 'Test', cwd=source)
    (source / 'orchestrator').mkdir(); (source / 'orchestrator/remote_bridge.py').write_text('# Synthetic source, never executed\n')
    (source / '.gitignore').write_text('.venv/\n')
    (source / 'pyproject.toml').write_text('[project]\nname="fixture"\nversion="0.1.0"\nrequires-python=">=3.12,<3.13"\n')
    (source / 'uv.lock').write_text('version=1\nrevision=5\nrequires-python="==3.12.*"\n[[package]]\nname="fixture"\nversion="0.1.0"\nsource={virtual="."}\n')
    git('add', '.', cwd=source); git('commit', '-m', 'fixture', cwd=source)
    sha = git('rev-parse', 'HEAD', cwd=source)
    profile = {'schema': SCHEMA, 'machine_id': 'vm', 'authority_id': 'central', 'private_repository': True,
               'repository': str(source), 'state_dir': str(tmp_path / 'state'), 'releases_root': str(tmp_path / 'releases'),
               'python': '/usr/bin/python3.12', 'uv': '/opt/uv/bin/uv'}
    path = tmp_path / 'release-profile.json'; path.write_text(json.dumps(profile)); path.chmod(0o600)
    runner = Runner()
    return ReleasePreparation(path, selected_sha=sha, runner=runner), runner, source, profile


def apply(preparer, action='prepare_release'):
    plan = preparer.plan(action)
    return preparer.execute(action, expected_sha=plan['release']['sha'], expected_plan=plan['plan_token'], apply=True)


def test_dry_run_checks_existing_requirements_without_creating_checkout_venv_or_state(preparation):
    preparer, run, source, _ = preparation
    before = git('status', '--porcelain', cwd=source)
    plan = preparer.plan('prepare_release')
    assert plan['observed']['preparation_status'] == 'requirements_checked'
    assert plan['diagnostics'] == [] and plan['dependency_installs'] is True
    assert plan['network_changes'] is False and plan['credential_creation'] is False
    assert not preparer.target.exists() and not preparer.state.exists()
    assert git('status', '--porcelain', cwd=source) == before
    assert all('clone' not in cmd and 'sync' not in cmd for cmd, _, _ in run.calls)


def test_prepare_pinned_sha_isolated_frozen_venv_no_service_or_source_changes(preparation):
    preparer, run, source, _ = preparation
    before = git('rev-parse', 'HEAD', cwd=source)
    result = apply(preparer)
    assert result['verified'] and result['observed']['preparation_status'] == 'prepared'
    assert git('rev-parse', 'HEAD', cwd=preparer.target) == before == preparer.sha
    assert git('rev-parse', 'HEAD', cwd=source) == before and not git('status', '--porcelain', cwd=source)
    assert (preparer.target / '.venv/pyvenv.cfg').exists()
    receipt = json.loads(preparer.receipt_path.read_text())
    assert receipt['phase'] == 'prepared' and receipt['lock_sha256']
    assert [x['phase'] for x in receipt['progress']] == ['claimed', 'checkout_created', 'sha_verified', 'dependencies_started', 'prepared']
    assert any('lock' in cmd and '--check' in cmd and '--offline' in cmd for cmd, _, _ in run.calls)
    sync = next((cmd, env) for cmd, _, env in run.calls if 'sync' in cmd)
    assert '--frozen' in sync[0] and '--no-python-downloads' in sync[0] and '--no-managed-python' in sync[0] and '--no-config' in sync[0]
    assert sync[1]['UV_PROJECT_ENVIRONMENT'] == str(preparer.target / '.venv')
    assert sync[1]['UV_CACHE_DIR'] == str(preparer.state / 'uv-cache')
    assert all(cmd[0] not in ('systemctl', 'sudo', 'pip', 'herdr') for cmd, _, _ in run.calls)
    before_syncs = sum('sync' in cmd for cmd, _, _ in run.calls)
    assert apply(preparer)['applied'] is False
    assert sum('sync' in cmd for cmd, _, _ in run.calls) == before_syncs


@pytest.mark.parametrize('missing,code', [('git','git_missing'),('uv','uv_missing'),('python','python_missing')])
def test_missing_base_requirement_reported_not_installed(preparation, missing, code):
    preparer, run, _, _ = preparation
    run.missing.add(missing)
    plan = preparer.plan('prepare_release')
    assert code in {x['code'] for x in plan['diagnostics']}
    assert plan['observed']['preparation_status'] == 'requirements_pending'
    with pytest.raises(RemoteBridgeError, match='requisitos'): apply(preparer)
    assert not preparer.target.exists() and not preparer.state.exists()
    assert 'secret' not in json.dumps(plan)


def test_existing_unowned_checkout_is_preserved_and_blocked(preparation):
    preparer, run, _, _ = preparation
    preparer.target.mkdir(parents=True); (preparer.target / 'precious.txt').write_text('keep me')
    plan = preparer.plan('prepare_release')
    assert 'target_exists' in {x['code'] for x in plan['diagnostics']}
    with pytest.raises(RemoteBridgeError): apply(preparer)
    assert (preparer.target / 'precious.txt').read_text() == 'keep me'
    assert not any('clone' in cmd for cmd, _, _ in run.calls)


def test_dependency_failure_is_retained_then_explicit_recovery_allows_safe_resume(preparation):
    preparer, run, _, _ = preparation
    run.uv_fail = True
    with pytest.raises(RemoteBridgeError): apply(preparer)
    assert preparer.target.exists()
    raw = preparer.receipt_path.read_text()
    assert json.loads(raw)['phase'] == 'dependencies_started' and 'secret' not in raw
    assert apply(preparer, 'review')['observed']['preparation_status'] == 'requirements_pending'
    assert json.loads(preparer.receipt_path.read_text())['phase'] == 'reconciled'
    run.uv_fail = False
    result = apply(preparer)
    assert result['observed']['preparation_status'] == 'prepared'
    assert sum('clone' in cmd for cmd, _, _ in run.calls) == 1
    assert sum('sync' in cmd for cmd, _, _ in run.calls) == 2


def test_partial_checkout_changes_are_not_reset_or_cleaned_on_resume(preparation):
    preparer, run, _, _ = preparation
    run.uv_fail = True
    with pytest.raises(RemoteBridgeError): apply(preparer)
    (preparer.target / 'orchestrator/remote_bridge.py').write_text('personal changes')
    apply(preparer, 'review'); run.uv_fail = False
    with pytest.raises(RemoteBridgeError, match='cambios'): apply(preparer)
    assert (preparer.target / 'orchestrator/remote_bridge.py').read_text() == 'personal changes'
    assert not any('reset' in cmd or 'clean' in cmd for cmd, _, _ in run.calls)


def test_changed_profile_or_selected_sha_rejects_original_plan(preparation):
    preparer, _, _, profile = preparation
    plan = preparer.plan('prepare_release')
    with pytest.raises(RemoteBridgeError, match='release elegida'):
        preparer.execute('prepare_release', expected_sha='1'*40, expected_plan=plan['plan_token'], apply=True)
    profile['repository'] = '/different/private/repo'
    preparer.path.write_text(json.dumps(profile))
    with pytest.raises(RemoteBridgeError, match='perfil cambió'):
        preparer.execute('prepare_release', expected_sha=preparer.sha, expected_plan=plan['plan_token'], apply=True)
    assert not preparer.target.exists()


@pytest.mark.parametrize('source', ['https://user:password@example.com/a.git', 'https://example.com/a.git?token=secret',
                                 'git://example.com/a.git', 'ssh://git@example.com/a/../secret.git', 'sh -c bad'])
def test_git_source_secret_or_shell_rejected(source):
    with pytest.raises(RemoteBridgeError): repository(source)


def test_unapproved_lock_source_stops_before_dependency_install(preparation):
    preparer, run, source, profile = preparation
    lock = source / 'uv.lock'
    lock.write_text(lock.read_text().replace('source={virtual="."}', 'source={git="https://evil.invalid/dependency.git"}'))
    git('add', '.', cwd=source); git('commit', '-m', 'unapproved source fixture', cwd=source)
    preparer = ReleasePreparation(preparer.path, selected_sha=git('rev-parse','HEAD',cwd=source), runner=run)
    with pytest.raises(RemoteBridgeError, match='fuente no autorizada'): apply(preparer)
    assert not any('sync' in cmd for cmd, _, _ in run.calls)


def test_git_url_rewrite_fails_before_remote_authentication(preparation):
    preparer, run, _, _ = preparation
    original = run.__call__
    def rewritten(argv, **kw):
        if '--get-url' in argv: return 0, 'https://different.invalid/private.git\n'
        return original(argv, **kw)
    preparer.runner = rewritten
    assert 'git_access' in {x['code'] for x in preparer.plan('prepare_release')['diagnostics']}
    assert not any('--refs' in cmd for cmd, _, _ in run.calls)


@pytest.mark.parametrize('kind', ['symlink', 'tracked_directory'])
def test_repo_cannot_supply_or_redirect_venv(preparation, tmp_path, kind):
    preparer, run, source, _ = preparation
    external = tmp_path / 'foreign-env'; external.mkdir(); (external / 'keep').write_text('precious')
    if kind == 'symlink': (source / '.venv').symlink_to(external, target_is_directory=True)
    else:
        (source / '.venv').mkdir(); (source / '.venv/foreign.txt').write_text('not ours')
    git('add', '-f', '.venv', cwd=source); git('commit', '-m', 'unsafe venv', cwd=source)
    preparer = ReleasePreparation(preparer.path, selected_sha=git('rev-parse', 'HEAD', cwd=source), runner=run)
    with pytest.raises(RemoteBridgeError, match='venv seguida'): apply(preparer)
    assert not any('sync' in cmd for cmd, _, _ in run.calls)
    assert sorted(p.name for p in external.iterdir()) == ['keep']
    assert (external / 'keep').read_text() == 'precious'


def test_resume_does_not_follow_tampered_venv_directory(preparation, tmp_path):
    preparer, run, _, _ = preparation
    run.uv_fail = True
    with pytest.raises(RemoteBridgeError): apply(preparer)
    external = tmp_path / 'foreign-env'; external.mkdir(); (external / 'keep').write_text('precious')
    (preparer.target / '.venv').symlink_to(external, target_is_directory=True)
    apply(preparer, 'review'); run.uv_fail = False
    with pytest.raises(RemoteBridgeError, match='venv es un enlace|checkout parcial tiene cambios'): apply(preparer)
    assert sorted(p.name for p in external.iterdir()) == ['keep']
    assert sum('sync' in cmd for cmd, _, _ in run.calls) == 1


def test_system_profile_prepares_only_own_release_not_system_service(preparation):
    preparer, run, _, _ = preparation
    preparer = ReleasePreparation(preparer.path, selected_sha=preparer.sha, scope='system', runner=run)
    result = apply(preparer)
    assert result['scope'] == 'system' and result['observed']['preparation_status'] == 'prepared'
    assert all(cmd[0] not in ('systemctl', 'sudo') for cmd, _, _ in run.calls)
