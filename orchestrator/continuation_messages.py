"""Same-job conversational continuations over the existing Herdr owner.

Not a native approval/keyboard/server-request API. A native blocked dialog is
never answered here. A message does not create a job, alter criteria, release a
reservation or grant permissions. Durable intents precede the one prompt; an
uncertain send is read back, never replayed. Delivery is not consumption.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3

SCHEMA = 'aiorchestrator-continuation/1'
SHA = re.compile(r'[a-f0-9]{64}')
IDENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{15,127}')
STATES = {'DELIVERED', 'UNCERTAIN', 'BLOCKED'}
FIELDS = {'schema', 'dispatch_id', 'message_id', 'observation_sha256',
          'message_sha256', 'message_state', 'consumption', 'acceptance'}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def valid_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def message_ok(value):
    from .clarification_manager import text_ok
    return text_ok(value)


def diagnostic(value):
    if (not isinstance(value, dict) or value.get('schema') != SCHEMA
            or type(value.get('supported')) is not bool or type(value.get('can_send')) is not bool
            or value.get('native_response_supported') is not False):
        return None
    out = {k: value[k] for k in ('schema', 'supported', 'can_send', 'native_response_supported')}
    if value['can_send']:
        if not value['supported'] or not valid_sha(value.get('observation_sha256')):
            return None
        out['observation_sha256'] = value['observation_sha256']
    out['reason'] = '' if value['can_send'] else 'Continuación no disponible en el estado observado'
    return out


def journal_init(journal):
    with journal.connection() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS continuation_messages (
            id TEXT PRIMARY KEY, dispatch_id TEXT NOT NULL, observation_sha256 TEXT NOT NULL,
            binding_hash TEXT NOT NULL, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
            result_json TEXT NOT NULL, UNIQUE(dispatch_id, observation_sha256))''')


def journal_get(journal, key):
    with journal.connection() as c:
        row = c.execute('SELECT * FROM continuation_messages WHERE id=?', (key,)).fetchone()
        return dict(row) if row else None


def drained(connection, dispatch_id=None):
    """Read-only guard usable on old journals without this optional table."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='continuation_messages'").fetchone():
        return True
    query = 'SELECT dispatch_id,state,result_json FROM continuation_messages'
    args = ()
    if dispatch_id is not None:
        query += ' WHERE dispatch_id=?'
        args = (dispatch_id,)
    try:
        for row in connection.execute(query, args):
            value = json.loads(row['result_json'])
            if (not validate_ack(value, row['dispatch_id']) or row['state'] != value['message_state']
                    or row['state'] not in ('DELIVERED', 'BLOCKED')):
                return False
    except (ValueError, TypeError, KeyError):
        return False
    return True


def ack(payload, state):
    return {'schema': SCHEMA, 'dispatch_id': payload['dispatch_id'], 'message_id': payload['message_id'],
            'observation_sha256': payload['expected_observation_sha256'],
            'message_sha256': hashlib.sha256(payload['message_text'].encode()).hexdigest(),
            'message_state': state, 'consumption': 'NOT_VERIFIED', 'acceptance': 'NOT_INFERRED'}


def validate_ack(value, dispatch_id):
    return (isinstance(value, dict) and set(value) == FIELDS and value['schema'] == SCHEMA
            and value['dispatch_id'] == dispatch_id and isinstance(value['message_id'], str)
            and IDENT.fullmatch(value['message_id']) is not None
            and valid_sha(value['observation_sha256']) and valid_sha(value['message_sha256'])
            and isinstance(value['message_state'], str) and value['message_state'] in STATES and value['consumption'] == 'NOT_VERIFIED'
            and value['acceptance'] == 'NOT_INFERRED')


def bridge_guard(adapter, binding, retained):
    from .remote_bridge import require, correction_authorized
    from .receipt_redaction import export_text
    require(correction_authorized(binding), 'Continuación no habilitada para este propietario', 'BLOCKED')
    # Reuses original job/context and identity checks, never adopts another job.
    job, project, _, _ = adapter.clarification_guard(binding, retained)
    info = adapter._identity(binding)
    require(info.get('agent_status') in ('idle', 'done'),
            'El hilo no admite texto: ocupado, desconocido o con diálogo nativo pendiente', 'BLOCKED')
    content = export_text(adapter.herdr.agent_read_visible(binding.herdr_name), (job['nonce'],))
    after = adapter._identity(binding)
    require(after.get('agent_status') in ('idle', 'done'), 'El propietario cambió durante la lectura', 'BLOCKED')
    require(isinstance(content, str) and bool(content.strip()), 'Falta una observación actual del mismo hilo', 'BLOCKED')
    evidence = {'dispatch_id': retained['command_id'], 'job_id': job['id'], 'thread_id': binding.thread_id,
                'task_id': job['task_id'], 'task_revision': job['task_revision'],
                'criteria_sha256': hashlib.sha256(job['criteria_json'].encode()).hexdigest(),
                'target_sha256': hashlib.sha256(job['target_json'].encode()).hexdigest(),
                'binding_hash': adapter.binding_hash(binding),
                'capture_sha256': hashlib.sha256(content.encode()).hexdigest()}
    return job, project, digest(evidence)


