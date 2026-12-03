"""Pinned Herdr component maintenance over the existing one-shot SSH adapter.

No agent creation, prompt, terminal input, credential, network configuration or
experimental handoff. Binary preparation and server lifecycle are separate.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import configparser
import shlex
import pwd
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler

from .remote_bridge import canonical, require, RemoteBridgeError
from .remote_lifecycle import Lifecycle, safe_path, atomic

ACTIONS = ('herdr_status', 'herdr_install', 'herdr_start', 'herdr_stop',
           'herdr_restart', 'herdr_update', 'herdr_rollback')
MUTATING_SERVICE = ('herdr_start', 'herdr_stop', 'herdr_restart')
VERSION = re.compile(r'(?:herdr\s+)?v?(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?)', re.I)
MARKER = '# Managed by AIOrchestrator Herdr component/1\n'


def digest(path):
    path = Path(path)
    require(path.is_file() and not path.is_symlink(), 'Archivo Herdr ausente o enlazado')
    return hashlib.sha256(path.read_bytes()).hexdigest()


def executable(path, expected):
    """Reconcile the mode of only an owned, pinned artifact after lost rename ACK."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and not info.st_mode & 0o022, 'Artefacto Herdr no propio; se conserva')
        with os.fdopen(os.dup(fd), 'rb') as stream:
            require(hashlib.sha256(stream.read()).hexdigest() == expected, 'Artefacto Herdr cambió antes de conciliar modo')
        os.fchmod(fd, 0o700); os.fsync(fd)
    finally: os.close(fd)


def artifact_url(url):
    require(isinstance(url, str), 'Falta artefacto oficial fijado')
    value = urlsplit(url)
    require(value.scheme == 'https' and value.netloc == 'github.com' and not value.query and not value.fragment
            and re.fullmatch(r'/herdrdev/herdr/releases/download/v[A-Za-z0-9_.-]+/herdr-linux-(?:x86_64|aarch64)', value.path),
            'Usa un binario Linux de una release oficial Herdr y su SHA256, no latest ni instaladores shell')
    return url


class OfficialRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        value = urlsplit(newurl)
        require(value.scheme == 'https' and value.hostname in ('github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com')
                and value.port in (None, 443) and value.username is None, 'Redirección de artefacto no oficial')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url):
    with build_opener(ProxyHandler({}), OfficialRedirect()).open(artifact_url(url), timeout=60) as response:
        body = response.read(128 * 1024 * 1024 + 1)
    require(len(body) <= 128 * 1024 * 1024, 'Artefacto fuera de tamaño admitido')
    return body


