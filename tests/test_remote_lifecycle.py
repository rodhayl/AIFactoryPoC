import json
import os
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import pytest

from orchestrator.remote_lifecycle import Lifecycle
from orchestrator.remote_bridge import canonical, load_config, RemoteBridgeError
from orchestrator.config import Project, Agent


class Machine:
    def __init__(self, tmp):
        self.tmp = tmp; self.calls = []; self.active = False; self.fail_start = False; self.dirty = False
        self.serve = {'TCP': {'443': {'HTTPS': True}}, 'Web': {'vm.tailnet.ts.net:443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:47614'}}}}, 'AllowFunnel': {}}
        self.unit = tmp / 'units/aiorchestrator-bridge-vm1.service'
        self.shas = {}
    def run(self, argv):
        self.calls.append(argv)
        if argv[0] == 'git':
            release = argv[2]
            if 'rev-parse' in argv: return 0, self.shas[release] + '\n'
            if 'status' in argv: return 0, ' M file.py\n' if self.dirty else ''
            if '--others' in argv: return 0, ''
            return 0, 'orchestrator/remote_bridge.py\n'
        if argv[0].endswith('/python'):
            return (0, 'Python 3.12.11\n') if '--version' in argv else (0, '')
        if argv[0] == 'tailscale': return 0, json.dumps(self.serve)
        assert argv[0] == 'systemctl'
        action = argv[2]
        if action == 'show':
            exists = self.unit.exists()
            return 0, 'LoadState=' + ('loaded' if exists else 'not-found') + '\nActiveState=' + ('active' if self.active else 'inactive') + '\nFragmentPath=' + (str(self.unit) if exists else '') + '\n'
        if action == 'start':
            if self.fail_start:
                self.fail_start = False; return 1, 'private failure text'
            self.active = True
        if action == 'stop': self.active = False
        return 0, ''


@pytest.fixture
def machine(tmp_path):
    m = Machine(tmp_path)
    for n in (1, 2):
        release = tmp_path / ('release' + str(n))
        (release / 'orchestrator').mkdir(parents=True)
        (release / 'orchestrator/remote_bridge.py').write_text('# existing fixed code')
        (release / '.venv/bin').mkdir(parents=True)
        (release / '.venv/pyvenv.cfg').write_text('version=3.12.11')
        (release / '.venv/bin/python').write_text('not executed in fixtures')
        (release / '.venv/bin/python').chmod(0o700)
        m.shas[str(release)] = str(n) * 40
    secret = tmp_path / 'existing.key'; secret.write_bytes(b'x' * 32); secret.chmod(0o600)
    project = tmp_path / 'project'; project.mkdir()
    m.local = SimpleNamespace(data_dir=tmp_path / 'app', projects={'demo': Project('demo', 'demo', project, 'herdr')},
        agents={'a1': Agent('a1', 'a1', 'codex', (), {}, ('demo',))}, inbound_sources={}, herdr_socket='/existing/socket')
    m.local.data_dir.mkdir()
    with sqlite3.connect(m.local.data_dir / 'app.sqlite') as c:
        c.execute('CREATE TABLE preserved(value TEXT)'); c.execute("INSERT INTO preserved VALUES ('keep')")
    (tmp_path / 'local.toml').write_text('# fixture configuration loaded through an injected parser')
    m.config = tmp_path / 'bridge.json'
    value = {'machine_id': 'vm1', 'authority_id': 'central', 'local_config': str(tmp_path / 'local.toml'),
        'state_dir': str(tmp_path / 'state'), 'secret_file': str(secret), 'enabled': False,
        'bindings': [{'project_id': 'demo', 'agent_id': 'a1', 'thread_id': 'thread1', 'backend': 'herdr',
                     'herdr_name': 'existing', 'pane_id': 'p1', 'terminal_id': 't1', 'workspace_id': 'w1',
                     'operations': ['status', 'results'], 'dispatch_enabled': False, 'handoff_confirmed': False}]}
    m.config.write_bytes(canonical(value)); m.initial = m.config.read_bytes()
    m.lifecycle = lambda: Lifecycle(m.config, unit_directory=tmp_path / 'units', runner=m.run,
                                   health=lambda cfg: m.active and cfg.enabled, local_loader=lambda _: m.local)
    return m


def apply(lc, action, **kwargs):
    preview = lc.execute(action, **kwargs)
    return lc.execute(action, **kwargs, expected_plan=preview['plan_token'], apply=True)


def install(m):
    return apply(m.lifecycle(), 'install', release=m.tmp / 'release1', expected_sha='1' * 40)