def bridge_projection(service, binding, retained):
    from .remote_bridge import correction_authorized
    supported = bool(getattr(service.adapter, 'continuation_supported', False) and correction_authorized(binding))
    out = {'schema': SCHEMA, 'supported': supported, 'can_send': False,
           'native_response_supported': False, 'reason': 'Este adaptador no expone respuestas nativas estructuradas'}
    if supported:
        try:
            _, _, observed = bridge_guard(service.adapter, binding, retained)
            out.update(can_send=True, observation_sha256=observed, reason='')
        except Exception:
            out['reason'] = 'No hay una frontera conversacional verificable; consulta sin reenviar'
    # Bounded side history. Central cannot submit another message while one is
    # uncertain, so an unresolved message cannot be pushed out of this window.
    with service.journal.connection() as c:
        rows = c.execute('SELECT result_json FROM continuation_messages WHERE dispatch_id=? ORDER BY rowid DESC LIMIT 50',
                         (retained['command_id'],)).fetchall()
    history = [json.loads(row[0]) for row in reversed(rows)]
    if not all(validate_ack(a, retained['command_id']) for a in history):
        raise ValueError('Auditoría de mensajes incompatible')
    if any(a['message_state'] == 'UNCERTAIN' for a in history):
        out.update(can_send=False, reason='Existe un mensaje incierto; consulta su retorno sin reenviar')
    elif any(a['observation_sha256'] == out.get('observation_sha256') for a in history):
        out.update(can_send=False, reason='Esta observación ya tiene un mensaje; consulta el estado actual')
    return out, history


