"""Recovery rehearsals use real SQLite/WAL and isolated files, never services."""
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from orchestrator import backup


@pytest.fixture
def state(tmp_path):
    data = tmp_path / 'var'; data.mkdir()
    connections = []
    for name in ('app.sqlite', 'checkpoints.sqlite', 'reviews.sqlite', 'remote-machines.sqlite'):
        conn = sqlite3.connect(data / name)
        conn.execute('PRAGMA journal_mode=WAL'); conn.execute('PRAGMA wal_autocheckpoint=0')
        conn.execute('CREATE TABLE retained(id TEXT PRIMARY KEY, state TEXT, nonce TEXT, evidence TEXT)')
        conn.execute('PRAGMA user_version=42')
        conn.execute('INSERT INTO retained VALUES (?,?,?,?)', ('work-1', 'uncertain', 'same-nonce', '/outside/receipt.json'))
        conn.commit(); connections.append(conn)
    (data / 'faults.json').write_text('{}')
    (data / 'csrf.key').write_bytes(b'do-not-copy-credential')
    (data / 'backups').mkdir(); (data / 'backups/old.txt').write_text('old migration copy')
    (data / 'orchestrator.lock').write_text('existing lock metadata')
    (data / '.remote-admin-vm1.lock').touch()
    config = tmp_path / 'orchestrator.toml'; config.write_text('[storage]\ndata_dir = "' + str(data) + '"\n')
    yield SimpleNamespace(data=data, config=config, connections=connections, dest=tmp_path / 'backup', tmp=tmp_path)
    for conn in connections: conn.close()


def make(state, **kwargs):
    return backup.create_backup(state.data, state.dest, config=state.config, **kwargs)


