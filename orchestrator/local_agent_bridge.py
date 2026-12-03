"""Same-process agent bridge: no listener, new credential, executor or mirror job.

Only explicit operator configuration routes this machine locally. All other
machines retain HTTPS/HMAC. The existing journal, native Herdr identity checks,
queue reservation, Git guards and closure/acceptance logic remain authoritative.
"""
from dataclasses import dataclass, asdict
import hashlib
import json
import os
import stat
import re
from pathlib import Path
import threading
from types import SimpleNamespace

from .remote_bridge import (Binding, BridgeService, LocalAdapter, Journal,
                            RemoteBridgeError, require, ident, canonical,
                            ensure_result_directory, local_result)
from .receipt_redaction import export_text
from .herdr import HerdrError
from . import clarification_io as clarify


from .acp_backends import LAUNCHERS
from .execution_backends import ACP, STRUCTURED, executor_target, initialize_executors
from .native_executor import OPEN_PROJECT_SESSION

@dataclass(frozen=True)
class LocalAgentConfig:
    machine_id: str
    project_id: str
    agent_id: str
    thread_id: str
    project_path: str
    herdr_name: str = ''
    pane_id: str = ''
    terminal_id: str = ''
    workspace_id: str = ''
    enabled: bool = False
    dispatch_enabled: bool = False
    handoff_confirmed: bool = False
    native_endpoint: str = ''
    state_dir: str = ''
    agy_launcher: str = ''
    acp_launcher: str = ''
    isolated_branch: str = ''
    shared_resources: tuple = ()
    goal_new_checkout: str = ''
    goal_new_branch: str = ''

    @property
    def acp(self):
        return self.agy_launcher or self.acp_launcher


def parse_config(value, project_root, *, own_checkout=True):
    if value is None:
        return None
    require(isinstance(value, dict) and not set(value)-set(LocalAgentConfig.__dataclass_fields__),
            'Configuración del agente local desconocida')
    try:
        cfg = LocalAgentConfig(**value)
    except TypeError:
        raise ValueError('Faltan identidades explícitas del agente local') from None
    for key, val in asdict(cfg).items():
        if key in ('enabled', 'dispatch_enabled', 'handoff_confirmed'):
            require(type(val) is bool, 'Permiso local no válido')
        elif key == 'thread_id' and cfg.acp and val == '':
            require(not (own_checkout or cfg.enabled or cfg.dispatch_enabled or cfg.handoff_confirmed or cfg.state_dir),
                    'Un perfil ACP sin sesión sólo se registra para consulta')
        elif key == 'goal_new_checkout':
            require(isinstance(val, str), 'Checkout de objetivos inválido')
        elif key in ('isolated_branch', 'goal_new_branch'):
            if val:
                from .goals import branch
                branch(val)
        elif key=='shared_resources':
            require(isinstance(val,(tuple,list)) and all(isinstance(v,str) and ident(v) for v in val),'Recursos compartidos no válidos')
        elif key == 'state_dir':
            require(isinstance(val, str), 'Directorio de estado local inválido')
        elif key == 'native_endpoint':
            require(isinstance(val,str),'Endpoint nativo inválido')
            if val:
                from .agent_inbox import codex_endpoint
                codex_endpoint(val)
        elif key in ('agy_launcher', 'acp_launcher'):
            if val:
                from .acp_executor import launcher_path
                launcher_path(val, backend='antigravity' if key == 'agy_launcher' else None)
            else:
                require(val == '', 'Lanzador ACP no válido')
        elif key in ('herdr_name','pane_id','terminal_id','workspace_id') and cfg.acp:
            require(val == '', 'ACP no utiliza vínculos Herdr')
        elif key != 'project_path':
            require(ident(val), 'Identidad local no válida')
    require(isinstance(cfg.project_path, str), 'Ruta local no válida')
    path = Path(cfg.project_path)
    require(path.is_absolute() and path.resolve() == path
            and (path == project_root.resolve() if own_checkout else path.is_dir() and path != project_root.resolve()),
            'El agente local requiere su checkout absoluto, existente y sin enlaces')
    if cfg.goal_new_checkout or cfg.goal_new_branch:
        from .goal_acp import validate_profile
        require(not own_checkout, 'Primer uso ACP sólo en un destino de proyecto')
        validate_profile(cfg, project_root)
    if cfg.isolated_branch:
        from .goal_lanes import certified
        require(certified(cfg) is not None,'La rama aislada y el checkout deben coincidir exactamente.')
    if cfg.state_dir:
        external = Path(cfg.state_dir)
        require(external.is_absolute() and external.resolve() == external
                and path_outside(external, path),
                'El estado externo debe quedar fuera del checkout objetivo')
    require(not (cfg.agy_launcher and cfg.acp_launcher), 'Selecciona un solo lanzador ACP')
    require(not cfg.acp or not cfg.native_endpoint, 'Selecciona un solo backend de ejecución')
    require(not cfg.acp or not own_checkout, 'ACP se configura como un agente de proyecto local')
    require(not cfg.dispatch_enabled or cfg.handoff_confirmed,
            'Falta cesión explícita del agente local; no se activa Codex')
    return cfg


