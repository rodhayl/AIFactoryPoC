"""Closed catalogue for approved goal criteria. Never run submitted code or commands."""
from contextlib import ExitStack
from decimal import Decimal, InvalidOperation
import csv
import hashlib
import io
import json
import os
import re
import stat
import zipfile
import zlib

from .goals import digest, enc, need, path

RULES = {
    'artifact_sha256': 'Huella SHA-256 del archivo',
    'artifact_json': 'Campo y valor JSON esperados',
    'artifact_test': 'Prueba registrada',
    'recipient_receipt': 'Retorno terminal del ejecutor vinculado',
}
TESTS = {'json_unique_ids', 'csv_balanced', 'zip_package', 'phase_observation'}
ZIP_LIMIT = 16 * 1024 * 1024
LIMIT = 256 * 1024


def event_message(observation):
    """Keep the journal envelope valid under DB.event's display limit."""
    from .db import EVENT_MESSAGE_LIMIT
    raw = enc(observation)
    if len(raw) <= EVENT_MESSAGE_LIMIT:
        return raw
    summary = {k:observation[k] for k in ("index","criterion","job","receipt","status","by","sha256",
                                          "source_sha256") if k in observation}
    summary.update(detail_sha256=digest(observation), source=observation.get("source","")[:300],
                   observed=observation.get("observed","")[:300])
    if len(enc(summary)) > EVENT_MESSAGE_LIMIT:  # Control characters may expand when escaped.
        summary.update(source="",observed="Detalle extenso. Consulta la evidencia del criterio.")
    return enc(summary)


def historical_observation(message, job, index, proof=None):
    """Read legacy rows without transferring a later attempt's evidence."""
    try:
        row = json.loads(message)
    except (ValueError, TypeError):
        from .db import EVENT_MESSAGE_LIMIT
        if isinstance(proof,dict) and len(message)==EVENT_MESSAGE_LIMIT:
            row = {k:v for k,v in proof.items() if k!="kind"}
            if row.get("job")==job and row.get("index")==index and enc(row).startswith(message):
                return row
        return None
    if isinstance(row,dict) and row.get("job")==job and row.get("index")==index:
        return row
    return None


def pairs(items):
    if len(dict(items)) != len(items):
        raise ValueError('duplicate key')
    return dict(items)


def strict_json(value):
    def invalid(_):
        raise ValueError('non-finite number')
    return json.loads(value, object_pairs_hook=pairs, parse_constant=invalid)


def validate(c):
    if c['kind'] == 'artifact_json':
        try:
            spec = strict_json(c['text'])
        except (ValueError, RecursionError):
            spec = None
        need(isinstance(spec, dict) and set(spec) == {'field','equals'}
             and isinstance(spec['field'], str) and re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_]{0,63}', spec['field'])
             and type(spec['equals']) in (type(None), bool, str, int)
             and len(enc(spec['equals'])) <= 160, 'Indica field y equals con un valor JSON escalar.')
    elif c['kind'] == 'artifact_test':
        need(c['text'] in TESTS, 'Prueba fuera del catálogo autorizado.')
        if c['text'] == 'zip_package':
            need(c['path'].lower().endswith('.zip'), 'Indica el archivo ZIP que recibirá el operador.')
    elif c['kind'] == 'artifact_sha256':
        need(re.fullmatch('[0-9a-f]{64}', c['text']), 'Se requiere el SHA-256 completo.')


def within(rel, allowed):
    return any(rel == root or rel.startswith(root + '/') for root in allowed)


def snapshot(root, rel, *, limit=LIMIT):
    """Open beneath the approved checkout, without links, devices or changing snapshots."""
    parts = path(rel).split('/')
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with ExitStack() as files:
        directory = os.open(root, flags | os.O_DIRECTORY)
        files.callback(os.close, directory)
        for part in parts[:-1]:
            directory = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            files.callback(os.close, directory)
        fd = os.open(parts[-1], flags, dir_fd=directory)
        with os.fdopen(fd, 'rb', buffering=0) as f:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
                raise ValueError('unavailable')
            raw = f.read(limit + 1)
            after = os.fstat(fd)
            if (len(raw) != before.st_size or before.st_ctime_ns != after.st_ctime_ns
                    or after.st_nlink != 1):
                raise ValueError('unstable')
            return raw


