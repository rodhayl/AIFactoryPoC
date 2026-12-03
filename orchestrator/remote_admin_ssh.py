"""Explicit GUI maintenance using server-authorized, pinned SSH profiles.

This is not a second task dispatcher. It journals one operator-requested local
Lifecycle action; uncertain effects can only be reconciled, never auto-retried.
"""
from __future__ import annotations

from .execution_backends import BACKENDS, STRUCTURED

import hashlib
import fcntl
import stat
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import tempfile
import time
import math
from types import SimpleNamespace

from .remote_admin import SCHEMA, recovery_chain
from .remote_machines import canonical, RemoteMachineError, validate_address, KEY, require_remote_maintenance

from .remote_admin import ACTIONS
LABELS = {'bindings_inventory': 'Observar destinos existentes para vincular', 'add_bindings': 'Añadir vínculos seleccionados', 'offline_backup': 'Crear copia offline de AIO', 'offline_verify': 'Verificar copia previa', 'offline_restore_test': 'Ensayar recuperación en copia inerte', 'prepare_release': 'Preparar release y entorno aislado', 'install': 'Instalar puente preparado', 'review': 'Comprobar / recuperar',
          'update': 'Actualizar puente', 'rollback': 'Revertir puente', 'uninstall': 'Retirar puente conservando datos',
          'diagnose': 'Diagnosticar puente (sólo lectura)', 'start': 'Arrancar puente',
          'stop': 'Parar puente, no los agentes', 'restart': 'Reiniciar puente, no los agentes'}
LABELS.update({'herdr_status': 'Diagnosticar Herdr (sólo lectura)', 'herdr_install': 'Preparar binario y servicio Herdr',
              'herdr_start': 'Arrancar servidor Herdr', 'herdr_stop': 'Parar servidor Herdr y sus panes',
              'herdr_restart': 'Reiniciar servidor Herdr y comprobar identidades',
              'herdr_update': 'Actualizar sólo el binario Herdr', 'herdr_rollback': 'Revertir sólo el binario Herdr'})


def check(condition, message, code='invalid'):
    if not condition:
        raise RemoteMachineError(code, message)


def path(value):
    check(isinstance(value, str) and re.fullmatch(r'/[A-Za-z0-9_./:-]+', value)
          and '..' not in Path(value).parts, 'Se requiere una ruta absoluta simple en el perfil del servidor')
    return value


