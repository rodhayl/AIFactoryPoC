"""Read-only workflow guidance. No dispatch, review calls, or new lifecycle state.

Technical execution, its receipt/capture and optional model evaluations are separate
facts. This projection deliberately reuses review freshness and wait explanations.
"""
from .db import TERMINAL
from . import wait_explanation, local_acceptance, execution_projection, history_resolution
from .review_inbox import CATEGORIES, PROGRESS, review_summary
from .reviews import source_identity
from .presentation import payload

TECHNICAL = {
    'queued': 'En cola', 'reserved': 'Reservada', 'preparing': 'Preparando agente',
    'waiting_agent': 'Esperando agente', 'blocked': 'Bloqueada', 'sending': 'Enviando',
    'running': 'En ejecución', 'uncertain': 'Envío incierto', 'needs_decision': 'Requiere decisión',
    'resuming': 'Aplicando decisión', 'error': 'Error interno', 'succeeded': 'Terminada con éxito técnico',
    'failed': 'Fallida', 'cancelled': 'Cancelada',
    'control_published': 'Publicado en CONTROL',
    'control_uncertain': 'Publicación CONTROL incierta', 'control_blocked': 'Publicación CONTROL bloqueada',
}


def evaluation(db, store, jid):
    history = sorted(store.history(jid), key=lambda r: (r['created_at'], r['id']), reverse=True)
    # Simulations never overwrite the real provider verdict. A profile's current
    # provider is not evidence of which provider produced a historical evaluation.
    real = next((r for r in history if not r['simulated']), None)
    simulation = next((r for r in history if r['simulated']), None)
    source_unreadable = False
    try:
        current_source = source_identity(db, jid, require_text_receipt=True)
    except (ValueError, TypeError, AttributeError, RecursionError):
        # A retained receipt with an invalid storage type cannot establish the
        # freshness of a review. Do not normalize it into a valid evidence hash.
        current_source = None
        source_unreadable = True
    summary = review_summary(real, current_source, {p['id']: p for p in store.profiles()})
    if source_unreadable and real is not None:
        summary.update(category='unverified', freshness='unverified')
    audit = ((real or {}).get('result') or {}).get('audit') or {}
    metadata_invalid = (summary['progress'] is not None and not isinstance(summary['progress'], str)) or (audit.get('provider') is not None and not isinstance(audit.get('provider'), str))
    if metadata_invalid:
        summary.update(category='unverified', progress=None)
    summary['label'] = 'Evaluación no interpretable' if metadata_invalid else CATEGORIES[summary['category']]
    if summary['category'] == 'available' and summary['progress']:
        summary['label'] = PROGRESS.get(summary['progress'], summary['label'])
    provider = audit.get('provider') if isinstance(audit.get('provider'), str) else None
    summary.update(provider={'jev': 'Jev'}.get(provider, provider) or 'Modelo no identificado', simulation=simulation,
                   metadata_invalid=metadata_invalid,
                   count=len(history), href=f'/jobs/{jid}/reviews' + (f"#review-{real['id']}" if real else '#review-prepare'))
    return summary


CONTROL_LABELS = {
    'UNKNOWN': 'UNKNOWN · seguimiento no verificable',
    'OBSERVED': 'Observado por el lector',
    'ACCEPTED_PENDING': 'CONTROL global aceptado; sigue pendiente',
    'FINISHED': 'Cierre del CONTROL global con recibo íntegro',
}


def control_guidance(followup):
    """Present the exact retained observation, never a new state or activity probe."""
    status = followup.get('status', 'UNKNOWN')
    if followup.get('stale') and followup.get('last_verified'):
        text = ('La observación actual no es verificable. La evidencia anterior se conserva como historial, '
                'no como estado vigente. Concilia la fuente con el propietario antes de repetir el encargo.')
    elif status == 'FINISHED':
        text = ('Consulta el recibo de este CONTROL y contrasta la entrega con sus criterios. '
                'El cierre es una declaración del propietario, no aceptación del resultado ni permiso para liberar dependencias.')
    elif status == 'ACCEPTED_PENDING':
        text = ('Hay aceptación registrada del propietario para este CONTROL global; esta aceptación no demuestra actividad actual '
                'ni acepta la entrega. Un encargo finito puede tener su propio resultado sin cerrar el CONTROL global.')
    elif status == 'OBSERVED':
        text = ('El lector observó este CONTROL, pero no conserva aceptación ni cierre verificables. '
                'Espera su actualización sin duplicar el encargo ni cambiar de propietario.')
    else:
        text = ('Consulta el motivo UNKNOWN y la fuente de seguimiento configurada. La ausencia de evidencia '
                'no demuestra que el encargo no se haya ejecutado y no autoriza repetirlo.')
    return dict(label=CONTROL_LABELS.get(status, CONTROL_LABELS['UNKNOWN']), next_step=text,
                tone='warn' if status == 'UNKNOWN' else '')



