"""Passive native finite-job results, independent of the CONTROL owner's ledger.

Uses the existing application clock/database and a configured LOCAL return ref.
No fetch, owner transfer, receipt fabrication, result acceptance or dependency
release. The owner/existing channel is responsible for keeping that ref current.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import math
import sqlite3
import time

from .control_job_protocol import (ASSIGNMENT_SCHEMA, BINDING_SCHEMA, ID, OID, SHA, LocalGit,
                                   ProtocolError, branch_for, canonical, decode, event_id,
                                   identity, matches, need, path_ok, published, sha, validate_binding,
                                   validate_result)

LOG = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS control_job_results (
 job_id TEXT PRIMARY KEY REFERENCES jobs(id), version INTEGER NOT NULL,
 publication_key TEXT NOT NULL, observation_json TEXT NOT NULL, last_verified_json TEXT,
 observed_at REAL NOT NULL, next_check_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS control_job_result_history (
 id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
 observation_json TEXT NOT NULL, observed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS control_job_result_history_job ON control_job_result_history(job_id,id);
"""


@dataclass(frozen=True)
class ControlJobReturn:
    ref: str
    receipts_dir: str


def parse_config(raw, delivery):
    need(isinstance(raw, dict) and set(raw) == {'ref', 'receipts_dir'}, 'Retorno por job: configuración desconocida.')
    need(delivery is not None and path_ok(raw['receipts_dir']), 'Retorno por job: exige canal CONTROL y directorio válido.')
    branch = branch_for(raw['ref'], delivery.remote)
    need(branch != delivery.branch, 'La rama de retorno no puede ser el canal de entrega.')
    need(raw['receipts_dir'] != delivery.assignments_dir, 'Retorno por job: conserva separados encargos y resultados.')
    return ControlJobReturn(**raw)


def _safe(value):
    from .agent_inbox import scrub
    text = json.dumps(value, ensure_ascii=True, sort_keys=True)
    need(scrub(text) == text, 'La identidad de retorno contiene datos no exportables.')


def pin_return(cfg, project, job_id):
    """Pin before publication; historical jobs never acquire today's contract."""
    from .control_followup import pin_source
    config = getattr(project, 'control_job_return', None)
    follow = pin_source(cfg, project)
    if config is None or follow is None or project.control_delivery is None:
        return None
    source = cfg.inbound_sources[follow['source_id']]
    delivery = project.control_delivery
    try:
        parse_config({'ref': config.ref, 'receipts_dir': config.receipts_dir}, delivery)
        binding = {'schema': BINDING_SCHEMA, 'source_id': source.id, 'source_key': source.key(cfg),
                   'expected_source': source.expected_source, 'expected_owner': follow['expected_owner'],
                   'thread_id': source.thread_id, 'remote': delivery.remote, 'remote_url': delivery.remote_url,
                   'delivery_branch': delivery.branch, 'return_ref': config.ref,
                   'return_branch': branch_for(config.ref, delivery.remote),
                   'result_path': config.receipts_dir + '/' + job_id + '.json', 'control_path': delivery.control_path}
        validate_binding(binding)
        _safe(binding)
        return binding
    except (ValueError, TypeError, KeyError):
        return None


def _publication(db, cfg, jid):
    from .control_followup import _publication as control_publication, _source
    job, project, publication, follow, _ = control_publication(db, cfg, jid)
    binding = db.intent(jid, 'send_prompt')['detail'].get('job_result_binding')
    need(binding is not None, 'Esta publicación no fijó retorno por job; no se reasigna retrospectivamente.')
    validate_binding(binding)
    _safe(binding)
    need(binding == pin_return(cfg, project, jid), 'La fuente o el contrato de retorno cambió; se conserva el historial anterior.')
    source = _source(cfg, project, follow)
    who = identity(dict(job, job_id=jid))
    key = publication_key(who, publication, binding)
    return project, source, publication, binding, who, key


def publication_key(who, publication, binding):
    return sha(canonical({'identity': who, 'publication': publication, 'binding': binding}))


