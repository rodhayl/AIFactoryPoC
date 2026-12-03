"""Narrow recovery of a malformed native receipt, never a task resend.

A correction intent is durable before transport. Uncertain calls are not retried,
including with a new key. Only the original native owner may rewrite its receipt;
normal authenticated observation still owns execution completion and acceptance.
"""
from __future__ import annotations

import hashlib
import json
import re

from .remote_machines import KEY, RemoteMachineError, canonical

SHA = re.compile(r'[0-9a-f]{64}')
SCHEMA = 'aiorchestrator-result-correction/1'


def diagnostic(job):
    result = job.get('result')
    value = result.get('result_correction') if isinstance(result, dict) else None
    if (job.get('backend') != 'herdr' or job.get('status') != 'unknown'
            or not isinstance(value, dict) or value.get('schema') != SCHEMA
            or value.get('eligible') is not True
            or not isinstance(value.get('source_sha256'), str)
            or not SHA.fullmatch(value['source_sha256'])):
        return None
    issues = value.get('issues')
    if not isinstance(issues, list) or not issues or len(issues) > 101:
        return None
    safe = []
    for issue in issues:
        if not isinstance(issue, dict) or issue.get('code') not in ('summary_too_long', 'criterion_evidence_too_long'):
            return None
        # No native text, paths, nonces or arbitrary nested content in this view.
        row = {'code': issue['code'][:80]}
        for key in ('criterion_id', 'actual', 'limit'):
            if key in issue:
                if type(issue[key]) is not int or issue[key] < 0:
                    return None
                row[key] = issue[key]
        safe.append(row)
    return {'schema': SCHEMA, 'eligible': True, 'source_sha256': value['source_sha256'], 'issues': safe}


def retained(manager, job_id, c=None):
    if c is None:
        with manager.store.connect() as c:
            return retained(manager, job_id, c)
    result = []
    for row in c.execute('SELECT id,data FROM remote_result_corrections WHERE dispatch_id=? ORDER BY rowid', (job_id,)):
        try:
            item = json.loads(row['data'])
            if (not isinstance(item, dict) or item.get('schema') != SCHEMA
                    or item.get('dispatch_id') != job_id or item.get('correction_id') != row['id']
                    or not isinstance(item.get('source_sha256'), str) or not SHA.fullmatch(item['source_sha256'])
                    or item.get('correction_state') not in ('DELIVERED','UNCERTAIN','BLOCKED')):
                raise ValueError()
        except (ValueError, TypeError):
            raise RemoteMachineError('conflict', 'Registro de corrección no interpretable; se conserva y no se repite') from None
        result.append(item)
    return result


def guard(manager, machine, job):
    identity = job['identity']
    if manager.db is not None and manager.db.paused():
        raise RemoteMachineError('paused', 'Cola central pausada; no se pide una corrección')
    if machine['status'] != 'ready':
        raise RemoteMachineError('paused', 'Máquina pausada o no verificada; no se pide una corrección')
    if (identity['project_id'] not in machine['projects']
            or identity['agent_id'] not in machine['agents'].get(identity['project_id'], [])):
        raise RemoteMachineError('unauthorized', 'El destino original ya no está autorizado')
    binding = manager._binding(machine, identity['project_id'], identity['agent_id'], identity['thread_id'])
    if (job.get('backend') != 'herdr' or binding.get('backend') != 'herdr'
            or 'results' not in binding.get('operations', [])
            or binding.get('result_correction_supported') is not True):
        raise RemoteMachineError('unsupported', 'El puente verificado no anuncia corrección de recibos; instala y verifica el soporte en ambos extremos')
    if job.get('primary_job_id'):
        primary = manager.db.job(job['primary_job_id']) if manager.db is not None else None
        if primary is None:
            raise RemoteMachineError('conflict', 'No se conserva la ejecución original')
        target = json.loads(primary['target_json'])
        if (target.get('machine_id') != machine['id'] or target.get('thread_id') != identity['thread_id']
                or primary['task_id'] != identity['task_id'] or primary['project_id'] != identity['project_id']
                or primary['agent_id'] != identity['agent_id']):
            raise RemoteMachineError('identity', 'La ejecución original cambió de identidad')
        if 'source_channel' in target:
            if not callable(manager.git_channel_guard):
                raise RemoteMachineError('paused', 'No está conectado el propietario del canal Git')
            allowed, reason = manager.git_channel_guard(target['source_channel'])
            if not allowed:
                raise RemoteMachineError('paused', reason)
        if 'local_deployment' in target:
            from .local_deployments import ready
            allowed, reason = ready(manager.cfg, manager.db, primary, target)
            if not allowed:
                raise RemoteMachineError('paused', reason)


