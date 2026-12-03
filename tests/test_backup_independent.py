import json
from pathlib import Path
import sqlite3
import pytest
from orchestrator import backup
from test_backup import state, make, contents


def test_uncommitted_changes_are_not_restored(state):
    state.connections[0].execute("INSERT INTO retained VALUES ('not-committed','sent','new','new')")
    make(state)
    restored = state.tmp/'trial'
    backup.restore_test(state.dest,restored)
    assert [r[0] for r in contents(restored/'data/app.sqlite')] == ['work-1']
    assert state.connections[0].execute('SELECT count(*) FROM retained').fetchone()[0] == 2
    state.connections[0].rollback()


@pytest.mark.parametrize('value', ['/tmp/outside','data/../app.sqlite','data//app.sqlite','data/./app.sqlite','attachments/x/../../outside','data\\app.sqlite'])
def test_manifest_unsafe_paths_leave_target_and_source_untouched(state,value):
    make(state)
    path=state.dest/'manifest.json';m=json.loads(path.read_text())
    m['files'][0]['path']=value;path.write_text(json.dumps(m))
    with pytest.raises((backup.BackupError,OSError)):
        backup.restore_test(state.dest,state.tmp/'bad-target')
    assert not (state.tmp/'bad-target').exists()
    assert state.connections[0].execute('SELECT count(*) FROM retained').fetchone()[0]==1


def test_restore_interruption_does_not_publish_report_or_damage_backup(state,monkeypatch):
    make(state);manifest=(state.dest/'manifest.json').read_bytes()
    original=backup.copy_file;copies=0
    def fail_second(source,destination):
        nonlocal copies
        copies+=1
        if copies==2:raise KeyboardInterrupt('simulated operator interrupt')
        return original(source,destination)
    monkeypatch.setattr(backup,'copy_file',fail_second)
    with pytest.raises(KeyboardInterrupt):backup.restore_test(state.dest,state.tmp/'interrupted')
    assert not (state.tmp/'interrupted').exists()
    assert (state.dest/'manifest.json').read_bytes()==manifest
    backup.verify_backup(state.dest)


def test_restore_existing_empty_directory_and_symlink_never_overwritten(state):
    make(state)
    existing=state.tmp/'existing';existing.mkdir()
    alias=state.tmp/'alias';alias.symlink_to(existing,target_is_directory=True)
    for destination in (existing,alias):
        with pytest.raises(backup.BackupError):backup.restore_test(state.dest,destination)
    assert list(existing.iterdir())==[] and alias.is_symlink()


def test_broken_guard_symlink_blocks_runtime_before_state_directory_exists(tmp_path):
    root=tmp_path/'trial';root.mkdir()
    (root/backup.RESTORE_MARKER).symlink_to(root/'missing-marker')
    with pytest.raises(backup.BackupError):backup.assert_runtime_allowed(root/'new/data')
    assert not (root/'new').exists()


def test_archive_sidecar_symlink_is_never_followed(state):
    make(state)
    outsider=state.tmp/'outside';outsider.write_text('preserve')
    (state.dest/'data/app.sqlite-wal').symlink_to(outsider)
    with pytest.raises(backup.BackupError):backup.verify_backup(state.dest)
    assert outsider.read_text()=='preserve'


def test_abrupt_child_exit_preserves_source_and_partial_never_verifies(state):
    import os, subprocess, sys
    code='''import os,sys
from orchestrator import backup
original=backup.copy_file
def crash(source,destination):
    original(source,destination)
    os._exit(23)
backup.copy_file=crash
backup.create_backup(sys.argv[1],sys.argv[2])
'''
    child=subprocess.run([sys.executable,'-c',code,str(state.data),str(state.dest)],env=os.environ.copy(),capture_output=True)
    assert child.returncode==23 and state.dest.exists()
    with pytest.raises((backup.BackupError,OSError)):backup.verify_backup(state.dest)
    assert state.connections[0].execute('SELECT count(*) FROM retained').fetchone()[0]==1
    assert (state.data/'faults.json').read_text()=='{}'
