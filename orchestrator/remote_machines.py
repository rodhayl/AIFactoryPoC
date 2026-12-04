"""Private machine registry and durable, identity-bound remote dispatch.

No discovery grants permission; no web operation exposes a shell. Explicit SSH
maintenance uses a separately configured, pinned profile and confirmed Lifecycle plan.
Network calls use one signed fixed bridge endpoint. Unknown sends are reconciled by
status, never retried as a new command. The legacy local queue is not changed.
"""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import hmac
import ipaddress
import json
import os
import re
import secrets
import shlex
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

from .dependency_ids import valid_dependencies
from .execution_backends import ACP
from .native_executor import OPEN_PROJECT_SESSION
from .native_retirement import PHASE as NATIVE_RETIREMENT_PHASE, verified_withdrawal

SCHEMA = "aiorchestrator-remote/1"
PATH = "/v1/bridge"
ID = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
KEY = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
TAIL4 = ipaddress.ip_network("100.64.0.0/10")
TAIL6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
# Existing passive-return cadence. Failure backoff follows BridgeManager's
# bounded 2**n policy; it is not a retry policy for dispatch or administration.
RETURN_POLL_SECONDS = 60
EXECUTION_POLICIES = frozenset(('git_application_test', 'git_authorized_work',
                                'native_execution'))