def projection(manager, machine, job):
    info = diagnostic(job)
    try:
        attempts = retained(manager, job['id'])
    except RemoteMachineError as exc:
        return {'diagnostic': info, 'attempts': [], 'can_request': False, 'reason': str(exc), 'unreadable': True}
    value = {'diagnostic': info, 'attempts': attempts, 'can_request': False, 'reason': ''}
    if not info:
        return value
    if any(x['source_sha256'] == info['source_sha256'] for x in attempts):
        value['reason'] = 'La petición ya está retenida. Consulta el retorno original sin reenviar.'
        return value
    try:
        guard(manager, machine, job)
    except (RemoteMachineError, ValueError, KeyError, TypeError) as exc:
        value['reason'] = str(exc) if isinstance(exc, RemoteMachineError) else 'No se acredita la identidad y autorización conservada'
    else:
        value['can_request'] = True
    return value



def observe(manager, job_id, value, c):
    """Reconcile a lost correction ACK through the authenticated original return."""
    ack = value.get('result_correction_request')
    if (not isinstance(ack, dict) or ack.get('dispatch_id') != job_id
            or not isinstance(ack.get('correction_id'), str) or not KEY.fullmatch(ack['correction_id'])):
        return
    try:
        old = next((item for item in retained(manager,job_id,c)
                    if item['correction_id'] == ack['correction_id']), None)
    except RemoteMachineError:
        return  # preserve unreadable audit data; do not suppress the original return
    if old is None:
        return
    if (any(ack.get(k) != old[k] for k in ('dispatch_id','correction_id','source_sha256'))
            or ack.get('correction_state') not in ('DELIVERED','BLOCKED','UNCERTAIN')
            or ack.get('technical_status') != 'unknown' or ack.get('acceptance') != 'NOT_INFERRED'):
        return
    if old['correction_state'] == 'DELIVERED' or ack['correction_state'] == 'UNCERTAIN':
        return
    old['correction_state'] = ack['correction_state']
    old['phase'] = {'DELIVERED':'result_correction_requested', 'BLOCKED':'result_correction_blocked'}[ack['correction_state']]
    old['reconciled_at'] = manager.clock()
    old.pop('error',None)
    c.execute('UPDATE remote_result_corrections SET data=? WHERE id=?', (canonical(old).decode(),old['correction_id']))


