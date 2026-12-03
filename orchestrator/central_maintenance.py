"""Central maintenance target, separate from dispatch machines, over existing SSH."""
from __future__ import annotations

import hashlib
import json
import uuid
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from .remote_admin_ssh import RemoteAdmin, profiles, check
from .remote_machines import canonical, RemoteMachineError

TARGET = 'central-maintenance'
LABELS = {'offline_backup':'Crear copia central offline', 'offline_verify':'Verificar copia retenida',
          'offline_restore_test':'Ensayar restauración inerte', 'review':'Comprobar / recuperar'}


def profile(value):
    if value is None: return None
    check(isinstance(value, dict), 'central_maintenance debe ser un perfil SSH explícito')
    if value.get('transport') == 'local_supervisor':
        from .remote_admin_ssh import path
        check(not set(value)-{'transport','checkout','config','scope','actions','maintenance_config'}, 'Perfil local central desconocido')
        p=dict(value)
        for name in ('checkout','config','maintenance_config'):p[name]=path(p.get(name))
        p['scope']=p.get('scope','system')
        p['actions']=p.get('actions',['review'])
        check(p['scope'] in ('user','system') and isinstance(p['actions'],list) and 'review' in p['actions']
              and len(set(p['actions']))==len(p['actions']) and set(p['actions']) <= set(LABELS), 'Ámbito/acciones centrales no válidos')
        p['address']='local-supervisor'  # administrative target only; never remote registry/DNS
        return p
    check(not set(value) - {'address','user','port','checkout','config','known_hosts','identity_file','scope','actions','maintenance_config'},
          'Campo central de mantenimiento no admitido')
    p = profiles([{'machine_id':TARGET, **value}])[TARGET]
    check(set(p['actions']) <= set(LABELS) and p.get('maintenance_config'), 'Sólo copia, verificación, ensayo inerte y recuperación central')
    return p


class CentralAdmin(RemoteAdmin):
    def __init__(self, manager, db, transport=None):
        if transport is None:
            from .central_supervisor import LocalSupervisor
            from .remote_admin_ssh import SSHTransport
            class Transport:
                def call(self, p, r):
                    return (LocalSupervisor() if p.get('transport')=='local_supervisor' else SSHTransport()).call(p,r)
            transport=Transport()
        super().__init__(manager, transport)
        self.db = db

    def configured(self, mid):
        return getattr(self.manager.cfg, 'central_maintenance', None) if mid == TARGET else None

    def _profile(self, target, action):
        p=super()._profile(target,action)
        if p.get('transport')=='local_supervisor':
            from .offline_maintenance import OfflineMaintenance, load_profile
            try:worker=OfflineMaintenance(load_profile(p['maintenance_config']))
            except (ValueError,OSError):
                raise RemoteMachineError('unavailable','Falta el perfil central local privado') from None
            check(worker.data==self.manager.cfg.data_dir.resolve(),
                  'El supervisor local apunta a datos de otra instancia', 'unauthorized')
        return p

    @staticmethod
    def destination(profile):
        if profile.get('transport')!='local_supervisor':return RemoteAdmin.destination(profile)
        from .offline_maintenance import load_profile
        from pathlib import Path
        try:
            local=load_profile(profile['maintenance_config'])
            body=Path(profile['config']).read_bytes()
        except (OSError,ValueError):
            raise RemoteMachineError('unavailable','Falta el perfil central local privado y su configuración') from None
        return hashlib.sha256(canonical({'profile':profile,'maintenance':local,
                                         'config_sha256':hashlib.sha256(body).hexdigest()})).hexdigest()

    def target(self, mid, connection=None):
        check(mid == TARGET, 'Destino central desconocido', 'not_found')
        p = self.configured(mid)
        check(p, 'Falta el perfil SSH central existente; no se crea ningún acceso', 'unavailable')
        state = {'id':TARGET, 'address':p['address'], 'status':'paused' if self.db.paused() else 'ready',
                 'projects':sorted(self.manager.cfg.projects), 'agents':{}}
        state['revision'] = int(hashlib.sha256(canonical(state)).hexdigest()[:12], 16)
        return state

    def _validated(self, result, *args, **kwargs):
        check(result.get('component') == 'offline_maintenance' and result.get('bindings') == [],
              'El destino central no es un puente ni autoriza agentes', 'uncertain')
        return super()._validated(result, *args, **kwargs)


def resume_queue(manager, db, by):
    admin=CentralAdmin(manager,db)
    # Same lock as prepare/apply, so a resume cannot pass between the persisted
    # applying intent and its SSH call. Existing unconfigured installs unchanged.
    if not admin.configured(TARGET):
        with admin.store.connect() as c:
            pending=c.execute("SELECT data FROM remote_admin_attempts WHERE machine_id=?",(TARGET,)).fetchall()
        check(not any(json.loads(r[0])['phase'] in ('applying','uncertain') for r in pending),
              'Restaura el perfil central y concilia su mantenimiento antes de reanudar', 'conflict')
        db.set_paused(False,by)
        return
    with admin.exclusive(TARGET):
        with admin.store.connect() as c: admin._busy(c,TARGET,'offline_backup')
        db.set_paused(False,by)


def routes(cfg, db, render, checked_form, manager):
    admin = CentralAdmin(manager, db)

    def page(request, errors=None, status=200):
        configured = admin.configured(TARGET)
        target = admin.target(TARGET) if configured else {'id':TARGET}
        return render(request, 'central_maintenance.html', machine=target, central_admin=True,
                      admin_base='/operation/maintenance', admin_profile=configured,
                      admin_labels=LABELS, admin_records=admin.records(TARGET), errors=errors or [],
                      remote_request_key=lambda:uuid.uuid4().hex, status_code=status,
                      authority_id=manager.authority_id, queue_paused=db.paused())

    async def index(request): return page(request)

    async def change(request):
        form = await checked_form(request)
        if form is None: return PlainTextResponse('Token CSRF no válido; recarga la página', status_code=403)
        try:
            check(form.get('confirm_ssh') == 'yes', 'Confirma el destino SSH existente')
            if request.url.path.endswith('/prepare'):
                action = str(form.get('action', ''))
                check(action in LABELS, 'Operación central no admitida')
                backup_id = str(form.get('backup_id', '')) or None
                record = await run_in_threadpool(admin.prepare, TARGET, action, int(form.get('revision','')),
                    str(form.get('request_key','')), request.state.login, backup_id=backup_id)
            else:
                check(form.get('confirm_effect') == 'yes', 'Confirma el efecto de este plan central')
                record = await run_in_threadpool(admin.apply, TARGET, request.path_params['rid'],
                    str(form.get('expected_sha','')), str(form.get('expected_plan','')), request.state.login)
            return page(request, status=409 if record['phase'] in ('uncertain','failed') else 200)
        except (ValueError, RemoteMachineError) as exc:
            return page(request, errors=[str(exc)], status=409)

    return [Route('/operation/maintenance', index), Route('/operation/maintenance/prepare', change, methods=['POST']),
            Route('/operation/maintenance/{rid:str}/apply', change, methods=['POST'])]
