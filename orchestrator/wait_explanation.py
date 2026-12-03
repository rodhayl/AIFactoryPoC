"""Explain recorded execution constraints with SELECTs only; never schedule or resolve them."""
import json
import time

from .db import TERMINAL
from .execution_projection import read_job_target


def explain(db, jid, *, at=None):
    c = db.conn()
    c.execute('BEGIN')
    try:
        row = c.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone()
        if row is None:
            return None
        job = dict(row)
        control_blockers = [dict(r) for r in c.execute("SELECT id,status FROM jobs WHERE project_id=? AND status IN ('control_blocked','control_uncertain') ORDER BY created_at", (job['project_id'],))]
        paused = c.execute("SELECT value FROM settings WHERE key='queue_paused'").fetchone()
        paused = bool(paused and paused['value'] == '1')
        capacity = {'limit': db.max_reserved_jobs,
                    'occupied': c.execute('SELECT COUNT(DISTINCT job_id) FROM reservations').fetchone()[0]}
        revision = c.execute('SELECT depends_on_json FROM task_revisions WHERE task_id=? AND revision=?',
                             (job['task_id'], job['task_revision'])).fetchone()
        dependencies, dependency_unknown = [], False
        try:
            ids = json.loads(revision['depends_on_json']) if revision else []
            if not isinstance(ids, list) or not all(isinstance(v, str) for v in ids):
                raise ValueError('invalid dependency list')
            dependency_unknown = bool(job['task_id'] and revision is None)
        except (ValueError, TypeError):
            ids, dependency_unknown = [], True
        for dep in ids:
            last = c.execute('SELECT * FROM jobs WHERE task_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1', (dep,)).fetchone()
            dependencies.append({'task_id':dep, 'last_job_id':last['id'] if last else None,
                                 'last_status':last['status'] if last else None,
                                 'satisfied':db.dependency_succeeded(last)})
        target, target_unknown = read_job_target(db, job)
        reservation_query = ('SELECT r.resource,r.job_id,r.at,j.status AS owner_status FROM reservations r '
                             'LEFT JOIN jobs j ON j.id=r.job_id ')
        if target_unknown or target["mode"] == "goal_acp":
            # Only actual ownership is knowable. Never reconstruct managed
            # resources from an unreadable remote/pinned destination.
            reservations = [dict(r) for r in c.execute(
                reservation_query + 'WHERE r.job_id=? ORDER BY r.resource', (jid,))]
        else:
            res=tuple(db.resources(job))+tuple(getattr(db,'lane_resources',lambda j:())(job) or ())
            reservations=[dict(r) for r in c.execute(reservation_query+'WHERE r.job_id=? OR r.resource IN ('+','.join('?' for _ in res)+') ORDER BY r.resource',(jid,*res))]
        intent = c.execute("SELECT state FROM intents WHERE job_id=? AND kind='send_prompt'", (jid,)).fetchone()
        occurrence = c.execute('SELECT * FROM occurrences WHERE id=?', (job['occurrence_id'] or '',)).fetchone()
        occurrence = dict(occurrence) if occurrence else None
        schedule = c.execute('SELECT id,state,next_fire_utc FROM schedules WHERE id=?', (occurrence['schedule_id'],)).fetchone() if occurrence else None
        schedule = dict(schedule) if schedule else None
    finally:
        c.execute('ROLLBACK')

    state, reasons = job['status'], []
    def add(code, text, next_step):
        reasons.append({'code':code, 'text':text, 'next_step':next_step})
    def capacity_reason():
        if capacity['limit'] is not None and capacity['occupied'] >= capacity['limit']:
            add('dispatch_capacity', f"Límite global de admisión alcanzado: {capacity['occupied']} encargos con reserva, límite {capacity['limit']}.",
                'Espera al cierre o conciliación de los propietarios. No liberes reservas ni repitas envíos para forzar la entrada; la recuperación existente continúa.')
    if target_unknown:
        add('target_unknown', 'Destino retenido no interpretable; no se deduce un agente gestionado ni disponibilidad.',
            'Concilia el registro original. Se muestran sólo las reservas que pertenecen a este encargo; no se infieren otros recursos ni se modifica el propietario.')
    if state in ('control_blocked', 'control_uncertain'):
        add('control_publication', job['status_detail'] or 'Publicación CONTROL pendiente de conciliación.', 'Concilia Git sin reenviar; no se conoce una recepción ni ejecución del encargo. Las programaciones se han pausado.')
    elif state == 'control_published':
        add('control_publication', 'Publicación en Git verificada; el paso de publicación terminó.', 'Consulta el seguimiento y los recibos retenidos de este encargo CONTROL. Publicar o conservar una declaración de cierre no libera dependencias.')
    elif state == 'failed':
        add('terminal', 'La ejecución terminó con un fallo registrado; no está esperando un nuevo despacho.', 'Consulta el motivo registrado, la salida conservada y el recibo, si existe. Concilia la evidencia antes de decidir si corresponde un nuevo encargo.')
    elif state == 'cancelled':
        add('terminal', 'La ejecución está cancelada; no está esperando un nuevo despacho.', 'Consulta el historial de envío y la evidencia conservada. La cancelación no demuestra ausencia de efectos ni revierte lo que pudo haberse ejecutado.')
    elif state in TERMINAL:
        add('terminal', 'Esta ejecución ya terminó; no está esperando un nuevo despacho.', 'Revisa el resultado y sus evidencias. Un éxito técnico no equivale a aceptación del revisor.')
    elif target.get('mode') == 'goal_acp' and state == 'uncertain':
        subject = ('Creación de conversación sin ID confirmado.' if not target['session']
                   else 'Existe una sesión vinculada. Falta el recibo terminal de este intento.')
        add('acp_uncertain', subject, 'AIO conserva la reserva. Consulta el intento original en el objetivo supervisado.')
    elif state == 'queued' and intent and intent['state'] != 'planned':
        add('prior_send', 'La ejecución figura en cola, pero tiene un intento de envío previo registrado.', 'Concilia la intención y el historial antes de repetir. No se interpreta como una entrega nueva lista para enviar.')
    elif state == 'queued' and target.get('mode') == 'remote_machine':
        capacity_reason()
        if paused:
            add('queue_paused', 'Los nuevos despachos están pausados.', 'Revisa la pausa en el Centro de control.')
        if dependency_unknown or any(not d['satisfied'] for d in dependencies):
            add('dependencies', 'Hay dependencias locales pendientes o sin revisión conservada.', 'Consulta las ejecuciones previas; esta lectura no cambia su estado.')
        if reservations:
            add('reservations', 'El proyecto, agente o hilo remoto está reservado.', 'Espera al cierre del propietario registrado, sin duplicar el envío.')
        add('remote_queue', job['status_detail'] or 'Destino remoto pendiente de la comprobación de disponibilidad, identidad y dependencias por el gestor.',
            'Consulta la máquina y su cierre remoto; no se consulta ni utiliza Herdr local.')
    elif state == 'queued':
        capacity_reason()
        if paused:
            add('queue_paused', 'Los nuevos despachos están pausados.', 'Revisa la pausa en el Centro de control. Este panel no la cambia.')
        if dependency_unknown:
            add('dependency_unknown', 'No se puede reconstruir la lista de dependencias de esta revisión.', 'Concilia la revisión guardada antes de interpretar la espera; no se deduce que esté lista.')
        if any(not d['satisfied'] for d in dependencies):
            add('dependencies', 'Hay dependencias cuya última ejecución no cumple la regla de cierre.', 'Consulta las ejecuciones enlazadas: éxito técnico y aceptación humana vigente cuando se haya solicitado. Una valoración de Jev no libera dependencias.')
        if control_blockers:
            add('control_publication_wait', 'Publicación CONTROL pendiente de conciliación: ' + ', '.join(b['id'] for b in control_blockers) + '.', 'Consulta esos intentos antes de reanudar; no se vuelve a publicar ni se infiere ausencia de efecto.')
        if reservations:
            add('reservations', 'Hay recursos necesarios reservados, según el registro actual.', 'Consulta el ocupante indicado. No liberes reservas ni dupliques el encargo desde esta explicación.')
        if not reasons:
            add('queue_ready', 'No hay pausa, dependencia pendiente ni reserva registrada para esta ejecución.', 'Espera al siguiente ciclo y comprueba el estado del servicio si no avanza. La cola aplica prioridad y antigüedad; no se garantiza hora ni turno de envío.')
    elif target.get('mode') == 'remote_machine':
        add('remote_execution', job['status_detail'] or 'Despacho remoto pendiente de conciliación o aceptación.',
            'Consulta el mismo despacho y sus recibos; una ejecución técnica terminada no libera por sí sola la aceptación remota.')
    elif state == 'blocked':
        add('permission', job['blocked_reason'] or 'El agente tiene un bloqueo o pregunta registrados.', 'Revisa el diálogo de Herdr; este panel no concede ni deniega permisos.')
    elif state == 'needs_decision':
        add('decision', job['status_detail'] or 'Hay una decisión pendiente registrada.', 'Consulta la decisión y su evidencia abajo. No reenvíes sin conciliar lo que ya pudo ocurrir.')
    elif state == 'uncertain' or (intent and intent['state'] == 'uncertain'):
        add('uncertain', 'No está confirmado el resultado del envío.', 'Concilia la evidencia antes de repetir. Esta lectura no reintenta el envío.')
    elif state == 'waiting_agent':
        add('agent_wait', job['status_detail'] or 'El motor registró espera del agente.', 'Consulta la última observación y su fecha. No se consulta Herdr ni se deduce un ocupante externo en esta pantalla.')
    elif state in ('reserved', 'preparing'):
        add('preparing', 'El motor está preparando el destino; esta ejecución ya pasó la selección inicial de cola.', 'Consulta el estado y las intenciones de abajo. Pausar nuevos despachos no detiene una ejecución ya reservada.')
    elif state == 'sending':
        add('sending', 'El envío está en curso según el estado guardado.', 'Espera su conciliación; no envíes otro encargo para sustituirlo.')
    elif state == 'running':
        add('running', 'La ejecución está en marcha según el estado guardado.', 'Consulta la salida y la evidencia; estar en marcha no demuestra que esté terminada.')
    elif state == 'resuming':
        add('resuming', 'Hay una decisión registrada en proceso de aplicación.', 'Espera su resultado antes de intentar otra decisión.')
    else:
        add('unknown', 'El estado registrado requiere revisar el historial técnico.', 'Consulta los errores y checkpoints antes de cualquier reintento; no se deduce una causa nueva.')
    if job['cancel_requested'] and state not in TERMINAL:
        add('cancellation', 'Se registró una solicitud de cancelación, aún no un resultado final.', 'Espera a que el motor la concilie; no se afirma que los efectos se hayan deshecho.')
    return {'observed_at':time.time() if at is None else at, 'status_at':job['updated_at'],
            'status':state, 'task_revision':job['task_revision'], 'priority':job['priority'],
            'paused':paused, 'reasons':reasons, 'dependencies':dependencies, 'dispatch_capacity':capacity,
            'dependency_unknown':dependency_unknown, 'reservations':reservations, 'control_blockers':control_blockers,
            'target':target, 'target_unknown':target_unknown, 'send_state':intent['state'] if intent else 'not_recorded',
            'agent_status':job['agent_status'], 'occurrence':occurrence, 'schedule':schedule,
            'job_id':jid, 'read_only':True}
