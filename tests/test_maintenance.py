import json
from pathlib import Path
from types import SimpleNamespace
import subprocess

import pytest

from orchestrator import maintenance
from orchestrator.backup import RESTORE_MARKER
from orchestrator.serve_status import private_https_targets


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / 'app'; (root / 'config').mkdir(parents=True)
    data = root / 'var'; data.mkdir(mode=0o700)
    (data / 'app.sqlite').write_bytes(b'never open or migrate this file')
    (data / 'csrf.key').write_bytes(b'PRIVATE SECRET DO NOT PRINT')
    (data / 'orchestrator.lock').write_bytes(b'preserve lock content')
    project = tmp_path / 'project'; project.mkdir()
    config = root / 'config/orchestrator.toml'
    config.write_text(f'''[server]
host = "127.0.0.1"
port = 47613
allowed_hosts = ["vm.tailnet.ts.net:9443"]
public_origin = "https://vm.tailnet.ts.net:9443"
[auth]
allowed_logins = ["private-login@example.invalid"]
[storage]
data_dir = "var"
[[projects]]
id = "demo"
path = {json.dumps(str(project))}
[[agents]]
id = "a1"
kind = "codex"
projects = ["demo"]
''')
    serve = {'TCP': {'9443': {'HTTPS': True}},
             'Web': {'vm.tailnet.ts.net:9443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:47613'}}}}}
    return SimpleNamespace(root=root, data=data, project=project, config=config, serve=serve,
                           ss='LISTEN 0 128 127.0.0.1:47613 0.0.0.0:*\n', calls=[])


def run(s):
    def read(name):
        s.calls.append(name)
        return s.ss if name == 'listeners' else json.dumps(s.serve)
    return maintenance.report(s.config, read=read)


def codes(result):
    return {x['code'] for x in result['findings']}


def snapshot(root):
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
            for p in root.rglob('*') if p.is_file()}


def test_report_reads_real_config_preserves_data_and_no_secrets(setup, monkeypatch):
    s = setup; before = snapshot(s.root)
    monkeypatch.setattr(subprocess, 'run', lambda *_a, **_k: pytest.fail('no real commands in report fixture'))
    result = run(s)
    assert result['status'] == 'observed_no_findings'
    assert result['read_only'] and result['advisory'] and not result['backend']['owner_verified']
    assert result['serve']['expected_route_observed']
    assert result['access']['allowed_identity_count'] == 1
    assert result['paths']['projects'][0]['agent_ids'] == ['a1']
    assert s.calls == ['listeners', 'serve'] and snapshot(s.root) == before
    assert 'SECRET' not in json.dumps(result) and 'private-login' not in json.dumps(result)


@pytest.mark.parametrize('address', ['0.0.0.0', '*', '[::]', '100.65.2.3'])
def test_non_loopback_same_port_warns_without_claiming_owner(setup, address):
    setup.ss += f'LISTEN 0 128 {address}:47613 *:*\n'
    assert 'backend_non_loopback' in codes(run(setup))


def test_other_service_port_is_inventory_not_conflict(setup):
    setup.ss += 'LISTEN 0 128 0.0.0.0:443 0.0.0.0:*\n'
    result = run(setup)
    assert not result['findings'] and len(result['listeners']['items']) == 2


@pytest.mark.parametrize('text', ['', 'LISTEN 0 128 127.0.0.1:47614 0.0.0.0:*\n'])
def test_absent_backend_is_advisory_not_ready_or_free(setup, text):
    setup.ss = text
    assert 'backend_not_observed' in codes(run(setup))


@pytest.mark.parametrize('text', ['unrecognized secret output', 'LISTEN 0 128 broken 0.0.0.0:*',
                                'LISTEN 0 128 127.0.0.1:99999 0.0.0.0:*'])
def test_bad_listener_output_not_echoed_or_clean(setup, text):
    setup.ss = text; result = run(setup)
    assert 'listeners_unknown' in codes(result)
    assert result['listeners']['items'] == [] and text not in json.dumps(result)


