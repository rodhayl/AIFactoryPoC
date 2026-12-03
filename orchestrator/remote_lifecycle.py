"""Opt-in local lifecycle for one private VM bridge, never a remote shell.

No dependency installation, key generation, privilege escalation or network
configuration. Dry-run by default. All executable argv shapes are fixed below.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import sqlite3
import stat
import subprocess
import time
import uuid
from urllib.request import Request, ProxyHandler, HTTPRedirectHandler, build_opener

from .remote_bridge import (load_config, read_secret, LocalAdapter, canonical, require,
                            RemoteBridgeError, local_authority_lock, sign_request,
                            sign_response, parse_config, merge_bindings, SCHEMA, ENDPOINT, HEADERS)
from .serve_status import private_bridge_targets

ACTIONS = ('install', 'review', 'update', 'rollback', 'uninstall', 'diagnose', 'start', 'stop', 'restart')
SERVICE_ACTIONS = ('start', 'stop', 'restart')
MARKER = '# Managed by AIOrchestrator remote lifecycle/1\n'


def safe_path(path):
    path = Path(path).absolute()
    require(re.fullmatch(r'/[A-Za-z0-9_./:-]+', str(path)) and '..' not in path.parts,
            'Ruta no admitida para la unidad; usa una ruta absoluta simple sin enlaces')
    # Reject symlink directory aliases, including a symlinked release checkout.
    require(path.resolve() == path, 'La ruta contiene enlaces; fija su ubicación real')
    return path


def atomic(path, body):
    path = Path(path)
    require(not path.is_symlink(), 'No se sobrescribe un enlace')
    temp = path.parent / ('.' + path.name + '.' + uuid.uuid4().hex + '.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(body); stream.flush(); os.fsync(stream.fileno())
    os.replace(temp, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def normal_runner(argv):
    # Every caller constructs argv from fixed operations and validated identities.
    if argv and argv[0] == 'git':
        argv = [argv[0], '--no-optional-locks', '-c', 'core.fsmonitor=false', *argv[1:]]
    try:
        result = subprocess.run(argv, capture_output=True, timeout=60, env={
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': os.environ.get('HOME', ''),
            'XDG_RUNTIME_DIR': os.environ.get('XDG_RUNTIME_DIR', ''), 'LANG': 'C.UTF-8',
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0'}, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise RemoteBridgeError('Operación local sin respuesta; revisar el estado antes de repetir', 'UNCERTAIN') from None
    require(len(result.stdout) <= 1_000_000, 'Salida local fuera del presupuesto')
    return result.returncode, result.stdout.decode('utf-8', errors='strict')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RemoteBridgeError('La salud sólo admite el endpoint loopback fijo; no se siguen redirecciones')


def probe(cfg):
    """Authenticate every configured project, without dispatching any agent."""
    require(cfg.bindings, 'Faltan vínculos para comprobar salud')
    return all(_probe_project(cfg, project) for project in dict.fromkeys(b.project_id for b in cfg.bindings))


def _probe_project(cfg, project):
    secret = read_secret(cfg); nonce = uuid.uuid4().hex; timestamp = str(int(time.time()))
    cid = 'health-' + nonce
    envelope = {'schema': SCHEMA, 'authority_id': cfg.authority_id, 'machine_id': cfg.machine_id,
                'project_id': project, 'agent_id': '', 'thread_id': '',
                'command_id': cid, 'idempotency_key': cid, 'operation': 'capabilities', 'payload': {}}
    body = canonical(envelope)
    headers = {HEADERS[0]: timestamp, HEADERS[1]: nonce, HEADERS[2]: sign_request(secret, timestamp, nonce, body),
               'Content-Type': 'application/json'}
    req = Request('http://127.0.0.1:' + str(cfg.port) + ENDPOINT, data=body, headers=headers, method='POST')
    with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=5) as response:
        raw = response.read(1_000_001)
        require(len(raw) <= 1_000_000 and response.headers.get(HEADERS[0]) == timestamp
                and response.headers.get(HEADERS[1]) == nonce, 'Respuesta de salud incompatible')
        import hmac
        require(hmac.compare_digest(response.headers.get(HEADERS[2], ''), sign_response(secret, timestamp, nonce, raw)),
                'El puente no acredita la clave/identidad esperadas')
    value = json.loads(raw)
    require(value.get('status') == 'OK' and all(value.get(k) == envelope[k] for k in
            ('machine_id', 'authority_id', 'project_id', 'command_id')), 'Identidad de servicio incorrecta')
    expected = {'protocol': SCHEMA, 'projects': [{'project_id': envelope['project_id'],
                'agents': [b.public(result_correction_supported=LocalAdapter.result_correction_supported, clarification_supported=LocalAdapter.clarification_supported) for b in cfg.bindings if b.project_id == envelope['project_id']]}]}
    require(canonical(value.get('result')) == canonical(expected), 'Las capacidades servidas no coinciden con la configuración prevista')
    return True


class Lifecycle:
    def __init__(self, config, *, scope='user', unit_directory=None, runner=normal_runner,
                 health=probe, local_loader=None, sleep=time.sleep):
        from .config import load
        self.path = safe_path(config); self.cfg = load_config(self.path)
        require(scope in ('user', 'system'), 'Ámbito systemd no admitido')
        require(scope != 'system' or os.geteuid() == 0, 'El ámbito system requiere ejecutarlo el propietario ya root; no se usa sudo')
        self.scope, self.runner, self.health, self.sleep = scope, runner, health, sleep
        self.local_loader = local_loader or load
        self.local = self.local_loader(self.cfg.local_config)
        self.state = safe_path(self.cfg.state_dir)
        self.ledger_path = self.state / 'lifecycle.json'
        self.name = 'aiorchestrator-bridge-' + self.cfg.machine_id + '.service'
        require(re.fullmatch(r'aiorchestrator-bridge-[A-Za-z0-9_.-]+\.service', self.name), 'ID no apto para unidad systemd')
        default = Path.home() / '.config/systemd/user' if scope == 'user' else Path('/etc/systemd/system')
        self.units = safe_path(unit_directory or default)
        self.unit = self.units / self.name
        self.prefix = ['systemctl'] + (['--user'] if scope == 'user' else [])
        self.ledger = self._read_ledger()

    def refresh(self):
        snapshot = self.path.read_bytes()
        cfg = load_config(self.path)
        require(snapshot == self.path.read_bytes() and cfg.machine_id == self.cfg.machine_id,
                'La configuración cambió durante su lectura; repite el plan')
        self.cfg = cfg
        self.raw_config = json.loads(snapshot)
        self.config_sha = hashlib.sha256(snapshot).hexdigest()
        local_snapshot = Path(cfg.local_config).read_bytes()
        self.local = self.local_loader(cfg.local_config)
        require(local_snapshot == Path(cfg.local_config).read_bytes(), 'La configuración local cambió durante la lectura')
        self.local_config_sha = hashlib.sha256(local_snapshot).hexdigest()
        self.state = safe_path(cfg.state_dir)
        self.ledger_path = self.state / 'lifecycle.json'
        self.ledger = self._read_ledger()

    @contextmanager
    def exclusive(self):
        # One lock per systemd unit, also excludes a different config/state path
        # attempting to take over the same machine unit. Dry-run never creates it.
        self.units.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.units / ('.' + self.name + '.lifecycle.lock')
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1,
                    'Lock de instalación no verificable')
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RemoteBridgeError('Otra operación conserva la instalación; no se modifica el ledger', 'BLOCKED') from None
            yield
        finally:
            os.close(fd)

    def call(self, argv, ok=(0,)):
        code, output = self.runner(argv)
        require(code in ok, 'La comprobación/operación local falló; no se sustituyen permisos ni se oculta el error', 'BLOCKED')
        return output

    def system(self, operation):
        require(operation in ('show', 'stop', 'start', 'enable', 'disable'), 'Operación systemd no permitida')
        args = self.prefix + [operation, self.name]
        if operation == 'show': args += ['--property=LoadState,ActiveState,FragmentPath', '--no-pager']
        return self.call(args, ok=(0, 4) if operation == 'show' else (0,))

    def status(self):
        text = self.system('show')
        result = dict(line.split('=', 1) for line in text.splitlines() if '=' in line)
        require(set(result) <= {'LoadState', 'ActiveState', 'FragmentPath'}, 'Estado systemd inesperado')
        require(result.get('LoadState') in ('loaded', 'not-found', 'masked'), 'No se pudo verificar systemd')
        require(result.get('LoadState') != 'masked', 'Unidad enmascarada; no se cambia esa decisión')
        if result.get('LoadState') == 'loaded':
            require(result.get('FragmentPath') == str(self.unit), 'Existe una unidad distinta con el mismo nombre')
        return result

    def _read_ledger(self):
        if not self.ledger_path.exists(): return None
        require(not self.ledger_path.is_symlink(), 'Ledger de instalación enlazado')
        value = json.loads(self.ledger_path.read_bytes())
        require(value.get('schema') == 'aiorchestrator-lifecycle/1'
                and value.get('machine_id') == self.cfg.machine_id
                and value.get('config') == str(self.path) and value.get('scope') == self.scope,
                'La instalación pertenece a otra identidad o ámbito')
        return value

    def unit_text(self, release):
        from .installed_runtime import interpreter
        python = interpreter(release)
        return (MARKER + '[Unit]\nDescription=AIOrchestrator private VM bridge\nAfter=network-online.target\n\n'
                '[Service]\nType=simple\nWorkingDirectory=' + str(release) + '\n'
                'ExecStart=' + str(python) + ' -m orchestrator.remote_bridge serve --config ' + str(self.path) + '\n'
                'Restart=on-failure\nRestartSec=5\nTimeoutStopSec=60\nNoNewPrivileges=yes\nUMask=0077\nPrivateTmp=yes\n\n'
                '[Install]\nWantedBy=' + ('default.target' if self.scope == 'user' else 'multi-user.target') + '\n').encode()

    def release_info(self, release):
        release = safe_path(release)
        from .installed_runtime import interpreter, has_environment
        python = interpreter(release)
        require((release / 'orchestrator/remote_bridge.py').is_file() and has_environment(release)
                and python.is_file() and os.access(python, os.X_OK),
                'Falta el checkout/venv ya instalado; no se instalan dependencias')
        sha = self.call(['git', '-C', str(release), 'rev-parse', '--verify', 'HEAD']).strip()
        require(re.fullmatch(r'[0-9a-f]{40}', sha), 'Commit no verificable')
        require(not self.call(['git', '-C', str(release), 'status', '--porcelain', '--untracked-files=no']).strip(),
                'El checkout tiene cambios ajenos; no se actualiza ni borra')
        self.call(['git', '-C', str(release), 'ls-files', '--error-unmatch', 'orchestrator/remote_bridge.py'])
        untracked = self.call(['git', '-C', str(release), 'ls-files', '--others', '--exclude-standard']).splitlines()
        require(not any(x.endswith(('.py', '.pth', '.so')) for x in untracked), 'Hay código no seguido por Git; se preserva pero no se ejecuta')
        version = self.call([str(python), '--version']).strip()
        require(re.fullmatch(r'Python 3\.12\.\d+', version), 'Se requiere el Python 3.12 aislado existente')
        self.call([str(python), '-I', '-c',
                   "import importlib.util,sys;sys.exit(not all(importlib.util.find_spec(x) for x in ('langgraph','starlette','uvicorn','jinja2','websockets','apscheduler','litellm')))"])
        return {'path': str(release), 'sha': sha, 'python': version}

    def verify_serve(self):
        data = json.loads(self.call(['tailscale', 'serve', 'status', '--json']))
        try:
            found = bool(private_bridge_targets(data, self.cfg.port))
        except ValueError as exc:
            raise RemoteBridgeError(str(exc)) from None
        require(found, 'Falta Serve HTTPS privado existente hacia el puerto del puente; no se configura red automáticamente')

    def plan(self, action, release=None, expected_sha=None, *, add_bindings=None):
        self.refresh()
        require(action in ACTIONS, 'Acción desconocida')
        info = self.status()
        if self.ledger:
            require(self.ledger['phase'] in ('installed', 'uninstalled') or action in ('review', 'diagnose'), 'Hay una operación pendiente; revisa sus efectos antes de repetir')
            if self.unit.exists():
                require(not self.unit.is_symlink() and hashlib.sha256(self.unit.read_bytes()).hexdigest() in
                        ({self.ledger['unit_sha256'], self.ledger.get('previous_unit_sha256')}
                         if self.ledger['phase'] == 'prepared' else {self.ledger['unit_sha256']}),
                        'Unidad modificada fuera del instalador; se preserva')
        else:
            require(action == 'install', 'No hay instalación administrada para esa acción')
            require(not self.unit.exists() and info['LoadState'] == 'not-found', 'Unidad existente no administrada; se preserva')
        # A proposed extension never touches the active file before confirmation.
        # Recovery uses exactly the retained proposal, not freshly selected inputs.
        self.target_config = None
        if self.ledger and self.ledger['phase'] == 'prepared' and self.ledger.get('configuration') is not None:
            require(action == 'review' and not add_bindings, 'Primero concilia la configuración pendiente')
            require(self.config_sha in (self.ledger['configuration_before_sha256'], self.ledger['configuration_sha256']),
                    'La configuración cambió fuera del intento retenido; se conserva')
            self.target_config = self.ledger['configuration']
            require(hashlib.sha256(canonical(self.target_config) + b'\n').hexdigest() == self.ledger['configuration_sha256']
                    and {k: v for k, v in self.target_config.items() if k not in ('bindings', 'enabled')}
                    == {k: v for k, v in self.raw_config.items() if k not in ('bindings', 'enabled')},
                    'La propuesta retenida no conserva la configuración original')
        elif add_bindings:
            require(action in ('install', 'update'), 'Añadir vínculos requiere instalar o actualizar el puente')
            self.target_config = merge_bindings(self.raw_config, add_bindings)
            self.target_config['enabled'] = True
            if self.target_config == self.raw_config:
                self.target_config = None
        proposed_cfg = parse_config(self.target_config) if self.target_config is not None else self.cfg
        if action == 'rollback':
            require(self.ledger and self.ledger.get('previous'), 'No hay versión anterior conservada')
            release = self.ledger['previous']['path']
        elif action in ('review', 'uninstall', 'diagnose', *SERVICE_ACTIONS):
            release = self.ledger['release']['path']
        if action in SERVICE_ACTIONS:
            require(self.ledger and self.ledger['phase'] == 'installed', 'Primero instala o recupera el puente administrado')
        require(release, 'Indica un checkout ya instalado con --release-dir')
        effective_action = self.ledger.get('action') if action == 'review' and self.ledger and self.ledger['phase'] == 'prepared' else action
        removing = effective_action in ('uninstall', 'stop', 'diagnose') or action == 'review' and self.ledger.get('service_target') == 'stopped'
        candidate = dict(self.ledger['release']) if removing else self.release_info(release)
        if expected_sha:
            require(candidate['sha'] == expected_sha, 'El checkout no coincide con el commit esperado')
        if action == 'rollback': require(candidate == self.ledger['previous'], 'La versión anterior cambió; no se revierte a código distinto')
        if not removing:
            require(proposed_cfg.bindings and proposed_cfg.secret_file, 'El servicio requiere vínculos y secret_file privado ya existente; no copia claves del shell')
            read_secret(proposed_cfg)
            adapter = LocalAdapter(self.local, None, None, None)
            for binding in proposed_cfg.bindings: adapter.validate(binding)
            self.verify_serve()
        plan = {'action': action, 'dry_run': True, 'applied': False, 'machine_id': self.cfg.machine_id,
                'scope': self.scope, 'unit': str(self.unit), 'release': candidate, 'observed': info,
                'config_sha256': self.config_sha, 'local_config_sha256': self.local_config_sha,
                'ledger_sha256': hashlib.sha256(canonical(self.ledger)).hexdigest(),
                'authority_id': self.cfg.authority_id, 'bindings': [b.public() for b in proposed_cfg.bindings],
                'will_enable_config': action in ('install', 'update', 'rollback'),
                'pending_action': self.ledger['action'] if self.ledger and self.ledger['phase'] == 'prepared' else None,
                'preserves': ['app.sqlite', 'checkpoints.sqlite', 'journal.sqlite', 'configuración, clave, recibos y otros servicios'],
                'changes': ['Sólo unidad propia y enabled de esta configuración', 'backup consistente antes de actualizar/revertir/retirar'],
                'network_changes': False, 'dependency_installs': False, 'credential_creation': False}
        plan['component'] = 'bridge'
        plan['affected_projects'] = sorted({b.project_id for b in proposed_cfg.bindings})
        if action in SERVICE_ACTIONS or effective_action in SERVICE_ACTIONS:
            plan['changes'] = ['Sólo estado de la unidad propia; conserva configuración, código, bases, recibos y agentes',
                               'Parar el puente no detiene Herdr ni cancela trabajos ya enviados']
        if action == 'diagnose':
            plan['changes'] = []
            plan['diagnostics'] = self.diagnose(info)
        if self.target_config is not None:
            plan['configuration_sha256'] = hashlib.sha256(canonical(self.target_config) + b'\n').hexdigest()
            plan['changes'].append('Añadir vínculos seleccionados y recargar sólo el puente; conservar los vínculos anteriores')
        # Bind the confirmation to the existing key without exposing or storing
        # its bytes or a raw password hash in the plan. Removal needs no key.
        key_binding = b'' if removing else hmac.new(read_secret(self.cfg), b'lifecycle-confirmation-v1', hashlib.sha256).digest()
        token_plan = dict(plan)
        if 'diagnostics' in token_plan:
            token_plan['diagnostics'] = {k:v for k,v in token_plan['diagnostics'].items() if k != 'observed_at'}
        plan['plan_token'] = hashlib.sha256(canonical(token_plan) + key_binding).hexdigest()
        return plan

    def diagnose(self, observed=None):
        """Read-only, bounded observations. Unknown never means healthy."""
        info = observed if observed is not None else self.status()
        state = info.get('ActiveState')
        checks = [{'layer': 'service', 'status': 'ok' if state == 'active' else 'stopped' if state in ('inactive', 'failed') else 'unknown',
                   'next': 'none' if state == 'active' else 'start_managed_bridge' if state in ('inactive', 'failed') else 'observe_service_transition'}]
        for layer, check, next_step in (
                ('release', lambda: self.release_info(self.ledger['release']['path']), 'prepare_fixed_release'),
                ('private_https', self.verify_serve, 'review_existing_serve'),
                ('shared_key', lambda: read_secret(self.cfg), 'review_existing_key'),
                ('bridge_hmac', lambda: require(self.health(self.cfg), 'Salud no verificada'), 'review_bridge_health')):
            try:
                check(); checks.append({'layer': layer, 'status': 'ok', 'next': 'none'})
            except (OSError, ValueError, KeyError, TypeError):
                checks.append({'layer': layer, 'status': 'unknown', 'next': next_step})
        return {'observed_at': time.time(), 'checks': checks,
                'agent_availability': 'not_checked', 'acceptance': 'not_inferred'}

    def healthy(self):
        # systemd Type=simple returns before HTTP is necessarily listening. Retry
        # only the read-only local probe, never a service start or agent operation.
        for attempt in range(6):
            try:
                if self.health(self.cfg): return True
            except OSError:
                pass
            if attempt < 5: self.sleep(0.5)
        return False

    def _backup(self):
        directory = self.state / 'backups' / ('lifecycle-' + uuid.uuid4().hex)
        directory.mkdir(mode=0o700, parents=True)
        for source in (self.local.data_dir / 'app.sqlite', self.local.data_dir / 'checkpoints.sqlite', self.state / 'journal.sqlite'):
            if source.exists():
                require(not source.is_symlink(), 'No se respalda una DB enlazada')
                with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True) as src, sqlite3.connect(directory / source.name) as dst:
                    src.backup(dst)
                    require(dst.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'Backup SQLite no íntegro')
        atomic(directory / 'bridge-config.json', self.path.read_bytes())
        if self.unit.exists(): atomic(directory / 'bridge.service', self.unit.read_bytes())
        return str(directory)

    def execute(self, action, *, release=None, expected_sha=None, expected_plan=None, apply=False, add_bindings=None):
        from .backup import assert_runtime_allowed
        assert_runtime_allowed(self.local.data_dir, self.state, self.path.parent)
        if not apply:
            return self.plan(action, release, expected_sha, add_bindings=add_bindings)
        with self.exclusive():
            return self._execute_locked(action, release=release, expected_sha=expected_sha, expected_plan=expected_plan,
                                        add_bindings=add_bindings)

    def _execute_locked(self, action, *, release=None, expected_sha=None, expected_plan=None, add_bindings=None):
        plan = self.plan(action, release, expected_sha, add_bindings=add_bindings)
        require(expected_plan and expected_plan == plan['plan_token'], 'Aplicar requiere --expected-plan vigente; configuración, alcance o estado cambiaron')
        require(expected_sha and expected_sha == plan['release']['sha'], 'Aplicar requiere --expected-sha exacto del plan')
        pending = self.ledger is not None and self.ledger['phase'] == 'prepared'
        if action == 'diagnose':
            return {**plan, 'dry_run': False, 'applied': False, 'verified': True}
        if action == 'review' and not pending:
            removed = self.ledger['phase'] == 'uninstalled'
            if removed or self.ledger.get('service_target') == 'stopped':
                require((not removed or not self.unit.exists()) and plan['observed'].get('ActiveState') in ('inactive', 'failed'), 'Parada o retirada no confirmada')
            else:
                require(plan['observed'].get('ActiveState') == 'active' and self.cfg.enabled, 'Servicio no activo; no se declara operación terminada')
                require(self.healthy(), 'Salud no verificada')
            return {**plan, 'dry_run': False, 'applied': False, 'verified': True}
        if action == 'review':
            action = self.ledger['action']  # explicit resume of this exact retained operation
            require(action in ('install', 'update', 'rollback', 'uninstall', *SERVICE_ACTIONS), 'Intento pendiente incompatible')
        if action in SERVICE_ACTIONS:
            return self._service_operation(plan, action, pending)
        if not pending and action == 'uninstall' and self.ledger and self.ledger['phase'] == 'uninstalled':
            require(not self.unit.exists() and plan['observed'].get('ActiveState') != 'active', 'Retirada anterior no confirmada')
            return {**plan, 'dry_run': False, 'applied': False, 'verified': True}
        if (not pending and self.target_config is None and action in ('install', 'update') and self.ledger and self.ledger['phase'] == 'installed'
                and self.ledger['release'] == plan['release'] and plan['observed'].get('ActiveState') == 'active' and self.cfg.enabled):
            require(self.healthy(), 'Salud no verificada')
            return {**plan, 'dry_run': False, 'applied': False, 'verified': True}
        require(hashlib.sha256(self.path.read_bytes()).hexdigest() == plan['config_sha256'], 'La configuración cambió desde el plan')
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(self.state.stat().st_uid == os.getuid() and not self.state.stat().st_mode & 0o077,
                'El directorio de estado debe ser privado del propietario')
        self.units.mkdir(mode=0o700, parents=True, exist_ok=True)
        unit_body = self.unit_text(Path(plan['release']['path']))
        previous = self.ledger['release'] if self.ledger else None
        if self.target_config is not None and self.ledger and self.ledger['release'] == plan['release']:
            previous = self.ledger.get('previous')  # Adding a destination does not consume the code rollback.
        previous_unit_sha = self.ledger['unit_sha256'] if self.ledger else None
        ledger = self.ledger if pending else {'schema': 'aiorchestrator-lifecycle/1', 'machine_id': self.cfg.machine_id,
                  'config': str(self.path), 'scope': self.scope, 'phase': 'prepared', 'action': action,
                  'release': plan['release'], 'previous': previous, 'unit_sha256': hashlib.sha256(unit_body).hexdigest(),
                  'backup': None, 'previous_unit_sha256': previous_unit_sha}
        if not pending and self.target_config is not None:
            ledger.update(configuration=self.target_config, configuration_before_sha256=self.config_sha,
                          configuration_sha256=plan['configuration_sha256'])
        # Persist the lifecycle intent before service/config effects. Failed apply
        # remains pending; no blind automatic retry or reset of the runtime journal.
        atomic(self.ledger_path, canonical(ledger)); self.ledger = ledger
        if self.unit.exists():
            require(hashlib.sha256(self.unit.read_bytes()).hexdigest() in {ledger['unit_sha256'], ledger.get('previous_unit_sha256')},
                    'La unidad cambió antes de detenerla; se preserva')
        # A lost start reply after applying a retained binding proposal is not
        # permission to restart an already healthy, exact desired installation.
        if (pending and ledger.get('configuration') is not None and action in ('install', 'update', 'rollback')
                and self.config_sha == ledger['configuration_sha256'] and self.cfg.enabled
                and ledger['release'] == plan['release'] and self.unit.is_file()
                and hashlib.sha256(self.unit.read_bytes()).hexdigest() == ledger['unit_sha256']
                and hashlib.sha256(unit_body).hexdigest() == ledger['unit_sha256']):
            state = self.status().get('ActiveState')
            require(state in ('active', 'inactive', 'failed'), 'Arranque en transición; consulta antes de actuar')
            started = state != 'active'
            if started:
                self.system('enable'); self.system('start')
            require(self.status().get('ActiveState') == 'active' and self.healthy(), 'Salud pendiente de verificar; no se reinicia el efecto ya observado')
            require(hashlib.sha256(self.path.read_bytes()).hexdigest() == ledger['configuration_sha256']
                    and hashlib.sha256(self.unit.read_bytes()).hexdigest() == ledger['unit_sha256'],
                    'La identidad cambió durante la conciliación; se conserva')
            ledger['phase'] = 'installed'
            atomic(self.ledger_path, canonical(ledger)); self.ledger = ledger
            return {**plan, 'dry_run': False, 'applied': started, 'verified': True, 'backup': ledger['backup']}
        if plan['observed'].get('LoadState') == 'loaded': self.system('stop')
        with local_authority_lock(self.local):
            require(hashlib.sha256(self.path.read_bytes()).hexdigest() == plan['config_sha256'],
                    'La configuración cambió antes de aplicar; se conserva y requiere revisión')
            if not ledger['backup']:
                ledger['backup'] = self._backup()
            atomic(self.ledger_path, canonical(ledger))
            value = dict(ledger['configuration']) if ledger.get('configuration') is not None else json.loads(self.path.read_bytes())
            value['enabled'] = action != 'uninstall'
            atomic(self.path, canonical(value) + b'\n')
            if action == 'uninstall':
                if self.unit.exists(): self.system('disable')
                # Preserve a recoverable managed-unit copy, never delete runtime data.
                if self.unit.exists():
                    retired = self.units / ('.' + self.name + '.' + Path(ledger['backup']).name + '.retired')
                    require(not retired.exists(), 'Ya existe una copia retirada; concilia antes de repetir')
                    ledger['removed_unit'] = str(retired)
                    atomic(self.ledger_path, canonical(ledger))
                    os.replace(self.unit, retired)  # same filesystem; no runtime data deletion
            else:
                atomic(self.unit, unit_body)
            self.call(self.prefix + ['daemon-reload'])
        if action == 'uninstall':
            require(self.status().get('ActiveState') != 'active', 'La retirada no se ha confirmado')
            ledger['phase'] = 'uninstalled'
        else:
            self.system('enable'); self.system('start')
            self.cfg = load_config(self.path)
            require(self.status().get('ActiveState') == 'active' and self.healthy(), 'Arranque pendiente de verificar; no se declara instalado')
            ledger['phase'] = 'installed'
        atomic(self.ledger_path, canonical(ledger)); self.ledger = ledger
        return {**plan, 'dry_run': False, 'applied': True, 'verified': True, 'backup': ledger['backup']}

    def _service_operation(self, plan, action, pending):
        require(self.unit.is_file() and not self.unit.is_symlink()
                and hashlib.sha256(self.unit.read_bytes()).hexdigest() == self.ledger['unit_sha256'],
                'La unidad propia cambió; no se opera sobre otro servicio')
        require(hashlib.sha256(self.path.read_bytes()).hexdigest() == plan['config_sha256'],
                'La configuración cambió desde el plan')
        ledger = dict(self.ledger)
        if not pending:
            ledger.update(phase='prepared', action=action,
                          service_target='stopped' if action == 'stop' else 'running',
                          service_step='stop' if action in ('stop', 'restart') else 'start')
            atomic(self.ledger_path, canonical(ledger)); self.ledger = ledger
        # The desired-state phases survive a lost response. In particular, a
        # recovered restart which already reached start never stops it again.
        if ledger['service_step'] == 'stop':
            info = self.status()
            require(info.get('ActiveState') in ('active', 'activating', 'reloading', 'inactive', 'failed'), 'Parada ya en curso; consulta de nuevo antes de actuar')
            if info.get('ActiveState') in ('active', 'activating', 'reloading'): self.system('stop')
            require(self.status().get('ActiveState') in ('inactive', 'failed'), 'Parada pendiente de comprobar')
            ledger['service_step'] = 'done' if action == 'stop' else 'start'
            atomic(self.ledger_path, canonical(ledger)); self.ledger = ledger
        if ledger['service_step'] == 'start':
            require(self.cfg.enabled, 'Configuración deshabilitada; arrancar no amplía su alcance')
            info = self.status()
            require(info.get('ActiveState') in ('active', 'inactive', 'failed'), 'Servicio en transición; consulta de nuevo antes de actuar')
            if info.get('ActiveState') != 'active': self.system('start')
            require(self.status().get('ActiveState') == 'active' and self.healthy(), 'Arranque pendiente de comprobar')
            ledger['service_step'] = 'done'
        ledger['phase'] = 'installed'
        atomic(self.ledger_path, canonical(ledger)); self.ledger = ledger
        return {**plan, 'dry_run': False, 'applied': True, 'verified': True,
                'service_state': self.status().get('ActiveState')}
