"""Local, read-only operational projection. No probes, retries or new queue.

Untrusted event messages, exceptions, output, prompts, receipts, nonces and target
connection details never enter this projection. Event kinds are mapped to a fixed
vocabulary; their original IDs/times preserve the route back to stored evidence.
"""
from __future__ import annotations

import math
import json
import time
from urllib.parse import quote

from . import wait_explanation
from .db import ACTIVE, TERMINAL

PAGE_SIZE = 25
TRACE_SIZE = 100
ATTENTION = ('blocked', 'uncertain', 'needs_decision', 'error', 'failed',
             'control_uncertain', 'control_blocked')
EVENTS = {
    'submitted': ('request', 'Encargo registrado'),
    'duplicate': ('request', 'Solicitud duplicada reconocida'),
    'reserved': ('queue', 'Recursos reservados'),
    'waiting_dependencies': ('queue', 'Espera de dependencias'),
    'waiting_remote': ('queue', 'Espera del destino remoto'),
    'waiting': ('queue', 'Espera del agente'),
    'herdr': ('preparation', 'Preparación de Herdr registrada'),
    'herdr_error': ('error', 'Error de comunicación con Herdr'),
    'herdr_unavailable': ('error', 'Herdr no disponible en la observación'),
    'engine_error': ('error', 'Error del motor'),
    'blocked': ('intervention', 'Bloqueo o pregunta del agente'),
    'target_blocked': ('intervention', 'Destino bloqueado'),
    'unblocked': ('intervention', 'Bloqueo resuelto fuera del orquestador'),
    'interrupt': ('intervention', 'Decisión pendiente'),
    'decision': ('intervention', 'Decisión registrada'),
    'sending': ('delivery', 'Intención de envío registrada'),
    'sent': ('delivery', 'Entrega confirmada por el transporte'),
    'send_rejected': ('delivery', 'Envío rechazado sin escritura según el transporte'),
    'send_unknown': ('uncertainty', 'Respuesta de envío perdida'),
    'uncertain': ('uncertainty', 'Envío pendiente de conciliación'),
    'remote_uncertain': ('uncertainty', 'Despacho remoto pendiente de conciliación'),
    'reconciling': ('recovery', 'Conciliación del intento existente'),
    'reconciled': ('recovery', 'Intento conciliado sin reenvío'),
    'recovery': ('recovery', 'Recuperación registrada; conservar la identidad del intento'),
    'recovery_requested': ('recovery', 'Recuperación explícita solicitada para el mismo grafo'),
    'recovery_request_result': ('recovery', 'Resultado del intento de recuperación; consulta el estado vigente del encargo'),
    'recovery_error': ('error', 'Recuperación bloqueada; concilia el registro y checkpoint sin liberar reservas ni repetir envíos'),
    'agent_status': ('execution', 'Cambio de estado observado del agente'),
    'final_output_capture': ('evidence', 'Captura final registrada, separada del recibo'),
    'succeeded': ('result', 'Éxito técnico registrado, no aceptación automática'),
    'failed': ('result', 'Fallo técnico registrado'),
    'cancelled': ('result', 'Cancelación registrada, no reversión de efectos'),
    'cancel_requested': ('intervention', 'Solicitud de cancelación registrada'),
    'control_published': ('delivery', 'Publicación CONTROL registrada, no ejecución'),
    'control_uncertain': ('uncertainty', 'Publicación CONTROL incierta'),
    'control_blocked': ('intervention', 'Publicación CONTROL bloqueada'),
    'local_acceptance': ('acceptance', 'Decisión de aceptación local registrada'),
}
REASONS = {
    'dispatch_capacity': ('Límite global de admisión', 'Espera al cierre o conciliación de los propietarios de reservas. No liberes estado ni repitas envíos; la recuperación continúa.', '#wait-explanation'),
    'queue_paused': ('Despachos pausados', 'Revisa la pausa en Operación. No detiene ejecuciones activas.', '/operation'),
    'dependencies': ('Dependencia pendiente', 'Abre la última ejecución de la dependencia y comprueba su cierre y aceptación vigente.', '#wait-explanation'),
    'dependency_unknown': ('Dependencias no interpretables', 'Concilia la revisión guardada; no se puede afirmar que esté lista.', '#wait-explanation'),
    'reservations': ('Recurso reservado', 'Abre la ejecución propietaria. No liberes la reserva ni dupliques el encargo.', '#wait-explanation'),
    'control_publication_wait': ('CONTROL necesita conciliación', 'Concilia el intento CONTROL anterior antes de publicar otro.', '#wait-explanation'),
    'prior_send': ('Ya existe un intento de envío', 'Concilia ese intento antes de repetir. Estar en cola no demuestra que no llegó.', '#execution-history'),
    'permission': ('Bloqueo del agente', 'Revisa la pregunta registrada y resuélvela en el agente autorizado.', '#execution-blocked'),
    'decision': ('Decisión pendiente', 'Contrasta la evidencia antes de escoger una opción en la ejecución.', '#execution-decision'),
    'uncertain': ('Envío incierto', 'Concilia el mismo intento; no autorices otro envío sin comprobar sus efectos.', '#execution-history'),
    'agent_wait': ('Espera del agente', 'Consulta la observación y su fecha. La espera no demuestra un proceso muerto.', '#wait-explanation'),
    'remote_queue': ('Disponibilidad remota por verificar', 'Revisa la máquina, identidad y dependencias; no uses Herdr local como sustituto.', '/machines'),
    'remote_execution': ('Despacho remoto por conciliar', 'Consulta el mismo despacho y sus recibos; éxito técnico no equivale a aceptación.', '#result'),
    'control_publication': ('Estado CONTROL', 'Comprueba publicación, recepción y ejecución por separado en el canal existente.', None),
    'queue_ready': ('Sin bloqueo local registrado', 'Espera al despachador; si no avanza, comprueba el servicio. No se garantiza turno ni hora.', '/operation'),
    'preparing': ('Preparación registrada', 'Consulta las intenciones guardadas; pausar despachos no detiene esta ejecución.', '#execution-history'),
    'sending': ('Envío en curso registrado', 'Espera su conciliación; no envíes un sustituto.', '#execution-history'),
    'running': ('Ejecución en curso registrada', 'Consulta la salida y su fecha; este diagnóstico no comprueba el proceso externo.', '#output'),
    'resuming': ('Aplicando decisión', 'Espera el resultado de la decisión ya registrada, sin repetirla.', '#execution-history'),
    'cancellation': ('Cancelación solicitada', 'Espera la conciliación del motor; no se afirma que los efectos se hayan revertido.', '#execution-history'),
    'unknown': ('Estado por revisar', 'Consulta la traza y conserva checkpoints e intenciones antes de cualquier recuperación.', '#execution-history'),
    'terminal': ('Ejecución terminada', 'Contrasta el resultado y los efectos conservados antes de decidir otra ejecución.', '#result'),
}