@pytest.mark.parametrize('kind', ['public', 'bad_funnel', 'bad_web', 'bad_tcp', 'not_object'])
def test_public_or_malformed_serve_warns_and_never_echoes_raw(setup, kind):
    if kind == 'public': setup.serve['AllowFunnel'] = {'private-secret': True}
    if kind == 'bad_funnel': setup.serve['AllowFunnel'] = ['private-secret']
    if kind == 'bad_web': setup.serve['Web'] = 'private-secret'
    if kind == 'bad_tcp': setup.serve['TCP'] = 'private-secret'
    if kind == 'not_object': setup.serve = ['private-secret']
    result = run(setup)
    assert 'serve_unknown_or_public' in codes(result) and 'private-secret' not in json.dumps(result)


@pytest.mark.parametrize('change', ['port', 'origin', 'http', 'proxy_credentials', 'non_root', 'tls'])
def test_expected_route_requires_exact_origin_tls_root_and_backend(setup, change):
    handlers = setup.serve['Web']['vm.tailnet.ts.net:9443']['Handlers']
    if change == 'port': handlers['/']['Proxy'] = 'http://127.0.0.1:47614'
    if change == 'origin': setup.serve['Web']['other.tailnet.ts.net:9443'] = setup.serve['Web'].pop('vm.tailnet.ts.net:9443')
    if change == 'http': handlers['/']['Proxy'] = 'https://127.0.0.1:47613'
    if change == 'proxy_credentials': handlers['/']['Proxy'] = 'http://private-secret@127.0.0.1:47613'
    if change == 'non_root': handlers['/other'] = handlers.pop('/')
    if change == 'tls': setup.serve['TCP']['9443']['HTTPS'] = False
    result = run(setup)
    assert 'serve_route_missing' in codes(result) and not result['serve']['expected_route_observed']
    assert 'private-secret' not in json.dumps(result)


def test_other_endpoints_and_extra_handlers_are_preserved_and_reported(setup):
    setup.serve['TCP']['443'] = {'HTTPS': True}
    setup.serve['Web']['vm.tailnet.ts.net:443'] = {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:4537'}}}
    before = json.dumps(setup.serve); result = run(setup)
    assert len(result['serve']['private_root_routes']) == 2 and not result['findings']
    assert json.dumps(setup.serve) == before
    setup.serve['Web']['vm.tailnet.ts.net:9443']['Handlers']['/private'] = {'Path': '/private-secret'}
    assert 'serve_other_routes' in codes(run(setup)) and '/private-secret' not in json.dumps(run(setup))


@pytest.mark.parametrize('section', ['Foreground', 'Services'])
def test_additional_serve_sections_never_report_clean(setup, section):
    setup.serve[section] = {'private-secret': {'AllowFunnel': {'other.ts.net:443': True}}}
    result = run(setup)
    assert 'serve_sections_uninspected' in codes(result)
    assert result['status'] == 'review_findings' and 'private-secret' not in json.dumps(result)


def test_ipv6_loopback_supported(setup):
    setup.config.write_text(setup.config.read_text().replace('host = "127.0.0.1"', 'host = "::1"'))
    setup.ss = 'LISTEN 0 128 [::1]:47613 [::]:*\n'
    setup.serve['Web']['vm.tailnet.ts.net:9443']['Handlers']['/']['Proxy'] = 'http://[::1]:47613'
    assert not run(setup)['findings']


def test_origin_credentials_invalid_and_not_printed(setup):
    setup.config.write_text(setup.config.read_text().replace('https://vm.tailnet', 'https://private-secret@vm.tailnet'))
    result = run(setup)
    assert 'origin_mismatch' in codes(result) and 'private-secret' not in json.dumps(result)


def test_explicit_origin_port_zero_is_not_default_https(setup):
    setup.config.write_text(setup.config.read_text().replace('ts.net:9443', 'ts.net:0'))
    setup.serve['TCP']['443'] = setup.serve['TCP'].pop('9443')
    setup.serve['Web']['vm.tailnet.ts.net:443'] = setup.serve['Web'].pop('vm.tailnet.ts.net:9443')
    result = run(setup)
    assert 'origin_mismatch' in codes(result) and not result['serve']['expected_route_observed']


def test_project_overlap_and_storage_permissions_are_advisory(setup):
    nested = setup.project / 'nested'; nested.mkdir()
    setup.config.write_text(setup.config.read_text() + f'\n[[projects]]\nid="other"\npath={json.dumps(str(nested))}\n')
    setup.data.chmod(0o755)
    result = run(setup)
    assert {'project_overlap', 'storage_permissions'} <= codes(result)
    assert setup.data.stat().st_mode & 0o777 == 0o755


def test_data_and_checkout_overlap_and_control_escape(setup):
    setup.config.write_text(setup.config.read_text().replace(json.dumps(str(setup.project)), json.dumps(str(setup.root)))
                           .replace('[[agents]]', 'mode="control"\ncontrol_state="../../foreign-state.json"\n[[agents]]')
                           .replace('projects = ["demo"]', 'projects = []'))
    assert {'application_project_overlap', 'control_state_outside_project'} <= codes(run(setup))


def test_rehearsal_and_missing_data_do_not_create_anything(setup):
    (setup.root / RESTORE_MARKER).write_text('inert')
    setup.config.write_text(setup.config.read_text().replace('data_dir = "var"', 'data_dir = "not-created"'))
    result = run(setup)
    assert 'rehearsal_copy' in codes(result) and not (setup.root / 'not-created').exists()


def test_missing_queries_report_unknown(setup):
    result = maintenance.report(setup.config, read=lambda _: None)
    assert {'listeners_unknown', 'serve_unknown_or_public'} <= codes(result)


def test_query_allowlist_and_failures(monkeypatch):
    calls = []
    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout='observed')
    monkeypatch.setattr(subprocess, 'run', runner)
    assert maintenance.query('listeners') == maintenance.query('serve') == 'observed'
    assert [c[0] for c in calls] == [('ss', '-H', '-ltn'), ('tailscale', 'serve', 'status', '--json')]
    assert not any(c[1].get('shell') for c in calls)
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1, stdout='secret'))
    assert maintenance.query('serve') is None
    def timeout(*a, **k): raise subprocess.TimeoutExpired(a[0], 10, output='secret')
    monkeypatch.setattr(subprocess, 'run', timeout)
    assert maintenance.query('serve') is None


