"""Evidence-bound documentary resolutions, separate from execution and acceptance.

Reads are SELECT-only. An explicit operator import appends annotations in the
existing settings store. No title matching, latest-success heuristic, dispatch,
receipt correction, dependency change, or acceptance is performed here.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
from urllib.parse import quote, urlsplit

from .db import now

PREFIX = 'history_resolution.v1:'
SHA = re.compile(r'^[0-9a-f]{64}$')
ID = re.compile(r'^[A-Za-z0-9_-]{1,128}$')
LABELS = {'resolved': 'Fallo histórico · resolución documentada',
          'partial': 'Fallo histórico · corrección parcial',
          'stale': 'Fallo histórico · resolución por comprobar',
          'unlinked': 'Fallo registrado · sin resolución vinculada'}


class ResolutionError(ValueError):
    pass


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _text(value):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 and c not in '\n\t' for c in value):
        raise ResolutionError('Texto de resolución no válido')
    return value


def _reference(value):
    if not isinstance(value, dict) or set(value) != {'job_id', 'receipt_sha256'}:
        raise ResolutionError('Referencia de ejecución no válida')
    if not isinstance(value['job_id'], str) or not ID.fullmatch(value['job_id']) or not SHA.fullmatch(str(value['receipt_sha256'])):
        raise ResolutionError('Identidad o huella de recibo no válida')


def validate(record):
    required = {'id', 'original', 'successors', 'state', 'summary', 'resolved_scope', 'remaining', 'evidence', 'expected_previous'}
    if not isinstance(record, dict) or set(record) != required:
        raise ResolutionError('Registro de resolución no válido')
    if not isinstance(record['id'], str) or not ID.fullmatch(record['id']):
        raise ResolutionError('Identificador de anotación no válido')
    _reference(record['original'])
    if not isinstance(record['successors'], list):
        raise ResolutionError('Sucesores no válidos')
    for reference in record['successors']:
        _reference(reference)
    ids = [r['job_id'] for r in record['successors']]
    if len(ids) != len(set(ids)) or record['original']['job_id'] in ids:
        raise ResolutionError('Vínculos repetidos o autorreferentes')
    if record['state'] not in ('resolved', 'partial'):
        raise ResolutionError('Estado documental no válido')
    for field in ('summary', 'resolved_scope'):
        _text(record[field])
    if not isinstance(record['remaining'], list):
        raise ResolutionError('Pendientes no válidos')
    for pending in record['remaining']:
        _text(pending)
    if record['state'] == 'resolved' and (record['remaining'] or not ids):
        raise ResolutionError('Una resolución completa exige sucesor y ningún pendiente')
    if record['state'] == 'partial' and not record['remaining']:
        raise ResolutionError('La corrección parcial debe conservar sus pendientes')
    if record['expected_previous'] is not None and not ID.fullmatch(str(record['expected_previous'])):
        raise ResolutionError('Revisión anterior no válida')
    if not isinstance(record['evidence'], list) or not record['evidence']:
        raise ResolutionError('Falta evidencia documental explícita')
    for proof in record['evidence']:
        if not isinstance(proof, dict) or set(proof) != {'label', 'url', 'sha256'}:
            raise ResolutionError('Referencia documental no válida')
        _text(proof['label'])
        url = proof['url']
        if not isinstance(url, str) or any(c.isspace() for c in url) or '\\' in url:
            raise ResolutionError('URL de evidencia no válida')
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query:
            raise ResolutionError('La evidencia requiere un enlace HTTPS sin credenciales ni parámetros')
        if not SHA.fullmatch(str(proof['sha256'])):
            raise ResolutionError('Falta la huella del documento comprobado')
    return record


def _pin(db, ref, manager=None):
    """Bind retained identity and receipt, excluding acceptance and volatile UI data."""
    row = db.job(ref['job_id'])
    if row is None:
        raise ResolutionError('No se conserva una ejecución vinculada')
    job = dict(row)
    result = json.loads(job['result_json'] or '{}')
    target = json.loads(job['target_json'] or '{}')
    if not isinstance(result, dict) or not isinstance(target, dict):
        raise ResolutionError('Resultado o destino no interpretable')
    if job['status'] not in ('failed', 'succeeded') or job['finished_at'] is None:
        raise ResolutionError('El vínculo no acredita una ejecución terminada')
    if target.get('mode') == 'remote_machine':
        if manager is None:
            raise ResolutionError('No se puede comprobar el recibo remoto retenido')
        dispatch = result.get('remote_dispatch_id')
        closure = manager._closures().get(dispatch, missing_ok=True)
        execution = result.get('execution') or {}
        ident = (closure or {}).get('identity') or {}
        if (not closure or not closure.get('integrity') or closure.get('receipt_sha256') != ref['receipt_sha256']
                or closure.get('technical_status') != job['status']
                or any(ident.get(k) != target.get(k) for k in ('machine_id', 'project_id', 'agent_id', 'thread_id'))
                or ident.get('task_id') != job['task_id'] or ident.get('dispatch_id') != dispatch
                or execution.get('dispatch_id') != dispatch or execution.get('receipt_sha256') != ref['receipt_sha256']
                or execution.get('state') != 'finished' or execution.get('turn_released') is not True
                or execution.get('technical_status') != job['status']):
            raise ResolutionError('Cambió el recibo remoto o su identidad no se puede comprobar')
        receipt = closure['receipt']
        receipt_time = execution.get('finished_at')
    else:
        data = result.get('data') or {}
        if (not isinstance(data, dict) or result.get('sha256') != ref['receipt_sha256']
                or data.get('job_id') != job['id'] or data.get('nonce') != job['nonce']
                or data.get('status') != ('completed' if job['status'] == 'succeeded' else 'failed')
                or (job['status'] == 'succeeded' and result.get('ok') is not True)):
            raise ResolutionError('Recibo local no vinculado o sin resultado técnico válido')
        receipt, receipt_time = data, job['finished_at']
    if type(receipt_time) not in (int, float) or not math.isfinite(receipt_time):
        raise ResolutionError('Fecha terminal no válida')
    identity = {k: job[k] for k in ('id', 'nonce', 'task_id', 'task_revision', 'project_id', 'agent_id', 'instructions', 'criteria_json', 'status')}
    identity.update(target=target, receipt=receipt, receipt_sha256=ref['receipt_sha256'], finished_at=receipt_time)
    return dict(job_id=job['id'], project_id=job['project_id'], status=job['status'], finished_at=receipt_time,
                fingerprint=hashlib.sha256(_json(identity).encode()).hexdigest())


def _stored(db, job_id):
    prefix = PREFIX + job_id + ':'
    return db.rows('SELECT key,value FROM settings WHERE substr(key,1,?)=? ORDER BY key', (len(prefix), prefix))


def _bound(db, record, manager):
    pins = [_pin(db, record['original'], manager), *[_pin(db, ref, manager) for ref in record['successors']]]
    if pins[0]['status'] != 'failed':
        raise ResolutionError('La anotación original no corresponde a un fallo histórico')
    if record['state'] == 'resolved' and any(p['status'] != 'succeeded' for p in pins[1:]):
        raise ResolutionError('No todos los sucesores tienen éxito técnico')
    if any(p['finished_at'] <= pins[0]['finished_at'] for p in pins[1:]):
        raise ResolutionError('El sucesor no es posterior al fallo')
    return pins


def register(db, record, *, by, manager=None, _connection=None):
    """Explicit, idempotent import by the authorized operator, never called by GET."""
    validate(record)
    _text(by)
    with (db.tx() if _connection is None else contextlib.nullcontext(_connection)) as c:
        rows = _stored(db, record['original']['job_id'])
        history = [json.loads(r['value']) for r in rows]
        duplicate = next((r for r in history if r['record']['id'] == record['id']), None)
        if duplicate:
            if duplicate['record'] != record or duplicate['by'] != by:
                raise ResolutionError('La identidad ya pertenece a otra anotación')
            return dict(duplicate=True, sequence=duplicate['sequence'])
        previous = history[-1]['record']['id'] if history else None
        if previous != record['expected_previous']:
            raise ResolutionError('La anotación cambió; concilia la revisión vigente antes de añadir otra')
        pins = _bound(db, record, manager)
        sequence = len(history) + 1
        value = dict(record=record, pins=pins, by=by, at=now(), sequence=sequence)
        key = PREFIX + record['original']['job_id'] + ':' + f'{sequence:012d}'
        c.execute('INSERT INTO settings(key,value) VALUES (?,?)', (key, _json(value)))
        db.event(record['original']['job_id'], 'history_resolution',
                 f"Anotación documental {record['id']} ({record['state']}) por {by}; sin cambiar ejecución ni aceptación", c)
        return dict(duplicate=False, sequence=sequence)


def project(db, job_id, *, manager=None):
    row = db.job(job_id)
    if row is None or row['status'] != 'failed':
        return None
    out = dict(state='unlinked', label=LABELS['unlinked'], resolved=False, record=None, history_count=0,
               next_step='Consulta el fallo original. Un éxito posterior no prueba por sí solo que se haya resuelto.')
    rows = _stored(db, job_id)
    if not rows:
        return out
    out['history_count'] = len(rows)
    try:
        saved = json.loads(rows[-1]['value'])
        record = validate(saved['record'])
        if record['original']['job_id'] != job_id or _bound(db, record, manager) != saved['pins']:
            raise ResolutionError('Cambió la evidencia vinculada')
        out.update(state=record['state'], label=LABELS[record['state']], resolved=record['state'] == 'resolved',
                   record=record, by=saved['by'], at=saved['at'], sequence=saved['sequence'],
                   successors=[dict(**ref, href='/jobs/' + quote(ref['job_id'], safe='')) for ref in record['successors']],
                   next_step=('Consulta la resolución posterior y su evidencia. No repitas el encargo por este fallo histórico.'
                              if record['state'] == 'resolved' else 'Hay avances documentados, pero quedan pendientes. Consulta el trabajo de continuación sin duplicarlo.'))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        out.update(state='stale', label=LABELS['stale'],
                   next_step='La anotación se conserva, pero su evidencia o identidad no se puede comprobar. Concilia el registro antes de dar el fallo por resuelto.')
    return out


def register_batch(db, records, *, by, manager=None, apply=False):
    """All-or-nothing operator import. Preview validates the same pins and CAS."""
    if not isinstance(records, list):
        raise ResolutionError('El documento debe contener una lista de anotaciones')
    results = []
    with db.tx() as c:
        # A dry run validates the same CAS/idempotency path, then rolls it back.
        if not apply:
            c.execute('SAVEPOINT history_preview')
        for record in records:
            result = register(db, record, by=by, manager=manager, _connection=c)
            results.append(dict(id=record['id'], **result))
        if not apply:
            c.execute('ROLLBACK TO history_preview')
            c.execute('RELEASE history_preview')
    return results


def main():
    import argparse
    from pathlib import Path
    from .config import load
    from .db import DB
    from .remote_machines import RemoteMachineManager
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--records', required=True)
    parser.add_argument('--by', required=True)
    parser.add_argument('--apply', action='store_true', help='Añadir las anotaciones explícitas; nunca alterar recibos')
    args = parser.parse_args()
    cfg = load(args.config)
    if not (cfg.data_dir / 'app.sqlite').is_file():
        raise ResolutionError('Falta el almacén existente; no se crea otra instancia')
    db = DB(cfg.data_dir / 'app.sqlite')
    manager = RemoteMachineManager(cfg)
    records = json.loads(Path(args.records).read_text())
    if not isinstance(records, list):
        raise ResolutionError('El documento debe contener una lista de anotaciones')
    results = register_batch(db, records, by=args.by, manager=manager, apply=args.apply)
    print(_json(results))


if __name__ == '__main__':
    main()