def path_outside(path, root):
    return path != root and root not in path.parents


def paths_overlap(left, right):
    a, b = Path(left), Path(right)
    return a == b or a in b.parents or b in a.parents


def parse_project_configs(values, project_root, owner=None):
    """Explicit extra local owners; never discover, create or enable an agent."""
    require(isinstance(values, list), 'local_project_bridges debe ser una lista explícita')
    configs = tuple(parse_config(value, project_root, own_checkout=False) for value in values)
    require(all(cfg is not None for cfg in configs), 'Falta identidad del proyecto local')
    validate_distinct_owners(([owner] if owner else []) + list(configs))
    return configs


def validate_distinct_owners(configs):
    # Sharing an agent label/workspace is fine, sharing a physical conversation
    # through two aliases would bypass the same-owner queue and is not.
    seen = {key: set() for key in ('machine_id', 'herdr_name', 'pane_id', 'terminal_id', 'thread_id', 'state_dir')}
    projects, paths, agents = {}, {}, set()
    for cfg in configs:
        for key, values in seen.items():
            value = getattr(cfg, key)
            if not value:
                continue
            require(value not in values, 'Propietario local duplicado: ' + key)
            values.add(value)
        peers = projects.setdefault(cfg.project_id, [])
        if peers:
            from .goal_lanes import certified
            for peer in peers:
                if peer.project_path == cfg.project_path:
                    require(any(x.acp for x in configs if x.project_id == cfg.project_id),
                            'Propietario local duplicado: project_id')
                else:
                    a, b = certified(cfg), certified(peer)
                    # A certified checkout can coexist with a legacy checkout.
                    # The scheduler still gives legacy jobs project exclusivity.
                    require((a or b) and (not (a and b) or (a[0] == b[0] and a[2] != b[2]))
                            and not paths_overlap(cfg.project_path, peer.project_path),
                            'Propietario local duplicado: project_id')
        peers.append(cfg)
        require(paths.setdefault(cfg.project_path, cfg.project_id) == cfg.project_id,
                'El mismo checkout pertenece a otro proyecto')
        key = (cfg.project_id, cfg.agent_id)
        require(key not in agents, 'Agente duplicado en el mismo proyecto local')
        agents.add(key)


def initialize_local_bridges(manager, herdr):
    """Register configured destinations after the existing process lock only.

    The legacy AIO runtime remains the sole owner of local maintenance recipes.
    A broken additional destination does not replace it or stop healthy peers.
    """
    import logging
    owner = manager.cfg.local_agent_bridge
    extras = tuple(getattr(manager.cfg, 'local_project_bridges', ()))
    validate_distinct_owners(([owner] if owner else []) + list(extras))
    manager.local_bridge = None
    manager.local_bridges = {}
    for config in ([owner] if owner else []) + list(extras):
        if not config.enabled:
            continue
        try:
            runtime = LocalAgentBridge(manager, herdr, config=config)
            runtime.register()
        except (ValueError, OSError):
            logging.getLogger(__name__).warning(
                'Puente local %s bloqueado; conserva identidad/journal. Otros canales continúan.', config.machine_id)
            continue
        if config == owner:
            manager.local_bridge = runtime
        else:
            manager.local_bridges[config.machine_id] = runtime


class InProcessService(BridgeService):
    """Only handle() is exposed inside the owning process, never HTTP/auth."""
    def __init__(self, cfg, journal, adapter):
        self.cfg, self.journal, self.adapter = cfg, journal, adapter
        self.bindings = {b.key: b for b in cfg.bindings}
        require(len(self.bindings) == len(cfg.bindings), 'Vínculo local duplicado')
        for binding in cfg.bindings:
            adapter.validate(binding)

    def authenticate(self, headers, body):
        raise RemoteBridgeError('El transporte local no admite peticiones de red')


