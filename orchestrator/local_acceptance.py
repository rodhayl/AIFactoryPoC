"""Explicit human acceptance of opted-in local executions; never a model decision.

Technical completion is immutable history. Current acceptance is a separate,
append-only decision bound to the pinned request and retained evidence. No files,
agents or providers are consulted here. A receipt declares work; the operator
attests verification of each criterion. Jobs without opt-in keep the legacy rule.
"""
from __future__ import annotations

import hashlib
import json
import re

from .db import now
from .reviews import contains_secret
from .text import clean

LABELS = {
    'not_required': 'No solicitada para esta ejecución',
    'pending': 'Pendiente de aceptación humana',
    'accepted': 'Aceptación humana vigente',
    'rejected': 'No aceptada: requiere corrección',
    'revoked': 'Aceptación retirada',
    'stale': 'Decisión desactualizada: cambió la evidencia',
    'unavailable': 'No se puede aceptar con la evidencia actual',
    'unknown': 'No se puede verificar la política de aceptación',
}
KEY = re.compile(r'^[A-Za-z0-9_-]{16,64}$')
SHA = re.compile(r'^[0-9a-f]{64}$')


class AcceptanceError(ValueError):
    pass


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _policy(db, job, c):
    target = json.loads(job['target_json'] or '{}')
    if not isinstance(target, dict):
        raise AcceptanceError('Destino local no interpretable')
    rev = c.execute('SELECT * FROM task_revisions WHERE task_id=? AND revision=?',
                    (job['task_id'], job['task_revision'])).fetchone()
    if rev is None:
        raise AcceptanceError('No se conserva la revisión de tarea de esta ejecución')
    if rev['acceptance_required'] not in (0, 1):
        raise AcceptanceError('Política de aceptación no interpretable')
    if target.get('mode') not in ('managed', 'pinned'):
        if rev['acceptance_required']:
            raise AcceptanceError('Cambió el tipo de destino de una ejecución con aceptación local')
        return False, rev
    return rev['acceptance_required'] == 1, rev


def _snapshot(db, job, rev, c):
    criteria = json.loads(job['criteria_json'])
    if not isinstance(criteria, list) or not criteria or not all(isinstance(x, str) for x in criteria):
        raise AcceptanceError('Criterios no interpretables')
    result = json.loads(job['result_json']) if job['result_json'] else None
    intents = [dict(r) for r in c.execute('SELECT kind,state,detail_json FROM intents WHERE job_id=? ORDER BY kind', (job['id'],))]
    # Hash retained bytes as well as interpreted content: any edit invalidates consent.
    snap = {k: job[k] for k in ('id', 'nonce', 'task_id', 'task_revision', 'project_id', 'agent_id',
        'title', 'instructions', 'criteria_json', 'target_json', 'status', 'sent_at', 'finished_at',
        'result_json', 'output_text', 'output_at', 'attempts')}
    snap['task_revision_data'] = dict(rev)
    snap['intents'] = intents
    fingerprint = _digest(snap)
    valid = bool(job['status'] == 'succeeded' and isinstance(result, dict) and result.get('ok') is True and result.get('problems', []) == [])
    data = result.get('data') if isinstance(result, dict) else None
    valid = valid and isinstance(data, dict) and data.get('job_id') == job['id'] and data.get('nonce') == job['nonce']
    valid = valid and data.get('status') == 'completed' and bool(SHA.fullmatch(str(result.get('sha256', ''))))
    reported = data.get('criteria') if isinstance(data, dict) else None
    expected = list(range(1, len(criteria) + 1))
    valid = valid and isinstance(reported, list) and len(reported) == len(criteria)
    if valid:
        valid = (all(isinstance(item, dict) and type(item.get('id')) is int and item.get('met') is True
                     and isinstance(item.get('evidence'), str) and bool(item['evidence'].strip()) for item in reported)
                 and sorted(item['id'] for item in reported) == expected)
    send = next((i for i in intents if i['kind'] == 'send_prompt'), None)
    valid = valid and bool(send and send['state'] == 'done' and job['sent_at'] is not None and job['finished_at'] is not None)
    return fingerprint, bool(valid), criteria


def view(db, job_or_id, c=None):
    c = c or db.conn()
    job = c.execute('SELECT * FROM jobs WHERE id=?', (job_or_id,)).fetchone() if isinstance(job_or_id, str) else job_or_id
    out = dict(required=False, state='not_required', label=LABELS['not_required'], fingerprint='',
               sequence=0, can_accept=False, criteria=[], history=[], current=None)
    if job is None:
        out.update(state='unknown', label=LABELS['unknown'])
        return out
    try:
        history = [dict(r) for r in c.execute('SELECT * FROM local_acceptance_decisions WHERE job_id=? ORDER BY sequence DESC', (job['id'],))]
        current = history[0] if history else None
        out.update(history=history, current=current, sequence=current['sequence'] if current else 0)
        required, rev = _policy(db, job, c)
        out['required'] = required
        if not required:
            return out
        fingerprint, valid, criteria = _snapshot(db, job, rev, c)
        state = 'pending' if valid else 'unavailable'
        if current:
            state = current['choice'] if current['evidence_sha256'] == fingerprint else 'stale'
            if state == 'accepted' and not valid:
                state = 'unavailable'
        out.update(state=state, label=LABELS[state], fingerprint=fingerprint, can_accept=valid, criteria=criteria)
        return out
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        out.update(required=True, state='unknown', label=LABELS['unknown'], can_accept=False)
        return out