def profiles(values):
    check(isinstance(values, list), 'remote_admin debe ser una lista de perfiles explícitos')
    result = {}
    for original in values:
        check(isinstance(original, dict) and not set(original) - {'machine_id', 'address', 'user', 'port',
              'checkout', 'config', 'known_hosts', 'identity_file', 'scope', 'actions', 'update_release', 'component_config', 'release_config', 'bootstrap_python', 'maintenance_config'},
              'Perfil SSH desconocido o inválido')
        p = dict(original); mid = p.pop('machine_id', '')
        check(isinstance(mid, str) and re.fullmatch(r'[a-z][a-z0-9_-]{0,47}', mid) and mid not in result,
              'Identificador SSH duplicado o inválido')
        p['address'] = validate_address(p.get('address'))
        check(isinstance(p.get('user'), str) and re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', p['user']), 'Usuario SSH no válido')
        p['port'] = p.get('port', 22)
        check(type(p['port']) is int and 1 <= p['port'] <= 65535, 'Puerto SSH no válido')
        for name in ('checkout', 'config', 'known_hosts'):
            p[name] = path(p.get(name))
        for name in ('identity_file', 'update_release', 'component_config', 'release_config', 'bootstrap_python', 'maintenance_config'):
            if p.get(name): p[name] = path(p[name])
        p['scope'] = p.get('scope', 'user')
        check(p['scope'] in ('user', 'system'), 'Ámbito de mantenimiento no válido')
        p['actions'] = p.get('actions', ['review'])
        check(isinstance(p['actions'], list) and p['actions'] and all(a in ACTIONS for a in p['actions'])
              and len(set(p['actions'])) == len(p['actions']), 'Acciones SSH no válidas')
        check('update' not in p['actions'] or p.get('update_release'), 'Fija update_release antes de permitir actualizaciones')
        check(not any(x.startswith('herdr_') for x in p['actions']) or p.get('component_config'), 'Falta perfil remoto explícito para administrar Herdr')
        check('prepare_release' not in p['actions'] or p.get('release_config'), 'Falta perfil remoto de preparación de release')
        check(not any(a.startswith('offline_') for a in p['actions']) or p.get('maintenance_config'), 'Falta perfil offline remoto explícito')
        # Recovery must remain possible after an uncertain apply.
        check('review' in p['actions'], 'El perfil debe permitir comprobación y recuperación')
        result[mid] = p
    return result


def run_ssh(argv, *, input, timeout, **kwargs):
    # Spool bounded reads instead of buffering arbitrary remote output in RAM.
    with tempfile.TemporaryFile() as output:
        reply = subprocess.run(argv, input=input, stdout=output, stderr=subprocess.DEVNULL,
                               timeout=timeout, check=False, env=kwargs.get('env'))
        output.seek(0)
        return SimpleNamespace(returncode=reply.returncode, stdout=output.read(65_537))


class SSHTransport:
    def __init__(self, runner=None, resolver=socket.getaddrinfo):
        self.runner = runner or run_ssh
        self.resolver = resolver

    def call(self, profile, request):
        for name in ('known_hosts', 'identity_file'):
            if profile.get(name):
                f = Path(profile[name])
                check(f.is_file() and not f.is_symlink(), 'Falta el acceso SSH existente configurado; no se crea ni modifica', 'unavailable')
        try:
            addresses = sorted({row[4][0] for row in self.resolver(profile['address'], profile['port'], type=socket.SOCK_STREAM)})
            check(addresses, 'El destino no tiene dirección privada verificable', 'unavailable')
            for address in addresses: validate_address(address)
        except (OSError, ValueError):
            raise RemoteMachineError('unavailable', 'El destino SSH no resuelve sólo a Tailscale; no se conecta') from None
        argv = ['/usr/bin/ssh', '-F', '/dev/null', '-T', '-o', 'BatchMode=yes',
                '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no',
                '-o', 'GlobalKnownHostsFile=/dev/null', '-o', 'UserKnownHostsFile=' + profile['known_hosts'],
                '-o', 'ForwardAgent=no', '-o', 'ClearAllForwardings=yes', '-o', 'PermitLocalCommand=no',
                '-o', 'ProxyCommand=none', '-o', 'ProxyJump=none', '-o', 'ConnectTimeout=10',
                '-o', 'ConnectionAttempts=1', '-o', 'ControlMaster=no', '-o', 'ControlPath=none',
                '-o', 'HostName=' + addresses[0], '-o', 'HostKeyAlias=' + profile['address'],
                '-p', str(profile['port']), '-l', profile['user']]
        if profile.get('identity_file'):
            argv += ['-o', 'IdentitiesOnly=yes', '-i', profile['identity_file']]
        # Fixed command shape, all paths supplied by the trusted server profile.
        checkout = profile['checkout']
        managed = shlex.join([checkout + '/python.sh', '-m', 'orchestrator.remote_admin'])
        legacy = shlex.join([checkout + '/.venv/bin/python', '-m', 'orchestrator.remote_admin'])
        marker = shlex.quote(checkout + '/.aio-install.json')
        command = ('cd -- ' + shlex.quote(checkout) + ' && if [ -e ' + marker + ' ] || [ -L ' + marker
                   + ' ]; then exec ' + managed + '; else exec ' + legacy + '; fi')
        bootstrap = request.get('action') == 'prepare_release' or any(x['action'] == 'prepare_release' for x in recovery_chain(request.get('recovery')))
        payload, timeout = canonical(request), 180
        if bootstrap:
            from .remote_bootstrap import build_bootstrap
            command, payload = build_bootstrap(profile, request)
            timeout = 900
        argv += ['--', profile['address'], command]
        try:
            reply = self.runner(argv, input=payload, capture_output=True, timeout=timeout, check=False,
                env={k: os.environ[k] for k in ('PATH', 'HOME', 'SSH_AUTH_SOCK', 'LANG') if k in os.environ})
            if bootstrap and reply.returncode and len(reply.stdout) <= 65_536:
                error = json.loads(reply.stdout)
                if isinstance(error, dict) and error.get('schema') == SCHEMA and error.get('request_id') == request['request_id'] and error.get('before_handler') is True:
                    codes = {'BOOTSTRAP_PYTHON_REQUIRED': 'bootstrap_python', 'BOOTSTRAP_PROFILE_REQUIRED': 'bootstrap_profile', 'BOOTSTRAP_CHECK_FAILED': 'bootstrap_check'}
                    if error.get('error') in codes:
                        raise RemoteMachineError(codes[error['error']], 'Bootstrap no iniciado; revisa Python 3.12 y el perfil local ya autorizado.')
            check(reply.returncode == 0 and len(reply.stdout) <= 65_536,
                  'SSH no devolvió un recibo válido; consulta el estado antes de repetir', 'uncertain')
            value = json.loads(reply.stdout)
        except RemoteMachineError:
            raise
        except (OSError, ValueError, subprocess.SubprocessError):
            raise RemoteMachineError('uncertain', 'Sin respuesta SSH verificable; no se reenvía la operación') from None
        check(isinstance(value, dict) and value.get('schema') == SCHEMA
              and value.get('request_id') == request['request_id'] and isinstance(value.get('result'), dict),
              'Recibo SSH no correlacionado; no se reenvía', 'uncertain')
        return value['result']


class RemoteAdmin:
    def __init__(self, manager, transport=None):
        self.manager, self.store = manager, manager.store
        self.transport = transport or SSHTransport()

    def target(self, mid, connection=None):
        return self.store.machine(mid, connection)

    def configured(self, mid):
        return getattr(self.manager.cfg, 'remote_admin', {}).get(mid)

    def _profile(self, machine, action):
        require_remote_maintenance(machine)
        p = self.configured(machine['id'])
        check(p is not None and p['address'] == machine['address'] and action in p['actions'],
              'No hay un perfil SSH autorizado para esta máquina y operación', 'unauthorized')
        return p

    @staticmethod
    def destination(profile):
        known_hosts = Path(profile['known_hosts'])
        check(known_hosts.is_file() and not known_hosts.is_symlink(), 'Falta el archivo de hosts conocidos ya autorizado', 'unavailable')
        check(known_hosts.stat().st_size <= 1_000_000, 'Archivo de hosts conocidos fuera de límite', 'unavailable')
        return hashlib.sha256(canonical({'profile': profile,
                'known_hosts_sha256': hashlib.sha256(known_hosts.read_bytes()).hexdigest()})).hexdigest()

    @classmethod
    def fingerprint(cls, machine, profile):
        return hashlib.sha256(canonical({'machine': machine, 'destination': cls.destination(profile)})).hexdigest()

    def records(self, mid):
        with self.store.connect() as c:
            return [json.loads(r[0]) for r in c.execute(
                'SELECT data FROM remote_admin_attempts WHERE machine_id=? ORDER BY rowid DESC LIMIT 20', (mid,))]

    @contextmanager
    def exclusive(self, mid):
        from .backup import BackupError, assert_runtime_allowed
        try:
            assert_runtime_allowed(self.manager.cfg.data_dir, self.store.path.parent)
        except BackupError as exc:
            raise RemoteMachineError('conflict', str(exc)) from None
        self.target(mid)
        fd = os.open(self.store.path.parent / ('.remote-admin-' + mid + '.lock'),
                     os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info=os.fstat(fd)
            check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid(), 'Lock no verificable')
            try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RemoteMachineError('conflict', 'Hay una operación SSH viva; espera su resultado antes de conciliar') from None
            yield
        finally: os.close(fd)

    def _save(self, c, record):
        c.execute('UPDATE remote_admin_attempts SET data=? WHERE id=?', (canonical(record).decode(), record['id']))

    def _record(self, c, mid, rid):
        row = c.execute('SELECT data FROM remote_admin_attempts WHERE machine_id=? AND id=?', (mid, rid)).fetchone()
        check(row, 'Plan de mantenimiento no encontrado', 'not_found')
        return json.loads(row[0])

    def _busy(self, c, mid, action, own=None):
        rows = [json.loads(r[0]) for r in c.execute('SELECT data FROM remote_admin_attempts WHERE machine_id=?', (mid,))]
        check(action in ('review', 'diagnose', 'herdr_status', 'bindings_inventory') or not any(r['id'] != own and r['phase'] in ('applying', 'uncertain') for r in rows),
              'Hay un efecto incierto. Usa Comprobar / recuperar antes de otra operación', 'conflict')

    def _drained(self, c, mid, action, recovery=None):
        operations = [action, *(x['action'] for x in recovery_chain(recovery))]
        if not any(x in ('herdr_stop', 'herdr_restart') for x in operations): return
        # Dispatch persists its claim before network I/O in this same database.
        # Pause forbids new claims. Do not confuse old completed jobs with a
        # still-live or ACK-lost delivery that may enter agent_prompt afterward.
        rows = c.execute('SELECT data FROM remote_jobs WHERE machine_id=?', (mid,)).fetchall()
        check(not any(json.loads(row[0]).get('status') in ('dispatching', 'unknown') for row in rows),
              'Hay una entrega en vuelo o incierta. Concilia ese envío antes de parar Herdr.', 'conflict')

    def _request(self, record, profile, apply):
        return {'schema': SCHEMA, 'request_id': record['id'], 'machine_id': record['machine_id'],
                'authority_id': self.manager.authority_id, 'config': profile['config'], 'scope': profile['scope'],
                'action': record['action'], 'release': profile.get('update_release') if record['action'] == 'update' else profile['checkout'],
                'apply': apply, 'expected_sha': record.get('plan', {}).get('release', {}).get('sha'),
                'expected_plan': record.get('plan', {}).get('plan_token'), 'recovery': record.get('recovery'),
                **({'component_config': profile['component_config']} if profile.get('component_config') else {}),
                **({'release_config': profile['release_config']} if profile.get('release_config') else {}),
                **({'release_sha': record['release_sha']} if record.get('release_sha') else {}),
                **({'maintenance_config': profile['maintenance_config']} if profile.get('maintenance_config') else {}),
                **({'backup_id': record['backup_id']} if record.get('backup_id') else {}),
                **({'binding_selection': record['binding_selection']} if record.get('binding_selection') else {})}

    def _validated(self, result, machine, profile, action, *, applying=False, previous=None):
        check(isinstance(result, dict), 'Plan remoto inválido', 'uncertain')
        release = result.get('release', {})
        check(result.get('machine_id') == machine['id'] and result.get('authority_id') == self.manager.authority_id
              and result.get('action') == action and result.get('scope') == profile['scope'], 'Identidad del plan no coincide', 'uncertain')
        check(isinstance(release, dict) and isinstance(release.get('sha'), str) and re.fullmatch(r'[0-9a-f]{40}', release['sha'])
              and isinstance(release.get('path'), str), 'Versión del plan no verificable', 'uncertain')
        if action in ('install', 'update'):
            check(release['path'] == (profile.get('update_release') if action == 'update' else profile['checkout']),
                  'El plan usa otro checkout', 'uncertain')
        check(isinstance(result.get('plan_token'), str) and re.fullmatch(r'[0-9a-f]{64}', result['plan_token']), 'Falta token de plan', 'uncertain')
        preparation = result.get('component') == 'release_preparation'
        offline = result.get('component') == 'offline_maintenance'
        inert_offline = offline and (action in ('offline_verify', 'offline_restore_test') or action == 'review' and result.get('component_status', {}).get('action') in ('backup_verify', 'restore_test'))
        check(not offline or profile.get('maintenance_config'), 'Mantenimiento offline no autorizado', 'unauthorized')
        check(not preparation or 'prepare_release' in profile['actions'] and profile.get('release_config'), 'Preparación no autorizada', 'unauthorized')
        check(all(result.get(k) is False for k in ('network_changes', 'credential_creation'))
              and (result.get('dependency_installs') is False or preparation and action == 'prepare_release' and result.get('dependency_installs') is True),
              'El plan solicita ampliar el alcance', 'uncertain')
        pending_action = result.get('pending_action')
        check(pending_action is None or pending_action in profile['actions'],
              'El perfil no autoriza recuperar esa operación pendiente', 'unauthorized')
        check(preparation or inert_offline or action in ('diagnose', 'herdr_status', 'bindings_inventory') or action == 'review' and pending_action is None or machine['status'] != 'ready',
              'Pausa primero los nuevos trabajos de la máquina antes del mantenimiento', 'conflict')
        bindings = result.get('bindings')
        check(isinstance(bindings, list), 'Faltan vínculos del plan', 'uncertain')
        for b in bindings:
            check(isinstance(b, dict) and b.get('project_id') in machine['projects']
                  and isinstance(b.get('agent_id'), str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}', b['agent_id'])
                  and type(b.get('dispatch_enabled')) is bool
                  and (not b['dispatch_enabled'] or b.get('agent_id') in machine['agents'].get(b['project_id'], []))
                  and isinstance(b.get('thread_id'), str) and len(b['thread_id']) <= 200,
                  'El puente contiene un destino no autorizado en esta máquina', 'unauthorized')
        check(result.get('dry_run') is (not applying), 'Estado de aplicación no verificable', 'uncertain')
        if applying:
            check((result.get('verified') is True or offline and result.get('verified') is False) and result['release'] == previous['release']
                  and result['plan_token'] == previous['plan_token'], 'La aplicación no corresponde al plan confirmado', 'uncertain')
        # Keep only the display/confirmation contract. No arbitrary stdout or secret fields.
        keep = ('action', 'machine_id', 'authority_id', 'scope', 'unit', 'release', 'plan_token', 'bindings',
                'dry_run', 'applied', 'verified', 'observed', 'pending_action', 'preserves', 'changes', 'recovery_of',
                'component', 'affected_projects', 'diagnostics', 'service_state', 'component_status', 'progress', 'binding_inventory')
        clean = {k: result[k] for k in keep if k in result}
        clean['release'] = {k: release[k] for k in ('path', 'sha', 'python') if k in release}
        clean['bindings'] = [{k: b[k] for k in ('project_id', 'agent_id', 'thread_id', 'backend', 'operations', 'dispatch_enabled') if k in b} for b in bindings]
        if 'binding_inventory' in result:
            d = result['binding_inventory']; check(isinstance(d, dict), 'Inventario de vínculos no verificable', 'uncertain')
            values = d.get('candidates'); diagnostics = d.get('diagnostics')
            check(isinstance(values, list) and len(values) <= 1000 and isinstance(diagnostics, list)
                  and all(x in ('herdr_unavailable', 'native_identity_missing', 'agent_kind_mismatch') for x in diagnostics), 'Inventario incompatible', 'uncertain')
            candidates = []
            for v in values:
                check(isinstance(v, dict) and isinstance(v.get('candidate_id'), str) and re.fullmatch(r'[0-9a-f]{64}', v['candidate_id'])
                      and all(isinstance(v.get(k), str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}', v[k]) for k in ('project_id', 'agent_id', 'thread_id'))
                      and v.get('identity_source') in ('herdr_agent_session', 'configured_binding', 'control_source')
                      and v.get('backend') in BACKENDS and v.get('phase') in ('idle', 'done', 'working', 'blocked', 'unknown', 'control_channel')
                      and type(v.get('existing')) is bool and (v.get('backend') in STRUCTURED | {'control'} and v.get('herdr_name') in (None, '') or isinstance(v.get('herdr_name'), str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}', v['herdr_name'])),
                      'Identidad de candidato no verificable', 'uncertain')
                candidates.append({k: v.get(k) for k in ('candidate_id', 'project_id', 'agent_id', 'thread_id', 'backend', 'herdr_name', 'phase', 'existing', 'identity_source')})
            clean['binding_inventory'] = {'observed_at': self._observed_at(d.get('observed_at')), 'candidates': candidates,
                                           'diagnostics': list(dict.fromkeys(diagnostics))}
        if 'affected_projects' in result:
            check(isinstance(result['affected_projects'], list) and all(isinstance(p, str) and p in machine['projects'] for p in result['affected_projects']),
                  'El servicio afecta proyectos fuera del alcance central', 'unauthorized')
            clean['affected_projects'] = sorted(set(result['affected_projects']))
        if preparation:
            from .remote_preparation import CODES
            diagnostics = result.get('diagnostics'); progress = result.get('progress')
            check(isinstance(diagnostics, list) and len(diagnostics) <= len(CODES), 'Requisitos de preparación incompatibles', 'uncertain')
            check(all(isinstance(x, dict) and x.get('code') in CODES for x in diagnostics), 'Código de preparación no reconocido', 'uncertain')
            clean['diagnostics'] = [{'code': x['code'], 'message': CODES[x['code']]} for x in diagnostics]
            phases = ('claimed', 'checkout_created', 'sha_verified', 'dependencies_started', 'prepared', 'reconciled', 'resuming')
            check(isinstance(progress, list) and len(progress) <= 1000 and all(isinstance(x, dict) and x.get('phase') in phases for x in progress), 'Progreso no verificable', 'uncertain')
            clean['progress'] = [{'phase': x['phase'], 'at': self._observed_at(x.get('at'))} for x in progress]
            status = result.get('observed', {}).get('preparation_status')
            check(status in ('prepared', 'requirements_pending', 'requirements_checked'), 'Estado de preparación no verificable', 'uncertain')
            clean['observed'] = {'preparation_status': status}
        elif 'diagnostics' in result:
            d = result['diagnostics']; check(isinstance(d, dict), 'Diagnóstico no verificable', 'uncertain')
            checks = d.get('checks'); check(isinstance(checks, list) and len(checks) <= 12, 'Diagnóstico incompatible', 'uncertain')
            clean['diagnostics'] = {'observed_at': self._observed_at(d.get('observed_at')), 'checks': []}
            for value in checks:
                check(isinstance(value, dict) and value.get('layer') in ('service', 'release', 'private_https', 'shared_key', 'bridge_hmac')
                      and value.get('status') in ('ok', 'stopped', 'unknown') and value.get('next') in
                      ('none', 'start_managed_bridge', 'observe_service_transition', 'prepare_fixed_release', 'review_existing_serve', 'review_existing_key', 'review_bridge_health'),
                      'Diagnóstico no reconocido', 'uncertain')
                clean['diagnostics']['checks'].append({k: value[k] for k in ('layer', 'status', 'next')})
        if offline:
            d = result.get('component_status'); check(isinstance(d, dict), 'Estado offline incompatible', 'uncertain')
            phases = ('planned', 'prepared', 'effect_requested', 'stop_requested', 'stop_verified', 'backup_verified', 'restart_requested', 'recovery_start_requested', 'completed', 'uncertain')
            phase = d.get('phase', 'planned'); outcome = d.get('outcome')
            check(phase in phases and outcome in (None, 'verified', 'unconfirmed', 'no_verified_backup')
                  and d.get('action') in ('backup', 'backup_verify', 'restore_test'), 'Resultado offline no reconocido', 'uncertain')
            state = d.get('service_state') or (d.get('service') or {}).get('ActiveState')
            check(state in (None, 'active', 'inactive'), 'Servicio offline no verificable', 'uncertain')
            count = d.get('file_count'); check(count is None or type(count) is int and 0 <= count <= 1_000_000, 'Recuento de copia no verificable', 'uncertain')
            bid = d.get('backup_id'); manifest = d.get('backup_manifest_id')
            check(bid is None or isinstance(bid, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{15,99}', bid), 'ID de copia inválido', 'uncertain')
            check(manifest is None or isinstance(manifest, str) and re.fullmatch(r'[0-9a-f-]{36}', manifest), 'Identidad de copia inválida', 'uncertain')
            clean['component_status'] = {'action': d['action'], 'phase': phase, 'outcome': outcome, 'service_state': state,
                'file_count': count, 'backup_id': bid, 'backup_manifest_id': manifest,
                'recovery_required': d.get('recovery_required') is True, 'runtime_blocked': d.get('runtime_blocked') is True}
        elif 'component_status' in result:
            from .herdr_maintenance import VERSION
            d = result['component_status']; check(isinstance(d, dict), 'Estado Herdr incompatible', 'uncertain')
            versions = {}
            for key in ('cli_version', 'server_version'):
                value = d.get(key)
                check(value is None or isinstance(value, str) and VERSION.fullmatch(value), 'Versión Herdr incompatible', 'uncertain')
                versions[key] = value
            check(d.get('method') in ('direct', 'homebrew', 'mise', 'nix', 'system') and d.get('service_state') in
                  ('active', 'inactive', 'failed', 'activating', 'deactivating', 'reloading', 'unknown'), 'Estado Herdr no reconocido', 'uncertain')
            agents = d.get('agents'); check(isinstance(agents, list) and len(agents) <= 1000, 'Inventario Herdr no verificable', 'uncertain')
            selected = []
            for agent in agents:
                check(isinstance(agent, dict) and agent.get('project_id') in (*machine['projects'], 'unbound')
                      and (agent.get('agent_id') == 'unbound' or agent.get('agent_id') in machine['agents'].get(agent['project_id'], []))
                      and agent.get('identity') in ('verified', 'unknown') and agent.get('status') in ('idle', 'done', 'working', 'blocked', 'unknown'),
                      'Inventario Herdr fuera del alcance', 'uncertain')
                selected.append({k: agent[k] for k in ('project_id', 'agent_id', 'identity', 'status')})
            clean['component_status'] = {**versions, 'method': d['method'], 'service_state': d['service_state'],
                                         'observed_at': self._observed_at(d.get('observed_at')), 'agents': selected}
            if 'service_binding' in d:
                check(d['service_binding'] in ('verified', 'unverified', 'unknown'), 'Vínculo de unidad Herdr no reconocido', 'uncertain')
                clean['component_status']['service_binding'] = d['service_binding']
        return clean

    @staticmethod
    def _observed_at(value):
        check(type(value) in (int, float) and math.isfinite(value) and value > 0, 'Fecha de observación no verificable', 'uncertain')
        return value

    def prepare(self, mid, action, revision, key, by, *, release_sha=None, backup_id=None, binding_selection=None):
        with self.exclusive(mid):
            return self._prepare_locked(mid, action, revision, key, by, release_sha=release_sha, backup_id=backup_id, binding_selection=binding_selection)

    def _prepare_locked(self, mid, action, revision, key, by, *, release_sha=None, backup_id=None, binding_selection=None):
        check(isinstance(key, str) and KEY.fullmatch(key), 'Solicitud inválida')
        check(action != 'prepare_release' or isinstance(release_sha, str) and re.fullmatch(r'[0-9a-f]{40}', release_sha), 'Selecciona SHA completo de la release')
        check(action == 'prepare_release' or release_sha is None, 'El SHA seleccionable corresponde sólo a preparación')
        if action == 'add_bindings':
            check(isinstance(binding_selection, list) and 0 < len(binding_selection) <= 100 and all(isinstance(x, dict)
                and set(x) == {'candidate_id', 'dispatch_enabled', 'handoff_confirmed'} and isinstance(x['candidate_id'], str)
                and re.fullmatch(r'[0-9a-f]{64}', x['candidate_id']) and type(x['dispatch_enabled']) is bool and type(x['handoff_confirmed']) is bool
                and (not x['dispatch_enabled'] or x['handoff_confirmed']) for x in binding_selection), 'Selección de vínculos inválida')
            check(len({x['candidate_id'] for x in binding_selection}) == len(binding_selection), 'Candidato duplicado')
        else: check(binding_selection is None, 'La selección sólo corresponde a añadir vínculos')
        check(action not in ('offline_verify', 'offline_restore_test') or isinstance(backup_id, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{15,99}', backup_id), 'Selecciona el ID de copia anterior')
        check(action in ('offline_verify', 'offline_restore_test') or backup_id is None, 'El ID de copia sólo corresponde a verificar o ensayar')
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            machine = self.target(mid, c); profile = self._profile(machine, action)
            check(action in ('review', 'diagnose', 'herdr_status', 'prepare_release', 'offline_verify', 'offline_restore_test', 'bindings_inventory') or machine['status'] != 'ready',
                  'Pausa primero los nuevos trabajos de la máquina antes del mantenimiento', 'conflict')
            self.manager._check_revision(machine, revision)
            digest = self.fingerprint(machine, profile)
            old = c.execute('SELECT data FROM remote_admin_attempts WHERE id=?', (key,)).fetchone()
            if old:
                record = json.loads(old[0])
                check(record['machine_id'] == mid and record['action'] == action and record['fingerprint'] == digest
                      and record['by'] == by and (action != 'prepare_release' or record.get('release_sha') == release_sha) and (action not in ('offline_verify', 'offline_restore_test') or record.get('backup_id') == backup_id) and (action != 'add_bindings' or record.get('binding_selection') == binding_selection), 'La solicitud ya pertenece a otro plan', 'conflict')
                return record
            self._busy(c, mid, action)
            pending = [json.loads(r[0]) for r in c.execute('SELECT data FROM remote_admin_attempts WHERE machine_id=?', (mid,))]
            pending = [r for r in pending if r['phase'] in ('applying', 'uncertain')]
            record = {'id': key, 'machine_id': mid, 'action': action, 'fingerprint': digest,
                      'destination': self.destination(profile),
                      'by': by, 'created_at': time.time(), 'phase': 'preparing'}
            if release_sha is not None: record['release_sha'] = release_sha
            if backup_id is not None: record['backup_id'] = backup_id
            if binding_selection is not None: record['binding_selection'] = json.loads(canonical(binding_selection))
            if pending and action not in ('diagnose', 'herdr_status', 'bindings_inventory'):
                ancestors = {v['id'] for r in pending for v in recovery_chain(r.get('recovery'))}
                leaves = [r for r in pending if r['id'] not in ancestors]
                check(len(leaves) == 1, 'Hay intentos independientes; no se concilian como un único efecto', 'conflict')
                original = leaves[0]
                check(action == 'review' and original.get('destination') == record['destination'] and original['by'] == by,
                      'El intento incierto pertenece a otro perfil/destino. Restaura su perfil antes de conciliar', 'conflict')
                if original.get('release_sha'): record['release_sha'] = original['release_sha']
                if original.get('backup_id'): record['backup_id'] = original['backup_id']
                if original.get('binding_selection'): record['binding_selection'] = original['binding_selection']
                record['recovery'] = {'id': original['id'], 'action': original['action'],
                    'expected_sha': original['plan']['release']['sha'], 'expected_plan': original['plan']['plan_token'],
                    'ancestors': recovery_chain(original.get('recovery'))}
            self._drained(c, mid, action, record.get('recovery'))
            c.execute('INSERT INTO remote_admin_attempts(id,machine_id,data) VALUES(?,?,?)', (key, mid, canonical(record).decode()))
        try:
            result = self.transport.call(profile, self._request(record, profile, False))
            record['plan'] = self._validated(result, machine, profile, action)
            check(record['plan'].get('recovery_of') == (record.get('recovery') or {}).get('id'),
                  'El plan no vincula la recuperación al intento exacto', 'uncertain')
            record['phase'] = 'prepared'
        except RemoteMachineError as exc:
            messages = {'bootstrap_python': 'Falta Python 3.12 existente en el perfil SSH; no se instala Python del sistema.',
                        'bootstrap_profile': 'Falta el perfil de preparación en el destino autorizado; no se creó entorno ni servicio.',
                        'bootstrap_check': 'No se pudo validar el bootstrap antes de iniciar mantenimiento; no hubo efecto remoto.',
                        'unauthorized': 'El perfil o los vínculos del puente no autorizan este alcance. Revisa proyecto, agente y operación.',
                        'unavailable': 'No está disponible el acceso SSH existente o su dirección privada. Revisa el perfil y hosts conocidos.',
                        'conflict': 'Pausa los nuevos trabajos y espera a que termine el mantenimiento activo antes de consultar de nuevo.'}
            record.update(phase='failed', error_code=exc.code,
                          message=messages.get(exc.code, 'Plan remoto no verificable. Revisa configuración e identidad en la VM; no se solicitó aplicar.'))
        with self.store.connect() as c: self._save(c, record)
        return record

    def apply(self, mid, rid, sha, token, by):
        with self.exclusive(mid):
            return self._apply_locked(mid, rid, sha, token, by)

    def _apply_locked(self, mid, rid, sha, token, by):
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            record = self._record(c, mid, rid)
            check(record['by'] == by, 'El plan pertenece a otra identidad', 'unauthorized')
            if record['phase'] == 'applied': return record
            check(record['phase'] == 'prepared', 'No se repite una operación incierta; comprueba y recupera', 'conflict')
            machine = self.target(mid, c); profile = self._profile(machine, record['action'])
            check(record['fingerprint'] == self.fingerprint(machine, profile), 'La máquina o perfil cambiaron; prepara otro plan', 'stale')
            check(record['plan']['release']['sha'] == sha and record['plan']['plan_token'] == token,
                  'Confirma exactamente el commit y plan mostrados')
            self._busy(c, mid, record['action'], own=rid)
            check(record['plan'].get('component') == 'release_preparation' or record['action'] in ('offline_verify', 'offline_restore_test') or record['action'] in ('diagnose', 'herdr_status', 'bindings_inventory') or record['action'] == 'review' and record['plan'].get('pending_action') is None or machine['status'] != 'ready',
                  'Pausa primero la máquina antes de aplicar mantenimiento', 'conflict')
            self._drained(c, mid, record['action'], record.get('recovery'))
            record['phase'] = 'applying'; self._save(c, record)
        try:
            result = self.transport.call(profile, self._request(record, profile, True))
            record['result'] = self._validated(result, machine, profile, record['action'], applying=True, previous=record['plan'])
            check(record['result'].get('recovery_of') == (record.get('recovery') or {}).get('id'),
                  'El resultado no concilia el intento exacto', 'uncertain')
            record['phase'] = 'applied' if record['result'].get('verified') is True else 'uncertain'
            if record['phase'] == 'uncertain': record['message'] = 'El mantenimiento offline conserva un efecto pendiente. Revisa el resultado y concilia sin repetir la copia.'
        except RemoteMachineError as exc:
            if exc.code in ('bootstrap_python', 'bootstrap_profile', 'bootstrap_check'):
                record.update(phase='prepared', error_code=exc.code, message='Bootstrap no llegó al administrador: revisa Python 3.12 y perfil local existentes. No hubo efecto remoto; confirma de nuevo tras corregir ese requisito.')
            elif exc.code == 'unavailable':
                # Transport's local preflight failed before spawning SSH: no remote effect.
                record.update(phase='prepared', message='No se abrió SSH: falta acceso existente o resolución privada. Corrige ese requisito y vuelve a confirmar el mismo plan.')
            else:
                record.update(phase='uncertain', message='El efecto no está verificado. No se reenviará. Usa Comprobar / recuperar para conciliar el ledger remoto.')
        except (OSError, ValueError):
            record.update(phase='uncertain', message='El efecto no está verificado. No se reenviará. Usa Comprobar / recuperar para conciliar el ledger remoto.')
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE'); self._save(c, record)
            if record['phase'] == 'applied' and record.get('recovery'):
                for recovered in recovery_chain(record['recovery']):
                    previous = self._record(c, mid, recovered['id'])
                    check(previous['destination'] == record['destination'], 'Destino de recuperación incoherente', 'conflict')
                    previous.update(phase='reconciled', reconciliation=rid); self._save(c, previous)
        return record
