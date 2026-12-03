"""Explicit drained-owner handover; old receipts remain immutable/readable.

This module does not verify a live host, change config, authorize dispatch, or
migrate a running turn. The authorized local operator supplies its observed
identity evidence after stopping *new admission for this owner*. Hold the same
service/configuration handover boundary through record + config replacement.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import PurePosixPath
import re
import sqlite3

from .agent_inbox import ID, codex_endpoint
from .control import canonical

SHA = re.compile(r'[0-9a-f]{64}')
KEYS = ('project_id', 'agent_id', 'thread_id')
BINDING_FIELDS = frozenset((*KEYS, 'project_path', 'binding_hash'))


class HandoverError(ValueError):
    """Safe error; no raw receipt, endpoint or operator data in diagnostics."""


def require(condition, message='Relevo no conciliado; conserva el vínculo vigente'):
    if not condition:
        raise HandoverError(message)


def _binding(value):
    require(isinstance(value, dict) and set(value) == BINDING_FIELDS)
    require(all(isinstance(value[k], str) and ID.fullmatch(value[k]) for k in KEYS))
    require(isinstance(value['binding_hash'], str) and SHA.fullmatch(value['binding_hash']))
    path = value['project_path']
    require(isinstance(path, str) and path.startswith('/') and path != '/' and
            '\\' not in path and all(ord(c) >= 32 for c in path) and
            str(PurePosixPath(path)) == path and '..' not in PurePosixPath(path).parts)
    return tuple(value[k] for k in KEYS)


def _evidence(value, binding):
    require(isinstance(value, dict) and set(value) == {'observed_at', 'owner', 'native_identity'})
    require(isinstance(value['owner'], str) and 0 < len(value['owner'].strip()) <= 500)
    try:
        observed = datetime.fromisoformat(value['observed_at'])
        require(observed.tzinfo is not None and observed.utcoffset() is not None)
    except (TypeError, ValueError):
        raise HandoverError('Falta fecha observada con zona horaria') from None
    native = value['native_identity']
    require(isinstance(native, dict) and set(native) == {'thread_id', 'cwd', 'endpoint', 'agent_status'})
    require(native['thread_id'] == binding['thread_id'] and native['cwd'] == binding['project_path']
            and native['agent_status'] in ('idle', 'done'), 'Propietario nativo aún no disponible o distinto')
    try:
        codex_endpoint(native['endpoint'])
    except ValueError:
        raise HandoverError('Endpoint nativo no admitido') from None
    return canonical(value).decode()


def _owner(connection, journal):
    rows = dict(connection.execute("SELECT key,value FROM owner WHERE key IN ('identity','journal_id')").fetchall())
    require(rows.get('journal_id') == journal.journal_id and isinstance(rows.get('identity'), str),
            'Identidad del journal ausente o cambiada')
    owner = json.loads(rows['identity'])
    require(isinstance(owner, dict) and set(owner) == {'machine_id', 'authority_id'})
    return rows['identity'], owner


def _chain(connection, start, end, key, owner, path=None):
    if start == end:
        return True
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_binding_handovers'").fetchone():
        return False
    visited = set()
    while start != end:
        if start in visited or len(visited) >= 64:
            return False
        visited.add(start)
        row = connection.execute('SELECT * FROM native_binding_handovers WHERE old_hash=?', (start,)).fetchone()
        if row is None or tuple(row[k] for k in KEYS) != key or row['owner_json'] != owner:
            return False
        recorded = dict(row); recorded_hash = recorded.pop('record_sha256')
        if hashlib.sha256(canonical(recorded)).hexdigest() != recorded_hash:
            return False
        if path is not None and row['project_path'] != path:
            return False
        path = row['project_path']
        start = row['new_hash']
    return True


def _terminal(row):
    value = json.loads(row['result_json'])
    return (row['state'] == 'RECONCILED' and value.get('technical_status') in ('succeeded', 'failed')
            and not value.get('has_more', False))


def _correction_resolved(correction, command):
    if correction['state'] == 'BLOCKED':
        return True  # proved no-send refusal, history retained
    if correction['state'] != 'DELIVERED' or not _terminal(command):
        return False
    result = json.loads(command['result_json'])
    request = result.get('result_correction_request', {})
    if (result.get('phase') != 'validated_local_result'
        or request.get('correction_id') != correction['correction_id']
        or request.get('source_sha256') != correction['source_sha256']
        or request.get('correction_state') != 'DELIVERED'
        or hashlib.sha256(correction['original_bytes']).hexdigest() != correction['source_sha256']):
        return False
    return any(isinstance(e, dict) and e.get('kind') == 'result' and isinstance(e.get('content'), str)
               and hashlib.sha256(e['content'].encode()).hexdigest() == e.get('sha256')
               for e in result.get('evidence', []))


def record_handover(journal, old_binding, new_binding, evidence):
    """Record explicit same-owner migration after native and queue preflight.

