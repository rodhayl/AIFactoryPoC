"""Read-only attention projection from retained local and remote records.

The existing managers validate receipts, clarification and acceptance. This module
only selects a next-step link. It never refreshes an agent or changes a decision.
"""
from __future__ import annotations

from urllib.parse import quote

KINDS = ('question', 'decision', 'issue', 'review')


def attention(workspace, remote_groups=()):
    filters = workspace['filters']
    projects = {p['id']: p['label'] for p in workspace['scope_projects']}
    agents = {a['id']: a['label'] for a in workspace['scope_agents']}
    primary_views = {j['id']: j for j in workspace['jobs']}
    selected = set(primary_views)
    current_jobs = {card['job']['id'] for card in workspace['cards'] if card.get('job')}
    items, linked = [], set()

    def item(job, pid, aid, href, kind, reason, next_step, observed, *, key):
        return {'id': key, 'title': job.get('title') or 'Encargo sin título',
                'job_id': job.get('primary_job_id') or job.get('id'),
                'project_name': projects.get(pid, pid), 'agent_name': agents.get(aid, aid),
                'project_id': pid, 'agent_id': aid, 'reason': reason, 'next_step': next_step,
                'href': href, 'kind': kind, 'tone': 'danger' if kind == 'issue' else 'warn',
                'observed_at': observed}

    def remote_matches(job):
        ident = job['identity']
        primary = job.get('primary_job_id')
        # The main queue is the authority for all its filters, including priority.
        if primary:
            return primary in selected
        if filters['priority']:
            return False  # no priority recorded for a legacy standalone remote job
        return (not filters['project'] or ident['project_id'] == filters['project']) and (
            not filters['agent'] or ident['agent_id'] == filters['agent']) and (
            not filters['q'] or filters['q'].casefold() in ' '.join(str(v) for v in (
                job.get('id', ''), job.get('title', ''), job.get('instructions', ''),
                projects.get(ident['project_id'], ident['project_id']),
                agents.get(ident['agent_id'], ident['agent_id']))).casefold())

    for machine, jobs in remote_groups:
        for job in jobs:
            primary = job.get('primary_job_id')
            if primary:
                linked.add(primary)
            if not remote_matches(job):
                continue
            ident, status = job['identity'], job['status']
            primary_view = primary_views.get(primary, {})
            resolution = primary_view.get('history_resolution') or job.get('history_resolution') or {}
            cv, closure = job.get('clarification_view') or {}, job.get('closure') or {}
            q = cv.get('question') or {}
            attempts = cv.get('attempts') or []
            prior = next((a for a in reversed(attempts) if a.get('question_id') == q.get('question_id')), None)
            terminal = status in ('succeeded', 'failed', 'cancelled')
            kind = reason = next_step = None
            if not terminal and q.get('state') == 'PENDING' and (not prior or prior.get('answer_state') == 'BLOCKED'):
                kind, reason = 'question', 'El agente necesita un dato'
                next_step = ('Abre la pregunta original y responde al mismo trabajo.' if cv.get('can_answer')
                             else cv.get('reason') or 'Abre el detalle: esta pregunta no admite una respuesta con el estado actual.')
            elif not terminal and (cv.get('unreadable') or any(a.get('answer_state') == 'UNCERTAIN' for a in attempts)):
                kind, reason = 'issue', 'No está confirmada la entrega de la respuesta'
                next_step = 'Consulta el mismo retorno antes de volver a responder.'
            elif status in ('unknown', 'dispatching', 'uncertain', 'control_uncertain'):
                kind, reason = 'issue', 'No sabemos si el agente recibió el envío'
                next_step = 'Consulta el mismo intento; no vuelvas a crear el encargo.'
            elif closure and not closure.get('integrity'):
                kind, reason = 'issue', 'No se puede verificar el recibo retenido'
                next_step = 'Abre la evidencia y el diagnóstico; no se infiere aceptación.'
            elif status == 'failed' and resolution.get('resolved'):
                continue  # historical failure has explicit, still-bound documentary resolution
            elif status in ('failed', 'blocked', 'error', 'control_blocked') and (status != 'failed' or not primary or primary in current_jobs):
                kind, reason = 'issue', 'El trabajo tiene un fallo o bloqueo registrado'
                next_step = 'Abre el motivo y el siguiente paso del mismo trabajo.'
            elif closure.get('integrity') and closure.get('can_accept') and closure.get('acceptance') == 'NOT_REVIEWED':
                kind, reason = 'review', 'Entrega pendiente de tu revisión'
                next_step = 'Contrasta el resultado y las pruebas antes de aceptar esta entrega.'
            elif closure.get('integrity') and closure.get('acceptance') == 'REJECTED':
                kind, reason = 'review', 'Entrega rechazada, sin corrección automática'
                next_step = 'Consulta el motivo registrado y decide el siguiente encargo; no se ha reenviado.'
            if kind == 'issue' and status == 'failed' and resolution.get('state') in ('partial', 'stale'):
                reason, next_step = resolution['label'], resolution['next_step']
            if kind:
                href = '/machines/' + quote(machine['id'], safe='') + '/jobs/' + quote(primary or job['id'], safe='')
                anchor = {'question': '#ticket-question', 'review': '#ticket-result',
                          'issue': '#ticket-update' if status in ('unknown', 'dispatching', 'uncertain', 'control_uncertain') else ''}.get(kind, '')
                row = item(job, ident['project_id'], ident['agent_id'], href + anchor, kind, reason,
                           next_step, job.get('updated_at'), key='remote:' + machine['id'] + ':' + job['id'])
                if kind == 'question':
                    row['action_label'] = 'Responder a la pregunta' if cv.get('can_answer') else 'Ver la pregunta'
                items.append(row)

    for job in workspace['jobs']:
        if job['id'] in linked:
            continue  # the validated remote view supplies this execution exactly once
        status, acceptance = job['status'], job['acceptance']
        resolution = job.get('history_resolution') or {}
        kind = reason = next_step = None
        href = '/jobs/' + quote(job['id'], safe='')
        if job.get('uncertain'):
            kind, reason = 'issue', 'No sabemos si el agente recibió el envío'
            next_step = 'Concilia el mismo intento antes de repetir. No se reenvía automáticamente.'
        elif job.get('receipt_unknown') or job.get('decision_unknown'):
            kind, reason = 'issue', 'Hay datos del resultado que no se pueden interpretar'
            next_step = 'Abre el diagnóstico; los datos originales se conservan sin cambios.'
        elif status == 'failed' and resolution.get('resolved'):
            continue
        elif status in ('blocked', 'error', 'failed', 'control_blocked') and (status != 'failed' or job['id'] in current_jobs):
            kind, reason = 'issue', 'El trabajo tiene un fallo o bloqueo registrado'
            next_step = 'Abre el motivo registrado y las acciones disponibles.'
        elif status == 'needs_decision':
            kind, reason = 'decision', 'Este trabajo necesita una decisión'
            next_step = 'Lee la pregunta y sus consecuencias antes de decidir.'
            if job.get('decision'):
                href += '#execution-decision'
        elif acceptance['required'] and status == 'succeeded' and acceptance['state'] != 'accepted':
            kind, reason = 'review', acceptance['label']
            next_step = ('La evidencia cambió. Vuelve a comprobar la entrega actual.'
                         if acceptance['state'] == 'stale' else 'Contrasta los criterios y las pruebas de esta entrega.')
            href += '#local-acceptance'
        if kind == 'issue' and status == 'failed' and resolution.get('state') in ('partial', 'stale'):
            reason, next_step = resolution['label'], resolution['next_step']
            href += '#history-resolution'
        if kind:
            items.append(item(job, job['project_id'], job['agent_id'], href, kind, reason, next_step,
                              job.get('finished_at') or job.get('sent_at') or job.get('created_at'),
                              key='local:' + job['id']))
    for job in primary_views.values():
        card = job.get('supervision') or {}
        if card.get('state') != 'stalled' or card.get('paused'):
            continue
        # Keep real agent questions and permission decisions above the supervisor intervention.
        if any(e['job_id']==job['id'] and e['kind'] in ('question','decision') for e in items):
            continue
        items = [e for e in items if e['job_id']!=job['id'] or e['kind']!='issue']
        items.append(item(job, job['project_id'], job['agent_id'],
                          '/goals/'+quote(card['goal'],safe='')+'#goal-item-'+quote(card['name'],safe=''),
                          'issue', 'El supervisor necesita tu intervención',
                          card['note'] or 'Revisa las pruebas del último intento.',
                          job.get('updated_at'), key='goal:'+card['goal']+':'+card['name']))
    for card in workspace.get('delivery_cards', ()):
        if card['issue']:
            items.append(item({'title':'Entrega CONTROL ' + card['commit'][:10]}, card['project_id'], card['agent_id'],
                              card['href'], 'issue', card['issue'], 'Consulta la ficha y el intento original.',
                              card['seen_at'], key='control:' + card['event']))
    # Stable grouping, not an invented severity score or completion percentage.
    order = {kind: index for index, kind in enumerate(KINDS)}
    items.sort(key=lambda entry: (order[entry['kind']],
                                  entry['kind'] == 'question' and entry.get('action_label') != 'Responder a la pregunta',
                                  entry['project_name'].casefold(), entry['id']))
    return {'overview_attention': items,
            'attention_counts': {'total': len(items), **{kind: sum(e['kind'] == kind for e in items) for kind in KINDS}}}
