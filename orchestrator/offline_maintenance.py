"""Finite, journalled offline backup worker for an existing external SSH owner.

Never run the backup worker inside the AIO unit it will stop. No new daemon,
credentials, systemd units, network configuration or production restore here.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import tomllib

from . import backup
from .bridge_manager import canonical, private_json, write_atomic

SCHEMA='aiorchestrator-offline-maintenance/1'
ACTIONS=('backup','backup_verify','restore_test')
KEY=re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{15,99}')


class MaintenanceError(ValueError): pass


def need(value,message):
    if not value:raise MaintenanceError(message)


def command_identity(command):
    """Systemd's ExecStart also contains volatile execution status, not unit config."""
    match=re.search(r'argv\[\]=(.*?);',command)
    args=shlex.split(match.group(1).strip() if match else command)
    executable=re.search(r'(?:^|[ {;])path=([^;]+?)\s*;',command)
    ignored=re.search(r'ignore_errors=([^ ;}]+)',command)
    return {'argv':args,'executable':executable.group(1).strip() if executable else (args[0] if args else ''),
            'ignore_errors':ignored.group(1) if ignored else None}


def runner(argv):
    # A timeout is uncertainty, never evidence that the service was stopped.
    try:
        result=subprocess.run(argv,capture_output=True,text=True,timeout=120,check=False)
    except (OSError,subprocess.SubprocessError):
        raise MaintenanceError('No se acreditó el resultado de systemd; concilia el intento') from None
    need(result.returncode==0,'Systemd no confirmó la operación; concilia antes de repetir')
    return result.stdout


def safe_path(value):
    need(isinstance(value,str) and Path(value).is_absolute() and '..' not in Path(value).parts,
         'Perfil de mantenimiento: ruta absoluta requerida')
    return backup.checked_path(value,directory=Path(value).is_dir())


def load_profile(path):
    p=safe_path(path);need(p.is_file() and p.stat().st_uid==os.getuid() and not p.stat().st_mode&0o022,
                          'Perfil de mantenimiento no verificable o editable por terceros')
    value=json.loads(p.read_text())
    return value


