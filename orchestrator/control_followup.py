"""Passive, durable per-job CONTROL observation. No reader invocation or network.

The owner may declare a whole CONTROL complete with an arbitrary retained receipt.
That is not proof that this job's criteria passed. This module NEVER changes jobs,
intents, reservations, decisions, dependencies, the reader, or the Git repository.
Only the feature's own tables in the existing application database are written.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from .control import canonical, read_state, _read
from .control_delivery import assignment

LOG = logging.getLogger(__name__)
STATES = {'OBSERVED': 1, 'ACCEPTED_PENDING': 2, 'FINISHED': 3}
SCHEMA = """
CREATE TABLE IF NOT EXISTS control_followup (
 job_id TEXT PRIMARY KEY REFERENCES jobs(id), version INTEGER NOT NULL,
 publication_key TEXT NOT NULL, source_json TEXT NOT NULL,
 observation_json TEXT NOT NULL, last_verified_json TEXT,
 observed_at REAL NOT NULL, next_check_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS control_followup_history (
 id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
 observation_json TEXT NOT NULL, observed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS control_followup_history_job ON control_followup_history(job_id,id);
"""


def _hash(value):
    return hashlib.sha256(value).hexdigest()


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'))


def _decoded(value):
    from .control import _pairs, _invalid_constant
    return json.loads(value, object_pairs_hook=_pairs, parse_constant=_invalid_constant)


def _empty(available=True, reason='Todavía no se ha observado el retorno de este encargo.', code='NOT_OBSERVED'):
    return {'available': available, 'status': 'UNKNOWN', 'reason': reason, 'reason_code': code,
            'stale': True, 'last_observed_at': None, 'source': None, 'publication': None,
            'owner': None, 'receipt': None,
            'closure': {'declared_complete': False, 'declaration': None,
                        'semantic_success': 'UNVERIFIED', 'acceptance': 'NOT_REVIEWED'},
            'last_verified': None, 'history': []}


class ObservationError(ValueError):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


def _need(condition, code, message):
    if not condition:
        raise ObservationError(code, message)


def pin_source(cfg, project):
    """Capture explicit configuration for a NEW publication, without I/O.

    Unconfigured/invalid observation never blocks publication. The intent records
    None in that case; it cannot silently acquire a different source afterwards.
    Source enabled is checked at observation, not included in immutable identity.
    """
    sid = getattr(project, 'control_followup_source', '')
    owner = getattr(project, 'control_followup_owner', '')
    source = cfg.inbound_sources.get(sid)
    if not (project.mode == 'control' and project.control_state and source
            and source.project_id == project.id and _safe_identity_text(source.expected_source)
            and _safe_identity_text(sid) and _safe_identity_text(owner)
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', owner)
            and source.kind in ('bridge', 'git')):
        return None
    return {'schema': 'aiorchestrator-control-followup-binding/1', 'source_id': sid,
            'source_key': source.key(cfg), 'expected_source': source.expected_source,
            'expected_owner': owner, 'project_id': project.id,
            'project_path': str(project.path), 'control_state': str(project.control_state)}


def _publication(db, cfg, jid):
    job = db.job(jid)
    _need(job is not None, 'MISSING_JOB', 'No se conserva el encargo.')
    target = _decoded(job['target_json'] or '{}')
    _need(isinstance(target, dict) and target.get('mode') == 'control', 'NOT_CONTROL', 'No es un encargo CONTROL.')
    project = cfg.projects.get(job['project_id'])
    _need(project is not None and project.mode == 'control' and project.control_delivery,
          'MISSING_PROJECT', 'El proyecto o canal CONTROL no está configurado.')
    _need(target == project.control_delivery.target(), 'CHANNEL_CHANGED',
          'El canal CONTROL cambió; el historial no se atribuye al destino nuevo.')
    intent = db.intent(jid, 'send_prompt')
    _need(job['status'] == 'control_published' and intent['state'] == 'done',
          'PUBLICATION_NOT_VERIFIED', 'La publicación de este encargo no está verificada; no se infiere ejecución.')
    detail = intent['detail']
    _need(isinstance(detail, dict) and detail.get('publication') == 'verified',
          'PUBLICATION_NOT_VERIFIED', 'No se conserva una publicación CONTROL verificada.')
    for name, pattern in [('commit', r'[0-9a-f]{40}|[0-9a-f]{64}'),
                          ('assignment_sha256', r'[0-9a-f]{64}'), ('control_sha256', r'[0-9a-f]{64}')]:
        _need(isinstance(detail.get(name), str) and re.fullmatch(pattern, detail[name]),
              'PUBLICATION_INVALID', 'La identidad retenida de publicación no es válida.')
    expected_path = project.control_delivery.assignments_dir + '/' + jid + '.json'
    revision = db.task_revision(job['task_id'], job['task_revision'])
    _need(revision is not None and detail.get('assignment_path') == expected_path
          and _hash(assignment(job, revision['objective'], detail.get('job_result_binding'))) == detail['assignment_sha256'],
          'ASSIGNMENT_CHANGED', 'El encargo retenido no coincide con el archivo y hash publicados.')
    publication = {k: detail[k] for k in ('commit', 'control_sha256', 'assignment_path', 'assignment_sha256')}
    binding = detail.get('followup_binding')
    _need(isinstance(binding, dict), 'UNPINNED_SOURCE',
          'Esta publicación no conserva una fuente y propietario fijados; no se reasigna retrospectivamente.')
    key = _hash(canonical({'job_id': jid, 'publication': publication, 'binding': binding,
                           'target': target, 'attempt_id': detail.get('attempt_id')}))
    return job, project, publication, binding, key


def _source(cfg, project, binding):
    current = pin_source(cfg, project)
    _need(current is not None, 'SOURCE_MISSING', 'Falta la fuente de retorno o el propietario explícito configurado.')
    _need(current == binding, 'SOURCE_CHANGED', 'La fuente, el propietario o su identidad cambió; el historial anterior se conserva separado.')
    source = cfg.inbound_sources[binding['source_id']]
    _need(source.enabled, 'SOURCE_DISABLED', 'La fuente de retorno está desactivada; el último resultado conservado no es una observación actual.')
    return source


def _safe_identity_text(value):
    if not isinstance(value, str) or not 0 < len(value) <= 512 or any(ord(c) < 32 for c in value):
        return False
    from .agent_inbox import scrub
    return scrub(value) == value


def _public_source(binding):
    # A corrupt retained pin is untrusted even when its source will be rejected.
    # Do not include its raw text in an UNKNOWN diagnostic or a GET projection.
    if not isinstance(binding, dict):
        return None
    values = {name: binding.get(field) for name, field in
              (('id', 'source_id'), ('expected_source', 'expected_source'), ('expected_owner', 'expected_owner'))}
    if not all(_safe_identity_text(value) for value in values.values()):
        return None
    if not all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', values[name]) for name in ('id', 'expected_owner')):
        return None
    return values


def _date(value):
    _need(isinstance(value, str) and len(value) <= 64, 'RECORD_INVALID', 'Fecha del registro CONTROL no válida.')
    try:
        datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ObservationError('RECORD_INVALID', 'Fecha del registro CONTROL no válida.') from None
    return value


def _observe(project, jid, publication, binding):
    view = read_state(project.control_state)
    _need(view['integrity'] and view['compatible'] and view['source'] == binding['expected_source'],
          'STATE_UNKNOWN', 'Estado CONTROL ausente, incompatible, sin integridad o de otro origen.')
    rows = [r for r in view['controls'] if r['sha256'] == publication['control_sha256']]
    _need(len(rows) == 1 and rows[0]['state'] in STATES, 'CONTROL_NOT_OBSERVED',
          'No hay una observación íntegra del snapshot exacto publicado por este encargo.')
    row = rows[0]
    raw = _read(project.control_state.parent / (publication['control_sha256'] + '.snapshot'))
    marker = f"<!-- AIORCHESTRATOR {jid} sha256={publication['assignment_sha256']} -->".encode()
    reference = f"Lee el encargo completo en `{publication['assignment_path']}` de este commit (SHA256 {publication['assignment_sha256']}).".encode()
    _need(_hash(raw) == publication['control_sha256'] and raw.count(marker) == 1 and raw.count(reference) == 1,
          'ASSIGNMENT_NOT_REFERENCED', 'El snapshot CONTROL exacto no contiene la referencia íntegra de este encargo.')
    result = {'status': row['state'], 'reason': 'El lector observó el snapshot exacto; la ejecución sigue sin comprobar.',
              'reason_code': row['state'], 'source': _public_source(binding), 'publication': publication,
              'owner': None, 'receipt': None,
              'closure': {'declared_complete': False, 'declaration': None,
                          'semantic_success': 'UNVERIFIED', 'acceptance': 'NOT_REVIEWED'}}
    if row['state'] != 'OBSERVED':
        _need(row['executor_id'] == binding['expected_owner'], 'OWNER_CHANGED',
              'La aceptación pertenece a otro ejecutor; no se atribuye a este encargo.')
        result['owner'] = {'acceptance_id': row['acceptance_id'], 'executor_id': row['executor_id'],
                           'accepted_at': _date(row['accepted_at'])}
        result['reason'] = 'El propietario fijado aceptó el CONTROL; no acredita actividad actual ni resultado del encargo.'
    if row['state'] == 'FINISHED':
        digest = row['completion']['sha256']
        body = _read(project.control_state.parent / (digest + '.snapshot'))
        _need(bool(body) and _hash(body) == digest, 'RECEIPT_CHANGED', 'El recibo retenido no conserva su integridad.')
        # The real reader accepts opaque bytes, not a universal result schema.
        # Hash evidence is retained even when it cannot safely be rendered.
        text, exportable = None, False
        if len(body) <= 64000:
            try:
                from .agent_inbox import scrub
                candidate = body.decode('utf-8')
                if scrub(candidate) == candidate:
                    text, exportable = candidate, True
            except (UnicodeError, ValueError):
                pass
        result['receipt'] = {'sha256': digest, 'text': text, 'exportable': exportable,
                             'source_kind': row['completion']['source_kind'], 'integrity': True}
        result['closure'].update(declared_complete=True, declaration='whole-assignment-completed',
                                 declared_at=_date(row['completion']['finished_at']))
        result['reason'] = ('El propietario declaró terminado este snapshot CONTROL con recibo íntegro. '
                            'No verifica los criterios de este encargo, no acepta su resultado y no libera dependencias.')
    return result


def _transition(previous, current):
    if not previous or current['status'] == 'UNKNOWN':
        return
    _need(STATES[current['status']] >= STATES[previous['status']], 'STATE_REGRESSED',
          'El estado del propietario retrocedió; se conserva la observación anterior sin reinterpretarla.')
    if previous['owner']:
        _need(current['owner'] == previous['owner'], 'ACCEPTANCE_CHANGED',
              'La identidad de aceptación cambió; se conserva la evidencia anterior.')
    if previous['receipt']:
        _need(current['receipt']['sha256'] == previous['receipt']['sha256']
              and current['closure'] == previous['closure'], 'CLOSURE_CHANGED',
              'El cierre retenido cambió; se conserva la evidencia anterior sin sustituirla.')


def _record(db, jid):
    if db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='control_followup'") is None:
        return None
    return db.one('SELECT * FROM control_followup WHERE job_id=?', (jid,))


def _encode_payload(payload, jid, key):
    data = {'schema': 'aiorchestrator-control-observation/1', 'job_id': jid,
            'publication_key': key, 'payload': payload}
    return _json({'data': data, 'sha256': _hash(canonical(data))})


def _safe_payload(raw, jid, key):
    envelope = _decoded(raw)
    _need(isinstance(envelope, dict) and set(envelope) == {'data', 'sha256'},
          'RETAINED_INVALID', 'La observación retenida no conserva su integridad.')
    data = envelope['data']
    _need(isinstance(data, dict) and set(data) == {'schema', 'job_id', 'publication_key', 'payload'}
          and data['schema'] == 'aiorchestrator-control-observation/1'
          and _hash(canonical(data)) == envelope['sha256'] and data['job_id'] == jid,
          'RETAINED_INVALID', 'La observación retenida no conserva su identidad e integridad.')
    obj = data['payload']
    _need(isinstance(obj, dict) and obj.get('status') in (*STATES, 'UNKNOWN')
          and isinstance(obj.get('closure'), dict),
          'RETAINED_INVALID', 'La observación retenida no es compatible.')
    _need(data['publication_key'] == key or (data['publication_key'] == '' and obj['status'] == 'UNKNOWN'),
          'RETAINED_INVALID', 'La observación retenida corresponde a otra publicación.')
    allowed = {'status', 'reason', 'reason_code', 'source', 'publication', 'owner', 'receipt', 'closure', 'observed_at'}
    _need(not set(obj) - allowed and all(_safe_identity_text(obj.get(k)) for k in ('reason', 'reason_code')),
          'RETAINED_INVALID', 'Metadatos de observación incompatibles.')
    source = obj.get('source')
    if source is not None:
        _need(isinstance(source, dict) and set(source) == {'id', 'expected_source', 'expected_owner'}
              and _public_source({'source_id': source.get('id'), **source}) == source,
              'RETAINED_INVALID', 'Origen retenido incompatible.')
    publication = obj.get('publication')
    if publication is not None:
        from .control_delivery import repository_path
        _need(isinstance(publication, dict) and set(publication) == {'commit', 'control_sha256', 'assignment_path', 'assignment_sha256'}
              and repository_path(publication['assignment_path'])
              and all(isinstance(publication[k], str) and re.fullmatch(pattern, publication[k]) for k, pattern in
                      [('commit', r'[0-9a-f]{40}|[0-9a-f]{64}'), ('control_sha256', r'[0-9a-f]{64}'), ('assignment_sha256', r'[0-9a-f]{64}')]),
              'RETAINED_INVALID', 'Publicación retenida incompatible.')
    owner = obj.get('owner')
    if owner is not None:
        _need(isinstance(owner, dict) and set(owner) == {'acceptance_id', 'executor_id', 'accepted_at'}
              and isinstance(owner['acceptance_id'], str) and re.fullmatch(r'[0-9a-f]{32}', owner['acceptance_id'])
              and source is not None and owner['executor_id'] == source['expected_owner'],
              'RETAINED_INVALID', 'Propietario retenido incompatible.')
        _date(owner['accepted_at'])
    receipt = obj.get('receipt')
    if receipt is not None:
        _need(isinstance(receipt, dict) and set(receipt) == {'sha256', 'text', 'exportable', 'source_kind', 'integrity'}
              and isinstance(receipt['sha256'], str) and re.fullmatch(r'[0-9a-f]{64}', receipt['sha256'])
              and receipt['source_kind'] in ('local-retained', 'return-branch') and receipt['integrity'] is True
              and type(receipt['exportable']) is bool, 'RETAINED_INVALID', 'Recibo retenido incompatible.')
        if receipt['exportable']:
            from .agent_inbox import scrub
            text = receipt['text']
            _need(isinstance(text, str) and _hash(text.encode()) == receipt['sha256'] and scrub(text) == text,
                  'RETAINED_INVALID', 'El texto retenido no conserva la identidad del recibo.')
        else:
            _need(receipt['text'] is None, 'RETAINED_INVALID', 'Un recibo no exportable conserva texto indebido.')
    _need(obj['status'] == 'UNKNOWN' or (source is not None and publication is not None),
          'RETAINED_INVALID', 'Falta la identidad de la observación retenida.')
    _need((owner is not None) == (obj['status'] in ('ACCEPTED_PENDING', 'FINISHED'))
          and (receipt is not None) == (obj['status'] == 'FINISHED'),
          'RETAINED_INVALID', 'La evidencia retenida no corresponde al estado.')
    closure = obj['closure']
    _need(set(closure) == ({'declared_complete', 'declaration', 'semantic_success', 'acceptance', 'declared_at'}
                          if obj['status'] == 'FINISHED' else {'declared_complete', 'declaration', 'semantic_success', 'acceptance'})
          and closure.get('declaration') == ('whole-assignment-completed' if obj['status'] == 'FINISHED' else None),
          'RETAINED_INVALID', 'Declaración retenida incompatible.')
    if obj['status'] == 'FINISHED':
        _date(closure['declared_at'])
    if 'observed_at' in obj:
        _need(type(obj['observed_at']) in (float, int) and math.isfinite(obj['observed_at']),
              'RETAINED_INVALID', 'Fecha de observación retenida inválida.')
    _need(closure.get('semantic_success') == 'UNVERIFIED' and closure.get('acceptance') == 'NOT_REVIEWED'
          and closure.get('declared_complete') is (obj['status'] == 'FINISHED'),
          'RETAINED_INVALID', 'La observación retenida no conserva el contrato de cierre.')
    return obj


def read_followup(db, cfg, job_id):
    """Read retained evidence only: never inspect source files, git, agents or network.

    last_verified has status/reason/source/publication/owner/receipt/closure and
    observed_at. history is append-only observations with that same shape and id.
    Current UNKNOWN never conceals last_verified. Its provenance remains dated.
    No wall-clock freshness threshold is invented.
    """
    out = _empty()
    retained = None
    try:
        retained = _record(db, job_id)
        if retained:
            if retained['last_verified_json']:
                out['last_verified'] = _safe_payload(retained['last_verified_json'], job_id, retained['publication_key'])
            for r in db.rows('SELECT * FROM control_followup_history WHERE job_id=? ORDER BY id', (job_id,)):
                try:
                    payload = _safe_payload(r['observation_json'], job_id, retained['publication_key'])
                    out['history'].append(dict(payload, observed_at=r['observed_at'], id=r['id']))
                except (ObservationError, ValueError, TypeError, KeyError):
                    out['history'].append({'id': r['id'], 'observed_at': r['observed_at'], 'status': 'UNKNOWN',
                                           'reason': 'Registro histórico ilegible o sin integridad.'})
            item = _safe_payload(retained['observation_json'], job_id, retained['publication_key'])
            out.update(item, last_observed_at=retained['observed_at'], stale=item['status'] == 'UNKNOWN')
        _, project, publication, binding, key = _publication(db, cfg, job_id)
        out.update(publication=publication, source=_public_source(binding))
        _source(cfg, project, binding)
        if retained:
            _need(not retained['publication_key'] or retained['publication_key'] == key, 'PUBLICATION_CHANGED',
                  'La identidad de publicación cambió; la evidencia retenida corresponde a la anterior.')
        return out
    except ObservationError as exc:
        out.update(status='UNKNOWN', reason=exc.message, reason_code=exc.code, stale=True,
                   owner=None, receipt=None, closure=_empty()['closure'])
        if exc.code in ('NOT_CONTROL', 'MISSING_JOB'):
            out['available'] = False
        return out
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        out.update(status='UNKNOWN', reason='No se puede interpretar el seguimiento retenido de este encargo.',
                   reason_code='RETAINED_INVALID', stale=True, owner=None, receipt=None, closure=_empty()['closure'])
        return out


class ControlFollowup:
    def __init__(self, db, cfg, *, clock=time.time):
        self.db, self.cfg, self.clock = db, cfg, clock
        # Feature storage only. Existing DB backup/restore copies all tables.
        # No job/schema migration, interpretation of legacy jobs or external I/O.
        with db.tx() as c:
            for statement in SCHEMA.split(';'):
                if statement.strip():
                    c.execute(statement)

    def refresh(self, job_id):
        """Observe one published job; CAS discards late/competing observations."""
        t = self.clock()
        row = _record(self.db, job_id)
        version = row['version'] if row else 0
        previous = None
        key = row['publication_key'] if row else ''
        binding = None
        try:
            if row:
                binding = _decoded(row['source_json'])
                _need(binding is None or isinstance(binding, dict), 'RETAINED_INVALID', 'El vínculo retenido no es válido.')
            if row and row['last_verified_json']:
                previous = _safe_payload(row['last_verified_json'], job_id, key)
            _, project, publication, new_binding, new_key = _publication(self.db, self.cfg, job_id)
            _need(not key or key == new_key, 'PUBLICATION_CHANGED',
                  'La identidad de publicación cambió; la evidencia retenida corresponde a la anterior.')
            key, binding = new_key, new_binding
            source = _source(self.cfg, project, binding)
            observation = _observe(project, job_id, publication, binding)
            _transition(previous, observation)
            interval = source.refresh_interval_s
        except ObservationError as exc:
            if exc.code in ('NOT_CONTROL', 'MISSING_JOB'):
                return read_followup(self.db, self.cfg, job_id)
            observation = {k: v for k, v in _empty(reason=exc.message, code=exc.code).items()
                           if k not in ('available', 'stale', 'last_observed_at', 'last_verified', 'history')}
            if binding:
                observation['source'] = _public_source(binding)
            interval = 60
        except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
            observation = {k: v for k, v in _empty(reason='La fuente de retorno no pudo comprobarse; se conserva la evidencia previa.',
                                                   code='READ_FAILED').items()
                           if k not in ('available', 'stale', 'last_observed_at', 'last_verified', 'history')}
            interval = 60
        with self.db.tx() as c:
            current = c.execute('SELECT * FROM control_followup WHERE job_id=?', (job_id,)).fetchone()
            if (current['version'] if current else 0) != version:
                return read_followup(self.db, self.cfg, job_id)
            # Recheck live config and the immutable publication at the commit
            # boundary. A late read cannot publish under a rebound destination.
            if observation['status'] != 'UNKNOWN':
                try:
                    _, project, _, candidate_binding, candidate_key = _publication(self.db, self.cfg, job_id)
                    _need(candidate_key == key and candidate_binding == binding, 'PUBLICATION_CHANGED',
                          'La publicación cambió durante la observación.')
                    _source(self.cfg, project, binding)
                except ObservationError as exc:
                    observation = {k: v for k, v in _empty(reason=exc.message, code=exc.code).items()
                                   if k not in ('available', 'stale', 'last_observed_at', 'last_verified', 'history')}
            encoded = _encode_payload(observation, job_id, key)
            verified = current['last_verified_json'] if current else None
            if observation['status'] != 'UNKNOWN':
                verified = _encode_payload(dict(observation, observed_at=t), job_id, key)
            if current is None or current['observation_json'] != encoded:
                c.execute('INSERT INTO control_followup_history(job_id,observation_json,observed_at) VALUES(?,?,?)',
                          (job_id, encoded, t))
            c.execute('INSERT INTO control_followup VALUES(?,?,?,?,?,?,?,?) '
                      'ON CONFLICT(job_id) DO UPDATE SET version=excluded.version,publication_key=excluded.publication_key,'
                      'source_json=excluded.source_json,observation_json=excluded.observation_json,'
                      'last_verified_json=excluded.last_verified_json,observed_at=excluded.observed_at,next_check_at=excluded.next_check_at',
                      (job_id, version + 1, key, _json(binding), encoded, verified, t, t + interval))
        return read_followup(self.db, self.cfg, job_id)

    def refresh_due(self):
        t = self.clock()
        jobs = self.db.rows("SELECT j.id FROM jobs j LEFT JOIN control_followup f ON f.job_id=j.id "
                            "WHERE j.status='control_published' AND (f.job_id IS NULL OR f.next_check_at<=?) ORDER BY j.created_at,j.id", (t,))
        for job in jobs:
            try:
                self.refresh(job['id'])
            except Exception:
                # A broken retained row cannot suppress another project's reads.
                LOG.error('CONTROL followup unavailable for one retained job; no execution was changed')
        return len(jobs)