def request(manager, machine_id, job_id, revision, expected_sha, key, by):
    if (not isinstance(key, str) or not KEY.fullmatch(key)
            or not isinstance(expected_sha, str) or not SHA.fullmatch(expected_sha)
            or type(revision) is not int or revision < 1):
        raise RemoteMachineError('invalid', 'Faltan revisión, clave o hash de resultado válidos')
    payload = {'machine_id': machine_id, 'dispatch_id': job_id, 'revision': revision,
               'source_sha256': expected_sha, 'by': str(by)}
    digest = hashlib.sha256(canonical(payload)).hexdigest()
    with manager.store.lock, manager.store.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        old = c.execute('SELECT digest,data FROM remote_result_corrections WHERE id=?', (key,)).fetchone()
        if old:
            if old['digest'] != digest:
                raise RemoteMachineError('conflict', 'La clave de corrección ya pertenece a otra solicitud')
            return json.loads(old['data'])  # read-only replay, even after pause or closure
        job = manager.store.job(job_id, c)
        if job['machine_id'] != machine_id:
            raise RemoteMachineError('not_found', 'Encargo no encontrado en esta máquina')
        if job['revision'] != revision:
            raise RemoteMachineError('stale', 'El retorno cambió; recarga y revisa su diagnóstico')
        info = diagnostic(job)
        if info is None or info['source_sha256'] != expected_sha:
            raise RemoteMachineError('conflict', 'No hay un recibo corregible con ese hash observado')
        prior = retained(manager, job_id, c)
        if any(x['source_sha256'] == expected_sha for x in prior):
            raise RemoteMachineError('conflict', 'Ya existe una petición para ese recibo; no se repite con otra clave')
        if any(x['correction_state'] == 'UNCERTAIN' for x in prior):
            raise RemoteMachineError('conflict', 'Hay una corrección incierta; consulta el retorno antes de otra petición')
        machine = manager.store.machine(machine_id, c)
        guard(manager, machine, job)
        record = {'schema': SCHEMA, 'dispatch_id': job_id, 'correction_id': key,
                  'source_sha256': expected_sha, 'correction_state': 'UNCERTAIN',
                  'phase': 'result_correction_intent', 'acceptance': 'NOT_INFERRED',
                  'technical_status': 'unknown', 'created_at': manager.clock(), 'by': str(by)[:200]}
        c.execute('INSERT INTO remote_result_corrections VALUES(?,?,?,?,?)',
                  (key, job_id, expected_sha, digest, canonical(record).decode()))
    # Intent is committed, so an exception or process crash cannot repeat effect.
    # A pause, revocation or new return arriving during that commit is checked
    # before transport. A proved no-call is BLOCKED, never a fabricated receipt.
    try:
        with manager.store.lock, manager.store.connect() as c:
            current_job = manager.store.job(job_id,c)
            machine = manager.store.machine(machine_id,c)
            current_info = diagnostic(current_job)
            if (current_job['identity'] != job['identity'] or current_info is None
                    or current_info['source_sha256'] != expected_sha):
                raise RemoteMachineError('conflict', 'El resultado original cambió antes del envío')
            guard(manager,machine,current_job)
    except Exception:
        record['correction_state'] = 'BLOCKED'
        record['phase'] = 'result_correction_blocked'
        record['error'] = 'Petición detenida antes del envío: cambió el resultado, la pausa o la autorización; no se envió mensaje'
    try:
        if record['correction_state'] == 'BLOCKED':
            answer = None
        else:
            identity = job['identity']
            answer = manager._call(machine, identity['project_id'], 'request_result_correction',
                agent=identity['agent_id'], thread=identity['thread_id'], command=key,
                payload={'dispatch_id': job_id, 'correction_id': key, 'expected_result_sha256': expected_sha})
            result = answer['result']
            if (any(result.get(k) != record[k] for k in ('dispatch_id', 'correction_id', 'source_sha256'))
                    or result.get('correction_state') not in ('DELIVERED', 'UNCERTAIN', 'BLOCKED')
                    or result.get('technical_status') != 'unknown' or result.get('acceptance') != 'NOT_INFERRED'):
                raise RemoteMachineError('protocol', 'Respuesta de corrección incompatible; no se repite el intento')
            record['correction_state'] = result['correction_state']
            record['phase'] = {'DELIVERED':'result_correction_requested', 'UNCERTAIN':'result_correction_uncertain', 'BLOCKED':'result_correction_blocked'}[result['correction_state']]
    except Exception:
        # No arbitrary remote error (potential native content) is exposed.
        record['phase'] = 'result_correction_uncertain'
        record['error'] = 'Petición sin respuesta acreditada; conserva la intención y consulta el retorno, sin reenviar'
    record['updated_at'] = manager.clock()
    with manager.store.lock, manager.store.connect() as c:
        current = json.loads(c.execute('SELECT data FROM remote_result_corrections WHERE id=?', (key,)).fetchone()[0])
        # Passive observation may already have reconciled a delayed/lost ACK.
        # A later transport failure must not downgrade that authenticated proof.
        if current['correction_state'] == 'DELIVERED' or (current['correction_state'] == 'BLOCKED' and record['correction_state'] == 'UNCERTAIN'):
            return current
        record = {**current, **record}
        c.execute('UPDATE remote_result_corrections SET data=? WHERE id=?', (canonical(record).decode(), key))
    return record
