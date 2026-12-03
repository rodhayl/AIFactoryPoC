"""ACP over stdio. One correlated prompt per durable bridge command."""
from contextlib import contextmanager
import hashlib
import json
import os
import sqlite3
import re
from pathlib import Path
import select
import signal
import stat
import subprocess
import threading
import time

from .acp_backends import LAUNCHERS, PROVIDERS
from .native_agent_contract import NativeContractError, generic_prompt, parse_execution_report
from .receipt_redaction import export_text
from .remote_machines import canonical

MAX_FRAME = 2_000_000
MAX_REPORT = 128_000
START_TIMEOUT = 5
# A bound session may need to enumerate provider history before it can be used.
SESSION_SETUP_TIMEOUT = 15
# Cold conversation setup has its own bounded window and runs off the dispatcher thread.
WORK_SETUP_TIMEOUT = 60
RESTORE_IDLE_TIMEOUT = 180
TURN_TIMEOUT = 3600
TERMINAL = frozenset({'end_turn', 'max_tokens', 'max_turn_requests', 'refusal', 'cancelled'})


class AcpError(ValueError):
    def __init__(self, message, code='acp_unavailable'):
        super().__init__(message)
        self.code = code


def launcher_path(value, *, backend=None, verify=False):
    if not isinstance(value, str):
        raise AcpError('Lanzador ACP no válido')
    path = Path(value)
    provider = LAUNCHERS.get(path.name)
    if (not path.is_absolute() or not provider or backend not in (None, provider)
            or '..' in path.parts or str(path) != value):
        raise AcpError('Se requiere la ruta absoluta de un lanzador ACP admitido para el proveedor')
    if verify:
        verify_executable(path)
    return path


def verify_executable(path):
    try:
        info = path.lstat()
    except OSError:
        raise AcpError('Lanzador ACP no disponible', 'acp_launcher_unavailable') from None
    if not (stat.S_ISREG(info.st_mode) and info.st_uid in (0, os.geteuid())
            and not info.st_mode & 0o022 and os.access(path, os.X_OK)):
        raise AcpError('Lanzador ACP no verificable', 'acp_launcher_unavailable')


def check_claude_login(adapter, cwd, env):
    # The standalone bundle uses the adjacent Claude Code CLI. This command
    # checks the current profile and never initiates a login or a model turn.
    cli = adapter.with_name('claude')
    verify_executable(cli)
    result = subprocess.run([str(cli), 'auth', 'status', '--json'], cwd=cwd, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=START_TIMEOUT)
    try:
        state = json.loads(result.stdout)
    except (ValueError, UnicodeError):
        state = None
    if isinstance(state, dict) and state.get('loggedIn') is False and result.returncode in (0, 1):
        raise AcpError('Claude requiere iniciar sesión', 'acp_auth_required')
    if not isinstance(state, dict) or state.get('loggedIn') is not True or result.returncode != 0:
        raise AcpError('No se pudo verificar la conexión de Claude')