def _unknown(reason='Todavía no se ha observado un resultado nativo por job.'):
    return {'status': 'UNKNOWN', 'reason': reason, 'native': None, 'origin': None, 'receipt': None,
            'result_sha256': None, 'closure': {'declared_complete': False, 'declaration': None,
                                            'semantic_success': 'UNVERIFIED', 'acceptance': 'NOT_REVIEWED'}}


def _observe(project, who, publication, binding):
    git = LocalGit(project.path)
    git.verify(binding)
    # Inspect the exact immutable assignment too, not just its locally retained hash.
    actual_who, actual_pub, actual_binding = published(git, publication['commit'], publication['assignment_path'])
    need((actual_who, actual_pub, actual_binding) == (who, publication, binding),
         'El contrato publicado no coincide con el retorno fijado.')
    commit = git.commit(binding['return_ref'])
    raw, blob = git.blob(commit, binding['result_path'])
    data = validate_result(raw, who, publication, binding)
    _safe(data)
    body, receipt_blob = git.blob(commit, data['receipt']['path'])
    need(bool(body) and sha(body) == data['receipt']['sha256'], 'El recibo y la evidencia del mismo commit no conservan su integridad.')
    text = None
    if len(body) <= 64000:
        try:
            from .agent_inbox import scrub
            candidate = body.decode('utf-8')
            if scrub(candidate) == candidate:
                text = candidate
        except (UnicodeError, ValueError):
            pass
    return {'status': 'REPORTED_COMPLETE',
            'reason': 'El propietario fijado declara terminado este job con evidencia íntegra; el CONTROL global conserva su estado.',
            'native': data, 'origin': {'commit': commit, 'blob': blob, 'receipt_blob': receipt_blob,
                                     'ref': binding['return_ref'], 'remote_url': binding['remote_url']},
            'result_sha256': sha(canonical(data)),
            'receipt': {'path': data['receipt']['path'], 'sha256': sha(body), 'text': text,
                        'exportable': text is not None, 'integrity': True},
            'closure': {'declared_complete': True, 'declaration': 'job-completed',
                        'semantic_success': 'UNVERIFIED', 'acceptance': 'NOT_REVIEWED'}}


def _record(db, jid):
    if db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='control_job_results'") is None:
        return None
    return db.one('SELECT * FROM control_job_results WHERE job_id=?', (jid,))


def _encode(payload, jid, key):
    data = {'schema': 'aiorchestrator-control-job-observation/1', 'job_id': jid,
            'publication_key': key, 'payload': payload}
    return canonical({'data': data, 'sha256': sha(canonical(data))}).decode()


