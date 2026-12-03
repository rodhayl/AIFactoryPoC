"""Passive return channel. No worker, model call, prompt, queue or acceptance action.

Only explicitly configured bindings are readable. Source cursor and an event batch
commit together in the existing SQLite store; GETs read retained data only.
"""
from __future__ import annotations

import base64
from dataclasses import asdict, dataclass
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import socket
import struct
import sys
import subprocess
import time
from urllib.parse import urlsplit

from .control import canonical, _pairs, _invalid_constant
from .control_delivery import repository_path

MAX_BYTES = 1_000_000
MAX_TEXT = 64_000
CODEX_READ_TIMEOUT_S = 12
CODEX_CONNECT_TIMEOUT_S = 5
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class InboundError(ValueError):
    """Safe diagnostic only. Never include source text, credentials or RPC errors."""


class CodexConnectionError(InboundError):
    """Bounded transport classification, without path or original error text."""
    def __init__(self, *, access=False, diagnostic=None):
        self.code = 'native_access_unavailable' if access else 'native_transport_unavailable'
        self.diagnostic = bounded_transport_diagnostic(diagnostic)
        super().__init__('Codex Unix no disponible o sin acceso; no se inicia ni modifica el servidor')


_TRANSPORT_STAGES = frozenset(('unknown', 'unix_path', 'unix_socket', 'unix_connect',
    'unix_peer', 'unix_recheck', 'tcp_connect', 'websocket_handshake', 'session_close',
    'initialize', 'thread/read', 'thread/turns/list', 'thread/items/list', 'turn/start'))
_TRANSPORT_CAUSES = frozenset(('unknown', 'access_denied', 'not_found',
    'connection_refused', 'timeout', 'connection_reset', 'broken_pipe', 'os_error', 'websocket',
    'local_frame_too_large'))


def bounded_transport_diagnostic(value):
    """Fixed vocabulary only: no exception text, URL, path, payload or traceback."""
    if not isinstance(value, dict):
        value = {}
    stage, cause, number = value.get('stage'), value.get('cause'), value.get('errno')
    return {'stage': stage if isinstance(stage, str) and stage in _TRANSPORT_STAGES else 'unknown',
            'cause': cause if isinstance(cause, str) and cause in _TRANSPORT_CAUSES else 'unknown',
            'errno': number if type(number) is int and number in errno.errorcode else None}


def transport_failure(exc, stage, *, websocket=False):
    """Classify fixed types; never inspect text/args or traverse cause chains."""
    number = exc.errno if isinstance(exc, OSError) else None
    cause = {errno.EPERM:'access_denied', errno.EACCES:'access_denied',
             errno.ENOENT:'not_found', errno.ECONNREFUSED:'connection_refused',
             errno.ETIMEDOUT:'timeout', errno.ECONNRESET:'connection_reset',
             errno.EPIPE:'broken_pipe'}.get(number)
    if cause is None:
        cause = ('timeout' if isinstance(exc, TimeoutError) else 'os_error'
                 if isinstance(exc, OSError) else 'websocket' if websocket else 'unknown')
    if websocket:
        from websockets.exceptions import ConnectionClosed, PayloadTooBig
        # A local 1009 also occurs for TooManyFragments below the byte cap.
        # Require the immediate typed parser cause as well; never inspect its
        # text or traverse chains. A peer's 1009 alone never permits recovery.
        if (isinstance(exc, ConnectionClosed) and exc.sent is not None
                and exc.sent.code == 1009
                and (exc.rcvd is None or exc.rcvd_then_sent is False)
                and isinstance(exc.__cause__, PayloadTooBig)):
            cause = 'local_frame_too_large'
    return bounded_transport_diagnostic({'stage':stage, 'cause':cause, 'errno':number})


def transport_diagnostic_text(value):
    value = bounded_transport_diagnostic(value)
    if value == {'stage':'unknown', 'cause':'unknown', 'errno':None}:
        return ''
    return ' [stage={stage};cause={cause};errno={errno}]'.format(
        **{**value, 'errno':value['errno'] if value['errno'] is not None else 'unknown'})


class InboundRefreshConflict(InboundError):
    """The retained source or its binding changed after the operator saw it."""


class InboundSettingsConflict(InboundError):
    """The settings form no longer matches this configured source."""


def require(condition, message="Fuente incompatible o identidad no verificada; no se avanza el cursor"):
    if not condition:
        raise InboundError(message)


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def decode(raw):
    require(len(raw) <= MAX_BYTES, "La fuente supera el límite de lectura; no se avanza el cursor")
    return json.loads(raw, object_pairs_hook=_pairs, parse_constant=_invalid_constant)


def scrub(text):
    """Defense in depth, before retention. Not a general-purpose DLP guarantee."""
    require(isinstance(text, str) and len(text.encode()) <= MAX_TEXT,
            "Texto ausente o demasiado grande; no se avanza el cursor")
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(r'(?i)(["\']?(?:[A-Za-z_]*(?:api_key|access_token|refresh_token|client_secret|password|secret|token))["\']?\s*[:=]\s*)(?:"[^"\n]*"|\'[^\'\n]*\'|[^\s,;]+)', r'\1[REDACTADO]', text)
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|$)", "[REDACTADO]", text)
    text = re.sub(r"\b(?:sk-(?:proj-)?|gh[pousr]_)[A-Za-z0-9_-]{16,}", "[REDACTADO]", text)
    text = re.sub(r"(?i)\b(authorization\s*[:=]\s*(?:bearer\s+)?|(?:api[_-]?key|password|secret|token)\s*[:=]\s*)[^\s,;]+", r"\1[REDACTADO]", text)
    text = re.sub(r"(https?://)[^\s/@]+:[^\s/@]+@", r"\1[REDACTADO]@", text)
    return text


