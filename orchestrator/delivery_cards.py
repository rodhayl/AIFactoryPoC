"""CONTROL delivery projection. No Git, dispatch, RPC, rescheduling or acceptance writes."""
from __future__ import annotations

from datetime import datetime
import json
import re
from urllib.parse import quote

from .control import read_state
from .coordinator_view import control_owner_agent, retained_control_activity

SHA = re.compile(r'[0-9a-f]{64}')
OID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')
MARKER = re.compile(r'AIO-CONTROL/1 ([0-9a-f]{64}) ([0-9a-f]{64}) (received|progress|partial|reported-complete)')
PHASES = {'received': 'recibido', 'progress': 'en curso', 'partial': 'resultado parcial declarado',
          'reported-complete': 'resultado declarado; no es un cierre formal'}


def date(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return value if parsed.tzinfo is not None else None
    except ValueError:
        return None


def retained_snapshots(project, source):
    """Called only during the original passive bridge read, not in either GUI."""
    if getattr(project, 'mode', None) != 'control' or not getattr(project, 'control_state', None):
        return None
    state = read_state(project.control_state)
    if not (state['compatible'] and state['integrity'] and state['source'] == source.expected_source):
        return None
    return {(r['commit'], r['sha256']): r for r in state['controls'] if r['state'] != 'UNKNOWN'}


def enrich(event, snapshots):
    """Whitelist narrow fields from the already hash-checked bridge and reader."""
    origin = {'commit': event['commit'], 'control_sha256': event['control_sha256']}
    if date(event.get('returned_at')) and event['status'] == 'QUEUE_CALL_RETURNED':
        origin['notice_returned_at'] = event['returned_at']
    attempts = event.get('attempts')
    if isinstance(attempts, list) and all(isinstance(a, dict) and isinstance(a.get('id'), str)
            and re.fullmatch('[0-9a-f]{32}', a['id']) for a in attempts):
        ids = {a['id'] for a in attempts}
        if len(ids) == len(attempts):
            origin['attempts_recorded'] = len(ids)
    record = (snapshots or {}).get((event['commit'], event['control_sha256']))
    origin['snapshot_check'] = 'observed' if record else ('not_observed' if snapshots is not None else 'unknown')
    if record and date(record.get('observed_at')):
        origin['snapshot_at'] = record['observed_at']
    return origin


def _obj(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _origin_row(db, source, cfg, kind):
    return db.rows('SELECT id,source_event_id,origin_json,source_at,observed_at,phase FROM inbound_events '
                   'WHERE source_key=? AND project_id=? AND agent_id=? AND source_id=? AND kind=? ORDER BY id DESC',
                   (source.key(cfg), source.project_id, source.agent_id, source.id, kind))


def _markers(db, cfg, native):
    markers = {}
    if not native:
        return markers
    # Inspect only explicit whole-message receipt candidates, not arbitrary commentary.
    for row in db.rows("SELECT e.source_event_id,e.text,e.origin_json,e.observed_at FROM inbound_events e WHERE e.source_key=? "
            "AND source_id=? AND project_id=? AND agent_id=? AND kind='message' AND text LIKE 'AIO-CONTROL/1 %' "
            "AND NOT EXISTS (SELECT 1 FROM inbound_events newer WHERE newer.source_key=e.source_key "
            "AND newer.source_event_id=e.source_event_id AND newer.id>e.id) ORDER BY e.id DESC",
            (native.key(cfg), native.id, native.project_id, native.agent_id)):
        m = MARKER.fullmatch(row['text'])
        o = _obj(row['origin_json'])
        turn = o.get('turn_id')
        if (not m or o.get('thread_id') != native.thread_id or not isinstance(turn, str) or not ID.fullmatch(turn)
                or not isinstance(o.get('item_id'), str) or row['source_event_id'] != turn + ':' + o['item_id']):
            continue
        markers.setdefault((m[1], m[2]), {}).setdefault(turn, (PHASES[m[3]], row['observed_at']))
    return markers


def cards(cfg, db, filters=None):
    """Join by active source fingerprint + owner + exact event, commit and bytes."""
    from .agent_inbox import digest
    filters = filters or {}
    if filters.get('priority'):
        return []  # externally observed deliveries do not establish queue priority
    activity = retained_control_activity(cfg, db)
    results = []
    for pid, binding in cfg.bridges.items():
        project = cfg.projects.get(pid)
        if not project or project.mode != 'control' or filters.get('project') not in (None, '', pid):
            continue
        aid = control_owner_agent(cfg, pid, binding)
        if not aid or filters.get('agent') not in (None, '', aid):
            continue
        scope = [s for s in cfg.inbound_sources.values() if s.project_id == pid and s.agent_id == aid
                 and s.thread_id == binding.thread_id]
        bs = [s for s in scope if s.kind == 'bridge' and s.expected_source == binding.source]
        ns = [s for s in scope if s.kind == 'codex' and s.enabled]
        if len(bs) != 1:
            continue
        source = bs[0]
        marks = _markers(db, cfg, ns[0] if len(ns) == 1 else None)
        state = db.one('SELECT status,next_refresh_at FROM inbound_sources WHERE source_key=?', (source.key(cfg),))
        last_message = None
        if len(ns) == 1:
            native = ns[0]
            row = db.one("SELECT origin_json,observed_at FROM inbound_events WHERE source_key=? AND source_id=? "
                         "AND project_id=? AND agent_id=? AND kind='message' ORDER BY id DESC LIMIT 1",
                         (native.key(cfg),native.id,pid,aid))
            if row:
                o = _obj(row['origin_json'])
                turn_id = o.get('turn_id')
                if o.get('thread_id') == native.thread_id and isinstance(turn_id,str) and ID.fullmatch(turn_id):
                    last_message = (turn_id,row['observed_at'])
        bstate = db.one('SELECT fingerprint,status,last_event_json FROM managed_bridges WHERE project_id=?',(pid,))
        uncertain_id = None
        if bstate and bstate['status']=='UNCERTAIN' and bstate['fingerprint']==binding.fingerprint(project):
            uncertain_id = _obj(bstate['last_event_json']).get('id')
        latest = {}
        for row in _origin_row(db, source, cfg, 'bridge'):
            o = _obj(row['origin_json'])
            commit, sha, eid = o.get('commit'), o.get('control_sha256'), row['source_event_id']
            if (not OID.fullmatch(commit if isinstance(commit,str) else '') or not SHA.fullmatch(sha if isinstance(sha,str) else '')
                    or eid != digest({'source':binding.source, 'commit':commit, 'control_sha256':sha})):
                continue
            if eid in latest:
                if not latest[eid]['snapshot_at'] and date(o.get('snapshot_at')):
                    latest[eid]['snapshot_at'] = o['snapshot_at']
                continue
            bound = marks.get((eid, sha), {})
            turn = next(iter(bound)) if len(bound) == 1 else None
            item = dict(project_id=pid, project_name=project.label, agent_id=aid, event=eid,
                        commit=commit, sha=sha, seen_at=row['observed_at'], event_at=date(row['source_at']),
                        phase=row['phase'], returned_at=date(o.get('notice_returned_at')),
                        attempts=o.get('attempts_recorded') if type(o.get('attempts_recorded')) is int else None,
                        snapshot_at=date(o.get('snapshot_at')), snapshot_check=o.get('snapshot_check'),
                        activity=activity.get(pid), last_message=last_message, reports=[],
                        historic=None, turn=turn, turn_fact=bound.get(turn), conflicting=len(bound)>1,
                        stale=not source.enabled or not state or state['status']=='UNKNOWN',
                        next_at=state['next_refresh_at'] if source.enabled and state else None, jobs=[],
                        href='/projects/'+quote(pid,safe='')+'/control#delivery-'+eid)
            latest[eid] = item
        # Reuse only current publication and validated per-job result (never the latest project return).
        if latest and project.control_delivery:
            from .control_followup import read_followup
            from .control_job_result import read_job_result
            from .local_acceptance import view as acceptance_view
            by_key = {(c['commit'],c['sha']): c for c in latest.values()}
            for job in db.rows("SELECT id,title FROM jobs WHERE project_id=? AND status='control_published'", (pid,)):
                follow = read_followup(db,cfg,job['id'])
                pub = follow.get('publication') or {}
                card = by_key.get((pub.get('commit'), pub.get('control_sha256')))
                if (not card or follow.get('reason_code') in ('SOURCE_MISSING','SOURCE_CHANGED','CHANNEL_CHANGED',
                        'PUBLICATION_CHANGED','RETAINED_INVALID') or
                        (follow.get('source') or {}).get('expected_source') != binding.source):
                    continue
                result = read_job_result(db,cfg,job['id'])
                verified = result.get('receipt') if result['status']=='REPORTED_COMPLETE' else None
                old = result.get('last_verified') or {}
                native = old.get('native') or {}
                prior = old if (not verified and (native.get('identity') or {}).get('job_id') == job['id']
                                and native.get('publication')==pub) else {}
                card['jobs'].append({'id': job['id'], 'title': job['title'],
                    'prior':(prior.get('receipt') or {}).get('sha256'), 'prior_at':prior.get('observed_at'),
                    'status': result['status'], 'receipt': verified.get('sha256') if verified else None,
                    'acceptance':acceptance_view(db,job['id'])['label'], 'at':result.get('last_observed_at'), 'origin':(result.get('origin') or {}).get('commit')})
        for c in latest.values():
            c['issue'] = ('Dos turnos declaran la misma entrega; contrasta sus recibos.' if c['conflicting']
                          else 'El aviso original tiene un efecto incierto; concílialo sin reenviar.' if c['phase']=='QUEUE_UNCERTAIN' or (c['phase']=='QUEUE_ATTEMPTED' and c['event']==uncertain_id) else None)
            if not filters.get('q') or filters['q'].casefold() in ' '.join([pid,aid,project.label,c['event'],c['sha'],c['commit'],
                                                    *(j['title'] for j in c['jobs'])]).casefold():
                results.append(c)
    return sorted(results, key=lambda c: (c['event_at'] or '',c['seen_at'],c['event']),reverse=True)