ERROR_CATEGORIES = {
    'TimeoutError': 'timeout', 'HerdrTimeout': 'timeout', 'timeout': 'timeout',
    'ConnectionError': 'connection', 'HerdrUnavailable': 'connection',
    'server_not_running': 'connection', 'connection_failed': 'connection', 'socket_not_found': 'connection',
    'exec_failed': 'local_execution', 'PermissionError': 'permission',
    'agent_blocked': 'permission', 'agent_not_found': 'missing_agent',
    'agent_not_running': 'missing_agent', 'bad_output': 'invalid_response',
    'ValueError': 'invalid_data', 'TypeError': 'invalid_data', 'KeyError': 'invalid_data',
    'OperationalError': 'storage', 'IntegrityError': 'storage',
}


def _error_category(kind, message):
    if kind not in ('engine_error', 'herdr_error', 'herdr_unavailable') or not isinstance(message, str):
        return None
    # Only an exact known prefix becomes a constant category. Never export suffixes.
    if message.startswith('agent start: '):
        message = message[len('agent start: '):]
    return ERROR_CATEGORIES.get(message.split(':', 1)[0])


def _herdr_reference(db, job, mode):
    if mode not in ('managed', 'pinned'):
        return None
    expected = f"orq-{job['agent_id']}-{job['project_id']}"
    for row in db.rows("SELECT kind,detail_json,updated_at FROM intents WHERE job_id=? AND kind IN ('send_prompt','ensure_agent') ORDER BY CASE kind WHEN 'send_prompt' THEN 0 ELSE 1 END", (job['id'],)):
        try:
            detail = json.loads(row['detail_json'])
        except (ValueError, TypeError):
            continue
        # Export only the exact configured name, never arbitrary identity payloads,
        # terminal paths, socket addresses or native conversation data.
        if isinstance(detail, dict) and detail.get('herdr_name') == expected:
            return {'name': expected, 'kind': row['kind'], 'at': timestamp(row['updated_at'])}
    return None