@dataclass(frozen=True)
class Source:
    id: str
    project_id: str
    agent_id: str
    assignment_id: str
    kind: str
    enabled: bool = False
    refresh_interval_s: int = 60
    # Source identity is operator configuration, never inferred from a name/path.
    herdr_name: str = ""
    pane_id: str = ""
    terminal_id: str = ""
    workspace_id: str = ""
    thread_id: str = ""
    endpoint: str = ""
    ref: str = ""
    receipt_path: str = ""
    state_path: str = ""
    expected_source: str = ""
    receipt_schema: str = ""
    expected_event_id: str = ""

    def key(self, cfg):
        binding = {k:v for k,v in asdict(self).items() if k not in ("enabled","refresh_interval_s")}
        # Preserve 8f728cc source keys, retained events and cursors for all existing
        # configurations. An explicit native schema is equivalent to the default.
        if binding['receipt_schema'] in ('', 'aiorchestrator-return/1'):
            binding.pop('receipt_schema')
        if not binding['expected_event_id']:
            binding.pop('expected_event_id')
        return digest({"binding": binding, "project_path": str(cfg.projects[self.project_id].path),
                       "herdr_socket": cfg.herdr_socket if self.kind == "herdr" else None})


def parse_source(raw, projects):
    require(isinstance(raw, dict) and not set(raw) - set(Source.__dataclass_fields__), "Fuente de retorno: campos desconocidos")
    for key in ("id", "project_id", "agent_id", "assignment_id"):
        require(isinstance(raw.get(key), str) and ID.fullmatch(raw[key]), "Fuente de retorno: identificador inválido")
    require(raw['project_id'] in projects, "Fuente de retorno: proyecto desconocido")
    require(type(raw.get('enabled', False)) is bool, "Fuente de retorno: enabled debe ser booleano")
    require(raw.get('kind') in ('herdr', 'git', 'codex', 'bridge'), "Fuente de retorno: tipo desconocido")
    for key, value in raw.items():
        require(key in ('enabled','refresh_interval_s') or isinstance(value, str), "Fuente de retorno: valor inválido")
    require(type(raw.get("refresh_interval_s",60)) is int and 30 <= raw.get("refresh_interval_s",60) <= 3600,
            "Fuente de retorno: intervalo entre 30 y 3600 segundos")
    source = Source(**raw)
    if source.kind == 'herdr':
        for field in ('herdr_name', 'pane_id', 'terminal_id', 'workspace_id'):
            require(ID.fullmatch(getattr(source, field)), "Herdr requiere nombre, pane, terminal y workspace explícitos")
    elif source.kind == 'codex':
        require(ID.fullmatch(source.thread_id), "Codex requiere thread_id explícito")
        codex_endpoint(source.endpoint)
    elif source.kind == 'git':
        require(repository_path(source.receipt_path), "Recibo Git: ruta inválida")
        require(source.ref.startswith(('refs/heads/', 'refs/remotes/')) and
                re.fullmatch(r'[A-Za-z0-9_./-]+', source.ref) and
                not any(p in ('', '.', '..') or p.endswith('.lock') for p in source.ref.split('/')),
                "Recibo Git: fija una ref local completa")
        require(source.receipt_schema in ('', 'aiorchestrator-return/1'), "Recibo Git: esquema no admitido")
    else:
        require(isinstance(source.state_path,str) and bool(source.state_path) and '\\' not in source.state_path
                and all(p not in ('','.','..') for p in source.state_path.lstrip('/').split('/'))
                and all(ord(c) >= 32 for c in source.state_path),
                "Puente: ruta explícita inválida")
        require(source.expected_source and ID.fullmatch(source.thread_id), "Puente: fija source y thread_id existentes")
    # Do not silently accept unused identity fields from another adapter.
    common = {'id','project_id','agent_id','assignment_id','kind','enabled','refresh_interval_s'}
    extra = {'herdr': {'herdr_name','pane_id','terminal_id','workspace_id'},
             'codex': {'thread_id','endpoint'}, 'git': {'ref','receipt_path','receipt_schema'},
             'bridge': {'state_path','expected_source','thread_id'}}[source.kind]
    require(not set(raw) - common - extra, "Fuente: opciones incompatibles con su tipo")
    return source





def event(eid, kind, phase, text, *, source_at=None, origin=None):
    require(isinstance(eid, str) and 0 < len(eid) <= 512)
    require(source_at is None or isinstance(source_at, str) and len(source_at) <= 64)
    # The revision hashes only the retained whitelist, not raw tool/secret content.
    value = dict(source_event_id=eid, kind=kind, phase=phase, text=scrub(text),
                 source_at=source_at, origin=origin or {})
    semantic = {**value, 'origin':{k:v for k,v in value['origin'].items() if k not in ('commit','blob')}}
    value['revision'] = digest(semantic)
    return value


def git_read(project, source):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1')
    def git(*args):
        try:
            p = subprocess.run(['git','--no-lazy-fetch','--literal-pathspecs','-C',str(project.path),*args],
                               capture_output=True, timeout=10, env=env)
        except (OSError, subprocess.TimeoutExpired):
            raise InboundError("Git local no disponible; no se consulta la red") from None
        require(p.returncode == 0, "No se pudo leer el recibo de la ref local configurada")
        return p.stdout
    commit = git('rev-parse','--verify', source.ref + '^{commit}').decode().strip()
    require(OID.fullmatch(commit))
    entry = git('ls-tree','-z',commit,'--',source.receipt_path).split(b'\0')
    require(len(entry) == 2 and not entry[1] and b'\t' in entry[0])
    meta, path = entry[0].split(b'\t',1)
    fields = meta.split()
    require(len(fields) == 3 and fields[:2] == [b'100644',b'blob'] and path == source.receipt_path.encode())
    blob = fields[2].decode()
    size = int(git('cat-file','-s',blob))
    require(size <= MAX_BYTES, "Recibo Git demasiado grande")
    raw = decode(git('cat-file','blob',blob))
    origin = {'commit':commit,'blob':blob,'path':source.receipt_path,'verification':'reported_only'}
    require(source.receipt_schema in ('', 'aiorchestrator-return/1'), "Recibo Git: esquema no admitido")
    require(isinstance(raw, dict) and set(raw) == {'schema','project_id','agent_id','assignment_id','events'}
            and raw['schema'] == 'aiorchestrator-return/1')
    for field in ('project_id','agent_id','assignment_id'):
        require(raw[field] == getattr(source, field), "Recibo de otro proyecto, agente o encargo")
    require(isinstance(raw['events'],list) and len(raw['events']) <= 1000)
    rows, ids = [], set()
    for e in raw['events']:
        require(isinstance(e,dict) and set(e) <= {'id','phase','text','at'} and
                isinstance(e.get('id'),str) and ID.fullmatch(e['id']) and e['id'] not in ids)
        require(e.get('phase') in ('received','progress','completed','blocked'))
        ids.add(e['id'])
        # Git text remains a reported receipt, never masquerades as a native message.
        rows.append(event(e['id'],'receipt',e['phase'],e.get('text'),source_at=e.get('at'),
                          origin=origin))
    return rows, {'commit':commit,'blob':blob}, False