def test_dry_run_has_real_preflight_without_writes_or_services(machine):
    m = machine
    plan = m.lifecycle().execute('install', release=m.tmp / 'release1')
    assert plan['dry_run'] and not plan['applied'] and plan['release']['sha'] == '1' * 40
    assert m.config.read_bytes() == m.initial and not m.unit.exists() and not (m.tmp / 'state').exists()
    assert all(x[2] == 'show' for x in m.calls if x[0] == 'systemctl')
    assert not any('x' * 32 in str(value) for value in (plan, m.calls))


def test_install_uses_existing_key_private_unit_and_does_not_expand_grants(machine):
    m = machine; result = install(m)
    assert result['verified'] and m.active and m.unit.exists()
    cfg = load_config(m.config)
    assert cfg.enabled and not cfg.bindings[0].dispatch_enabled
    assert 'Restart=on-failure' in m.unit.read_text() and 'sudo' not in m.unit.read_text()
    backup = Path(result['backup']); assert (backup / 'app.sqlite').is_file()
    with sqlite3.connect(backup / 'app.sqlite') as c: assert c.execute('SELECT value FROM preserved').fetchone()[0] == 'keep'
    assert not any(argv[:2] == ['tailscale', 'serve'] and argv[2:] != ['status', '--json'] for argv in m.calls)


def test_update_rollback_preserves_latest_runtime_db_and_untracked_data(machine):
    m = machine; install(m)
    extra = m.tmp / 'release1/unrelated.txt'; extra.write_text('keep')
    with sqlite3.connect(m.local.data_dir / 'app.sqlite') as c: c.execute("INSERT INTO preserved VALUES ('latest')")
    new = apply(m.lifecycle(), 'update', release=m.tmp / 'release2', expected_sha='2' * 40)
    assert '/release2/' in m.unit.read_text()
    old = apply(m.lifecycle(), 'rollback', expected_sha='1' * 40)
    assert '/release1/' in m.unit.read_text() and extra.read_text() == 'keep'
    with sqlite3.connect(m.local.data_dir / 'app.sqlite') as c: assert c.execute('SELECT count(*) FROM preserved').fetchone()[0] == 2
    assert new['backup'] != old['backup']


def test_uninstall_only_owned_unit_keeps_runtime_key_config_and_backup(machine):
    m = machine; install(m)
    result = apply(m.lifecycle(), 'uninstall', expected_sha='1' * 40)
    assert not m.unit.exists() and not m.active and not load_config(m.config).enabled
    assert (m.local.data_dir / 'app.sqlite').exists() and Path(load_config(m.config).secret_file).exists()
    assert Path(m.lifecycle().ledger['removed_unit']).exists()
    assert (Path(result['backup']) / 'bridge.service').exists()
    again = apply(m.lifecycle(), 'uninstall', expected_sha='1' * 40)
    assert again['verified'] and not again['applied']


def test_start_failure_persists_intent_and_explicit_review_resumes_same_apply(machine):
    m = machine; m.fail_start = True
    with pytest.raises(RemoteBridgeError): install(m)
    assert m.lifecycle().ledger['phase'] == 'prepared'
    assert m.lifecycle().execute('review')['pending_action'] == 'install'
    with pytest.raises(RemoteBridgeError): install(m)  # no blind retry of an uncertain action
    resumed = apply(m.lifecycle(), 'review', expected_sha='1' * 40)
    assert resumed['verified'] and m.lifecycle().ledger['phase'] == 'installed' and m.active


def test_duplicate_apply_same_release_does_not_restart(machine):
    m = machine; install(m); m.calls.clear()
    result = install(m)
    assert result['verified'] and not result['applied']
    assert not any(x[0] == 'systemctl' and x[2] in ('stop', 'start') for x in m.calls)


@pytest.mark.parametrize('reason', ['dirty', 'wrong_sha', 'public', 'missing_serve', 'foreign_unit', 'env_only'])
def test_blocking_preflight_never_mutates_or_stops(machine, reason):
    m = machine; sha = '1' * 40
    if reason == 'dirty': m.dirty = True
    if reason == 'wrong_sha': sha = 'f' * 40
    if reason == 'public': m.serve['AllowFunnel'] = {'vm.tailnet.ts.net:443': True}
    if reason == 'missing_serve': m.serve = {}
    if reason == 'foreign_unit': m.unit.parent.mkdir(); m.unit.write_text('other service')
    if reason == 'env_only':
        value = json.loads(m.config.read_bytes()); value['secret_file'] = ''; m.config.write_bytes(canonical(value))
    before = m.config.read_bytes()
    with pytest.raises(RemoteBridgeError): m.lifecycle().execute('install', release=m.tmp / 'release1', expected_sha=sha, apply=True)
    assert m.config.read_bytes() == before
    assert not any(x[0] == 'systemctl' and x[2] in ('stop', 'start', 'enable', 'disable') for x in m.calls)


