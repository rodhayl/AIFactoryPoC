"""VM-local, allowlisted remote bridge. No shell, socket proxy, agent start or scheduler.

Only the authenticated central authority can request locally configured operations.
The journal commits effect intent before delivery, and retains uncertainty forever
until evidence reconciles it. Never replay a prompt after a lost response.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
import uuid

from .control import canonical, _pairs, _invalid_constant
from .agent_inbox import scrub, bounded_transport_diagnostic
from .native_executor import OPEN_PROJECT_SESSION, NativeExecutionError, native_error_detail
from .receipt_redaction import export_text
from . import clarification_io as clarify

from .acp_backends import PROVIDERS, public_profile
from .execution_backends import ACP, BACKENDS, STRUCTURED, executor_target, initialize_executors

SCHEMA = 'aiorchestrator-remote/1'
ENDPOINT = '/v1/bridge'
MAX_BYTES = 1_000_000
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')
OPERATIONS = frozenset(('capabilities', 'discover_agents', 'dispatch', 'status', 'results', 'request_result_correction', 'answer_clarification', 'continue_conversation'))
CORRECTION_SCHEMA = 'aiorchestrator-result-correction/1'
HEADERS = ('X-AIO-Timestamp', 'X-AIO-Nonce', 'X-AIO-Signature')


class RemoteBridgeError(ValueError):
    def __init__(self, message, status='DENIED'):
        self.status = status
        super().__init__(message)


def require(value, message='Identidad, configuración u operación no autorizada', status='DENIED'):
    if not value:
        raise RemoteBridgeError(message, status)


def ident(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def sign_request(secret: bytes, timestamp: str, nonce: str, body: bytes) -> str:
    return hmac.new(secret, b'request\n' + str(timestamp).encode() + b'\n' + nonce.encode()
                    + b'\nPOST\n' + ENDPOINT.encode() + b'\n' + body, hashlib.sha256).hexdigest()


def sign_response(secret: bytes, timestamp: str, nonce: str, body: bytes) -> str:
    return hmac.new(secret, b'response\n' + str(timestamp).encode() + b'\n' + nonce.encode()
                    + b'\n' + body, hashlib.sha256).hexdigest()


def decode(body):
    require(isinstance(body, bytes) and 0 < len(body) <= MAX_BYTES, 'Mensaje fuera del límite')
    try:
        value = json.loads(body, object_pairs_hook=_pairs, parse_constant=_invalid_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise RemoteBridgeError('JSON no válido') from None
    require(isinstance(value, dict), 'Se requiere un objeto')
    return value


@dataclass(frozen=True)
class Binding:
    project_id: str
    agent_id: str
    thread_id: str
    backend: str
    operations: tuple[str, ...] = ('status', 'results')
    dispatch_enabled: bool = False
    handoff_confirmed: bool = False
    herdr_name: str = ''
    pane_id: str = ''
    terminal_id: str = ''
    workspace_id: str = ''
    source_id: str = ''
    native_endpoint: str = ''
    agy_launcher: str = ''
    acp_launcher: str = ''

    @property
    def key(self):
        return (self.project_id, self.agent_id, self.thread_id)

    def public(self, *, result_correction_supported=False, clarification_supported=False, continuation_supported=False):
        result = {k: getattr(self, k) for k in ('project_id', 'agent_id', 'thread_id', 'backend',
                                             'operations', 'dispatch_enabled')}
        if self.backend == 'codex':
            result['session_policy'] = OPEN_PROJECT_SESSION
        if self.backend in ACP:
            result['profile'] = public_profile(Path(self.agy_launcher or self.acp_launcher).name)
        # A restricted use of existing dispatch authority, not a binding edit:
        # changing stored operations would invalidate retained dispatch hashes.
        if result_correction_supported and correction_authorized(self):
            result['result_correction_supported'] = True
            result['result_correction_schema'] = CORRECTION_SCHEMA
        if clarification_supported and correction_authorized(self):
            result['clarification_supported'] = True
            result['clarification_schema'] = clarify.SCHEMA
        if continuation_supported and correction_authorized(self):
            from .continuation_messages import SCHEMA as continuation_schema
            result['continuation_supported'] = True
            result['continuation_schema'] = continuation_schema
        return result


def binding_dict(binding):
    """New optional backend must not change legacy fingerprints or journals."""
    result = asdict(binding)
    if not result.get('native_endpoint'):
        result.pop('native_endpoint', None)
    for field in ('agy_launcher', 'acp_launcher'):
        if not result.get(field):
            result.pop(field, None)
    return result


def correction_authorized(binding):
    return (binding.backend == 'herdr' and binding.dispatch_enabled and binding.handoff_confirmed
            and {'dispatch', 'results'} <= set(binding.operations))


@dataclass(frozen=True)
class BridgeConfig:
    machine_id: str
    authority_id: str
    local_config: Path
    state_dir: Path
    bindings: tuple[Binding, ...] = ()
    enabled: bool = False
    host: str = '127.0.0.1'
    port: int = 47614
    secret_env: str = 'AIO_REMOTE_BRIDGE_KEY'
    secret_file: str = ''


def load_config(path):
    return parse_config(decode(Path(path).read_bytes()))


def parse_config(value):
    """Validate an in-memory proposal without touching the active configuration."""
    raw = dict(value)
    require(not set(raw) - set(BridgeConfig.__dataclass_fields__), 'Campos de configuración desconocidos')
    for k in ('machine_id', 'authority_id'):
        require(ident(raw.get(k)), 'Falta identidad explícita de máquina/autoridad')
    require(raw.get('host', '127.0.0.1') == '127.0.0.1', 'El puente sólo escucha en loopback IPv4')
    require(type(raw.get('port', 47614)) is int and 1024 <= raw.get('port', 47614) <= 65535, 'Puerto inválido')
    require(type(raw.get('enabled', False)) is bool, 'enabled debe ser booleano')
    for k in ('local_config', 'state_dir'):
        require(isinstance(raw.get(k), str) and Path(raw[k]).is_absolute(), 'Rutas locales absolutas requeridas')
        raw[k] = Path(raw[k])
    require(isinstance(raw.get('secret_env', 'AIO_REMOTE_BRIDGE_KEY'), str)
            and re.fullmatch(r'[A-Z_][A-Z0-9_]*', raw.get('secret_env', 'AIO_REMOTE_BRIDGE_KEY')), 'Variable de clave inválida')
    require(isinstance(raw.get('secret_file', ''), str)
            and (not raw.get('secret_file') or Path(raw['secret_file']).is_absolute()), 'Archivo de clave inválido')
    require(isinstance(raw.get('bindings', []), list), 'Vínculos inválidos')
    bindings, keys, physical = [], set(), set()
    for row in raw.get('bindings', []):
        require(isinstance(row, dict) and not set(row) - set(Binding.__dataclass_fields__), 'Vínculo desconocido')
        for k in ('project_id', 'agent_id', 'thread_id'):
            require(ident(row.get(k)), 'Vínculo incompleto')
        require(row.get('backend') in BACKENDS, 'Adaptador no admitido')
        require(type(row.get('dispatch_enabled', False)) is bool and type(row.get('handoff_confirmed', False)) is bool)
        ops = row.get('operations', ['status', 'results'])
        require(isinstance(ops, list) and all(isinstance(x, str) for x in ops) and len(ops) == len(set(ops)) and all(x in OPERATIONS for x in ops), 'Operaciones no admitidas')
        require(not row.get('dispatch_enabled') or ('dispatch' in ops and row.get('handoff_confirmed')), 'Falta relevo local verificado')
        require(all(isinstance(row.get(k, ''), str) for k in ('agy_launcher', 'acp_launcher')),
                'Lanzador ACP inválido')
        for k in ('herdr_name', 'pane_id', 'terminal_id', 'workspace_id', 'source_id'):
            require(isinstance(row.get(k, ''), str) and (not row.get(k) or ident(row[k])))
        if row['backend'] == 'codex':
            from .agent_inbox import codex_endpoint
            codex_endpoint(row.get('native_endpoint'))
            require(not any(row.get(k) for k in ('herdr_name','pane_id','terminal_id','workspace_id','source_id')), 'El adaptador nativo no hereda otro transporte')
            pkey = ('native', row['thread_id'])
        elif row['backend'] in ACP:
            from .acp_executor import launcher_path
            require(not (row.get('agy_launcher') and row.get('acp_launcher')), 'Selecciona un solo lanzador ACP')
            launcher_path(row.get('agy_launcher') or row.get('acp_launcher'), backend=row['backend'])
            require(not any(row.get(k) for k in ('herdr_name','pane_id','terminal_id','workspace_id','source_id')),
                    'ACP requiere su propia identidad de sesión')
            pkey = ('acp', row['thread_id'])
        elif row['backend'] == 'herdr':
            require(all(ident(row.get(k)) for k in ('herdr_name', 'pane_id', 'terminal_id', 'workspace_id')), 'Identidad Herdr completa requerida')
            pkey = ('herdr', row['herdr_name'])
        else:
            require(ident(row.get('source_id')), 'CONTROL requiere fuente de retorno configurada')
            pkey = ('control', row['project_id'])
        require(row['backend'] == 'codex' or not row.get('native_endpoint'), 'Endpoint nativo ajeno al backend')
        require(row['backend'] == 'antigravity' or not row.get('agy_launcher'), 'Lanzador ajeno a Antigravity')
        require(row['backend'] in ACP or not row.get('acp_launcher'), 'Lanzador ACP ajeno al backend')
        binding = Binding(**{**row, 'operations': tuple(ops)})
        require(binding.key not in keys and pkey not in physical, 'Destino duplicado')
        keys.add(binding.key); physical.add(pkey); bindings.append(binding)
    return BridgeConfig(**{**raw, 'bindings': tuple(bindings)})


def merge_bindings(value, additions):
    """Append new identities only; a replay preserves the original entry verbatim."""
    require(isinstance(additions, list), 'La propuesta de vínculos debe ser una lista')
    current = parse_config(value)
    merged = dict(value)
    rows = list(value.get('bindings', []))
    existing = {b.key: b for b in current.bindings}
    for row in additions:
        proposed = parse_config({**value, 'bindings': [row]}).bindings[0]
        if proposed.key in existing:
            require(proposed == existing[proposed.key], 'El vínculo ya existe con otra identidad o permisos; se conserva')
            continue
        rows.append(row)
        merged['bindings'] = rows
        # Also reject a second alias for the same physical Herdr/CONTROL target.
        parse_config(merged)
        existing[proposed.key] = proposed
    merged['bindings'] = rows
    return merged


def read_secret(cfg):
    if cfg.secret_file:
        fd = os.open(cfg.secret_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and info.st_nlink == 1 and not info.st_mode & 0o077, 'La clave debe ser un archivo privado del propietario')
            secret = stream.read(4097)
    else:
        secret = os.environ.get(cfg.secret_env, '').encode()
    require(32 <= len(secret) <= 4096, 'Falta clave local de al menos 32 bytes; no se crea automáticamente')
    return secret


class Journal:
    """One canonical, durable journal per VM; never auto-clear uncertain effects."""
    def __init__(self, path, machine_id, authority_id):
        self.path = Path(path)
        require(not self.path.is_symlink(), 'El journal no puede ser un enlace')
        with self.connection() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS owner (key TEXT PRIMARY KEY,value TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS commands (
                command_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE,
                project_id TEXT NOT NULL, fingerprint TEXT NOT NULL, binding_hash TEXT NOT NULL,
                request_json TEXT NOT NULL, state TEXT NOT NULL, result_json TEXT NOT NULL DEFAULT '{}',
                receipt_hash TEXT NOT NULL DEFAULT '', sequence INTEGER NOT NULL DEFAULT 0);
              CREATE INDEX IF NOT EXISTS bridge_project ON commands(project_id,state);''')
            c.executescript('''CREATE TABLE IF NOT EXISTS result_corrections (
                correction_id TEXT PRIMARY KEY, dispatch_id TEXT NOT NULL,
                source_sha256 TEXT NOT NULL, binding_hash TEXT NOT NULL,
                fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                original_bytes BLOB NOT NULL, result_json TEXT NOT NULL DEFAULT '{}',
                UNIQUE(dispatch_id,source_sha256));''')
            c.execute('BEGIN IMMEDIATE')
            owner = canonical({'machine_id': machine_id, 'authority_id': authority_id}).decode()
            row = c.execute("SELECT value FROM owner WHERE key='identity'").fetchone()
            require(row is None or row[0] == owner, 'El journal pertenece a otra máquina/autoridad; no se reinicia')
            c.execute("INSERT OR IGNORE INTO owner VALUES ('identity',?)", (owner,))
            c.execute("INSERT OR IGNORE INTO owner VALUES ('journal_id',?)", (uuid.uuid4().hex,))
            self.journal_id = c.execute("SELECT value FROM owner WHERE key='journal_id'").fetchone()[0]
            c.commit()
        clarify.journal_init(self)
        from .continuation_messages import journal_init
        journal_init(self)

    @contextmanager
    def connection(self):
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA journal_mode=WAL'); c.execute('PRAGMA synchronous=FULL')
        try:
            yield c
        finally:
            c.close()

    def lookup(self, command_id):
        with self.connection() as c:
            row = c.execute('SELECT * FROM commands WHERE command_id=?', (command_id,)).fetchone()
            return dict(row) if row else None

    def claim(self, request, binding_hash):
        fp = hashlib.sha256(canonical(request)).hexdigest()
        with self.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT * FROM commands WHERE command_id=? OR idempotency_key=?',
                            (request['command_id'], request['idempotency_key'])).fetchone()
            if row:
                require(row['fingerprint'] == fp and row['binding_hash'] == binding_hash,
                        'Identidad repetida con contenido o vínculo diferente', 'CONFLICT')
                c.commit(); return dict(row), False
            busy = c.execute("SELECT command_id FROM commands WHERE project_id=? AND state IN ('IN_FLIGHT','UNCERTAIN','DELIVERED','PUBLISHED')",
                             (request['project_id'],)).fetchone()
            require(busy is None, 'Hay un turno pendiente o incierto en este proyecto; concilia primero', 'BLOCKED')
            c.execute('INSERT INTO commands(command_id,idempotency_key,project_id,fingerprint,binding_hash,request_json,state) VALUES(?,?,?,?,?,?,?)',
                      (request['command_id'], request['idempotency_key'], request['project_id'], fp, binding_hash,
                       canonical(request).decode(), 'IN_FLIGHT'))
            c.commit()
        return self.lookup(request['command_id']), True

    def finish(self, command_id, state, result):
        require(state in ('DELIVERED', 'UNCERTAIN', 'BLOCKED', 'RECONCILED', 'PUBLISHED'))
        with self.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute("""UPDATE commands SET state=?,result_json=? WHERE command_id=?
                         AND state<>'WITHDRAWN' AND (state<>'RECONCILED' OR ?='RECONCILED')""",
                      (state, canonical(result).decode(), command_id, state))
            c.commit()

    def receipt(self, command_id, result):
        """Stable sequence for unchanged evidence, durable across retries/restarts."""
        digest = hashlib.sha256(canonical(result)).hexdigest()
        with self.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT sequence,receipt_hash FROM commands WHERE command_id=?', (command_id,)).fetchone()
            seq = row['sequence'] + (row['receipt_hash'] != digest)
            c.execute('UPDATE commands SET sequence=?,receipt_hash=? WHERE command_id=?', (seq, digest, command_id))
            c.commit()
        return {**result, 'receipt_id': command_id + ':' + str(seq), 'sequence': seq}

    def correction(self, correction_id):
        with self.connection() as c:
            row = c.execute('SELECT * FROM result_corrections WHERE correction_id=?', (correction_id,)).fetchone()
            return dict(row) if row else None

    def latest_correction(self, dispatch_id):
        with self.connection() as c:
            # A later proved pre-send refusal is not the source of an earlier
            # rearmed correction. The sole potentially delivered intent wins.
            row = c.execute("SELECT * FROM result_corrections WHERE dispatch_id=? ORDER BY CASE WHEN state='BLOCKED' THEN 1 ELSE 0 END, rowid DESC LIMIT 1",
                            (dispatch_id,)).fetchone()
            return dict(row) if row else None

    def claim_correction(self, request, binding_hash, raw):
        payload = request['payload']; cid = payload['correction_id']
        fingerprint = hashlib.sha256(canonical(request)).hexdigest()
        with self.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            old = c.execute('SELECT * FROM result_corrections WHERE correction_id=? OR (dispatch_id=? AND source_sha256=?)',
                            (cid, payload['dispatch_id'], payload['expected_result_sha256'])).fetchone()
            if old:
                require(old['correction_id'] == cid and old['fingerprint'] == fingerprint
                        and old['binding_hash'] == binding_hash, 'Corrección repetida con otra identidad o contenido', 'CONFLICT')
                if old['state'] != 'BLOCKED':
                    c.commit(); return dict(old), False
                # BLOCKED means a proved pre-send refusal, never a lost reply.
                require(not c.execute("SELECT 1 FROM result_corrections WHERE dispatch_id=? AND correction_id<>? AND state IN ('IN_FLIGHT','DELIVERED','UNCERTAIN')",
                                      (payload['dispatch_id'], cid)).fetchone(),
                        'Ya hay una corrección pendiente; concilia su resultado', 'BLOCKED')
                c.execute("UPDATE result_corrections SET state='IN_FLIGHT',result_json='{}' WHERE correction_id=?", (cid,))
            else:
                require(not c.execute("SELECT 1 FROM result_corrections WHERE dispatch_id=? AND state IN ('IN_FLIGHT','DELIVERED','UNCERTAIN')",
                                      (payload['dispatch_id'],)).fetchone(), 'Ya hay una corrección pendiente; concilia su resultado', 'BLOCKED')
                c.execute('INSERT INTO result_corrections(correction_id,dispatch_id,source_sha256,binding_hash,fingerprint,state,original_bytes) VALUES(?,?,?,?,?,?,?)',
                          (cid, payload['dispatch_id'], payload['expected_result_sha256'], binding_hash, fingerprint, 'IN_FLIGHT', raw))
            c.commit()
        return self.correction(cid), True

    def finish_correction(self, correction_id, state, result):
        require(state in ('DELIVERED', 'UNCERTAIN', 'BLOCKED'))
        with self.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute('UPDATE result_corrections SET state=?,result_json=? WHERE correction_id=?',
                      (state, canonical(result).decode(), correction_id))
            c.commit()


class LocalAdapter:
    """Only existing local Herdr and configured Git/CONTROL/inbox APIs."""
    result_correction_supported = True
    clarification_supported = True
    continuation_supported = True
    def __init__(self, cfg, db, herdr, inbox, *, deliver_fn=None):
        from .control_delivery import deliver
        self.cfg, self.db, self.herdr, self.inbox = cfg, db, herdr, inbox
        self.deliver = deliver_fn or deliver

    def validate(self, binding):
        p = self.cfg.projects.get(binding.project_id)
        require(p is not None, 'Proyecto no configurado localmente')
        if binding.backend in STRUCTURED | {'herdr'}:
            require(p.mode == 'herdr', 'Modo de proyecto incompatible')
            a = self.cfg.agents.get(binding.agent_id)
            require(a is not None and binding.project_id in a.projects, 'Agente no autorizado para el proyecto')
            require(binding.backend not in ACP or a.kind == PROVIDERS[binding.backend].kind,
                    'El tipo de agente configurado no corresponde al proveedor ACP')
        else:
            require(p.mode == 'control' and p.control_delivery is not None, 'Canal CONTROL no configurado')
            source = self.cfg.inbound_sources.get(binding.source_id)
            require(source is not None and source.project_id == binding.project_id and source.agent_id == binding.agent_id
                    and source.thread_id == binding.thread_id, 'Fuente no ligada al mismo agente/hilo/proyecto')
        return p

    def binding_hash(self, binding):
        p = self.validate(binding)
        extra = {'path': str(p.path), 'herdr_socket': self.cfg.herdr_socket}
        if binding.backend == 'control':
            extra.update(channel=p.control_delivery.target(), source=self.cfg.inbound_sources[binding.source_id].key(self.cfg))
        return hashlib.sha256(canonical({'binding': binding_dict(binding), **extra})).hexdigest()

    def _identity(self, b):
        if b.backend in STRUCTURED:
            executor, target = executor_target(self, b)
            return executor.identity(target, b.thread_id, self.validate(b).path)
        info = self.herdr.agent_get(b.herdr_name)
        require(isinstance(info, dict) and all(info.get(k) == getattr(b, k) for k in ('pane_id', 'terminal_id', 'workspace_id')),
                'Identidad Herdr ausente o cambiada', 'BLOCKED')
        native = self.herdr.conversation_of(b.pane_id, info)
        require(isinstance(native, dict) and native.get('id') == b.thread_id and not native.get('ambiguous'),
                'Hilo nativo no verificado', 'BLOCKED')
        return info

    def preflight_dispatch(self, b, *, open_project_session=False):
        p = self.validate(b)
        require(not self.db.one('SELECT 1 FROM reservations WHERE resource=?', ('project:' + b.project_id,)),
                'Otro trabajo local conserva la reserva del proyecto', 'BLOCKED')
        require(not self.db.one("SELECT 1 FROM jobs WHERE project_id=? AND status NOT IN ('succeeded','failed','cancelled','control_published','control_blocked')", (b.project_id,)),
                'Hay trabajo local pendiente; falta conciliar su relevo', 'BLOCKED')
        if b.backend in STRUCTURED | {'herdr'}:
            # Negotiated Codex checks the selected thread after the journal claim,
            # so a refusal can be reconciled as a proven no-send.
            if not open_project_session:
                info = self._identity(b)
                require(info.get('agent_status') in ('idle', 'done'), 'Agente no disponible; no se encola otro turno', 'BLOCKED')
        else:
            require(p.control_delivery.enabled, 'Publicación CONTROL desactivada', 'BLOCKED')
            source = self.cfg.inbound_sources[b.source_id]
            require(source.enabled and source.expected_source and p.control_state is not None,
                    'Falta retorno CONTROL habilitado con propietario y estado fijados', 'BLOCKED')
            require(not self.db.one("SELECT 1 FROM jobs WHERE project_id=? AND status='control_uncertain'", (b.project_id,)),
                    'CONTROL tiene publicación incierta pendiente', 'BLOCKED')

    def dispatch(self, b, request):
        data, cid = request['payload'], request['command_id']
        if b.backend in STRUCTURED | {'herdr'}:
            from .engine import build_prompt
            p = self.validate(b)
            if b.backend == 'herdr': ensure_result_directory(p)
            # Keep these jobs outside the local Engine's queued/ACTIVE states.
            # A later local dispatcher must never pick them up as unsent work.
            with self.db.tx() as c:
                jid, _ = self.db.create_job(dedup_key='remote:' + request['machine_id'] + ':' + cid,
                                           project_id=b.project_id, agent_id=b.agent_id, title=data['title'],
                                           instructions=data['instructions'], criteria=data['criteria'],
                                           created_by='remote:' + request['authority_id'],
                                           target={'mode': 'remote_bridge', 'thread_id': b.thread_id}, c=c)
                self.db.update_job(jid, c, status='remote_in_flight', sent_at=time.time())
                self.db.set_intent(jid, 'ensure_agent', 'done', {'existing_thread': b.thread_id}, c)
                self.db.set_intent(jid, 'send_prompt', 'in_flight', {'remote_command_id': cid}, c)
            if b.backend != 'codex':
                self._identity(b)  # revalidate immediately before the only write
            if b.backend in STRUCTURED:
                executor, target = executor_target(self, b)
                options = {}
                if data.get('session_policy') == OPEN_PROJECT_SESSION:
                    options['excluded_threads'] = self.native_bound_threads - {b.thread_id}
                state, result = executor.dispatch(target, b.thread_id, p.path, request, **options)
                with self.db.tx() as c:
                    self.db.update_job(jid,c,status='remote_delivered' if state=='DELIVERED' else 'remote_uncertain')
                    self.db.set_intent(jid,'send_prompt','done' if state=='DELIVERED' else 'uncertain',{'remote_command_id':cid},c)
                return state,{**result,'local_job_id':jid}
            context = clarify.prepare(p, self.db.job(jid), cid, self.binding_hash(b), b.thread_id, self.db.path)
            prompt = build_prompt(self.db.job(jid), p, clarification_context=context)
            prompt += ('\n\nConserva permisos y límites vigentes. Identidad remota: ' + cid +
                       '. No escribas secretos en los recibos; evidencia concreta por criterio.')
            try:
                self.herdr.agent_prompt(b.herdr_name, prompt)
            except Exception:
                self.db.update_job(jid, status='remote_uncertain')
                raise
            with self.db.tx() as c:
                self.db.update_job(jid, c, status='remote_delivered')
                self.db.set_intent(jid, 'send_prompt', 'done', {'remote_command_id': cid}, c)
            return 'DELIVERED', {'dispatch_id': cid, 'local_job_id': jid, 'phase': 'prompt_delivered',
                                  'technical_status': 'unknown', 'acceptance': 'NOT_INFERRED'}
        p = self.validate(b)
        with self.db.tx() as c:
            jid, _ = self.db.create_job(dedup_key='remote:' + request['machine_id'] + ':' + cid,
                                       project_id=b.project_id, agent_id=b.agent_id, title=data['title'],
                                       instructions=data['instructions'], criteria=data['criteria'],
                                       created_by='remote:' + request['authority_id'], target=p.control_delivery.target(), c=c)
            self.db.update_job(jid, c, status='remote_control_pending')
        self.deliver(self.db, p, jid)
        job = self.db.job(jid)
        state = {'control_published': 'PUBLISHED', 'control_blocked': 'BLOCKED'}.get(job['status'], 'UNCERTAIN')
        return state, {'dispatch_id': cid, 'local_job_id': jid, 'phase': job['status'],
                       'technical_status': 'blocked' if state == 'BLOCKED' else 'unknown', 'acceptance': 'NOT_INFERRED'}

    def discover(self, b):
        self.validate(b)
        result = {**b.public(result_correction_supported=self.result_correction_supported, clarification_supported=self.clarification_supported, continuation_supported=self.continuation_supported),
                  'observed': False, 'technical_status': 'unknown', 'phase': 'unknown'}
        if b.backend in STRUCTURED | {'herdr'}:
            try:
                if b.backend in ACP:
                    executor, target = executor_target(self, b)
                    info = executor.discover(target, b.thread_id, self.validate(b).path)
                else:
                    info = self._identity(b)
                result.update(observed=info.get('verified', True), phase=info.get('agent_status', 'unknown'))
                if b.backend == 'codex' and info.get('session_unloaded') is True:
                    result.update(phase='unknown', diagnostic='native_session_unloaded')
                if 'availability_reason' in info and b.backend in ACP:
                    result['diagnostic'] = info['availability_reason']
                result['technical_status'] = {'working': 'running', 'blocked': 'blocked'}.get(result['phase'], 'unknown')
            except (ValueError, OSError):
                pass
        else:
            result.update(observed=True, phase='control_channel')
        return result

    def clarification_job(self, binding, retained):
        original = json.loads(retained['request_json'])
        job = self.db.one('SELECT * FROM jobs WHERE dedup_key=?',
                          ('remote:' + original['machine_id'] + ':' + retained['command_id'],))
        require(job is not None and job['project_id'] == binding.project_id and job['agent_id'] == binding.agent_id,
                'Falta job del propietario original', 'CONFLICT')
        require(json.loads(job['target_json']) == {'mode':'remote_bridge','thread_id':binding.thread_id},
                'Destino del job cambió', 'CONFLICT')
        return job

    def clarification_context(self, binding, retained):
        require(binding.backend == 'herdr', 'Aclaración no disponible para CONTROL', 'BLOCKED')
        job = self.clarification_job(binding, retained)
        project = self.validate(binding)
        expected = clarify.expected_context(job, retained['command_id'], self.binding_hash(binding), binding.thread_id, self.db.path)
        return job, project, clarify.context_path(project,job['id']), expected

    def clarification_guard(self, binding, retained):
        require(retained['state'] in ('DELIVERED','UNCERTAIN'), 'Despacho no activo', 'BLOCKED')
        job,project,path,expected = self.clarification_context(binding,retained)
        require(not self.db.paused() and not job['cancel_requested'], 'Cola pausada o job cancelado', 'BLOCKED')
        require(job['status'] in ('sending','running','uncertain','remote_in_flight','remote_uncertain','remote_delivered'),
                'Job terminado o no activo', 'BLOCKED')
        require(not (project.result_dir/(job['id']+'.json')).exists(), 'El propietario ya publicó un recibo; concilia primero', 'BLOCKED')
        info=self._identity(binding)
        require(info.get('agent_status') in ('idle','done','working'), 'Diálogo nativo o identidad no preparada: intervención humana', 'BLOCKED')
        return job,project,path,expected

    def clarification_projection(self, binding, retained):
        try:
            _,_,path,expected=self.clarification_context(binding,retained)
            value=clarify.inspect(path,expected)
            if value.get('text') and export_text(value['text']) != value['text']:
                return {'schema':clarify.SCHEMA,'supported':True,'state':'BLOCKED'}
            return value
        except (ValueError,OSError,sqlite3.Error):
            return {'schema':clarify.SCHEMA,'supported':True,'state':'UNKNOWN'}

    def clarification_history(self, binding, retained, request):
        try:
            _,_,path,expected=self.clarification_context(binding,retained)
            return clarify.history(path,expected,cursor=request['payload'].get('clarification_cursor',''),
                                   limit=request['payload'].get('limit',50))
        except (ValueError,OSError,sqlite3.Error):
            # An unreadable side history must not replace the original execution
            # receipt or infer a missing answer. Central retains its old intent.
            return {'clarification_answers':[], 'clarification_cursor':'', 'clarification_has_more':False,
                    'clarification_history_state':'UNKNOWN'}

    def answer_clarification(self, binding, retained, payload, *, create):
        if create:
            _,_,path,expected=self.clarification_guard(binding,retained)
        else:
            _,_,path,expected=self.clarification_context(binding,retained)
        return clarify.deposit(path,expected,payload,create=create)

    def correction_source(self, binding, retained, expected_hash):
        """Prove the current original job and its correctable result, read-only."""
        require(binding.backend == 'herdr', 'Corrección sólo para el propietario Herdr existente', 'BLOCKED')
        require(not self.db.paused(), 'Cola nativa pausada; no se envía una corrección', 'BLOCKED')
        original = json.loads(retained['request_json'])
        job = self.db.one('SELECT * FROM jobs WHERE dedup_key=?',
                          ('remote:' + original['machine_id'] + ':' + retained['command_id'],))
        require(job is not None, 'Falta job nativo del despacho; no se crea otro', 'BLOCKED')
        require(job['project_id'] == binding.project_id and job['agent_id'] == binding.agent_id,
                'Job nativo de otro propietario', 'CONFLICT')
        target = json.loads(job['target_json'])
        require(target == {'mode': 'remote_bridge', 'thread_id': binding.thread_id},
                'Destino nativo del job cambió', 'CONFLICT')
        require(retained['state'] in ('DELIVERED', 'UNCERTAIN'), 'El despacho no admite corrección de recibo', 'BLOCKED')
        info = self._identity(binding)
        require(info.get('agent_status') in ('idle', 'done'), 'Propietario ocupado; no interrumpir', 'BLOCKED')
        project = self.validate(binding)
        raw, _, issues = inspect_local_result(job, project)
        require(issues, 'El recibo no tiene un defecto de longitud corregible', 'BLOCKED')
        require(hashlib.sha256(raw).hexdigest() == expected_hash, 'El recibo cambió; vuelve a consultar sin reenviar', 'CONFLICT')
        return job, project, raw, issues

    def send_result_correction(self, binding, job, project, source_sha256, issues):
        self.herdr.agent_prompt(binding.herdr_name,
                                build_result_correction_prompt(job, project, source_sha256, issues))

    def observe(self, b, request, retained, *, correction_original=None):
        cid = request['payload']['dispatch_id']
        result = {'dispatch_id': cid, 'technical_status': 'unknown', 'phase': retained['state'].lower(),
                  'summary': 'Entrega o estado técnico; aceptación del objetivo no inferida', 'evidence': [],
                  'acceptance': 'NOT_INFERRED', 'cursor': '', 'has_more': False}
        reconciled = None
        if retained['state'] == 'WITHDRAWN':
            original = json.loads(retained['request_json'])
            with self.db.tx() as c:
                job = c.execute('SELECT id,status,project_id,agent_id,target_json FROM jobs WHERE dedup_key=?',
                                ('remote:' + original['machine_id'] + ':' + cid,)).fetchone()
                require(job is not None and job['project_id'] == b.project_id and job['agent_id'] == b.agent_id
                        and json.loads(job['target_json']) == {'mode': 'remote_bridge', 'thread_id': b.thread_id}
                        and job['status'] in ('remote_in_flight', 'remote_uncertain', 'cancelled'),
                        'Falta la proyección del encargo retirado', 'CONFLICT')
                if job['status'] != 'cancelled':
                    self.db.update_job(job['id'], c, status='cancelled', finished_at=time.time(),
                                       status_detail='Prueba retirada; resultado histórico desconocido')
                    self.db.event(job['id'], 'native_withdrawal', 'Hilo original archivado; se conserva la intención', c)
            return json.loads(retained['result_json']), None
        if retained['state'] == 'RECONCILED':
            return json.loads(retained['result_json']), None
        if b.backend in STRUCTURED:
            executor, target = executor_target(self, b)
            result, state = executor.observe(target, b.thread_id, self.validate(b).path, request, retained)
            original=json.loads(retained['request_json'])
            job=self.db.one('SELECT * FROM jobs WHERE dedup_key=?',('remote:'+original['machine_id']+':'+cid,))
            if job:
                result['local_job_id']=job['id']
                if state=='RECONCILED': self.db.update_job(job['id'],status=result['technical_status'],finished_at=time.time())
            return result,state
        if b.backend == 'herdr':
            info = self._identity(b)
            phase = info.get('agent_status', 'unknown')
            result.update(phase=phase, technical_status={'working': 'running', 'blocked': 'blocked'}.get(phase, 'unknown'))
            original = json.loads(retained['request_json'])
            job = self.db.one('SELECT * FROM jobs WHERE dedup_key=?', ('remote:' + original['machine_id'] + ':' + cid,))
            if request['operation'] == 'results' or phase == 'done':
                content = export_text(self.herdr.agent_read_visible(b.herdr_name), (job['nonce'],) if job else ())
                self._identity(b)
                digest = hashlib.sha256(content.encode()).hexdigest()
                if content:
                    result['evidence'] = [{'id': 'herdr:' + digest, 'kind': 'capture', 'sha256': digest, 'content': content}]
            if job:
                result['local_job_id'] = job['id']
                receipt = local_result(job, self.validate(b), correction_original=correction_original)
                if receipt:
                    if 'result_correction' in receipt:
                        result['result_correction'] = receipt['result_correction']
                    result.update(technical_status=receipt['technical_status'], summary=receipt['summary'],
                                  phase=receipt['phase'])
                    result['evidence'].append(receipt['evidence'])
                    if receipt['technical_status'] in ('succeeded', 'failed'):
                        self.db.update_job(job['id'], status=receipt['technical_status'], finished_at=time.time())
                        reconciled = 'RECONCILED'  # technical result only, never objective acceptance
        else:
            original = json.loads(retained['request_json'])
            job = self.db.one('SELECT * FROM jobs WHERE dedup_key=?', ('remote:' + original['machine_id'] + ':' + cid,))
            if job:
                intent = self.db.intent(job['id'], 'send_prompt')
                if job['status'] == 'sending' and intent['state'] in ('in_flight', 'uncertain', 'done'):
                    self.db.update_job(job['id'], status='control_uncertain')
                    job = self.db.job(job['id'])
                if job['status'] == 'control_uncertain':
                    self.deliver(self.db, self.validate(b), job['id'], reconcile=True)  # read-only verification of prior push
                    job = self.db.job(job['id'])
                result.update(phase=job['status'], local_job_id=job['id'])
                if job['status'] == 'control_published':
                    reconciled = 'PUBLISHED'
                elif job['status'] == 'control_blocked':
                    result['technical_status'] = 'blocked'
                project = self.validate(b)
                detail = self.db.intent(job['id'], 'send_prompt')['detail']
                control_hash = detail.get('control_sha256')
                if isinstance(control_hash, str) and re.fullmatch(r'[0-9a-f]{64}', control_hash):
                    result['control_sha256'] = control_hash
                    if self.cfg.inbound_sources[b.source_id].enabled:
                        add_control_projection(result, project, self.cfg.inbound_sources[b.source_id], control_hash)
                    if result.get('control', {}).get('state') == 'FINISHED':
                        reconciled = 'RECONCILED'
            if request['operation'] == 'results':
                source = self.cfg.inbound_sources[b.source_id]
                require(source.enabled, 'Fuente de retorno desactivada', 'BLOCKED')
                refresh = self.inbox.refresh(b.source_id)
                page = self.inbox.page(b.project_id, b.agent_id, source.assignment_id,
                                       cursor=request['payload'].get('cursor', ''), limit=min(request['payload'].get('limit', 50), 5))
                result.update(cursor=page['cursor'], has_more=page['has_more'], source_status=refresh['status'])
                for event in page['events']:
                    if event['source_id'] != b.source_id:
                        continue
                    content = scrub(event['text'])
                    if not content:
                        continue
                    digest = hashlib.sha256(content.encode()).hexdigest()
                    result['evidence'].append({'id': 'inbox:' + str(event['id']), 'kind': 'capture',
                                               'sha256': digest, 'content': content})
        if b.backend == 'control' and reconciled == 'RECONCILED' and (request['operation'] != 'results' or result['has_more']):
            reconciled = 'PUBLISHED'  # preserve terminal proof but keep incremental return readable until drained
        return result, reconciled


def add_control_projection(result, project, source, control_hash):
    """Read the owner state; never run reader check/accept/finish or read its source paths."""
    from .control import read_state, _read
    if not source.expected_source:
        return  # an unpinned owner/source cannot attest this dispatch
    view = read_state(project.control_state)
    if not (view['integrity'] and view['compatible'] and view['source'] == source.expected_source):
        return
    matching = [row for row in view['controls'] if row['sha256'] == control_hash]
    if len(matching) != 1 or matching[0]['state'] == 'UNKNOWN':
        return
    record = matching[0]
    control = {'state': record['state'], 'control_sha256': control_hash,
               'acceptance_id': record['acceptance_id'], 'executor_id': record['executor_id'],
               'receipt_sha256': None, 'declaration': None}
    if record['state'] == 'FINISHED':
        digest = record['completion']['sha256']
        try:
            raw = _read(project.control_state.parent / (digest + '.snapshot'))
            text = raw.decode('utf-8')
            require(hashlib.sha256(raw).hexdigest() == digest and len(raw) <= 64000 and scrub(text) == text,
                    'Recibo CONTROL no exportable sin cambiar su identidad')
        except (OSError, ValueError, UnicodeError):
            result['control_projection'] = {'state': 'FINISHED', 'exportable_receipt': False,
                                            'reason': 'No hay recibo íntegro exportable; cierre no verificado aquí'}
            return
        control.update(receipt_sha256=digest, declaration='whole-assignment-completed')
        result['evidence'].append({'id': 'control:' + digest, 'kind': 'control_receipt', 'sha256': digest, 'content': text})
        result.update(technical_status='succeeded', phase='control_owner_finished',
                      summary='El propietario declaró la finalización con recibo íntegro. No acredita aceptación del objetivo.')
    result['control'] = control


def ensure_result_directory(project):
    """Prepare only the configured result directory, never follow a project link."""
    fd = os.open(project.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in ('.orq', 'results'):
            try:
                os.mkdir(name, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd); fd = child
    finally:
        os.close(fd)


def inspect_local_result(job, project):
    """Read fixed-path bytes and prove identity/schema before diagnosing limits.

    Raw bytes and nonce stay local. This is not a relaxed completion validator.
    Only length violations on otherwise valid receipts are correction-eligible.
    """
    root = directory = fd = None
    try:
        require(ident(job['id']), 'Job local inválido', 'BLOCKED')
        root = os.open(project.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        directory = os.open('.orq', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        os.close(root); root = directory; directory = None
        directory = os.open('results', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        fd = os.open(job['id'] + '.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 200000,
                'Recibo no regular o demasiado grande', 'BLOCKED')
        with os.fdopen(fd, 'rb') as stream:
            fd = None; raw = stream.read(200001)
        require(len(raw) <= 200000, 'Recibo demasiado grande', 'BLOCKED')
        data = decode(raw)
        require(data.get('job_id') == job['id'] and data.get('nonce') == job['nonce'], 'Recibo no correlacionado', 'BLOCKED')
        require(not job['sent_at'] or info.st_mtime + 2 >= job['sent_at'], 'Recibo anterior al despacho', 'BLOCKED')
        require(set(data) == {'job_id', 'nonce', 'status', 'summary', 'criteria'}, 'Esquema de recibo incompatible', 'BLOCKED')
        criteria = json.loads(job['criteria_json'])
        rows = data['criteria']
        require(isinstance(rows, list) and len(rows) == len(criteria), 'Criterios incompletos', 'BLOCKED')
        require(all(isinstance(row, dict) and set(row) == {'id', 'met', 'evidence'} and type(row['id']) is int
                    and type(row['met']) is bool and isinstance(row['evidence'], str) and 0 < len(row['evidence'])
                    for row in rows), 'Criterios incompatibles', 'BLOCKED')
        require({row['id'] for row in rows} == set(range(1, len(criteria) + 1)), 'Criterios duplicados o ausentes', 'BLOCKED')
        require(data['status'] in ('completed', 'failed') and isinstance(data['summary'], str)
                and 0 < len(data['summary']), 'Estado o resumen inválidos', 'BLOCKED')
        issues = []
        if len(data['summary']) > 8000:
            issues.append({'code': 'summary_too_long', 'actual': len(data['summary']), 'limit': 8000})
        issues.extend({'code': 'criterion_evidence_too_long', 'criterion_id': row['id'],
                       'actual': len(row['evidence']), 'limit': 16000}
                      for row in rows if len(row['evidence']) > 16000)
        return raw, data, issues
    finally:
        for value in (fd, directory, root):
            if value is not None: os.close(value)


def local_result(job, project, *, retain_native=None, correction_original=None):
    """Strict existing receipt contract. Oversize evidence remains unknown."""
    try:
        raw, data, issues = inspect_local_result(job, project)
        if correction_original is not None:
            original = decode(correction_original)
            def outcome(value):
                return (value['job_id'], value['nonce'], value['status'],
                        sorted((row['id'], row['met']) for row in value['criteria']))
            require(outcome(data) == outcome(original),
                    'La corrección de formato cambió el resultado original', 'BLOCKED')
        if issues:
            correction = {'schema': CORRECTION_SCHEMA, 'eligible': True,
                          'source_sha256': hashlib.sha256(raw).hexdigest(), 'issues': issues}
            content = canonical(correction).decode()
            return {'technical_status': 'unknown', 'phase': 'invalid_local_result',
                    'summary': 'Recibo correlacionado excede límites; sólo su propietario puede corregirlo',
                    'result_correction': correction,
                    'evidence': {'id': 'invalid:' + job['id'], 'kind': 'diagnostic',
                                 'sha256': hashlib.sha256(content.encode()).hexdigest(), 'content': content}}
        rows = data['criteria']
        technical = 'succeeded' if data['status'] == 'completed' and all(row['met'] for row in rows) else 'failed'
        public = {'job_id': data['job_id'], 'status': data['status'], 'summary': export_text(data['summary'], (job['nonce'],)),
                  'criteria': [{**row, 'evidence': export_text(row['evidence'], (job['nonce'],))} for row in rows]}
        content = canonical(public).decode()
        require(len(content.encode()) <= 128000, 'Evidencia excede presupuesto de recibo', 'BLOCKED')
        if retain_native is not None:
            retain_native(raw)
        digest = hashlib.sha256(content.encode()).hexdigest()
        return {'technical_status': technical, 'phase': 'validated_local_result', 'summary': public['summary'],
                'evidence': {'id': 'result:' + job['id'], 'kind': 'result', 'sha256': digest, 'content': content}}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError):
        return {'technical_status': 'unknown', 'phase': 'invalid_local_result', 'summary': 'Recibo ausente de correlación o inválido; no acredita cierre',
                'evidence': {'id': 'invalid:' + job['id'], 'kind': 'diagnostic',
                             'sha256': hashlib.sha256(b'invalid_local_result').hexdigest(), 'content': 'invalid_local_result'}}


def correction_result(row):
    state = 'UNCERTAIN' if row['state'] == 'IN_FLIGHT' else row['state']
    phase = {'DELIVERED': 'requested', 'UNCERTAIN': 'uncertain', 'BLOCKED': 'blocked'}[state]
    return {'dispatch_id': row['dispatch_id'], 'correction_id': row['correction_id'],
            'source_sha256': row['source_sha256'], 'correction_state': state,
            'technical_status': 'unknown', 'phase': 'result_correction_' + phase,
            'acceptance': 'NOT_INFERRED'}


def build_result_correction_prompt(job, project, source_sha256, issues):
    # Deliberately no original task instructions or operator-supplied free text.
    return '\n'.join([
        f"[ORQ RESULT CORRECTION {job['id']} nonce={job['nonce']}]",
        'Corrige únicamente el formato del recibo del MISMO encargo ya ejecutado. No repitas su tarea, modelos, herramientas o efectos.',
        f"Archivo original: {project.result_dir / (job['id'] + '.json')}",
        'SHA256 original esperado: ' + source_sha256,
        'El puente conserva los bytes originales privadamente antes de esta petición. Consérvalos también antes de sustituir tu recibo.',
        'Límites incumplidos (no cambian el resultado técnico): ' + canonical(issues).decode(),
        'Mantén exactamente job_id, nonce, status, IDs de criterios y cada met. No conviertas FAIL/UNKNOWN en éxito.',
        'Abrevia sólo los textos que superan su límite, con referencias a la evidencia extensa conservada; no trunques ni inventes conclusiones.',
        'summary:1–8000 caracteres; evidence por criterio:1–16000; archivo JSON UTF-8 máximo200000 bytes.',
        'Verifica el hash/identidad antes de editar y los límites antes de sustituir atómicamente el archivo del mismo job.',
        'Si el original cambió, concilia el nuevo resultado; no sobrescribas ni reejecutes. No cambies permisos, pausas, seguridad, presupuesto o reservas.',
        'Esta petición no acepta la entrega. El cierre sólo procede de la validación normal del recibo corregido.',
    ])


class BridgeService:
    def __init__(self, cfg, journal, adapter, secret, *, clock=time.time):
        require(len(secret) >= 32, 'Clave demasiado corta')
        self.cfg, self.journal, self.adapter, self.secret, self.clock = cfg, journal, adapter, secret, clock
        self.bindings = {b.key: b for b in cfg.bindings}
        adapter.native_bound_threads = {b.thread_id for b in cfg.bindings if b.backend == 'codex'}
        initialize_executors(adapter, journal, cfg.bindings)
        require(len(self.bindings) == len(cfg.bindings), 'Vínculos duplicados')
        for b in cfg.bindings:
            adapter.validate(b)

    def authenticate(self, headers, body):
        timestamp, nonce, signature = (headers.get(k, '') for k in HEADERS)
        require(isinstance(timestamp, str) and re.fullmatch(r'[0-9]{1,12}', timestamp), 'Autenticación inválida')
        require(abs(self.clock() - int(timestamp)) <= 60, 'Solicitud caducada')
        require(isinstance(nonce, str) and re.fullmatch(r'[0-9a-f]{32}', nonce), 'Autenticación inválida')
        require(isinstance(signature, str) and len(signature) == 64 and
                hmac.compare_digest(sign_request(self.secret, timestamp, nonce, body), signature), 'Autenticación inválida')
        return timestamp, nonce

    def handle(self, request):
        require(self.cfg.enabled, 'Puente desactivado')
        fields = {'schema', 'authority_id', 'machine_id', 'project_id', 'agent_id', 'thread_id',
                  'command_id', 'idempotency_key', 'operation', 'payload'}
        require(isinstance(request, dict) and set(request) == fields, 'Sobre incompatible')
        require(request['schema'] == SCHEMA and request['authority_id'] == self.cfg.authority_id
                and request['machine_id'] == self.cfg.machine_id, 'Autoridad o máquina distintas')
        for k in ('project_id', 'command_id', 'idempotency_key'):
            require(ident(request[k]), 'Identificador inválido')
        require(isinstance(request['agent_id'], str) and isinstance(request['thread_id'], str))
        op, payload = request['operation'], request['payload']
        require(isinstance(op, str) and op in OPERATIONS and isinstance(payload, dict), 'Operación no permitida')
        base = {k: request[k] for k in ('schema', 'authority_id', 'machine_id', 'project_id', 'agent_id', 'thread_id', 'command_id', 'operation')}
        scoped = [b for b in self.cfg.bindings if b.project_id == request['project_id']]
        require(scoped, 'Proyecto no autorizado en esta máquina')
        if op in ('capabilities', 'discover_agents'):
            require(not payload and not request['agent_id'] and not request['thread_id'], 'Descubrimiento debe tener alcance de proyecto')
            if op == 'capabilities':
                result = {'protocol': SCHEMA, 'projects': [{'project_id': request['project_id'], 'agents': [
                    b.public(result_correction_supported=getattr(self.adapter, 'result_correction_supported', False),
                             clarification_supported=getattr(self.adapter, 'clarification_supported', False),
                             continuation_supported=getattr(self.adapter, 'continuation_supported', False))
                    for b in scoped]}]}
            else:
                result = {'agents': [self.adapter.discover(b) for b in scoped], 'acceptance': 'NOT_INFERRED'}
            return {**base, 'status': 'OK', 'result': result}
        b = self.bindings.get((request['project_id'], request['agent_id'], request['thread_id']))
        require(b is not None and (op in b.operations or op in ('request_result_correction','answer_clarification','continue_conversation') and correction_authorized(b)),
                'Destino u operación no autorizados localmente')
        binding_hash = self.adapter.binding_hash(b)
        if op == 'continue_conversation':
            from .continuation_messages import bridge_request
            return bridge_request(self, request, b, binding_hash, base)
        if op == 'answer_clarification':
            return self._answer_clarification(request, b, binding_hash, base)
        if op == 'request_result_correction':
            require(getattr(self.adapter, 'result_correction_supported', False),
                    'Este adaptador no admite corrección de recibos', 'BLOCKED')
            require(correction_authorized(b), 'Corrección no autorizada por el vínculo existente')
            require(set(payload) == {'dispatch_id', 'correction_id', 'expected_result_sha256'}
                    and ident(payload.get('dispatch_id')) and ident(payload.get('correction_id'))
                    and request['command_id'] == request['idempotency_key'] == payload['correction_id']
                    and isinstance(payload.get('expected_result_sha256'), str)
                    and re.fullmatch(r'[0-9a-f]{64}', payload['expected_result_sha256']), 'Petición de corrección incompatible')
            retained = self.journal.lookup(payload['dispatch_id'])
            require(retained is not None, 'No existe ese despacho', 'NOT_FOUND')
            original = json.loads(retained['request_json'])
            require(all(original[k] == request[k] for k in ('machine_id', 'authority_id', 'project_id', 'agent_id', 'thread_id'))
                    and retained['binding_hash'] == binding_hash, 'Despacho de otro destino o vínculo modificado', 'CONFLICT')
            prior = self.journal.correction(payload['correction_id'])
            if prior:
                require(prior['fingerprint'] == hashlib.sha256(canonical(request)).hexdigest()
                        and prior['binding_hash'] == binding_hash, 'Corrección repetida con otra identidad o contenido', 'CONFLICT')
                if prior['state'] != 'BLOCKED':
                    return {**base, 'status': 'OK', 'result': correction_result(prior)}
            job, project, raw, issues = self.adapter.correction_source(b, retained, payload['expected_result_sha256'])
            intent, claimed = self.journal.claim_correction(request, binding_hash, raw)
            if not claimed:
                return {**base, 'status': 'OK', 'result': correction_result(intent)}
            # Revalidate after durable claim. A proved pre-send refusal is not an
            # ambiguous send; transport exceptions and process death never retry.
            try:
                current = self.journal.lookup(payload['dispatch_id'])
                job, project, _, issues = self.adapter.correction_source(b, current, payload['expected_result_sha256'])
            except Exception:
                state = 'BLOCKED'
            else:
                try:
                    self.adapter.send_result_correction(b, job, project, payload['expected_result_sha256'], issues)
                except Exception:
                    state = 'UNCERTAIN'
                else:
                    state = 'DELIVERED'
            result = correction_result({**intent, 'state': state})
            self.journal.finish_correction(payload['correction_id'], state, result)
            return {**base, 'status': 'OK', 'result': result}
        if op == 'dispatch':
            require(b.dispatch_enabled and b.handoff_confirmed, 'Despacho no habilitado o relevo no verificado')
            fields = {'title', 'instructions', 'criteria'}
            open_project_session = b.backend == 'codex' and payload.get('session_policy') == OPEN_PROJECT_SESSION
            if open_project_session:
                fields.add('session_policy')
            require(set(payload) == fields, 'Payload de encargo incompatible')
            for k, limit in (('title', 500), ('instructions', 64000)):
                require(isinstance(payload[k], str) and 0 < len(payload[k].encode()) <= limit, 'Texto de encargo inválido')
            require(isinstance(payload['criteria'], list) and 0 < len(payload['criteria']) <= 100
                    and all(isinstance(x, str) and 0 < len(x.encode()) <= 2000 for x in payload['criteria']), 'Criterios inválidos')
            # Read-only preflight is not repeated for retained deliveries.
            prior = self.journal.lookup(request['command_id'])
            if prior is None:
                if open_project_session:
                    self.adapter.preflight_dispatch(b, open_project_session=True)
                else:
                    self.adapter.preflight_dispatch(b)
            retained, claimed = self.journal.claim(request, binding_hash)
            if claimed:
                try:
                    state, result = self.adapter.dispatch(b, request)
                except Exception:
                    state, result = 'UNCERTAIN', {'dispatch_id': request['command_id'], 'technical_status': 'unknown',
                                                 'phase': 'uncertain', 'acceptance': 'NOT_INFERRED'}
                self.journal.finish(request['command_id'], state, result)
                retained = self.journal.lookup(request['command_id'])
            state = 'UNCERTAIN' if retained['state'] == 'IN_FLIGHT' else retained['state']
            return {**base, 'status': state, 'result': json.loads(retained['result_json']) or {'dispatch_id': request['command_id'], 'technical_status': 'unknown', 'phase': 'uncertain', 'acceptance': 'NOT_INFERRED'}}
        require(set(payload) <= {'dispatch_id', 'cursor', 'limit', 'clarification_cursor'} and ident(payload.get('dispatch_id')), 'Falta identidad del despacho')
        require(isinstance(payload.get('cursor', ''), str) and len(payload.get('cursor', '')) <= 4096)
        require(type(payload.get('limit', 50)) is int and 1 <= payload.get('limit', 50) <= 200)
        require(isinstance(payload.get('clarification_cursor',''),str) and len(payload.get('clarification_cursor',''))<=256)
        retained = self.journal.lookup(payload['dispatch_id'])
        require(retained is not None, 'No existe ese despacho', 'NOT_FOUND')
        original = json.loads(retained['request_json'])
        require(all(original[k] == request[k] for k in ('machine_id', 'authority_id', 'project_id', 'agent_id', 'thread_id')),
                'Despacho de otro destino', 'CONFLICT')
        if retained['binding_hash'] != binding_hash:
            from .native_binding_migration import historical_read_allowed
            require(op in ('status','results') and historical_read_allowed(self.journal,retained,binding_hash),
                    'Vínculo modificado sin relevo conciliado', 'CONFLICT')
            # A retired contract is readable only from its immutable terminal
            # cache. Never invoke today's executor or reinterpret its evidence.
            result=json.loads(retained['result_json'])
            return {**base,'status':'OK','result':self.journal.receipt(payload['dispatch_id'],result)}
        correction = self.journal.latest_correction(payload['dispatch_id'])
        if correction and correction['state'] != 'BLOCKED' and getattr(self.adapter, 'result_correction_supported', False):
            result, state = self.adapter.observe(b, request, retained,
                                                correction_original=correction['original_bytes'])
        else:
            result, state = self.adapter.observe(b, request, retained)
        if getattr(self.adapter, 'clarification_supported', False) and b.backend == 'herdr':
            question=self.adapter.clarification_projection(b, retained)
            if len(canonical({**result,'clarification':question})) <= 200000:
                result['clarification']=question
            history=self.adapter.clarification_history(b,retained,request)
            if len(canonical({**result,**history})) <= 200000:
                result.update(history)
            else:
                # Side diagnostics must never push a valid execution receipt
                # over its existing budget or turn it into unknown execution.
                unknown={'clarification_answers':[], 'clarification_cursor':'',
                         'clarification_has_more':False, 'clarification_history_state':'UNKNOWN'}
                if len(canonical({**result,**unknown})) <= 200000:
                    result.update(unknown)
        if getattr(self.adapter, 'continuation_supported', False):
            from .continuation_messages import bridge_projection
            try:
                continuation, messages = bridge_projection(self, b, retained)
                if len(canonical({**result, 'continuation': continuation, 'continuation_messages': messages})) <= 200000:
                    result.update(continuation=continuation, continuation_messages=messages)
            except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
                pass  # Side audit never replaces the original execution receipt.
        if correction:
            result['result_correction_request'] = correction_result(correction)
        if len(canonical(result)) > 200000:
            result = {'dispatch_id': payload['dispatch_id'], 'technical_status': 'unknown', 'phase': 'result_exceeds_budget',
                      'summary': 'Resultado demasiado grande para el recibo remoto; se conserva íntegro localmente, sin truncarlo ni aceptar cierre.',
                      'evidence': [], 'acceptance': 'NOT_INFERRED', 'cursor': payload.get('cursor', ''), 'has_more': True}
            state = None
        if state:
            self.journal.finish(payload['dispatch_id'], state, result)
        return {**base, 'status': 'OK', 'result': self.journal.receipt(payload['dispatch_id'], result)}

    def _answer_clarification(self, request, binding, binding_hash, base):
        require(getattr(self.adapter,'clarification_supported',False) and correction_authorized(binding),
                'Aclaración cooperativa no autorizada', 'BLOCKED')
        p=request['payload']
        require(set(p)=={'dispatch_id','question_id','expected_question_sha256','answer_id','answer_text'}
                and ident(p.get('dispatch_id')) and isinstance(p.get('question_id'),str) and clarify.QID.fullmatch(p['question_id'])
                and clarify.sha(p.get('expected_question_sha256')) and isinstance(p.get('answer_id'),str)
                and clarify.AID.fullmatch(p['answer_id'])
                and request['command_id']==request['idempotency_key']==p['answer_id'], 'Respuesta incompatible')
        try: clarify.text(p['answer_text'])
        except ValueError: raise RemoteBridgeError('Respuesta factual inválida o secreta') from None
        retained=self.journal.lookup(p['dispatch_id'])
        require(retained is not None,'No existe ese despacho','NOT_FOUND')
        original=json.loads(retained['request_json'])
        require(all(original[k]==request[k] for k in ('machine_id','authority_id','project_id','agent_id','thread_id'))
                and retained['binding_hash']==binding_hash,'Respuesta para otro vínculo','CONFLICT')
        try:
            old=clarify.journal_get(self.journal,p['answer_id'])
            if old is None or old['state']=='BLOCKED':
                try:
                    self.adapter.clarification_guard(binding,retained)
                    view=self.adapter.clarification_projection(binding,retained)
                    require(view.get('state')=='PENDING' and view.get('question_id')==p['question_id']
                            and view.get('question_sha256')==p['expected_question_sha256'], 'Pregunta no pendiente o cambió','CONFLICT')
                except RemoteBridgeError:
                    # A duplicate may observe no intent, then an answer committed
                    # by its peer. Only reconcile that now-durable same identity;
                    # journal_claim still compares the entire request and binding.
                    concurrent=clarify.journal_get(self.journal,p['answer_id'])
                    if concurrent is None or concurrent['state']=='BLOCKED':
                        raise
            intent,claimed=clarify.journal_claim(self.journal,request,binding_hash)
        except clarify.ClarificationError:
            raise RemoteBridgeError('Identidad de respuesta o pregunta en conflicto','CONFLICT') from None
        try:
            # A repeated uncertain intent only reconciles an authentic existing file.
            result=self.adapter.answer_clarification(binding,self.journal.lookup(p['dispatch_id']),p,create=claimed)
            state=result['answer_state']
        except RemoteBridgeError:
            if claimed:clarify.journal_finish(self.journal,p['answer_id'],'BLOCKED',{})
            raise
        except (ValueError,OSError,sqlite3.Error):
            state='UNCERTAIN'
            result={'schema':clarify.SCHEMA,'dispatch_id':p['dispatch_id'],'question_id':p['question_id'],
                    'question_sha256':p['expected_question_sha256'],'answer_id':p['answer_id'],
                    'answer_sha256':hashlib.sha256(p['answer_text'].encode()).hexdigest(),
                    'answer_state':'UNCERTAIN','acceptance':'NOT_INFERRED'}
        clarify.journal_finish(self.journal,p['answer_id'],state,result)
        # Do not downgrade an answer whose concurrent writer already committed it.
        current=clarify.journal_get(self.journal,p['answer_id'])
        return {**base,'status':'OK','result':json.loads(current['result_json']) or result}

    def handle_wire(self, headers, body):
        timestamp, nonce = self.authenticate(headers, body)
        request = decode(body)
        try:
            result = self.handle(request)
        except RemoteBridgeError as exc:
            result = {k: request.get(k, '') for k in ('schema', 'authority_id', 'machine_id', 'project_id', 'agent_id', 'thread_id', 'command_id', 'operation')}
            result.update(status=exc.status, result={'error': str(exc), 'acceptance': 'NOT_INFERRED'})
        except NativeExecutionError as exc:
            # A preflight/observation failure is not a malformed receipt. Keep
            # bounded typed causes, never exception text or private RPC data.
            # This response grants neither retry nor a no-send declaration.
            code = getattr(exc, 'code', 'native_protocol_identity')
            if code not in ('native_access_unavailable', 'native_transport_unavailable', 'native_protocol_identity'):
                code = 'native_protocol_identity'
            result = {k: request.get(k, '') for k in ('schema', 'authority_id', 'machine_id', 'project_id', 'agent_id', 'thread_id', 'command_id', 'operation')}
            result.update(status='ERROR', result={
                'error': 'Consulta nativa no disponible; conserva el mismo intento',
                'code': code,
                'native_detail': native_error_detail(exc),
                'phase': 'native_preflight_failed' if request.get('operation') == 'dispatch' else 'native_observation_failed',
                'diagnostic': bounded_transport_diagnostic(getattr(exc, 'diagnostic', None)),
                'acceptance': 'NOT_INFERRED'})
        except Exception:
            result = {k: request.get(k, '') for k in ('schema', 'authority_id', 'machine_id', 'project_id', 'agent_id', 'thread_id', 'command_id', 'operation')}
            result.update(status='ERROR', result={'error': 'Consulta local fallida; no se reenvía ningún encargo'})
        response = canonical(result)
        require(len(response) <= MAX_BYTES, 'Respuesta fuera del límite', 'ERROR')
        return response, {HEADERS[0]: timestamp, HEADERS[1]: nonce, HEADERS[2]: sign_response(self.secret, timestamp, nonce, response)}


def handler_for(service):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.0'
        def setup(self):
            super().setup(); self.connection.settimeout(15)
        def log_message(self, *_):
            pass  # never log prompts, key headers or capture output
        def do_POST(self):
            if self.path != ENDPOINT or self.headers.get('Transfer-Encoding'):
                self.send_error(404); return
            try:
                require(self.headers.get_content_type() == 'application/json', 'Tipo no admitido')
                for key in (*HEADERS, 'Content-Length'):
                    require(len(self.headers.get_all(key, [])) == 1, 'Cabecera ausente o duplicada')
                length = int(self.headers['Content-Length'])
                require(0 < length <= MAX_BYTES, 'Mensaje fuera del límite')
                body = self.rfile.read(length)
                require(len(body) == length, 'Mensaje incompleto')
                response, headers = service.handle_wire(self.headers, body)
            except (RemoteBridgeError, ValueError, OSError):
                self.send_error(403, 'Request rejected'); return
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(response)))
            for k, v in headers.items(): self.send_header(k, v)
            self.end_headers(); self.wfile.write(response)
    return Handler


@contextmanager
def local_authority_lock(local_cfg):
    """Same lock as the existing local dispatcher: no parallel owner."""
    from .backup import assert_runtime_allowed
    assert_runtime_allowed(local_cfg.data_dir)
    local_cfg.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(local_cfg.data_dir / 'orchestrator.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid(), 'Lock no verificable')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RemoteBridgeError('Ya existe un despachador local; se requiere su relevo seguro', 'BLOCKED') from None
        yield
    finally:
        os.close(fd)


def pin_local_owner(db, cfg, journal):
    """Cross-link the canonical local app DB and bridge journal before serving.

    Changing machine, authority, state path or replacing/loss of the journal is
    not a clean installation. It needs a deliberate consistent state recovery.
    """
    value = canonical({'machine_id': cfg.machine_id, 'authority_id': cfg.authority_id,
                       'journal_path': str(journal.path.resolve()), 'journal_id': journal.journal_id}).decode()
    with db.tx() as c:
        row = c.execute("SELECT value FROM settings WHERE key='remote_bridge.owner'").fetchone()
        require(row is None or row['value'] == value, 'Propietario o journal cambiado; restaura el estado coherente', 'BLOCKED')
        c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES ('remote_bridge.owner',?)", (value,))


def lifecycle_plan(cfg, action):
    return {'action': action, 'applied': False, 'machine_id': cfg.machine_id,
            'preserve': ['journal.sqlite', 'app.sqlite', 'checkpoints.sqlite', 'backups', 'configuración y credenciales existentes'],
            'instructions': {
                'prepare': 'Crear venv aislado con versiones fijadas, configurar vínculos y clave fuera de Git; check antes de habilitar. No modifica red ni Serve.',
                'update': 'Detener sólo el servicio del puente tras conciliar intentos; copiar estado/SQLite mediante backup consistente, cambiar versión del venv y ejecutar check. No relanzar despachos.',
                'rollback': 'Detener sólo el puente y volver a código compatible conservando el journal MÁS RECIENTE. Nunca restaurar estado antiguo sobre entregas posteriores.',
                'uninstall': 'Detener y deshabilitar sólo el servicio del puente. Conservar estado, claves y configuración para recuperación; no borrar archivos ni otros servicios.',
            }[action]}


def guided_enrollment(value, *, local_config='', ask=None, secret_file_required=False, preserve_config=False):
    """Select several existing destinations; proposals remain in memory only."""
    from .config import load
    from .herdr import Herdr
    ask = ask or input
    existing_rows = value.get('bindings', [])
    path = (value['local_config'] if preserve_config else local_config or
            ask('Ruta absoluta del TOML local existente: ').strip())
    require(not preserve_config or not local_config or local_config == path,
            'Se conserva el TOML existente; añadir vínculos no cambia su ruta')
    require(Path(path).is_absolute() and Path(path).is_file(), 'Falta configuración local existente')
    local = load(path)

    def choose(items, label, display):
        require(items, 'No hay destinos locales configurados para seleccionar')
        for i, item in enumerate(items, 1):
            print(str(i) + '. ' + display(item))
        parts = [part.strip() for part in ask(label + ' [números separados por comas]: ').split(',')]
        require(parts and all(part.isdecimal() and 1 <= int(part) <= len(items) for part in parts),
                'Selección no válida')
        return [items[i - 1] for i in dict.fromkeys(int(part) for part in parts)]

    selected = []
    for project in choose(list(local.projects.values()), 'Proyectos', lambda p: p.id + ' (' + p.mode + ')'):
        if project.mode == 'herdr':
            agents = choose([a for a in local.agents.values() if project.id in a.projects],
                            'Agentes permitidos de ' + project.id, lambda a: a.id)
            for agent in agents:
                default = agent.herdr_name(project.id)
                name = ask('Nombre Herdr existente para ' + agent.id + ' [' + default + ']: ').strip() or default
                require(ident(name), 'Nombre Herdr inválido')
                herdr = Herdr(local.herdr_bin, local.herdr_socket, local.herdr_timeout_s)
                info = herdr.agent_get(name)
                require(isinstance(info, dict) and all(ident(info.get(k)) for k in ('pane_id', 'terminal_id', 'workspace_id')),
                        'Herdr no devuelve identidad completa del destino')
                native = herdr.conversation_of(info['pane_id'], info)
                require(isinstance(native, dict) and ident(native.get('id')) and not native.get('ambiguous'),
                        'No se pudo verificar una conversación nativa única')
                if info.get('cwd'):
                    require(Path(info['cwd']).resolve() == project.path.resolve(), 'El agente observado no está en el proyecto elegido')
                selected.append(Binding(project.id, agent.id, native['id'], 'herdr', herdr_name=name,
                                        pane_id=info['pane_id'], terminal_id=info['terminal_id'], workspace_id=info['workspace_id']))
        else:
            sources = choose([x for x in local.inbound_sources.values() if x.project_id == project.id and ident(x.thread_id)],
                             'Fuente existente con hilo fijado', lambda x: x.id + ' / ' + x.agent_id + ' / ' + x.thread_id)
            selected.extend(Binding(project.id, source.agent_id, source.thread_id, 'control', source_id=source.id)
                            for source in sources)
    value = {**value, 'local_config': path}
    if not preserve_config:
        key_path = ask('Archivo privado de clave YA EXISTENTE (Enter: variable ' + value.get('secret_env', 'AIO_REMOTE_BRIDGE_KEY') + '): ').strip()
        require(not secret_file_required or key_path, 'La instalación de servicio requiere un archivo de clave privado ya existente')
        if key_path:
            require(Path(key_path).is_absolute(), 'La referencia de clave debe ser absoluta')
            value['secret_file'] = key_path
    cfg = parse_config(value)
    read_secret(cfg)  # never print or copy credential bytes
    existing = {b.key: b for b in cfg.bindings}
    additions = []
    for binding in selected:
        print('Destino verificado: ' + binding.project_id + ' / ' + binding.agent_id + ' / ' + binding.thread_id)
        old = existing.get(binding.key)
        if old:
            require(replace(binding, operations=old.operations, dispatch_enabled=old.dispatch_enabled,
                            handoff_confirmed=old.handoff_confirmed) == old,
                    'La identidad del vínculo existente cambió; se conserva sin reemplazar')
            print('Ya vinculado: se conservan sus permisos y no se duplica.')
            continue
        dispatch = ask('¿Preparar permiso de despacho para este destino? [sí/no]: ').strip().lower() in ('si', 'sí', 'yes')
        if dispatch:
            require(ask('¿Has conciliado pendientes y confirmado el relevo del propietario anterior? [sí/no]: ').strip().lower()
                    in ('si', 'sí', 'yes'), 'Sin relevo confirmado sólo puede prepararse observación')
            binding = replace(binding, operations=('dispatch', 'status', 'results'),
                              dispatch_enabled=True, handoff_confirmed=True)
        LocalAdapter(local, None, None, None).validate(binding)
        additions.append(asdict(binding))
    # JSON roundtrip converts dataclass operation tuples into configuration arrays.
    return merge_bindings(value, json.loads(canonical(additions)))


def install_enrolled(path, args, *, add_bindings=None):
    """One operator-run command; preview and explicit local confirmation precede effects."""
    from .remote_lifecycle import Lifecycle
    lifecycle = Lifecycle(path, scope=args.scope)
    if not lifecycle.cfg.secret_file:
        snapshot = Path(path).read_bytes()
        print('El servicio necesita una referencia secret_file a una clave privada YA EXISTENTE. No se copia la clave del shell.')
        key_path = input('Ruta absoluta del archivo de clave existente (Enter cancela): ').strip()
        if not key_path:
            print('Sin instalación; configuración conservada.'); return 0
        require(Path(key_path).is_absolute(), 'La referencia debe ser absoluta')
        read_secret(replace(lifecycle.cfg, secret_file=key_path))
        if input('¿Guardar sólo esta referencia de archivo en la configuración? [sí/no]: ').strip().lower() not in ('sí', 'si', 'yes'):
            print('Sin cambios ni instalación.'); return 0
        require(Path(path).read_bytes() == snapshot, 'La configuración cambió durante la selección; repite la revisión')
        from .remote_lifecycle import atomic
        value = decode(snapshot); value['secret_file'] = key_path
        atomic(path, canonical(value) + b'\n')
        lifecycle = Lifecycle(path, scope=args.scope)
    action = ('update' if add_bindings and lifecycle.ledger and lifecycle.ledger['phase'] == 'installed' else
              'install' if add_bindings else
              'review' if lifecycle.ledger else 'install')
    release = args.release_dir or str(Path.cwd())
    options = {'add_bindings': add_bindings} if add_bindings else {}
    plan = lifecycle.plan(action, release=release, **options)
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    print('No se ha aplicado el plan. Sólo se usará el servicio propio y la clave existente; no se cambia Tailscale.')
    expected = input('Para aplicar, escribe el SHA completo mostrado (Enter cancela): ').strip()
    if not expected:
        print('Sin aplicación. La configuración y los datos se conservan.'); return 0
    require(expected == plan['release']['sha'], 'El SHA confirmado no coincide con el plan')
    result = lifecycle.execute(action, release=release, expected_sha=expected, expected_plan=plan['plan_token'], apply=True, **options)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest='command', required=True)
    for command in ('enroll', 'check', 'serve', 'plan', 'lifecycle', 'retire-native-test'):
        p = sub.add_parser(command); p.add_argument('--config', required=True)
        if command == 'retire-native-test':
            p.add_argument('--dispatch', required=True)
            p.add_argument('--expected-thread', required=True)
            p.add_argument('--apply', action='store_true')
        if command == 'enroll':
            p.add_argument('--machine-id', required=True); p.add_argument('--authority-id', required=True)
            p.add_argument('--guided', action='store_true'); p.add_argument('--local-config', default='')
            p.add_argument('--secret-env', default='AIO_REMOTE_BRIDGE_KEY')
            p.add_argument('--install-service', action='store_true')
            p.add_argument('--add-bindings', action='store_true', help='Añadir destinos sin sustituir vínculos, configuración ni claves existentes')
            p.add_argument('--scope', choices=('user', 'system'), default='user')
            p.add_argument('--release-dir')
        if command == 'plan':
            p.add_argument('--action', required=True, choices=('prepare', 'update', 'rollback', 'uninstall'))
        if command == 'lifecycle':
            p.add_argument('--action', required=True, choices=('install', 'review', 'update', 'rollback', 'uninstall'))
            p.add_argument('--release-dir'); p.add_argument('--expected-sha'); p.add_argument('--expected-plan')
            p.add_argument('--scope', choices=('user', 'system'), default='user')
            p.add_argument('--apply', action='store_true')
    args = ap.parse_args(argv)
    try:
        if args.command == 'lifecycle':
            from .remote_lifecycle import Lifecycle
            result = Lifecycle(args.config, scope=args.scope).execute(args.action, release=args.release_dir,
                      expected_sha=args.expected_sha, expected_plan=args.expected_plan, apply=args.apply)
            print(json.dumps(result, ensure_ascii=False, indent=2)); return 0
        if args.command == 'enroll':
            require(ident(args.machine_id) and ident(args.authority_id))
            path = Path(args.config).absolute()
            require(path.parent.is_dir(), 'Crea primero el directorio privado de configuración')
            value = {'machine_id': args.machine_id, 'authority_id': args.authority_id,
                     'local_config': str(path.parent / 'orchestrator.toml'), 'state_dir': str(path.parent / 'remote-state'),
                     'enabled': False, 'host': '127.0.0.1', 'port': 47614, 'secret_env': args.secret_env, 'bindings': []}
            require(re.fullmatch(r'[A-Z_][A-Z0-9_]*', args.secret_env), 'Variable de clave inválida')
            require(not args.install_service or args.guided, 'La instalación desde enroll exige --guided')
            require(not args.add_bindings or (args.guided and args.install_service and path.exists()),
                    '--add-bindings requiere configuración existente, --guided y --install-service')
            if path.exists() and args.install_service:
                existing = load_config(path)
                require(existing.machine_id == args.machine_id and existing.authority_id == args.authority_id,
                        'La configuración existente tiene otra identidad; no se sobrescribe')
                if args.add_bindings:
                    from .remote_lifecycle import Lifecycle
                    lc = Lifecycle(path, scope=args.scope)
                    require(not lc.ledger or lc.ledger['phase'] in ('installed', 'uninstalled'),
                            'Hay una operación pendiente; revisa antes de añadir destinos')
                    require(lc.cfg.secret_file, 'Conserva la clave existente: configura su referencia de archivo antes de añadir destinos')
                    snapshot = path.read_bytes()
                    original = decode(snapshot)
                    proposed = guided_enrollment(original, local_config=args.local_config,
                                                 secret_file_required=True, preserve_config=True)
                    require(path.read_bytes() == snapshot, 'La configuración cambió; repite la selección')
                    additions = proposed['bindings'][len(original.get('bindings', [])):]
                    return install_enrolled(path, args, add_bindings=additions)
                return install_enrolled(path, args)
            require(not path.exists(), 'El archivo ya existe; no se sobrescribe')
            if args.guided:
                value = guided_enrollment(value, local_config=args.local_config, secret_file_required=args.install_service)
            elif args.local_config:
                require(Path(args.local_config).is_absolute(), 'Configuración local debe ser absoluta')
                value['local_config'] = args.local_config
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as out:
                out.write(canonical(value) + b'\n'); out.flush(); os.fsync(out.fileno())
            if args.install_service:
                return install_enrolled(path, args)
            print('Configuración creada desactivada. Falta vincular proyectos/hilos y clave local; no se ha iniciado ningún servicio.')
            return 0
        cfg = load_config(args.config)
        if args.command == 'plan':
            print(json.dumps(lifecycle_plan(cfg, args.action), ensure_ascii=False, indent=2)); return 0
        from .config import load
        from .db import DB
        from .herdr import Herdr
        from .agent_inbox import Inbox
        local_cfg = load(cfg.local_config)
        if args.command == 'check':
            require(cfg.bindings, 'Faltan vínculos locales explícitos')
            adapter = LocalAdapter(local_cfg, None, None, None)
            for b in cfg.bindings: adapter.validate(b)
            read_secret(cfg)
            print('Configuración y clave válidas; conectividad, relevo y ejecución no comprobados.'); return 0
        require(cfg.enabled and cfg.bindings, 'Puente desactivado o sin vínculos')
        from .backup import assert_runtime_allowed
        assert_runtime_allowed(local_cfg.data_dir, cfg.state_dir, Path(args.config).parent)
        secret = read_secret(cfg)
        with local_authority_lock(local_cfg):
            cfg.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            require(not cfg.state_dir.is_symlink() and cfg.state_dir.stat().st_uid == os.getuid()
                    and not cfg.state_dir.stat().st_mode & 0o077,
                    'El estado debe ser un directorio privado')
            db = DB(local_cfg.data_dir / 'app.sqlite')
            herdr = Herdr(local_cfg.herdr_bin, local_cfg.herdr_socket, local_cfg.herdr_timeout_s)
            adapter = LocalAdapter(local_cfg, db, herdr, Inbox(db, local_cfg, herdr))
            journal = Journal(cfg.state_dir / 'journal.sqlite', cfg.machine_id, cfg.authority_id)
            pin_local_owner(db, cfg, journal)
            service = BridgeService(cfg, journal, adapter, secret)
            if args.command == 'retire-native-test':
                from .native_retirement import retire
                result = retire(service, args.dispatch, args.expected_thread, apply=args.apply)
                print(json.dumps(result, ensure_ascii=False)); return 0
            # One bounded request at a time, no worker/model loop, no proxy headers.
            with HTTPServer((cfg.host, cfg.port), handler_for(service)) as server:
                server.serve_forever(poll_interval=0.5)
        return 0
    except RemoteBridgeError as exc:
        print(exc.status + ': ' + str(exc), file=sys.stderr); return 2
    except Exception:
        print('No se inició/aplicó la operación: configuración, permisos, clave o propietario no verificables.', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