class StdioClient:
    def __init__(self, proc, session, backend='antigravity'):
        self.backend = backend
        self.proc = proc
        self.setup_method = None
        self.session = session
        self.pending = bytearray()
        self.permission_handler = None
        self.tool_calls = {}

    def send(self, message, deadline):
        data = memoryview(canonical({'jsonrpc': '2.0', **message}) + b'\n')
        fd = self.proc.stdin.fileno()
        while data:
            if not select.select([], [fd], [], max(0, deadline - time.monotonic()))[1]:
                raise AcpError('Escritura ACP agotada')
            try:
                sent = os.write(fd, data)
            except BlockingIOError:
                continue
            if not sent:
                raise AcpError('Escritura ACP incompleta')
            data = data[sent:]

    def receive(self, deadline):
        fd = self.proc.stdout.fileno()
        while time.monotonic() < deadline:
            index = self.pending.find(b'\n')
            if index >= 0:
                if index > MAX_FRAME:
                    raise AcpError('Trama ACP demasiado grande', 'acp_frame_limit')
                raw = self.pending[:index]
                del self.pending[:index + 1]
                message = json.loads(raw.decode('utf-8'))
                if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
                    raise AcpError('Sobre ACP inválido')
                return message
            if len(self.pending) > MAX_FRAME:
                raise AcpError('Trama ACP demasiado grande', 'acp_frame_limit')
            if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                break
            chunk = os.read(fd, 65536)
            if not chunk:
                raise AcpError('ACP cerró la conexión', 'acp_eof')
            self.pending.extend(chunk)
        raise AcpError('Plazo de respuesta ACP agotado', 'acp_timeout')

    def result(self, request_id, deadline, on_update=None, *, creating=False, restoring=False):
        while True:
            msg = self.receive(deadline)
            if 'method' in msg:
                params = msg.get('params')
                if creating and 'id' in msg:
                    raise AcpError('El proveedor requiere intervención durante la creación', 'acp_setup_blocked')
                if creating and msg['method'] == 'session/update':
                    continue
                if msg['method'] in ('session/update', 'session/request_permission'):
                    if not isinstance(params, dict) or params.get('sessionId') != self.session:
                        raise AcpError('Evento ACP de otra sesión')
                if (restoring and msg['method'] == 'session/update' and 'id' not in msg
                        and isinstance(params.get('update'),dict) and params['update'].get('sessionUpdate')):
                    # Historical updates account for activity only; they are never evidence of this prompt.
                    deadline = time.monotonic() + RESTORE_IDLE_TIMEOUT
                if 'id' in msg:
                    # Permissions remain with the agent/operator. This client
                    # delegates no filesystem, terminal or approval methods.
                    if msg['method'] == 'session/request_permission':
                        selected = None
                        if on_update and self.permission_handler is not None:
                            call = params.get('toolCall') or {}
                            if isinstance(call,dict) and isinstance(call.get('toolCallId'),str):
                                old = self.tool_calls.get(call['toolCallId'],{})
                                merged = {**old, **call}
                                call = merged
                            selected = self.permission_handler(self.session,{**params,'toolCall':call},
                                                               deadline,lambda:self.proc.poll() is None)
                        result = ({'outcome':'selected','optionId':selected} if selected is not None
                                  else {'outcome':'cancelled'})
                        reply = {'result':{'outcome':result}}
                        if selected is None and on_update:
                            on_update({'sessionUpdate': 'aio_permission_cancelled'})
                    else:
                        reply = {'error': {'code': -32601, 'message': 'Client method unsupported'}}
                    self.send({'id': msg['id'], **reply}, deadline)
                elif msg['method'] == 'session/update' and on_update:
                    update = params.get('update')
                    if not isinstance(update, dict):
                        raise AcpError('Actualización ACP inválida')
                    if self.permission_handler is not None and update.get('sessionUpdate') in ('tool_call','tool_call_update'):
                        ident=update.get('toolCallId')
                        if isinstance(ident,str) and len(ident)<=200:
                            if len(self.tool_calls)>=64 and ident not in self.tool_calls:
                                self.tool_calls.pop(next(iter(self.tool_calls)))
                            self.tool_calls[ident]={**self.tool_calls.get(ident,{}),**{k:update[k] for k in
                                ('toolCallId','title','name','kind','rawInput') if k in update}}
                    on_update(update)
                    if update.get('sessionUpdate') in ('agent_message_chunk','tool_call','tool_call_update',
                                                       'agent_thought_chunk','plan'):
                        deadline = time.monotonic() + TURN_TIMEOUT
                continue
            if type(msg.get('id')) is not int or msg['id'] != request_id:
                raise AcpError('Respuesta ACP no correlacionada')
            if 'error' in msg:
                error = msg['error']
                if (creating and 'result' not in msg and isinstance(error, dict)
                        and type(error.get('code')) is int and error['code'] in (-32601, -32602)):
                    # Matching JSON-RPC response: unsupported method or invalid arguments.
                    raise AcpError('El proveedor rechazó la solicitud de creación ACP', 'acp_creation_rejected')
                if isinstance(error, dict) and error.get('code') == -32000:
                    raise AcpError('El proveedor ACP requiere iniciar sesión', 'acp_auth_required')
                raise AcpError('Solicitud ACP rechazada')
            result = msg.get('result')
            if not isinstance(result, dict):
                raise AcpError('Resultado ACP inválido')
            return result

    def exchange(self, request_id, method, params, deadline):
        self.setup_method = method
        self.send({'id': request_id, 'method': method, 'params': params}, deadline)
        return self.result(request_id, deadline)

    def capabilities(self, deadline):
        hello = self.exchange(1, 'initialize', {'protocolVersion': 1, 'clientCapabilities': {},
            'clientInfo': {'name': 'AIOrchestrator', 'version': '0.9.0'}}, deadline)
        caps = hello.get('agentCapabilities')
        info = hello.get('agentInfo')
        if (hello.get('protocolVersion') != 1 or not isinstance(caps, dict)
                or not isinstance(info, dict) or info.get('name') != PROVIDERS[self.backend].agent_name):
            raise AcpError('Proveedor o versión del protocolo ACP incompatibles')
        return caps

    def verify_session(self, cwd, deadline):
        caps = self.capabilities(deadline)
        sessions = caps.get('sessionCapabilities', {})
        if not isinstance(sessions, dict) or not isinstance(sessions.get('list'), dict):
            raise AcpError('ACP no permite verificar la identidad de la sesión')
        cursor = None
        seen = set()
        while True:
            params = {'cwd': cwd, **({'cursor': cursor} if cursor else {})}
            page = self.exchange(2, 'session/list', params, deadline)
            rows = page.get('sessions')
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise AcpError('Inventario ACP inválido')
            matches = [row for row in rows if row.get('sessionId') == self.session]
            if matches:
                if len(matches) != 1 or matches[0].get('cwd') != cwd:
                    raise AcpError('Directorio o identidad de sesión ACP distintos')
                break
            cursor = page.get('nextCursor')
            if not isinstance(cursor, str) or not cursor or cursor in seen or len(seen) >= 25:
                raise AcpError('Sesión ACP exacta no verificable', 'acp_session_unverified')
            seen.add(cursor)
        if isinstance(sessions.get('resume'), dict):
            method = 'session/resume'
        elif caps.get('loadSession') is True:
            method = 'session/load'
        else:
            raise AcpError('ACP no permite retomar esta sesión')
        return method

    def new_session(self, cwd, deadline):
        self.send({'id': 3, 'method': 'session/new',
                   'params': {'cwd': cwd, 'mcpServers': []}}, deadline)
        result = self.result(3, deadline, creating=True)
        session = result.get('sessionId')
        if (not isinstance(session, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', session)
                or result.get('cwd', cwd) != cwd):
            raise AcpError('El proveedor no confirmó una sesión ACP nueva válida')
        return session

    def initialize(self, cwd, deadline):
        method = self.verify_session(cwd, deadline)
        # Verification and resumption are separate exchanges on the asynchronous worker.
        deadline = time.monotonic() + RESTORE_IDLE_TIMEOUT
        self.setup_method = method
        self.send({'id':3,'method':method,'params':{'sessionId':self.session,'cwd':cwd,'mcpServers':[]}},deadline)
        result = self.result(3, deadline, restoring=True)
        if 'sessionId' in result and result['sessionId'] != self.session:
            raise AcpError('El proveedor ACP retomó otra sesión')


@contextmanager
def acp_process(launcher, cwd, session, *, skip_agy_prompts=False):
    env_keys = {'HOME', 'USER', 'LOGNAME', 'PATH', 'LANG', 'LC_ALL', 'TZ', 'XDG_RUNTIME_DIR',
                'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME',
                'DBUS_SESSION_BUS_ADDRESS'}
    env = {key: value for key, value in os.environ.items() if key in env_keys}
    path = launcher_path(launcher, verify=True)
    backend = LAUNCHERS[path.name]
    if backend == 'claude':
        check_claude_login(path, cwd, env)
    argv=[str(path),*PROVIDERS[backend].args]
    if skip_agy_prompts is True and backend=='antigravity':
        argv.append('--dangerously-skip-permissions')
    with subprocess.Popen(argv, cwd=cwd, env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True) as proc:
        os.set_blocking(proc.stdin.fileno(), False)
        try:
            yield StdioClient(proc, session, backend)
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=1)