def evaluate(c, raw):
    """Evaluate only supplied bytes. Keep sensitive or complex values out of the ledger."""
    fingerprint = hashlib.sha256(raw).hexdigest()
    if c['kind'] == 'artifact_sha256':
        return fingerprint == c['text'], fingerprint
    if c['kind'] == 'artifact_test' and c['text'] == 'zip_package':
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as package:
                files = package.infolist()
                if (not 0 < len(files) <= 512 or not any(not f.is_dir() and f.file_size for f in files)
                        or sum(f.file_size for f in files) > 64*1024*1024
                        or len({f.filename.casefold() for f in files}) != len(files)):
                    return False, 'ZIP vacío, ambiguo o fuera de los límites'
                for f in files:
                    name = f.filename.removesuffix('/')
                    if (not name or any(v in ('', '.', '..') for v in name.split('/'))
                            or any(ch in name for ch in ('\\', ':')) or f.flag_bits & 1
                            or stat.S_ISLNK(f.external_attr >> 16)
                            or f.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                        return False, 'Entrada ZIP no admitida'
                if package.testzip() is None:
                    return True, f'ZIP legible con {len(files)} entradas'
        except (zipfile.BadZipFile, ValueError, OSError, RuntimeError, EOFError, zlib.error):
            pass
        return False, 'ZIP dañado o ilegible'
    try:
        text = raw.decode('utf-8')
        if c['kind'] == 'artifact_json':
            spec = strict_json(c['text'])
            obj = strict_json(text)
            if not isinstance(obj, dict) or spec['field'] not in obj:
                return False, 'Campo ausente'
            value = obj[spec['field']]
            same = type(value) is type(spec['equals']) and value == spec['equals']
            # An arbitrary string in a project file can contain private data.
            observed = enc(value) if same or type(value) in (bool, type(None), int) else 'Valor distinto'
            return same, observed[:180]
        if c['text'] == 'json_unique_ids':
            rows = strict_json(text)
            if not isinstance(rows, list) or not rows:
                return False, 'Se esperaba una lista con filas'
            ids = [row.get('id') for row in rows if isinstance(row, dict)]
            valid = len(ids) == len(rows) and all(type(v) is str and v.strip() for v in ids)
            unique = valid and len(set(ids)) == len(ids)
            return unique, f'{len(rows)} filas, identificadores válidos y únicos: ' + ('sí' if unique else 'no')
        table = csv.reader(io.StringIO(text), strict=True)
        if next(table, []) != ['debe','haber']:
            return False, 'Cabecera distinta de debe,haber'
        balance = 0
        count = 0
        for row in table:
            if len(row) != 2 or not all(re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,2})?', v) for v in row):
                return False, 'Importe o columnas inválidos'
            balance += int(Decimal(row[0])*100) - int(Decimal(row[1])*100)
            count += 1
        return count > 0 and balance == 0, f'{count} filas, diferencia en céntimos: {balance}'
    except (ValueError, UnicodeError, RecursionError, csv.Error, InvalidOperation):
        return False, 'Formato inválido'


def observe(c, repo, auth, head, receipt):
    from .goal_git import file_bytes
    if c['kind'] == 'recipient_receipt':
        return dict(status='met', observed='Retorno terminal correlacionado', source=receipt)
    rel = c['path']
    source = rel
    limit = ZIP_LIMIT if c.get("text") == "zip_package" and c["kind"] == "artifact_test" else LIMIT
    try:
        if not repo or not within(rel, auth.get('allowed_paths', [])):
            raise ValueError
        if head:
            from .goal_git import git
            source = head + ':' + rel
            # An absent path in an immutable commit is a fact; a symlink or an
            # oversized blob is an unreadable source, not a false comparison.
            if not git(repo, 'ls-tree',head,'--',rel):
                return dict(status='contradicted', observed='Archivo ausente', source=source)
            raw = file_bytes(repo, head, rel, max_bytes=limit)
            if raw is None or len(raw) > limit:
                raise ValueError
        elif auth.get('new_checkout') == str(repo) and not auth.get('destination'):
            raw = snapshot(repo, rel, limit=limit)
        else:
            raise ValueError
    except FileNotFoundError:
        return dict(status='contradicted', observed='Archivo ausente', source=source)
    except (ValueError, OSError, RuntimeError):
        return dict(status='unknown', observed='Sin lectura autorizada y verificable', source=source)
    ok, observed = evaluate(c,raw)
    return dict(status='met' if ok else 'contradicted', source=source, observed=observed,
                sha256=hashlib.sha256(raw).hexdigest())