Arguments are snapshots, not Binding objects: both must contain binding_hash,
project_id, agent_id, thread_id, project_path. No old command, result, acceptance,
STOP, permission or current config is rewritten. Repeating an identical record
is idempotent; a conflicting record never overwrites previous history.
"""
    key = _binding(old_binding)
    require(_binding(new_binding) == key and new_binding['project_path'] == old_binding['project_path'],
            'El relevo no puede cambiar proyecto, agente, hilo o directorio')
    old, new = old_binding['binding_hash'], new_binding['binding_hash']
    require(old != new, 'El relevo requiere dos vínculos distintos')
    evidence_json = _evidence(evidence, new_binding)
    with journal.connection() as c:
        c.execute('BEGIN IMMEDIATE')
        owner_json, owner = _owner(c, journal)
        c.execute('''CREATE TABLE IF NOT EXISTS native_binding_handovers (
            old_hash TEXT PRIMARY KEY, new_hash TEXT NOT NULL, project_id TEXT NOT NULL,
            agent_id TEXT NOT NULL, thread_id TEXT NOT NULL, project_path TEXT NOT NULL,
            owner_json TEXT NOT NULL, evidence_json TEXT NOT NULL, record_sha256 TEXT NOT NULL)''')
        record = {'old_hash': old, 'new_hash': new, **dict(zip(KEYS, key)),
                  'project_path': new_binding['project_path'], 'owner_json': owner_json,
                  'evidence_json': evidence_json}
        record['record_sha256'] = hashlib.sha256(canonical(record)).hexdigest()
        existing = c.execute('SELECT * FROM native_binding_handovers WHERE old_hash=?', (old,)).fetchone()
        if existing is not None:
            require(dict(existing) == record, 'Relevo repetido con contenido distinto')
            c.commit(); return record
        require(not _chain(c, new, old, key, owner_json, new_binding['project_path']), 'El relevo produciría un ciclo')
        commands = [dict(r) for r in c.execute('SELECT * FROM commands WHERE project_id=?', (key[0],))]
        for command in commands:
            request = json.loads(command['request_json'])
            require(all(request.get(k) == v for k, v in zip(KEYS, key))
                    and all(request.get(k) == owner[k] for k in ('machine_id', 'authority_id')),
                    'El historial contiene otro propietario; no se fusiona')
            require(_terminal(command), 'Hay despachos activos, inciertos o retornos sin drenar')
            require(_chain(c, command['binding_hash'], old, key, owner_json, new_binding['project_path']),
                    'Hay un vínculo histórico no conciliado')
            corrections = c.execute('SELECT * FROM result_corrections WHERE dispatch_id=?', (command['command_id'],))
            require(all(_correction_resolved(dict(r), command) for r in corrections),
                    'Hay correcciones pendientes o sin retorno correlacionado')
            from .terminal_clarification import answer_drained
            answers = c.execute('SELECT * FROM clarification_answers WHERE dispatch_id=?', (command['command_id'],))
            require(all(answer_drained(c, command, dict(r)) for r in answers),
                    'Hay respuestas con efectos inciertos')
            from .continuation_messages import drained as continuations_drained
            require(continuations_drained(c, command['command_id']), 'Hay continuaciones con efectos inciertos')
        c.execute('INSERT INTO native_binding_handovers VALUES (?,?,?,?,?,?,?,?,?)', tuple(record.values()))
        c.commit()
        return record


def historical_read_allowed(journal, retained, current_hash):
    """Read-only compatibility for cached terminal status/results, never replay."""
    try:
        if (not isinstance(retained, dict) or not isinstance(current_hash, str)
                or not SHA.fullmatch(current_hash) or retained.get('binding_hash') == current_hash):
            return False
        with journal.connection() as c:
            owner_json, owner = _owner(c, journal)
            row = c.execute('SELECT * FROM commands WHERE command_id=?', (retained.get('command_id'),)).fetchone()
            if row is None:
                return False
            actual = dict(row)
            if any(actual.get(k) != retained.get(k) for k in ('command_id', 'binding_hash', 'request_json', 'state', 'result_json')):
                return False
            if not _terminal(actual):
                return False
            request = json.loads(actual['request_json'])
            if any(request.get(k) != owner[k] for k in ('machine_id', 'authority_id')):
                return False
            key = tuple(request[k] for k in KEYS)
            return _chain(c, actual['binding_hash'], current_hash, key, owner_json)
    except (ValueError, KeyError, TypeError, sqlite3.Error):
        return False
