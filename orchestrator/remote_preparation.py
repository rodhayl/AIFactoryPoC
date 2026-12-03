"""Prepare a pinned AIO release in an isolated checkout/venv, never install it.

Invoked by the existing one-shot admin journal, also through its stdlib bootstrap
bundle. The server-owned profile fixes source, directories and executables; the
GUI can select only a complete commit identity. No base Python/uv installation,
service command, credential creation or network configuration is implemented.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
import tomllib
from types import SimpleNamespace
from urllib.parse import urlsplit

from .remote_bridge import canonical, require, RemoteBridgeError
from .remote_lifecycle import safe_path, atomic

ACTIONS = ('prepare_release',)
SHA = re.compile(r'[0-9a-f]{40}\Z')
SCHEMA = 'aiorchestrator-release-preparation/1'
CODES = {
    'git_missing': 'Falta Git utilizable por el propietario del servicio.',
    'uv_missing': 'Falta uv existente. Prepáralo por la vía autorizada; no se instala en el entorno base.',
    'python_missing': 'Falta Python 3.12 existente. No se descarga ni cambia Python del sistema.',
    'git_access': 'No se verificó acceso al repositorio privado con las credenciales existentes.',
    'target_exists': 'El destino ya existe sin recibo propio coincidente; se conserva sin modificar.',
    'release_changed': 'La release retenida ya no coincide con su código, entorno o recibo. Se conserva y no se da por preparada.',
    'pending': 'Hay una preparación parcial o incierta. Revisa el recibo; no se repite automáticamente.',
}


def repository(value):
    require(isinstance(value, str) and 0 < len(value) <= 1024 and not any(c.isspace() for c in value), 'Repositorio no válido')
    if value.startswith('/'):
        return str(safe_path(value))
    parsed = urlsplit(value)
    require(parsed.scheme in ('https', 'ssh') and parsed.hostname and not parsed.password and not parsed.query and not parsed.fragment,
            'Fija un URL Git HTTPS o SSH sin secretos ni parámetros')
    require(parsed.scheme != 'https' or parsed.username is None, 'No se permiten credenciales en el URL Git')
    require(parsed.path.endswith('.git') and parsed.path.startswith('/') and '..' not in parsed.path.split('/'), 'Ruta Git no válida')
    return value


def private_json(path):
    path = safe_path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid() and not info.st_mode & 0o022,
                'El perfil o recibo debe ser un archivo propio no modificable por otros')
        raw = stream.read(1_000_001)
    require(len(raw) <= 1_000_000, 'Perfil o recibo demasiado grande')
    value = json.loads(raw)
    require(isinstance(value, dict), 'Perfil o recibo inválido')
    return value, hashlib.sha256(raw).hexdigest()


def runner(argv, *, cwd=None, env=None):
    try:
        reply = subprocess.run(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=900, check=False, umask=0o077)
    except (OSError, subprocess.SubprocessError):
        raise RemoteBridgeError('La preparación no respondió; conserva su estado y concilia antes de repetir', 'UNCERTAIN') from None
    require(len(reply.stdout) <= 1_000_000, 'Salida de preparación demasiado grande')
    return reply.returncode, reply.stdout.decode('utf-8', errors='replace')


class ReleasePreparation:
    component = 'release_preparation'
    initial_action = 'review'

    def __init__(self, config, *, selected_sha=None, scope='user', runner=runner):
        self.path = safe_path(config)
        self.profile, self.profile_sha = private_json(self.path)
        p = self.profile
        require(set(p) == {'schema', 'machine_id', 'authority_id', 'private_repository', 'repository', 'releases_root', 'state_dir', 'python', 'uv'},
                'Perfil de preparación incompatible')
        require(p['schema'] == SCHEMA and p['private_repository'] is True, 'Falta un repositorio privado expresamente configurado')
        require(all(isinstance(p[k], str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', p[k]) for k in ('machine_id', 'authority_id')),
                'Identidad de preparación no válida')
        require(scope in ('user', 'system'), 'Ámbito de perfil no válido')
        self.scope, self.runner = scope, runner
        self.cfg = SimpleNamespace(machine_id=p['machine_id'], authority_id=p['authority_id'])
        self.state, self.root = safe_path(p['state_dir']), safe_path(p['releases_root'])
        require(self.root != self.state and self.root not in self.state.parents and self.state not in self.root.parents,
                'El estado y las releases deben tener directorios separados')
        self.python, self.uv = str(safe_path(p['python'])), str(safe_path(p['uv']))
        self.source = repository(p['repository'])
        self.local = SimpleNamespace(data_dir=self.state)
        self.ledger_path = self.state / 'release-preparation.json'
        self.ledger = private_json(self.ledger_path)[0] if self.ledger_path.exists() else None
        if self.ledger:
            require(self.ledger.get('schema') == SCHEMA and self.ledger.get('profile_sha256') == self.profile_sha,
                    'La preparación retenida pertenece a otro perfil; no se reutiliza')
        self.sha = selected_sha or (self.ledger or {}).get('sha')
        require(isinstance(self.sha, str) and SHA.fullmatch(self.sha), 'Selecciona el SHA Git completo de 40 caracteres')
        self.target = self.root / self.sha
        self.receipt_path = self.state / (self.sha + '.json')
        self.env = {k: os.environ[k] for k in ('PATH', 'HOME', 'SSH_AUTH_SOCK', 'LANG') if k in os.environ}
        self.env.update(GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0', GIT_CONFIG_NOSYSTEM='1',
                        GIT_SSH_COMMAND='ssh -oBatchMode=yes -oStrictHostKeyChecking=yes -oUpdateHostKeys=no -oForwardAgent=no',
                        UV_PYTHON_DOWNLOADS='never', UV_NO_MANAGED_PYTHON='1', UV_KEYRING_PROVIDER='disabled',
                        UV_PROJECT_ENVIRONMENT=str(self.target / '.venv'), UV_CACHE_DIR=str(self.state / 'uv-cache'))

    def call(self, argv, *, cwd=None):
        code, out = self.runner(argv, cwd=cwd, env=self.env)
        require(code == 0, 'No se completó una fase de preparación; conserva su recibo y revisa los requisitos', 'BLOCKED')
        return out

    def git(self, *args, cwd=None):
        return self.call(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-c', 'init.templateDir=', *args], cwd=cwd)

    def inventory(self):
        diagnostics = []
        for argv, code, pattern in ((['git', '--version'], 'git_missing', r'git version .+'),
                                    ([self.uv, '--version'], 'uv_missing', r'uv \d+\.\d+\.\d+.*'),
                                    ([self.python, '--version'], 'python_missing', r'Python 3\.12\.\d+')):
            try:
                if not re.fullmatch(pattern, self.call(argv).strip()): diagnostics.append(code)
            except RemoteBridgeError:
                diagnostics.append(code)
        if 'git_missing' not in diagnostics:
            try:
                # Detect global URL rewrites before using existing authentication.
                resolved = self.git('ls-remote', '--get-url', self.source).strip()
                require(resolved == self.source, 'El URL Git configurado se reescribe; fija el destino efectivo autorizado')
                self.git('ls-remote', '--refs', self.source)
            except RemoteBridgeError:
                diagnostics.append('git_access')
        return diagnostics

    def own_receipt(self):
        if not self.receipt_path.exists(): return None
        value, _ = private_json(self.receipt_path)
        require(value.get('profile_sha256') == self.profile_sha and value.get('sha') == self.sha and value.get('target') == str(self.target),
                'El recibo de release pertenece a otra identidad')
        return value

    def plan(self, action, release=None, expected_sha=None, **kwargs):
        require(action in ('prepare_release', 'review'), 'Operación de preparación no permitida')
        require(expected_sha is None or expected_sha == self.sha, 'La release elegida cambió')
        _, digest = private_json(self.path)
        require(digest == self.profile_sha, 'El perfil cambió; consulta un nuevo plan')
        # A recovery read does not repeat dependency installation or Git writes.
        self.ledger = private_json(self.ledger_path)[0] if self.ledger_path.exists() else None
        receipt = self.own_receipt()
        diagnostics = self.inventory() if action == 'prepare_release' else []
        if self.target.exists() and not (receipt and receipt.get('phase') in ('prepared', 'reconciled')):
            diagnostics.append('target_exists')
        if self.ledger and self.ledger.get('phase') not in ('prepared', 'reconciled'):
            diagnostics.append('pending')
        retained_prepared = receipt and receipt.get('phase') == 'prepared'
        if retained_prepared:
            try: self.verify_release()
            except RemoteBridgeError: diagnostics.append('release_changed')
        release = {'path': str(self.target), 'sha': self.sha, 'python': 'Python 3.12'}
        status = 'prepared' if retained_prepared and not diagnostics else 'requirements_pending' if diagnostics or action == 'review' else 'requirements_checked'
        plan = {'action': action, 'component': self.component, 'machine_id': self.cfg.machine_id, 'authority_id': self.cfg.authority_id,
                'scope': self.scope, 'unit': '', 'release': release, 'bindings': [], 'affected_projects': [],
                'dry_run': True, 'applied': False, 'verified': False, 'observed': {'preparation_status': status},
                'network_changes': False, 'credential_creation': False, 'dependency_installs': action == 'prepare_release',
                'diagnostics': [{'code': x, 'message': CODES[x]} for x in dict.fromkeys(diagnostics)],
                'progress': (receipt or self.ledger or {}).get('progress', []),
                'preserves': ['Servicio actual, configuración, agentes, hilos, resultados y releases anteriores'],
                'changes': ['Preparar sólo checkout privado en SHA fijo y dependencias fijadas en venv propia; no instalar ni activar servicios'] if action == 'prepare_release' else ['Leer y conciliar evidencia de preparación sin repetir descargas ni instalación'],
                'pending_action': 'prepare_release' if self.ledger and self.ledger.get('phase') not in ('prepared', 'reconciled') else None}
        plan['plan_token'] = hashlib.sha256(canonical({'plan': plan, 'profile_sha256': self.profile_sha, 'receipt': receipt, 'ledger': self.ledger})).hexdigest()
        return plan

    def checkpoint(self, phase, *, complete=False):
        now = time.time()
        self.ledger['phase'] = phase
        self.ledger['progress'].append({'phase': phase, 'at': now})
        atomic(self.ledger_path, canonical(self.ledger))
        atomic(self.receipt_path, canonical(self.ledger))

    def venv_guard(self, *, allow_existing):
        # A repository may contain a tracked .venv symlink or directory. Never
        # let uv adopt it or follow any directory link out of this owned release.
        require(safe_path(self.target) == self.target, 'La release se desvió de su ruta propia')
        require(not self.git('ls-files', '--', '.venv', cwd=self.target).strip(), 'El repositorio contiene una venv seguida; no se adopta')
        venv = self.target / '.venv'
        require(not venv.is_symlink(), 'La venv es un enlace; no se escribe fuera de la release')
        if not venv.exists():
            return
        receipt = self.own_receipt()
        require(allow_existing and receipt and any(x.get('phase') == 'dependencies_started' for x in receipt.get('progress', []) if isinstance(x, dict)),
                'La venv existente no pertenece a una preparación retenida')
        require(venv.is_dir() and venv.stat().st_uid == os.getuid() and not venv.stat().st_mode & 0o022, 'Venv no propia o modificable por otros')
        for root, dirs, files in os.walk(venv, followlinks=False):
            for name in dirs + files:
                path = Path(root) / name
                if path.is_symlink():
                    destination = path.resolve()
                    interpreter = path.parent == venv / 'bin' and name in ('python', 'python3', 'python3.12')
                    require(destination.is_relative_to(venv) or interpreter and destination == Path(self.python).resolve(),
                            'La venv contiene un enlace fuera de su entorno propio')
                elif path.is_dir():
                    info = path.stat()
                    require(info.st_uid == os.getuid() and not info.st_mode & 0o022, 'Directorio de venv no propio o modificable')

    def check_lock(self):
        for name in ('pyproject.toml', 'uv.lock', 'orchestrator/remote_bridge.py'):
            p = self.target / name
            require(p.is_file() and not p.is_symlink(), 'La release no contiene los ficheros AIO requeridos')
            self.git('ls-files', '--error-unmatch', name, cwd=self.target)
        raw = (self.target / 'uv.lock').read_bytes()
        lock = tomllib.loads(raw.decode())
        require(lock.get('requires-python') == '==3.12.*' or lock.get('requires-python') == '>=3.12, <3.13', 'El lock no fija Python 3.12')
        require(isinstance(lock.get('package'), list) and lock['package'], 'Lock de dependencias vacío')
        for package in lock['package']:
            source = package.get('source')
            require(source in ({'registry': 'https://pypi.org/simple'}, {'virtual': '.'}),
                    'El lock requiere una fuente no autorizada; no se instala')
            for artifact in [package.get('sdist'), *package.get('wheels', [])]:
                if artifact is None: continue
                parsed = urlsplit(artifact.get('url', ''))
                require(parsed.scheme == 'https' and parsed.hostname == 'files.pythonhosted.org' and not parsed.username and not parsed.query and not parsed.fragment
                        and re.fullmatch(r'sha256:[0-9a-f]{64}', artifact.get('hash', '')), 'Artefacto no fijado a PyPI oficial')
        return hashlib.sha256(raw).hexdigest()

    def execute(self, action, *, release=None, expected_sha=None, expected_plan=None, apply=False, **kwargs):
        plan = self.plan(action, release, expected_sha)
        if not apply: return plan
        require(plan['plan_token'] == expected_plan, 'El plan cambió; no se ejecuta otra preparación')
        if action == 'review':
            if plan['observed']['preparation_status'] == 'prepared':
                return {**plan, 'dry_run': False, 'applied': False, 'verified': True}
            # The existing admin lock fences a live preparer before reconciliation.
            # A subsequent explicit plan may resume only this owned checkout.
            if self.ledger and self.ledger.get('sha') == self.sha and self.ledger.get('phase') != 'prepared':
                self.checkpoint('reconciled')
            return {**plan, 'dry_run': False, 'applied': False, 'verified': True,
                    'observed': {'preparation_status': 'requirements_pending'},
                    'progress': (self.ledger or {}).get('progress', [])}
        require(not plan['diagnostics'], 'Faltan requisitos de preparación; no se aplica el plan', 'BLOCKED')
        if plan['observed']['preparation_status'] == 'prepared':
            self.verify_release()
            return {**plan, 'dry_run': False, 'applied': False, 'verified': True}
        for directory in (self.state, self.root):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = directory.stat()
            require(info.st_uid == os.getuid() and not info.st_mode & 0o022 and not directory.is_symlink(), 'Directorio de preparación no propio o modificable')
        receipt = self.own_receipt()
        resume = self.target.exists() and receipt and receipt.get('phase') == 'reconciled'
        require(not self.target.exists() or resume, 'Se conserva el destino existente sin modificar')
        self.ledger = receipt if resume else {'schema': SCHEMA, 'profile_sha256': self.profile_sha, 'sha': self.sha,
                                              'target': str(self.target), 'phase': 'claimed', 'progress': []}
        if resume:
            # Never reset or clean an existing checkout, even our own partial one.
            require(self.git('rev-parse', '--show-toplevel', cwd=self.target).strip() == str(self.target), 'Checkout parcial no verificable')
            require(not self.git('status', '--porcelain', '--untracked-files=all', cwd=self.target).strip(), 'El checkout parcial tiene cambios; se conserva')
            self.checkpoint('resuming')
        else:
            self.checkpoint('claimed')
            self.git('clone', '--no-checkout', '--no-hardlinks', '--', self.source, str(self.target))
            self.checkpoint('checkout_created')
        require(self.git('remote', 'get-url', 'origin', cwd=self.target).strip() == self.source, 'El checkout apunta a otro repositorio')
        self.git('fetch', '--no-tags', 'origin', self.sha, cwd=self.target)
        self.git('-c', 'advice.detachedHead=false', 'checkout', '--detach', self.sha, cwd=self.target)
        require(self.git('rev-parse', '--verify', 'HEAD', cwd=self.target).strip() == self.sha, 'El SHA preparado no coincide')
        self.checkpoint('sha_verified')
        lock_sha = self.check_lock()
        self.ledger['lock_sha256'] = lock_sha
        self.venv_guard(allow_existing=bool(resume))
        safe_path(self.state / 'uv-cache')
        self.call([self.uv, 'lock', '--check', '--offline', '--no-managed-python', '--no-python-downloads', '--no-config', '--python', self.python], cwd=self.target)
        self.checkpoint('dependencies_started')
        self.venv_guard(allow_existing=bool(resume))
        self.call([self.uv, 'sync', '--frozen', '--no-dev', '--no-install-project', '--no-managed-python', '--no-python-downloads', '--no-config', '--python', self.python], cwd=self.target)
        require(hashlib.sha256((self.target / 'uv.lock').read_bytes()).hexdigest() == lock_sha, 'La instalación alteró el lock')
        self.verify_release()
        self.checkpoint('prepared', complete=True)
        return {**plan, 'dry_run': False, 'applied': True, 'verified': True, 'observed': {'preparation_status': 'prepared'},
                'progress': self.ledger['progress']}

    def verify_release(self):
        self.venv_guard(allow_existing=True)
        require(self.target.is_dir() and not self.target.is_symlink(), 'Release preparada ausente o enlazada')
        require(self.git('rev-parse', '--verify', 'HEAD', cwd=self.target).strip() == self.sha, 'Cambió el SHA de la release')
        require(not self.git('status', '--porcelain', '--untracked-files=no', cwd=self.target).strip(), 'La release conserva cambios no confirmados')
        self.check_lock()
        python = self.target / '.venv/bin/python'
        require(python.is_file() and (self.target / '.venv/pyvenv.cfg').is_file(), 'Venv incompleta')
        version = self.call([str(python), '--version']).strip()
        require(re.fullmatch(r'Python 3\.12\.\d+', version), 'Venv con Python distinto')
        self.call([str(python), '-I', '-c', "import importlib.util,sys;sys.exit(not all(importlib.util.find_spec(x) for x in ('langgraph','starlette','uvicorn','jinja2','websockets','apscheduler','litellm')))"])
