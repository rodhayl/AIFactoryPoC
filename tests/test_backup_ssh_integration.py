"""The backup runtime fence must precede SSH plans, journals and central intents."""
import json
import shutil

import pytest

from orchestrator.backup import BackupError, RESTORE_MARKER
from orchestrator.remote_admin import handle
from orchestrator.remote_machines import RemoteMachineError
from test_remote_lifecycle import machine  # noqa: F401
from test_remote_admin_protocol import request, plan
from test_remote_admin_ssh import admin, prepare, apply  # noqa: F401


@pytest.mark.parametrize('applying', [False, True])
def test_copied_bridge_config_cannot_write_original_admin_journal_or_run_plan(machine, applying):
    m = machine
    root = m.tmp / 'rehearsal'; root.mkdir()
    (root / RESTORE_MARKER).write_text('{}')
    original = m.config
    m.config = root / 'bridge.json'; shutil.copyfile(original, m.config)
    r = {**request(m), 'apply': applying}
    with pytest.raises(BackupError): handle(r, lambda *a, **k: m.lifecycle())
    assert not (m.tmp / 'state').exists() and not m.unit.exists() and not m.calls


@pytest.mark.parametrize('source', ['data', 'state'])
def test_original_config_pointing_at_restored_paths_cannot_start_admin(machine, source):
    m = machine
    root = m.tmp / 'rehearsal'; root.mkdir(); (root / RESTORE_MARKER).write_text('{}')
    if source == 'data':
        m.local.data_dir = root / 'var'
    else:
        raw = json.loads(m.config.read_text()); raw['state_dir'] = str(root / 'state')
        m.config.write_text(json.dumps(raw))
    with pytest.raises(BackupError): plan(m, request(m))
    assert not m.calls and not (root / 'state').exists() and not (root / 'var').exists()


def test_central_rehearsal_never_creates_prepare_attempt_or_native_lock(admin):
    data = admin.manager.cfg.data_dir
    (data / RESTORE_MARKER).write_text('{}')
    before = admin.records('machine')
    with pytest.raises(RemoteMachineError, match='ensayo'): prepare(admin)
    assert admin.records('machine') == before and not admin.transport.calls
    assert not (data / '.remote-admin-machine.lock').exists()


def test_central_rehearsal_never_changes_prepared_attempt_or_calls_apply(admin):
    record = prepare(admin)
    before = admin.records('machine'); calls = list(admin.transport.calls)
    (admin.manager.cfg.data_dir / RESTORE_MARKER).write_text('{}')
    with pytest.raises(RemoteMachineError, match='ensayo'): apply(admin, record)
    assert admin.records('machine') == before and admin.transport.calls == calls