def native_terminal_receipt(remote, receipt):
    """Recognize the executor's correlated terminal evidence, not acceptance."""
    if remote.get('backend') in ACP:
        from .acp_executor import TERMINAL
        phase = (remote.get('result') or {}).get('phase')
        for item in receipt.get('evidence', []):
            if item.get('kind') != 'result' or item.get('id') != 'acp:' + remote['id']:
                continue
            try:
                value = json.loads(item['content'])
                if (value.get('dispatch_id'), value.get('session_id')) != (remote['id'], remote['identity']['thread_id']):
                    continue
                backend = remote['backend']
                if value.get('backend', 'antigravity') != backend:
                    continue
                if phase == 'validated_acp_report' and value.get('source') == 'acp_agent_report' and value.get('stop_reason') in TERMINAL:
                    return True
                if phase == 'acp_pre_send_rejected' and value.get('source') == 'acp_preflight' and value.get('prompt_sent') is False:
                    return True
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        return False
    if (remote.get('backend') != 'codex'
            or (remote.get('result') or {}).get('phase') != 'validated_native_report'):
        return False
    for item in receipt.get('evidence', []):
        if item.get('kind') != 'result':
            continue
        try:
            value = json.loads(item['content'])
            turn = value.get('turn_id')
            execution_thread = value.get('execution_thread_id')
            if (execution_thread is not None or remote['result'].get('execution_thread_id') is not None) and (
                remote.get('session_policy') != OPEN_PROJECT_SESSION
                or not isinstance(execution_thread, str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', execution_thread)
                or execution_thread != remote['result'].get('execution_thread_id')
                or execution_thread == remote['identity']['thread_id']
            ):
                continue
            if (value.get('source') == 'native_agent_report'
                    and value.get('thread_id') == remote['identity']['thread_id']
                    and isinstance(turn, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', turn)
                    and item.get('id') == 'native:' + turn
                    and value.get('turn_status') in ('completed', 'failed', 'interrupted')):
                return True
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return False


def open_session_rejected_receipt(remote, receipt):
    """Release a new session selection only on the authenticated no-write receipt."""
    if (remote.get('backend') != 'codex' or remote.get('session_policy') != OPEN_PROJECT_SESSION
            or (remote.get('result') or {}).get('phase') != 'native_pre_send_rejected'
            or receipt.get('technical_status') != 'failed'):
        return False
    for item in receipt.get('evidence', []):
        if item.get('kind') != 'result' or item.get('id') != 'preflight:' + remote['id']:
            continue
        try:
            value = json.loads(item['content'])
            if value.get('source') == 'native_preflight' and value.get('turn_start_sent') is False:
                return True
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return False


class RemoteMachineError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def require_remote_maintenance(machine):
    """The same-process destination is maintained through central operations only."""
    if machine.get("transport") == "local":
        raise RemoteMachineError("invalid", "Usa el mantenimiento central existente en Operación; este destino no admite mantenimiento remoto")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def _identifier(value, name="identidad"):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise RemoteMachineError("invalid", f"{name} no válida")
    return value


def validate_address(value):
    if not isinstance(value, str) or value != value.strip() or len(value) > 253:
        raise RemoteMachineError("invalid", "Dirección Tailscale no válida")
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        host = value.lower().rstrip(".")
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*", host):
            raise RemoteMachineError("invalid", "Usa IP, nombre MagicDNS o nombre .ts.net de Tailscale") from None
        if "." in host and not host.endswith(".ts.net"):
            raise RemoteMachineError("invalid", "El nombre debe pertenecer a Tailscale (.ts.net)")
        if host in ("localhost", "ts.net"):
            raise RemoteMachineError("invalid", "Dirección Tailscale no válida")
        return host
    if not (addr in TAIL4 if addr.version == 4 else addr in TAIL6):
        raise RemoteMachineError("invalid", "La IP debe pertenecer a Tailscale")
    return str(addr)


def _scope(projects, agents):
    if not isinstance(projects, list) or not projects or len(set(projects)) != len(projects):
        raise RemoteMachineError("invalid", "Selecciona proyectos explícitos sin duplicados")
    for item in projects:
        _identifier(item, "Proyecto")
    if not isinstance(agents, dict) or set(agents) - set(projects):
        raise RemoteMachineError("invalid", "Los agentes deben pertenecer a los proyectos seleccionados")
    result = {}
    for project in projects:
        values = agents.get(project, [])
        if not isinstance(values, list) or len(set(values)) != len(values):
            raise RemoteMachineError("invalid", "Lista de agentes no válida")
        result[project] = [_identifier(x, "Agente") for x in values]
    return list(projects), result


class RemoteMachineStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        with self.connect() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS remote_machines(id TEXT PRIMARY KEY, revision INTEGER NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS remote_requests(scope TEXT NOT NULL, key TEXT NOT NULL, digest TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(scope,key));
            CREATE TABLE IF NOT EXISTS remote_jobs(id TEXT PRIMARY KEY, machine_id TEXT NOT NULL, request_key TEXT NOT NULL, digest TEXT NOT NULL, data TEXT NOT NULL, UNIQUE(machine_id,request_key));
            CREATE TABLE IF NOT EXISTS remote_result_corrections(id TEXT PRIMARY KEY, dispatch_id TEXT NOT NULL, source_sha256 TEXT NOT NULL, digest TEXT NOT NULL, data TEXT NOT NULL, UNIQUE(dispatch_id,source_sha256));
            CREATE TABLE IF NOT EXISTS remote_clarification_answers(id TEXT PRIMARY KEY, dispatch_id TEXT NOT NULL, question_id TEXT NOT NULL, question_sha256 TEXT NOT NULL, digest TEXT NOT NULL, data TEXT NOT NULL, UNIQUE(dispatch_id,question_id));
            CREATE TABLE IF NOT EXISTS remote_continuation_messages(id TEXT PRIMARY KEY, dispatch_id TEXT NOT NULL, observation_sha256 TEXT NOT NULL, digest TEXT NOT NULL, data TEXT NOT NULL, UNIQUE(dispatch_id,observation_sha256));
            CREATE TABLE IF NOT EXISTS remote_admin_attempts(id TEXT PRIMARY KEY, machine_id TEXT NOT NULL, data TEXT NOT NULL);
            """)

    @contextlib.contextmanager
    def connect(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=FULL")
        try:
            with c:
                yield c
        finally:
            c.close()

    def machine(self, machine_id, c=None):
        if c is None:
            with self.connect() as c:
                return self.machine(machine_id, c)
        row = c.execute("SELECT data FROM remote_machines WHERE id=?", (machine_id,)).fetchone()
        if not row:
            raise RemoteMachineError("not_found", "Máquina no registrada")
        return json.loads(row[0])

    def put(self, machine, c):
        c.execute("INSERT INTO remote_machines(id,revision,data) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,data=excluded.data",
                  (machine["id"], machine["revision"], canonical(machine).decode()))

    def job(self, job_id, c=None):
        if c is None:
            with self.connect() as c:
                return self.job(job_id, c)
        row = c.execute("SELECT data FROM remote_jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise RemoteMachineError("not_found", "Encargo remoto no encontrado")
        return json.loads(row[0])

    def put_job(self, job, c):
        c.execute("UPDATE remote_jobs SET data=? WHERE id=?", (canonical(job).decode(), job["id"]))


class BridgeTransport:
    """TLS + private DNS + request/response authentication; no proxies or redirects."""
    def __init__(self, *, client=None, resolver=socket.getaddrinfo, tail_status=None, clock=time.time):
        self.client, self.resolver, self.tail_status, self.clock = client, resolver, tail_status, clock

    def _endpoint(self, machine):
        address = validate_address(machine["address"])
        if not address.endswith(".ts.net"):
            try:
                if self.tail_status:
                    status = self.tail_status()
                else:
                    result = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10, check=True)
                    status = json.loads(result.stdout)
                peers = list(status.get("Peer", {}).values()) + [status.get("Self", {})]
                matches = [x for x in peers if address in x.get("TailscaleIPs", []) or address == x.get("HostName", "").lower()
                           or address == x.get("DNSName", "").lower().rstrip(".").split(".")[0]]
                if len(matches) != 1:
                    raise ValueError("ambiguous peer")
                host = validate_address(matches[0]["DNSName"].rstrip("."))
                if not host.endswith(".ts.net"):
                    raise ValueError("missing TLS name")
                expected_ips = set(matches[0].get("TailscaleIPs", []))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                raise RemoteMachineError("offline", "No se pudo resolver la máquina en Tailscale; usa su nombre completo .ts.net") from None
        else:
            host, expected_ips = address, None
        try:
            resolved = {row[4][0] for row in self.resolver(host, machine["port"], type=socket.SOCK_STREAM)}
            if not resolved:
                raise ValueError("empty DNS")
            for ip in resolved:
                validate_address(ip)
            if expected_ips is not None and not resolved <= expected_ips:
                raise ValueError("peer mismatch")
        except (OSError, ValueError, RemoteMachineError):
            raise RemoteMachineError("offline", "El destino no resuelve exclusivamente a la máquina privada Tailscale esperada") from None
        return f"https://{host}:{machine['port']}{PATH}", host, tuple(sorted(resolved))

    def call(self, machine, envelope, secret):
        import httpx
        url, host, addresses = self._endpoint(machine)
        raw = canonical(envelope)
        timestamp, nonce = str(int(self.clock())), secrets.token_hex(16)
        sign = hmac.new(secret, b"request\n" + timestamp.encode() + b"\n" + nonce.encode() + b"\nPOST\n" + PATH.encode() + b"\n" + raw, hashlib.sha256).hexdigest()
        headers = {"Content-Type": "application/json", "X-AIO-Timestamp": timestamp, "X-AIO-Nonce": nonce, "X-AIO-Signature": sign}
        try:
            if self.client is not None:
                # Injected in-process HTTP transport is for tests only.
                with self.client.stream("POST", url, content=raw, headers=headers) as response:
                    data = bytearray()
                    for chunk in response.iter_bytes():
                        data.extend(chunk)
                        if len(data) > 2 * 1024 * 1024:
                            raise RemoteMachineError("protocol", "Respuesta remota demasiado grande; no se aplica")
                    status, response_headers = response.status_code, response.headers
            else:
                # Connect to the address already verified above while preserving
                # the original hostname for TLS/SNI and Host. No second DNS lookup
                # can redirect the authenticated body to a non-Tailscale host.
                import ssl
                connection = http.client.HTTPSConnection(host, machine["port"], timeout=20, context=ssl.create_default_context())
                connection._create_connection = lambda *_a, **_k: socket.create_connection((addresses[0], machine["port"]), timeout=10)
                try:
                    connection.request("POST", PATH, body=raw, headers=headers)
                    response = connection.getresponse()
                    data = bytearray(response.read(2 * 1024 * 1024 + 1))
                    status = response.status
                    response_headers = {k.lower():v for k,v in response.getheaders()}
                    if len(data) > 2 * 1024 * 1024:
                        raise RemoteMachineError("protocol", "Respuesta remota demasiado grande; no se aplica")
                finally:
                    connection.close()
            expected = hmac.new(secret, b"response\n" + timestamp.encode() + b"\n" + nonce.encode() + b"\n" + data, hashlib.sha256).hexdigest()
            signature = response_headers.get("x-aio-signature", "")
            if not hmac.compare_digest(signature, expected):
                raise RemoteMachineError("identity", "La respuesta remota no tiene firma válida")
            if status != 200:
                raise RemoteMachineError("remote_error", "El puente rechazó la operación; comprueba su configuración local")
            result = json.loads(data)
        except (httpx.HTTPError, http.client.HTTPException, OSError, ValueError) as exc:
            if isinstance(exc, RemoteMachineError):
                raise
            raise RemoteMachineError("transport", "No se pudo confirmar la respuesta del puente; no se repite el envío") from None
        if not isinstance(result,dict):
            raise RemoteMachineError("protocol", "Respuesta remota no válida")
        for key in ("schema", "authority_id", "machine_id", "project_id", "agent_id", "thread_id", "command_id", "operation"):
            if result.get(key) != envelope[key]:
                raise RemoteMachineError("identity", "La identidad de la respuesta remota no coincide")
        if not isinstance(result.get("result"), dict):
            raise RemoteMachineError("protocol", "Respuesta remota no válida")
        return result


class RemoteMachineManager:
    def __init__(self, cfg, store=None, transport=None, *, secret_provider=None, clock=time.time, closure=None):
        self.cfg, self.clock = cfg, clock
        self.store = store or RemoteMachineStore(cfg.data_dir / "remote-machines.sqlite")
        self.transport = transport or BridgeTransport()
        self.secret_provider = secret_provider or self._environment_secret
        self.authority_id = "orq-" + hashlib.sha256(cfg.public_origin.encode()).hexdigest()[:24]
        self.closure = closure
        self._refresh_lock = threading.Lock()
        self.db = None
        self.on_enqueue = lambda: None
        self.git_channel_guard = None
        self.git_execution_test = None
        self.local_bridge = None
        self.local_bridges = {}
        from .remote_admin_ssh import RemoteAdmin
        self.admin = RemoteAdmin(self)

    def local_runtime(self, machine_id):
        if self.local_bridge is not None and machine_id == self.local_bridge.config.machine_id:
            return self.local_bridge
        runtime = self.local_bridges.get(machine_id)
        return runtime if runtime is not None and runtime.config.machine_id == machine_id else None

    def session_recovery_view(self, machine_id):
        runtime = self.local_runtime(machine_id)
        return runtime.session_recovery.view() if runtime and runtime.binding.backend == 'codex' else None

    def recover_session(self, machine_id, revision, request_key, by, *, auto_open=False):
        machine = self.store.machine(machine_id)
        self._check_revision(machine, revision)
        runtime = self.local_runtime(machine_id)
        if not runtime or machine.get('transport') != 'local':
            raise RemoteMachineError('invalid', 'Esta recuperación corresponde a un Codex local configurado')
        return runtime.session_recovery.recover(request_key, auto_open=auto_open, by=by)

    def close_session(self, machine_id, revision, request_key, by):
        machine = self.store.machine(machine_id)
        self._check_revision(machine, revision)
        runtime = self.local_runtime(machine_id)
        if not runtime or machine.get('transport') != 'local':
            raise RemoteMachineError('invalid', 'El cierre corresponde a un Codex local configurado')
        return runtime.session_recovery.close(request_key, by=by)

    def prepare_queued_sessions(self):
        # Runs in the existing dispatcher, never in a GET or readiness query.
        if self.db is None or self.db.paused():
            return
        for job in self.db.jobs(('queued',), limit=1000):
            if job['attempts'] or job['sent_at'] is not None:
                continue
            intent = self.db.intent(job['id'], 'send_prompt')
            if not intent or intent['state'] != 'planned':
                continue
            target = self.db.remote_target(job)
            runtime = self.local_runtime((target or {}).get('machine_id'))
            if not runtime or runtime.binding.backend != 'codex' or not runtime.session_recovery.view()['auto_open']:
                continue
            allowed, _ = self.queue_ready(job, session_required=False)
            if allowed:
                try:
                    with runtime.lock:
                        if runtime.session_recovery.view()['auto_open']:
                            runtime.session_recovery.recover('auto-session-' + job['id'], auto_open=True, by='dispatcher')
                except (ValueError, OSError):
                    # A corrupt/stale policy must not stop unrelated owners.
                    continue

    @staticmethod
    def key_environment(machine_id):
        return "AIO_REMOTE_" + machine_id.upper().replace("-", "_") + "_" + hashlib.sha256(machine_id.encode()).hexdigest()[:8].upper() + "_KEY"

    def _environment_secret(self, machine_id):
        value = os.environ.get(self.key_environment(machine_id), "")
        if len(value.encode()) < 32:
            raise RemoteMachineError("unpaired", "Falta la clave compartida local del puente; configúrala fuera del navegador")
        return value.encode()

    @contextlib.contextmanager
    def keep_wal_open(self):
        # Idle connections keep SQLite from deleting and rebuilding the WAL index
        # between polls. Each worker still owns its connection and transaction.
        with self.store.connect(), self._closures()._connection():
            yield

    def _closures(self):
        if self.closure is None:
            from .remote_closure import RemoteClosureStore
            self.closure = RemoteClosureStore(self.cfg.data_dir / "remote-closure.sqlite")
        return self.closure

    def _enrollment(self, machine, action=None):
        if machine.get('transport') == 'local':
            return {'manual_command':'','ssh_command':'','add_command':'','key_environment':'',
                    'authority_id':self.authority_id,
                    'notes':['Transporte local dentro de AIO: no requiere SSH, HTTPS nuevo, clave ni otro servicio.',
                             'Sólo el hilo nativo configurado; ocupado o identidad incierta bloquean el turno sin activar Codex.']}
        cfg = f"config/remote-bridge-{machine['id']}.json"
        args = ["./scripts/remote-bridgectl"]
        if action:
            args += ["lifecycle", "--config", cfg, "--action", action]
            if action == "update":
                args += ["--release-dir", "."]
        else:
            args += ["enroll", "--machine-id", machine["id"], "--authority-id", self.authority_id, "--config", cfg, "--guided", "--install-service"]
        command = shlex.join(args)
        remote_command = 'printf "Directorio del checkout privado AIOrchestrator: "; IFS= read -r aio_dir; cd -- "$aio_dir" && exec ' + command
        return {"manual_command": command, "ssh_command": shlex.join(["ssh", "-t", "-o", "BatchMode=yes", "--", machine["address"], remote_command]),
                "add_command": shlex.join(args + ['--add-bindings']) if not action else '',
                "notes": ["Ejecutar desde el checkout privado ya instalado de AIOrchestrator en esta máquina.",
                          "El alta guía los destinos y prepara el servicio; muestra el plan y sólo lo aplica tras confirmar localmente su commit exacto.",
                          "El mantenimiento muestra un plan sin efectos: aplicar exige el commit y el token de ese plan; no modifica Tailscale ni instala dependencias.",
                          "Reutiliza checkout, venv, usuario, permisos y archivo de clave privados existentes. No crea ni copia credenciales.",
                          "SSH requiere acceso ya existente y pregunta el directorio del checkout; no se crean usuarios, credenciales ni permisos."],
                "key_environment": self.key_environment(machine["id"]), "authority_id": self.authority_id}

    def _view(self, machine):
        value = dict(machine)
        value["enrollment"] = self._enrollment(machine)
        return value

    def list_machines(self):
        with self.store.connect() as c:
            return [self._view(json.loads(row[0])) for row in c.execute("SELECT data FROM remote_machines ORDER BY id")]

    def get_machine(self, machine_id):
        return self._view(self.store.machine(machine_id))

    def _mutate(self, scope, key, payload, fn):
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise RemoteMachineError("invalid", "Falta una clave de solicitud válida")
        digest = hashlib.sha256(canonical(payload)).hexdigest()
        with self.store.lock, self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            old = c.execute("SELECT digest,result FROM remote_requests WHERE scope=? AND key=?", (scope,key)).fetchone()
            if old:
                if old[0] != digest:
                    raise RemoteMachineError("conflict", "La misma solicitud contiene datos diferentes")
                return json.loads(old[1])
            result = fn(c)
            c.execute("INSERT INTO remote_requests VALUES(?,?,?,?)", (scope,key,digest,canonical(result).decode()))
            return result

    def _check_revision(self, machine, revision):
        if type(revision) is not int or revision != machine["revision"]:
            raise RemoteMachineError("revision_conflict", "La máquina cambió; recarga antes de continuar")

    def _event(self, machine, action, by):
        machine["history"].append({"at": self.clock(), "action": action, "by": str(by)[:200]})
        machine["revision"] += 1

    def register(self, payload, request_key, by):
        if set(payload) - {"id", "label", "address", "port", "projects", "agents"}:
            raise RemoteMachineError("invalid", "El formulario no admite claves, comandos ni rutas arbitrarias")
        mid = _identifier(payload.get("id"), "Máquina")
        label = payload.get("label", mid)
        if not isinstance(label, str) or not label.strip() or len(label) > 120:
            raise RemoteMachineError("invalid", "Nombre visible no válido")
        address = validate_address(payload.get("address"))
        port = payload.get("port", 9444)
        if type(port) is not int or not 1 <= port <= 65535:
            raise RemoteMachineError("invalid", "Puerto no válido")
        projects, agents = _scope(payload.get("projects", []), payload.get("agents", {}))
        def save(c):
            if c.execute("SELECT 1 FROM remote_machines WHERE id=?", (mid,)).fetchone():
                raise RemoteMachineError("conflict", "Ya existe esa máquina")
            machine = {"id": mid, "label": label.strip(), "address": address, "port": port, "projects": projects, "agents": agents,
                       "status": "unpaired", "revision": 1, "capabilities": {}, "observed_at": None, "last_error": "",
                       "history": [{"at": self.clock(), "action": "registered", "by": str(by)[:200]}]}
            self.store.put(machine,c)
            return self._view(machine)
        return self._mutate("register", request_key, {"payload":payload,"by":by}, save)

    def _call(self, machine, project, operation, *, agent="", thread="", command=None, payload=None):
        command = command or "cmd-" + secrets.token_hex(16)
        envelope = {"schema": SCHEMA, "authority_id": self.authority_id, "machine_id": machine["id"], "project_id": project,
                    "agent_id": agent, "thread_id": thread, "command_id": command, "idempotency_key": command,
                    "operation": operation, "payload": payload or {}}
        if machine.get("transport") == "local":
            local = self.local_runtime(machine['id'])
            if local is None:
                raise RemoteMachineError('unavailable', 'Puente local no configurado; no se usa HTTPS como alternativa')
            from .remote_bridge import RemoteBridgeError
            try:
                result = local.call(machine, envelope)
            except RemoteBridgeError as exc:
                raise RemoteMachineError('blocked', str(exc)) from None
        else:
            result = self.transport.call(machine, envelope, self.secret_provider(machine["id"]))
        # Injectable transports receive the same verification as HTTPS clients.
        if not isinstance(result, dict):
            raise RemoteMachineError("protocol", "Respuesta remota no válida")
        if any(result.get(k) != envelope[k] for k in ("schema","authority_id","machine_id","project_id","agent_id","thread_id","command_id","operation")):
            raise RemoteMachineError("identity", "La respuesta pertenece a otra máquina, proyecto, agente o hilo")
        if not isinstance(result.get("result"),dict):
            raise RemoteMachineError("protocol", "Respuesta remota no válida")
        return result

    def verify(self, machine_id, revision, by, request_key=""):
        # Local I/O must use the same local -> store order as dispatch/refresh.
        # _mutate holds the store lock through its durable capability probe.
        local = self.local_runtime(machine_id)
        if local is not None:
            with local.lock:
                return self._verify(machine_id, revision, by, request_key)
        return self._verify(machine_id, revision, by, request_key)

    def _verify(self, machine_id, revision, by, request_key=""):
        # The durable request check precedes all I/O. Concurrent/replayed forms
        # cannot create duplicate probes or overwrite newer operator choices.
        def save(c):
            current = self.store.machine(machine_id,c)
            self._check_revision(current, revision)
            capabilities, error = {}, ""
            try:
                for project in current["projects"]:
                    answer = self._call(current, project, "capabilities")
                    if str(answer.get("status", "")).lower() not in ("ok", "completed", "succeeded"):
                        raise RemoteMachineError("remote_error", "El puente no confirmó las capacidades")
                    value = answer["result"]
                    if value.get("protocol") != SCHEMA or not isinstance(value.get("projects"),list):
                        raise RemoteMachineError("protocol", "Capacidades remotas incompatibles")
                    if any(x.get("project_id") != project for x in value["projects"] if isinstance(x,dict)):
                        raise RemoteMachineError("identity", "El sondeo devolvió datos de otro proyecto")
                    capabilities[project] = value
            except RemoteMachineError as e:
                error = str(e)
            current["capabilities"], current["last_error"] = capabilities, error
            current["availability"] = {}  # A capability probe is not a live agent observation.
            current["observed_at"] = self.clock()
            current["status"] = "error" if error else ("paused" if current["status"] == "paused" else ("ready" if current["status"] == "ready" else "probed"))
            self._event(current,"verify_failed" if error else "verified",by)
            self.store.put(current,c)
            return self._view(current)
        return self._mutate("verify:"+machine_id, request_key or secrets.token_hex(16), {"revision":revision,"by":by}, save)

    def discover_agents(self, machine_id, revision, by, request_key=""):
        """Explicit passive query with durable dedup and no lock held during I/O."""
        from .remote_availability import normalize_agents, unknown_agents

        key = request_key or secrets.token_hex(16)
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise RemoteMachineError("invalid", "Falta una clave de solicitud válida")
        scope = "discover:" + machine_id
        digest = hashlib.sha256(canonical({"revision": revision, "by": by})).hexdigest()
        with self.store.lock, self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            old = c.execute("SELECT digest,result FROM remote_requests WHERE scope=? AND key=?", (scope, key)).fetchone()
            if old:
                if old[0] != digest:
                    raise RemoteMachineError("conflict", "La misma solicitud contiene datos diferentes")
                return json.loads(old[1])
            snapshot = self.store.machine(machine_id, c)
            self._check_revision(snapshot, revision)
            if not snapshot["capabilities"]:
                raise RemoteMachineError("unpaired", "Verifica primero las capacidades para fijar los vínculos esperados")
            # Durable claim precedes I/O. A duplicate or interrupted request never
            # repeats the query or leaves yesterday's idle observation as current.
            snapshot["availability"] = {project: {"checked_at": None, "requested_at": self.clock(),
                "diagnostic": "incomplete", "agents": unknown_agents(snapshot, project, "incomplete")}
                for project in snapshot["projects"]}
            self._event(snapshot, "agents_observation_requested", by)
            self.store.put(snapshot, c)
            c.execute("INSERT INTO remote_requests VALUES(?,?,?,?)", (scope, key, digest, canonical(self._view(snapshot)).decode()))

        observations = {}
        for project in snapshot["projects"]:
            diagnostic = ""
            try:
                answer = self._call(snapshot, project, "discover_agents")
                if str(answer.get("status", "")).lower() not in ("ok", "completed", "succeeded"):
                    raise RemoteMachineError("remote_error", "Descubrimiento no confirmado")
                try:
                    agents = normalize_agents(snapshot, project, answer["result"].get("agents"))
                except (ValueError, TypeError):
                    raise RemoteMachineError("protocol", "Descubrimiento incompatible") from None
            except Exception as exc:
                # No transport/runtime text is retained. Failure is isolated to
                # this project, and the next project is still queried.
                code = getattr(exc, "code", "")
                diagnostic = code if code in ("identity", "protocol", "unpaired") else "read_failed"
                agents = unknown_agents(snapshot, project, diagnostic)
            observations[project] = {"checked_at": self.clock(), "diagnostic": diagnostic, "agents": agents}

        with self.store.lock, self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            current = self.store.machine(machine_id, c)
            # Operator changes and newer queries win. Never write a stale binding
            # observation over scope, maintenance, pause or a newer observation.
            if current["revision"] == snapshot["revision"]:
                current["availability"] = observations
                self._event(current, "agents_observed", by)
                self.store.put(current, c)
            result = self._view(current)
            c.execute("UPDATE remote_requests SET result=? WHERE scope=? AND key=?", (canonical(result).decode(), scope, key))
            return result

    def _binding(self, machine, project, agent, thread=None):
        matches = []
        value = machine["capabilities"].get(project,{})
        for item in value.get("projects",[]):
            if not isinstance(item,dict) or item.get("project_id") != project:
                continue
            for binding in item.get("agents",[]):
                if isinstance(binding,dict) and binding.get("agent_id") == agent and (thread is None or binding.get("thread_id") == thread):
                    matches.append(binding)
        if thread is None:
            matches = [x for x in matches if x.get("dispatch_enabled") is True and "dispatch" in x.get("operations",[])]
        if not matches or thread is not None and len(matches) != 1 or matches[0].get("dispatch_enabled") is not True or "dispatch" not in matches[0].get("operations",[]):
            raise RemoteMachineError("unauthorized", "No hay una capacidad de envío única y habilitada para ese proyecto, agente e hilo")
        return matches[0]

    def configure(self, machine_id, scope, revision, by, request_key=""):
        projects, agents = _scope(scope.get("projects",[]), scope.get("agents",{}))
        def save(c):
            machine = self.store.machine(machine_id,c)
            self._check_revision(machine,revision)
            machine["projects"], machine["agents"] = projects,agents
            machine["status"], machine["capabilities"], machine["last_error"] = "unpaired",{},""
            machine["availability"] = {}
            self._event(machine,"scope_changed_reverification_required",by)
            self.store.put(machine,c)
            return self._view(machine)
        return self._mutate("configure:"+machine_id,request_key or secrets.token_hex(16),{"scope":scope,"revision":revision,"by":by},save)

    def action(self, machine_id, action, revision, request_key, by):
        if action not in {"activate","pause","resume","disable","prepare_update","prepare_rollback","prepare_uninstall"}:
            raise RemoteMachineError("invalid", "Operación no admitida")
        if action.startswith("prepare_"):
            require_remote_maintenance(self.store.machine(machine_id))
        def save(c):
            machine = self.store.machine(machine_id,c)
            self._check_revision(machine,revision)
            if action in {"activate","resume"}:
                maintenance = c.execute('SELECT data FROM remote_admin_attempts WHERE machine_id=?', (machine_id,)).fetchall()
                if any(json.loads(row[0])['phase'] in ('applying', 'uncertain') for row in maintenance):
                    raise RemoteMachineError('conflict', 'Hay mantenimiento pendiente o incierto; concílialo antes de habilitar nuevos trabajos')
                if machine["status"] not in {"probed","paused"} or not machine["capabilities"]:
                    raise RemoteMachineError("unpaired", "Comprueba primero el puente y su identidad")
                if not any(machine["agents"].values()):
                    raise RemoteMachineError("invalid", "Autoriza al menos un agente explícito")
                for project, agents in machine["agents"].items():
                    for agent in agents:
                        self._binding(machine,project,agent)
                machine["status"] = "ready"
            elif action == "pause":
                if machine["status"] not in {"ready","probed","paused"}:
                    raise RemoteMachineError("invalid", "La máquina no está conectada")
                machine["status"] = "paused"
            elif action == "disable":
                machine["status"] = "disabled"
            else:
                machine["last_plan"] = self._enrollment(machine, action.removeprefix("prepare_"))
                machine["last_plan"]["action"] = action
                machine["last_plan"]["applied"] = False
            self._event(machine,action,by)
            self.store.put(machine,c)
            return self._view(machine)
        return self._mutate("action:"+machine_id,request_key,{"action":action,"revision":revision,"by":by},save)

    def queued_remote_job(self, machine_id, primary_job_id):
        """Read one queue dispatch, not the GUI projection of every job.

        The durable queued-job request key identifies the canonical dispatch.
        An unreadable unrelated row must not suppress a healthy receipt, while
        corruption of the selected row or a conflicting readable link fails
        closed. This never changes records, reservations or acceptance.
        """
        self.store.machine(machine_id)
        request_key = "queued-job-" + primary_job_id
        selected = None
        with self.store.connect() as c:
            rows = c.execute("SELECT id,request_key,data FROM remote_jobs WHERE machine_id=?", (machine_id,)).fetchall()
        for row in rows:
            try:
                value = json.loads(row["data"])
            except ValueError:
                if row["request_key"] == request_key:
                    raise RemoteMachineError("invalid", "El retorno del encargo no es legible") from None
                continue
            linked = isinstance(value, dict) and value.get("primary_job_id") == primary_job_id
            if row["request_key"] != request_key and not linked:
                continue
            if (not linked or row["request_key"] != request_key
                    or value.get("id") != row["id"] or value.get("machine_id") != machine_id
                    or not isinstance(value.get("identity"), dict)
                    or value["identity"].get("dispatch_id") != row["id"]
                    or selected is not None):
                raise RemoteMachineError("conflict", "La identidad del retorno del encargo es incompatible")
            selected = value
        if selected is not None:
            try:
                selected["closure"] = self._closures().get(selected["id"])
            except (KeyError, ValueError):
                selected["closure"] = None
        return selected

    def list_jobs(self, machine_id, *, warnings=None):
        """Project readable records without letting a foreign corrupt row hide them.

        Warnings identify the retained record, never its raw bytes. No repair,
        acceptance or fabricated state occurs here. SQL/store availability errors
        deliberately propagate rather than masquerading as an empty healthy list.
        """
        import math

        self.store.machine(machine_id)
        warnings = warnings if warnings is not None else []

        def warn(source, record_id, field, *, machine_known=True):
            warnings.append({"source": source, "record_id": record_id,
                             "machine_id": machine_id if machine_known else None,
                             "message": f"Registro no interpretable ({field}); se conserva sin cambios. No se deduce éxito ni aceptación."})

        def obj(raw):
            value = json.loads(raw or "{}")
            if not isinstance(value, dict):
                raise ValueError("not an object")
            return value

        def timestamp(value, *, optional=False):
            if optional and value is None:
                return True
            if type(value) not in (int, float) or not math.isfinite(value):
                return False
            try:
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))
            except (OverflowError, OSError, TypeError, ValueError):
                return False
            return True

        def readable(value, record_id):
            if (value.get("id") != record_id or value.get("machine_id") != machine_id
                    or not isinstance(value.get("identity"), dict)
                    or value["identity"].get("machine_id") != machine_id
                    or value["identity"].get("dispatch_id") != record_id
                    or any(not isinstance(value["identity"].get(k), str) for k in
                           ("project_id", "agent_id", "thread_id", "task_id"))
                    or any(not isinstance(value.get(k), str) for k in ("title", "instructions", "status"))
                    or not isinstance(value.get("criteria"), list)
                    or not all(isinstance(x, str) for x in value["criteria"])
                    or not isinstance(value.get("dependencies", []), list)
                    or not all(isinstance(x, str) for x in value.get("dependencies", []))
                    or any(not timestamp(value.get(k)) for k in ("created_at", "updated_at"))):
                raise ValueError("invalid remote projection")
            return value

        values, linked = [], set()
        with self.store.connect() as c:
            rows = c.execute("SELECT id,request_key,data FROM remote_jobs WHERE machine_id=? ORDER BY rowid DESC", (machine_id,)).fetchall()
        for row in rows:
            # An unreadable dispatched record must not reappear as a pretend unsent
            # queue entry merely because its JSON primary_job_id cannot be read.
            if row["request_key"].startswith("queued-job-"):
                linked.add(row["request_key"].removeprefix("queued-job-"))
            try:
                value = readable(obj(row["data"]), row["id"])
            except (ValueError, TypeError, KeyError):
                warn("remote_jobs", row["id"], "encargo remoto")
                continue
            if value.get("primary_job_id"):
                if not isinstance(value["primary_job_id"], str):
                    warn("remote_jobs", row["id"], "vínculo de cola")
                    continue
                linked.add(value["primary_job_id"])
            try:
                value["closure"] = self._closures().get(value["id"], missing_ok=True)
                closure = value["closure"]
                if closure is not None and closure.get("identity") != value["identity"]:
                    raise ValueError("invalid closure identity")
                if closure is not None and not timestamp(closure.get("accepted_at"), optional=True):
                    # Only the presentation is sanitized; the durable decision
                    # and its evidence are not repaired or reclassified.
                    closure["accepted_at"] = None
                    warn("remote_closures", row["id"], "fecha de revisión")
            except (ValueError, TypeError, KeyError):
                value["closure"] = None
                warn("remote_closures", row["id"], "cierre")
            if self.db is not None and value.get("primary_job_id"):
                primary = self.db.job(value["primary_job_id"])
                if primary:
                    try:
                        result = obj(primary["result_json"])
                        execution = result.get("execution")
                        value["queue_execution"] = None
                        if execution is not None:
                            if (not isinstance(execution, dict)
                                    or execution.get("state") != "finished" or execution.get("turn_released") is not True
                                    or execution.get("policy") not in EXECUTION_POLICIES
                                    or execution.get("dispatch_id") != value["id"]
                                    or result.get("remote_dispatch_id") != value["id"]
                                    or execution.get("technical_status") not in {"succeeded", "failed"}
                                    or primary["status"] != execution["technical_status"]
                                    or not isinstance(execution.get("receipt_sha256"), str)
                                    or re.fullmatch(r"[a-f0-9]{64}", execution["receipt_sha256"]) is None
                                    or type(execution.get("finished_at")) not in (int, float)
                                    or not math.isfinite(execution["finished_at"])):
                                raise ValueError("invalid execution projection")
                            value["queue_execution"] = execution
                    except (ValueError, TypeError):
                        value["queue_execution"] = None
                        warn("jobs", primary["id"], "resultado de cola")
            if self.db is not None and value.get('primary_job_id'):
                from .local_queue_recovery import pending
                try:
                    if pending(self,self.db.job(value['primary_job_id'])):
                        value['status']='queued'
                        value['local_preclaim_recovery']=True
                except (ValueError,KeyError,TypeError,OSError):
                    warn('jobs',value['primary_job_id'],'recuperación local')
            from .result_correction import projection
            value["result_recovery"] = projection(self, self.store.machine(machine_id), value)
            from .clarification_manager import projection as clarification_projection
            value["clarification_view"] = clarification_projection(self, self.store.machine(machine_id), value)
            values.append(value)
        if self.db is not None:
            for row in self.db.rows("SELECT * FROM jobs ORDER BY created_at DESC"):
                if row["id"] in linked:
                    continue
                try:
                    target = obj(row["target_json"])
                except (ValueError, TypeError):
                    warn("jobs", row["id"], "destino de cola; máquina no determinable", machine_known=False)
                    continue
                if target.get("mode") != "remote_machine" or target.get("machine_id") != machine_id:
                    continue
                try:
                    value = self._queued_view(row)
                    if (not isinstance(value["identity"]["thread_id"], str)
                            or not isinstance(value["criteria"], list)
                            or not all(isinstance(x, str) for x in value["criteria"])
                            or not isinstance(value["dependencies"], list)
                            or not all(isinstance(x, str) for x in value["dependencies"])
                            or any(not timestamp(value.get(k)) for k in ("created_at", "updated_at"))):
                        raise ValueError("invalid queue projection")
                    values.append(value)
                except (ValueError, TypeError, KeyError):
                    warn("jobs", row["id"], "encargo de cola")
            values.sort(key=lambda x: x["created_at"], reverse=True)
        return values

    def dispatch(self, machine_id, payload, request_key, by, *, primary_job_id=None, task_id=None):
        # Keep the existing local owner's lock from durable dispatch creation
        # through queue projection. A simultaneous passive read must not turn
        # its still-live send intent uncertain before the bridge claims it.
        local = self.local_runtime(machine_id)
        if local is not None:
            with local.lock:
                return self._dispatch(machine_id, payload, request_key, by,
                                      primary_job_id=primary_job_id, task_id=task_id)
        return self._dispatch(machine_id, payload, request_key, by,
                              primary_job_id=primary_job_id, task_id=task_id)

    def _dispatch(self, machine_id, payload, request_key, by, *, primary_job_id=None, task_id=None):
        if not isinstance(request_key,str) or not KEY.fullmatch(request_key):
            raise RemoteMachineError("invalid", "Falta una clave de envío válida")
        allowed = {"project_id","agent_id","thread_id","title","instructions","criteria","dependencies"}
        if not isinstance(payload,dict) or set(payload)-allowed:
            raise RemoteMachineError("invalid", "Datos de encargo no válidos")
        project, agent = (_identifier(payload.get(k),k) for k in ("project_id","agent_id"))
        thread = payload.get("thread_id")
        if not isinstance(thread,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}",thread):
            raise RemoteMachineError("invalid","Hilo no válido")
        title,instructions,criteria = payload.get("title"),payload.get("instructions"),payload.get("criteria")
        if not isinstance(title,str) or not title.strip() or len(title.encode())>500 or not isinstance(instructions,str) or not instructions.strip() or len(instructions.encode())>64000:
            raise RemoteMachineError("invalid", "El encargo necesita título e instrucciones válidos")
        if not isinstance(criteria,list) or not criteria or len(criteria)>100 or not all(isinstance(x,str) and x.strip() and len(x.encode())<=2000 for x in criteria):
            raise RemoteMachineError("invalid", "Añade criterios verificables")
        dependencies = payload.get("dependencies",[])
        if not isinstance(dependencies,list) or not all(isinstance(x,str) for x in dependencies) or len(set(dependencies))!=len(dependencies):
            raise RemoteMachineError("invalid", "Dependencias no válidas")
        digest = hashlib.sha256(canonical({"payload":payload,"by":by})).hexdigest()
        with self.store.lock, self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            old = c.execute("SELECT digest,data FROM remote_jobs WHERE machine_id=? AND request_key=?",(machine_id,request_key)).fetchone()
            if old:
                if old[0]!=digest:
                    raise RemoteMachineError("conflict","La misma clave contiene otro encargo")
                from .local_queue_recovery import retry_allowed
                if not retry_allowed(self,json.loads(old[1]),primary_job_id):
                    return json.loads(old[1])
            machine = self.store.machine(machine_id,c)
            if machine["status"]!="ready":
                raise RemoteMachineError("paused","La máquina no está habilitada para nuevos envíos")
            if project not in machine["projects"] or agent not in machine["agents"].get(project,[]):
                raise RemoteMachineError("unauthorized","Destino no autorizado en esta máquina y proyecto")
            binding = self._binding(machine,project,agent,thread)
            if dependencies and not self._closures().dependencies_ready(dependencies,project):
                raise RemoteMachineError("dependencies","Las dependencias no tienen cierre aceptado con evidencia válida")
            if old:
                # Explicit no-claim recovery retains the original ID/row/history.
                # The normal bridge preflight and durable claim still precede
                # the first prompt; any claim prevents another call here.
                job=json.loads(old[1]);jid=job['id'];identity=job['identity']
            else:
                jid = "remote-" + secrets.token_hex(16)
                identity = {"machine_id":machine_id,"project_id":project,"agent_id":agent,"thread_id":thread,"task_id":task_id or jid,"dispatch_id":jid}
                job = {"id":jid,"machine_id":machine_id,"identity":identity,"title":title,"instructions":instructions,"criteria":criteria,
                       "dependencies":dependencies,"backend":binding.get("backend"),"primary_job_id":primary_job_id,"status":"dispatching","created_at":self.clock(),"updated_at":self.clock(),"by":str(by)[:200],"revision":1,"last_error":"","result":None}
                supports_open = binding.get("backend") == "codex" and binding.get("session_policy") == OPEN_PROJECT_SESSION
                use_open = supports_open if primary_job_id is None else (
                    self.db is not None and self.db.intent(primary_job_id, "send_prompt")["detail"].get("session_policy") == OPEN_PROJECT_SESSION
                )
                if use_open:
                    if not supports_open:
                        raise RemoteMachineError("conflict", "El puente cambió de capacidad de sesión antes del envío")
                    job["session_policy"] = OPEN_PROJECT_SESSION
                c.execute("INSERT INTO remote_jobs VALUES(?,?,?,?,?)",(jid,machine_id,request_key,digest,canonical(job).decode()))
        if job["backend"] != "control":
            self._closures().register_dispatch(identity)
        answer, error = None, ""
        try:
            dispatch_payload = {"title":title,"instructions":instructions,"criteria":criteria}
            if job.get("session_policy") == OPEN_PROJECT_SESSION:
                dispatch_payload["session_policy"] = OPEN_PROJECT_SESSION
            answer = self._call(machine,project,"dispatch",agent=agent,thread=thread,command=jid,payload=dispatch_payload)
        except RemoteMachineError as exc:
            error = str(exc)
        # A return may arrive while the send ACK is delayed. Never replace a
        # newer receipt/projection with the pre-I/O object or ACK-only state.
        with self.store.lock,self.store.connect() as c:
            current = self.store.job(jid,c)
            if not isinstance(current.get("result"),dict) or not current["result"].get("receipt_id"):
                current["status"] = "sent" if answer and str(answer.get("status", "")).upper() in {"OK","COMPLETED","SUCCEEDED","ACCEPTED","DELIVERED","PUBLISHED"} else "unknown"
                if answer:
                    current["result"] = answer["result"]
                current["last_error"] = error
                current["updated_at"] = self.clock()
                current["revision"] += 1
                self.store.put_job(current,c)
        self._sync_queue_job(current)
        return current

    def request_result_correction(self, machine_id, job_id, revision, expected_result_sha256, request_key, by):
        from .result_correction import request
        local = self.local_runtime(machine_id)
        if local is not None:
            with local.lock:
                return request(self, machine_id, job_id, revision, expected_result_sha256, request_key, by)
        return request(self, machine_id, job_id, revision, expected_result_sha256, request_key, by)

    def answer_clarification(self, machine_id, job_id, revision, question_id, expected_question_sha256, request_key, answer_text, by):
        from .clarification_manager import request
        local = self.local_runtime(machine_id)
        if local is not None:
            with local.lock:
                return request(self, machine_id, job_id, revision, question_id, expected_question_sha256, request_key, answer_text, by)
        return request(self, machine_id, job_id, revision, question_id, expected_question_sha256, request_key, answer_text, by)

    def continue_conversation(self, machine_id, job_id, revision, expected_observation_sha256, request_key, message_text, by):
        from .continuation_messages import request
        args = (self, machine_id, job_id, revision, expected_observation_sha256, request_key, message_text, by)
        local = self.local_runtime(machine_id)
        if local is not None:
            with local.lock:
                return request(*args)
        return request(*args)

    def refresh_job(self, machine_id, job_id, by):
        local = self.local_runtime(machine_id)
        if local is not None:
            with local.lock:
                return self._refresh_job(machine_id, job_id, by)
        return self._refresh_job(machine_id, job_id, by)

    def _refresh_job(self, machine_id, job_id, by):
        if job_id.startswith("queued-") and self.db is not None:
            primary = self.db.job(job_id.removeprefix("queued-"))
            if primary is None or json.loads(primary["target_json"]).get("machine_id") != machine_id:
                raise RemoteMachineError("not_found","Encargo no encontrado")
            return self._queued_view(primary)
        machine,job = self.store.machine(machine_id),self.store.job(job_id)
        if job["machine_id"]!=machine_id:
            raise RemoteMachineError("not_found","Encargo no encontrado en esta máquina")
        from .local_queue_recovery import pending
        if self.db is not None and job.get('primary_job_id') and pending(self,self.db.job(job['primary_job_id'])):
            return {**job,'status':'queued','local_preclaim_recovery':True}
        identity = job["identity"]
        requested_cursor = job.get("return_cursor", "")
        requested_clarification_cursor = job.get("clarification_cursor", "")
        if job["backend"] != "control":
            self._closures().register_dispatch(identity)
        from .native_executor import NativeExecutionError
        from .native_agent_contract import NativeContractError
        error, value, saved = "", None, None
        phase = 'observation'
        try:
            query = {"dispatch_id":job_id}
            if requested_cursor:
                query["cursor"] = requested_cursor
            if requested_clarification_cursor:
                query["clarification_cursor"] = requested_clarification_cursor
            answer = self._call(machine,identity["project_id"],"results",agent=identity["agent_id"],thread=identity["thread_id"],payload=query)
            phase = 'protocol'
            if not isinstance(answer, dict) or not isinstance(answer.get("result"), dict):
                raise ValueError('Invalid result envelope')
            value = answer["result"]
            if value.get("dispatch_id") != job_id:
                raise RemoteMachineError("identity","El recibo no corresponde al envío seleccionado")
            if job["backend"] == "control":
                control = value.get("control")
                if not isinstance(control,dict) or not re.fullmatch(r"[0-9a-f]{64}",str(control.get("control_sha256",""))):
                    raise RemoteMachineError("protocol","Falta la identidad CONTROL del envío; no hay cierre ni dependencias liberadas")
                pinned = {**identity,"control_sha256":control["control_sha256"]}
                if "control_sha256" in identity and identity != pinned:
                    raise RemoteMachineError("identity","El recibo cambió la identidad CONTROL del envío")
                identity = pinned
            receipt = {"schema":"aiorq-remote-receipt/1", "identity":identity,
                       "receipt_id":value.get("receipt_id"), "sequence":value.get("sequence"),
                       "technical_status":value.get("technical_status"),"summary":value.get("summary"),
                       "evidence":value.get("evidence",[]),"control":value.get("control")}
            from .remote_closure import receipt_payload
            # Validate all bytes BEFORE fixing a first CONTROL identity. An
            # invalid first receipt must not poison an otherwise empty closure.
            phase = 'receipt'
            receipt_payload(identity,receipt)
            if not isinstance(value.get("cursor", ""),str) or len(value.get("cursor", ""))>4096 or type(value.get("has_more",False)) is not bool:
                raise RemoteMachineError("protocol","Cursor de retorno no válido")
            self._closures().register_dispatch(identity)
            saved = self._closures().record_receipt(identity,receipt)
        except NativeExecutionError as exc:
            from .agent_inbox import transport_diagnostic_text
            code = exc.code if exc.code in ('native_access_unavailable', 'native_transport_unavailable') else 'native_protocol_identity'
            message = ('Transporte nativo inaccesible o no disponible' if code != 'native_protocol_identity'
                       else 'Protocolo o identidad nativa no válidos')
            error = '[' + code + '] ' + message + '; conserva el mismo intento'
            if code != 'native_protocol_identity':
                error += transport_diagnostic_text(getattr(exc, 'diagnostic', None))
        except NativeContractError:
            error = '[native_protocol_identity] Retorno nativo no correlacionado; conserva el mismo intento'
        except (RemoteMachineError,ValueError) as exc:
            if isinstance(exc,RemoteMachineError):
                error = str(exc)
            elif phase == 'receipt':
                error = "Recibo inválido; no se aplica ni se libera ninguna dependencia"
            else:
                error = '[observation_protocol] Respuesta de observación no válida; conserva el mismo intento'
        with self.store.lock,self.store.connect() as c:
            current = self.store.job(job_id,c)
            if saved is not None:
                # Duplicate/late receipts may return the current newer closure.
                current["identity"] = saved["identity"]
                current["status"] = saved["technical_status"]
                if saved["receipt_id"] == value["receipt_id"]:
                    current["result"] = value
                    from .result_correction import observe
                    observe(self, job_id, value, c)
                    from .clarification_manager import observe as observe_clarification, history_page
                    observe_clarification(self, job_id, value, c)
                    from .continuation_messages import observe as observe_continuation
                    observe_continuation(self, job_id, value, c)
                    clarification_page = history_page(value, job_id)
                    if clarification_page is not None and current.get("clarification_cursor", "") == requested_clarification_cursor:
                        current["clarification_cursor"] = clarification_page["cursor"] if clarification_page["has_more"] else ""
                    # Opaque cursors are not numerically comparable. A response
                    # for an obsolete starting position cannot rewind progress.
                    if current.get("return_cursor", "") == requested_cursor:
                        current["return_cursor"] = value.get("cursor", requested_cursor)
                current["last_error"] = ""
                current["return_failures"] = 0
                current["return_last_attempt"] = self.clock()
                current["return_next_check"] = self.clock() + RETURN_POLL_SECONDS
            elif current["revision"] == job["revision"]:
                current["last_error"] = error
                # Only a failure for the still-current observation advances
                # backoff. A late failed request cannot overwrite newer success.
                failures = current.get("return_failures", 0) + 1
                delay = RETURN_POLL_SECONDS * 2 ** min(failures - 1, 6)
                current["return_failures"] = failures
                current["return_last_attempt"] = self.clock()
                current["return_next_check"] = self.clock() + delay
            current["revision"] += 1
            current["updated_at"] = self.clock()
            self.store.put_job(current,c)
        self._sync_queue_job(current)
        return current

    def accept_job(self, machine_id, job_id, revision, by, evidence):
        return self._decide_job(machine_id, job_id, revision, by, evidence, accept=True)

    def reject_job(self, machine_id, job_id, revision, by, evidence):
        """Record an operator rejection, without undoing sent work or technical proof."""
        return self._decide_job(machine_id, job_id, revision, by, evidence, accept=False)

    def _decide_job(self, machine_id, job_id, revision, by, evidence, *, accept):
        job = self.store.job(job_id)
        if job["machine_id"]!=machine_id:
            raise RemoteMachineError("not_found","Encargo no encontrado en esta máquina")
        try:
            closures = self._closures()
            closure = closures.get(job_id)
            identity = job.get("identity")
            if (not isinstance(identity, dict) or identity != closure["identity"]
                    or job.get("id") != job_id or identity.get("dispatch_id") != job_id
                    or identity.get("machine_id") != machine_id):
                raise RemoteMachineError("identity", "La identidad del encargo y del recibo no coincide; no se registró la decisión")
            if self.db is not None and job.get("primary_job_id"):
                primary = self.db.job(job["primary_job_id"])
                try:
                    target = json.loads(primary["target_json"] or "{}") if primary is not None else None
                except (TypeError, ValueError):
                    target = None
                if (primary is None or not isinstance(target, dict) or target.get("mode") != "remote_machine"
                        or any(identity.get(k) != target.get(k) for k in ("machine_id", "project_id", "agent_id", "thread_id"))
                        or any(identity.get(k) != primary[k] for k in ("project_id", "agent_id", "task_id"))):
                    raise RemoteMachineError("identity", "La identidad de la ejecución principal no coincide con el recibo; no se registró la decisión")
            operation = closures.accept if accept else closures.reject
            result = operation(job_id,revision,by,evidence)
        except ValueError as e:
            from .remote_closure import ClosureConflict
            raise RemoteMachineError("revision_conflict" if isinstance(e,ClosureConflict) else "invalid",str(e)) from None
        try:
            self._sync_queue_job(job)
        except (ValueError, TypeError, KeyError):
            # The decision is already durable in its owner store. A failed queue
            # projection cannot be described as a rollback or a new decision.
            raise RemoteMachineError("projection_pending", "La decisión de revisión quedó registrada, pero no se pudo actualizar su proyección en la cola. Consulta el recibo conservado y concilia el diagnóstico; no registres otra decisión para reparar la vista.") from None
        return result

    def refresh_due(self):
        """Passive return only, one scheduler callback and one process lock.

        Pausing dispatch keeps reconciliation running; disabling a machine stops
        background network reads. No poll wakes a model or replays a dispatch.
        """
        if not self._refresh_lock.acquire(blocking=False):
            return
        try:
            blocked = []
            for machine in self.list_machines():
                if machine["status"] == "disabled":
                    continue
                # This is a passive transport loop, not the GUI projection. The
                # latter also reads every local/queued target and result. A bad
                # unrelated local record must not prevent healthy remote returns.
                with self.store.connect() as c:
                    ids = [row[0] for row in c.execute(
                        "SELECT id FROM remote_jobs WHERE machine_id=? ORDER BY rowid DESC", (machine["id"],))]
                for jid in ids:
                    try:
                        job = self.store.job(jid)
                        if not isinstance(job, dict) or job.get('id') != jid or job.get('machine_id') != machine['id']:
                            raise ValueError('Retained remote identity mismatch')
                        value = job.get('result') or {}
                        if (job["status"] in {"succeeded", "failed"}
                                or value.get('phase') == NATIVE_RETIREMENT_PHASE and value.get('receipt_id')):
                            self._sync_queue_job(job)  # retained completion after restart; no network/send
                            continue
                        due = job.get("return_next_check", job["updated_at"] + RETURN_POLL_SECONDS)
                        if self.clock() < due:
                            continue
                        self.refresh_job(machine["id"], jid, "scheduled-return")
                    except (ValueError, TypeError, KeyError, AttributeError):
                        # Preserve the invalid record and its ownership. Do not
                        # reset backoff, resend, release or infer success. SQL /
                        # storage failures remain global failures, not bad rows.
                        blocked.append(jid)
            if blocked:
                # Healthy results are reconciled before any diagnostic write.
                # Failure to persist that warning still surfaces as a DB error.
                for jid in blocked:
                    self._return_record_error(jid)
                raise RemoteMachineError('partial_return',
                    'Retorno parcial: hay registros sin conciliar; se conservaron sus datos y reservas y se comprobaron los demás encargos')
        finally:
            self._refresh_lock.release()

    def _return_record_error(self, jid):
        if self.db is None:
            return
        safe_id = jid if isinstance(jid,str) and re.fullmatch(r'remote-[0-9a-f]{32}',jid) else 'identidad no verificable'
        message = ('Retorno remoto bloqueado (' + safe_id + '): concilia el registro retenido y su vínculo con la cola. '
                   'Datos, reservas y aceptación conservados; no se repite el envío. Los demás retornos continúan.')
        # One durable fixed diagnostic per retained dispatch, with no raw JSON,
        # exception, output or credential. A repeated clock tick is not a new error.
        with self.db.tx() as c:
            if c.execute('SELECT 1 FROM events WHERE kind=? AND message=? LIMIT 1',
                         ('remote_return_error',message)).fetchone() is None:
                self.db.event(None,'remote_return_error',message,c)


    def bind_queue(self, db, on_enqueue=lambda: None):
        """The existing app DB/Dispatcher is the only producer of remote work."""
        self.db, self.on_enqueue = db, on_enqueue
        db.prepare_remote_sessions = self.prepare_queued_sessions
        from .goal_lanes import distinct, lane, resources
        db.lane_for_job=lambda a,b:distinct(lane(self,a),lane(self,b))
        db.lane_resources=lambda j:resources(self,j)
        db.remote_ready = self.queue_ready
        db.remote_completion_valid = self.queue_completion_valid
        return self

    def _queue_required(self):
        if self.db is None:
            raise RemoteMachineError("unavailable", "La cola principal no está conectada; no se envía por una vía alternativa")

    def _submission(self, machine_id, payload, *, active=False):
        if not isinstance(payload,dict) or set(payload)-{"project_id","agent_id","thread_id","title","instructions","criteria","dependencies"}:
            raise RemoteMachineError("invalid","Datos de encargo no válidos")
        machine = self.store.machine(machine_id)
        if active and machine["status"] != "ready":
            raise RemoteMachineError("paused","La máquina no está habilitada para nuevos envíos")
        project,agent = (_identifier(payload.get(k),k) for k in ("project_id","agent_id"))
        if project not in machine["projects"] or agent not in machine["agents"].get(project,[]):
            raise RemoteMachineError("unauthorized","Proyecto/agente no autorizado en esta máquina")
        thread = payload.get("thread_id")
        if not isinstance(thread,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}",thread):
            raise RemoteMachineError("invalid","Hilo remoto no válido")
        self._binding(machine,project,agent,thread)
        for field,limit in (("title",500),("instructions",64000)):
            value = payload.get(field)
            if not isinstance(value,str) or not value.strip() or len(value.encode())>limit:
                raise RemoteMachineError("invalid","Título/instrucciones no válidos")
        criteria = payload.get("criteria")
        if not isinstance(criteria,list) or not 1 <= len(criteria) <= 100 or not all(isinstance(x,str) and x.strip() and len(x.encode())<=2000 for x in criteria):
            raise RemoteMachineError("invalid","Criterios de encargo no válidos")
        deps = payload.get("dependencies",[])
        if not valid_dependencies(deps, limit=100):
            raise RemoteMachineError("invalid","Dependencias no válidas")
        return {"mode":"remote_machine","machine_id":machine_id,"project_id":project,"agent_id":agent,
                "thread_id":thread,"remote_dependencies":deps}

    def _queued_view(self, row):
        from .db import cancellation_action
        send = self.db.one("SELECT state FROM intents WHERE job_id=? AND kind='send_prompt'", (row["id"],))
        can_cancel = cancellation_action(row["status"], send["state"] if send else None, row["sent_at"],
                                         row["attempts"], self.db.rejected_attempts(row["id"])) is not None
        target = json.loads(row["target_json"])
        return {"id":"queued-"+row["id"],"primary_job_id":row["id"],"machine_id":target["machine_id"],"can_cancel":can_cancel,
                "identity":{"machine_id":target["machine_id"],"project_id":row["project_id"],"agent_id":row["agent_id"],
                            "thread_id":target["thread_id"],"task_id":row["task_id"],"dispatch_id":"not-dispatched"},
                "title":row["title"],"instructions":row["instructions"],"criteria":json.loads(row["criteria_json"]),
                "dependencies":target.get("remote_dependencies",[]),"status":row["status"],"created_at":row["created_at"],
                "updated_at":row["updated_at"],"last_error":row["status_detail"] or "","revision":1,"result":None,"closure":None}

    def enqueue(self, machine_id, payload, request_key, by, *, source_channel=None, local_deployment=None, supervision="project"):
        self._queue_required()
        target = self._submission(machine_id,payload,active=True)
        submission = {"payload":payload,"by":by}
        if supervision not in ("project","direct","gemma"):
            raise RemoteMachineError("invalid","Modo de seguimiento desconocido")
        if supervision != "project":
            submission["supervision"] = supervision
        if local_deployment is not None:
            raise RemoteMachineError("unavailable", "No hay una receta de instalación autorizada.")
        if source_channel is not None:
            if (not isinstance(source_channel,dict) or set(source_channel)!={"channel","fingerprint","request_id"}
                    or not all(isinstance(v,str) and v for v in source_channel.values())):
                raise RemoteMachineError("invalid","Origen Git no válido")
            target["source_channel"] = dict(source_channel)
            submission["source_channel"] = dict(source_channel)
        digest = hashlib.sha256(canonical(submission)).hexdigest()
        target["submission_sha256"] = digest
        def save(c):
            key = "remotequeue:"+machine_id+":"+request_key
            with self.db.tx() as tx:
                existing = tx.execute("SELECT * FROM jobs WHERE dedup_key=?",(key,)).fetchone()
                if existing:
                    if json.loads(existing["target_json"]).get("submission_sha256") != digest:
                        raise RemoteMachineError("conflict","La solicitud ya corresponde a otro encargo")
                    return self._queued_view(existing)
                jid,_ = self.db.create_job(dedup_key=key,project_id=payload["project_id"],agent_id=payload["agent_id"],
                    title=payload["title"],instructions=payload["instructions"],criteria=payload["criteria"],
                    created_by=by,target=target,c=tx)
                runtime = getattr(self, "goal_runtime", None)
                if runtime is not None:
                    from .task_supervision import attach
                    attach(runtime, tx, jid, supervision)
                elif supervision == "gemma":
                    raise RemoteMachineError("invalid", "Supervisor local no disponible")
                return self._queued_view(self.db.job(jid))
        value = self._mutate("enqueue:"+machine_id,request_key,submission,save)
        self.on_enqueue()
        return value

    def schedule(self, machine_id, payload, spec, activate, request_key, by):
        self._queue_required()
        if type(activate) is not bool:
            raise RemoteMachineError("invalid","Activación no válida")
        target = self._submission(machine_id,payload,active=activate)
        spec.validate()
        digest = hashlib.sha256(canonical({"payload":payload,"spec":spec.to_json(),"activate":activate,"by":by})).hexdigest()
        target["submission_sha256"] = digest
        from . import scheduling
        def save(c):
            key = "remotequeue:"+machine_id+":"+request_key
            with self.db.tx() as tx:
                self._schedule_receipts(tx)
                existing = tx.execute("SELECT * FROM schedules WHERE create_key=?",(key,)).fetchone()
                if existing:
                    previous = self.db.task_revision(existing["task_id"],c=tx)
                    if json.loads(previous["target_json"]).get("submission_sha256") != digest:
                        raise RemoteMachineError("conflict","La solicitud ya corresponde a otro horario o encargo")
                    sid = existing["id"]
                else:
                    rev = {"title":payload["title"],"objective":payload["title"],"agent_id":payload["agent_id"],"target":target,
                           "priority":0,"depends_on":[],"instructions":payload["instructions"],"criteria":payload["criteria"]}
                    sid,_ = scheduling.create(self.db,create_key=key,project_id=payload["project_id"],rev=rev,
                                              spec=spec,activate=activate,by=by,at=self.clock())
            return next(x for x in self.list_schedules(machine_id) if x["id"]==sid)
        value = self._mutate("schedule:"+machine_id,request_key,{"digest":digest},save)
        self.on_enqueue()
        return value

    def list_schedules(self, machine_id):
        self._queue_required()
        self.store.machine(machine_id)
        out = []
        for row in self.db.rows("SELECT s.*,t.project_id,t.revision AS task_revision,r.title,r.agent_id,r.target_json,r.instructions,r.criteria_json FROM schedules s JOIN tasks t ON t.id=s.task_id JOIN task_revisions r ON r.task_id=t.id AND r.revision=t.revision ORDER BY s.created_at DESC"):
            target = json.loads(row["target_json"])
            if target.get("mode")=="remote_machine" and target.get("machine_id")==machine_id:
                item = dict(row);item["target"]=target
                item["base_revision"] = f"{row['task_revision']}.{row['revision']}"
                item["payload"] = {"project_id":row["project_id"],"agent_id":row["agent_id"],
                    "thread_id":target["thread_id"],"title":row["title"],"instructions":row["instructions"],
                    "criteria":json.loads(row["criteria_json"]),"dependencies":target.get("remote_dependencies",[])}
                out.append(item)
        return out

    @staticmethod
    def _schedule_receipts(c):
        # Created only in an explicitly requested schedule mutation, never during
        # app construction or a GET. The receipt and edit commit atomically.
        c.execute("CREATE TABLE IF NOT EXISTS remote_schedule_edits (scope TEXT NOT NULL, key TEXT NOT NULL, digest TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(scope,key))")

    def get_schedule(self, machine_id, schedule_id):
        item = next((x for x in self.list_schedules(machine_id) if x["id"] == schedule_id), None)
        if item is None:
            raise RemoteMachineError("not_found", "Horario remoto no encontrado en esta máquina")
        return item

    def edit_schedule(self, machine_id, schedule_id, payload, spec, activate, revision, request_key, by):
        """Revise the existing schedule atomically; sent occurrences remain immutable."""
        self._queue_required()
        if type(activate) is not bool or not isinstance(revision,str) or not re.fullmatch(r"[1-9][0-9]*\.[1-9][0-9]*",revision):
            raise RemoteMachineError("invalid", "Activación o revisión de horario no válida")
        spec.validate()
        request = {"payload":payload,"spec":spec.to_json(),"activate":activate,"revision":revision,"by":by}
        digest = hashlib.sha256(canonical(request)).hexdigest()
        scope = "edit-schedule:"+machine_id+":"+schedule_id
        from . import scheduling
        def save(_):
            with self.db.tx() as c:
                self._schedule_receipts(c)
                recorded = c.execute("SELECT digest,result FROM remote_schedule_edits WHERE scope=? AND key=?",(scope,request_key)).fetchone()
                if recorded:
                    if recorded["digest"] != digest:
                        raise RemoteMachineError("conflict", "La solicitud ya corresponde a otra edición")
                    return json.loads(recorded["result"])
                current = self.get_schedule(machine_id,schedule_id)
                if current["base_revision"] != revision:
                    raise RemoteMachineError("revision_conflict", "El horario o la tarea cambió; se conserva tu borrador")
                target = self._submission(machine_id,payload,active=activate)
                if payload["project_id"] != current["project_id"]:
                    raise RemoteMachineError("invalid", "El proyecto del horario es inmutable; clona para elegir otro proyecto")
                # Keep the original create receipt separate from mutable content.
                # Timing-only changes must not supersede queued task occurrences.
                if "submission_sha256" in current["target"]:
                    target["submission_sha256"] = current["target"]["submission_sha256"]
                old = scheduling.rev_dict(self.db.task_revision(current["task_id"],c=c))
                rev = {**old,"title":payload["title"],"objective":payload["title"],"agent_id":payload["agent_id"],
                       "target":target,"instructions":payload["instructions"],"criteria":payload["criteria"]}
                changed = scheduling.edit(self.db,schedule_id,expected_revision=revision,rev=rev,spec=spec,by=by,at=self.clock())
                if changed.get("error"):
                    raise RemoteMachineError("revision_conflict" if changed["error"]=="stale" else "not_found", "No se aplicó la edición del horario")
                updated = self.get_schedule(machine_id,schedule_id)
                state_changed = False
                if activate and updated["state"] != "active":
                    if scheduling.resume(self.db,schedule_id,by,self.clock()) != "ok":
                        raise RemoteMachineError("invalid", "No queda un instante futuro válido para activar el horario")
                    state_changed = True
                elif not activate and updated["state"] == "active":
                    if scheduling.pause(self.db,schedule_id,by) != "ok":
                        raise RemoteMachineError("revision_conflict", "El estado del horario cambió")
                    state_changed = True
                if state_changed:
                    c.execute("UPDATE schedules SET revision=revision+1 WHERE id=?",(schedule_id,))
                    c.execute("INSERT INTO schedule_revisions VALUES(?,?,?,?,?)",(schedule_id,updated["revision"]+1,updated["spec_json"],by,self.clock()))
                result = self.get_schedule(machine_id,schedule_id)
                result["superseded"] = changed["superseded"]
                c.execute("INSERT INTO remote_schedule_edits VALUES(?,?,?,?)",(scope,request_key,digest,canonical(result).decode()))
                return result
        result = self._mutate(scope,request_key,request,save)
        self.on_enqueue()
        return result

    def schedule_action(self, machine_id, schedule_id, action, revision, by):
        self._queue_required()
        from . import scheduling
        with self.db.tx() as c:
            row = next((x for x in self.list_schedules(machine_id) if x["id"]==schedule_id),None)
            if row is None:
                raise RemoteMachineError("not_found","Horario remoto no encontrado")
            if type(revision) is not int or row["revision"] != revision:
                raise RemoteMachineError("revision_conflict","El horario cambió; recarga antes de continuar")
            if action=="pause":
                result = scheduling.pause(self.db,schedule_id,by)
            elif action=="resume":
                if self.store.machine(machine_id)["status"]!="ready":
                    raise RemoteMachineError("paused","Verifica y habilita la máquina antes de reanudar")
                result = scheduling.resume(self.db,schedule_id,by,self.clock())
            elif action=="skip":
                result = scheduling.skip_next(self.db,schedule_id,by)
            else:
                raise RemoteMachineError("invalid","Acción de horario no admitida")
            if result!="ok":
                raise RemoteMachineError("invalid","El horario no admite esa acción o ha finalizado")
            c.execute("UPDATE schedules SET revision=revision+1 WHERE id=?",(schedule_id,))
            c.execute("INSERT INTO schedule_revisions VALUES(?,?,?,?,?)",(schedule_id,revision+1,row["spec_json"],by,self.clock()))
        return next(x for x in self.list_schedules(machine_id) if x["id"]==schedule_id)

    def queue_ready(self, job, *, session_required=True, before_send=False):
        try:
            goal=self.db.one('SELECT g.* FROM goals g JOIN goal_attempts a ON a.goal=g.id WHERE a.job=?',(job['id'],))
            if goal:
                cycle = json.loads(goal["authority"]).get("cycle")
                if cycle:
                    from .goal_cycles import gate, start_version, writer_identity
                    reason = gate(self.cfg, self.db, goal, cycle)
                    if reason:
                        return False, reason
                    local = self.local_runtime(goal["machine"])
                    if writer_identity(local) != cycle["writer"]:
                        return False, "Cambió la identidad del ejecutor autorizado."
                    try:
                        start_version(self.db, goal, local.config.project_path, cycle)
                        if before_send:
                            from .goal_cycles import sandbox_probe
                            sandbox_probe()
                    except ValueError as exc:
                        return False, str(exc)
                observed_initial = json.loads(goal['authority']).get('ordinary_job') == job['id']
                if (goal['paused'] and not observed_initial) or goal['state']!='active':return False,'El objetivo está en pausa o ya no está activo.'
                work=json.loads(goal['authority']).get('work_branch')
                if work:
                    from .goal_git import identity
                    runtime=self.local_runtime(goal['machine'])
                    if not runtime or identity(runtime.config.project_path)[1]!=work:return False,'La rama del ejecutor ya no coincide con el objetivo aprobado.'
            target = json.loads(job["target_json"] or "{}")
            if target.get("supervised_git_origin"):
                origin = self.db.job(target["supervised_git_origin"])
                auth = json.loads(goal["authority"]) if goal else {}
                if (not origin or auth.get("ordinary_job") != origin["id"] or origin["task_id"] != job["task_id"]
                        or origin["task_revision"] != job["task_revision"] or origin["project_id"] != job["project_id"]
                        or origin["agent_id"] != job["agent_id"]):
                    return False, "No se acredita la orden Git original de la continuación"
                original_target = json.loads(origin["target_json"])
                if (not original_target.get("source_channel") or self.git_channel_guard is None
                        or any(original_target.get(k) != target.get(k) for k in ("machine_id","thread_id","remote_dependencies"))):
                    return False, "No se acredita el destino de la orden Git"
                allowed, reason = self.git_channel_guard(original_target["source_channel"])
                if not allowed:
                    return False, reason
            if "source_channel" in target:
                if self.git_channel_guard is None:
                    return False,"No está conectado el propietario del canal Git"
                allowed,reason=self.git_channel_guard(target["source_channel"])
                if not allowed:return False,reason
            if 'local_deployment' in target:
                from .local_deployments import ready
                allowed, reason = ready(self.cfg, self.db, job, target)
                if not allowed:
                    return False, reason
            machine = self.store.machine(target["machine_id"])
            if machine["status"] != "ready":
                return False,"Máquina remota pausada, deshabilitada o pendiente de verificar"
            if job["project_id"] not in machine["projects"] or job["agent_id"] not in machine["agents"].get(job["project_id"],[]):
                return False,"El destino remoto ya no está autorizado"
            if machine.get('transport') == 'local' and session_required:
                local = self.local_runtime(machine['id'])
                if local is None:
                    return False, 'Puente local no disponible; concilia su estado'
                local_ready, reason = local.ready()
                if not local_ready:
                    return False, reason
            self._binding(machine,job["project_id"],job["agent_id"],target["thread_id"])
            if not self._closures().dependencies_ready(target.get("remote_dependencies",[]),job["project_id"]):
                return False,"Esperando dependencias remotas con evidencia y aceptación válidas"
            return True,""
        except (RemoteMachineError,ValueError,KeyError,TypeError):
            return False,"No se puede verificar el destino o sus dependencias remotas"

    def queue_completion_valid(self, job):
        try:
            target = json.loads(job["target_json"] or "{}")
            with self.store.connect() as c:
                matches = [json.loads(x[0]) for x in c.execute("SELECT data FROM remote_jobs")
                           if json.loads(x[0]).get("primary_job_id")==job["id"]]
            if len(matches)!=1:
                return False
            remote = matches[0]
            identity = remote["identity"]
            if any(identity[k]!=target[k] for k in ("machine_id","project_id","agent_id","thread_id")) or identity["task_id"]!=job["task_id"]:
                return False
            return bool(self._closures().get(remote["id"])["dependency_satisfied"])
        except (ValueError,KeyError,TypeError):
            return False

    def dispatch_queued(self, job_id):
        self._queue_required()
        job = self.db.job(job_id)
        if job is None:
            raise RemoteMachineError("not_found","Encargo no encontrado en la cola")
        target = json.loads(job["target_json"] or "{}")
        if target.get("mode")!="remote_machine":
            raise RemoteMachineError("invalid","El encargo no pertenece al adaptador remoto")
        if job["status"] in {"succeeded","failed","cancelled"}:
            return dict(job)
        with self.db.tx() as c:
            current = self.db.job(job_id)
            intent = self.db.intent(job_id,"send_prompt")
            # Re-read the effect intent under the same transaction as attempts.
            # Parallel dispatcher/recovery calls share one counted claim.
            if intent["state"]=="planned":
                from .local_queue_recovery import plan
                if self.local_bridge is not None and target.get('machine_id')==self.local_bridge.config.machine_id:
                    recovery=plan(self,current)
                    if recovery is not None:
                        held={r['resource'] for r in self.db.reservations() if r['job_id']==job_id}
                        if held!=set(self.db.resources(current)):
                            return dict(current)  # only reserve_next may choose this first delivery
                if current["cancel_requested"]:
                    self.db.update_job(job_id,c,status="cancelled",finished_at=self.clock(),status_detail="Cancelado antes del envío remoto")
                    self.db.release(job_id,c)
                    return dict(self.db.job(job_id))
                ready,detail = self.queue_ready(current, before_send=True)
                if not ready:
                    self.db.update_job(job_id,c,status="queued",status_detail=detail)
                    self.db.release(job_id,c)
                    return dict(self.db.job(job_id))
                if self.db.defer_unaccepted_dependencies(job_id, c):
                    return dict(self.db.job(job_id))
                detail = {"machine_id": target["machine_id"]}
                machine = self.store.machine(target["machine_id"])
                binding = self._binding(machine,current["project_id"],current["agent_id"],target["thread_id"])
                if (binding.get("backend") == "codex" and binding.get("session_policy") == OPEN_PROJECT_SESSION
                        and "local_deployment" not in target and "supervised_git_origin" not in target
                        and not c.execute("SELECT 1 FROM goal_attempts WHERE job=?", (job_id,)).fetchone()):
                    detail["session_policy"] = OPEN_PROJECT_SESSION
                if self.cfg.prepare_tickets and self.local_runtime(target["machine_id"]) is not None:
                    from .ticket_preparation import note_digest, read_note
                    note = read_note(self.db, current)
                    if note:
                        detail["ticket_note_sha256"] = note_digest(note)
                self.db.set_intent(job_id,"send_prompt","in_flight",detail,c)
                self.db.update_job(job_id,c,status="sending",sent_at=self.clock(),attempts=current["attempts"]+1)
        payload = {"project_id":job["project_id"],"agent_id":job["agent_id"],"thread_id":target["thread_id"],
                   "title":job["title"],"instructions":job["instructions"],"criteria":json.loads(job["criteria_json"]),
                   "dependencies":target.get("remote_dependencies",[])}
        try:
            remote = self.dispatch(target["machine_id"],payload,"queued-job-"+job_id,job["created_by"],
                                   primary_job_id=job_id,task_id=job["task_id"])
            self._sync_queue_job(remote)
        except RemoteMachineError as exc:
            # No alternative sender or blind retry. The intent stays owned until
            # the registered destination is restored/reconciled explicitly.
            self.db.update_job(job_id,status="uncertain",status_detail=str(exc))
        return dict(self.db.job(job_id))

    def _sync_queue_job(self, remote):
        if self.db is None or not remote.get("primary_job_id"):
            return
        jid = remote["primary_job_id"]
        try:
            closure = self._closures().get(remote["id"])
        except ValueError:
            closure = None
        if (remote.get('result') or {}).get('phase') == NATIVE_RETIREMENT_PHASE:
            self._sync_native_withdrawal(remote, closure)
            return
        with self.db.tx() as c:
            job = self.db.job(jid)
            if job is None or job['status'] == 'cancelled':
                return
            target = json.loads(job['target_json'] or '{}')
            if (target.get('mode') != 'remote_machine'
                    or any(remote['identity'][k] != target.get(k) for k in ('machine_id','project_id','agent_id','thread_id'))
                    or remote['identity']['task_id'] != job['task_id']
                    or remote['identity']['dispatch_id'] != remote['id']):
                raise RemoteMachineError('identity', 'El retorno no coincide con la intención de la cola principal')
            from .local_queue_recovery import pending
            if pending(self,job):
                return  # a passive old observation cannot undo explicit recovery
            previous = json.loads(job['result_json'] or '{}')
            execution = previous.get('execution')
            finished_test = bool(execution and execution.get('policy') in EXECUTION_POLICIES
                                 and execution.get('dispatch_id') == remote['id']
                                 and execution.get('state') == 'finished')
            accepted = bool(closure and closure['dependency_satisfied'])
            proof = bool(closure and closure['integrity'] and closure.get('receipt')
                         and closure['identity'] == remote['identity']
                         and closure['technical_status'] in {'succeeded','failed'}
                         and remote['status'] == closure['technical_status'] and not remote.get('last_error')
                         and (remote.get('result') or {}).get('receipt_id') == closure['receipt_id']
                         and (remote.get('result') or {}).get('sequence') == closure['sequence']
                         and any(e['kind'] in {'result','tests'} for e in closure['receipt']['evidence']))
            execution_policy = self.git_execution_test(job,target) if callable(self.git_execution_test) else None
            if 'local_deployment' in target:
                execution_policy = None
            if (proof and not target.get('source_channel') and not target.get('local_deployment')
                    and native_terminal_receipt(remote, closure['receipt'])):
                execution_policy = 'native_execution'
            if proof and open_session_rejected_receipt(remote, closure['receipt']):
                execution_policy = 'native_execution'
            scoped_test = execution_policy in EXECUTION_POLICIES
            newly_finished_test = bool(not finished_test and job['status'] not in {'succeeded','failed'}
                                       and proof and scoped_test)
            if newly_finished_test:
                execution = {'policy':execution_policy,'state':'finished','turn_released':True,
                             'dispatch_id':remote['id'],'receipt_sha256':closure['receipt_sha256'],
                             'technical_status':closure['technical_status'],'finished_at':job['finished_at'] or self.clock()}
                finished_test = True
            if finished_test and proof:
                from .native_report_recovery import applied
                execution = applied(self, job, remote, closure, execution)
            if finished_test:
                # Completion is durable even when later evidence invalidates acceptance.
                # Never reacquire this turn, replay this send, or release a successor's turn.
                terminal = True
                status = execution['technical_status']
                detail = ('Ejecución terminada; turno libre; entrega aceptada con evidencia íntegra' if accepted else
                          'Ejecución terminada; turno libre; entrega pendiente de revisión')
            else:
                if job['status'] == 'failed' or job['status'] == 'succeeded' and accepted:
                    return
                terminal = bool(accepted or remote['status'] == 'failed' and 'source_channel' not in target and 'local_deployment' not in target)
                status = ('succeeded' if accepted else 'failed' if remote['status'] == 'failed' else
                          'uncertain' if remote['status'] in {'unknown','dispatching'} else
                          'blocked' if remote['status'] in {'blocked','succeeded'} else 'running')
                if ('source_channel' in target or 'local_deployment' in target) and remote['status'] == 'failed' and not accepted:
                    status = 'uncertain'  # no valid correlated terminal proof, so retain this turn
                detail = ('Entrega remota aceptada con evidencia íntegra' if status == 'succeeded' else
                          'Éxito técnico remoto; falta aceptar la entrega' if remote['status'] == 'succeeded' else
                          remote.get('last_error') or 'Esperando retorno remoto vinculado; no se repite el envío')
            if closure and closure['acceptance'] == 'REJECTED':
                detail = ('Ejecución terminada; turno libre; entrega rechazada por el revisor' if finished_test else
                          'Entrega remota rechazada; se conserva el resultado técnico, sin reenviar')
            result = {'ok':accepted,'data':{'summary':(closure.get('receipt') or {}).get('summary',detail) if closure else detail},
                      'remote_dispatch_id':remote['id'],'technical_status':remote['status'],
                      'acceptance':closure['acceptance'] if closure else 'NOT_REVIEWED'}
            if finished_test:
                result['execution'] = execution
            if previous == result and job['status'] == status and job['status_detail'] == detail:
                return
            if job['status'] == 'succeeded' and not finished_test:
                self.db.event(jid,'remote_acceptance_invalidated', 'Aceptación retirada por el revisor; no se deshacen trabajos ya enviados ni se recuperan reservas ajenas' if closure and closure['acceptance'] == 'REJECTED' else 'Nueva evidencia requiere revisión; no se reenvía ni se recuperan reservas ajenas',c)
            self.db.update_job(jid,c,status=status,status_detail=detail,
                               finished_at=execution['finished_at'] if finished_test else self.clock() if terminal else None,
                               result_json=json.dumps(result))
            detail_fields = {'machine_id': remote['machine_id'], 'remote_dispatch_id': remote['id']}
            if remote.get("session_policy") == OPEN_PROJECT_SESSION:
                detail_fields["session_policy"] = OPEN_PROJECT_SESSION
            note_sha = self.db.intent(jid, 'send_prompt')['detail'].get('ticket_note_sha256')
            if note_sha:
                detail_fields['ticket_note_sha256'] = note_sha
            self.db.set_intent(jid,'send_prompt','uncertain' if status == 'uncertain' else 'done',
                               detail_fields,c)
            if terminal:
                self.db.release(jid,c)
                self.db.event(jid,status,detail,c)
        if terminal:
            self.on_enqueue()

    def _sync_native_withdrawal(self, remote, closure):
        if not verified_withdrawal(remote, closure) or not callable(self.git_execution_test):
            return
        jid = remote['primary_job_id']
        identity = remote['identity']
        with self.db.tx() as c:
            job = self.db.job(jid)
            if job is None or job['status'] != 'uncertain' or job['attempts'] != 1 or job['sent_at'] is None:
                return
            target = json.loads(job['target_json'])
            intent = self.db.intent(jid, 'send_prompt')
            if (target.get('mode') != 'remote_machine' or remote['id'] != identity['dispatch_id']
                    or job['task_id'] != identity['task_id']
                    or any(target.get(key) != identity[key]
                           for key in ('machine_id', 'project_id', 'agent_id', 'thread_id'))
                    or intent is None or intent['state'] != 'uncertain'
                    or intent['detail'].get('remote_dispatch_id') != remote['id']
                    or self.git_execution_test(job, target) != 'git_application_test'):
                return
            owned = {row['resource'] for row in c.execute('SELECT resource FROM reservations WHERE job_id=?', (jid,))}
            if not owned or owned != set(self.db.reservation_resources(job)):
                return
            detail = 'Prueba retirada con el hilo original archivado. Resultado histórico desconocido.'
            result = {'ok': False, 'data': {'summary': detail}, 'remote_dispatch_id': remote['id'],
                      'technical_status': 'unknown', 'acceptance': 'NOT_REVIEWED',
                      'native_withdrawal': {'receipt_sha256': closure['receipt_sha256']}}
            self.db.update_job(jid, c, status='cancelled', status_detail=detail, finished_at=self.clock(),
                               result_json=json.dumps(result))
            self.db.event(jid, 'native_withdrawal', detail, c)
            self.db.release(jid, c)
        self.on_enqueue()