def managed_connection(db):
    from .agy_policy import enabled
    return lambda launcher,cwd,session:acp_process(launcher,cwd,session,skip_agy_prompts=enabled(db))


def probe_unbound(launcher, cwd, *, connect=acp_process):
    """Inspect a configured launcher without opening or discovering conversations."""
    try:
        with connect(launcher, cwd, '') as client:
            client.capabilities(time.monotonic() + START_TIMEOUT)
    except AcpError as exc:
        return exc.code
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return 'acp_unavailable'
    return 'acp_connected_unbound'


class AcpExecutor:
    def __init__(self, journal, *, connect=acp_process):
        self.journal, self.connect = journal, connect
        self.lock = threading.RLock()
        self.active = set()
        with journal.connection() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS acp_executions (
                command_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, launcher TEXT NOT NULL,
                session TEXT NOT NULL, cwd TEXT NOT NULL, state TEXT NOT NULL,
                result_json TEXT NOT NULL DEFAULT '{}')''')

    def identity(self, launcher, session, cwd):
        # Readiness is local to the explicitly handed-over ACP owner. Actual
        # session identity is verified on the connection before any prompt.
        launcher_path(launcher, verify=True)
        with self.journal.connection() as c:
            busy = c.execute('''SELECT 1 FROM acp_executions WHERE session=?
                AND state IN ('IN_FLIGHT','WRITTEN','OBSERVED','UNCERTAIN')''', (session,)).fetchone()
        return {'agent_status': 'working' if busy else 'idle'}

    def discover(self, launcher, session, cwd):
        try:
            state = self.identity(launcher, session, cwd)
        except AcpError as exc:
            return {'agent_status': 'blocked', 'verified': False, 'availability_reason': exc.code}
        if state['agent_status'] == 'working':
            # A retained, unresolved effect is not proof of a live process.
            return {'agent_status': 'unknown', 'verified': False}
        try:
            with self.connect(launcher, str(cwd), session) as client:
                client.verify_session(str(cwd), time.monotonic() + SESSION_SETUP_TIMEOUT)
        except AcpError as exc:
            return {'agent_status': 'blocked', 'verified': False, 'availability_reason': exc.code}
        except (ValueError, OSError, TypeError, subprocess.TimeoutExpired):
            return {'agent_status': 'blocked', 'verified': False, 'availability_reason': 'acp_unavailable'}
        # Listing verifies session identity. Current external activity is unknown.
        return {'agent_status': 'unknown', 'verified': True}

    def _row(self, command):
        with self.journal.connection() as c:
            return c.execute('SELECT * FROM acp_executions WHERE command_id=?', (command,)).fetchone()

    def _save(self, command, state, result=None):
        with self.journal.connection() as c:
            c.execute('UPDATE acp_executions SET state=?,result_json=? WHERE command_id=?',
                      (state, canonical(result or {}).decode(), command))

    def dispatch(self, launcher, session, cwd, request, *, auxiliary_context='', ready_auxiliary=None, new_guard=None, excluded_sessions=(), permission_handler=None):
        command = request['command_id']
        cwd = str(Path(cwd).resolve())
        if bool(session) == bool(new_guard):
            raise AcpError('Selecciona una sesión existente o una creación explícita')
        root = Path(cwd)
        state_dir = self.journal.path.resolve().parent
        if root == state_dir or root in state_dir.parents:
            raise AcpError('El diario ACP debe quedar fuera del proyecto')
        prompt = generic_prompt(request['payload']['instructions'], request['payload']['criteria']) + auxiliary_context
        fp = hashlib.sha256(canonical([launcher, session, cwd, request])).hexdigest()
        with self.lock, self.journal.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT * FROM acp_executions WHERE command_id=?', (command,)).fetchone()
            if row:
                if row['fingerprint'] != fp:
                    raise AcpError('El intento ACP pertenece a otro vínculo')
                return self._ack(row)
            if c.execute('''SELECT 1 FROM acp_executions WHERE session=?
                    AND state IN ('IN_FLIGHT','WRITTEN','OBSERVED','UNCERTAIN')''', (session,)).fetchone():
                raise AcpError('Hay una operación ACP pendiente para esta conversación')
            c.execute("INSERT INTO acp_executions VALUES(?,?,?,?,?,'IN_FLIGHT','{}')",
                      (command, fp, launcher, session, cwd))
            c.commit()
            # No model calls on the bridge request thread. The existing
            # result poller reads the same journal while this turn is running.
            self.active.add(command)
            worker = threading.Thread(target=self._execute, args=(launcher, session, cwd, request, prompt, ready_auxiliary, new_guard, excluded_sessions, permission_handler),
                                      name='aio-acp-turn', daemon=True)
            try:
                worker.start()
            except RuntimeError:
                self.active.discard(command)
                self._save(command, 'PRE_SEND_REJECTED')
            return self._ack(self._row(command))

    def reconcile_unsent_creation(self, launcher, cwd, request):
        """Only a finished creation transport failure can settle a work prompt as unsent.

        Both the legacy and current writer commit the provider session before the
        first prompt write. UNCERTAIN is written after leaving the stdio context.
        Never adopt or delete a provider conversation whose creation reply was lost.
        """
        command = request['command_id']
        fingerprint = hashlib.sha256(canonical([launcher, '', str(Path(cwd).resolve()), request])).hexdigest()
        with self.lock, self.journal.connection() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT * FROM acp_executions WHERE command_id=?', (command,)).fetchone()
            if (not row or command in self.active or row['fingerprint'] != fingerprint
                    or row['session'] != '' or row['launcher'] != launcher or row['cwd'] != str(Path(cwd).resolve())
                    or row['state'] not in ('UNCERTAIN', 'CREATION_UNCONFIRMED_PROMPT_UNSENT')):
                return False
            detail = json.loads(row['result_json'])
            legacy = detail == {'reason': 'Respuesta ACP ausente o fuera del límite'}
            if not legacy and not (isinstance(detail, dict) and detail.get('stage') == 'session_new'
                                   and detail.get('code') in ('acp_timeout', 'acp_eof', 'acp_frame_limit')):
                return False
            if row['state'] == 'UNCERTAIN':
                c.execute("UPDATE acp_executions SET state='CREATION_UNCONFIRMED_PROMPT_UNSENT' WHERE command_id=?",
                          (command,))
                c.commit()
            return True

    def _execute(self, launcher, session, cwd, request, prompt, ready_auxiliary, new_guard, excluded_sessions, permission_handler):
        command = request['command_id']
        stage = 'initialize'
        effect_started = False
        chunks, byte_count, permission_blocked = [], 0, False
        tool_boundary = False
        def on_update(update):
            nonlocal byte_count, permission_blocked, tool_boundary
            kind = update.get('sessionUpdate')
            if kind == 'aio_permission_cancelled':
                permission_blocked = True
            if kind == 'tool_call':
                tool_boundary = True
            if kind != 'agent_message_chunk':
                return
            content = update.get('content')
            if not isinstance(content, dict) or content.get('type') != 'text' or not isinstance(content.get('text'), str):
                raise AcpError('Mensaje final ACP incompatible')
            if tool_boundary:
                chunks.clear()
                tool_boundary = False
            text = content['text']
            byte_count += len(text.encode('utf-8'))
            if byte_count > MAX_REPORT:
                raise AcpError('Respuesta ACP fuera del límite')
            if not chunks:
                self._save(command, 'OBSERVED')
            chunks.append(text)

        try:
            with self.connect(launcher, cwd, session) as client:
                setup = time.monotonic() + WORK_SETUP_TIMEOUT
                if new_guard is not None:
                    client.capabilities(setup)
                    new_guard()
                    # Once creation may have been written, a missing reply is ambiguous.
                    effect_started = True
                    stage = 'session_new'
                    self._save(command, 'IN_FLIGHT', {'stage': stage})
                    # The peer may already be creating the session. Keep its original connection
                    # for the admitted turn, even when the short preflight budget has elapsed.
                    session = client.new_session(cwd, time.monotonic() + TURN_TIMEOUT)
                    with self.journal.connection() as c:
                        c.execute('BEGIN IMMEDIATE')
                        if session in excluded_sessions or c.execute(
                            'SELECT 1 FROM acp_executions WHERE session=?', (session,)
                        ).fetchone():
                            raise AcpError('El proveedor devolvió una sesión ya vinculada')
                        c.execute('UPDATE acp_executions SET session=? WHERE command_id=?', (session, command))
                        c.commit()
                    client.session = session
                else:
                    stage = 'session_setup'
                    client.initialize(cwd, time.monotonic() + RESTORE_IDLE_TIMEOUT)
                if ready_auxiliary is not None:
                    prompt += ready_auxiliary()
                deadline = time.monotonic() + TURN_TIMEOUT
                # From the first possible write onward, no retry can be safe.
                stage = 'prompt_write'
                self._save(command, 'IN_FLIGHT', {'stage': stage})
                effect_started = True
                client.send({'id': 4, 'method': 'session/prompt',
                             'params': {'sessionId': session, 'prompt': [{'type': 'text', 'text': prompt}]}}, deadline)
                stage = 'prompt_result'
                self._save(command, 'WRITTEN', {'stage': stage})
                client.permission_handler = permission_handler
                result = client.result(4, deadline, on_update)
                reason = result.get('stopReason')
                if not isinstance(reason, str) or reason not in TERMINAL:
                    raise AcpError('Estado terminal ACP desconocido')
                report = self._terminal(command, session, reason, ''.join(chunks),
                                        request['payload']['criteria'], permission_blocked,
                                        LAUNCHERS[Path(launcher).name])
                self._save(command, 'TERMINAL', report)
        except (ValueError, OSError, TypeError, AttributeError, RecursionError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
            row = self._row(command)
            if row['state'] != 'TERMINAL':
                detail = {'stage': stage, 'code': 'acp_error'}
                if stage == 'session_setup' and getattr(client, 'setup_method', None) in (
                        'initialize','session/list','session/resume','session/load'):
                    detail['rpc'] = client.setup_method
                if isinstance(exc, AcpError):
                    detail.update(reason=str(exc), code=exc.code)
                else:
                    detail['exception'] = type(exc).__name__
                    if isinstance(exc, OSError) and exc.errno is not None:
                        detail['errno'] = exc.errno
                rejected = stage == 'session_new' and detail['code'] == 'acp_creation_rejected'
                self._save(command, 'UNCERTAIN' if effect_started and not rejected else 'PRE_SEND_REJECTED', detail)
        finally:
            with self.lock:
                self.active.discard(command)

    @staticmethod
    def _result(command, status, phase, summary):
        return {'dispatch_id': command, 'technical_status': status, 'phase': phase, 'summary': summary,
                'acceptance': 'NOT_INFERRED', 'evidence': [], 'cursor': '', 'has_more': False}

    @classmethod
    def _terminal(cls, command, session, reason, text, criteria, permission_blocked, backend):
        # ACP returns Markdown text. Accept a single complete JSON fence
        # while preserving the digest of the original correlated response.
        opening, _, rest = text.strip().partition('\n')
        body, _, closing = rest.rpartition('\n')
        payload = body if opening.rstrip('\r').lower() == '```json' and closing == '```' else text
        try:
            report = parse_execution_report(payload, criteria, completed=reason == 'end_turn')
            report['report_sha256'] = hashlib.sha256(text.encode('utf-8')).hexdigest()
            report['summary'] = export_text(report['summary'])
            report['criteria'] = [{**row, 'evidence': export_text(row['evidence'])} for row in report['criteria']]
        except NativeContractError as exc:
            report = {'declared_outcome': None, 'criteria': [], 'report_error': exc.code,
                      'summary': 'La sesión ACP terminó sin informe final válido'}
        success = (reason == 'end_turn' and report.get('declared_outcome') == 'completed'
                   and report['all_criteria_declared_met'] and not permission_blocked)
        summary = 'La sesión ACP solicitó permisos que el puente no puede conceder' if permission_blocked else report['summary']
        result = cls._result(command, 'succeeded' if success else 'failed', 'validated_acp_report', summary)
        content = canonical({'source': 'acp_agent_report', 'dispatch_id': command, 'session_id': session,
                             'backend': backend, 'stop_reason': reason, 'report': report, 'permission_blocked': permission_blocked,
                             'criteria_verification': 'DECLARED_NOT_INDEPENDENTLY_VERIFIED',
                             'acceptance': 'NOT_REVIEWED'}).decode()
        result['evidence'] = [{'id': 'acp:' + command, 'kind': 'result', 'content': content,
                               'sha256': hashlib.sha256(content.encode()).hexdigest()}]
        return result

    def _ack(self, row):
        command, state = row['command_id'], row['state']
        if state == 'CREATION_UNCONFIRMED_PROMPT_UNSENT':
            return 'BLOCKED', self._result(command, 'failed', 'acp_prompt_unsent',
                                           'El transporte de creación terminó sin enviar el prompt.')
        if state == 'PRE_SEND_REJECTED':
            reason = json.loads(row['result_json']).get('reason', 'Sesión ACP no verificada')
            return 'BLOCKED', self._result(command, 'blocked', 'acp_pre_send_rejected',
                                           f'{reason}. No se envió el prompt')
        if state in ('OBSERVED', 'TERMINAL'):
            return 'DELIVERED', self._result(command, 'running', 'acp_prompt_observed',
                                             'Respuesta de la sesión ACP correlacionada')
        if state != 'UNCERTAIN' and command in self.active:
            return 'DELIVERED', self._result(command, 'unknown', 'acp_dispatch_pending',
                                             'Intento ACP registrado; recepción aún no verificada')
        return 'UNCERTAIN', self._result(command, 'unknown', 'acp_unknown',
                                         'Efecto ACP no verificable; no se reenvía')

    def observe(self, launcher, session, cwd, request, retained):
        command = retained['command_id']
        with self.lock:
            row = self._row(command)
            if not row:
                return self._result(command, 'unknown', 'acp_unknown', 'No consta un efecto ACP verificable'), None
            if (row['launcher'], row['session'], row['cwd']) != (launcher, session, str(Path(cwd).resolve())):
                raise AcpError('El vínculo ACP cambió; conserva el intento')
            if row['state'] == 'TERMINAL':
                return json.loads(row['result_json']), 'RECONCILED'
            if row['state'] == 'PRE_SEND_REJECTED':
                result = self._ack(row)[1]
                result['technical_status'] = 'failed'
                body = canonical({'source': 'acp_preflight', 'dispatch_id': command, 'session_id': session,
                                  'backend': LAUNCHERS[Path(launcher).name], 'prompt_sent': False,
                                  'acceptance': 'NOT_REVIEWED'}).decode()
                result['evidence'] = [{'id': 'acp:' + command, 'kind': 'result', 'content': body,
                                       'sha256': hashlib.sha256(body.encode()).hexdigest()}]
                return result, 'RECONCILED'
            if command not in self.active:
                return self._result(command, 'unknown', 'acp_unknown',
                                    'La conexión ACP se perdió; no se repite el prompt'), None
            return self._ack(row)[1], None