def _retained(raw, jid, key):
    env = decode(raw)
    need(isinstance(env, dict) and set(env) == {'data', 'sha256'})
    data = env['data']
    need(isinstance(data, dict) and set(data) == {'schema', 'job_id', 'publication_key', 'payload'}
         and data['schema'] == 'aiorchestrator-control-job-observation/1' and data['job_id'] == jid
         and sha(canonical(data)) == env['sha256'])
    payload = data['payload']
    need(isinstance(payload, dict) and set(payload) in
         ({'status', 'reason', 'native', 'origin', 'receipt', 'result_sha256', 'closure'},
          {'status', 'reason', 'native', 'origin', 'receipt', 'result_sha256', 'closure', 'observed_at'}))
    need(data['publication_key'] == key or (not data['publication_key'] and payload['status'] == 'UNKNOWN'))
    need(payload['status'] in ('UNKNOWN', 'REPORTED_COMPLETE'))
    _safe(payload['reason'])
    need(isinstance(payload['reason'], str) and 0 < len(payload['reason']) <= 512)
    if 'observed_at' in payload:
        need(type(payload['observed_at']) in (int, float) and math.isfinite(payload['observed_at']))
    if payload['status'] == 'UNKNOWN':
        need(all(payload[k] is None for k in ('native', 'origin', 'receipt', 'result_sha256'))
             and payload['closure'] == _unknown()['closure'])
        return payload
    native = payload['native']
    need(isinstance(native, dict))
    binding = validate_binding(native['binding'])
    _safe(binding)
    who = identity(native['identity'])
    need(who['job_id'] == jid)
    publication = native['publication']
    need(isinstance(publication, dict) and set(publication) == {'commit', 'assignment_path', 'assignment_sha256', 'control_sha256'}
         and matches(OID, publication['commit']) and path_ok(publication['assignment_path'])
         and matches(SHA, publication['assignment_sha256']) and matches(SHA, publication['control_sha256']))
    validate_result(canonical({'data': native, 'sha256': sha(canonical(native))}), who, publication, binding)
    _safe(native)
    need(publication_key(who, publication, binding) == key, 'La evidencia retenida pertenece a otra publicación.')
    origin = payload['origin']
    need(isinstance(origin, dict) and set(origin) == {'commit', 'blob', 'receipt_blob', 'ref', 'remote_url'}
         and all(matches(OID, origin[k]) for k in ('commit', 'blob', 'receipt_blob'))
         and origin['ref'] == binding['return_ref'] and origin['remote_url'] == binding['remote_url'])
    receipt = payload['receipt']
    need(isinstance(receipt, dict) and set(receipt) == {'path', 'sha256', 'text', 'exportable', 'integrity'}
         and receipt['path'] == native['receipt']['path'] and receipt['sha256'] == native['receipt']['sha256']
         and receipt['integrity'] is True and type(receipt['exportable']) is bool)
    if receipt['exportable']:
        need(isinstance(receipt['text'], str) and sha(receipt['text'].encode()) == receipt['sha256'])
        from .agent_inbox import scrub
        need(scrub(receipt['text']) == receipt['text'])
    else:
        need(receipt['text'] is None)
    need(payload['result_sha256'] == sha(canonical(native)) and payload['closure'] == {
        'declared_complete': True, 'declaration': 'job-completed',
        'semantic_success': 'UNVERIFIED', 'acceptance': 'NOT_REVIEWED'})
    return payload


def read_job_result(db, cfg, jid):
    """GET-safe: retained DB and current config only, no source/file/Git reads."""
    out = dict(_unknown(), available=True, stale=True, last_observed_at=None, last_verified=None, history=[])
    row = None
    try:
        row = _record(db, jid)
        if row:
            if row['last_verified_json']:
                out['last_verified'] = _retained(row['last_verified_json'], jid, row['publication_key'])
            for r in db.rows('SELECT * FROM control_job_result_history WHERE job_id=? ORDER BY id', (jid,)):
                try:
                    item = _retained(r['observation_json'], jid, row['publication_key'])
                    out['history'].append(dict(item, observed_at=r['observed_at'], id=r['id']))
                except (ValueError, TypeError, KeyError):
                    out['history'].append({'id': r['id'], 'observed_at': r['observed_at'], 'status': 'UNKNOWN',
                                           'reason': 'Registro histórico incompatible o sin integridad.'})
            item = _retained(row['observation_json'], jid, row['publication_key'])
            out.update(item, last_observed_at=row['observed_at'], stale=item['status'] == 'UNKNOWN')
        _, _, _, _, _, key = _publication(db, cfg, jid)
        need(row is None or not row['publication_key'] or row['publication_key'] == key,
             'La publicación cambió; se conserva la evidencia anterior sin reasignarla.')
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        # Never print arbitrary exception text or a corrupt source identity.
        out.update(_unknown('Resultado por job no verificable con la publicación y fuente fijadas; se conserva la evidencia previa.'), stale=True)
    # Public projection excludes internal source keys, repository locations and
    # configuration. Validation always runs against the complete retained data.
    def public(payload):
        result = dict(payload)
        if result.get('native'):
            result['native'] = dict(result['native'])
            b = result['native']['binding']
            result['native']['binding'] = {k: b[k] for k in ('source_id', 'expected_source', 'expected_owner', 'thread_id')}
        if result.get('origin'):
            result['origin'] = {k: v for k, v in result['origin'].items() if k != 'remote_url'}
        return result
    out = public(out)
    out['last_verified'] = public(out['last_verified']) if out['last_verified'] else None
    out['history'] = [public(item) for item in out['history']]
    return out