def test_modified_managed_unit_not_overwritten_or_stopped(machine):
    m = machine; install(m); m.unit.write_text(m.unit.read_text() + '# changed externally\n'); m.calls.clear()
    with pytest.raises(RemoteBridgeError): apply(m.lifecycle(), 'update', release=m.tmp / 'release2', expected_sha='2' * 40)
    assert not any(x[0] == 'systemctl' and x[2] == 'stop' for x in m.calls)


def test_apply_requires_reviewed_sha_and_never_generates_credentials(machine):
    m = machine
    with pytest.raises(RemoteBridgeError, match='expected-sha'):
        apply(m.lifecycle(), 'install', release=m.tmp / 'release1')
    assert not m.unit.exists() and Path(load_config(m.config).secret_file).read_bytes() == b'x' * 32


def test_operator_one_command_shows_plan_and_requires_exact_sha(machine, monkeypatch, capsys):
    from orchestrator.remote_bridge import install_enrolled
    m = machine; lc = m.lifecycle()
    monkeypatch.setattr('orchestrator.remote_lifecycle.Lifecycle', lambda *a, **kw: lc)
    monkeypatch.setattr('builtins.input', lambda _: '1' * 40)
    args = SimpleNamespace(scope='user', release_dir=str(m.tmp / 'release1'))
    assert install_enrolled(m.config, args) == 0 and m.active
    output = capsys.readouterr().out
    assert 'plan_token' in output and 'verified' in output and 'x' * 32 not in output


def test_changed_grants_since_preview_are_not_applied(machine):
    m = machine; lc = m.lifecycle(); plan = lc.plan('install', m.tmp / 'release1')
    cfg = json.loads(m.config.read_bytes()); cfg['authority_id'] = 'another-central'
    m.config.write_bytes(canonical(cfg)); m.calls.clear()
    with pytest.raises(RemoteBridgeError, match='expected-plan'):
        lc.execute('install', release=m.tmp / 'release1', expected_sha='1' * 40, expected_plan=plan['plan_token'], apply=True)
    assert not any(x[0] == 'systemctl' and x[2] in ('stop', 'start') for x in m.calls)
    assert not (m.tmp / 'state/lifecycle.json').exists()


def test_exclusive_installer_rejects_concurrent_apply_without_ledger_overwrite(machine):
    m = machine; first = m.lifecycle(); second = m.lifecycle()
    plan = second.plan('install', m.tmp / 'release1')
    with first.exclusive():
        with pytest.raises(RemoteBridgeError, match='Otra operación'):
            second.execute('install', release=m.tmp / 'release1', expected_sha='1' * 40, expected_plan=plan['plan_token'], apply=True)
    assert not (m.tmp / 'state/lifecycle.json').exists() and not m.unit.exists()


def test_uninstall_does_not_execute_broken_release_or_require_clean_checkout(machine):
    m = machine; install(m); m.dirty = True
    (m.tmp / 'release1/.venv/bin/python').unlink()
    m.calls.clear()
    result = apply(m.lifecycle(), 'uninstall', expected_sha='1' * 40)
    assert result['verified'] and not m.active
    assert not any(argv[0] == 'git' or argv[0].endswith('/python') for argv in m.calls)


def test_probe_redirect_rejected_before_second_request(machine, monkeypatch):
    import io
    from email.message import Message
    from urllib.request import HTTPHandler, build_opener as real_opener
    from urllib.response import addinfourl
    from orchestrator import remote_lifecycle as lifecycle
    requests = []
    monkeypatch.setattr('socket.create_connection', lambda *a, **k: (_ for _ in ()).throw(AssertionError('no real socket in fixture')))
    class SyntheticHTTP(HTTPHandler):
        def http_open(self, req):
            requests.append(req.full_url)
            headers = Message(); headers['Location'] = 'https://external.invalid/no'
            response = addinfourl(io.BytesIO(b''), headers, req.full_url, 302)
            response.msg = 'Found'
            return response
    monkeypatch.setattr(lifecycle, 'build_opener', lambda *handlers: real_opener(*handlers, SyntheticHTTP()))
    with pytest.raises(RemoteBridgeError, match='redirecciones'):
        lifecycle.probe(load_config(machine.config))
    assert requests == ['http://127.0.0.1:47614/v1/bridge']


