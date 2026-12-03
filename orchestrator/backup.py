"""Offline, schema-agnostic snapshots and inert recovery rehearsals.

No DB constructors, migrations, dispatcher, remote transport or service commands.
The caller stops the participating writers; held native locks prevent their return.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import sys
import time
import tomllib
import uuid

SCHEMA = 'aiorchestrator-backup/1'
RESTORE_MARKER = '.aiorchestrator-restore-test'
SQLITE_HEADER = b'SQLite format 3\x00'
LABEL = re.compile(r'[a-z][a-z0-9_-]{0,63}')


class BackupError(ValueError):
    pass


def need(condition, message):
    if not condition:
        raise BackupError(message)


def assert_runtime_allowed(*directories):
    """A rehearsal must not become a dispatcher just by changing data_dir."""
    for directory in directories:
        path = Path(directory).resolve()
        for parent in (path, *path.parents):
            marker = parent / RESTORE_MARKER
            need(not marker.exists() and not marker.is_symlink(),
                 'Restauración de ensayo: no se permite iniciar ni administrar servicios desde esta copia')


def checked_path(path, *, directory=None):
    path = Path(os.path.abspath(path))
    for parent in (*reversed(path.parents), path):
        need(not parent.is_symlink(), 'No se admiten rutas con enlaces simbólicos')
    info = path.stat()
    need(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode),
         'Se esperaba un directorio' if directory else 'Se esperaba un archivo regular')
    if not directory:
        need(info.st_nlink == 1, 'No se admiten archivos con enlaces duros')
    return path


def fingerprint(path):
    info = path.stat()
    def metadata(value):
        return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns,
                value.st_ctime_ns, value.st_uid, value.st_gid, stat.S_IMODE(value.st_mode))
    result = metadata(info)
    if path.name.endswith('-wal'):
        digest = sha256(path)
        need(metadata(path.stat()) == result, 'El WAL cambió durante su inventario')
        return result + (digest,)
    return result


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, value):
    with path.open('x', encoding='utf-8') as stream:
        os.chmod(path, 0o600)
        json.dump(value, stream, sort_keys=True, ensure_ascii=False, indent=2)
        stream.write('\n'); stream.flush(); os.fsync(stream.fileno())


@contextmanager
def exclusive_locks(paths):
    """Reuse, never truncate or unlink, locks honored by the actual writers."""
    with ExitStack() as stack:
        held = []
        for path in sorted({Path(os.path.abspath(p)) for p in paths}):
            checked_path(path.parent, directory=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid(),
                 'Lock de operación no verificable')
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BackupError('Hay un escritor activo; detén y concilia el servicio antes del backup') from None
            held.append((path, fd))
        def verify_locks():
            for path, fd in held:
                current, original = path.stat(), os.fstat(fd)
                need((current.st_dev, current.st_ino) == (original.st_dev, original.st_ino)
                     and original.st_nlink == 1, 'El lock cambió durante la copia')
        yield verify_locks


def inventory(root):
    """Do not follow links. Old backups and lock handles are not live data."""
    if root.is_file():
        checked_path(root)
        if root.name.endswith('.lock') or root.name == 'csrf.key':
            return {}, [root.name]
        files = {root.name: fingerprint(root)}
        with root.open('rb') as stream:
            sqlite = stream.read(16) == SQLITE_HEADER
        if sqlite:
            for suffix in ('-wal', '-shm', '-journal'):
                companion = Path(str(root) + suffix)
                if companion.exists() or companion.is_symlink():
                    checked_path(companion)
                    files[companion.name] = fingerprint(companion)
        return files, []
    files, excluded = {}, []
    for current, dirs, names in os.walk(root, followlinks=False):
        current = Path(current)
        for name in list(dirs):
            path = current / name
            checked_path(path, directory=True)
            if name == 'backups' or (current == root and name == 'review-credentials'):
                excluded.append(path.relative_to(root).as_posix() + '/'); dirs.remove(name)
        for name in names:
            path = checked_path(current / name)
            relative = path.relative_to(root).as_posix()
            if name.endswith('.lock') or name == 'csrf.key':
                excluded.append(relative)
            else:
                files[relative] = fingerprint(path)
    return files, sorted(excluded)


def unchanged(first, second, databases):
    # SQLite's reader lock bookkeeping may touch/create -shm even in mode=ro.
    # It is reconstructible, not committed state. Still compare DB/WAL/journal
    # bytes' metadata and all unrelated paths, including orphan sidecars.
    ephemeral = {name + '-shm' for name in databases}
    wals = {name + '-wal' for name in databases}
    def durable(files):
        result = {}
        for name, value in files.items():
            if name in ephemeral:
                continue
            if name in wals:
                # SQLite may create an empty WAL and, as root, fchown an
                # existing WAL to its unchanged owner even for mode=ro. These
                # operations contain no committed transaction. Keep inode,
                # size, mtime, ownership, permissions and SHA-256 checks; only
                # ctime is incidental for this associated sidecar.
                if value[2] == 0:
                    continue
                value = value[:4] + value[5:]
            result[name] = value
        return result
    return (durable(first[0]) == durable(second[0])
            and first[1] == second[1])


def sqlite_info(path):
    """immutable is safe only for our finished, standalone snapshot, never a live WAL DB."""
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
        need(conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'Snapshot SQLite no íntegro')
        tables = {}
        for (name,) in conn.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"):
            quoted = '"' + name.replace('"', '""') + '"'
            tables[name] = conn.execute('SELECT count(*) FROM ' + quoted).fetchone()[0]
        return {'user_version': conn.execute('PRAGMA user_version').fetchone()[0], 'tables': tables}


def copy_sqlite(source, destination):
    # A bounded SQLite busy retry is needed even offline if an uncooperative writer
    # is holding a transaction. Never copy just the main file or truncate its WAL.
    deadline = time.monotonic() + 30
    def progress(status, remaining, total):
        need(time.monotonic() < deadline, 'SQLite ocupado; copia cancelada sin modificar el origen')
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src:
        with closing(sqlite3.connect(destination)) as dst:
            src.backup(dst, pages=256, progress=progress, sleep=0.05)
            dst.execute('PRAGMA journal_mode=DELETE')
    os.chmod(destination, 0o600)
    return sqlite_info(destination)


def copy_file(source, destination):
    destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with source.open('rb') as inp, destination.open('xb') as out:
        os.chmod(destination, 0o600)
        shutil.copyfileobj(inp, out, length=1024 * 1024)
        out.flush(); os.fsync(out.fileno())


@contextmanager
def new_directory(destination):
    """Reserve a new destination without overwrite; incomplete work never verifies."""
    destination = Path(os.path.abspath(destination))
    checked_path(destination.parent, directory=True)
    need(not destination.exists() and not destination.is_symlink(), 'El destino ya existe; nunca se sobrescribe')
    destination.mkdir(mode=0o700)
    try:
        yield destination
        for current, dirs, files in os.walk(destination, topdown=False):
            for name in files:
                with (Path(current) / name).open('rb') as stream:
                    os.fsync(stream.fileno())
            fsync_dir(current)
        fsync_dir(destination.parent)
    except BaseException:
        # Only our newly-created partial copy, never a source or existing backup.
        shutil.rmtree(destination)
        raise


def disjoint(left, right):
    return left != right and left not in right.parents and right not in left.parents


def pinned_external_roots(data_dir, included_roots):
    """Paths to require, not authority to traverse an unconfigured location."""
    need((data_dir/'app.sqlite').is_file(),'Faltan app.sqlite o checkpoints.sqlite; no es un respaldo operativo completo')
    with closing(sqlite3.connect(checked_path(data_dir/'app.sqlite').as_uri()+'?mode=ro',uri=True)) as c:
        c.execute('PRAGMA query_only=ON')
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
            return set()  # schema-agnostic legacy/recovery fixtures
        roots = set()
        for key,value in c.execute("SELECT key,value FROM settings WHERE key LIKE 'local_agent_bridge.owner:%'"):
            pin = json.loads(value)
            need(isinstance(pin,dict) and isinstance(pin.get('journal_path'),str),
                 'Pin de propietario no interpretable')
            journal = Path(pin['journal_path'])
            need(journal.is_absolute() and journal.name == 'journal.sqlite', 'Ruta de pin no válida')
            root = journal.parent
            if root != data_dir and data_dir not in root.parents:
                need(root in included_roots,
                     'Falta estado externo retenido: aporta la configuración vigente o su include explícito')
                checked_path(journal)
                with closing(sqlite3.connect(journal.as_uri()+'?mode=ro',uri=True)) as jc:
                    jc.execute('PRAGMA query_only=ON')
                    retained = dict(jc.execute('SELECT key,value FROM owner'))
                need(key == 'local_agent_bridge.owner:'+pin.get('machine_id','')
                     and pin.get('journal_id') == retained.get('journal_id')
                     and json.loads(retained.get('identity','null')) ==
                         {k:pin.get(k) for k in ('machine_id','authority_id')},
                     'El include externo no coincide con su pin/journal original')
                roots.add(root)
        return roots


def configured_owner_roots(data_dir, config_path):
    """Include explicit local external state, never discover remote sources.

    Called inside the controller's offline boundary. Every external path must
    match its existing owner pin and journal identity; a missing root is a failed
    operational backup, not an optional omission. No owner is started/rebound.
    """
    raw = tomllib.loads(config_path.read_text(encoding='utf-8'))
    owner = raw.get('local_agent_bridge')
    extras = raw.get('local_project_bridges', [])
    need(owner is None or isinstance(owner,dict), 'Propietario local inválido en configuración')
    need(isinstance(extras,list) and all(isinstance(x,dict) for x in extras), 'Propietarios locales inválidos')
    roots = {}
    for cfg in ([owner] if owner else []) + extras:
        path = cfg.get('state_dir', '')
        if not path:
            continue  # Legacy roots remain within data_dir and are already copied.
        need(isinstance(path,str) and Path(path).is_absolute(), 'Estado externo no absoluto')
        root = checked_path(path,directory=True)
        if root == data_dir or data_dir in root.parents:
            continue
        machine = cfg.get('machine_id')
        need(isinstance(machine,str) and machine, 'Falta propietario explícito de estado externo')
        journal = checked_path(root/'journal.sqlite')
        with closing(sqlite3.connect((data_dir/'app.sqlite').as_uri()+'?mode=ro',uri=True)) as c:
            c.execute('PRAGMA query_only=ON')
            row = c.execute('SELECT value FROM settings WHERE key=?',('local_agent_bridge.owner:'+machine,)).fetchone()
            need(row is not None,'Falta el pin del estado externo')
            pin = json.loads(row[0])
        with closing(sqlite3.connect(journal.as_uri()+'?mode=ro',uri=True)) as c:
            c.execute('PRAGMA query_only=ON')
            retained = dict(c.execute('SELECT key,value FROM owner'))
        need(pin.get('journal_path') == str(journal) and pin.get('machine_id') == machine
             and pin.get('journal_id') == retained.get('journal_id')
             and json.loads(retained.get('identity','null')) ==
                 {'machine_id':machine,'authority_id':pin.get('authority_id')}
             and all(pin.get(k) == cfg.get(k) for k in ('project_id','agent_id','thread_id','project_path')),
             'El estado externo no coincide con su propietario; no se respalda otro journal')
        label = 'attachments/local-owner-'+hashlib.sha256(machine.encode()).hexdigest()[:16]
        need(label not in roots,'Propietario externo duplicado')
        roots[label] = root
    return roots


def create_backup(data_dir, destination, *, config=None, includes=None, locks=()):
    """Snapshot all central state; explicit includes add offline external evidence/state.

    Include owners must be stopped too, and every separate owner lock supplied.
    Referenced repositories, credentials and remote machines are not traversed.
    """
    data_dir = checked_path(data_dir, directory=True)
    assert_runtime_allowed(data_dir)
    destination = Path(os.path.abspath(destination))
    roots = {'data': data_dir}
    for label, root in (includes or {}).items():
        need(LABEL.fullmatch(label) and label not in ('data', 'configuration'), 'Etiqueta de include inválida')
        roots['attachments/' + label] = checked_path(root, directory=Path(root).is_dir())
    config_path = checked_path(config) if config else None
    for label, root in roots.items():
        need(disjoint(root, destination), 'El backup debe quedar fuera de los orígenes')
        for other_label, other in roots.items():
            need(label == other_label or disjoint(root, other), 'Los orígenes no pueden solaparse')
    lock_paths = [data_dir / 'orchestrator.lock', *locks]
    with exclusive_locks(lock_paths) as verify_locks:
        config_before = fingerprint(config_path) if config_path else None
        if config_path:
            for label, root in configured_owner_roots(data_dir,config_path).items():
                need(disjoint(root,destination),'El backup se solapa con el estado externo')
                if root in roots.values():
                    continue  # An explicit include of the exact same root already covers it.
                need(all(disjoint(root,other) for other in roots.values()),
                     'Estado externo parcialmente incluido: usa su raíz completa')
                roots[label] = root
        need(pinned_external_roots(data_dir,set(roots.values())) <= set(roots.values()),
             'Falta estado externo retenido: aporta la configuración vigente o su include explícito')
        before = {label: inventory(root) for label, root in roots.items()}
        need('app.sqlite' in before['data'][0] and 'checkpoints.sqlite' in before['data'][0],
             'Faltan app.sqlite o checkpoints.sqlite; no es un respaldo operativo completo')
        manifest = {'schema': SCHEMA, 'id': str(uuid.uuid4()),
                    'created_at': datetime.now(timezone.utc).isoformat(),
                    'consistency': 'offline-owner-locks-and-unchanged-sources',
                    'roots': {label: str(root) for label, root in roots.items()},
                    'locks': [str(Path(os.path.abspath(p))) for p in lock_paths],
                    'excluded': {}, 'files': []}
        with new_directory(destination) as target:
            write_json(target / RESTORE_MARKER, {'schema': SCHEMA, 'backup_id': manifest['id'],
                                               'purpose': 'offline backup; never start writers'})
            database_names = {}
            for label, root in roots.items():
                files, excluded = before[label]
                excluded = list(excluded)
                source_base = root if root.is_dir() else root.parent
                databases = set()
                for relative in files:
                    with (source_base / relative).open('rb') as stream:
                        if stream.read(16) == SQLITE_HEADER:
                            databases.add(relative)
                database_names[label] = databases
                for relative in sorted(files):
                    if any(relative == db + suffix for db in databases for suffix in ('-wal', '-shm', '-journal')):
                        excluded.append(relative + ' (incorporado por API SQLite)'); continue
                    need(not relative.endswith(('-wal', '-shm', '-journal')),
                         'Sidecar SQLite huérfano; concilia el origen antes de respaldar')
                    source = source_base / relative
                    output = target / label / relative
                    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    item = {'path': label + '/' + relative, 'kind': 'file'}
                    if relative in databases:
                        item.update(kind='sqlite', sqlite=copy_sqlite(source, output))
                    else:
                        need(not relative.endswith(('.sqlite', '.sqlite3', '.db')),
                             'Archivo de base de datos sin cabecera SQLite válida')
                        copy_file(source, output)
                    item.update(size=output.stat().st_size, sha256=sha256(output))
                    manifest['files'].append(item)
                manifest['excluded'][label] = sorted(excluded)
            if config_path:
                output = target / 'configuration' / config_path.name
                copy_file(config_path, output)
                manifest['files'].append({'path': 'configuration/' + config_path.name, 'kind': 'file',
                                          'size': output.stat().st_size, 'sha256': sha256(output)})
            need(all(unchanged(before[label], inventory(root), database_names[label]) for label, root in roots.items())
                 and (not config_path or fingerprint(config_path) == config_before),
                 'El origen cambió durante el backup; no se publica una copia inconsistente')
            verify_locks()
            write_json(target / 'manifest.json', manifest)
            verify_backup(target)
        return manifest


def safe_relative(value):
    need(isinstance(value, str) and value and '\\' not in value, 'Ruta de manifiesto inválida')
    path = PurePosixPath(value)
    need(not path.is_absolute() and path.as_posix() == value and '..' not in path.parts
         and path.parts[0] in ('data', 'configuration', 'attachments'), 'Ruta de manifiesto fuera del backup')
    return path


def verify_backup(directory):
    root = checked_path(directory, directory=True)
    path = checked_path(root / 'manifest.json')
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            need(key not in result, 'Manifiesto con claves duplicadas'); result[key] = value
        return result
    try:
        manifest = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_pairs)
        need(manifest.get('schema') == SCHEMA and isinstance(manifest.get('files'), list), 'Formato de backup desconocido')
        need(str(uuid.UUID(manifest['id'])) == manifest['id'], 'Identidad de backup inválida')
        need(datetime.fromisoformat(manifest['created_at']).utcoffset() is not None, 'Fecha de backup inválida')
        marker = json.loads(checked_path(root / RESTORE_MARKER).read_text(encoding='utf-8'))
        need(marker['schema'] == SCHEMA and marker['backup_id'] == manifest['id'], 'Falta la protección de arranque de la copia')
        seen = set()
        for item in manifest['files']:
            relative = safe_relative(item['path'])
            need(str(relative) not in seen, 'Ruta duplicada en manifiesto'); seen.add(str(relative))
            output = checked_path(root / relative)
            need(type(item['size']) is int and item['size'] >= 0 and output.stat().st_size == item['size']
                 and sha256(output) == item['sha256'], 'Contenido distinto del manifiesto')
            need(item['kind'] in ('sqlite', 'file'), 'Tipo de archivo desconocido')
            if item['kind'] == 'sqlite':
                need(sqlite_info(output) == item['sqlite'], 'Esquema o recuentos SQLite distintos del manifiesto')
        need({'data/app.sqlite', 'data/checkpoints.sqlite'} <= seen, 'Backup operativo incompleto')
        need(all(item['kind'] == 'sqlite' for item in manifest['files']
                 if item['path'] in ('data/app.sqlite', 'data/checkpoints.sqlite')), 'Bases operativas sin validación SQLite')
        actual = set()
        for current, dirs, names in os.walk(root, followlinks=False):
            for name in dirs:
                checked_path(Path(current) / name, directory=True)
            for name in names:
                file = checked_path(Path(current) / name)
                actual.add(file.relative_to(root).as_posix())
        need(actual == seen | {'manifest.json', RESTORE_MARKER}, 'Hay archivos no inventariados en el backup')
        return manifest
    except (KeyError, TypeError, json.JSONDecodeError, sqlite3.DatabaseError) as exc:
        raise BackupError('Manifiesto o SQLite no verificable') from exc


def restore_test(backup, destination):
    """A new inert tree, identical states, no mutable app objects or network calls."""
    backup = checked_path(backup, directory=True)
    destination = Path(os.path.abspath(destination))
    need(disjoint(backup, destination), 'El ensayo debe quedar fuera del backup')
    manifest = verify_backup(backup)
    # Do not restore into or above an original data/evidence/config tree.
    for original in manifest.get('roots', {}).values():
        need(disjoint(Path(original), destination), 'El ensayo no puede solaparse con un origen')
    with new_directory(destination) as target:
        write_json(target / RESTORE_MARKER, {'schema': SCHEMA, 'backup_id': manifest['id'],
                                           'purpose': 'read-only recovery rehearsal; never start writers'})
        for item in manifest['files']:
            relative = safe_relative(item['path'])
            copy_file(backup / relative, target / relative)
            need(sha256(target / relative) == item['sha256'], 'La copia restaurada no coincide')
            if item['kind'] == 'sqlite':
                need(sqlite_info(target / relative) == item['sqlite'], 'SQLite restaurado no verificable')
        write_json(target / 'recovery-report.json', {'backup_id': manifest['id'], 'verified_files': len(manifest['files']),
                    'dispatch_started': False, 'state_rewritten': False, 'runtime_blocked': True})
        # Validate again: tampering during the copy never publishes a good report.
        need(verify_backup(backup) == manifest, 'El backup cambió durante la restauración')
    return {'destination': str(destination), 'backup_id': manifest['id'], 'verified_files': len(manifest['files']),
            'dispatch_started': False, 'state_rewritten': False, 'runtime_blocked': True}


def retention_plan(directory, keep=3):
    """Simple retention is a recommendation, never an automatic irreversible purge."""
    need(type(keep) is int and keep >= 1, 'Conservar al menos un respaldo')
    root = checked_path(directory, directory=True)
    candidates, ignored = [], []
    for child in sorted(root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            ignored.append(child.name); continue
        try:
            manifest = verify_backup(child)
            candidates.append((datetime.fromisoformat(manifest['created_at']), child.name))
        except (BackupError, OSError, ValueError):
            ignored.append(child.name)
    ordered = [name for _, name in sorted(candidates, reverse=True)]
    return {'keep': ordered[:keep], 'archive_candidates': ordered[keep:], 'ignored': ignored,
            'deleted': [], 'policy': 'keep newest verified backups; archive older copies manually after review'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    create = sub.add_parser('create')
    create.add_argument('--data-dir', required=True); create.add_argument('--destination', required=True)
    create.add_argument('--config'); create.add_argument('--include', action='append', default=[], metavar='LABEL=PATH')
    create.add_argument('--lock', action='append', default=[], help='Additional native writer lock, repeatable')
    check = sub.add_parser('verify'); check.add_argument('backup')
    restore = sub.add_parser('restore-test'); restore.add_argument('backup'); restore.add_argument('--destination', required=True)
    retention = sub.add_parser('retention'); retention.add_argument('directory'); retention.add_argument('--keep', type=int, default=3)
    args = parser.parse_args(argv)
    try:
        if args.command == 'create':
            includes = {}
            for entry in args.include:
                label, separator, path = entry.partition('=')
                need(separator and path and label not in includes, 'Include debe ser LABEL=PATH sin duplicados')
                includes[label] = path
            result = create_backup(args.data_dir, args.destination, config=args.config, includes=includes, locks=args.lock)
        elif args.command == 'verify':
            result = verify_backup(args.backup)
        elif args.command == 'restore-test':
            result = restore_test(args.backup, args.destination)
        else:
            result = retention_plan(args.directory, args.keep)
        # No row content, credentials or configuration values printed.
        if args.command in ('create', 'verify'):
            result = {'backup_id': result['id'], 'verified_files': len(result['files']), 'schema': result['schema']}
        print(json.dumps(result, ensure_ascii=False, indent=2)); return 0
    except BackupError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, ValueError, sqlite3.Error):
        print('Operación no completada. Comprueba destino nuevo, locks, permisos e integridad; no se modificó el estado original.', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
