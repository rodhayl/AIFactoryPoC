"""A configured relocated owner must be recoverable with the central snapshot."""
import json
import sqlite3
from pathlib import Path

import pytest

from orchestrator import backup
from test_backup import state, make


def external(state):
    root=state.tmp/'external-owner';root.mkdir(mode=0o700)
    identity={'machine_id':'aio-local','authority_id':'existing-authority'}
    with sqlite3.connect(root/'journal.sqlite') as c:
        c.execute('CREATE TABLE owner(key TEXT PRIMARY KEY,value TEXT)')
        c.executemany('INSERT INTO owner VALUES (?,?)', [('journal_id','same-journal'),('identity',json.dumps(identity))])
        c.execute('CREATE TABLE commands(id TEXT PRIMARY KEY, state TEXT)')
        c.execute("INSERT INTO commands VALUES ('old-dispatch','RECONCILED')")
    pin={**identity,'journal_id':'same-journal','journal_path':str(root/'journal.sqlite'),
         'project_id':'aio','agent_id':'codex','thread_id':'same-thread','project_path':'/fixture/product'}
    with sqlite3.connect(state.data/'app.sqlite') as c:
        c.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
        c.execute('INSERT INTO settings VALUES (?,?)',('local_agent_bridge.owner:aio-local',json.dumps(pin)))
    (root/'retained-result.json').write_text('{"acceptance":"NOT_REVIEWED"}')
    state.config.write_text(state.config.read_text()+'\n[local_agent_bridge]\n'+
          '\n'.join(k+' = '+json.dumps(v) for k,v in {**{k:pin[k] for k in ('machine_id','project_id','agent_id','thread_id','project_path')},'state_dir':str(root)}.items()))
    return root


def test_external_journal_and_results_included_without_manual_flags(state):
    root=external(state);manifest=make(state)
    label=next(k for k,v in manifest['roots'].items() if v==str(root))
    assert (state.dest/label/'retained-result.json').read_bytes()==(root/'retained-result.json').read_bytes()
    with sqlite3.connect(state.dest/label/'journal.sqlite') as c:
        assert c.execute('SELECT * FROM commands').fetchall()==[('old-dispatch','RECONCILED')]
    assert backup.verify_backup(state.dest)==manifest
    trial=state.tmp/'trial';backup.restore_test(state.dest,trial)
    assert (trial/label/'retained-result.json').is_file()


def test_explicit_same_include_is_not_duplicated(state):
    root=external(state);manifest=make(state,includes={'owner':root})
    assert list(manifest['roots'].values()).count(str(root))==1


@pytest.mark.parametrize('change',['no-config','omitted-owner'])
def test_external_pin_cannot_be_silently_omitted(state,change):
    external(state)
    if change=='omitted-owner':
        state.config.write_text('[storage]\ndata_dir = '+json.dumps(str(state.data))+'\n')
    with pytest.raises(backup.BackupError,match='Falta estado externo'):
        backup.create_backup(state.data,state.dest,config=None if change=='no-config' else state.config)
    assert not state.dest.exists()


@pytest.mark.parametrize('change',['missing','pin','journal','identity','symlink'])
def test_external_owner_mismatch_fails_before_publishing_snapshot(state,change):
    root=external(state)
    if change=='missing':(root/'journal.sqlite').rename(root/'retained.sqlite')
    elif change=='pin':
        with sqlite3.connect(state.data/'app.sqlite') as c:c.execute('DELETE FROM settings')
    elif change in ('journal','identity'):
        with sqlite3.connect(root/'journal.sqlite') as c:
            c.execute('UPDATE owner SET value=? WHERE key=?',('"different"' if change=='identity' else 'different',
                       'identity' if change=='identity' else 'journal_id'))
    else:
        (root/'journal.sqlite').rename(root/'real.sqlite');(root/'journal.sqlite').symlink_to(root/'real.sqlite')
    with pytest.raises((backup.BackupError,OSError)):make(state)
    assert not state.dest.exists()