def contents(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
        return conn.execute('SELECT * FROM retained').fetchall()


def test_wal_snapshot_restore_retains_unknown_schemas_pending_nonces_and_evidence(state):
    main_before = (state.data / 'app.sqlite').read_bytes()
    # Data is in WAL, so a naïve copy of the main file cannot contain the table.
    assert (state.data / 'app.sqlite-wal').stat().st_size > 0
    manifest = make(state)
    for name in ('app.sqlite', 'checkpoints.sqlite', 'reviews.sqlite', 'remote-machines.sqlite'):
        assert contents(state.dest / 'data' / name) == [('work-1', 'uncertain', 'same-nonce', '/outside/receipt.json')]
        assert backup.sqlite_info(state.dest / 'data' / name) == {'user_version': 42, 'tables': {'retained': 1}}
    assert (state.data / 'app.sqlite').read_bytes() == main_before
    assert (state.data / 'orchestrator.lock').read_text() == 'existing lock metadata'
    assert not any(p.name.endswith(('-wal', '-shm', '.lock')) for p in state.dest.rglob('*'))
    assert not (state.dest / 'data/csrf.key').exists() and not (state.dest / 'data/backups').exists()
    assert 'csrf.key' in manifest['excluded']['data'] and 'backups/' in manifest['excluded']['data']
    restored = state.tmp / 'rehearsal'
    result = backup.restore_test(state.dest, restored)
    assert result['runtime_blocked'] and not result['dispatch_started'] and not result['state_rewritten']
    assert contents(restored / 'data/app.sqlite') == contents(state.dest / 'data/app.sqlite')
    assert (restored / 'configuration/orchestrator.toml').read_bytes() == state.config.read_bytes()
    for path in (restored, restored / 'data', restored / 'configuration', restored / 'data/deeper/future'):
        with pytest.raises(backup.BackupError, match='ensayo'):
            backup.assert_runtime_allowed(path)
    backup.assert_runtime_allowed(state.data)


def test_backup_and_rehearsal_are_private(state):
    make(state); backup.restore_test(state.dest, state.tmp / 'trial')
    for root in (state.dest, state.tmp / 'trial'):
        assert root.stat().st_mode & 0o077 == 0
        for path in root.rglob('*'):
            if path.is_file(): assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize('extra', [False, True])
def test_active_owner_or_admin_lock_rejects_before_backup(state, extra):
    lock = state.data / ('.remote-admin-vm1.lock' if extra else 'orchestrator.lock')
    with lock.open('rb') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(backup.BackupError, match='escritor activo'):
            make(state, locks=[lock] if extra else [])
    assert not state.dest.exists()
    make(state)


def test_optional_bridge_journals_and_control_cursor_preserved_without_rebinding(state):
    bridge = state.tmp / 'bridge'; bridge.mkdir()
    with sqlite3.connect(bridge / 'journal.sqlite') as conn:
        conn.execute('CREATE TABLE request_fences(request_id TEXT, state TEXT)')
        conn.execute("INSERT INTO request_fences VALUES ('request-a', 'uncertain')")
    (bridge / 'admin-requests.json').write_text('{"request-a":{"phase":"uncertain","nonce":"original"}}')
    (bridge / 'state.json').write_text('{"cursor":"abc","status":"QUEUE_ATTEMPTED"}')
    (bridge / '.admin.lock').write_text('preserve lock inode')
    marker = state.tmp / 'bridge.initialized'; marker.write_text('control-event-bridge/1')
    make(state, includes={'bridge': bridge, 'bridge-marker': marker}, locks=[bridge / '.admin.lock'])
    restored = state.tmp / 'trial'; backup.restore_test(state.dest, restored)
    assert (restored / 'attachments/bridge/admin-requests.json').read_bytes() == (bridge / 'admin-requests.json').read_bytes()
    assert (restored / 'attachments/bridge/state.json').read_bytes() == (bridge / 'state.json').read_bytes()
    assert not (restored / 'attachments/bridge/.admin.lock').exists()
    assert (restored / 'attachments/bridge-marker/bridge.initialized').read_bytes() == marker.read_bytes()
    assert backup.sqlite_info(restored / 'attachments/bridge/journal.sqlite')['tables']['request_fences'] == 1


@pytest.mark.parametrize('mutation', ['change', 'new', 'remove', 'config'])
def test_writer_ignoring_lock_is_detected_and_partial_copy_removed(state, monkeypatch, mutation):
    original = backup.copy_sqlite; called = False
    def copy(source, destination):
        nonlocal called
        result = original(source, destination)
        if not called:
            called = True
            if mutation == 'change': (state.data / 'faults.json').write_text('{"changed":true}')
            elif mutation == 'new': (state.data / 'new-event.json').write_text('{}')
            elif mutation == 'remove': (state.data / 'faults.json').unlink()
            else: state.config.write_text('# changed concurrently')
        return result
    monkeypatch.setattr(backup, 'copy_sqlite', copy)
    with pytest.raises((backup.BackupError, OSError)):
        make(state)
    assert not state.dest.exists()
    assert state.connections[0].execute('SELECT state FROM retained').fetchone() == ('uncertain',)


def test_backup_failure_preserves_all_originals_and_can_retry(state, monkeypatch):
    original = backup.copy_sqlite
    monkeypatch.setattr(backup, 'copy_sqlite', lambda *a: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError): make(state)
    assert not state.dest.exists() and state.connections[0].execute('SELECT count(*) FROM retained').fetchone()[0] == 1
    monkeypatch.setattr(backup, 'copy_sqlite', original)
    make(state)


def test_committed_wal_change_from_uncooperative_writer_is_not_accepted(state, monkeypatch):
    original = backup.copy_sqlite
    def copy(source, destination):
        result = original(source, destination)
        if source.name == 'app.sqlite':
            state.connections[0].execute("INSERT INTO retained VALUES ('work-2','sent','new-nonce','new-receipt')")
            state.connections[0].commit()
        return result
    monkeypatch.setattr(backup, 'copy_sqlite', copy)
    with pytest.raises(backup.BackupError, match='origen cambió'): make(state)
    assert not state.dest.exists()
    assert state.connections[0].execute('SELECT count(*) FROM retained').fetchone()[0] == 2


def test_lock_replacement_discards_partial_copy_but_preserves_replacement(state, monkeypatch):
    original = backup.copy_sqlite
    def copy(source, destination):
        result = original(source, destination)
        if source.name == 'app.sqlite':
            (state.data / 'orchestrator.lock').unlink()
            (state.data / 'orchestrator.lock').write_text('replacement')
        return result
    monkeypatch.setattr(backup, 'copy_sqlite', copy)
    with pytest.raises(backup.BackupError, match='lock cambió'): make(state)
    assert not state.dest.exists() and (state.data / 'orchestrator.lock').read_text() == 'replacement'


def test_real_application_intents_reservations_and_langgraph_checkpoint_survive(tmp_path):
    from orchestrator.db import DB
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.checkpoint.base import empty_checkpoint
    data = tmp_path / 'var'; data.mkdir()
    db = DB(data / 'app.sqlite')
    jid, _ = db.create_job(dedup_key='original-key', project_id='demo', agent_id='a1', title='Recovery',
                           instructions='Retain actual intent', criteria=['evidence'], created_by='test@example.com')
    db.reserve_next(); db.update_job(jid, status='uncertain')
    db.set_intent(jid, 'send_prompt', 'in_flight', {'receipt': 'original-receipt', 'nonce': db.job(jid)['nonce']})
    with closing(sqlite3.connect(data / 'checkpoints.sqlite')) as conn:
        saver = SqliteSaver(conn); saver.setup()
        checkpoint = empty_checkpoint()
        checkpoint['channel_values'] = {'job_id': jid, 'phase': 'uncertain'}
        saver.put({'configurable': {'thread_id': jid, 'checkpoint_ns': ''}}, checkpoint,
                  {'source': 'input', 'step': 0, 'writes': None, 'parents': {}}, {})
        original_app = list(db.conn().iterdump())
        original_checkpoints = list(conn.iterdump())
        backup.create_backup(data, tmp_path / 'snapshot')
        backup.restore_test(tmp_path / 'snapshot', tmp_path / 'trial')
    for name, original in [('app.sqlite', original_app), ('checkpoints.sqlite', original_checkpoints)]:
        with closing(sqlite3.connect((tmp_path / 'trial/data' / name).as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
            assert list(conn.iterdump()) == original
    with pytest.raises(backup.BackupError): backup.assert_runtime_allowed(tmp_path / 'snapshot/data')


@pytest.mark.parametrize('kind', ['file-symlink', 'directory-symlink', 'hardlink', 'fifo', 'orphan-wal', 'invalid-db'])
def test_unsafe_or_incomplete_source_fails_closed(state, kind):
    if kind == 'file-symlink': (state.data / 'other').symlink_to(state.config)
    elif kind == 'directory-symlink': (state.data / 'other').symlink_to(state.tmp, target_is_directory=True)
    elif kind == 'hardlink': os.link(state.config, state.data / 'other')
    elif kind == 'fifo': os.mkfifo(state.data / 'pipe')
    elif kind == 'orphan-wal': (state.data / 'missing.sqlite-wal').write_bytes(b'wal')
    else: (state.data / 'invalid.sqlite').write_bytes(b'not a database')
    with pytest.raises(backup.BackupError): make(state)
    assert not state.dest.exists()


def test_path_parent_symlink_is_not_followed(state):
    alias = state.tmp / 'alias'; alias.symlink_to(state.data, target_is_directory=True)
    with pytest.raises(backup.BackupError): backup.create_backup(alias, state.dest)
    with pytest.raises(backup.BackupError): backup.create_backup(state.data, alias / 'nested')


@pytest.mark.parametrize('which', ['missing-app', 'missing-checkpoints'])
def test_required_operational_databases_not_optional(tmp_path, which):
    data = tmp_path / 'data'; data.mkdir()
    filename = 'checkpoints.sqlite' if which == 'missing-app' else 'app.sqlite'
    with sqlite3.connect(data / filename) as conn: conn.execute('CREATE TABLE x(v)')
    with pytest.raises(backup.BackupError, match='Faltan'):
        backup.create_backup(data, tmp_path / 'backup')


def test_destinations_are_never_overwritten_or_inside_source(state):
    make(state)
    original = (state.dest / 'manifest.json').read_bytes()
    with pytest.raises(backup.BackupError): make(state)
    with pytest.raises(backup.BackupError): backup.create_backup(state.data, state.data / 'nested')
    with pytest.raises(backup.BackupError): backup.restore_test(state.dest, state.data)
    with pytest.raises(backup.BackupError): backup.restore_test(state.dest, state.data / 'nested')
    with pytest.raises(backup.BackupError): backup.restore_test(state.dest, state.dest / 'nested')
    assert (state.dest / 'manifest.json').read_bytes() == original
    assert (state.data / 'faults.json').read_text() == '{}'


@pytest.mark.parametrize('change', ['bytes', 'missing', 'extra', 'traversal', 'duplicate-path', 'wrong-count', 'wrong-type', 'duplicate-json-key', 'symlink'])
def test_invalid_bundle_never_restores(state, change):
    make(state)
    path = state.dest / 'manifest.json'; doc = json.loads(path.read_bytes())
    if change == 'bytes': (state.dest / 'data/faults.json').write_text('tampered')
    elif change == 'missing': (state.dest / 'data/faults.json').unlink()
    elif change == 'extra': (state.dest / 'data/extra.txt').write_text('not in manifest')
    elif change == 'symlink':
        (state.dest / 'data/faults.json').unlink(); (state.dest / 'data/faults.json').symlink_to(state.data / 'faults.json')
    elif change == 'duplicate-json-key': path.write_text('{"schema":"other",' + path.read_text()[1:])
    else:
        if change == 'traversal': doc['files'][0]['path'] = 'data/../../outside'
        elif change == 'duplicate-path': doc['files'].append(doc['files'][0])
        elif change == 'wrong-count': doc['files'][0]['sqlite']['tables']['retained'] = 0
        elif change == 'wrong-type': doc['files'][0]['kind'] = 'file'
        path.write_text(json.dumps(doc))
    with pytest.raises((backup.BackupError, OSError)):
        backup.restore_test(state.dest, state.tmp / 'trial')
    assert not (state.tmp / 'trial').exists()


def test_restoration_never_opens_live_database_or_calls_any_service(state, monkeypatch):
    make(state)
    real_connect = backup.sqlite3.connect
    def connect(path, *args, **kwargs):
        assert isinstance(path, str) and '?mode=ro&immutable=1' in path
        assert state.data.as_uri() not in path
        return real_connect(path, *args, **kwargs)
    monkeypatch.setattr(backup.sqlite3, 'connect', connect)
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('no service, CLI agent, git or provider call'))
    result = backup.restore_test(state.dest, state.tmp / 'trial')
    assert not result['dispatch_started'] and not result['state_rewritten']


def test_runtime_main_refuses_rehearsal_even_if_copied_config_still_points_to_live_state(state, monkeypatch):
    from orchestrator import __main__ as runtime
    make(state); restored = state.tmp / 'trial'; backup.restore_test(state.dest, restored)
    monkeypatch.setattr(runtime.config_mod, 'load', lambda p: SimpleNamespace(data_dir=state.data))
    monkeypatch.setattr(runtime, 'DB', lambda *a: pytest.fail('no migration or dispatch'))
    assert runtime.main(['--config', str(restored / 'configuration/orchestrator.toml')]) == 1


def test_remote_authority_refuses_restored_data_before_creating_lock(state):
    from orchestrator.remote_bridge import local_authority_lock
    make(state); restored = state.tmp / 'trial'; backup.restore_test(state.dest, restored)
    with pytest.raises(backup.BackupError):
        with local_authority_lock(SimpleNamespace(data_dir=restored / 'data')):
            pytest.fail('no runtime ownership on rehearsal')
    assert not (restored / 'data/orchestrator.lock').exists()


def test_lifecycle_rejects_marker_before_plan_locks_or_service_calls(state, monkeypatch):
    from orchestrator.remote_lifecycle import Lifecycle
    make(state); restored = state.tmp / 'trial'; backup.restore_test(state.dest, restored)
    lifecycle = object.__new__(Lifecycle)
    lifecycle.local = SimpleNamespace(data_dir=state.data)
    lifecycle.state = state.tmp / 'remote-state'
    lifecycle.path = restored / 'configuration/bridge.json'
    monkeypatch.setattr(lifecycle, 'plan', lambda *a: pytest.fail('no local commands from rehearsal'))
    for apply in (False, True):
        with pytest.raises(backup.BackupError): lifecycle.execute('install', apply=apply)


def test_retention_only_recommends_verified_backups_and_does_not_delete(state):
    parent = state.tmp / 'snapshots'; parent.mkdir()
    for index in range(4):
        backup.create_backup(state.data, parent / str(index))
    (parent / 'other').mkdir(); (parent / 'other/file').write_text('unrelated')
    (parent / 'link').symlink_to(parent / '3', target_is_directory=True)
    plan = backup.retention_plan(parent, 2)
    assert plan['keep'] == ['3', '2'] and plan['archive_candidates'] == ['1', '0']
    assert plan['ignored'] == ['link', 'other'] and plan['deleted'] == []
    assert sorted(p.name for p in parent.iterdir()) == ['0', '1', '2', '3', 'link', 'other']
    with pytest.raises(backup.BackupError): backup.retention_plan(parent, 0)


def test_command_line_roundtrip_needs_only_standard_library(state):
    for args in [
        ['create', '--data-dir', str(state.data), '--destination', str(state.dest)],
        ['verify', str(state.dest)],
        ['restore-test', str(state.dest), '--destination', str(state.tmp / 'cli-trial')],
    ]:
        result = subprocess.run([sys.executable, '-m', 'orchestrator.backup', *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)['verified_files'] > 0
        assert 'same-nonce' not in result.stdout and 'do-not-copy-credential' not in result.stdout


def test_operational_backup_keeps_profile_data_and_excludes_review_credentials(state):
    from orchestrator.review_credentials import DIRECTORY, ReviewCredentials
    credentials = ReviewCredentials(state.data / DIRECTORY)
    secret = 'fictional-review-credential-not-for-backups'
    credentials.write(secret)
    manifest = make(state)
    assert DIRECTORY + '/' in manifest['excluded']['data']
    assert not (state.dest / 'data' / DIRECTORY).exists()
    assert all(secret not in json.dumps(file) for file in manifest['files'])
    assert len(list(credentials.root.iterdir())) == 1