def test_startup_health_retries_read_only_not_service_start(machine):
    m = machine; lc = m.lifecycle(); samples = []; sleeps = []
    def health(cfg):
        samples.append(cfg.enabled)
        if len(samples) < 3: raise ConnectionRefusedError()
        return True
    lc.health = health; lc.sleep = sleeps.append
    result = apply(lc, 'install', release=m.tmp / 'release1', expected_sha='1' * 40)
    assert result['verified'] and len(samples) == 3 and len(sleeps) == 2
    assert sum(argv[0] == 'systemctl' and argv[2] == 'start' for argv in m.calls) == 1


def test_update_failure_before_unit_replace_keeps_previous_unit_and_resumes(machine, monkeypatch):
    from orchestrator import remote_lifecycle as lifecycle
    m = machine; install(m); original = m.unit.read_bytes()
    real_atomic = lifecycle.atomic; failed = []
    def atomic(path, body):
        if Path(path) == m.unit and b'release2' in body and not failed:
            failed.append(True); raise OSError('simulated write failure')
        return real_atomic(path, body)
    monkeypatch.setattr(lifecycle, 'atomic', atomic)
    with pytest.raises(OSError): apply(m.lifecycle(), 'update', release=m.tmp / 'release2', expected_sha='2' * 40)
    assert m.unit.read_bytes() == original and m.lifecycle().ledger['phase'] == 'prepared'
    result = apply(m.lifecycle(), 'review', expected_sha='2' * 40)
    assert result['verified'] and b'release2' in m.unit.read_bytes()


def test_existing_key_or_local_config_changes_invalidate_plan(machine):
    m = machine; lc = m.lifecycle(); plan = lc.plan('install', m.tmp / 'release1')
    Path(load_config(m.config).secret_file).write_bytes(b'y' * 32)
    with pytest.raises(RemoteBridgeError, match='expected-plan'):
        lc.execute('install', release=m.tmp / 'release1', expected_sha='1' * 40, expected_plan=plan['plan_token'], apply=True)
    plan = lc.plan('install', m.tmp / 'release1')
    (m.tmp / 'local.toml').write_text('# changed local project permissions')
    with pytest.raises(RemoteBridgeError, match='expected-plan'):
        lc.execute('install', release=m.tmp / 'release1', expected_sha='1' * 40, expected_plan=plan['plan_token'], apply=True)
    assert not m.unit.exists() and not (m.tmp / 'state/lifecycle.json').exists()


def test_service_stop_start_preserves_unit_configuration_journal_and_code(machine):
    m = machine; install(m)
    before = m.config.read_bytes(), m.unit.read_bytes()
    (m.tmp / 'state' / 'keep-receipt').write_text('latest')
    stop = apply(m.lifecycle(), 'stop', expected_sha='1' * 40)
    assert stop['verified'] and not m.active and load_config(m.config).enabled
    assert m.lifecycle().ledger['service_target'] == 'stopped'
    assert apply(m.lifecycle(), 'review', expected_sha='1' * 40)['verified']
    start = apply(m.lifecycle(), 'start', expected_sha='1' * 40)
    assert start['verified'] and m.active
    assert before == (m.config.read_bytes(), m.unit.read_bytes())
    assert (m.tmp / 'state' / 'keep-receipt').read_text() == 'latest'
    assert all('herdr' not in x for argv in m.calls for x in argv)


def test_restart_start_failure_recovers_without_repeating_stop(machine):
    m = machine; install(m); m.calls.clear(); m.fail_start = True
    with pytest.raises(RemoteBridgeError): apply(m.lifecycle(), 'restart', expected_sha='1' * 40)
    assert m.lifecycle().ledger['service_step'] == 'start'
    assert not m.active
    assert apply(m.lifecycle(), 'review', expected_sha='1' * 40)['verified']
    assert len([x for x in m.calls if x[0] == 'systemctl' and x[2] == 'stop']) == 1
    assert m.active


def test_stop_needs_no_working_release_key_or_serve(machine):
    m = machine; install(m)
    (m.tmp / 'release1/.venv/bin/python').unlink()
    (m.tmp / 'existing.key').unlink(); m.serve = {}
    assert apply(m.lifecycle(), 'stop', expected_sha='1' * 40)['verified']
    assert not m.active


