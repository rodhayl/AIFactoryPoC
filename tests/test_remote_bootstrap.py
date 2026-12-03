"""Isolated local Python bundles: synthetic handler and real source imports, no SSH."""
import json
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from orchestrator.remote_bootstrap import build_bootstrap, FILES


@pytest.fixture
def bundle(tmp_path):
    root = tmp_path / 'owned-sources'; root.mkdir()
    for name in FILES: (root / name).write_text('# Synthetic stdlib source\n')
    (root / 'remote_admin.py').write_text("def handle(request):\n return {'schema':'aiorchestrator-remote-admin/1','request_id':request['request_id'],'result':{'observed':'synthetic-admin-handler'}}\n")
    profile_path = tmp_path / 'remote-profile.json'; profile_path.write_text('{"secret":"NEVER_TRANSFER_PROFILE_CONTENT"}')
    request = {'request_id': 'synthetic-request-0001', 'action': 'prepare_release', 'release_config': str(profile_path)}
    profile = {'bootstrap_python': str(Path(sys.executable).resolve())}
    return root, request, profile


def execute(command, payload):
    return subprocess.run(shlex.split(command), input=payload, capture_output=True, check=False)


def test_real_allowlisted_bundle_imports_without_checkout_or_installed_aio(tmp_path):
    # Synthetic source fixtures cannot catch a new transitive import omitted
    # from FILES. Materialize exactly the bytes build_bootstrap would transfer.
    profile = {'bootstrap_python': str(Path(sys.executable).resolve())}
    _, payload = build_bootstrap(profile, {'request_id': 'import-only'})
    sources = json.loads(payload)['sources']
    package = tmp_path / 'orchestrator'; package.mkdir()
    for name, body in sources.items():
        (package / name).write_text(body)
    script = """import pathlib,sys
sys.path.insert(0,sys.argv[1])
from orchestrator import remote_admin,receipt_redaction,remote_closure,installed_runtime
root=pathlib.Path(sys.argv[1])/'orchestrator'
assert all(pathlib.Path(m.__file__).parent==root for m in (remote_admin,receipt_redaction,remote_closure,installed_runtime))
print('REAL_BUNDLE_IMPORT_OK')
"""
    result = subprocess.run([profile['bootstrap_python'], '-I', '-B', '-c', script, str(tmp_path)],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'REAL_BUNDLE_IMPORT_OK'


def test_same_handler_runs_in_isolated_python_without_installed_aio_or_dependencies(bundle):
    root, request, profile = bundle
    command, payload = build_bootstrap(profile, request, source_root=root)
    result = execute(command, payload)
    assert result.returncode == 0
    assert json.loads(result.stdout)['result'] == {'observed': 'synthetic-admin-handler'}
    assert 'NEVER_TRANSFER_PROFILE_CONTENT' not in payload.decode()
    assert set(json.loads(payload)['sources']) == set(FILES)
    argv = shlex.split(command)
    assert argv[:3] == [profile['bootstrap_python'], '-I', '-c']
    assert len(argv) == 4


@pytest.mark.parametrize('mutation', ['source', 'extra_path', 'missing_source'])
def test_tampered_bundle_never_runs_handler_and_error_is_sanitized(bundle, mutation):
    root, request, profile = bundle
    command, payload = build_bootstrap(profile, request, source_root=root)
    data = json.loads(payload)
    if mutation == 'source': data['sources']['remote_admin.py'] = 'raise RuntimeError("SECRET_PAYLOAD")'
    elif mutation == 'extra_path': data['sources']['../../escape.py'] = 'SECRET_PAYLOAD'
    else: data['sources'].pop('remote_admin.py')
    result = execute(command, json.dumps(data).encode())
    assert result.returncode == 1
    value = json.loads(result.stdout)
    assert value['error'] == 'BOOTSTRAP_CHECK_FAILED' and value['before_handler'] is True
    assert value['request_id'] == request['request_id']
    assert 'SECRET_PAYLOAD' not in result.stdout.decode() + result.stderr.decode()


def test_missing_remote_profile_has_precise_no_effect_diagnostic(bundle):
    root, request, profile = bundle
    request['release_config'] += '.missing'
    command, payload = build_bootstrap(profile, request, source_root=root)
    result = execute(command, payload)
    assert result.returncode == 1
    value = json.loads(result.stdout)
    assert value['error'] == 'BOOTSTRAP_PROFILE_REQUIRED' and value['before_handler'] is True


def test_handler_failure_cannot_be_classified_no_effect(bundle):
    root, request, profile = bundle
    (root / 'remote_admin.py').write_text('def handle(request):\n raise RuntimeError("SECRET_EFFECT_ERROR")\n')
    command, payload = build_bootstrap(profile, request, source_root=root)
    result = execute(command, payload)
    assert result.returncode == 1
    value = json.loads(result.stdout)
    assert value['before_handler'] is False
    assert 'SECRET_EFFECT_ERROR' not in result.stdout.decode() + result.stderr.decode()


@pytest.mark.parametrize('python', ['python3;rm -rf /', '/usr/bin/python3 -c bad', '/usr/../bin/python', 'relative'])
def test_bootstrap_executable_must_be_pinned_server_path(bundle, python):
    root, request, profile = bundle
    with pytest.raises(ValueError): build_bootstrap({'bootstrap_python': python}, request, source_root=root)


def test_bundle_does_not_follow_source_symlinks(bundle):
    root, request, profile = bundle
    path = root / 'remote_admin.py'; contents = path.read_text(); path.unlink()
    another = root.parent / 'foreign.py'; another.write_text(contents)
    path.symlink_to(another)
    with pytest.raises(ValueError): build_bootstrap(profile, request, source_root=root)
