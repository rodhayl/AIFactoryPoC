"""External native-turn adapter. Product and worker need no coordinator protocol.

Only an already configured app-server and thread are used. No process/thread
creation, resume, security overrides, prompt replay, or project sidecar writes.
The existing bridge journal owns dispatch/response correlation and raw replies.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import socket
import time
from urllib.parse import urlsplit

from .agent_inbox import (codex_endpoint, codex_unix_connection, decode, ID,
                          MAX_BYTES, CODEX_READ_TIMEOUT_S, CODEX_CONNECT_TIMEOUT_S, CodexConnectionError, CodexUnixPolicyError,
                          bounded_transport_diagnostic, transport_failure)
from .control import canonical
from .receipt_redaction import export_text


_NATIVE_REASONS = frozenset(('unspecified', 'rpc_rejected', 'thread_metadata_invalid',
    'thread_not_materialized',
    'thread_id_mismatch', 'thread_cwd_mismatch', 'unix_path_validation', 'protocol_validation',
    'native_session_unloaded', 'native_session_ambiguous', 'native_session_inventory_incomplete', 'native_session_busy',
    'unix_directory_type', 'unix_directory_owner', 'unix_directory_mode', 'unix_alias_limit',
    'unix_alias_owner', 'unix_alias_target', 'unix_path_budget', 'unix_socket_type',
    'unix_socket_owner', 'unix_socket_mode', 'unix_path_length'))
OPEN_PROJECT_SESSION = 'open_project_session'
SESSION_REJECTIONS = {
    'native_session_unloaded': 'Abre una sesión de Codex para el directorio de este proyecto.',
    'native_session_ambiguous': 'Hay varias sesiones de Codex cargadas para este proyecto. Deja una sola disponible.',
    'native_session_inventory_incomplete': 'Codex no devolvió un inventario completo de sesiones para este proyecto.',
    'native_session_busy': 'La sesión de Codex del proyecto está ocupada.',
}

_NATIVE_METHODS = frozenset(('initialize', 'thread/read', 'thread/loaded/list', 'thread/turns/list',
    'thread/items/list', 'thread/list', 'thread/archive', 'turn/start'))


class NativeExecutionError(ValueError):
    """Safe diagnostic: never expose RPC payloads or endpoint secrets."""
    code = 'native_protocol_identity'
    def __init__(self, message, *, reason='unspecified', operation=None, rpc_code=None):
        self.reason, self.operation, self.rpc_code = reason, operation, rpc_code
        super().__init__(message)


def native_error_detail(exc):
    reason = getattr(exc, 'reason', None)
    method = getattr(exc, 'operation', None)
    number = getattr(exc, 'rpc_code', None)
    return {'reason': reason if isinstance(reason, str) and reason in _NATIVE_REASONS else 'unspecified',
            'operation': method if isinstance(method, str) and method in _NATIVE_METHODS else None,
            'rpc_code': number if type(number) is int and -32768 <= number <= 32767 else None}


class NativeTransportError(NativeExecutionError):
    def __init__(self, *, access=False, diagnostic=None):
        self.code = 'native_access_unavailable' if access else 'native_transport_unavailable'
        self.diagnostic = bounded_transport_diagnostic(diagnostic)
        super().__init__('Transporte nativo no disponible; conserva el mismo intento')


class NativePreflightRejected(NativeExecutionError):
    """No turn/start was sent. A new delivery still requires normal recovery."""


def require(value, message='La ejecución nativa no está correlacionada; conserva el intento', *, reason='unspecified'):
    if not value:
        raise NativeExecutionError(message, reason=reason)


class NativeRPC:
    """Narrow allowlist over the existing verified local WebSocket transport."""
    def __init__(self, endpoint, *, connector=None):
        codex_endpoint(endpoint)
        self.endpoint, self.connector = endpoint, connector

    @contextmanager
    def session(self, *, read_only=False):
        from websockets.sync.client import connect
        from websockets.exceptions import WebSocketException
        uri, unix_path = codex_endpoint(self.endpoint)
        deadline = getattr(self, '_observation_deadline', None)
        if deadline is None:
            deadline = time.monotonic() + CODEX_READ_TIMEOUT_S
        def connect_timeout():
            remaining = deadline - time.monotonic()
            require(remaining > 0, 'Plazo de observación nativa agotado; conserva el intento')
            return min(CODEX_CONNECT_TIMEOUT_S, remaining)
        sock = None
        stage = 'websocket_handshake'
        try:
            if self.connector is None:
                if unix_path is not None:
                    stage = 'unix_path'
                    sock = codex_unix_connection(unix_path, connect_timeout())
                else:
                    url = urlsplit(uri)
                    stage = 'tcp_connect'
                    sock = socket.create_connection((url.hostname, url.port), timeout=connect_timeout())
            stage = 'websocket_handshake'
            with (self.connector or connect)(uri, sock=sock, proxy=None,
                    open_timeout=connect_timeout(), close_timeout=1,
                    max_size=MAX_BYTES, max_queue=4, compression=None,
                    ping_interval=None, legacy=True) as ws:
                counter = 0
                def rpc(method, params):
                    nonlocal counter, stage
                    require(method in _NATIVE_METHODS)
                    stage = method
                    require(not read_only or method not in ('turn/start', 'thread/archive'), 'Observación de sólo lectura')
                    counter += 1
                    ws.send(json.dumps({'id':counter,'method':method,'params':params}))
                    # Same bounded source contract as the passive reader. A lost
                    # reply is never retried here, especially for turn/start.
                    for _ in range(100):
                        left = deadline - time.monotonic()
                        require(left > 0, 'Plazo del servidor nativo agotado; no se reenvía')
                        body = ws.recv(timeout=left)
                        require(isinstance(body,str) and len(body.encode()) <= MAX_BYTES)
                        reply = decode(body)
                        require(isinstance(reply,dict))
                        if type(reply.get('id')) is int and reply['id'] == counter:
                            if 'error' in reply:
                                error = reply['error']
                                code = error.get('code') if isinstance(error, dict) else None
                                reason = 'rpc_rejected'
                                if (method == 'thread/turns/list' and code == -32600
                                        and error.get('message') ==
                                        f"thread {params['threadId']} is not materialized yet; "
                                        "thread/turns/list is unavailable before first user message"):
                                    reason = 'thread_not_materialized'
                                raise NativeExecutionError('El servidor nativo rechazó la operación; conserva el intento',
                                    reason=reason, operation=method, rpc_code=code)
                            require('method' not in reply and
                                    isinstance(reply.get('result'),dict),
                                    'El servidor nativo rechazó la operación; conserva el intento')
                            return reply['result']
                        # Approval/tool requests are not auto-answered. They stay
                        # in their native interface, without granting permissions.
                        require('id' not in reply,
                                'Solicitud nativa pendiente; requiere su interfaz autorizada')
                    raise NativeExecutionError('Demasiadas notificaciones nativas; conserva el intento')
                rpc('initialize', {'clientInfo':{'name':'aiorchestrator_executor','version':'1'},
                                   'capabilities':{'experimentalApi':True}})
                ws.send(json.dumps({'method':'initialized'}))
                yield rpc
                stage = 'session_close'
        except NativeExecutionError:
            raise
        except CodexUnixPolicyError as exc:
            raise NativeExecutionError('Política del canal Unix no satisfecha; no se relajan sus controles',
                                       reason=exc.reason) from None
        except CodexConnectionError as exc:
            raise NativeTransportError(access=exc.code == 'native_access_unavailable',
                                       diagnostic=exc.diagnostic) from None
        except (OSError, TimeoutError, WebSocketException) as exc:
            raise NativeTransportError(access=isinstance(exc, OSError) and exc.errno in (1, 13),
                diagnostic=transport_failure(exc, stage, websocket=isinstance(exc, WebSocketException))) from None
        except ValueError:
            raise NativeExecutionError('Protocolo o identidad nativa no válidos; conserva el mismo intento',
                reason='unix_path_validation' if stage == 'unix_path' else 'protocol_validation') from None
        finally:
            if sock is not None:
                sock.close()

    @staticmethod
    def _page(value, cursor):
        require(isinstance(value,dict) and isinstance(value.get('data'),list) and
                'nextCursor' in value)
        after = value['nextCursor']
        require(after is None or isinstance(after,str) and 0 < len(after) <= 8192 and
                after != cursor and bool(value['data']), 'Paginación nativa inválida')
        return value['data'], after

    @staticmethod
    def _identity(rpc, thread_id, cwd):
        meta = rpc('thread/read', {'threadId':thread_id})
        thread = meta.get('thread')
        require(isinstance(thread, dict), 'Metadata del hilo no válida', reason='thread_metadata_invalid')
        require(thread.get('id') == thread_id, 'Hilo nativo distinto del vínculo', reason='thread_id_mismatch')
        require(thread.get('cwd') == str(cwd), 'Directorio nativo distinto del vínculo', reason='thread_cwd_mismatch')
        return thread

    def identity(self, thread_id, cwd):
        with self.session() as rpc:
            thread = self._identity(rpc,thread_id,cwd)
            turns = self._latest_turns(rpc, thread)
            result = {'agent_status':'working' if any(t['status']=='inProgress' for t in turns) else 'idle',
                      'latest_turn_id':turns[0]['id'] if turns else None}
            status = thread.get('status')
            if isinstance(status, dict) and status.get('type') == 'notLoaded':
                result['session_unloaded'] = True
            return result

    def _latest_turns(self, rpc, thread):
        try:
            turns, _ = self._page(rpc('thread/turns/list',
                {'threadId':thread['id'],'sortDirection':'desc','itemsView':'notLoaded','limit':1}),None)
        except NativeExecutionError as exc:
            if exc.reason == 'thread_not_materialized' and thread.get('status') == {'type':'idle'}:
                return []
            raise
        self._turn_rows(turns)
        return turns

    def retire_unloaded(self, thread_id, cwd, *, apply=False):
        """Archive exactly this unloaded thread and verify the native archive."""
        with self.session(read_only=not apply) as rpc:
            thread = self._identity(rpc, thread_id, cwd)
            require(thread.get('status') == {'type': 'notLoaded'},
                    'El hilo original sigue cargado; no se interrumpe')
            require(not any(t['status'] == 'inProgress' for t in self._latest_turns(rpc, thread)),
                    'El historial nativo conserva un turno en curso')
            path = thread.get('path')
            require(isinstance(path, str) and Path(path).is_absolute(),
                    'Codex no acreditó la ubicación del historial')
            archived = Path(path).parent.name == 'archived_sessions'
            if not apply and not archived:
                return False
            if not archived:
                rpc('thread/archive', {'threadId': thread_id})
            thread = self._identity(rpc, thread_id, cwd)
            path = thread.get('path')
            require(thread.get('status') == {'type': 'notLoaded'} and isinstance(path, str)
                    and Path(path).is_absolute() and Path(path).parent.name == 'archived_sessions',
                    'Codex no acreditó que el hilo quedó descargado y archivado')
            cursor = None
            for _ in range(5):
                params = {'archived': True, 'cwd': str(cwd), 'limit': 50}
                if cursor is not None:
                    params['cursor'] = cursor
                rows, cursor = self._page(rpc('thread/list', params), cursor)
                if any(isinstance(row, dict) and row.get('id') == thread_id and row.get('cwd') == str(cwd)
                       for row in rows):
                    return True
                if cursor is None:
                    break
            raise NativeExecutionError('El catálogo nativo de archivos no acreditó el hilo exacto')

    @staticmethod
    def _loaded(thread):
        status = thread.get('status')
        return isinstance(status, dict) and status.get('type') in ('idle', 'active')

    def open_session(self, thread_id, cwd, excluded=()):
        """Resolve an ordinary interactive session under the authorized checkout."""
        with self.session(read_only=True) as rpc:
            bound = self._identity(rpc, thread_id, cwd)
            if self._loaded(bound):
                return thread_id
            if bound.get('status') != {'type': 'notLoaded'}:
                raise NativePreflightRejected(SESSION_REJECTIONS['native_session_inventory_incomplete'],
                                              reason='native_session_inventory_incomplete')
            inventory = rpc('thread/loaded/list', {})
            ids = inventory.get('data')
            if (inventory.get('nextCursor') is not None or not isinstance(ids, list) or len(ids) > 64
                    or not all(isinstance(value, str) and ID.fullmatch(value) for value in ids)):
                raise NativePreflightRejected(SESSION_REJECTIONS['native_session_inventory_incomplete'],
                                              reason='native_session_inventory_incomplete')
            selected = None
            for candidate in dict.fromkeys(ids):
                if candidate in excluded or candidate == thread_id:
                    continue
                item = rpc('thread/read', {'threadId': candidate}).get('thread')
                require(isinstance(item, dict) and item.get('id') == candidate, 'Inventario de sesiones no correlacionado')
                if (item.get('cwd') != str(cwd) or item.get('source') not in ('cli', 'vscode', 'appServer')
                        or item.get('archived') is True or item.get('ephemeral') is True or not self._loaded(item)):
                    continue
                if selected is not None:
                    raise NativePreflightRejected(SESSION_REJECTIONS['native_session_ambiguous'],
                                                  reason='native_session_ambiguous')
                selected = candidate
            if selected is not None:
                return selected
            raise NativePreflightRejected(SESSION_REJECTIONS['native_session_unloaded'],
                                          reason='native_session_unloaded')

    @staticmethod
    def _turn_rows(turns):
        require(all(isinstance(t,dict) and isinstance(t.get('id'),str) and
                    ID.fullmatch(t['id']) and t.get('status') in
                    ('completed','interrupted','failed','inProgress') for t in turns),
                'Lista nativa de turnos inválida; no se despacha')

    def start(self, thread_id, cwd, prompt, schema, *, require_loaded=False):
        # The marker is set immediately BEFORE calling the only write. Even a
        # socket-send failure is uncertain because part of the frame may arrive.
        write_attempted = False
        try:
            with self.session() as rpc:
                thread = self._identity(rpc,thread_id,cwd)
                if (require_loaded or isinstance(thread.get('status'), dict)) and not self._loaded(thread):
                    raise NativePreflightRejected(SESSION_REJECTIONS['native_session_unloaded'],
                                                  reason='native_session_unloaded')
                if require_loaded and thread['status']['type'] != 'idle':
                    raise NativePreflightRejected(SESSION_REJECTIONS['native_session_busy'], reason='native_session_busy')
                turns = self._latest_turns(rpc, thread)
                require(not any(t['status'] == 'inProgress' for t in turns),
                        'El hilo está ocupado; no se añade otro turno')
                require(isinstance(prompt,str) and isinstance(schema,dict))
                write_attempted = True
                # No approvalPolicy/sandbox/model/cwd override, no thread creation.
                return rpc('turn/start', {'threadId':thread_id,
                           'input':[{'type':'text','text':prompt,'text_elements':[]}],
                           'outputSchema':schema})
        except NativePreflightRejected:
            raise
        except (NativeExecutionError, OSError, ValueError):
            if not write_attempted:
                raise NativePreflightRejected('Preflight nativo rechazado antes de enviar turn/start') from None
            raise

    def turn(self, thread_id, cwd, turn_id):
        # Same observer, binding and total read budget. Only verified LOCAL
        # frame overflow while listing items permits a smaller page. Nothing
        # retries a permission denial, peer close, start, or unknown send.
        previous = getattr(self, '_observation_deadline', None)
        deadline = time.monotonic() + CODEX_READ_TIMEOUT_S
        self._observation_deadline = min(previous, deadline) if previous is not None else deadline
        limit = 50
        try:
            while True:
                if time.monotonic() >= self._observation_deadline:
                    raise NativeTransportError(diagnostic={
                        'stage':'thread/items/list' if limit < 50 else 'unknown',
                        'cause':'timeout','errno':None})
                try:
                    return self._turn_once(thread_id, cwd, turn_id, limit)
                except NativeTransportError as exc:
                    diagnostic = bounded_transport_diagnostic(exc.diagnostic)
                    if (diagnostic['stage'] != 'thread/items/list'
                            or diagnostic['cause'] != 'local_frame_too_large' or limit == 1):
                        raise
                    limit = max(1, limit // 2)
        finally:
            self._observation_deadline = previous

    def recover_turn(self, thread_id, cwd, prompt_sha256, sent_since):
        """Find the exact tagged input in the original thread, without writing to it."""
        with self.session(read_only=True) as rpc:
            self._identity(rpc, thread_id, cwd)
            turns, cursor = self._page(rpc('thread/turns/list', {
                'threadId': thread_id, 'sortDirection': 'desc', 'itemsView': 'notLoaded', 'limit': 16,
            }), None)
            self._turn_rows(turns)
            matches = []
            for turn in turns:
                started = turn.get('startedAt')
                if type(started) not in (float, int) or not 0 < started < 10**15:
                    return None  # A bounded historical search must have a known lower edge.
                if started > 10**12:
                    started /= 1000
                if started < int(sent_since):
                    break
                turn_id = turn['id']
                items, rest = self._page(rpc('thread/items/list', {
                    'threadId': thread_id, 'turnId': turn_id, 'sortDirection': 'asc', 'limit': 8,
                }), None)
                require(all(isinstance(row, dict) and row.get('turnId') == turn_id
                            and isinstance(row.get('item'), dict) for row in items),
                        'Respuesta de otro turno')
                messages = [row['item'] for row in items if row['item'].get('type') == 'userMessage']
                if not messages and rest:
                    return None  # No inspected input; this turn cannot be excluded.
                if messages:
                    # Later user messages can steer a turn but cannot establish its start.
                    parts = messages[0].get('content')
                    require(isinstance(parts, list), 'El historial no acredita el contenido de entrada')
                    if (len(parts) == 1 and isinstance(parts[0], dict) and parts[0].get('type') == 'text'
                            and isinstance(parts[0].get('text'), str)
                            and hashlib.sha256(parts[0]['text'].encode()).hexdigest() == prompt_sha256):
                        matches.append(turn_id)
            else:
                if cursor:
                    return None  # We have not excluded earlier candidates in this window.
            return matches[0] if len(matches) == 1 else None

    def _turn_once(self, thread_id, cwd, turn_id, item_limit):
        with self.session() as rpc:
            self._identity(rpc,thread_id,cwd)
            cursor, seen, found = None, set(), None
            while True:
                params = {'threadId':thread_id,'sortDirection':'desc','itemsView':'notLoaded','limit':50}
                if cursor: params['cursor']=cursor
                rows, cursor = self._page(rpc('thread/turns/list',params),cursor)
                matches = [row for row in rows if isinstance(row,dict) and row.get('id') == turn_id]
                require(len(matches) <= 1, 'Turno nativo repetido')
                if matches:
                    found = matches[0]; break
                if cursor is None: break
                require(cursor not in seen,'Cursor nativo repetido'); seen.add(cursor)
            require(found is not None,'No se encuentra el turno retenido; no se cambia de turno')
            require(found.get('status') in ('completed','interrupted','failed','inProgress'))
            items, cursor, seen = [], None, set()
            while True:
                params={'threadId':thread_id,'turnId':turn_id,'sortDirection':'asc','limit':item_limit}
                if cursor: params['cursor']=cursor
                rows, cursor = self._page(rpc('thread/items/list',params),cursor)
                require(all(isinstance(row,dict) and row.get('turnId') == turn_id and
                            isinstance(row.get('item'),dict) for row in rows), 'Respuesta de otro turno')
                # Preserve optional provider phase until the terminal report is validated.
                # Dropping unphased messages here hid genuine local-model returns.
                items.extend(row for row in rows if row['item'].get('type') == 'agentMessage' and
                             row['item'].get('phase') in (None, 'final_answer'))
                if cursor is None: break
                require(cursor not in seen,'Cursor nativo repetido'); seen.add(cursor)
            return {'id':turn_id,'status':found['status'],'items':items}


class NativeExecutor:
    def __init__(self, journal, *, rpc_factory=NativeRPC):
        self.journal, self.rpc_factory = journal, rpc_factory
        with journal.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute('''CREATE TABLE IF NOT EXISTS native_turns (
                command_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                endpoint TEXT NOT NULL, thread_id TEXT NOT NULL, cwd TEXT NOT NULL,
                prompt_sha256 TEXT NOT NULL, state TEXT NOT NULL,
                turn_id TEXT, start_json TEXT NOT NULL DEFAULT '{}',
                native_json TEXT NOT NULL DEFAULT '{}', result_json TEXT NOT NULL DEFAULT '{}')''')
            columns = {column[1] for column in c.execute('PRAGMA table_info(native_turns)')}
            if 'execution_thread_id' not in columns:
                c.execute("ALTER TABLE native_turns ADD COLUMN execution_thread_id TEXT NOT NULL DEFAULT ''")
            if 'preflight_reason' not in columns:
                c.execute("ALTER TABLE native_turns ADD COLUMN preflight_reason TEXT NOT NULL DEFAULT ''")
            if 'ack_recovery_since' not in columns:
                c.execute("ALTER TABLE native_turns ADD COLUMN ack_recovery_since REAL")
            if 'ack_recovered_at' not in columns:
                c.execute("ALTER TABLE native_turns ADD COLUMN ack_recovered_at REAL")
            if 'report_recovery_json' not in columns:
                c.execute("ALTER TABLE native_turns ADD COLUMN report_recovery_json TEXT")
            c.commit()

    def _row(self, cid):
        with self.journal.connection() as c:
            row=c.execute('SELECT * FROM native_turns WHERE command_id=?',(cid,)).fetchone()
            return dict(row) if row else None

    def identity(self, endpoint, thread_id, cwd):
        require(Path(cwd).is_absolute())
        return self.rpc_factory(endpoint).identity(thread_id,cwd)

    def dispatch(self, endpoint, thread_id, cwd, request, *, auxiliary_context='', excluded_threads=()):
        from .native_agent_contract import generic_prompt, generic_output_schema, parse_start_response
        cid=request['command_id']; payload=request['payload']
        require(ID.fullmatch(cid) and ID.fullmatch(thread_id))
        root=Path(cwd).resolve(); state=self.journal.path.resolve().parent
        require(root != state and root not in state.parents,
                'El estado del adaptador debe estar fuera del repositorio de producto')
        schema=generic_output_schema(payload['criteria'])
        fp=hashlib.sha256(canonical({'request':request,'endpoint':endpoint,
                                    'thread':thread_id,'cwd':str(root)})).hexdigest()
        old = self._row(cid)
        if old:
            require(old['fingerprint']==fp,'Despacho repetido con contenido o vínculo distinto')
            return self._ack(old)
        prompt = (generic_prompt(payload['instructions'], payload['criteria']) + auxiliary_context
                  + '\n\nReferencia de entrega de esta solicitud: ' + secrets.token_hex(16))
        rpc = self.rpc_factory(endpoint)
        use_open_session = payload.get('session_policy') == OPEN_PROJECT_SESSION
        selected, reason, state = thread_id, '', 'IN_FLIGHT'
        if use_open_session:
            try:
                selected = rpc.open_session(thread_id, str(root), excluded_threads)
            except (NativeExecutionError, OSError, ValueError) as exc:
                reason = getattr(exc, 'reason', '')
                if reason not in SESSION_REJECTIONS:
                    reason = 'native_session_inventory_incomplete'
                state = 'PRE_SEND_REJECTED'
        with self.journal.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT * FROM native_turns WHERE command_id=?',(cid,)).fetchone()
            if old:
                require(old['fingerprint']==fp,'Despacho repetido con contenido o vínculo distinto')
                c.commit(); return self._ack(dict(old))
            c.execute('''INSERT INTO native_turns(command_id,fingerprint,endpoint,thread_id,cwd,prompt_sha256,
                         state,execution_thread_id,preflight_reason,ack_recovery_since) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                (cid,fp,endpoint,thread_id,str(root),hashlib.sha256(prompt.encode()).hexdigest(),state,
                 selected if selected != thread_id else '',reason,time.time() if state == 'IN_FLIGHT' else None))
            c.commit()
        if state == 'PRE_SEND_REJECTED':
            return self._ack(self._row(cid))
        # Crash or lost ACK leaves IN_FLIGHT forever until separately reconciled.
        # Dispatch journal prevents another start even if the enclosing call retries.
        try:
            options = {'require_loaded': True} if use_open_session else {}
            result=rpc.start(selected,str(root),prompt,schema,**options)
        except NativePreflightRejected as exc:
            with self.journal.connection() as c:
                reason = exc.reason if exc.reason in SESSION_REJECTIONS else ''
                c.execute("UPDATE native_turns SET state='PRE_SEND_REJECTED',preflight_reason=? WHERE command_id=? AND state='IN_FLIGHT'",
                          (reason,cid))
            return self._ack(self._row(cid))
        parsed=parse_start_response(result,selected)
        with self.journal.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute("SELECT state,turn_id FROM native_turns WHERE command_id=?", (cid,)).fetchone()
            require(row['state'] == 'IN_FLIGHT' or row['turn_id'] == parsed['turn_id'],
                    'El acuse tardío no coincide con el turno retenido')
            c.execute("""UPDATE native_turns SET state=CASE WHEN state='IN_FLIGHT' THEN 'DELIVERED' ELSE state END,
                         turn_id=?,start_json=? WHERE command_id=?""",
                      (parsed['turn_id'],canonical(result).decode(),cid))
            c.commit()
        return self._ack(self._row(cid))

    @staticmethod
    def _ack(row):
        route = NativeExecutor._route(row)
        if row['state']=='PRE_SEND_REJECTED':
            if row.get('preflight_reason') in SESSION_REJECTIONS:
                route['session_diagnostic'] = SESSION_REJECTIONS[row['preflight_reason']]
            return 'BLOCKED',{'dispatch_id':row['command_id'],'technical_status':'blocked',
                              'phase':'native_pre_send_rejected','acceptance':'NOT_INFERRED',**route}
        known=row['state'] != 'IN_FLIGHT' and row['turn_id'] is not None
        return ('DELIVERED' if known else 'UNCERTAIN',
                {'dispatch_id':row['command_id'],'technical_status':'unknown',
                 'phase':'native_turn_correlated' if known else 'native_ack_unknown',
                 'acceptance':'NOT_INFERRED',**route})

    @staticmethod
    def _route(row):
        return {'execution_thread_id': row['execution_thread_id']} if row.get('execution_thread_id') else {}

    def observe(self, endpoint, thread_id, cwd, request, retained):
        from .native_agent_contract import parse_native_report, NativeContractError
        cid=retained['command_id']; row=self._row(cid)
        result={'dispatch_id':cid,'technical_status':'unknown','phase':'native_ack_unknown',
                'summary':'Recepción nativa pendiente de correlación; no se reenvía',
                'evidence':[],'acceptance':'NOT_INFERRED','cursor':'','has_more':False}
        if row is None: return result,None  # e.g. crash before native dispatch intent
        require(row['endpoint']==endpoint and row['thread_id']==thread_id and row['cwd']==str(Path(cwd).resolve()),
                'El vínculo nativo cambió; conserva el despacho')
        result.update(self._route(row))
        if row['state']=='RECONCILED': return self._recovered_result(row) or json.loads(row['result_json']),'RECONCILED'
        if row['state']=='PRE_SEND_REJECTED':
            content=canonical({'source':'native_preflight','turn_start_sent':False,
                               'criteria':[],'verification':'NOT_PERFORMED','acceptance':'NOT_REVIEWED'}).decode()
            if row.get('preflight_reason') in SESSION_REJECTIONS:
                result['session_diagnostic'] = SESSION_REJECTIONS[row['preflight_reason']]
            result.update(technical_status='failed',phase='native_pre_send_rejected',
                          summary=SESSION_REJECTIONS.get(row.get('preflight_reason'),
                              'Preflight rechazado; no se envió turn/start ni se ejecutó el encargo'),
                          evidence=[{'id':'preflight:'+cid,'kind':'result','content':content,
                                     'sha256':hashlib.sha256(content.encode()).hexdigest()}])
            return result,'RECONCILED'
        execution_thread = row.get('execution_thread_id') or thread_id
        rpc = self.rpc_factory(endpoint)
        if not row['turn_id'] and row['state'] == 'IN_FLIGHT' and row.get('ack_recovery_since') is not None:
            recovered = rpc.recover_turn(execution_thread, cwd, row['prompt_sha256'], row['ack_recovery_since'])
            if recovered:
                with self.journal.connection() as c:
                    c.execute("""UPDATE native_turns SET state='DELIVERED',turn_id=?,ack_recovered_at=?
                                 WHERE command_id=? AND state='IN_FLIGHT' AND turn_id IS NULL""", (recovered,time.time(),cid))
                row = self._row(cid)
                require(row['turn_id'] == recovered, 'El turno recuperado difiere de la intención conservada')
        if not row['turn_id']: return result,None
        if row.get('ack_recovered_at') is not None:
            result['ack_recovered'] = True
        turn=rpc.turn(execution_thread,cwd,row['turn_id'])
        require(turn.get('id')==row['turn_id'],'Respuesta nativa de otro turno')
        if turn['status']=='inProgress':
            return {**result,'technical_status':'running','phase':'native_turn_running',
                    'summary':'Turno nativo correlacionado en ejecución'},None
        result.update(self._terminal_result(row, turn, json.loads(retained['request_json'])['payload']['criteria']))
        with self.journal.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            current=c.execute('SELECT * FROM native_turns WHERE command_id=?',(cid,)).fetchone()
            if current['state']=='RECONCILED':
                require(current['native_json']==canonical(turn).decode(),'Respuesta terminal cambió; conserva original')
                c.commit(); return json.loads(current['result_json']),'RECONCILED'
            c.execute("UPDATE native_turns SET state='RECONCILED',native_json=?,result_json=? WHERE command_id=?",
                      (canonical(turn).decode(),canonical(result).decode(),cid)); c.commit()
        return result,'RECONCILED'

    @staticmethod
    def _terminal_result(row, turn, criteria):
        from .native_agent_contract import parse_native_report, NativeContractError
        result = {}
        try:
            declaration=parse_native_report(row['turn_id'],turn['status'],turn['items'],criteria)
        except NativeContractError as exc:
            # An authentic terminal turn may fail before producing a report, or
            # violate its output schema. Finish the execution as FAILED, without
            # fabricating unmet criteria or claiming objective success. Identity
            # and pagination errors remain UNKNOWN and cannot release ownership.
            if exc.code in ('TURN_MISMATCH','INVALID_TURN','INVALID_ITEMS','DUPLICATE_ITEM','TURN_NOT_TERMINAL'):
                raise
            declaration={'declared_outcome':None,'summary':'El turno terminó sin un informe final válido; resultado no acreditado',
                         'criteria':[],'verification':'NOT_AVAILABLE','report_error':exc.code,
                         'acceptance':'NOT_REVIEWED','dependency_satisfied':False}
        # Sanitize bounded free-text fields before canonical JSON. Sanitizing
        # the whole envelope would cross the existing single-text limit and can
        # invalidate JSON escapes. The exact native report stays private.
        declaration={**declaration,'summary':export_text(declaration['summary']),
                     'criteria':[{**claim,'evidence':export_text(claim['evidence'])}
                                 for claim in declaration['criteria']]}
        # The wrapper owns the receipt, but names the report's origin honestly.
        content=canonical({'source':'native_agent_report','thread_id':row['thread_id'],'turn_id':row['turn_id'],
                           **NativeExecutor._route(row),
                           'turn_status':turn['status'],'report':declaration,
                           'criteria_verification':'DECLARED_NOT_INDEPENDENTLY_VERIFIED',
                           'acceptance':'NOT_REVIEWED'}).decode()
        require(len(content.encode())<=128000,'Informe nativo excede el contrato de evidencia')
        outcome=declaration.get('declared_outcome')
        claims=declaration.get('criteria', declaration.get('criterion_claims',[]))
        success=(turn['status']=='completed' and outcome=='completed' and bool(claims) and
                 all(c.get('met') is True for c in claims))
        result.update(technical_status='succeeded' if success else 'failed',phase='validated_native_report',
                      summary=export_text(declaration.get('summary','Resultado nativo declarado')),
                      evidence=[{'id':'native:'+row['turn_id'],'kind':'result',
                                 'sha256':hashlib.sha256(content.encode()).hexdigest(),'content':content}])
        return result

    @staticmethod
    def _recovered_result(row):
        if not row.get('report_recovery_json'):
            return None
        saved = json.loads(row['report_recovery_json'])
        checksum = saved.pop('sha256')
        require(checksum == hashlib.sha256(canonical(saved)).hexdigest(), 'Recuperación conservada sin integridad')
        require(saved['source_sha256'] == hashlib.sha256(row['result_json'].encode()).hexdigest()
                and saved['turn']['id'] == row['turn_id'] and saved['turn']['status'] == 'completed',
                'La recuperación del informe perdió su vínculo original')
        require(saved['result']['native_report_recovery'] == {
            'source_sha256': saved['source_sha256'],
            'turn_sha256': hashlib.sha256(canonical(saved['turn'])).hexdigest()},
            'La recuperación del informe perdió integridad')
        return saved['result']

    def recover_report(self, endpoint, thread_id, cwd, retained):
        """Explicit re-read of the original terminal turn. Never starts another turn.

        Preserve the original failed interpretation and bytes in native_turns.
        The new interpretation is separately durable and idempotent.
        """
        cid = retained['command_id']
        row = self._row(cid)
        require(row and row['endpoint'] == endpoint and row['thread_id'] == thread_id
                and row['cwd'] == str(Path(cwd).resolve()) and row['state'] == 'RECONCILED',
                'Sólo se recupera el retorno terminal del vínculo original')
        require(row['fingerprint'] == hashlib.sha256(canonical({'request': json.loads(retained['request_json']),
                'endpoint': endpoint, 'thread': thread_id, 'cwd': str(Path(cwd).resolve())})).hexdigest(),
                'El encargo original cambió; no se reinterpretan otros criterios')
        saved = self._recovered_result(row)
        if saved:
            return saved
        old = json.loads(row['result_json'])
        native = json.loads(row['native_json'])
        require(old.get('technical_status') == 'failed' and native.get('status') == 'completed'
                and native.get('id') == row['turn_id'] and len(old.get('evidence', [])) == 1,
                'El intento no es un retorno completado pendiente de interpretación')
        report = json.loads(old['evidence'][0]['content'])['report']
        require(report.get('report_error') in ('FINAL_COUNT', 'INVALID_REPORT'),
                'Se conserva el fallo funcional o técnico original')
        turn = self.rpc_factory(endpoint).turn(row.get('execution_thread_id') or thread_id, cwd, row['turn_id'])
        require(turn.get('id') == row['turn_id'] and turn.get('status') == 'completed',
                'El turno recuperado no coincide con el original')
        result = {**old, **self._terminal_result(row, turn, json.loads(retained['request_json'])['payload']['criteria'])}
        require(result['technical_status'] == 'succeeded', 'El informe recuperado sigue sin cumplir el contrato')
        source = hashlib.sha256(row['result_json'].encode()).hexdigest()
        result['native_report_recovery'] = dict(source_sha256=source, turn_sha256=hashlib.sha256(canonical(turn)).hexdigest())
        record = dict(source_sha256=source, turn=turn, result=result)
        record['sha256'] = hashlib.sha256(canonical(record)).hexdigest()
        with self.journal.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            current = dict(c.execute('SELECT * FROM native_turns WHERE command_id=?', (cid,)).fetchone())
            require(current['result_json'] == row['result_json'] and current['native_json'] == row['native_json'],
                    'El retorno original cambió durante la recuperación')
            if current.get('report_recovery_json'):
                return self._recovered_result(current)
            c.execute('UPDATE native_turns SET report_recovery_json=? WHERE command_id=?', (canonical(record).decode(), cid))
            c.commit()
        return result