def test_diagnose_is_sanitized_read_only_and_keeps_unknowns(machine):
    m = machine; install(m); m.calls.clear(); m.serve = {}
    (m.tmp / 'release1/.venv/bin/python').unlink()
    before = m.config.read_bytes(), m.unit.read_bytes(), m.lifecycle().ledger_path.read_bytes()
    result = m.lifecycle().execute('diagnose')
    assert result['dry_run'] and result['affected_projects'] == ['demo']
    checks = {x['layer']: x['status'] for x in result['diagnostics']['checks']}
    assert checks['release'] == checks['private_https'] == 'unknown'
    assert 'private failure' not in str(result)
    assert before == (m.config.read_bytes(), m.unit.read_bytes(), m.lifecycle().ledger_path.read_bytes())
    assert all(x[2] == 'show' for x in m.calls if x[0] == 'systemctl')


def test_repeated_start_and_stop_are_desired_state_no_duplicate_service_call(machine):
    m = machine; install(m); m.calls.clear()
    for _ in range(2): apply(m.lifecycle(), 'start', expected_sha='1' * 40)
    assert not [x for x in m.calls if x[0] == 'systemctl' and x[2] == 'start']
    for _ in range(2): apply(m.lifecycle(), 'stop', expected_sha='1' * 40)
    assert len([x for x in m.calls if x[0] == 'systemctl' and x[2] == 'stop']) == 1


@pytest.mark.parametrize("tamper", [None, "missing", "foreign", "extra"])
def test_probe_checks_exact_native_correction_capabilities(machine, monkeypatch, tamper):
    from orchestrator import remote_lifecycle as lifecycle
    from orchestrator.remote_bridge import LocalAdapter, HEADERS, SCHEMA, sign_response, read_secret
    m = machine
    raw = json.loads(m.config.read_bytes())
    raw['bindings'][0].update(operations=['dispatch', 'status', 'results'],
                              dispatch_enabled=True, handoff_confirmed=True)
    m.config.write_bytes(canonical(raw))
    cfg = load_config(m.config)
    def open_request(req, timeout):
        envelope = json.loads(req.data)
        binding = cfg.bindings[0].public(result_correction_supported=LocalAdapter.result_correction_supported,
                                               clarification_supported=LocalAdapter.clarification_supported)
        assert binding['result_correction_supported'] is True
        if tamper == 'missing': binding.pop('result_correction_supported')
        if tamper == 'foreign': binding['thread_id'] = 'foreign'
        if tamper == 'extra': binding['unrecognized_capability'] = True
        body = canonical({**{k: envelope[k] for k in ('machine_id', 'authority_id', 'project_id', 'command_id')},
                          'status': 'OK', 'result': {'protocol': SCHEMA, 'projects': [
                              {'project_id': 'demo', 'agents': [binding]}]}})
        headers = dict((k.lower(), v) for k, v in req.header_items())
        timestamp, nonce = headers[HEADERS[0].lower()], headers[HEADERS[1].lower()]
        response_headers = {HEADERS[0]: timestamp, HEADERS[1]: nonce,
                            HEADERS[2]: sign_response(read_secret(cfg), timestamp, nonce, body)}
        class Response:
            headers = response_headers
            def read(self, size): return body
            def __enter__(self): return self
            def __exit__(self, *args): pass
        return Response()
    monkeypatch.setattr(lifecycle, 'build_opener', lambda *args: SimpleNamespace(open=open_request))
    if tamper:
        with pytest.raises(RemoteBridgeError, match='capacidades'):
            lifecycle.probe(cfg)
    else:
        assert lifecycle.probe(cfg)


def test_managed_release_uses_stable_wrapper_and_preserves_legacy_release(machine):
    m = machine
    release = m.tmp / 'release1'
    (release / '.aio-install.json').write_text('{"fixture": true}')
    (release / 'python.sh').write_text('# inert executable wrapper fixture')
    (release / 'python.sh').chmod(0o700)
    original = m.run
    def run(argv):
        if argv[0].endswith('/python.sh'):
            m.calls.append(argv)
            return (0, 'Python 3.12.14\n') if '--version' in argv else (0, '')
        return original(argv)
    m.run = run
    info = m.lifecycle().release_info(release)
    assert info['sha'] == '1' * 40
    assert str(release / 'python.sh') in m.lifecycle().unit_text(release).decode()
    assert any(c[0] == str(release / 'python.sh') for c in m.calls)
    assert not any(c[0] == str(release / '.venv/bin/python') for c in m.calls)
    assert '/.venv/bin/python' in m.lifecycle().unit_text(m.tmp / 'release2').decode()