def control_job_guidance(result):
    """Finite delivery declaration is separate from both global close and acceptance."""
    if result.get('status') == 'REPORTED_COMPLETE' and not result.get('stale'):
        return dict(label='Resultado del encargo declarado con evidencia íntegra', tone='',
                    next_step='Contrasta la evidencia de este encargo con sus criterios. Su resultado no exige cerrar el CONTROL global, '
                              'no acepta la entrega ni libera dependencias. No repitas el encargo.')
    text = ('El resultado actual del encargo no es verificable. La evidencia anterior se conserva como historial, '
            'no como resultado vigente. Concilia la fuente sin repetir el trabajo.'
            if result.get('last_verified') else
            'No hay un resultado verificable de este encargo. La ausencia en la referencia local no acredita ausencia de trabajo '
            'ni frescura remota; concilia el retorno con el mismo propietario, sin reenviar ni cerrar el CONTROL global.')
    return dict(label='UNKNOWN · resultado del encargo no verificable', tone='warn', next_step=text)


def job_view(db, store, job, *, wait=None, intents=None, cfg=None, resolution_manager=None):
    job = dict(job)
    jid, status = job['id'], job['status']
    if wait is None:
        wait = wait_explanation.explain(db, jid)
    base = f'/jobs/{jid}'
    reviews = evaluation(db, store, jid)
    if intents is None:
        intents = execution_projection.read_intents(db.intents(jid))
    target, target_unknown = execution_projection.read_job_target(db, job)
    metadata_unknown = target_unknown or any(i.get('detail_unknown') for i in intents)
    send = next((i for i in intents if i['kind'] == 'send_prompt'), {})
    detail = send.get('detail', {})
    capture_raw = detail.get('final_output_capture') if isinstance(detail, dict) else None
    capture_invalid = bool(send.get('detail_unknown')) or not isinstance(detail, dict) or (capture_raw is not None and not isinstance(capture_raw, dict))
    capture = capture_raw if isinstance(capture_raw, dict) else {}
    result, receipt_invalid = execution_projection.read_object(job.get('result_json'))
    decision, decision_invalid = execution_projection.read_object(job.get('decision_json'))
    terminal = status in TERMINAL
    bad = status in ('blocked', 'uncertain', 'needs_decision', 'error', 'failed')
    result_label = ('Comprobación técnica superada' if result.get('ok') is True else
                    'Comprobación técnica no superada') if result else ('Sin recibo' if terminal else 'Aún sin recibo')
    if receipt_invalid:
        result_label = 'Recibo no interpretable'
    phases = [
        dict(key='request', label='Encargo', state='Definido', tone='', href=base+'#request'),
        dict(key='execution', label='Ejecución', state=TECHNICAL.get(status, status),
             tone='warn' if bad else ('ok' if status == 'succeeded' else ''), href=base+'#execution-controls'),
        dict(key='result', label='Resultado', state=result_label, tone='ok' if result.get('ok') is True else '', href=base+'#result'),
        dict(key='evaluation', label='Evaluación opcional', state=reviews['label'],
             tone='warn' if reviews['category'] in ('stale', 'unverified', 'error', 'conflict', 'insufficient') else '', href=reviews['href']),
    ]
    alerts = []
    if decision_invalid:
        alerts.append('La decisión guardada no tiene un formato interpretable. Consulta el estado y el historial conservados; no se deducen opciones ni se reenvía.')
    if receipt_invalid:
        alerts.append('El recibo guardado no tiene un formato interpretable. Se conservan la ejecución, la salida y el historial; no se deduce éxito del recibo.')
    if capture_invalid:
        alerts.append('Los metadatos de captura no tienen un formato interpretable. No se confirma una captura completa.')
    if capture.get('state') == 'waiting':
        alerts.append('Captura final en curso; la reserva se conserva mientras se espera la salida.')
    elif capture and capture.get('state') not in ('settled', 'not_sent'):
        alerts.append('Captura final incompleta. Consulta el motivo y la salida conservada; no se reconstruye leyendo el terminal actual.')
    elif terminal and not capture and target.get('mode') != 'goal_acp':
        alerts.append('Captura histórica sin comprobación de asentamiento. La salida no demuestra por sí sola la respuesta completa.')
    if reviews['category'] == 'stale':
        alerts.append('La evaluación guardada está desactualizada: cambió su origen. Se conserva como historial, no como valoración vigente.')
    elif reviews['category'] == 'unverified':
        alerts.append('No se puede comprobar la vigencia de la evaluación guardada.')
    if reviews['category'] in ('insufficient', 'partial', 'incomplete', 'conflict'):
        alerts.append('Consulta los criterios guardados. El motivo detallado del modelo no se conservó; no se deduce qué trabajo falta sólo de esta etiqueta.')
    if job.get('cancel_requested') and not terminal:
        alerts.append('Cancelación solicitada, todavía sin resultado final. No significa que se hayan deshecho efectos.')
    action = dict(label='Ver estado y espera', href=base+'#wait-explanation')
    if status == 'needs_decision':
        if decision_invalid:
            text = 'La decisión conservada no es interpretable. Revisa el registro antes de actuar; no se inventan opciones ni se repite el envío.'
            action = dict(label='Ver historial conservado', href=base+'#execution-history')
        elif decision:
            text = 'Resuelve la decisión técnica pendiente con su evidencia. Es distinta de la evaluación del modelo.'
            action = dict(label='Ver decisión y opciones', href=base+'#execution-decision')
        else:
            text = 'El motor requiere una decisión, pero sus opciones aún no están registradas. Consulta el estado y espera su actualización.'
    elif status == 'blocked':
        text = 'Revisa el bloqueo registrado y resuélvelo en Herdr. La evaluación no concede permisos.'
        action = dict(label='Ver bloqueo', href=base+'#execution-blocked')
    elif status == 'uncertain' or send.get('state') == 'uncertain':
        text = 'Concilia el envío antes de repetirlo. No se sabe con certeza si el agente lo recibió.'
    elif status == 'error':
        text = 'Consulta el error y el historial. La recuperación, cuando esté disponible, continúa el mismo grafo sin crear otro encargo.'
        action = dict(label='Ver historial técnico', href=base+'#execution-history')
    elif terminal:
        action = dict(label='Ver resultado y salida', href=base+'#result')
        if status in ('failed', 'cancelled'):
            text = 'Revisa la causa y los efectos o resultados conservados. Una evaluación no reintenta ni cambia esta ejecución.'
        elif reviews['category'] in ('stale', 'unverified'):
            text = 'Contrasta el resultado actual; puedes preparar una evaluación nueva sin borrar las anteriores.'
        elif reviews['category'] in ('insufficient', 'conflict', 'partial', 'incomplete'):
            text = 'Consulta los criterios de la evaluación y aporta o contrasta la evidencia que falte. No se crea una continuación automáticamente.'
        elif reviews['category'] == 'error':
            text = 'Consulta el diagnóstico de la evaluación. No se reintenta automáticamente; el estado técnico de ejecución se conserva.'
        elif reviews['category'] == 'running':
            text = 'La evaluación está en curso. Espera su resultado sin repetir llamadas.'
        elif reviews['category'] == 'pending':
            text = 'Consulta el resultado. Si lo necesitas, prepara una evaluación opcional con el modelo configurado.'
        else:
            text = 'Contrasta el resultado y la evaluación guardada. El éxito técnico y la recomendación no aceptan la entrega automáticamente.'
    elif capture.get('state') == 'waiting':
        text = 'Espera a que termine la captura final; el recibo ya disponible no implica que la salida esté completa.'
        action = dict(label='Ver captura y salida', href=base+'#output')
    elif status in ('running', 'sending', 'resuming'):
        text = 'Sigue el progreso y la salida disponible. Pausar la cola no detiene esta ejecución.'
        action = dict(label='Ver salida del agente', href=base+'#output')
    elif wait and wait.get('reasons'):
        text = ' '.join(reason['text'] for reason in wait['reasons'])
    else:
        text = 'Consulta la espera y las comprobaciones del motor; no se garantiza una hora de envío.'
    followup = None
    job_result = None
    if target.get('mode') == 'control':
        phases[1].update(label='Publicación CONTROL')
        phases[2].update(state='Recepción y ejecución no verificadas', tone='')
        alerts = [a for a in alerts if 'Captura' not in a]
        text = ('Consulta la recepción, aceptación y recibos del lector CONTROL existente. '
                'El commit publicado no acredita el trabajo ni libera dependencias.')
        if status in ('control_uncertain', 'control_blocked'):
            text = 'Concilia el intento Git y el canal antes de reanudar. No se reintenta ni se cambia de propietario automáticamente.'
        action = dict(label='Ver seguimiento de este encargo', href=base+'#result')
        if cfg is not None:
            from .control_followup import read_followup
            from .control_job_result import read_job_result
            followup = read_followup(db, cfg, jid)
            job_result = read_job_result(db, cfg, jid)
            guidance = control_guidance(followup)
            phases[2].update(label='Seguimiento CONTROL', state=guidance['label'], tone=guidance['tone'])
            if status not in ('control_uncertain', 'control_blocked'):
                text = guidance['next_step']
            if job_result.get('status') == 'REPORTED_COMPLETE' and not job_result.get('stale'):
                finite = control_job_guidance(job_result)
                phases[2].update(label='Resultado del encargo', state=finite['label'], tone=finite['tone'])
                if status not in ('control_uncertain', 'control_blocked'):
                    text = finite['next_step']
    acceptance = local_acceptance.view(db, jid)
    if acceptance['required']:
        phases.append(dict(key='acceptance', label='Aceptación humana', state=acceptance['label'],
                           tone='ok' if acceptance['state'] == 'accepted' else 'warn', href=base+'#local-acceptance'))
        if terminal:
            text = ('Aceptación humana vigente para la evidencia conservada; las dependencias aún respetan la cola y sus recursos.'
                    if acceptance['state'] == 'accepted' else
                    'Comprueba la entrega y registra su aceptación o el motivo de rechazo. El éxito técnico y Jev no liberan sus dependencias.')
            action = dict(label='Ver aceptación y evidencia', href=base+'#local-acceptance')
    resolution = history_resolution.project(db, jid, manager=resolution_manager)
    if resolution and resolution['state'] != 'unlinked':
        text = resolution['next_step']
        action = dict(label='Ver resolución posterior y pendientes', href=base+'#history-resolution')
    if target.get('mode') == 'goal_acp' and status == 'uncertain':
        text = ('Falta el ID que debía devolver el proveedor al crear la conversación. '
                'AIO conserva el intento y la reserva.' if not target['session'] else
                'La sesión está vinculada. AIO espera evidencia del resultado del mismo intento.')
        action = dict(label='Ver intento en el objetivo', href=f"/goals/{target['goal']}#goal-item-{target['item']}")
    if target.get('mode') == 'goal_acp' and status == 'error' and db.one(
            "SELECT 1 FROM events WHERE job_id=? AND kind='acp_prompt_unsent'", (jid,)):
        text = job['status_detail']
        action = dict(label='Ver intento en el objetivo', href=f"/goals/{target['goal']}#goal-item-{target['item']}")
    if metadata_unknown:
        alerts.append('Destino o intenciones no interpretables. Los originales y el propietario se conservan; esta ficha sólo permite consultar.')
        text = 'Consulta el historial y las reservas conservadas para conciliar el registro original. No se reconstruye un destino ni se repite el envío.'
        action = dict(label='Ver historial conservado', href=base+'#execution-history')
    return dict(acceptance=acceptance, history_resolution=resolution, job_id=jid, task_id=job.get('task_id'), task_revision=job.get('task_revision'),
                status=status, terminal=terminal, capture=capture, phases=phases, review=reviews, alerts=alerts,
                next_step=text, action=action, control_followup=followup, control_job_result=job_result)


def task_view(db, store, task, *, cfg=None, resolution_manager=None):
    selected = task.get('job')
    if selected:
        # Selected by the existing projection: old active blockers precede newer
        # terminal occurrences. Never show a different execution's evaluation.
        return job_view(db, store, db.job(selected['id']), cfg=cfg, resolution_manager=resolution_manager)
    return None