def test_cli_findings_are_not_gate_and_invalid_config_has_no_raw_error(setup, monkeypatch, capsys):
    monkeypatch.setattr(maintenance, 'report', lambda _: {'status': 'review_findings', 'advisory': True})
    assert maintenance.main(['--config', str(setup.config)]) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'review_findings'
    def invalid(_): raise ValueError('private-secret')
    monkeypatch.setattr(maintenance, 'report', invalid)
    assert maintenance.main(['--config', str(setup.config)]) == 2
    assert 'private-secret' not in capsys.readouterr().out


def test_cli_scalar_instead_of_table_is_safe_invalid_input(setup, capsys):
    setup.config.write_text('storage = "private-secret"\n' + setup.config.read_text().replace('[storage]\ndata_dir = "var"\n', ''))
    assert maintenance.main(['--config', str(setup.config)]) == 2
    output = capsys.readouterr().out
    assert json.loads(output)['status'] == 'config_unreadable_or_invalid'
    assert 'private-secret' not in output


def test_shared_parser_preserves_lifecycle_exact_proxy_contract():
    value = {'TCP': {'443': {'HTTPS': True}}, 'Web': {'vm.tailnet.ts.net:443':
             {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:047614'}}}}}
    assert private_https_targets(value) == []


@pytest.mark.parametrize('address,expected', [
    ('127.0.0.1%lo', '127.0.0.1'),
    ('[fd00::1]%tailscale0', 'fd00::1'),
    ('[fe80::1%eth0]', 'fe80::1'),
    ('::1%lo', '::1'),
])
def test_interface_qualified_listeners_keep_numeric_identity(address, expected):
    # Linux ss may place the interface inside or after IPv6 brackets. It is
    # metadata, not a different IP or a reason to discard every host listener.
    assert maintenance.listeners(f'LISTEN 0 128 {address}:47613 *:*') == [
        {'host': expected, 'port': 47613}]


@pytest.mark.parametrize('address', [
    '127.0.0.1%', '[::1]%lo%other', '[::1%lo]%other', '[::1]junk',
])
def test_malformed_listener_scope_stays_unknown(address):
    with pytest.raises(ValueError):
        maintenance.listeners(f'LISTEN 0 128 {address}:47613 *:*')