def component_runner(argv, env):
    try:
        result = subprocess.run(argv, env=env, capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise RemoteBridgeError('Herdr no respondió; concilia el intento retenido', 'UNCERTAIN') from None
    require(len(result.stdout) <= 1_000_000, 'Respuesta Herdr fuera de tamaño admitido')
    return result.returncode, result.stdout.decode('utf-8', errors='strict')


class HerdrMaintenance:
    component = 'herdr'
    def __init__(self, config, *, profile_path, scope='user', base=None, runner=component_runner, fetch=download):
        self.base = base or Lifecycle(config, scope=scope)
        self.path, self.cfg, self.local = self.base.path, self.base.cfg, self.base.local
        self.scope, self.runner, self.fetch = scope, runner, fetch
        self.profile_path = safe_path(profile_path)
        self.state = self.base.state / 'herdr-maintenance'
        self.ledger_path = self.state / 'lifecycle.json'
        self.refresh()

    def refresh(self):
        self.base.refresh(); self.cfg, self.local = self.base.cfg, self.base.local
        raw = self.profile_path.read_bytes()
        require(self.profile_path.stat().st_uid == os.getuid() and not self.profile_path.stat().st_mode & 0o022,
                'Perfil de mantenimiento Herdr no pertenece al propietario o es modificable por otros')
        p = json.loads(raw)
        require(isinstance(p, dict) and set(p) <= {'schema', 'machine_id', 'authority_id', 'owner_uid', 'scope',
                'binary', 'socket', 'session', 'unit', 'unit_sha256', 'method', 'affected_projects', 'asset'},
                'Perfil de mantenimiento Herdr desconocido')
        require(p.get('schema') == 'aiorchestrator-herdr-maintenance/1' and p.get('machine_id') == self.cfg.machine_id
                and p.get('authority_id') == self.cfg.authority_id and p.get('owner_uid') == os.getuid()
                and p.get('scope', 'user') == self.scope, 'Perfil Herdr de otra identidad, propietario o ámbito')
        require(p.get('method') in ('direct', 'homebrew', 'mise', 'nix', 'system'), 'Método de instalación no declarado')
        require(isinstance(p.get('session'), str) and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', p['session']), 'Sesión Herdr inválida')
        for field in ('binary', 'socket', 'unit'): p[field] = str(safe_path(p.get(field, '')))
        self.binary, self.unit = Path(p['binary']), Path(p['unit'])
        require(self.unit.parent == self.base.units and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*\.service', self.unit.name)
                and self.unit.name != self.base.name, 'Unidad Herdr fuera del ámbito o igual al puente')
        require(p['binary'] == self.local.herdr_bin and p['socket'] == self.local.herdr_socket,
                'El perfil no corresponde al binario/socket configurados para esta instancia')
        projects = sorted(x.id for x in self.local.projects.values() if x.mode == 'herdr')
        require(isinstance(p.get('affected_projects'), list) and sorted(p['affected_projects']) == projects,
                'Enumera todos los proyectos de este runtime Herdr compartido')
        if p.get('unit_sha256'):
            require(re.fullmatch(r'[0-9a-f]{64}', p['unit_sha256']), 'Hash de unidad Herdr inválido')
        if p.get('asset'):
            a = p['asset']
            require(isinstance(a, dict) and set(a) == {'url', 'sha256', 'version'}
                    and re.fullmatch(r'[0-9a-f]{64}', a.get('sha256', ''))
                    and VERSION.fullmatch(a.get('version', '')), 'Artefacto Herdr no fijado por versión y SHA256')
            artifact_url(a['url'])
        self.profile, self.profile_sha = p, hashlib.sha256(raw).hexdigest()
        safe_path(self.state)
        require(not self.ledger_path.is_symlink(), 'Ledger Herdr enlazado; se preserva')
        self.ledger = json.loads(self.ledger_path.read_bytes()) if self.ledger_path.exists() else None
        if self.ledger:
            require(self.ledger.get('schema') == 'aiorchestrator-herdr-lifecycle/1'
                    and self.ledger.get('machine_id') == self.cfg.machine_id
                    and self.ledger.get('profile') == str(self.profile_path), 'Ledger Herdr de otro destino')
            if self.ledger.get('phase') == 'prepared':
                require(self.ledger.get('contract') == self.contract(),
                        'El contrato Herdr del intento pendiente cambió; restaura su identidad antes de conciliar')

    def contract(self):
        # Exclude binary contents and generated-unit hash: those may be effects
        # of this very operation. Pin every destination and configuration byte.
        return {'profile_sha256': self.profile_sha, 'config_sha256': self.base.config_sha,
                'local_config_sha256': self.base.local_config_sha,
                'machine_id': self.cfg.machine_id, 'authority_id': self.cfg.authority_id,
                'scope': self.scope, **{k: self.profile[k] for k in ('binary', 'unit', 'socket', 'session')}}

    def _call(self, argv, ok=(0,)):
        env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': os.environ.get('HOME', ''),
               'XDG_RUNTIME_DIR': os.environ.get('XDG_RUNTIME_DIR', ''), 'LANG': 'C.UTF-8',
               'HERDR_SOCKET_PATH': self.profile['socket']}
        code, output = self.runner(argv, env)
        require(code in ok, 'Comprobación Herdr fallida; no se publica salida privada', 'BLOCKED')
        return output

    def system(self, action):
        require(action in ('show', 'start', 'stop', 'enable'), 'Operación Herdr no permitida')
        argv = self.base.prefix + [action, self.unit.name]
        if action == 'show': argv += ['--property=LoadState,ActiveState,FragmentPath,DropInPaths', '--no-pager']
        return self._call(argv, ok=(0, 4) if action == 'show' else (0,))

    def service(self, *, observe_only=False):
        info = dict(x.split('=', 1) for x in self.system('show').splitlines() if '=' in x)
        require(set(info) <= {'LoadState', 'ActiveState', 'FragmentPath', 'DropInPaths'}
                and info.get('LoadState') in ('loaded', 'not-found', 'masked'), 'Estado Herdr no verificable')
        require(info.get('LoadState') != 'masked', 'Unidad Herdr enmascarada; se preserva')
        if self.unit.exists() or info['LoadState'] == 'loaded':
            expected = (self.ledger or {}).get('unit_sha256') or self.profile.get('unit_sha256')
            require((info['LoadState'] != 'loaded' or info.get('FragmentPath') == str(self.unit))
                    and expected and digest(self.unit) == expected,
                    'Unidad Herdr no administrada o cambiada; se preserva')
            require(not info.get('DropInPaths'), 'La unidad Herdr tiene overrides; concilia su identidad efectiva antes de administrarla')
            try:
                self._verify_unit_binding()
                info['RuntimeBinding'] = 'verified'
            except RemoteBridgeError:
                if not observe_only:
                    raise
                # Reading the explicitly pinned socket is independent of permission
                # to mutate this unit. Never use this exception for an effect.
                info['RuntimeBinding'] = 'unverified'
        return info

    def _verify_unit_binding(self):
        """A known file hash alone does not bind a service to the queried socket."""
        parser = configparser.ConfigParser(interpolation=None, strict=True)
        parser.optionxform = str
        try:
            parser.read_string(self.unit.read_text())
            service = parser['Service']
            require(shlex.split(service.get('ExecStart', '')) == [str(self.binary), '--session', self.profile['session'], 'server'],
                    'ExecStart no vincula esta unidad al binario y sesión Herdr declarados')
            environment = shlex.split(service.get('Environment', ''))
            require(environment == ['HERDR_SOCKET_PATH=' + self.profile['socket']] and not service.get('EnvironmentFile'),
                    'El socket efectivo de la unidad Herdr no está fijado de forma verificable')
            owner = service.get('User', '')
            require(not owner and (self.scope == 'user' or os.getuid() == 0)
                    or owner in (str(os.getuid()), pwd.getpwuid(os.getuid()).pw_name), 'La unidad Herdr pertenece a otro usuario')
            require(not any(service.get(k) for k in ('ExecStartPre', 'ExecStartPost', 'ExecStop', 'ExecStopPost', 'ExecReload')),
                    'La unidad Herdr tiene efectos auxiliares no conciliados')
            require(not parser.get('Unit', 'PropagatesStopTo', fallback=''), 'La parada Herdr afecta otras unidades')
        except (configparser.Error, ValueError, KeyError) as exc:
            if isinstance(exc, RemoteBridgeError): raise
            raise RemoteBridgeError('La unidad Herdr no acredita binario/socket/sesión; no se opera') from None

    def version(self, binary=None):
        binary = Path(binary or self.binary)
        require(binary.is_file() and not binary.is_symlink() and os.access(binary, os.X_OK)
                and binary.stat().st_uid in (0, os.getuid()) and not binary.stat().st_mode & 0o022,
                'Binario Herdr ausente o no verificable')
        text = self._call([str(binary), '--version']).strip()
        match = VERSION.fullmatch(text)
        require(match, 'Versión Herdr no reconocida')
        return match.group(1)

    def runtime(self, *, require_idle=False, require_identity=False):
        prefix = [str(self.binary), '--session', self.profile['session']]
        # Official v0.9.5 CLI status is text by default and JSON is a plain
        # ServerStatusJson, unlike the agent API envelope. Do not guess formats.
        status = json.loads(self._call(prefix + ['status', 'server', '--json']))
        agents = json.loads(self._call(prefix + ['agent', 'list']))
        require(isinstance(status, dict) and status.get('running') is True and status.get('status') == 'running'
                and status.get('socket') == self.profile['socket']
                and (status.get('session') == self.profile['session'] or
                     self.profile['session'] == 'default' and 'session' in status and status['session'] is None)
                and isinstance(agents, dict) and isinstance(agents.get('result', {}).get('agents'), list),
                'Contrato nativo Herdr desconocido')
        version = status.get('version')
        if not isinstance(version, str) or not VERSION.fullmatch(version): version = None
        bindings = {b.herdr_name: b for b in self.cfg.bindings if b.backend == 'herdr'}
        inventory, observed = [], set()
        for item in agents['result']['agents']:
            require(isinstance(item, dict), 'Inventario Herdr inválido')
            name = item.get('name'); binding = bindings.get(name)
            phase = item.get('agent_status', 'unknown')
            native = item.get('agent_session')
            same = binding is not None and all(item.get(k) == getattr(binding, k) for k in ('pane_id', 'terminal_id', 'workspace_id'))
            same = same and isinstance(native, dict) and native.get('value') == binding.thread_id
            if require_idle:
                require(same and phase in ('idle', 'done'), 'Hay un agente ocupado, desconocido o ajeno; conserva su sesión y concilia el relevo', 'BLOCKED')
            if same: observed.add(name)
            inventory.append({'agent_id': binding.agent_id if binding else 'unbound',
                              'project_id': binding.project_id if binding else 'unbound',
                              'identity': 'verified' if same else 'unknown',
                              'status': phase if phase in ('idle', 'done', 'working', 'blocked') else 'unknown'})
        if require_identity:
            require(set(bindings) == observed, 'El runtime no conserva todas las identidades nativas; no crear otros hilos', 'BLOCKED')
        return {'server_version': version, 'agents': inventory}

    def _unit_body(self):
        return (MARKER + '[Unit]\nDescription=AIOrchestrator managed Herdr runtime\n'
                '[Service]\nType=simple\nExecStart=' + str(self.binary) + ' --session ' + self.profile['session'] + ' server\n'
                'Environment=HERDR_SOCKET_PATH=' + self.profile['socket'] + '\n'
                'Restart=on-failure\nRestartSec=5\nTimeoutStopSec=60\nNoNewPrivileges=yes\nUMask=0077\n'
                '[Install]\nWantedBy=' + ('default.target' if self.scope == 'user' else 'multi-user.target') + '\n').encode()

    def plan(self, action, release=None, expected_sha=None, **kwargs):
        self.refresh()
        require(action in (*ACTIONS, 'review'), 'Acción Herdr no admitida')
        require(not self.ledger or self.ledger['phase'] == 'ready' or action in ('review', 'herdr_status'),
                'Herdr conserva un intento pendiente; usa Comprobar / recuperar')
        pending = self.ledger and self.ledger['phase'] == 'prepared'
        operation = self.ledger['action'] if action == 'review' and pending else action
        require(action != 'review' or self.ledger, 'No hay operación Herdr que revisar')
        info = self.service(observe_only=operation == 'herdr_status')
        code = self.base.release_info(release or (self.ledger or {}).get('code', {}).get('path'))
        if expected_sha: require(code['sha'] == expected_sha, 'Código AIO distinto del plan')
        current_sha = digest(self.binary) if self.binary.exists() else None
        diagnostics = {'observed_at': time.time(), 'cli_version': None, 'server_version': None,
                       'service_state': info.get('ActiveState', 'unknown'), 'agents': [], 'method': self.profile['method'],
                       'service_binding': info.get('RuntimeBinding', 'unknown')}
        try: diagnostics['cli_version'] = self.version()
        except (ValueError, OSError): pass
        if info.get('ActiveState') == 'active':
            try: diagnostics.update(self.runtime(require_idle=operation in ('herdr_stop', 'herdr_restart'),
                                                  require_identity=operation in ('herdr_stop', 'herdr_restart')))
            except (ValueError, OSError):
                if operation in ('herdr_stop', 'herdr_restart'): raise
                diagnostics['runtime_status'] = 'unknown'
        asset = None
        if operation in ('herdr_install', 'herdr_update'):
            require(self.profile['method'] == 'direct' and self.profile.get('asset'),
                    'Preparación binaria sólo para instalación directa y artefacto oficial fijado')
            asset = self.profile['asset']
            if operation == 'herdr_install': require(current_sha is None or pending or current_sha == asset['sha256'], 'Ya existe otro binario; usa actualización explícita')
        if operation == 'herdr_rollback':
            require(self.profile['method'] == 'direct', 'No se reemplaza un binario que administra otro gestor')
            require(self.ledger and self.ledger.get('previous'), 'No hay binario anterior conservado')
            asset = self.ledger['previous'] if not pending else self.ledger['target']
            require(digest(asset['path']) == asset['sha256'], 'Binario anterior no íntegro')
        if operation in MUTATING_SERVICE:
            require(info['LoadState'] == 'loaded', 'Prepara primero la unidad propia Herdr')
            if operation != 'herdr_stop': require(current_sha and diagnostics['cli_version'], 'Falta binario Herdr verificable')
        if pending and operation in ('herdr_install', 'herdr_update', 'herdr_rollback'):
            require(asset == self.ledger['target'], 'Cambió el artefacto del intento retenido')
        plan = {'action': action, 'machine_id': self.cfg.machine_id, 'authority_id': self.cfg.authority_id,
                'scope': self.scope, 'component': 'herdr', 'unit': str(self.unit), 'release': code,
                'bindings': [b.public() for b in self.cfg.bindings], 'affected_projects': self.profile['affected_projects'],
                'observed': info, 'component_status': diagnostics, 'asset': asset,
                'binary_sha256': current_sha, 'profile_sha256': self.profile_sha,
                'configuration_sha256': self.base.config_sha, 'local_config_sha256': self.base.local_config_sha,
                'ledger_sha256': hashlib.sha256(canonical(self.ledger)).hexdigest(),
                'pending_action': self.ledger['action'] if pending else None,
                'dry_run': True, 'applied': False, 'network_changes': False, 'credential_creation': False,
                'dependency_installs': False,
                'preserves': ['configuración, autenticación, datos, recibos y conversaciones; no se inventan sesiones'],
                'changes': [] if action == 'herdr_status' else
                    (['Sólo binario Herdr fijado; no reinicia el servidor. La versión del servidor puede seguir siendo distinta.']
                     if operation in ('herdr_install', 'herdr_update', 'herdr_rollback') else
                     ['Cambia sólo esta unidad Herdr. Una parada puede terminar panes; se comprueban agentes y proyectos afectados.'])}
        # Time is display-only; it must not make a confirmed plan immediately stale.
        token = {**plan, 'component_status': {k:v for k,v in diagnostics.items() if k != 'observed_at'}}
        plan['plan_token'] = hashlib.sha256(canonical(token)).hexdigest()
        return plan

    def _save(self, ledger):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(self.state.stat().st_uid == os.getuid() and not self.state.stat().st_mode & 0o077,
                'Directorio de mantenimiento Herdr no privado')
        atomic(self.ledger_path, canonical(ledger)); self.ledger = ledger

    def execute(self, action, *, release=None, expected_sha=None, expected_plan=None, apply=False, **kwargs):
        from .backup import assert_runtime_allowed
        assert_runtime_allowed(self.local.data_dir, self.state, self.path.parent)
        if not apply: return self.plan(action, release, expected_sha)
        # Reuses the host's existing lifecycle exclusion; no second worker loop.
        with self.base.exclusive():
            plan = self.plan(action, release, expected_sha)
            require(expected_sha == plan['release']['sha'] and expected_plan == plan['plan_token'], 'Confirma el SHA y plan Herdr vigentes')
            if action == 'herdr_status': return {**plan, 'dry_run': False, 'applied': False, 'verified': True}
            pending = self.ledger and self.ledger['phase'] == 'prepared'
            operation = self.ledger['action'] if action == 'review' and pending else action
            if operation == 'review':
                return {**plan, 'dry_run': False, 'applied': False, 'verified': True}
            ledger = dict(self.ledger) if pending else {
                'schema': 'aiorchestrator-herdr-lifecycle/1', 'machine_id': self.cfg.machine_id,
                'profile': str(self.profile_path), 'contract': self.contract(), 'phase': 'prepared', 'action': operation,
                'code': plan['release'], 'target': plan['asset'], 'before_sha256': plan['binary_sha256'],
                'previous': (self.ledger or {}).get('previous'),
                'unit_sha256': digest(self.unit) if self.unit.exists() else None,
                'step': 'stop' if operation in ('herdr_stop', 'herdr_restart') else 'start' if operation == 'herdr_start' else 'binary'}
            self._save(ledger)
            if ledger['step'] == 'binary': self._binary(ledger)
            if ledger['step'] == 'stop':
                info = self.service()
                require(info.get('ActiveState') in ('active', 'inactive', 'failed'), 'Herdr está en transición; concilia antes de actuar')
                if info.get('ActiveState') == 'active':
                    self.runtime(require_idle=True, require_identity=True)
                    self.system('stop')
                require(self.service().get('ActiveState') in ('inactive', 'failed'), 'Parada Herdr aún no verificada')
                ledger['step'] = 'start' if operation == 'herdr_restart' else 'done'; self._save(ledger)
            if ledger['step'] == 'start':
                info = self.service()
                require(info.get('ActiveState') in ('active', 'inactive', 'failed'), 'Herdr está en transición; concilia antes de actuar')
                if info.get('ActiveState') != 'active': self.system('start')
                ledger['step'] = 'verify_runtime'; self._save(ledger)
            if ledger['step'] == 'verify_runtime':
                require(self.service().get('ActiveState') == 'active', 'Arranque Herdr aún no verificado')
                self.runtime(require_identity=True)
                ledger['step'] = 'done'
            final_state = self.service().get('ActiveState')
            component_status = self.plan('herdr_status', release=plan['release']['path'])['component_status']
            ledger['phase'] = 'ready'; self._save(ledger)
            return {**plan, 'dry_run': False, 'applied': True, 'verified': True,
                    'service_state': final_state, 'component_status': component_status}

    def _binary(self, ledger):
        target = ledger['target']; artifact = self.state / ('artifact-' + target['sha256'])
        if not artifact.exists():
            body = Path(target['path']).read_bytes() if target.get('path') else self.fetch(target['url'])
            require(hashlib.sha256(body).hexdigest() == target['sha256'], 'SHA256 de artefacto Herdr incorrecto; no se instala')
            atomic(artifact, body); artifact.chmod(0o700)
        require(digest(artifact) == target['sha256'], 'Artefacto retenido no íntegro')
        executable(artifact, target['sha256'])
        # Only a pinned, verified vendor artifact is executed. Never an installer.
        require(self.version(artifact) == VERSION.fullmatch(target['version']).group(1), 'Versión del artefacto no coincide')
        help_text = self._call([str(artifact), '--help'])
        require(all(word in help_text for word in ('server', 'status', 'agent', '--session')), 'El binario no expone el contrato CLI requerido')
        current = digest(self.binary) if self.binary.exists() else None
        require(current in (ledger['before_sha256'], target['sha256']), 'Otro escritor cambió el binario Herdr; se conserva')
        if current != target['sha256']:
            if current:
                backup = self.state / ('artifact-' + current)
                if not backup.exists(): atomic(backup, self.binary.read_bytes()); backup.chmod(0o700)
                require(digest(backup) == current, 'Backup Herdr no íntegro')
                executable(backup, current)
                ledger['previous'] = {'path': str(backup), 'sha256': current, 'version': self.version()}
                self._save(ledger)
            self.binary.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic(self.binary, artifact.read_bytes()); self.binary.chmod(0o700)
        executable(self.binary, target['sha256'])
        require(digest(self.binary) == target['sha256'] and self.version() == VERSION.fullmatch(target['version']).group(1), 'Binario Herdr aplicado no verificado')
        if ledger['action'] == 'herdr_install' and not self.unit.exists():
            body = self._unit_body(); ledger['unit_sha256'] = hashlib.sha256(body).hexdigest(); self._save(ledger)
            self.unit.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic(self.unit, body)
        if ledger['action'] == 'herdr_install':
            self._call(self.base.prefix + ['daemon-reload'])
            # Installation prepares the service; it never starts/restarts panes.
        ledger['step'] = 'done'; self._save(ledger)