def bridge_request(service, request, binding, binding_hash, base):
    from .remote_bridge import require
    p = request['payload']
    require(getattr(service.adapter, 'continuation_supported', False), 'Continuación no soportada', 'BLOCKED')
    require(set(p) == {'dispatch_id', 'message_id', 'expected_observation_sha256', 'message_text'}
            and isinstance(p.get('dispatch_id'), str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', p['dispatch_id'])
            and isinstance(p.get('message_id'), str) and IDENT.fullmatch(p['message_id'])
            and request['command_id'] == request['idempotency_key'] == p['message_id']
            and valid_sha(p.get('expected_observation_sha256')) and message_ok(p.get('message_text')),
            'Mensaje incompatible; no se admiten teclas, permisos ni respuestas RPC')
    retained = service.journal.lookup(p['dispatch_id'])
    require(retained is not None, 'No existe ese despacho', 'NOT_FOUND')
    original = json.loads(retained['request_json'])
    require(all(original[k] == request[k] for k in ('machine_id', 'authority_id', 'project_id', 'agent_id', 'thread_id'))
            and retained['binding_hash'] == binding_hash, 'Mensaje para otro destino o vínculo', 'CONFLICT')
    fp = digest(request)
    old = journal_get(service.journal, p['message_id'])
    if old:
        require(old['fingerprint'] == fp and old['binding_hash'] == binding_hash,
                'La clave ya pertenece a otro mensaje', 'CONFLICT')
        value = json.loads(old['result_json'])
        require(validate_ack(value, p['dispatch_id']), 'Acuse retenido ilegible; no se repite', 'CONFLICT')
        return {**base, 'status': 'OK', 'result': value}
    # Same-owner syntactically valid requests get a durable correlated refusal
    # when a live preflight changed. A generic wire error cannot prove no effect
    # to central, and would leave a never-sent message uncertain forever.
    observed = p['expected_observation_sha256']
    permitted = True
    try:
        job, _, current = bridge_guard(service.adapter, binding, retained)
        require(current == observed, 'El hilo cambió; no se entrega un mensaje obsoleto', 'CONFLICT')
        require(not job['nonce'] or job['nonce'] not in p['message_text'], 'No se transmite correlación privada')
    except Exception:
        permitted = False
    result = ack(p, 'UNCERTAIN' if permitted else 'BLOCKED')
    with service.journal.connection() as c:
        c.execute('BEGIN IMMEDIATE')
        old = c.execute('SELECT * FROM continuation_messages WHERE id=? OR (dispatch_id=? AND observation_sha256=?)',
                        (p['message_id'], p['dispatch_id'], observed)).fetchone()
        if old:
            require(old['id'] == p['message_id'] and old['fingerprint'] == fp and old['binding_hash'] == binding_hash,
                    'Esta observación ya tiene un mensaje; concilia el anterior', 'CONFLICT')
            c.commit()
            return {**base, 'status': 'OK', 'result': json.loads(old['result_json'])}
        require(not c.execute("SELECT 1 FROM continuation_messages WHERE dispatch_id=? AND state='UNCERTAIN'",
                              (p['dispatch_id'],)).fetchone(), 'Hay un mensaje incierto; concilia sin repetir', 'BLOCKED')
        c.execute('INSERT INTO continuation_messages VALUES(?,?,?,?,?,?,?)',
                  (p['message_id'], p['dispatch_id'], observed, binding_hash, fp, result['message_state'], canonical(result).decode()))
        c.commit()
    if not permitted:
        return {**base, 'status': 'OK', 'result': result}
    try:
        job, _, current = bridge_guard(service.adapter, binding, service.journal.lookup(p['dispatch_id']))
        require(current == observed, 'La observación cambió antes del envío', 'CONFLICT')
    except Exception:
        result = ack(p, 'BLOCKED')  # Proven no call to the transport.
    else:
        text = (f"Continuación del mismo encargo {job['id']}. Mensaje {p['message_id']}.\n"
                "No es un nuevo encargo ni pulsa o responde controles nativos de seguridad o de herramientas. "
                "Conserva sus criterios, identidad y controles aplicables; no repitas efectos ya realizados.\n\n"
                + p['message_text'])
        try:
            service.adapter.herdr.agent_prompt(binding.herdr_name, text)
        except Exception:
            pass  # Crash/lost response remains uncertain and cannot replay.
        else:
            result = ack(p, 'DELIVERED')
    with service.journal.connection() as c:
        c.execute('UPDATE continuation_messages SET state=?, result_json=? WHERE id=?',
                  (result['message_state'], canonical(result).decode(), p['message_id']))
    return {**base, 'status': 'OK', 'result': result}


def retained(manager, dispatch_id, c=None):
    from .remote_machines import RemoteMachineError
    if c is None:
        with manager.store.connect() as c:
            return retained(manager, dispatch_id, c)
    values = []
    for row in c.execute('SELECT id,digest,data FROM remote_continuation_messages WHERE dispatch_id=? ORDER BY rowid', (dispatch_id,)):
        try:
            value = json.loads(row['data'])
            public = {key: value[key] for key in FIELDS}
            if (not validate_ack(public, dispatch_id) or value['message_id'] != row['id']
                    or set(value) != FIELDS | {'machine_id', 'created_at', 'by'}
                    or digest({k: value[k] for k in ('machine_id', 'dispatch_id', 'observation_sha256', 'message_sha256')}) != row['digest']):
                raise ValueError()
        except (KeyError, ValueError, TypeError):
            raise RemoteMachineError('conflict', 'Auditoría de mensaje ilegible; se conserva sin repetir') from None
        values.append(value)
    return values


def observe(manager, dispatch_id, value, c):
    history = value.get('continuation_messages')
    if not isinstance(history, list) or len(history) > 50 or not all(validate_ack(a, dispatch_id) for a in history):
        return
    try:
        previous = {a['message_id']: a for a in retained(manager, dispatch_id, c)}
    except ValueError:
        return
    for a in history:
        old = previous.get(a['message_id'])
        if old is None or any(a[k] != old[k] for k in ('observation_sha256', 'message_sha256')):
            continue
        if old['message_state'] == 'UNCERTAIN' and a['message_state'] in ('DELIVERED', 'BLOCKED'):
            old.update(a)
            c.execute('UPDATE remote_continuation_messages SET data=? WHERE id=?', (canonical(old).decode(), a['message_id']))


def central_guard(manager, machine, job, expected):
    from .remote_machines import RemoteMachineError
    def need(value, message):
        if not value:
            raise RemoteMachineError('conflict', message)
    identity = job['identity']
    need(machine['status'] == 'ready' and not (manager.db is not None and manager.db.paused()), 'Máquina o cola no disponible')
    need(job.get('backend') == 'herdr' and job.get('status') not in ('succeeded', 'failed', 'cancelled'),
         'Este trabajo no admite continuación conversacional')
    binding = manager._binding(machine, identity['project_id'], identity['agent_id'], identity['thread_id'])
    need(binding.get('continuation_supported') is True and binding.get('continuation_schema') == SCHEMA,
         'Este puente no anuncia continuación conversacional')
    need(identity['project_id'] in machine['projects'] and identity['agent_id'] in machine['agents'].get(identity['project_id'], []),
         'El destino ya no está autorizado')
    q = diagnostic((job.get('result') or {}).get('continuation')) or {}
    need(q.get('schema') == SCHEMA and q.get('supported') is True and q.get('can_send') is True
         and q.get('observation_sha256') == expected, 'Falta la observación vigente del mismo hilo')
    if job.get('primary_job_id'):
        primary = manager.db.job(job['primary_job_id']) if manager.db is not None else None
        need(primary is not None and primary['status'] not in ('succeeded', 'failed', 'cancelled')
             and not primary['cancel_requested'], 'El trabajo principal ya no está activo')
        target = json.loads(primary['target_json'])
        need(target.get('machine_id') == machine['id'] and target.get('thread_id') == identity['thread_id']
             and primary['task_id'] == identity['task_id'] and primary['project_id'] == identity['project_id']
             and primary['agent_id'] == identity['agent_id'], 'La identidad principal cambió')
        if 'source_channel' in target:
            need(callable(manager.git_channel_guard), 'Falta propietario del canal Git')
            allowed, reason = manager.git_channel_guard(target['source_channel'])
            need(allowed, reason)
        if 'local_deployment' in target:
            from .local_deployments import ready
            allowed, reason = ready(manager.cfg, manager.db, primary, target)
            need(allowed, reason)


def request(manager, machine_id, job_id, revision, expected, key, message_text, by):
    from .remote_machines import RemoteMachineError
    if (not isinstance(key, str) or not IDENT.fullmatch(key) or not valid_sha(expected)
            or type(revision) is not int or revision < 1 or not message_ok(message_text)):
        raise RemoteMachineError('invalid', 'Identidad, observación, revisión o texto no válidos')
    semantic = {'machine_id': machine_id, 'dispatch_id': job_id, 'observation_sha256': expected,
                'message_sha256': hashlib.sha256(message_text.encode()).hexdigest()}
    fp = digest(semantic)
    with manager.store.lock, manager.store.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        old = c.execute('SELECT digest,data FROM remote_continuation_messages WHERE id=?', (key,)).fetchone()
        if old:
            if old['digest'] != fp:
                raise RemoteMachineError('conflict', 'La clave pertenece a otro mensaje')
            return next(a for a in retained(manager, job_id, c) if a['message_id'] == key)
        job = manager.store.job(job_id, c)
        if job['machine_id'] != machine_id or job['revision'] != revision:
            raise RemoteMachineError('stale', 'El retorno cambió o pertenece a otra máquina')
        prior = retained(manager, job_id, c)
        if any(a['message_state'] == 'UNCERTAIN' or a['observation_sha256'] == expected for a in prior):
            raise RemoteMachineError('conflict', 'Concilia el mensaje anterior; no se cambia de clave')
        machine = manager.store.machine(machine_id, c)
        central_guard(manager, machine, job, expected)
        primary = manager.db.job(job['primary_job_id']) if manager.db is not None and job.get('primary_job_id') else None
        if primary is not None and primary['nonce'] and primary['nonce'] in message_text:
            raise RemoteMachineError('invalid', 'No se transmite correlación privada')
        record = {**semantic, 'schema': SCHEMA, 'message_id': key, 'message_state': 'UNCERTAIN',
                  'consumption': 'NOT_VERIFIED', 'acceptance': 'NOT_INFERRED', 'created_at': manager.clock(), 'by': str(by)[:200]}
        c.execute('INSERT INTO remote_continuation_messages VALUES(?,?,?,?,?)',
                  (key, job_id, expected, fp, canonical(record).decode()))
    try:
        with manager.store.lock, manager.store.connect() as c:
            current = manager.store.job(job_id, c)
            machine = manager.store.machine(machine_id, c)
            if current['identity'] != job['identity']:
                raise RemoteMachineError('conflict', 'La identidad cambió antes del transporte')
            central_guard(manager, machine, current, expected)
    except Exception:
        record['message_state'] = 'BLOCKED'
    else:
        identity = job['identity']
        try:
            out = manager._call(machine, identity['project_id'], 'continue_conversation', agent=identity['agent_id'],
                                thread=identity['thread_id'], command=key,
                                payload={'dispatch_id': job_id, 'message_id': key,
                                         'expected_observation_sha256': expected, 'message_text': message_text})
            a = out['result']
            if (out.get('status') != 'OK' or not validate_ack(a, job_id)
                    or any(a[k] != record[k] for k in ('message_id', 'observation_sha256', 'message_sha256'))):
                raise RemoteMachineError('protocol', 'Acuse incompatible; no se repite')
            record['message_state'] = a['message_state']
        except Exception:
            pass
    with manager.store.lock, manager.store.connect() as c:
        current = next(a for a in retained(manager, job_id, c) if a['message_id'] == key)
        if current['message_state'] != 'UNCERTAIN':
            return current  # Passive authenticated reconciliation wins a late ACK.
        c.execute('UPDATE remote_continuation_messages SET data=? WHERE id=?', (canonical(record).decode(), key))
    return record
