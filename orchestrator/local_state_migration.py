"""One explicit offline relocation of a drained legacy local owner's journal.

No transport, authority, task, acceptance or product changes. The operator keeps
the controller stopped through this call AND the state_dir configuration edit.
The original state remains recovery material. A crash fails closed at the old
pin/config boundary; the same verified staged destination can be reconciled.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat

from . import backup
from .control import canonical
from .native_binding_migration import _terminal, _correction_resolved, _evidence


class StateMigrationError(ValueError):
    pass


def need(ok, message='Estado local no conciliado; conserva origen y copia'):
    if not ok:
        raise StateMigrationError(message)


def _private_directory(path):
    info = path.lstat()
    need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
         and not info.st_mode & 0o077, 'Falta directorio privado del propietario existente')


def _rows(path, *, drained=False):
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as c:
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA query_only=ON'); c.execute('BEGIN')
        owner = dict(c.execute('SELECT key,value FROM owner'))
        need('identity' in owner and 'journal_id' in owner)
        if drained:
            commands = [dict(r) for r in c.execute('SELECT * FROM commands')]
            need(all(_terminal(r) for r in commands), 'El propietario conserva trabajo activo o incierto')
            for command in commands:
                need(all(_correction_resolved(dict(r), command) for r in c.execute(
                    'SELECT * FROM result_corrections WHERE dispatch_id=?', (command['command_id'],))),
                    'Hay correcciones pendientes')
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'clarification_answers' in tables:
                from .terminal_clarification import answer_drained
                by_id = {r['command_id']:r for r in commands}
                need(all(r['dispatch_id'] in by_id and answer_drained(c, by_id[r['dispatch_id']], dict(r))
                         for r in c.execute('SELECT * FROM clarification_answers')),
                     'Hay respuestas inciertas sin conciliación terminal')
            if 'native_turns' in tables:
                need(all(r[0] in ('RECONCILED','PRE_SEND_REJECTED') for r in c.execute(
                    'SELECT state FROM native_turns')), 'Hay turnos nativos sin conciliar')
            from .continuation_messages import drained as continuations_drained
            need(continuations_drained(c), 'Hay continuaciones con efectos inciertos')
        snapshot = []
        for name, sql in c.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"):
            quoted = '"'+name.replace('"','""')+'"'
            rows = [[{'bytes':v.hex()} if isinstance(v, bytes) else v for v in r]
                    for r in c.execute('SELECT * FROM '+quoted)]
            snapshot.append([name, sql, sorted(rows, key=lambda r:canonical(r))])
        c.rollback()
    return owner, hashlib.sha256(canonical(snapshot)).hexdigest()


def _queue_drained(connection, local):
    """Terminal status alone cannot discard an outstanding reservation."""
    from .db import DB
    need(connection.execute("SELECT id FROM jobs WHERE project_id=? AND status NOT IN ('succeeded','failed','cancelled')",
                            (local.project_id,)).fetchone() is None,
         'La cola del propietario no está drenada')
    job = {'project_id':local.project_id,'agent_id':local.agent_id,
           'target_json':json.dumps({'mode':'remote_machine','machine_id':local.machine_id,
                                    'thread_id':local.thread_id})}
    resources = set(DB.resources(job))
    resources.update(DB.resources({**job,'target_json':'{}'}))
    need(not any(r['resource'] in resources or r['project_id'] == local.project_id
                 for r in connection.execute('SELECT r.resource,j.project_id FROM reservations r LEFT JOIN jobs j ON j.id=r.job_id')),
         'El propietario conserva una reserva; no se libera por mantenimiento')


def relocate_local_state(db, cfg, machine_id, destination, *, expected_owner_sha256, evidence):
    """Maintained offline pin CAS after byte/logical-copy verification.

    This is not a binding handover. After success add only returned state_dir to
    the same owner's TOML under the STILL CLOSED maintenance boundary. Transport
    migration remains record_handover's separate operation. Never call for022
    while its owner is active. No source deletion, restore-test activation, or
    raw SQL from an installation script is needed.
    """
    configs = [cfg.local_agent_bridge, *getattr(cfg, 'local_project_bridges', ())]
    matches = [c for c in configs if c and c.machine_id == machine_id]
    need(len(matches) == 1); local = matches[0]
    target = Path(destination)
    need(target.is_absolute() and target.resolve() == target and
         target != Path(local.project_path) and Path(local.project_path) not in target.parents)
    backup.checked_path(target.parent, directory=True)
    key = 'local_agent_bridge.owner:'+machine_id
    request = {'machine_id':machine_id,'target':str(target),'old_pin_sha256':expected_owner_sha256}
    request_hash = hashlib.sha256(canonical(request)).hexdigest()
    audit_key = 'local_agent_bridge.state_relocation:'+request_hash
    prior = db.one('SELECT value FROM settings WHERE key=?', (audit_key,))
    current = db.one('SELECT value FROM settings WHERE key=?', (key,))
    need(current is not None)
    if prior:
        record = json.loads(prior['value'])
        need(current['value'] == record['new_owner'], 'El pin cambió después del traslado')
        _private_directory(target)
        return record  # Readback only: never re-copy a now active journal.
    need(not local.state_dir, 'Este procedimiento sólo traslada el estado legacy inicial')
    need(hashlib.sha256(current['value'].encode()).hexdigest() == expected_owner_sha256,
         'El pin original cambió; no se sustituye')
    old = json.loads(current['value']); source = Path(old['journal_path']).parent
    need(source.resolve() == source and backup.disjoint(source,target))
    _private_directory(source)
    need(all(old[k] == getattr(local,k) for k in ('machine_id','project_id','agent_id','thread_id','project_path')))
    _evidence(evidence, {'thread_id':local.thread_id,'project_path':local.project_path})
    lock = cfg.data_dir/'orchestrator.lock'
    need(lock.is_file() and not lock.is_symlink(), 'Falta el lock existente del controlador')
    with backup.exclusive_locks([lock]):
        _queue_drained(db.conn(),local)
        journal = source/'journal.sqlite'
        backup.checked_path(journal)
        owner, logical = _rows(journal, drained=True)
        need(owner['journal_id'] == old['journal_id'] and json.loads(owner['identity']) ==
             {k:old[k] for k in ('machine_id','authority_id')})
        before = backup.inventory(source)
        need(not before[1], 'El estado contiene exclusiones; requiere conservación explícita')
        marker = target/'native-state-transfer.json'
        if target.exists():
            _private_directory(target)
            need(marker.is_file() and not marker.is_symlink())
            staged = json.loads(marker.read_text())
            need(staged['request'] == request and staged['logical_sha256'] == logical)
        else:
            with backup.new_directory(target):
                files = []
                for relative in sorted(before[0]):
                    if relative in ('journal.sqlite-wal','journal.sqlite-shm','journal.sqlite-journal'):
                        continue
                    need(not relative.endswith(('-wal','-shm','-journal')))
                    src, dst = source/relative, target/relative
                    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    if relative == 'journal.sqlite': backup.copy_sqlite(src,dst)
                    else: backup.copy_file(src,dst)
                    files.append({'path':relative,'sha256':backup.sha256(dst)})
                staged = {'request':request,'logical_sha256':logical,'files':files}
                backup.write_json(marker,staged)
        need(backup.unchanged(before,backup.inventory(source),{'journal.sqlite'}))
        actual, excluded = backup.inventory(target)
        expected_paths = set(before[0]) - {'journal.sqlite-wal','journal.sqlite-shm','journal.sqlite-journal'}
        need(not excluded and {f['path'] for f in staged['files']} == expected_paths
             and set(actual) == expected_paths|{'native-state-transfer.json'})
        for item in staged['files']:
            need(backup.sha256(target/item['path']) == item['sha256'])
            if item['path'] != 'journal.sqlite':
                need(backup.sha256(source/item['path']) == item['sha256'])
        need(_rows(target/'journal.sqlite')[0:2] == (owner,logical))
        new = {**old,'journal_path':str(target/'journal.sqlite')}
        record = {**request,'old_owner':current['value'],'new_owner':canonical(new).decode(),
                  'journal_id':owner['journal_id'],'logical_sha256':logical,'evidence':evidence,
                  'configuration_delta':{'state_dir':str(target)}}
        with db.tx() as c:
            row = c.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
            need(row and row[0] == current['value'],'El pin cambió durante el traslado')
            _queue_drained(c,local)
            c.execute('UPDATE settings SET value=? WHERE key=?',(record['new_owner'],key))
            c.execute('INSERT INTO settings(key,value) VALUES (?,?)',(audit_key,canonical(record).decode()))
        return record
