"""Real WAL bytes and ownership metadata; no live application or normalized states."""
import os
import sqlite3
from pathlib import Path

import pytest

from orchestrator import backup
from test_backup import state, make, contents


def test_same_owner_wal_metadata_change_preserves_snapshot(state, monkeypatch):
    original = backup.copy_sqlite
    def copy(source, destination):
        result = original(source, destination)
        wal = Path(str(source) + '-wal')
        if wal.exists():
            # Like root SQLite's fchown to the current uid/gid: ctime changes,
            # without changing bytes, mtime, identity, owner or permissions.
            os.chmod(wal, wal.stat().st_mode & 0o7777)
        return result
    monkeypatch.setattr(backup, 'copy_sqlite', copy)
    make(state)
    assert contents(state.dest/'data/app.sqlite')[0][1] == 'uncertain'
    backup.verify_backup(state.dest)


@pytest.mark.parametrize('mutation', ['retimestamped-bytes', 'permissions', 'replacement'])
def test_wal_durable_changes_still_reject_partial_copy(state, monkeypatch, mutation):
    original = backup.copy_sqlite
    def copy(source, destination):
        result = original(source, destination)
        if source.name == 'app.sqlite':
            wal = Path(str(source) + '-wal'); before = wal.stat()
            if mutation == 'retimestamped-bytes':
                raw = bytearray(wal.read_bytes()); raw[-1] ^= 1; wal.write_bytes(raw)
            elif mutation == 'permissions':
                os.chmod(wal, (before.st_mode & 0o777) ^ 0o040)
            else:
                replacement = state.tmp/'replacement'; replacement.write_bytes(wal.read_bytes())
                os.chmod(replacement, before.st_mode & 0o777); os.replace(replacement, wal)
            os.utime(wal, ns=(before.st_atime_ns, before.st_mtime_ns))
        return result
    monkeypatch.setattr(backup, 'copy_sqlite', copy)
    with pytest.raises(backup.BackupError, match='origen cambió'):
        make(state)
    assert not state.dest.exists()


@pytest.mark.parametrize('new_transaction', [False, True])
def test_new_empty_associated_wal_is_transient_but_nonempty_is_not(state, monkeypatch, new_transaction):
    idle = state.data/'idle.sqlite'
    with sqlite3.connect(idle) as conn:
        conn.execute('pragma journal_mode=WAL'); conn.execute('create table preserved(x)')
    # Explicitly close the fixture owner; backup never closes somebody else's DB.
    conn.close()
    assert not Path(str(idle)+'-wal').exists()
    original = backup.copy_sqlite
    def copy(source, destination):
        result = original(source, destination)
        if source == idle:
            Path(str(source)+'-wal').write_bytes(b'changed' if new_transaction else b'')
        return result
    monkeypatch.setattr(backup, 'copy_sqlite', copy)
    if new_transaction:
        with pytest.raises(backup.BackupError, match='origen cambió'):
            make(state)
        assert not state.dest.exists()
    else:
        make(state); backup.verify_backup(state.dest)