def retained_file(root, relative):
    """Walk each configured component without following any symlink or FIFO."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parts = relative.split('/')
        for part in parts[:-1]:
            new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = new
        filefd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(filefd,'rb') as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            return decode(stream.read(MAX_BYTES + 1))
    finally:
        os.close(fd)


def bridge_read(project, source):
    path = Path(source.state_path)
    raw = retained_file(Path('/') if path.is_absolute() else project.path, source.state_path.lstrip('/'))
    require(isinstance(raw,dict) and set(raw) == {'data','sha256'})
    data = raw['data']
    require(isinstance(data,dict) and raw['sha256'] == digest(data) and
            data.get('schema') == 'control-event-bridge/1' and
            data.get('source') == source.expected_source and data.get('thread_uuid') == source.thread_id and
            isinstance(data.get('events'),dict) and len(data['events']) <= 1000)
    from .delivery_cards import enrich, retained_snapshots
    snapshots = retained_snapshots(project, source)
    rows = []
    for eid, e in data['events'].items():
        require(isinstance(e,dict) and re.fullmatch('[0-9a-f]{64}',eid) and e.get('id') == eid
                and e.get('thread_uuid') == source.thread_id and OID.fullmatch(e.get('commit',''))
                and re.fullmatch('[0-9a-f]{64}',e.get('control_sha256','')))
        phase = e.get('status')
        require(phase in ('EVENT_RETAINED','QUEUE_ATTEMPTED','QUEUE_CALL_RETURNED','QUEUE_UNCERTAIN'))
        rows.append(event(eid,'bridge',phase,'Notificación del puente existente; recepción y ejecución no verificadas.',
                          source_at=e.get('observed_at'), origin=enrich(e, snapshots)))
    return rows, {'cursor':data.get('cursor')}, False


def codex_endpoint(endpoint):
    """Validate without filesystem access. No inferred home, URL decoding or DNS."""
    require(isinstance(endpoint, str) and 0 < len(endpoint) <= 4096 and
            all(ord(c) >= 33 and ord(c) != 127 for c in endpoint),
            "Codex requiere un endpoint explícito sin espacios ni caracteres de control")
    if endpoint.startswith('unix://'):
        path = endpoint[len('unix://'):]
        require(path.startswith('/') and not any(c in path for c in ('%', '?', '#', '\\')) and
                all(part not in ('', '.', '..') for part in path[1:].split('/')),
                "Codex Unix requiere unix:///ruta/absoluta explícita, sin escapes ni opciones")
        # The HTTP URI is only a handshake Host/path over the preconnected socket.
        return 'ws://localhost/', path
    try:
        url = urlsplit(endpoint)
        valid = (url.scheme == 'ws' and url.hostname in ('127.0.0.1', '::1') and
                 url.port is not None and 0 < url.port <= 65535 and
                 not url.username and not url.password and not url.query and
                 not url.fragment and url.path in ('', '/'))
    except ValueError:
        valid = False
    require(valid, "Codex requiere WebSocket loopback literal o Unix explícito, sin credenciales ni redirecciones")
    return endpoint, None


class CodexUnixPolicyError(InboundError):
    """Fixed path-policy invariant; never carries the offending private path."""
    def __init__(self, message, reason):
        self.reason = reason
        super().__init__(message)


def _unix_require(value, reason, message):
    if not value:
        raise CodexUnixPolicyError(message, reason)


def verified_unix_socket_path(path):
    """Resolve only this configured path, including Codex's protected alias.

    Codex advertises a symlink to its physical socket. Check every traversed
    directory and alias, not only Path.resolve()'s final destination. Nothing is
    created, repaired, chmod'ed or scanned. The connected peer is checked too.
    """
    uid = os.geteuid()
    pending, current, links = path[1:].split('/'), Path('/'), 0
    while pending:
        info = current.lstat()
        message = "Codex Unix: directorio no protegido; no se cambian permisos"
        _unix_require(stat.S_ISDIR(info.st_mode), 'unix_directory_type', message)
        _unix_require(info.st_uid in (0, uid), 'unix_directory_owner', message)
        _unix_require(not info.st_mode & 0o022 or bool(info.st_mode & stat.S_ISVTX),
                      'unix_directory_mode', message)
        part = pending.pop(0)
        if part in ('', '.'):
            continue
        if part == '..':
            current = current.parent
            continue
        candidate = current / part
        info = candidate.lstat()
        if stat.S_ISLNK(info.st_mode):
            links += 1
            message = "Codex Unix: alias no verificado o demasiados enlaces"
            _unix_require(links <= 8, 'unix_alias_limit', message)
            _unix_require(info.st_uid in (0, uid), 'unix_alias_owner', message)
            target = os.readlink(candidate)
            _unix_require(len(target) <= 4096 and target and
                    all(ord(c) >= 32 and ord(c) != 127 for c in target),
                    'unix_alias_target', "Codex Unix: alias inválido")
            pending = target.split('/') + pending
            _unix_require(len(pending) <= 256, 'unix_path_budget', "Codex Unix: ruta demasiado compleja")
            if target.startswith('/'):
                current = Path('/')
        else:
            current = candidate
    info = current.lstat()
    message = "Codex Unix: se requiere un socket privado del mismo usuario del servicio"
    _unix_require(stat.S_ISSOCK(info.st_mode), 'unix_socket_type', message)
    _unix_require(info.st_uid == uid, 'unix_socket_owner', message)
    _unix_require(not info.st_mode & 0o077, 'unix_socket_mode', message)
    _unix_require(len(os.fsencode(current)) < 108, 'unix_path_length', "Codex Unix: ruta física demasiado larga")
    return str(current), (info.st_dev, info.st_ino)


def codex_unix_connection(path, timeout):
    require(sys.platform.startswith('linux') and hasattr(socket, 'AF_UNIX') and
            hasattr(socket, 'SO_PEERCRED'), "Codex Unix requiere Linux con verificación de usuario del socket")
    stage = 'unix_path'
    try:
        physical, identity = verified_unix_socket_path(path)
        stage = 'unix_socket'
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            stage = 'unix_connect'
            sock.settimeout(timeout)
            sock.connect(physical)
            stage = 'unix_peer'
            _, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            require(uid == os.geteuid(), "Codex Unix: el servidor pertenece a otro usuario")
            stage = 'unix_recheck'
            require(verified_unix_socket_path(path) == (physical, identity),
                    "Codex Unix: el socket cambió durante la conexión; no se envían solicitudes")
            return sock
        except BaseException:
            sock.close()
            raise
    except OSError as exc:
        raise CodexConnectionError(access=exc.errno in (1, 13),
                                   diagnostic=transport_failure(exc, stage)) from None


class _CodexPageTooLarge(Exception):
    """Internal retry signal. Never carries a payload, endpoint or RPC error."""
    def __init__(self, lane, part):
        self.lane, self.part = lane, part


class CodexReader:
    """Bounded official read-only RPC over an existing local WebSocket.

    Page limits count records, not bytes. Oversized pages retry the SAME opaque
    position with fewer records; an oversized turn uses optional item pagination.
    The hard transport/JSON limit never changes. No start/resume or prompts.
    """
    def __init__(self, connector=None):
        self.connector = connector

    def read(self, source, checkpoint):
        deadline = time.monotonic() + CODEX_READ_TIMEOUT_S
        saved = checkpoint.get('paging', {})
        require(isinstance(saved, dict) and not set(saved) - {'history', 'latest'})
        plans = {}
        for lane in ('history', 'latest'):
            plan = dict(saved.get(lane, {}))
            require(not set(plan) - {'limit', 'item_limit', 'item_mode', 'scan'})
            plan.setdefault('limit', 50)
            plan.setdefault('item_limit', 50)
            plan.setdefault('item_mode', False)
            require(all(type(plan[k]) is int and 1 <= plan[k] <= 50 for k in ('limit', 'item_limit'))
                    and type(plan['item_mode']) is bool)
            plans[lane] = plan
        # At most 6 size reductions plus one item-mode switch per lane, then
        # another 5 reductions for item pages. All share one wall-clock budget.
        for _ in range(25):
            require(time.monotonic() < deadline, 'Codex agotó el plazo de lectura; no se avanza el cursor')
            try:
                return self._read_once(source, checkpoint, plans, deadline)
            except _CodexPageTooLarge as exc:
                plan = plans[exc.lane]
                field = 'item_limit' if exc.part == 'items' else 'limit'
                if exc.part == 'metadata':
                    raise InboundError('Metadatos Codex superiores a 1 MB; no se avanza el cursor') from None
                if plan[field] > 1:
                    plan[field] = max(1, plan[field] // 2)
                elif exc.part == 'turns':
                    plan['item_mode'] = True
                else:
                    raise InboundError('Un ítem Codex supera 1 MB incluso con limit=1; no se trunca ni se avanza el cursor') from None
        raise InboundError('Codex agotó los reintentos acotados de paginación; no se avanza el cursor')

    def _read_once(self, source, checkpoint, plans, deadline):
        from websockets.sync.client import connect
        from websockets.exceptions import ConnectionClosed, PayloadTooBig
        connector = self.connector or connect
        # Each size retry gets a fresh verified local socket. Never follow a
        # redirect, use a proxy, or retry unrelated network/protocol failures.
        uri, unix_path = codex_endpoint(source.endpoint)
        sock = None
        try:
            remaining = deadline - time.monotonic()
            require(remaining > 0, 'Codex agotó el plazo de conexión')
            if self.connector is None:
                timeout = min(CODEX_CONNECT_TIMEOUT_S, remaining)
                if unix_path is not None:
                    sock = codex_unix_connection(unix_path, timeout)
                else:
                    url = urlsplit(uri)
                    sock = socket.create_connection((url.hostname, url.port), timeout=timeout)
            remaining = deadline - time.monotonic()
            require(remaining > 0, 'Codex agotó el plazo de conexión')
            with connector(uri, sock=sock, proxy=None,
                           open_timeout=min(CODEX_CONNECT_TIMEOUT_S, remaining),
                           close_timeout=min(1, remaining), max_size=MAX_BYTES, max_queue=4,
                           compression=None, ping_interval=None, legacy=True) as ws:
                counter = 0
                def rpc(method, params, *, lane=None, part=None):
                    nonlocal counter
                    require(method in ('initialize', 'thread/read', 'thread/turns/list', 'thread/items/list'))
                    counter += 1
                    ws.send(json.dumps({'id':counter, 'method':method, 'params':params}))
                    for _ in range(100):
                        remaining = deadline - time.monotonic()
                        require(remaining > 0, 'Codex agotó el plazo de lectura')
                        try:
                            payload = ws.recv(timeout=remaining)
                        except ConnectionClosed as exc:
                            # Verified against websockets 17.4: local parser
                            # overflow is chained as PayloadTooBig. A server's
                            # arbitrary 1009/close is NOT evidence for a retry.
                            if lane and isinstance(exc.__cause__, PayloadTooBig):
                                raise _CodexPageTooLarge(lane, part) from None
                            raise
                        require(isinstance(payload, str), 'Codex devolvió un mensaje que no es texto JSON')
                        if len(payload.encode('utf-8')) > MAX_BYTES:
                            if lane:
                                raise _CodexPageTooLarge(lane, part)
                            raise InboundError('Metadatos Codex superiores a 1 MB; no se avanza el cursor')
                        reply = decode(payload)
                        require(isinstance(reply, dict))
                        if type(reply.get('id')) is int and reply['id'] == counter:
                            require('method' not in reply, 'Codex devolvió una solicitud inesperada; no se responde')
                            require('error' not in reply and isinstance(reply.get('result'), dict),
                                    ('Codex no admite paginación de ítems en este servidor o almacén; no se avanza el cursor'
                                     if method == 'thread/items/list' else
                                     'Codex no admite esta lectura; verifica versión y capacidades del servidor existente'))
                            return reply['result']
                        require('id' not in reply, 'Codex devolvió una solicitud inesperada; no se responde ni se conceden permisos')
                    raise InboundError('Demasiadas notificaciones de Codex durante la lectura')

                def page_data(page, limit, cursor):
                    data, after = page.get('data'), page.get('nextCursor')
                    require('nextCursor' in page and isinstance(data, list) and len(data) <= limit
                            and (after is None or isinstance(after, str) and 0 < len(after) <= 8192))
                    require(not after or after != cursor, 'Codex repitió el cursor; no se avanza')
                    require(not after or data, 'Codex devolvió una página vacía con continuación; no se avanza')
                    return data, after

                def read_lane(lane, cursor, direction):
                    plan = plans[lane]
                    items_mode = plan['item_mode']
                    limit = 1 if items_mode else plan['limit']
                    params = {'threadId':source.thread_id, 'sortDirection':direction,
                              'itemsView':'notLoaded' if items_mode else 'full', 'limit':limit}
                    if cursor:
                        params['cursor'] = cursor
                    page = rpc('thread/turns/list', params, lane=lane,
                               part='metadata' if items_mode else 'turns')
                    turns, after = page_data(page, limit, cursor)
                    if not items_mode:
                        rows, active = codex_events(turns if direction == 'asc' else list(reversed(turns)), source)
                        return rows, after, active, None
                    if not turns:
                        require(not plan.get('scan'), 'Codex perdió el turno paginado; no se avanza el cursor')
                        return [], after, False, None
                    turn = turns[0]
                    require(isinstance(turn, dict))
                    # Validate turn identity/status even though items aren't loaded.
                    _, active = codex_events([{**turn, 'items':[]}], source)
                    scan = plan.get('scan')
                    item_cursor = None
                    if scan:
                        require(isinstance(scan, dict) and set(scan) == {'turn', 'status', 'cursor'})
                        if lane == 'history':
                            require(scan['turn'] == turn['id'], 'Codex cambió el turno paginado; no se avanza el cursor')
                        if scan['turn'] == turn['id'] and scan['status'] == turn['status']:
                            item_cursor = scan['cursor']
                            require(isinstance(item_cursor, str) and 0 < len(item_cursor) <= 8192)
                    # An active->completed transition restarts its scan, so earlier
                    # item revisions are re-observed before advancing the turn.
                    params = {'threadId':source.thread_id, 'turnId':turn['id'],
                              'sortDirection':direction, 'limit':plan['item_limit']}
                    if item_cursor:
                        params['cursor'] = item_cursor
                    entries, item_after = page_data(rpc('thread/items/list', params, lane=lane, part='items'),
                                                    plan['item_limit'], item_cursor)
                    require(all(isinstance(e, dict) and e.get('turnId') == turn['id'] and
                                isinstance(e.get('item'), dict) for e in entries),
                            'Codex devolvió ítems de otro turno; no se avanza el cursor')
                    ordered = entries if direction == 'asc' else list(reversed(entries))
                    rows, _ = codex_events([{**turn, 'items':[e['item'] for e in ordered]}], source)
                    scan = {'turn':turn['id'], 'status':turn['status'], 'cursor':item_after} if item_after else None
                    return rows, after, active, scan

                rpc('initialize', {'clientInfo':{'name':'aiorchestrator_readonly','version':'0.1.0'},
                                   'capabilities':{'experimentalApi':True}})
                ws.send(json.dumps({'method':'initialized'}))
                meta = rpc('thread/read', {'threadId':source.thread_id})
                require(isinstance(meta.get('thread'), dict) and meta['thread'].get('id') == source.thread_id,
                        'Codex devolvió otra conversación; no se guarda su contenido')
                cursor = checkpoint.get('cursor')
                require(cursor is None or isinstance(cursor, str) and 0 < len(cursor) <= 8192)
                rows, next_cursor, active, scan = read_lane('history', cursor, 'asc')
                latest_scan = None
                observed_active = active
                if next_cursor or active or scan:
                    latest_rows, _, latest_active, latest_scan = read_lane('latest', None, 'desc')
                    observed_active = latest_active
                    rows.extend(latest_rows)
                new = next_cursor if next_cursor and not active and not scan else cursor
                after = {'cursor':new, 'activity': {'phase': 'working' if observed_active else 'idle'}}
                saved = {}
                for lane, pending in (('history', scan), ('latest', latest_scan)):
                    plan = plans[lane]
                    values = {k:v for k,v in plan.items() if k != 'scan' and
                              v != {'limit':50, 'item_limit':50, 'item_mode':False}[k]}
                    if pending:
                        values['scan'] = pending
                    if values:
                        saved[lane] = values
                if saved:
                    after['paging'] = saved
                # Events and both lane checkpoints are committed atomically by
                # Inbox. A failed attempt never publishes a partial cursor/batch.
                return rows, after, bool(scan or latest_scan or next_cursor and not active)
        finally:
            if sock is not None:
                sock.close()


def codex_events(turns, source):
    rows, ids, active = [], set(), False
    for turn in turns:
        require(isinstance(turn,dict) and isinstance(turn.get('id'),str) and ID.fullmatch(turn['id']))
        status = turn.get('status')
        require(status in ('completed','interrupted','failed','inProgress'))
        active = active or status == 'inProgress'
        require(isinstance(turn.get('items'),list) and len(turn['items']) <= 5000)
        for item in turn['items']:
            require(isinstance(item,dict) and isinstance(item.get('type'),str))
            if item['type'] != 'agentMessage':
                continue  # no user prompts, reasoning, tool args, logs or credentials metadata
            require(isinstance(item.get('id'),str) and ID.fullmatch(item['id']))
            eid = turn['id'] + ':' + item['id']
            require(eid not in ids)
            ids.add(eid)
            phase = item.get('phase') or 'unspecified'
            require(phase in ('commentary','partial_answer','final_answer','unspecified'))
            rows.append(event(eid,'message',phase,item.get('text'),origin={'thread_id':source.thread_id,
                              'turn_id':turn['id'],'item_id':item['id'],'turn_status':status}))
    return rows, active



class Inbox:
    def __init__(self, db, cfg, herdr, *, codex=None, clock=time.time):
        self.db, self.cfg, self.herdr = db, cfg, herdr
        self.codex, self.clock = codex or CodexReader(), clock

    def _read(self, source, checkpoint):
        project = self.cfg.projects[source.project_id]
        if source.kind == 'git':
            return git_read(project, source)
        if source.kind == 'bridge':
            return bridge_read(project, source)
        if source.kind == 'codex':
            return self.codex.read(source, checkpoint)
        deadline = time.monotonic() + CODEX_READ_TIMEOUT_S
        def remaining():
            left = deadline - time.monotonic()
            require(left > 0, "Herdr agotó el plazo de lectura")
            return left
        def identity():
            info = self.herdr.agent_get(source.herdr_name, timeout=remaining())
            require(isinstance(info,dict) and all(info.get(k) == getattr(source,k)
                    for k in ('pane_id','terminal_id','workspace_id')),
                    "Identidad Herdr cambiada o ausente; no se conserva la captura")
        identity()
        text = self.herdr.agent_read_visible(source.herdr_name, timeout=remaining())
        identity()
        row = event('viewport','capture','snapshot',text, origin={'pane_id':source.pane_id,
                    'terminal_id':source.terminal_id,'workspace_id':source.workspace_id})
        return [row], {}, False

    def _interval_settings(self, source, c):
        """A local override is bound to identity, never just a reusable source id.

        Use the existing settings table, so no destructive schema migration or
        TOML rewrite is needed. The revision is separate from the read cursor:
        a frequency change must not discard a valid in-flight observation.
        """
        key = source.key(self.cfg)
        row = c.execute("SELECT value FROM settings WHERE key=?", ('inbound.interval.' + key,)).fetchone()
        value, revision = None, 0
        if row:
            try:
                stored = json.loads(row['value'])
                require(isinstance(stored, dict) and set(stored) == {'interval', 'revision'})
                value, revision = stored['interval'], stored['revision']
                require(type(revision) is int and revision > 0)
                require(value is None or type(value) is int and 30 <= value <= 3600)
            except (ValueError, TypeError):
                raise InboundError("Configuración local de frecuencia inválida; no se consulta la fuente") from None
        require(type(source.refresh_interval_s) is int and 30 <= source.refresh_interval_s <= 3600,
                "Fuente de retorno: intervalo entre 30 y 3600 segundos")
        return {
            'refresh_interval_s': source.refresh_interval_s if value is None else value,
            'configured_refresh_interval_s': source.refresh_interval_s,
            'interval_origin': 'toml' if value is None else 'local',
            'interval_revision': digest({'key': key, 'revision': revision, 'enabled': source.enabled,
                                         'configured_interval': source.refresh_interval_s}),
        }, revision

    @staticmethod
    def _failure_count(c, key):
        # Separate from the user's inbound.interval.* preference and from the
        # cursor. Same canonical SQLite transaction, no schema or extra ledger.
        row = c.execute('SELECT value FROM settings WHERE key=?', ('inbound.failures.' + key,)).fetchone()
        if row is None:
            return 0
        try:
            count = int(row['value'])
            require(count >= 0)
            return count
        except (ValueError, TypeError):
            raise InboundError('Estado de recuperación inválido; se conserva sin reiniciarlo') from None

    @staticmethod
    def _next_refresh(row):
        if row is None:
            return 0
        value = row['next_refresh_at']
        try:
            require(type(value) in (int, float) and math.isfinite(value))
            # Match the native timestamp representation used by the existing UI,
            # not an arbitrary operational timeout or an invented replacement date.
            time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(value))
        except (ValueError, TypeError, OverflowError, OSError):
            raise InboundError('Próximo intento conservado inválido; concilia el original sin reiniciarlo') from None
        return value

    @staticmethod
    def _checkpoint(row):
        if row is None:
            return {}
        try:
            value = json.loads(row['checkpoint'], object_pairs_hook=_pairs, parse_constant=_invalid_constant)
            require(isinstance(value, dict))
            return value
        except (ValueError, TypeError):
            raise InboundError('Cursor conservado inválido; concilia el original sin reiniciarlo') from None

    def _refresh_revision(self, source, row, settings, failures):
        # Covers failures as well as successful observations: failures deliberately
        # do not advance the cursor/version. This is a form guard, not a new owner.
        return digest({'binding': source.key(self.cfg), 'enabled': source.enabled,
                       'retained': dict(row) if row else None,
                       'interval': settings['interval_revision'], 'failures': failures})

    def _source_view(self, source):
        key = source.key(self.cfg)
        c = self.db.conn()
        row = c.execute('SELECT * FROM inbound_sources WHERE source_key=?', (key,)).fetchone()
        status = ({k: row[k] for k in ('status', 'error', 'refreshed_at', 'next_refresh_at')} if row else
                  {'status': 'NOT_READ' if source.enabled else 'DISABLED', 'error': None,
                   'refreshed_at': None, 'next_refresh_at': None})
        status['next_refresh_at'] = None  # never render/export malformed retained values
        invalid, failures, revision = None, None, None
        settings = {'refresh_interval_s': source.refresh_interval_s,
                    'configured_refresh_interval_s': source.refresh_interval_s,
                    'interval_origin': 'unverified', 'interval_revision': None}
        try:
            settings, _ = self._interval_settings(source, c)
            failures = self._failure_count(c, key)
            self._checkpoint(row)
            status['next_refresh_at'] = self._next_refresh(row) if row else None
            revision = self._refresh_revision(source, row, settings, failures)
        except InboundError as exc:
            invalid = str(exc)
        identities = {
            'herdr': ('herdr_name', 'pane_id', 'terminal_id', 'workspace_id'),
            'codex': ('endpoint', 'thread_id'),
            'git': ('ref', 'receipt_path', 'receipt_schema', 'expected_source', 'thread_id', 'expected_event_id'),
            'bridge': ('state_path', 'expected_source', 'thread_id'),
        }
        identity = {k: getattr(source, k) for k in identities[source.kind] if getattr(source, k)}
        identity['project_path'] = str(self.cfg.projects[source.project_id].path)
        if source.kind == 'herdr':
            identity['herdr_socket'] = self.cfg.herdr_socket
        checks = {
            'herdr': 'Contrasta nombre, pane, terminal y workspace con Herdr en el socket configurado; el nombre solo no identifica el destino.',
            'codex': 'Contrasta endpoint existente y thread_id exactos con su propietario; no inicies ni reanudes un hilo para reparar la lectura.',
            'git': 'Contrasta ref local, ruta, esquema e identidad del recibo con su productor; esta lectura no actualiza la ref ni hace fetch.',
            'bridge': 'Contrasta ruta del estado, origen e hilo con el propietario del puente; conserva ledger, cursor, intentos y STOP.',
        }
        if invalid:
            code, action = 'LOCAL_STATE_INVALID', 'Conserva una copia consistente y concilia el ajuste o cursor original en Linux; no borres la fila ni fuerces valores por defecto.'
        elif not source.enabled:
            code, action = 'DISABLED', 'La fuente sigue desactivada. Verifica identidad y autorización en la configuración local antes de habilitarla.'
        elif status['status'] == 'UNKNOWN':
            code, action = 'READ_FAILED', checks[source.kind] + ' Después, consulta de nuevo este mismo vínculo sin reiniciar el cursor.'
        elif status['status'] == 'MORE':
            code, action = 'MORE', 'Queda historial por leer. La próxima consulta continúa desde el cursor conservado; no lo reinicies.'
        elif row is None or status['status'] == 'NOT_READ':
            code, action = 'NOT_READ', checks[source.kind] + ' La configuración aún no es una lectura verificada.'
        else:
            code, action = 'RETAINED_SNAPSHOT', 'La copia retenida no acredita actividad actual ni aceptación. La próxima consulta vuelve a validar el vínculo.'
        return {'id': source.id, 'kind': source.kind, 'project_id': source.project_id,
                'agent_id': source.agent_id, 'assignment_id': source.assignment_id,
                'enabled': source.enabled, **settings, **status,
                'binding_fingerprint': key, 'identity': identity, 'identity_origin': 'active_configuration',
                'refresh_revision': revision, 'local_state_error': invalid,
                'failure_count': failures, 'backoff_multiplier': 2 ** min(max(0, failures - 1), 6) if failures is not None else None,
                'recovery': {'code': code, 'next_action': action}}

    def _retained_bindings(self, project_id, agent_id, assignment_id):
        # Older schemas did not store the full original binding. Report retained
        # evidence without guessing its identity or adopting it into a new source.
        current = {s.key(self.cfg) for s in self.cfg.inbound_sources.values() if s.project_id == project_id}
        where, args = 'e.project_id=?', [project_id]
        for field, value in (('agent_id', agent_id), ('assignment_id', assignment_id)):
            if value:
                where += ' AND e.' + field + '=?'
                args.append(value)
        rows = self.db.rows('SELECT e.source_key AS binding_fingerprint,e.source_id,e.agent_id,e.assignment_id,'
                            'COUNT(*) AS event_count,MAX(e.observed_at) AS last_observed_at,'
                            's.status AS retained_status FROM inbound_events e '
                            'LEFT JOIN inbound_sources s ON s.source_key=e.source_key WHERE ' + where +
                            ' GROUP BY e.source_key,e.source_id,e.agent_id,e.assignment_id,s.status ORDER BY MAX(e.observed_at) DESC', args)
        return [dict(row) for row in rows if row['binding_fingerprint'] not in current]

    def configure_interval(self, sid, interval, *, expected_revision):
        """Change only the passive-read cadence; None restores the TOML value.

        No external I/O, enablement, queue wake, timer creation or cursor update.
        A changed value schedules the next attempt no earlier than one new
        interval from now. Repeating the current setting does not postpone it.
        """
        source = self.cfg.inbound_sources.get(sid)
        require(source is not None, "Fuente no configurada")
        require(interval is None or type(interval) is int and 30 <= interval <= 3600,
                "Fuente de retorno: intervalo entre 30 y 3600 segundos")
        key = source.key(self.cfg)
        with self.db.tx() as c:
            current, revision = self._interval_settings(source, c)
            self._next_refresh(c.execute('SELECT next_refresh_at FROM inbound_sources WHERE source_key=?', (key,)).fetchone())
            if expected_revision != current['interval_revision']:
                raise InboundSettingsConflict("La frecuencia o el vínculo ha cambiado; recarga antes de guardar")
            previous = current['refresh_interval_s'] if current['interval_origin'] == 'local' else None
            if previous != interval:
                c.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          ('inbound.interval.' + key, json.dumps({'interval': interval, 'revision': revision + 1})))
                effective = source.refresh_interval_s if interval is None else interval
                c.execute('INSERT OR IGNORE INTO inbound_sources(source_key) VALUES (?)', (key,))
                c.execute('UPDATE inbound_sources SET next_refresh_at=? WHERE source_key=?',
                          (self.clock() + effective, key))
            settings, _ = self._interval_settings(source, c)
        return {'source_id': sid, **settings}

    def refresh_due(self):
        """One bounded source per existing clock tick, no background loop or model.

        Claim next due time durably before I/O. A crash waits until the next due
        time; cursor/event transaction still prevents skipped or duplicated data.
        """
        due, invalid = [], None
        t = self.clock()
        with self.db.tx() as c:
            for source in self.cfg.inbound_sources.values():
                if not source.enabled:
                    continue
                key = source.key(self.cfg)
                row = c.execute("SELECT next_refresh_at FROM inbound_sources WHERE source_key=?",(key,)).fetchone()
                try:
                    next_refresh = self._next_refresh(row)
                except InboundError as exc:
                    invalid = invalid or exc
                    continue
                if next_refresh <= t:
                    try:
                        settings, _ = self._interval_settings(source, c)
                        self._failure_count(c, key)
                        retained = c.execute('SELECT checkpoint FROM inbound_sources WHERE source_key=?', (key,)).fetchone()
                        self._checkpoint(retained)
                    except InboundError as exc:
                        # Preserve this broken binding without starving healthy
                        # projects. Do not repair settings/cursors by discarding them.
                        invalid = invalid or exc
                        continue
                    c.execute("INSERT OR IGNORE INTO inbound_sources(source_key) VALUES (?)", (key,))
                    due.append((next_refresh,source.id,key,settings['refresh_interval_s']))
            if not due:
                if invalid is not None:
                    raise invalid
                return {"status":"NOT_DUE"}
            _, sid, key, interval = min(due)
            c.execute("UPDATE inbound_sources SET next_refresh_at=? WHERE source_key=?",(t+interval,key))
        return self.refresh(sid)

    def refresh(self, sid, *, expected_revision=None):
        source = self.cfg.inbound_sources.get(sid)
        require(source is not None, "Fuente no configurada")
        require(source.enabled, "Fuente desactivada: requiere configuración explícita")
        key = source.key(self.cfg)
        with self.db.tx() as c:
            row = c.execute('SELECT * FROM inbound_sources WHERE source_key=?',(key,)).fetchone()
            settings, _ = self._interval_settings(source, c)
            failures = self._failure_count(c, key)
            checkpoint = self._checkpoint(row)  # invalid state must fail before I/O
            self._next_refresh(row)
            if expected_revision is not None and expected_revision != self._refresh_revision(source, row, settings, failures):
                raise InboundRefreshConflict('El vínculo o su estado cambió; recarga y contrasta la fuente antes de consultar')
            c.execute('INSERT OR IGNORE INTO inbound_sources(source_key) VALUES (?)',(key,))
            version = row['version'] if row else 0
            c.execute("UPDATE inbound_sources SET next_refresh_at=MAX(next_refresh_at,?) WHERE source_key=?",
                      (self.clock()+settings['refresh_interval_s'],key))
        try:
            events, after, more = self._read(source, checkpoint)
        except Exception as exc:
            # Known safe diagnostics only; raw exception strings often contain secrets.
            error = str(exc) if isinstance(exc,InboundError) else 'No se pudo leer la fuente; se conserva el cursor y la evidencia anterior'
            with self.db.tx() as c:
                current = c.execute('SELECT version FROM inbound_sources WHERE source_key=?', (key,)).fetchone()
                if current is None or current[0] != version:
                    return {'status':'CONCURRENT_REFRESH','added':0,'error':'Otra consulta ya guardó esta fuente; no se aplica un fallo anterior'}
                effective, _ = self._interval_settings(source, c)
                failures = self._failure_count(c, key) + 1
                delay = effective['refresh_interval_s'] * 2 ** min(failures - 1, 6)
                c.execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                          ('inbound.failures.' + key, str(failures)))
                c.execute("UPDATE inbound_sources SET status='UNKNOWN', error=?, refreshed_at=?, next_refresh_at=? WHERE source_key=? AND version=?",
                          (error,self.clock(),self.clock()+delay,key,version))
            return {'status':'UNKNOWN','error':error,'added':0}
        with self.db.tx() as c:
            current = c.execute('SELECT version FROM inbound_sources WHERE source_key=?',(key,)).fetchone()[0]
            if current != version:
                return {'status':'CONCURRENT_REFRESH','added':0,'error':'Otra consulta ya guardó esta fuente; usa su cursor conservado'}
            if self._failure_count(c, key):
                effective, _ = self._interval_settings(source, c)
                c.execute('UPDATE settings SET value=? WHERE key=?', ('0', 'inbound.failures.' + key))
                c.execute('UPDATE inbound_sources SET next_refresh_at=? WHERE source_key=?',
                          (self.clock()+effective['refresh_interval_s'], key))
            added = 0
            for e in events:
                latest_event = c.execute('SELECT revision FROM inbound_events WHERE source_key=? AND source_event_id=? ORDER BY id DESC LIMIT 1',
                                         (key,e['source_event_id'])).fetchone()
                if latest_event and latest_event[0].split(':',1)[0] == e['revision']:
                    continue
                retained_revision = e['revision'] + ':' + str(version+1)
                added += c.execute('INSERT OR IGNORE INTO inbound_events(source_key,source_id,project_id,agent_id,assignment_id,'
                    'source_event_id,revision,kind,phase,text,source_at,observed_at,origin_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (key,source.id,source.project_id,source.agent_id,source.assignment_id,e['source_event_id'],retained_revision,
                     e['kind'],e['phase'],e['text'],e['source_at'],self.clock(),json.dumps(e['origin'],sort_keys=True))).rowcount
            c.execute("UPDATE inbound_sources SET checkpoint=?, version=version+1,status=?,error=NULL,refreshed_at=? WHERE source_key=?",
                      (json.dumps(after),'MORE' if more else 'CURRENT_SNAPSHOT',self.clock(),key))
        return {'status':'MORE' if more else 'CURRENT_SNAPSHOT','added':added,'error':None}

    def source_views(self, project_id):
        return [self._source_view(source) for source in self.cfg.inbound_sources.values()
                if source.project_id == project_id]

    def page(self, project_id, agent_id='', assignment_id='', cursor='', limit=50, latest=False):
        require(project_id in self.cfg.projects, "Selecciona un proyecto configurado")
        require(type(limit) is int and 1 <= limit <= 200, "Límite inválido")
        selected = [s for s in self.cfg.inbound_sources.values() if s.project_id == project_id and
                    (not agent_id or s.agent_id == agent_id) and (not assignment_id or s.assignment_id == assignment_id)]
        keys = sorted(s.key(self.cfg) for s in selected)
        scope = digest({'project':project_id,'agent':agent_id,'assignment':assignment_id,'sources':keys})
        after = 0
        if cursor:
            require(isinstance(cursor,str) and len(cursor) <= 4096, "Cursor demasiado largo")
            try:
                value = decode(base64.urlsafe_b64decode(cursor.encode()))
                require(set(value) == {'scope','after'} and value['scope'] == scope and
                        type(value['after']) is int and 0 <= value['after'] <= 2**63-1, "Cursor de otro filtro o configuración; reinicia la consulta")
                after = value['after']
            except (ValueError,TypeError,KeyError):
                raise InboundError("Cursor inválido o de otra consulta") from None
        rows = []
        if keys:
            rows = self.db.rows('SELECT * FROM inbound_events WHERE source_key IN (' + ','.join('?' for _ in keys) +
                                ') AND id>? ORDER BY id ' + ('DESC' if latest and not cursor else 'ASC') + ' LIMIT ?',(*keys,after,limit+1))
        more = len(rows) > limit
        if latest and not cursor:
            rows = list(reversed(rows[:limit]))
            more = False
        result = []
        for raw in rows[:limit]:
            e = dict(raw)
            e.pop('source_key'); e.pop('revision')
            e['origin'] = json.loads(e.pop('origin_json'))
            result.append(e)
        after = result[-1]['id'] if result else after
        next_cursor = base64.urlsafe_b64encode(canonical({'scope':scope,'after':after})).decode()
        sources = [self._source_view(s) for s in selected]
        return {'events':result,'cursor':next_cursor,'has_more':more,'sources':sources,
                'retained_bindings':self._retained_bindings(project_id, agent_id, assignment_id),
                'acceptance':'NOT_INFERRED','read_only':True}