def timestamp(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= 253402300799 else None


def elapsed(start, end):
    start, end = timestamp(start), timestamp(end)
    return end - start if start is not None and end is not None and end >= start else None


def duration(value):
    if value is None:
        return 'No disponible'
    value = int(value)
    if value < 60:
        return f'{value} s'
    if value < 3600:
        return f'{value // 60} min {value % 60} s'
    return f'{value // 3600} h {(value % 3600) // 60} min'


def _path(prefix, identifier):
    return prefix + quote(str(identifier), safe='')


def _job(db, raw, at):
    """Reuse the actual wait/dependency rule; do not reconstruct dispatch policy."""
    job = dict(raw)
    jid = job['id']
    base = _path('/jobs/', jid)
    try:
        # A diagnostic must remain usable if retained target data is corrupt.
        # Validate its container before the existing resource projection uses it.
        target = json.loads(job.get('target_json') or '{}')
        if not isinstance(target, dict):
            raise ValueError('invalid retained target')
        wait = wait_explanation.explain(db, jid, at=at)
    except (ValueError, TypeError, KeyError):
        wait = None
    if not wait:
        wait = {'reasons': [{'code': 'unknown'}], 'dependencies': [], 'reservations': [], 'target': {}}
    steps = []
    for reason in wait['reasons']:
        code = reason['code'] if reason['code'] in REASONS else 'unknown'
        label, text, href = REASONS[code]
        if job['status'] == 'error' and code == 'unknown':
            label = 'Error interno registrado'
        if job['status'] == 'failed' and code == 'terminal':
            label = 'Fallo técnico registrado'
        if code == 'permission' and not job.get('blocked_reason'):
            href = '#wait-explanation'
        if code == 'decision':
            try:
                decision = json.loads(job.get('decision_json') or 'null')
            except (ValueError, TypeError):
                decision = None
            if not isinstance(decision, dict) or not decision:
                href = '#wait-explanation'
        if href is None:
            href = _path('/projects/', job['project_id']) + '/control'
        elif href.startswith('#'):
            href = base + href
        steps.append({'code': code, 'label': label, 'next_step': text, 'href': href})
    if job['status'] in TERMINAL and wait.get('send_state') in ('uncertain', 'in_flight'):
        steps.insert(0, {'code': 'inconsistent_send', 'label': 'Resultado e intento de envío no conciliados',
                        'next_step': 'El resultado terminal conserva un intento incierto o en curso. Revisa el historial sin repetir el envío.',
                        'href': base + '#execution-history'})
    mode = wait.get('target', {}).get('mode')
    acceptance = {'state': 'not_observed', 'label': 'No comprobada en este diagnóstico'}
    # F1C adds this module. Retain compatibility with the preceding candidate.
    try:
        from .local_acceptance import view
    except ImportError:
        view = None
    if view and mode in ('managed', 'pinned'):
        local = view(db, jid)
        acceptance = {'state': local['state'], 'label': local['label']}
    if mode == 'remote_machine':
        # The existing job route redirects to the dispatch detail. Local HTML
        # fragments do not apply to that different page.
        for step in steps:
            if step['href'].startswith(base + '#'):
                step['href'] = base
        acceptance = {'state': 'remote', 'label': 'Consultar aceptación y evidencia remotas'}
    if job['status'] == 'succeeded' and acceptance['state'] in ('pending', 'rejected', 'revoked', 'stale', 'unavailable', 'unknown'):
        steps.insert(0, {'code': 'acceptance', 'label': acceptance['label'],
                        'next_step': 'Contrasta los criterios y la evidencia vigente antes de aceptar. Jev no acepta por ti.',
                        'href': base + '#local-acceptance'})
    return {
        'id': jid, 'task_id': job['task_id'], 'task_revision': job['task_revision'],
        'project_id': job['project_id'], 'agent_id': job['agent_id'],
        'status': job['status'] if job['status'] in ACTIVE + TERMINAL + ('queued',) else 'unknown',
        'status_at': timestamp(job['updated_at']), 'created_at': timestamp(job['created_at']),
        'started_at': timestamp(job['started_at']), 'sent_at': timestamp(job['sent_at']),
        'finished_at': timestamp(job['finished_at']), 'priority': job['priority'],
        'queue_seconds': elapsed(job['created_at'], job['started_at'] if job['started_at'] is not None else at) if job['status'] == 'queued' or job['started_at'] is not None else None,
        'execution_seconds': elapsed(job['sent_at'], job['finished_at'] if job['finished_at'] is not None else at),
        'since_update_seconds': elapsed(job['updated_at'], at),
        'steps': steps, 'acceptance': acceptance, 'href': base,
        'trace_href': _path('/diagnostics/jobs/', jid),
        'dependencies': [{'task_id': d['task_id'], 'job_id': d['last_job_id'], 'satisfied': d['satisfied'],
                          'href': _path('/jobs/', d['last_job_id']) if d['last_job_id'] else None}
                         for d in wait.get('dependencies', [])],
        'reservations': [{'job_id': r['job_id'], 'at': timestamp(r['at']),
                          'href': _path('/jobs/', r['job_id'])} for r in wait.get('reservations', [])],
        'herdr_reference': _herdr_reference(db, job, mode),
        'mode': mode if mode in ('managed', 'pinned', 'control', 'remote_machine') else 'unknown',
    }


def overview(db, *, project='', page=1, at=None):
    at = timestamp(time.time() if at is None else at)
    if at is None or type(page) is not int or page < 1 or page > 1_000_000:
        raise ValueError('invalid diagnostic selection')
    c = db.conn()
    scope, args = (' WHERE project_id=?', (project,)) if project else ('', ())
    c.execute('BEGIN')
    try:
        counts = {r['status']: r['n'] for r in c.execute('SELECT status,count(*) n FROM jobs' + scope + ' GROUP BY status', args)}
        total = sum(counts.values())
        rows = c.execute('SELECT * FROM jobs' + scope +
                         " ORDER BY CASE WHEN status IN ('blocked','uncertain','needs_decision','error','control_uncertain','control_blocked') THEN 0 WHEN status='queued' THEN 1 WHEN status IN ('reserved','preparing','waiting_agent','sending','running','resuming') THEN 2 WHEN status='failed' THEN 3 ELSE 4 END, created_at, rowid LIMIT ? OFFSET ?",
                         args + (PAGE_SIZE, (page - 1) * PAGE_SIZE)).fetchall()
        paused = c.execute("SELECT value FROM settings WHERE key='queue_paused'").fetchone()
        summary = c.execute('SELECT min(CASE WHEN status=\'queued\' THEN created_at END) oldest_queued, '
                            'avg(CASE WHEN sent_at>=0 AND finished_at>=sent_at AND finished_at<=? THEN finished_at-sent_at END) mean_execution '
                            'FROM jobs' + scope, (at,) + args).fetchone()
        uncertain_count = c.execute("SELECT count(*) FROM jobs j WHERE (j.status IN ('uncertain','control_uncertain') OR EXISTS (SELECT 1 FROM intents i WHERE i.job_id=j.id AND i.kind='send_prompt' AND i.state='uncertain'))" + (' AND j.project_id=?' if project else ''), args).fetchone()[0]
        recovery_count = c.execute('SELECT count(*) FROM events e JOIN jobs j ON j.id=e.job_id WHERE e.kind=\'recovery\'' +
                                   (' AND j.project_id=?' if project else ''), args).fetchone()[0]
    finally:
        c.execute('ROLLBACK')
    return {'read_only': True, 'observed_at': at, 'project': project, 'page': page,
            'total': total, 'has_more': page * PAGE_SIZE < total, 'page_size': PAGE_SIZE,
            'metrics': {'queued': counts.get('queued', 0), 'active': sum(counts.get(s, 0) for s in ACTIVE),
                        'blocked': sum(counts.get(s, 0) for s in ('blocked', 'needs_decision', 'control_blocked')),
                        'uncertain': uncertain_count,
                        'errors': counts.get('error', 0), 'failed': counts.get('failed', 0),
                        'oldest_queue_seconds': elapsed(summary['oldest_queued'], at),
                        'mean_execution_seconds': summary['mean_execution'], 'recovery_events': recovery_count},
            'paused': bool(paused and paused['value'] == '1'),
            'jobs': [_job(db, row, at) for row in rows]}


def trace(db, job_id, *, before=None, at=None):
    at = timestamp(time.time() if at is None else at)
    if at is None or (before is not None and (type(before) is not int or before < 1 or before > 9223372036854775807)):
        raise ValueError('invalid diagnostic cursor')
    raw = db.job(job_id)
    if raw is None:
        return None
    job = _job(db, raw, at)
    clause, args = (' AND id<?', (before,)) if before is not None else ('', ())
    rows = db.rows('SELECT id,at,kind,message FROM events WHERE job_id=?' + clause + ' ORDER BY id DESC LIMIT ?',
                   (job_id,) + args + (TRACE_SIZE + 1,))
    more = len(rows) > TRACE_SIZE
    rows = rows[:TRACE_SIZE]
    groups = []
    # Consecutive equal categories collapse without throwing away IDs or counts.
    # Only this page is grouped; a group spanning pages may appear on both.
    for row in reversed(rows):
        kind = row['kind'] if row['kind'] in EVENTS else 'other'
        phase, label = EVENTS.get(kind, ('record', 'Otro evento guardado (texto omitido)'))
        category = _error_category(kind, row['message'])
        if groups and groups[-1]['kind'] == kind and groups[-1]['error_category'] == category:
            g = groups[-1]
            g.update(last_id=row['id'], last_at=timestamp(row['at']), count=g['count'] + 1)
        else:
            groups.append({'kind': kind, 'phase': phase, 'label': label, 'error_category': category, 'first_id': row['id'], 'last_id': row['id'],
                           'first_at': timestamp(row['at']), 'last_at': timestamp(row['at']), 'count': 1})
    return {'schema_version': 1, 'read_only': True, 'observed_at': at, 'job': job,
            'events': groups, 'event_count': len(rows), 'has_more': more,
            'next_before': rows[-1]['id'] if more else None,
            'omitted': ['event_message', 'instructions', 'output', 'receipts', 'nonces', 'connection_details']}