def dependency_valid(db, job):
    # Called within the dispatch transaction. Re-read instead of trusting a stale row.
    current = db.conn().execute('SELECT * FROM jobs WHERE id=?', (job['id'],)).fetchone()
    if current is None or current['status'] != 'succeeded':
        return False
    state = view(db, current)
    latest = db.task_revision(current['task_id'])
    if state['required'] or (latest and latest['acceptance_required']):
        pinned = db.task_revision(current['task_id'], current['task_revision'])
        fields = ('title', 'objective', 'agent_id', 'target_json', 'instructions', 'criteria_json', 'depends_on_json', 'acceptance_required')
        if pinned is None or latest is None or any(pinned[k] != latest[k] for k in fields):
            return False  # Historical acceptance is kept, not reused for a new scope.
    return state['state'] == 'not_required' or state['state'] == 'accepted' 


def decide(db, jid, *, decision_id, fingerprint, expected_sequence, choice, checked_criteria, note, by):
    if not isinstance(decision_id, str) or not KEY.fullmatch(decision_id):
        raise AcceptanceError('Clave de decisión inválida')
    if choice not in ('accepted', 'rejected', 'revoked'):
        raise AcceptanceError('Decisión no válida')
    if not isinstance(note, str) or not 1 <= len(note.strip()) <= 2000 or contains_secret(note):
        raise AcceptanceError('Indica una comprobación o motivo de 1 a 2000 caracteres, sin secretos')
    note = clean(note.strip(), 2000)
    if not note:
        raise AcceptanceError('Indica una comprobación o motivo legible')
    if not isinstance(by, str) or not by.strip() or len(by) > 300:
        raise AcceptanceError('Operador no identificado')
    if not isinstance(checked_criteria, list) or not all(type(i) is int for i in checked_criteria):
        raise AcceptanceError('Criterios comprobados no válidos')
    if len(checked_criteria) != len(set(checked_criteria)):
        raise AcceptanceError('Criterios comprobados repetidos')
    checked_criteria = sorted(checked_criteria)
    with db.tx() as c:
        prior = c.execute('SELECT * FROM local_acceptance_decisions WHERE decision_id=?', (decision_id,)).fetchone()
        if prior:
            if (prior['job_id'], prior['evidence_sha256'], prior['choice'], prior['note'], prior['decided_by'], json.loads(prior['checked_criteria_json'])) != (jid, fingerprint, choice, note, by, checked_criteria):
                raise AcceptanceError('La clave ya pertenece a otra decisión')
            return {'duplicate': True, 'sequence': prior['sequence']}
        job = c.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone()
        if job is None:
            raise AcceptanceError('La ejecución no existe')
        current = view(db, job, c)
        if not current['required']:
            raise AcceptanceError('Esta ejecución no solicitó aceptación local; su política no cambia')
        if not current['fingerprint'] or fingerprint != current['fingerprint'] or str(expected_sequence) != str(current['sequence']):
            raise AcceptanceError('Cambió la evidencia o la decisión. Recarga y revisa antes de decidir')
        if choice == 'accepted':
            if not current['can_accept']:
                raise AcceptanceError('Falta éxito técnico y recibo completo vinculado; no se acepta')
            if checked_criteria != list(range(1, len(current['criteria']) + 1)):
                raise AcceptanceError('Comprueba y marca todos los criterios para aceptar')
        elif checked_criteria:
            raise AcceptanceError('Sólo la aceptación registra criterios comprobados')
        if choice == 'revoked' and (current['current'] is None or current['current']['choice'] != 'accepted'):
            raise AcceptanceError('No hay una aceptación que retirar')
        cur = c.execute('INSERT INTO local_acceptance_decisions(decision_id,job_id,evidence_sha256,choice,checked_criteria_json,note,decided_by,decided_at) VALUES (?,?,?,?,?,?,?,?)',
                        (decision_id, jid, fingerprint, choice, json.dumps(checked_criteria), note, by, now()))
        db.event(jid, 'local_acceptance', f"{LABELS[choice]} por {by}; decisión {cur.lastrowid}, evidencia {fingerprint}", c)
        return {'duplicate': False, 'sequence': cur.lastrowid}


def pending_required_dependencies(db, job, c):
    """Only opt-in local prerequisites get the new pre-effect freshness check."""
    revision = c.execute('SELECT depends_on_json FROM task_revisions WHERE task_id=? AND revision=?',
                         (job['task_id'], job['task_revision'])).fetchone()
    if revision is None:
        return []  # Existing non-gated behavior is not reinterpreted here.
    pending = []
    for tid in json.loads(revision['depends_on_json']):
        last = c.execute('SELECT * FROM jobs WHERE task_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1', (tid,)).fetchone()
        current = c.execute('SELECT r.acceptance_required FROM tasks t JOIN task_revisions r ON r.task_id=t.id AND r.revision=t.revision WHERE t.id=?', (tid,)).fetchone()
        if (last is not None and view(db, last, c)['required']) or (current and current['acceptance_required']):
            if last is None or not dependency_valid(db, last):
                pending.append(tid)
    return pending
