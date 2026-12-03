"""Explicit recovery of an existing failed graph, not a retry queue or dispatcher.

The existing settings/event store retains each operator request before a graph
can run. A duplicate POST never launches again, including after an ambiguous
response or restart. No intent, reservation, nonce, result or decision is reset.
"""
from __future__ import annotations

import hashlib
import json
import re

KEY = re.compile(r'[A-Za-z0-9_-]{16,64}')
FINGERPRINT = re.compile(r'[0-9a-f]{64}')


class RecoveryConflict(ValueError):
    pass


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                      default=lambda value: {'bytes': bytes(value).hex()})


def _snapshot(db, jid, c):
    job = c.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone()
    if job is None:
        raise RecoveryConflict('El encargo ya no existe.')
    data = {'job': dict(job)}
    for table, order in [('intents', 'kind'), ('reservations', 'resource'), ('decisions', 'id')]:
        data[table] = [dict(r) for r in c.execute(
            f'SELECT * FROM {table} WHERE job_id=? ORDER BY {order}', (jid,))]
    latest = c.execute('SELECT value FROM settings WHERE key=?', ('job_recovery_latest:' + jid,)).fetchone()
    data['latest_request'] = latest['value'] if latest else None
    return data, hashlib.sha256(_json(data).encode()).hexdigest()


def _reason(db, cfg, snapshot):
    job = snapshot['job']
    if job['status'] != 'error':
        return 'Esta recuperación sólo corresponde a un grafo detenido por error interno.'
    project = cfg.projects.get(job['project_id'])
    agent = cfg.agents.get(job['agent_id'])
    if not project or project.mode != 'herdr' or not agent or project.id not in agent.projects:
        return 'El proyecto y agente originales no están autorizados en la configuración actual.'
    try:
        target = json.loads(job['target_json'] or '{}')
        if not isinstance(target, dict) or target.get('mode', 'managed') not in ('managed', 'pinned'):
            return 'Este destino tiene su propio recorrido de conciliación; no se usa recuperación Herdr local.'
        intents = {r['kind']: r for r in snapshot['intents']}
        if intents['send_prompt']['state'] not in ('planned', 'in_flight', 'uncertain', 'done'):
            raise ValueError
        if any(not isinstance(json.loads(r['detail_json']), dict) for r in intents.values()):
            raise ValueError
        expected = set(db.resources(job))
        held = {r['resource'] for r in snapshot['reservations']}
        if held != expected:
            return 'No se conservan exactamente las reservas del propietario. Concilia sin adquirir ni liberar recursos.'
    except (ValueError, TypeError, KeyError):
        return 'El destino o las intenciones no son interpretables. Conserva los originales y concilia el registro.'
    return None


def view(db, cfg, jid):
    """Only retained local data. No checkpoint, Herdr, provider, mutation or I/O probe."""
    snapshot, fingerprint = _snapshot(db, jid, db.conn())
    if snapshot['job']['status'] != 'error':
        return None
    reason = _reason(db, cfg, snapshot)
    return {'available': reason is None, 'reason': reason, 'fingerprint': fingerprint}


def record(db, cfg, jid, request_key, fingerprint, by, *, busy, stopping):
    """Called under the dispatcher's launch lock; commit before any launch."""
    if not KEY.fullmatch(request_key) or not FINGERPRINT.fullmatch(fingerprint):
        raise RecoveryConflict('Solicitud de recuperación inválida; recarga el encargo.')
    key = 'job_recovery:' + request_key
    with db.tx() as c:
        previous = c.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        if previous:
            try:
                command = json.loads(previous['value'])
                same = (command['job_id'] == jid and command['fingerprint'] == fingerprint
                        and command['schema'] == 'job-recovery/1')
            except (ValueError, KeyError, TypeError):
                same = False
            if not same:
                raise RecoveryConflict('La clave pertenece a otra recuperación; no se repite ninguna acción.')
            return False
        if busy or stopping:
            raise RecoveryConflict('El encargo todavía tiene un trabajador activo o el servicio se está deteniendo. Recarga para consultar su estado.')
        snapshot, current = _snapshot(db, jid, c)
        if current != fingerprint:
            raise RecoveryConflict('El encargo cambió desde que abriste el formulario. Recarga antes de decidir.')
        reason = _reason(db, cfg, snapshot)
        if reason:
            raise RecoveryConflict(reason)
        command = {'schema': 'job-recovery/1', 'job_id': jid, 'fingerprint': fingerprint,
                   'state': 'recorded', 'requested_by': by}
        c.execute('INSERT INTO settings(key,value) VALUES (?,?)', (key, _json(command)))
        c.execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                  ('job_recovery_latest:' + jid, request_key))
        db.event(jid, 'recovery_requested', 'Recuperación solicitada del mismo grafo; se conservan propietario, intentos, decisiones y reservas.', c)
    return True


def outcome(db, jid, request_key, state):
    with db.tx() as c:
        key = 'job_recovery:' + request_key
        command = json.loads(c.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()['value'])
        command['state'] = state
        c.execute('UPDATE settings SET value=? WHERE key=?', (_json(command), key))
        db.event(jid, 'recovery_request_result', {
            'started': 'Recuperación entregada al mismo grafo; no acredita finalización ni aceptación.',
            'parked': 'El checkpoint conserva una decisión pendiente; no se respondió automáticamente.',
            'blocked': 'No se pudo reanudar el checkpoint; evidencia y reservas conservadas. Concilia la causa antes de solicitar otra recuperación.',
        }[state], c)