def _semantic(payload):
    result = dict(payload)
    if result.get('origin'):
        # Moving the branch tip around unchanged blobs is not another delivery.
        result['origin'] = {k: v for k, v in result['origin'].items() if k != 'commit'}
    result.pop('observed_at', None)
    return result


class ControlJobResults:
    def __init__(self, db, cfg, *, clock=time.time):
        self.db, self.cfg, self.clock = db, cfg, clock
        with db.tx() as c:
            for statement in SCHEMA.split(';'):
                if statement.strip():
                    c.execute(statement)

    def refresh(self, jid):
        row = _record(self.db, jid)
        version = row['version'] if row else 0
        key = row['publication_key'] if row else ''
        interval, previous, binding = 60, None, None
        try:
            if row and row['last_verified_json']:
                previous = _retained(row['last_verified_json'], jid, key)
            project, source, publication, binding, who, new_key = _publication(self.db, self.cfg, jid)
            need(not key or key == new_key, 'La publicación cambió; no se reasigna la evidencia.')
            key, interval = new_key, source.refresh_interval_s
            observation = _observe(project, who, publication, binding)
            if previous:
                need(observation['result_sha256'] == previous['result_sha256']
                     and observation['native'] == previous['native'], 'El resultado completado cambió; se conserva el anterior.')
        except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
            observation = _unknown('Resultado por job ausente, cambiado o incompatible; no se infiere finalización ni se repite el encargo.')
        # No storage for nonexistent jobs or other dispatch modes.
        job = self.db.job(jid)
        if job is None:
            return read_job_result(self.db, self.cfg, jid)
        t = self.clock()
        with self.db.tx() as c:
            current = c.execute('SELECT * FROM control_job_results WHERE job_id=?', (jid,)).fetchone()
            if (current['version'] if current else 0) != version:
                return read_job_result(self.db, self.cfg, jid)
            if observation['status'] != 'UNKNOWN':
                try:
                    _, _, _, candidate, _, candidate_key = _publication(self.db, self.cfg, jid)
                    need(candidate == binding and candidate_key == key)
                except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
                    observation = _unknown('La publicación o fuente cambió durante la observación; se conserva la evidencia previa.')
            encoded = _encode(observation, jid, key)
            last = current['last_verified_json'] if current else None
            if observation['status'] != 'UNKNOWN':
                last = _encode(dict(observation, observed_at=t), jid, key)
            changed = True
            if current:
                try:
                    changed = _semantic(_retained(current['observation_json'], jid, key)) != _semantic(observation)
                except (ValueError, TypeError, KeyError):
                    pass
            if changed:
                c.execute('INSERT INTO control_job_result_history(job_id,observation_json,observed_at) VALUES(?,?,?)', (jid, encoded, t))
            c.execute('INSERT INTO control_job_results VALUES(?,?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET '
                      'version=excluded.version,publication_key=excluded.publication_key,observation_json=excluded.observation_json,'
                      'last_verified_json=excluded.last_verified_json,observed_at=excluded.observed_at,next_check_at=excluded.next_check_at',
                      (jid, version + 1, key, encoded, last, t, t + interval))
        return read_job_result(self.db, self.cfg, jid)

    def refresh_due(self):
        rows = self.db.rows("SELECT j.id FROM jobs j LEFT JOIN control_job_results r ON r.job_id=j.id "
                            "WHERE j.status='control_published' AND (r.job_id IS NULL OR r.next_check_at<=?) ORDER BY j.created_at,j.id",
                            (self.clock(),))
        count = 0
        for row in rows:
            # No new scans/retention for unconfigured historical jobs.
            if not self.db.intent(row['id'], 'send_prompt')['detail'].get('job_result_binding'):
                continue
            count += 1
            try:
                self.refresh(row['id'])
            except Exception:
                LOG.error('One finite CONTROL result could not be observed; execution unchanged')
        return count