class OfflineMaintenance:
    def __init__(self,profile,*,run=runner,cgroup=None):
        need(isinstance(profile,dict) and not set(profile)-{'config','data_dir','unit','scope','backup_root','restore_root','state_dir','includes','locks','admin_identity'},
             'Perfil de mantenimiento desconocido')
        self.profile=dict(profile);self.run=run
        self.config=safe_path(profile.get('config'));self.data=safe_path(profile.get('data_dir'))
        need(self.config.is_file() and self.data.is_dir(),'Configuración/datos no disponibles')
        for name in ('backup_root','restore_root','state_dir'):
            p=safe_path(profile.get(name));info=p.stat()
            need(p.is_dir() and info.st_uid==os.getuid() and not info.st_mode&0o077,'Directorio administrativo debe existir y ser privado')
            setattr(self,name,p)
        roots=[self.data,self.backup_root,self.restore_root,self.state_dir]
        need(all(backup.disjoint(a,b) for i,a in enumerate(roots) for b in roots[i+1:]),'Datos y salidas administrativas deben estar separados')
        self.unit=profile.get('unit');self.scope=profile.get('scope','system')
        need(self.unit=='aiorchestrator.service' and self.scope in ('user','system'),'Sólo la unidad central AIO explícita puede administrarse')
        self.prefix=['systemctl']+(['--user'] if self.scope=='user' else [])
        raw=tomllib.loads(self.config.read_text());configured=Path(raw.get('storage',{}).get('data_dir','var'))
        if not configured.is_absolute():configured=self.config.parent.parent/configured
        need(configured.resolve()==self.data,'La configuración apunta a otros datos')
        self.includes={k:safe_path(v) for k,v in profile.get('includes',{}).items()}
        self.locks=[safe_path(v) for v in profile.get('locks',[])]
        need(all(backup.disjoint(p,self.state_dir) for p in self.includes.values()),'El journal administrativo no puede incluirse en su propia copia')
        backup.assert_runtime_allowed(self.data,self.config.parent,self.state_dir)
        self.cgroup=cgroup or (lambda:Path('/proc/self/cgroup').read_text())
        self.fingerprint=hashlib.sha256(canonical(self.profile)).hexdigest()

    @contextmanager
    def exclusive(self):
        fd=os.open(self.state_dir/'.offline-maintenance.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
        try:
            info=os.fstat(fd);need(stat.S_ISREG(info.st_mode) and info.st_nlink==1 and info.st_uid==os.getuid(),'Lock administrativo no verificable')
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise MaintenanceError('Mantenimiento ya en curso; consulta el intento') from None
            yield
        finally:os.close(fd)

    def service(self):
        text=self.run(self.prefix+['show',self.unit,'--no-pager','--property=Id,LoadState,ActiveState,SubState,MainPID,ControlGroup,ExecStart'])
        props=dict(line.split('=',1) for line in text.splitlines() if '=' in line)
        need(props.get('Id')==self.unit and props.get('LoadState')=='loaded','No se verificó la unidad central')
        command=props.get('ExecStart','')
        identity=command_identity(command)
        args=identity['argv']
        need('-m' in args and args[args.index('-m')+1:args.index('-m')+2]==['orchestrator'], 'La unidad no ejecuta el controlador AIO')
        bound=any(v=='--config='+str(self.config) or v=='--config' and args[i+1:i+2]==[str(self.config)] for i,v in enumerate(args))
        need(bound,'La unidad pertenece a otra configuración')
        need(props.get('ActiveState') in ('active','inactive') and props.get('MainPID','').isdigit(),'Estado systemd no estable; no se opera')
        props['binding_sha256']=hashlib.sha256(canonical({'unit':self.unit,'scope':self.scope,'command':identity})).hexdigest()
        return props

    def _record(self,rid):
        need(isinstance(rid,str) and KEY.fullmatch(rid),'Identidad administrativa inválida')
        path=self.state_dir/(rid+'.json')
        if not path.exists():return None
        value=private_json(self.state_dir,path.name)
        need(isinstance(value,dict) and value.get('schema')==SCHEMA and value.get('request_id')==rid
             and value.get('profile_sha256')==self.fingerprint,'Intento pertenece a otro perfil')
        return value

    def _save(self,record):write_atomic(self.state_dir/(record['request_id']+'.json'),record)

    def _source(self,bid):
        need(isinstance(bid,str) and KEY.fullmatch(bid),'Selecciona una copia identificada')
        record=self._record(bid)
        need(record and record['action']=='backup','La copia no procede de este perfil administrativo')
        path=self.backup_root/bid
        manifest=backup.verify_backup(path)
        need(manifest['roots']['data']==str(self.data),'La copia pertenece a otra instancia')
        return path,manifest

    def plan(self,action,request_id,backup_id=None):
        need(action in ACTIONS,'Acción administrativa desconocida')
        need(isinstance(request_id,str) and KEY.fullmatch(request_id),'Identidad administrativa inválida')
        service=self.service() if action=='backup' else None
        if service:
            group=service.get('ControlGroup')
            need((group or service['ActiveState']=='inactive') and not any(group and (line.rsplit(':',1)[-1]==group or line.rsplit(':',1)[-1].startswith(group+'/'))
                                  for line in self.cgroup().splitlines()),
                 'La copia offline debe ejecutarse por SSH/supervisor fuera de la unidad que detendrá')
        manifest=None
        if action!='backup':_,manifest=self._source(backup_id)
        destination=self.backup_root/request_id if action=='backup' else self.restore_root/request_id if action=='restore_test' else None
        need(destination is None or not destination.exists(),'Destino ya existe; concilia el intento, no lo sobrescribas')
        value={'schema':SCHEMA,'request_id':request_id,'action':action,'backup_id':backup_id,
               'profile_sha256':self.fingerprint,'config_sha256':hashlib.sha256(self.config.read_bytes()).hexdigest(),'service':service,'backup_manifest_id':manifest['id'] if manifest else None,
               'destination':str(destination) if destination else None,'offline':action=='backup',
               'production_restore':False,'changes':(['Detener sólo la unidad AIO propia, copiar con locks y WAL, verificar y restaurar su estado activo previo. La GUI y cola central de TODOS sus proyectos no estarán disponibles durante la copia; esto no detiene agentes externos.'] if action=='backup' else ['Comprobar copia retenida sin servicio, agentes ni red.'] if action=='backup_verify' else ['Crear ensayo nuevo e inerte; no restaurar producción ni iniciar agentes.'])}
        value['plan_token']=hashlib.sha256(canonical(value)).hexdigest()
        return value

    def _assert_binding(self,record,current):
        retained=record['service']
        same=current['binding_sha256']==retained['binding_sha256']
        if not same:
            # Existing private journals used the entire show string. Reconcile
            # that exact old hash, then compare stable executable/argv identity.
            legacy=hashlib.sha256(canonical({'unit':self.unit,'scope':self.scope,
                                            'command':retained['ExecStart']})).hexdigest()
            same=(retained['binding_sha256']==legacy and
                  command_identity(current['ExecStart'])==command_identity(retained['ExecStart']))
        need(same and hashlib.sha256(self.config.read_bytes()).hexdigest()==record['config_sha256'],
             'Unidad o configuración cambiada; no se arranca otra identidad')

    @staticmethod
    def public(record):
        return {k:record.get(k) for k in ('schema','request_id','action','phase','outcome','backup_id','backup_manifest_id',
                'file_count','runtime_blocked','dispatch_started','service_state','error','recovery_required')}

    def apply(self,action,request_id,*,backup_id=None,expected_plan):
        with self.exclusive():
            old=self._record(request_id)
            if old:
                need(old['action']==action and old['backup_id']==backup_id,'Identidad ya usada para otra operación')
                return self.public(old)  # Never repeat an uncertain operation.
            plan=self.plan(action,request_id,backup_id)
            need(plan['plan_token']==expected_plan,'El plan cambió; prepara de nuevo')
            record={**plan,'phase':'prepared','outcome':None,'error':None,'recovery_required':False}
            self._save(record)
            if action!='backup':
                try:
                    source,manifest=self._source(backup_id)
                    record['phase']='effect_requested';self._save(record)
                    if action=='restore_test':
                        result=backup.restore_test(source,self.restore_root/request_id)
                        record.update(runtime_blocked=result['runtime_blocked'],dispatch_started=result['dispatch_started'])
                    record.update(phase='completed',outcome='verified',backup_manifest_id=manifest['id'],file_count=len(manifest['files']))
                except Exception:
                    record.update(phase='uncertain',outcome='unconfirmed',error='No se acreditó el ensayo o verificación; conserva el destino y consulta',recovery_required=True)
                self._save(record);return self.public(record)
            initially_active=plan['service']['ActiveState']=='active';record['initially_active']=initially_active
            stopped=False
            try:
                if initially_active:
                    record['phase']='stop_requested';self._save(record)
                    self.run(self.prefix+['stop',self.unit])
                current=self.service();self._assert_binding(record,current)
                need(current['ActiveState']=='inactive' and current['MainPID']=='0','Parada no acreditada; no se copia')
                stopped=True;record.update(phase='stop_verified',service_state='inactive');self._save(record)
                manifest=backup.create_backup(self.data,self.backup_root/request_id,config=self.config,includes=self.includes,locks=self.locks)
                backup.verify_backup(self.backup_root/request_id)
                record.update(phase='backup_verified',outcome='verified',backup_manifest_id=manifest['id'],file_count=len(manifest['files']))
                self._save(record)
            except Exception:
                record.update(phase='uncertain',outcome='unconfirmed',error='Copia no acreditada; conserva los datos y concilia el intento',recovery_required=True)
                self._save(record)
            if stopped and initially_active:
                try:
                    self._assert_binding(record,self.service())
                    record['phase']='restart_requested';self._save(record)
                    self.run(self.prefix+['start',self.unit]);current=self.service()
                    need(current['ActiveState']=='active' and current['MainPID']!='0','Arranque no acreditado')
                    record['service_state']='active'
                except Exception:
                    record.update(phase='uncertain',recovery_required=True,error='Estado activo previo no recuperado; usa la vía SSH existente y concilia')
                    self._save(record);return self.public(record)
            if stopped:
                record['phase']='completed';record['recovery_required']=False
            self._save(record);return self.public(record)

    def review(self,request_id):
        """Read retained operation and actual unit/copy. Does not stop/start anything."""
        with self.exclusive():
            record=self._record(request_id);need(record,'Intento no encontrado')
            result=self.public(record)
            if record['action']=='backup':
                result['service_state']=self.service()['ActiveState']
                try:
                    manifest=backup.verify_backup(self.backup_root/request_id)
                    result.update(backup_manifest_id=manifest['id'],file_count=len(manifest['files']),backup_observed='verified')
                except Exception:result['backup_observed']='not_verified'
            elif record['action']=='restore_test':
                result['runtime_blocked']=(self.restore_root/request_id/backup.RESTORE_MARKER).is_file()
            return result

    def recover_service(self,request_id):
        """Explicit recovery: restore only prior active state; never repeat backup."""
        with self.exclusive():
            record=self._record(request_id)
            need(record and record['action']=='backup','Sólo se recupera el servicio de una copia retenida')
            if record['phase']=='completed':return self.public(record)
            current=self.service()
            self._assert_binding(record,current)
            if record.get('initially_active') and current['ActiveState']=='inactive':
                record['phase']='recovery_start_requested';self._save(record)
                self.run(self.prefix+['start',self.unit]);current=self.service()
                need(current['ActiveState']=='active' and current['MainPID']!='0','Recuperación del servicio no acreditada')
            record['service_state']=current['ActiveState']
            try:
                manifest=backup.verify_backup(self.backup_root/request_id)
                record.update(outcome='verified',backup_manifest_id=manifest['id'],file_count=len(manifest['files']),error=None)
            except Exception:
                record.update(outcome='no_verified_backup',error='Servicio conciliado; esta operación no acredita una copia completa')
            record.update(phase='completed',recovery_required=False);self._save(record)
            return self.public(record)


class CentralOfflineBase:
    """Identity bound to a private maintenance profile, not a bridge registration."""
    def __init__(self, config, worker):
        from types import SimpleNamespace
        from .remote_lifecycle import normal_runner
        self.path = safe_path(str(config))
        need(self.path == worker.config, 'El perfil central fija otra configuración')
        identity = worker.profile['admin_identity']
        need(isinstance(identity,dict) and set(identity)=={'machine_id','authority_id'}
             and identity['machine_id']=='central-maintenance'
             and isinstance(identity['authority_id'],str)
             and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}',identity['authority_id']),
             'Identidad administrativa central no válida')
        self.cfg = SimpleNamespace(**identity, local_config=str(self.path), bindings=[])
        self.local = SimpleNamespace(data_dir=worker.data)
        self.runner = normal_runner
        self.refresh()

    def refresh(self):
        self.config_sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.local_config_sha = self.config_sha

    def call(self, argv, ok=(0,)):
        from .remote_lifecycle import Lifecycle
        return Lifecycle.call(self, argv, ok)

    def release_info(self, release):
        from .remote_lifecycle import Lifecycle
        return Lifecycle.release_info(self, release)