class SameQueueAdapter(LocalAdapter):
    result_correction_supported = False  # Different primary-job ownership; no native remote receipt recovery.
    def __init__(self, runtime, herdr):
        self.runtime = runtime
        self.cfg, self.db, self.herdr = runtime.manager.cfg, runtime.manager.db, herdr
        self.primary = None

    def validate(self, binding):
        require(binding == self.runtime.binding, 'Destino local distinto')
        path = Path(self.runtime.config.project_path)
        return SimpleNamespace(id=binding.project_id, path=path, result_dir=path/'.orq/results')

    def _identity(self, binding):
        if binding.backend in STRUCTURED:
            executor, target = executor_target(self, binding)
            return executor.identity(target, binding.thread_id, self.runtime.config.project_path)
        try:
            info = self.herdr.agent_get(binding.herdr_name, timeout=1)
        except HerdrError:
            raise RemoteBridgeError('No se pudo verificar Herdr local; no se activa ni envía', 'BLOCKED') from None
        require(isinstance(info, dict) and info.get('cwd') == self.runtime.config.project_path
                and all(info.get(k) == getattr(binding, k) for k in ('pane_id','terminal_id','workspace_id')),
                'Identidad física local no verificada', 'BLOCKED')
        native = self.herdr.conversation_of(binding.pane_id, info)
        require(native and native.get('id') == binding.thread_id and not native.get('ambiguous'),
                'Hilo nativo local no verificado; no se activa otro', 'BLOCKED')
        return info

    def binding_hash(self, binding):
        self.validate(binding)
        from .remote_bridge import binding_dict
        identity = {k:v for k,v in binding_dict(binding).items()
                    if k not in ('dispatch_enabled','handoff_confirmed')}
        return hashlib.sha256(canonical({'binding':identity,
               'path':self.runtime.config.project_path,'herdr_socket':self.cfg.herdr_socket})).hexdigest()

    def _job(self, command):
        remote = self.runtime.manager.store.job(command)
        binding = self.runtime.binding
        require(remote['machine_id'] == self.runtime.config.machine_id
                and all(remote['identity'].get(k) == getattr(binding, k)
                        for k in ('project_id', 'agent_id', 'thread_id'))
                and remote['identity'].get('dispatch_id') == command,
                'El despacho local pertenece a otra identidad')
        job = self.db.job(remote.get('primary_job_id'))
        require(job is not None and job['task_id'] == remote['identity']['task_id'],
                'Falta el job principal; no se crea otro')
        target = self.db.remote_target(job)
        require(target and target['machine_id'] == remote['machine_id']
                and all(target.get(k) == remote['identity'][k] for k in ('agent_id', 'thread_id'))
                and job['project_id'] == binding.project_id and job['agent_id'] == binding.agent_id,
                'El job principal no corresponde al destino local')
        return job

    def preflight_dispatch(self, binding, *, open_project_session=False):
        self.validate(binding)
        require(self.primary is not None, 'No hay job de la cola existente')
        require(not self.db.paused(), 'Cola pausada', 'BLOCKED')
        if not open_project_session:
            info = self._identity(binding)
            require(info.get('agent_status') in ('idle', 'done'),
                    'El propietario local sigue ocupado; no se autoencola ni se activa otra sesión', 'BLOCKED')
        ready, reason = self.runtime.manager.queue_ready(self.primary, session_required=not open_project_session)
        require(ready, reason, 'BLOCKED')
        require(not self.db.one('SELECT 1 FROM reservations WHERE resource=? AND job_id<>?',
                               ('project:'+binding.project_id, self.primary['id'])),
                'Otro job conserva el proyecto', 'BLOCKED')
        for peer in self.db.rows("SELECT * FROM jobs WHERE project_id=? AND id<>? AND status NOT IN ('succeeded','failed','cancelled')",
                                 (binding.project_id, self.primary['id'])):
            lanes=getattr(self.db,'lane_for_job',None)
            if lanes and lanes(self.primary,peer):
                continue
            # Admission is not ownership. Several never-sent jobs must be able
            # to wait behind the one chosen by reserve_next, not veto each other.
            # A queued label alone is insufficient: preserve any prior effect,
            # reservation, missing intent or retained dispatch for reconciliation.
            intent = self.db.one("SELECT state FROM intents WHERE job_id=? AND kind='send_prompt'", (peer['id'],))
            from .local_queue_recovery import pending
            require(peer['status'] == 'queued' and (peer['attempts'] == 0 or pending(self.runtime.manager,peer))
                    and peer['sent_at'] is None and intent is not None and intent['state'] == 'planned'
                    and not self.db.one('SELECT 1 FROM reservations WHERE job_id=?', (peer['id'],)),
                    'Hay otro trabajo local sin conciliar', 'BLOCKED')
            require(self.runtime.manager.queued_remote_job(self.runtime.config.machine_id, peer['id']) is None
                    or pending(self.runtime.manager,peer),
                    'Hay otro despacho local pendiente de conciliación', 'BLOCKED')

    def dispatch(self, binding, request):
        from .engine import build_prompt
        job = self._job(request['command_id'])
        payload = request['payload']
        require(job['title'] == payload['title'] and job['instructions'] == payload['instructions']
                and json.loads(job['criteria_json']) == payload['criteria'], 'Contenido local distinto del job retenido')
        from .local_queue_recovery import rejected_attempts
        require(self.db.intent(job['id'], 'send_prompt')['state'] == 'in_flight'
                and job['attempts'] == 1+rejected_attempts(self.runtime.manager,job,request['command_id']),
                'Falta intención única de la cola')
        self.preflight_dispatch(binding, open_project_session=payload.get('session_policy') == OPEN_PROJECT_SESSION)
        if binding.backend != 'codex':
            self._identity(binding)
        from .ticket_preparation import annex, frozen_note
        auxiliary = annex(frozen_note(self.db, job))
        if binding.backend in STRUCTURED:
            executor, target = executor_target(self, binding)
            options = {'auxiliary_context': auxiliary} if auxiliary else {}
            if payload.get('session_policy'):
                configs = (self.cfg.local_agent_bridge, *self.cfg.local_project_bridges)
                options['excluded_threads'] = {config.thread_id for config in configs
                                               if config and config.native_endpoint
                                               and config.machine_id != self.runtime.config.machine_id}
            if not auxiliary and binding.backend in ACP and self.cfg.prepare_tickets:
                from .ticket_preparation import freeze_ready_acp_note
                options['ready_auxiliary'] = lambda: freeze_ready_acp_note(self.db, job, request['command_id'])
            state, result = executor.dispatch(target, binding.thread_id, self.runtime.config.project_path, request,
                                              **options)
            return state,{**result,'local_job_id':job['id']}
        ensure_result_directory(self.validate(binding))
        # BridgeService has already claimed the durable journal. Any exception
        # conserves UNCERTAIN; no replay or second queue job is attempted.
        project=self.validate(binding)
        context=clarify.prepare(project,job,request['command_id'],self.binding_hash(binding),binding.thread_id,self.db.path)
        self.herdr.agent_prompt(binding.herdr_name, build_prompt(job,project,clarification_context=context) + auxiliary)
        return 'DELIVERED', {'dispatch_id': request['command_id'], 'local_job_id': job['id'],
                             'phase': 'prompt_delivered', 'technical_status': 'unknown', 'acceptance': 'NOT_INFERRED'}

    def clarification_job(self, binding, retained):
        return self._job(retained['command_id'])

    def observe(self, binding, request, retained):
        if retained['state'] == 'RECONCILED':
            return json.loads(retained['result_json']), None
        command = request['payload']['dispatch_id']
        job = self._job(command)
        if binding.backend in STRUCTURED:
            executor, target = executor_target(self, binding)
            result, state = executor.observe(target, binding.thread_id, self.runtime.config.project_path, request, retained)
            return {**result,'local_job_id':job['id']},state
        info = self._identity(binding)
        phase = info.get('agent_status', 'unknown')
        result = {'dispatch_id': command, 'local_job_id': job['id'], 'phase': phase,
                  'technical_status': {'working': 'running', 'blocked': 'blocked'}.get(phase, 'unknown'),
                  'summary': 'Estado técnico local; aceptación no inferida', 'evidence': [],
                  'acceptance': 'NOT_INFERRED', 'cursor': '', 'has_more': False}
        if request['operation'] == 'results':
            text = export_text(self.herdr.agent_read_visible(binding.herdr_name), (job['nonce'],))
            self._identity(binding)
            if text:
                sha = hashlib.sha256(text.encode()).hexdigest()
                result['evidence'].append({'id': 'herdr:'+sha, 'kind': 'capture', 'sha256': sha, 'content': text})
        receipt = local_result(job, self.validate(binding),
                               retain_native=lambda raw:self.runtime.retain_native(job['id'],raw))
        if receipt:
            result.update({k: receipt[k] for k in ('technical_status', 'summary', 'phase')})
            result['evidence'].append(receipt['evidence'])
            # Only RemoteMachineManager._sync_queue_job releases this same job.
            # Do not mark the primary terminal before its closure proof exists.
            return result, 'RECONCILED' if receipt['technical_status'] in ('succeeded','failed') else None
        return result, None


