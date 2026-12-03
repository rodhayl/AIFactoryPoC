import json
import sqlite3
import pytest
from orchestrator import backup
from orchestrator.local_state_migration import StateMigrationError
from test_orchestrator import env
from test_local_agent_bridge import local
from test_native_maintenance import arrange, check
from test_backup import state
from test_backup_external_owner import external


def test_missing_anchor_command_must_reject(local, tmp_path):
    args = arrange(local, tmp_path)
    with local.m.local_bridge.journal.connection() as c:
        c.execute('DELETE FROM commands')
    with pytest.raises(ValueError):
        check(local,args)


def test_closure_metadata_disagrees_with_receipt_must_reject(local, tmp_path):
    args = arrange(local, tmp_path)
    with local.m._closures()._connection() as c:
        c.execute("UPDATE remote_closures SET control_state='FINISHED'")
    assert not local.m._closures().get(args['dispatch_id'])['integrity']
    with pytest.raises(ValueError):
        check(local,args)


def test_explicit_include_without_config_must_reject_wrong_journal(state):
    root=external(state)
    with sqlite3.connect(root/'journal.sqlite') as c:
        c.execute("UPDATE owner SET value='other-journal' WHERE key='journal_id'")
    with pytest.raises(backup.BackupError):
        backup.create_backup(state.data,state.dest,includes={'owner':root})
