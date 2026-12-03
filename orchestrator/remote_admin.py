"""One-shot JSON adapter for the existing VM-local Lifecycle, over trusted SSH.

No listener, shell, enrollment grants or secrets are created here. The caller
must already have SSH access and a prepared, explicit bridge configuration.
"""
from __future__ import annotations

import json
import hashlib
import os
import fcntl
import stat
from contextlib import contextmanager
from pathlib import Path
import re
import sys

from .remote_bridge import decode, require, RemoteBridgeError, canonical
from .remote_lifecycle import Lifecycle, ACTIONS as BRIDGE_ACTIONS, atomic
from .herdr_maintenance import ACTIONS as HERDR_ACTIONS

ACTIONS = (*BRIDGE_ACTIONS, *HERDR_ACTIONS, 'prepare_release', 'offline_backup', 'offline_verify', 'offline_restore_test', 'bindings_inventory', 'add_bindings')
from .backup import assert_runtime_allowed

SCHEMA = 'aiorchestrator-remote-admin/1'


@contextmanager
def exclusive(state):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not state.is_symlink() and state.stat().st_uid == os.getuid() and not state.stat().st_mode & 0o077,
            'Estado de administración no privado')
    fd = os.open(state / '.admin.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid())
        try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: raise RemoteBridgeError('Hay una operación SSH en curso', 'BLOCKED') from None
        yield
    finally: os.close(fd)


def journal(path):
    if not path.exists(): return {}
    require(not path.is_symlink() and path.stat().st_size <= 1_000_000)
    return decode(path.read_bytes())


def operation(request):
    return {k: request.get(k) for k in ('machine_id', 'authority_id', 'config', 'scope', 'action',
                                      'release', 'expected_sha', 'expected_plan', 'recovery', 'component_config', 'release_config', 'release_sha', 'maintenance_config', 'backup_id', 'binding_selection')}


def recovery_chain(recovery):
    if not recovery: return []
    values = [{k:v for k,v in recovery.items() if k != 'ancestors'}, *recovery.get('ancestors', [])]
    require(len(values) <= 100 and len({v.get('id') for v in values}) == len(values))
    for value in values:
        require(set(value) == {'id', 'action', 'expected_sha', 'expected_plan'} and
                isinstance(value['id'], str) and re.fullmatch(r'[a-zA-Z0-9_-]{16,128}', value['id']) and value['action'] in ACTIONS)
    return values


def bound_plan(lifecycle, request, history):
    cancel_unreceived = request['action'] == 'review' and request.get('recovery') and lifecycle.ledger is None
    initial = 'herdr_status' if getattr(lifecycle, 'component', None) == 'herdr' else getattr(lifecycle, 'initial_action', 'install')
    plan = lifecycle.plan(initial if cancel_unreceived else request['action'], release=request.get('release'), expected_sha=request.get('expected_sha'))
    if cancel_unreceived:
        plan = {**plan, 'action': 'review', 'recovery_no_effect': True,
                'changes': ['Conciliar sólo el intento SSH que no dejó una operación administrativa local; bloquear su llegada tardía']}
    token = plan['plan_token']
    combined = hashlib.sha256(canonical({'local_plan': token, 'history': history,
                    'request_id': request['request_id'], 'recovery': request.get('recovery')})).hexdigest()
    return {**plan, 'plan_token': combined, 'recovery_of': (request.get('recovery') or {}).get('id')}, token


def handle(request, lifecycle_factory=Lifecycle):
    require(set(request) <= {'schema', 'request_id', 'machine_id', 'authority_id',
            'config', 'scope', 'action', 'release', 'apply', 'expected_sha', 'expected_plan', 'recovery', 'component_config', 'release_config', 'release_sha', 'maintenance_config', 'backup_id', 'binding_selection'})
    require(request.get('schema') == SCHEMA)
    require(isinstance(request.get('request_id'), str) and
            re.fullmatch(r'[a-zA-Z0-9_-]{16,128}', request['request_id']))
    require(request.get('action') in ACTIONS and type(request.get('apply')) is bool)
    assert_runtime_allowed(Path(request['config']).parent)
    component = request['action'].startswith('herdr_') or request['action'] == 'review' and any(
        item['action'].startswith('herdr_') for item in recovery_chain(request.get('recovery')))
    preparation = request['action'] == 'prepare_release' or request['action'] == 'review' and any(
        item['action'] == 'prepare_release' for item in recovery_chain(request.get('recovery')))
    offline = request['action'].startswith('offline_') or request['action'] == 'review' and any(
        item['action'].startswith('offline_') for item in recovery_chain(request.get('recovery')))
    bindings = request['action'] in ('bindings_inventory', 'add_bindings') or request['action'] == 'review' and any(
        item['action'] == 'add_bindings' for item in recovery_chain(request.get('recovery')))
    if bindings:
        from .remote_bindings import BindingsMaintenance
        lifecycle = BindingsMaintenance(request['config'], scope=request.get('scope', 'user'), binding_selection=request.get('binding_selection'))
    elif offline:
        from .offline_maintenance import OfflineLifecycle
        require(isinstance(request.get('maintenance_config'), str), 'Falta perfil de mantenimiento offline')
        lifecycle = OfflineLifecycle(request['config'], profile_path=request['maintenance_config'], scope=request.get('scope', 'user'),
                      request_id=request['request_id'], selected_backup_id=request.get('backup_id'), recovery=request.get('recovery'))
    elif preparation:
        from .remote_preparation import ReleasePreparation
        require(isinstance(request.get('release_config'), str), 'Falta perfil de preparación de release')
        lifecycle = ReleasePreparation(request['release_config'], selected_sha=request.get('release_sha'), scope=request.get('scope', 'user'))
    elif component:
        from .herdr_maintenance import HerdrMaintenance
        require(isinstance(request.get('component_config'), str), 'Falta perfil de componente Herdr')
        lifecycle = HerdrMaintenance(request['config'], profile_path=request['component_config'], scope=request.get('scope', 'user'))
    else:
        lifecycle = lifecycle_factory(request['config'], scope=request.get('scope', 'user'))
    assert_runtime_allowed(lifecycle.local.data_dir, lifecycle.state, lifecycle.path.parent)
    require(lifecycle.cfg.machine_id == request['machine_id'] and
            lifecycle.cfg.authority_id == request['authority_id'], 'La configuración pertenece a otra identidad')
    recovery = request.get('recovery')
    if recovery:
        require(request['action'] == 'review' and isinstance(recovery, dict))
        require(all(v['id'] != request['request_id'] for v in recovery_chain(recovery)))
    jp = lifecycle.state / 'admin-requests.json'
    if not request['apply']:
        history = journal(jp)
        result, _ = bound_plan(lifecycle, request, history)
        require(history == journal(jp), 'El estado cambió; vuelve a consultar el plan')
    else:
        with exclusive(lifecycle.state):
            history = journal(jp); rid = request['request_id']; prior = history.get(rid)
            if prior:
                require(prior.get('operation') == operation(request), 'La solicitud no coincide con su intento original')
                require(prior['phase'] == 'completed', 'Este intento ya se recibió; sólo puede conciliarse, no repetirse')
                return {'schema': SCHEMA, 'request_id': rid, 'result': prior['result']}
            plan, local_token = bound_plan(lifecycle, request, history)
            require(plan['plan_token'] == request.get('expected_plan') and plan['release']['sha'] == request.get('expected_sha'),
                    'La versión, operación o journal cambiaron; consulta el nuevo plan')
            for item in recovery_chain(recovery):
                old = history.get(item['id'])
                if old:
                    require(all(old['operation'].get(k) == item[k] for k in ('action', 'expected_sha', 'expected_plan')),
                            'La recuperación no corresponde al intento retenido')
                    require(old['operation']['machine_id'] == request['machine_id'] and old['operation']['authority_id'] == request['authority_id']
                            and old['operation']['config'] == request['config'] and old['operation']['scope'] == request.get('scope')
                            and all(old['operation'].get(k) == request.get(k) for k in ('component_config', 'release_config', 'release_sha', 'maintenance_config', 'backup_id', 'binding_selection')),
                            'La recuperación pertenece a otro destino')
                else:
                    # A delayed original SSH must never execute after reconciliation.
                    history[item['id']] = {'phase': 'cancelled_before_effect', 'operation': {
                        **operation(request), **{k: item[k] for k in ('action', 'expected_sha', 'expected_plan')}}}
            history[rid] = {'phase': 'prepared', 'operation': operation(request)}
            atomic(jp, canonical(history))  # intent and cancellation fence before effects
            if plan.get('recovery_no_effect'):
                raw = {**plan, 'dry_run': False, 'applied': False, 'verified': True}
            else:
                raw = lifecycle.execute(request['action'], release=request.get('release'),
                        expected_sha=request.get('expected_sha'), expected_plan=local_token, apply=True)
            result = {**raw, 'plan_token': plan['plan_token'], 'recovery_of': recovery['id'] if recovery else None}
            history[rid].update(phase='completed', result=result)
            for item in recovery_chain(recovery): history[item['id']].update(phase='reconciled', reconciliation=rid)
            atomic(jp, canonical(history))
    return {'schema': SCHEMA, 'request_id': request['request_id'], 'result': decode(canonical(result))}


def main():
    try:
        request = decode(sys.stdin.buffer.read(65_537))
        require(len(json.dumps(request)) <= 65_536)
        if request.get("maintenance_config"):
            from .offline_detached import launch
            response = launch(request)
        else:
            response = handle(request)
    except (RemoteBridgeError, ValueError, OSError, KeyError, TypeError):
        # Never return raw stderr, file contents, secret paths or tracebacks.
        print(json.dumps({'schema': SCHEMA, 'error': 'LOCAL_CHECK_FAILED',
                          'message': 'No se completó la comprobación local. Revisa configuración, identidad, acceso existente y ledger en la VM; no repitas un efecto incierto.'}))
        return 1
    print(json.dumps(response, ensure_ascii=False)); return 0


if __name__ == '__main__':
    raise SystemExit(main())