class OfflineLifecycle:
    """Adapter to existing remote_admin prepare/apply/recovery, not another protocol."""
    component='offline_maintenance'
    initial_action='offline_backup'
    names={'offline_backup':'backup','offline_verify':'backup_verify','offline_restore_test':'restore_test'}

    def __init__(self,config,*,profile_path,scope='user',request_id,selected_backup_id=None,
                 recovery=None,base=None,run=runner,cgroup=None):
        from .remote_lifecycle import Lifecycle
        from types import SimpleNamespace
        self.profile_path=Path(profile_path)
        self.worker=OfflineMaintenance(load_profile(str(self.profile_path)),run=run,cgroup=cgroup)
        self.base=base or (CentralOfflineBase(config,self.worker) if 'admin_identity' in self.worker.profile else Lifecycle(config,scope=scope))
        self.base.refresh();self.cfg=self.base.cfg;self.path=self.base.path;self.scope=scope
        need(self.worker.data==Path(self.base.local.data_dir).resolve()
             and self.worker.config==Path(self.cfg.local_config).resolve() and self.worker.scope==scope,
             'El perfil offline pertenece a otra instancia o ámbito')
        self.request_id=request_id;self.recovery=recovery;self.selected_backup_id=selected_backup_id
        candidates=[recovery,*recovery.get('ancestors',[])] if recovery else []
        self.operation_id=next((r['id'] for r in candidates if self.worker._record(r['id']) is not None),
                               (recovery or {}).get('id',request_id))
        self.state=self.worker.state_dir
        # Outer admin journal must live outside the central data being copied.
        self.local=SimpleNamespace(data_dir=self.state)
        self.ledger=self.worker._record(self.operation_id)
        if recovery:
            prior=[recovery,*recovery.get('ancestors',[])]
            self.initial_action=next((p['action'] for p in prior if p['action'] in self.names),'offline_backup')

    def plan(self,action='review',release=None,expected_sha=None,**kwargs):
        self.base.refresh()
        need(self.base.cfg.machine_id==self.cfg.machine_id and self.base.cfg.authority_id==self.cfg.authority_id,
             'La identidad administrativa cambió')
        need(load_profile(str(self.profile_path))==self.worker.profile,'El perfil offline cambió; vuelve a preparar')
        self.ledger=self.worker._record(self.operation_id)
        code=self.base.release_info(release)
        if expected_sha:need(code['sha']==expected_sha,'Código distinto del plan offline')
        if action=='review':
            need(self.ledger,'No hay efecto offline retenido que revisar')
            detail=self.worker.review(self.operation_id)
            # Recovery may restore only the prior service state, never recopy.
            changes=['Conciliar la copia/ensayo retenido. Si el servicio propio quedó detenido por esta copia incierta, recuperar sólo su estado activo previo. Nunca repetir la copia ni restaurar producción.']
        else:
            need(action in self.names,'Acción offline no admitida')
            detail=self.worker.plan(self.names[action],self.operation_id,self.selected_backup_id)
            changes=detail['changes']
        plan={'action':action,'machine_id':self.cfg.machine_id,'authority_id':self.cfg.authority_id,
              'scope':self.scope,'component':self.component,'unit':self.worker.unit,'release':code,'bindings':[b.public() for b in self.cfg.bindings],
              'configuration_sha256':self.base.config_sha,'local_config_sha256':self.base.local_config_sha,
              'profile_sha256':self.worker.fingerprint,'ledger_sha256':hashlib.sha256(canonical(self.ledger)).hexdigest(),
              'component_status':detail,'offline_plan_token':detail.get('plan_token'),
              'dry_run':True,'applied':False,'network_changes':False,'credential_creation':False,'dependency_installs':False,
              'preserves':['datos, nonces, reservas, recibos, ledgers y conversaciones; nunca restauración productiva'],
              'changes':changes}
        plan['plan_token']=hashlib.sha256(canonical(plan)).hexdigest()
        return plan

    def execute(self,action,*,release=None,expected_sha=None,expected_plan=None,apply=False,**kwargs):
        plan=self.plan(action,release,expected_sha)
        if not apply:return plan
        need(plan['plan_token']==expected_plan,'El plan offline cambió; consulta de nuevo')
        if action=='review':
            if self.ledger['action']=='backup':result=self.worker.recover_service(self.operation_id)
            else:result=self.worker.review(self.operation_id)
        else:
            result=self.worker.apply(self.names[action],self.operation_id,backup_id=self.selected_backup_id,
                                     expected_plan=plan['offline_plan_token'])
        self.ledger=self.worker._record(self.operation_id)
        # verified is administrative reconciliation, not backup acceptance.
        # The explicit component outcome remains verified/no_verified_backup/unconfirmed.
        verified=result.get('phase')=='completed' and not result.get('recovery_required')
        return {**plan,'dry_run':False,'applied':True,'verified':verified,'component_status':result,
                'service_state':result.get('service_state'),'recovery_required':result.get('recovery_required',False)}