class LocalAgentBridge:
    def __init__(self, manager, herdr, *, config=None):
        self.manager, self.config = manager, config or manager.cfg.local_agent_bridge
        cfg = self.config
        require(cfg and cfg.enabled and manager.db is not None, 'Puente local no configurado')
        backend = LAUNCHERS[Path(cfg.acp).name] if cfg.acp else ('codex' if cfg.native_endpoint else 'herdr')
        self.binding = Binding(cfg.project_id, cfg.agent_id, cfg.thread_id, backend,
                               ('status', 'results', 'dispatch'), cfg.dispatch_enabled,
                               cfg.handoff_confirmed, cfg.herdr_name, cfg.pane_id,
                               cfg.terminal_id, cfg.workspace_id, native_endpoint=cfg.native_endpoint,
                               agy_launcher=cfg.agy_launcher, acp_launcher=cfg.acp_launcher)
        project = manager.cfg.projects.get(cfg.project_id)
        from .goal_lanes import certified
        current=certified(cfg)
        def same_repo():
            if not current or not project:return False
            from .goal_git import identity
            return identity(project.path)[0]==current[0] and str(project.path)!=cfg.project_path
        require(project is None or (project.mode == 'herdr' and ((cfg.acp
                                    and project.path == Path(cfg.project_path)) or same_repo())),
                'El proyecto registrado debe ser el mismo checkout y no puede estar en modo CONTROL')
        other_owners = {peer.machine_id for peer in getattr(manager.cfg, 'local_project_bridges', ())
                        if peer.project_id == cfg.project_id and (peer.project_path == cfg.project_path or (current and certified(peer) and certified(peer)[0]==current[0]))}
        allowed_channels = {cfg.machine_id} | (other_owners if cfg.acp else set())
        require(cfg.project_id not in manager.cfg.bridges
                and all(ch.machine_id in allowed_channels for pid, ch in manager.cfg.remote_git_channels.items()
                        if pid == cfg.project_id),
                'El agente local no sustituye al propietario de un canal existente')
        with manager.store.connect() as c:
            row = c.execute('SELECT data FROM remote_machines WHERE id=?', (cfg.machine_id,)).fetchone()
            require(row is None or json.loads(row[0]).get('transport') == 'local',
                    'No se adopta una máquina HTTPS como destino local')
        owner = manager.cfg.local_agent_bridge
        extras = tuple(getattr(manager.cfg, 'local_project_bridges', ()))
        require(cfg == owner or cfg in extras, 'Destino local no configurado explícitamente')
        validate_distinct_owners(([owner] if owner else []) + list(extras))
        if cfg.state_dir:
            state = Path(cfg.state_dir)
            require(state.is_dir(), 'El estado externo debe trasladarse y conciliarse antes de activarlo')
        elif cfg == owner:
            state = manager.cfg.data_dir/'local-agent-bridge'
        else:
            parent = manager.cfg.data_dir/'local-project-bridges'
            require(not parent.is_symlink(), 'Estado local no verificable')
            parent.mkdir(mode=0o700, exist_ok=True)
            info = parent.stat()
            require(info.st_uid == os.getuid() and not info.st_mode & 0o077, 'Estado local no privado')
            state = parent/cfg.machine_id
        self.state_dir = state
        require(not state.is_symlink(), 'Estado local no verificable')
        state.mkdir(mode=0o700, exist_ok=True)
        info = state.stat()
        require(info.st_uid == os.getuid() and not info.st_mode & 0o077, 'Estado local no privado')
        owner_key = 'local_agent_bridge.owner:'+cfg.machine_id
        previous = manager.db.one('SELECT value FROM settings WHERE key=?', (owner_key,))
        require(previous is None or (state/'journal.sqlite').is_file(), 'Journal local perdido; no se reinicia')
        journal_path = state/'journal.sqlite'
        if journal_path.exists():
            info = journal_path.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                    and not info.st_mode & 0o077, 'Journal local no privado')
        else:
            fd = os.open(journal_path, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600)
            os.close(fd)
        self.journal = Journal(journal_path, cfg.machine_id, manager.authority_id)
        owner = canonical({'machine_id':cfg.machine_id,'authority_id':manager.authority_id,
                           'journal_path':str(state/'journal.sqlite'),'journal_id':self.journal.journal_id,
                           'project_id':cfg.project_id,'agent_id':cfg.agent_id,'thread_id':cfg.thread_id,
                           'project_path':cfg.project_path,'pane_id':cfg.pane_id,'terminal_id':cfg.terminal_id,
                           'workspace_id':cfg.workspace_id,'herdr_name':cfg.herdr_name,
                           **{field: getattr(cfg, field) for field in ('agy_launcher', 'acp_launcher')
                              if getattr(cfg, field)}}).decode()
        with manager.db.tx() as c:
            row = c.execute('SELECT value FROM settings WHERE key=?', (owner_key,)).fetchone()
            require(row is None or row[0] == owner, 'La identidad local cambió; conserva el journal y concilia')
            c.execute('INSERT OR IGNORE INTO settings VALUES (?,?)', (owner_key, owner))
        self.adapter = SameQueueAdapter(self, herdr)
        initialize_executors(self.adapter, self.journal, (self.binding,))
        bridge_cfg = SimpleNamespace(machine_id=cfg.machine_id, authority_id=manager.authority_id,
                                     enabled=True, bindings=(self.binding,))
        self.service = InProcessService(bridge_cfg, self.journal, self.adapter)
        self.lock = threading.RLock()
        from .session_recovery import SessionRecovery
        self.session_recovery = SessionRecovery(self)

    def retain_native(self, job_id, raw):
        require(re.fullmatch(r'j[0-9a-f]{10}', job_id) is not None, 'Identidad de recibo local inválida')
        directory = self.state_dir/'native-results'
        require(not directory.is_symlink(), 'Archivo nativo no verificable')
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.stat()
        require(info.st_uid == os.getuid() and not info.st_mode & 0o077, 'Archivo nativo no privado')
        path = directory/(job_id+'.json')
        try:
            fd = os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            fd = os.open(path, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
            with os.fdopen(fd,'rb') as stream:
                info = os.fstat(stream.fileno())
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 200000
                        and info.st_uid == os.getuid() and not info.st_mode & 0o077
                        and stream.read(200001) == raw, 'Recibo nativo retenido cambió; conserva y concilia')
            return
        with os.fdopen(fd,'wb') as stream:
            stream.write(raw);stream.flush();os.fsync(stream.fileno())
        fd = os.open(directory,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(fd)
        finally:os.close(fd)

    def ready(self):
        if not self.config.dispatch_enabled or not self.config.handoff_confirmed:
            return False, 'Despacho local no autorizado o cesión pendiente'
        try:
            info = self.adapter._identity(self.binding)
            if info.get('agent_status') not in ('idle', 'done'):
                return False, 'El propietario local está ocupado; espera sin reservar ni enviar'
            return True, ''
        except (ValueError, OSError):
            return False, 'Identidad local no verificable; no se activa otra sesión'

    def call(self, machine, envelope):
        require(machine.get('transport') == 'local' and machine['id'] == self.config.machine_id,
                'No se sustituye un transporte remoto por el local')
        with self.lock:
            self.adapter.primary = self.adapter._job(envelope['command_id']) if envelope['operation']=='dispatch' else None
            try:
                return self.service.handle(envelope)
            finally:
                self.adapter.primary = None

    def register(self):
        from urllib.parse import urlsplit
        cfg = self.config
        with self.manager.store.lock, self.manager.store.connect() as c:
            old = c.execute('SELECT data FROM remote_machines WHERE id=?', (cfg.machine_id,)).fetchone()
            if old:
                value = json.loads(old[0])
                require(value.get('transport') == 'local' and value['projects'] == [cfg.project_id]
                        and value['agents'] == {cfg.project_id:[cfg.agent_id]}, 'Máquina local ya ocupada por otro destino')
                return
            origin = urlsplit(self.manager.cfg.public_origin)
            value = {'id':cfg.machine_id,'label':('Agente AIO local (sin endpoint de red)' if cfg == self.manager.cfg.local_agent_bridge
                              else 'Agente local: ' + cfg.project_id + ' (sin endpoint de red)'),
                     'transport':'local','address':origin.hostname,'port':origin.port or 443,
                     'projects':[cfg.project_id],'agents':{cfg.project_id:[cfg.agent_id]},
                     'status':'unpaired','revision':1,'capabilities':{},'observed_at':None,'last_error':'',
                     'history':[{'at':self.manager.clock(),'action':'registered-local','by':'explicit-local-config'}]}
            self.manager.store.put(value,c)
