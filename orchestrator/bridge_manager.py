"""Managed Git notification bridge. One OS owner; no worker/model waiting loop.

The existing application clock polls configured channels. Only a new coordinator
commit may notify an explicitly bound existing Codex thread. Never accept/finish
CONTROL, launch/resume a session, reset a ledger or terminate an external owner.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
import uuid

from .agent_inbox import canonical, digest
from .control_delivery import repository_path

SCHEMA = 'control-event-bridge/1'
OID = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,100}')
UNCERTAIN = {'QUEUE_ATTEMPTED','QUEUE_UNCERTAIN'}


class BridgeError(ValueError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def need(value, message='Identidad o estado del puente no verificable', status='ERROR'):
    if not value:
        raise BridgeError(status,message)


@dataclass(frozen=True)
class Bridge:
    project_id: str
    remote: str
    remote_url: str
    branch: str
    control_path: str
    source: str
    thread_id: str
    codex_bin: str
    lock_name: str
    state_directory: str
    baseline_commit: str = ''
    enabled: bool = False
    poll_seconds: float = 60
    stop_path: str = ''

    def fingerprint(self, project):
        return digest({'project_path':str(project.path),**{k:v for k,v in asdict(self).items()
                       if k not in ('enabled','poll_seconds')}})


def cadence(value):
    need(type(value) in (int,float) and 0<value<=threading.TIMEOUT_MAX and math.isfinite(value),
         'Intervalo debe ser positivo, finito y representable por el temporizador nativo')
    return float(value)


def parse_bridge(raw, projects):
    need(isinstance(raw,dict) and not set(raw)-set(Bridge.__dataclass_fields__), 'Puente: campos desconocidos')
    need(raw.get('project_id') in projects, 'Puente: proyecto no configurado')
    for key in ('remote','remote_url','branch','control_path','source','thread_id','codex_bin','lock_name','state_directory'):
        need(isinstance(raw.get(key),str) and raw[key] and all(ord(c)>=32 for c in raw[key]),'Puente: falta identidad explícita')
    need(type(raw.get('enabled',False)) is bool,'Puente: enabled debe ser booleano')
    cadence(raw.get('poll_seconds',60))
    need(NAME.fullmatch(raw['remote']) and NAME.fullmatch(raw['lock_name']) and NAME.fullmatch(raw['state_directory']), 'Puente: nombre de remoto, lock o directorio no válido')
    need(raw['lock_name'] != 'aiorchestrator-bridge-owner.lock', 'Usa el lock compatible del canal, no el lock interno')
    branch=raw['branch']
    need(repository_path(branch) and re.fullmatch(r'[A-Za-z0-9_./-]+',branch) and
         not any(p.endswith(('.lock','.')) for p in branch.split('/')), 'Puente: rama inválida')
    need(repository_path(raw['control_path']),'Puente: CONTROL debe ser ruta relativa Git')
    url=raw['remote_url']
    need((url.startswith('https://') and '@' not in url and '?' not in url and '#' not in url)
         or re.fullmatch(r'[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+:[A-Za-z0-9_./-]+',url)
         or (url.startswith('/') and Path(url).is_dir()),'Puente: usa URL directa sin credenciales del remoto existente')
    try:
        valid=str(uuid.UUID(raw['thread_id']))==raw['thread_id']
    except ValueError:
        valid=False
    need(valid,'Puente: thread_id existente debe ser UUID explícito')
    need(Path(raw['codex_bin']).is_absolute(),'Puente: binario Codex existente debe ser absoluto')
    need(not raw.get('baseline_commit') or isinstance(raw['baseline_commit'],str) and OID.fullmatch(raw['baseline_commit']), 'Puente: baseline debe ser commit completo reconciliado')
    need(not raw.get('stop_path') or isinstance(raw['stop_path'],str) and Path(raw['stop_path']).is_absolute(),'Puente: STOP debe ser ruta absoluta explícita')
    return Bridge(**raw)


class GitChannel:
    def __init__(self,project,bridge):
        self.project,self.cfg=project,bridge
        self.env={k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
        self.env.update(GIT_TERMINAL_PROMPT='0',GIT_NO_REPLACE_OBJECTS='1',GIT_NO_LAZY_FETCH='1',GIT_OPTIONAL_LOCKS='0')
        common=self.git('rev-parse','--path-format=absolute','--git-common-dir').decode().strip()
        self.common=Path(common)
        need(self.common.is_absolute() and self.common.is_dir() and not self.common.is_symlink(),'Git common directory no verificado')

    def git(self,*args,ok=(0,)):
        try:
            result=subprocess.run(['git','--no-lazy-fetch','--literal-pathspecs','-c','http.followRedirects=false',
                                   '-c','protocol.ext.allow=never','-C',str(self.project.path),*args],
                                  capture_output=True,env=self.env,timeout=30)
        except (OSError,subprocess.TimeoutExpired):
            raise BridgeError('ERROR','Git no respondió; no se avanza el cursor') from None
        need(result.returncode in ok,'Git rechazó la consulta; no se interpreta como ausencia de novedades')
        return result.stdout

    def verify(self):
        urls=self.git('remote','get-url','--all',self.cfg.remote).decode().splitlines()
        need(urls==[self.cfg.remote_url],'El remoto no coincide con el canal fijado')
        need(not self.git('config','--get-regexp',r'^url\..*\.(insteadof|pushinsteadof)$',ok=(0,1)).strip(),
             'Hay reescrituras Git sin conciliar')

    def snapshot(self):
        self.verify()
        # Private ephemeral ref, not HEAD/FETCH_HEAD and never a worktree checkout.
        ref='refs/aiorchestrator-bridge/'+uuid.uuid4().hex
        try:
            self.git('fetch','--no-tags','--no-write-fetch-head','--no-recurse-submodules','--no-auto-maintenance',
                     '--refmap=',self.cfg.remote_url,'refs/heads/'+self.cfg.branch+':'+ref)
            commit=self.git('rev-parse','--verify',ref+'^{commit}').decode().strip()
            need(OID.fullmatch(commit))
            return commit,self.control_digest(commit)
        finally:
            self.git('update-ref','-d',ref)

    def control_digest(self,commit):
        entry=self.git('ls-tree','-z',commit,'--',self.cfg.control_path).split(b'\0')
        need(len(entry)==2 and not entry[1] and b'\t' in entry[0],'Falta CONTROL normal en commit coordinador')
        meta,path=entry[0].split(b'\t',1);parts=meta.split()
        need(len(parts)==3 and parts[:2]==[b'100644',b'blob'] and path==self.cfg.control_path.encode())
        size=int(self.git('cat-file','-s',parts[2].decode()))
        need(0<size<=5_000_000,'CONTROL fuera del presupuesto de lectura')
        return hashlib.sha256(self.git('cat-file','blob',parts[2].decode())).hexdigest()

    def lineage(self,cursor,tip):
        need(OID.fullmatch(cursor or ''),'Cursor durable inválido')
        self.git('cat-file','-e',cursor+'^{commit}')
        self.git('merge-base','--is-ancestor',cursor,tip)


class Ownership:
    """Two held locks: universal common-dir exclusion plus legacy-compatible lock."""
    def __init__(self,common,cfg):
        self.fds=[]
        try:
            for name in ('aiorchestrator-bridge-owner.lock',cfg.lock_name):
                path=common/name
                fd=os.open(path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
                self.fds.append((fd,path))
                info=os.fstat(fd)
                need(stat.S_ISREG(info.st_mode) and info.st_nlink==1 and info.st_uid==os.getuid(), 'Lock no verificable')
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    raise BridgeError('WAIT_HANDOFF','Otro vigilante conserva el lock. Espera su cesión segura; no se inicia otro') from None
        except BaseException:
            self.close();raise
    def verify(self):
        for fd,path in self.fds:
            held,current=os.fstat(fd),path.lstat()
            need((held.st_dev,held.st_ino)==(current.st_dev,current.st_ino) and held.st_nlink==1,'El lock cambió; no se notifica')
    def close(self):
        for fd,_ in self.fds:os.close(fd)
        self.fds=[]


def utc(t=None):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(time.time() if t is None else t))


def write_atomic(path,value):
    body=canonical(value)+b'\n'
    temp=path.parent/('.'+path.name+'.'+uuid.uuid4().hex+'.tmp')
    fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'wb') as out:
        out.write(body);out.flush();os.fsync(out.fileno())
    os.replace(temp,path)
    fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)


def private_json(directory,name):
    """Owned canonical ledger, not a remote inbox payload: no inherited 1 MB cap."""
    fd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        filefd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        with os.fdopen(filefd,'rb') as stream:
            info=os.fstat(stream.fileno())
            need(stat.S_ISREG(info.st_mode) and info.st_nlink==1 and info.st_uid==os.getuid(),
                 'Archivo del estado no verificable','UNCERTAIN')
            def pairs(items):
                result={}
                for key,value in items:
                    need(key not in result,'Claves duplicadas en estado','UNCERTAIN');result[key]=value
                return result
            def constant(value):raise BridgeError('UNCERTAIN','Número no finito en estado')
            return json.load(stream,object_pairs_hook=pairs,parse_constant=constant)
    finally:os.close(fd)


class Ledger:
    def __init__(self,channel,cfg):
        self.cfg,self.directory=cfg,channel.common/cfg.state_directory
        marker=channel.common/(cfg.state_directory+'.initialized')
        exists=self.directory.exists() or self.directory.is_symlink()
        if not exists:
            need(not marker.exists() and not marker.is_symlink(),'Estado perdido; no se crea otro cursor','UNCERTAIN')
            need(OID.fullmatch(cfg.baseline_commit),'Primer inicio requiere baseline explícito ya reconciliado')
            channel.git('cat-file','-e',cfg.baseline_commit+'^{commit}')
            self.directory.mkdir(mode=0o700)
            fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,'wb') as out:
                out.write((SCHEMA+'\n').encode());out.flush();os.fsync(out.fileno())
            self.data={'schema':SCHEMA,'source':cfg.source,'initial_commit':cfg.baseline_commit,
                       'cursor':cfg.baseline_commit,'thread_uuid':cfg.thread_id,'resume_requested':False,'events':{}}
            self.save()
            fd=os.open(channel.common,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:os.fsync(fd)
            finally:os.close(fd)
        info=self.directory.lstat()
        need(stat.S_ISDIR(info.st_mode) and info.st_uid==os.getuid() and not info.st_mode&0o077,'Directorio del estado no privado o es enlace')
        # Reuse the exact canonical ledger, never a fresh application-local copy.
        fd=os.open(marker,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'rb') as stream:
            info=os.fstat(stream.fileno());need(stat.S_ISREG(info.st_mode) and info.st_nlink==1 and info.st_uid==os.getuid())
            need(stream.read(256)==(SCHEMA+'\n').encode(),'Marker del estado no verificable')
        raw=private_json(self.directory,'state.json')
        need(isinstance(raw,dict) and set(raw)=={'data','sha256'} and isinstance(raw['data'],dict) and raw['sha256']==digest(raw['data']),'Ledger corrupto; se conserva sin reset','UNCERTAIN')
        self.data=d=raw['data']
        need(set(d)=={'schema','source','initial_commit','cursor','thread_uuid','resume_requested','events'}
             and d['schema']==SCHEMA and d['source']==cfg.source and d['thread_uuid']==cfg.thread_id
             and d['resume_requested'] is False and OID.fullmatch(d['initial_commit']) and OID.fullmatch(d['cursor'])
             and isinstance(d['events'],dict),'Estado pertenece a otro origen/destino o requiere conciliación','UNCERTAIN')
        need(not cfg.baseline_commit or cfg.baseline_commit in (d['initial_commit'],d['cursor']), 'Baseline contradictorio; no se rebobina','UNCERTAIN')
        for key,e in d['events'].items():
            need(re.fullmatch('[0-9a-f]{64}',key) and isinstance(e,dict) and e.get('id')==key
                 and OID.fullmatch(e.get('commit','')) and OID.fullmatch(e.get('previous_commit',''))
                 and re.fullmatch('[0-9a-f]{64}',e.get('control_sha256',''))
                 and e.get('thread_uuid')==cfg.thread_id and e.get('status') in
                 ('EVENT_RETAINED','QUEUE_ATTEMPTED','QUEUE_CALL_RETURNED','QUEUE_UNCERTAIN'), 'Evento retenido incompatible','UNCERTAIN')
            need(key==digest({'source':cfg.source,'commit':e['commit'],'control_sha256':e['control_sha256']}), 'Identidad de evento retenido incompatible','UNCERTAIN')
        need(not any(e['status'] in UNCERTAIN for e in d['events'].values()),'Hay un intento de envío incierto: concilia el efecto, no se reenvía','UNCERTAIN')
        need(d['events'] or cfg.baseline_commit==d['cursor'],'Adopción vacía requiere baseline explícito reconciliado; no se asume NO_CHANGE','WAIT_HANDOFF')
        # Sidecar freezes topology without changing the legacy bridge/1 schema.
        binding={'source':cfg.source,'remote_url':cfg.remote_url,'branch':cfg.branch,'control_path':cfg.control_path,
                 'thread_id':cfg.thread_id,'lock_name':cfg.lock_name,'state_directory':cfg.state_directory}
        path=self.directory/'aiorchestrator-binding.json'
        if path.exists() or path.is_symlink():
            need(private_json(self.directory,path.name)==binding,'El canal cambió: no se reutiliza ledger con otro binding','CONFIG_CHANGED')
        else:write_atomic(path,binding)

    def save(self):write_atomic(self.directory/'state.json',{'data':self.data,'sha256':digest(self.data)})
    def stopped(self):
        stop=Path(self.cfg.stop_path) if self.cfg.stop_path else self.directory/'STOP'
        return stop.exists() or stop.is_symlink()


def notice(e,path):
    # Deliberately three short lines: the task stays in its canonical file.
    return (f"Coordinación nueva: {path} @ {e['commit']}.\n"
            "Lee el archivo del encargo que referencia ese CONTROL; concilia propietario y permisos. No abras otro vigilante.\n"
            f"Evento {e['id']}; CONTROL SHA256 {e['control_sha256']}. Aviso, no ejecución ni aceptación.")


class QueueNotifier:
    def verify(self,cfg):
        try:
            p=subprocess.run([cfg.codex_bin,'queue','--help'],capture_output=True,timeout=10,env=self.env())
        except (OSError,subprocess.TimeoutExpired):raise BridgeError('ERROR','CLI Codex existente no disponible') from None
        need(p.returncode==0 and b'--thread' in p.stdout and b'--message' in p.stdout,'CLI instalada no acredita queue al hilo existente')
    def env(self):
        return {k:os.environ[k] for k in ('PATH','HOME','LANG','CODEX_HOME') if k in os.environ}
    def send(self,cfg,message,*,directory,before_start):
        # Preserve the legacy effect contract: private complete diagnostics,
        # no timeout that kills the queue operation, and no resume/new session.
        paths={name:directory/('queue.'+name) for name in ('stdout','stderr')}
        try:
            with os.fdopen(os.open(paths['stdout'],os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'wb') as out, \
                 os.fdopen(os.open(paths['stderr'],os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'wb') as err:
                if not before_start():return {'status':'NOT_STARTED_STOP'}
                p=subprocess.run([cfg.codex_bin,'queue','--thread',cfg.thread_id,'--message',message],
                                 stdout=out,stderr=err,env=self.env(),check=False)
                for stream in (out,err):stream.flush();os.fsync(stream.fileno())
            hashes={}
            for name,path in paths.items():
                h=hashlib.sha256()
                with path.open('rb') as stream:
                    for block in iter(lambda:stream.read(1024*1024),b''):h.update(block)
                hashes[name+'_sha256']=h.hexdigest()
            return {'returncode':p.returncode,**hashes,'diagnostics':str(directory),
                    'status':'QUEUE_CALL_RETURNED' if p.returncode==0 and paths['stderr'].stat().st_size==0 else 'QUEUE_UNCERTAIN'}
        except OSError:return {'returncode':None,'status':'QUEUE_UNCERTAIN','diagnostics':str(directory)}


class BridgeManager:
    def __init__(self,db,cfg,*,clock=time.time,channel_factory=GitChannel,notifier=None,remotes=None,git_publisher_factory=None):
        self.db,self.cfg,self.clock=db,cfg,clock
        self.channel_factory,self.notifier=channel_factory,notifier or QueueNotifier()
        self.remotes = remotes
        from .control_delivery import GitPublisher
        self.git_publisher_factory = git_publisher_factory or GitPublisher
        from .remote_git_settings import saved as saved_remote_git
        self.remote_channels = {**getattr(cfg, 'remote_git_channels', {}), **saved_remote_git(db)}
        need(not set(cfg.bridges) & set(self.remote_channels), 'Un solo canal Git por proyecto')
        self.channels = {**cfg.bridges, **self.remote_channels}
        if self.remote_channels:
            need(remotes is not None, 'Falta la cola remota para el canal Git')
            remotes.git_channel_guard = self.remote_queue_guard
            remotes.git_execution_test = self.remote_execution_test
        self._mutex=threading.RLock();self._owners={};self._closed=False
        self._locks={pid:threading.RLock() for pid in self.channels}
        self._executor=None;self._retired_executors=[];self._futures={}
        from .control_cycle import ControlCycles
        self.control_cycles = ControlCycles(db, cfg)
        with db.tx() as c:
            for pid,b in list(self.channels.items()):
                fp=b.fingerprint(self._project(pid))
                c.execute("INSERT OR IGNORE INTO managed_bridges(project_id,fingerprint,enabled,poll_seconds,status) VALUES (?,?,?,?,?)",
                          (pid,fp,int(b.enabled),b.poll_seconds,'DISABLED'))
                old=c.execute('SELECT fingerprint FROM managed_bridges WHERE project_id=?',(pid,)).fetchone()[0]
                if old!=fp:
                    c.execute("UPDATE managed_bridges SET enabled=0,status='CONFIG_CHANGED',last_error=?,revision=revision+1 WHERE project_id=?",
                              ('Configuración distinta de la identidad guardada; concilia el canal antes de habilitar',pid))

    def configure_remote_git(self,raw,revision,key,by):
        from .remote_git_settings import save
        return save(self,raw,revision,key,by)

    def probe_remote_git(self,pid,revision,key,write=False):
        from .remote_git_settings import probe
        return probe(self,pid,revision,key,write)

    def _project(self,pid):
        return self.remote_channels[pid].project if pid in self.remote_channels else self.cfg.projects[pid]

    def remote_execution_test(self, job, target):
        """Return an explicit execution policy from retained provenance, not source name.

        This only permits completion of an already sent job. Dispatch continues
        to use remote_queue_guard and the live identity/availability preflight.
        """
        try:
            source = target['source_channel']
            b = self.remote_channels[source['channel']]
            if (b.scope != 'application_tests'
                    or (b.project_id, b.machine_id, b.agent_id, b.thread_id) !=
                    (job['project_id'], target['machine_id'], job['agent_id'], target['thread_id'])
                    or target.get('remote_dependencies')):
                return False
            revision = self.db.task_revision(job['task_id'], job['task_revision'])
            if revision is None or json.loads(revision['depends_on_json']):
                return False
            row = self.db.one('SELECT fingerprint FROM managed_bridges WHERE project_id=?', (b.project_id,))
            if row is None or row['fingerprint'] != b.fingerprint():
                return False
            channel = self.channel_factory(b.project, b)
            if not (channel.common / b.state_directory / 'state.json').is_file():
                return False  # never initialize missing state to authorize completion
            from .remote_git import Ledger, retained_authorization, source_context
            from .remote_git_migration import retained_config
            retained = Ledger(channel, b).data['requests'].get(source['request_id'])
            if (not retained or retained.get('baseline') or retained.get('job_id')!=job['id']
                    or retained.get('admission')!='queued' or not retained_authorization(retained)):
                return False
            if source != source_context(retained_config(b,retained),source['request_id']):
                return False
            # Revocation/STOP gates new dispatch, never passive completion of sent work.
            return {'application_test':'git_application_test','authorized_work':'git_authorized_work'}.get(retained['request']['kind'],False)
        except Exception:
            return False

    def remote_queue_guard(self,source):
        try:
            pid=source['channel']; b=self.remote_channels.get(pid)
            if b is None or source.get('fingerprint')!=b.fingerprint() or not self._enabled(pid):
                return False,'Canal Git pausado, retirado o cambiado'
            row=self.db.one('SELECT fingerprint,status FROM managed_bridges WHERE project_id=?',(pid,))
            if row['fingerprint']!=b.fingerprint() or row['status'] in ('CONFIG_CHANGED','UNCERTAIN','GIT_SOURCE_UNCERTAIN'):
                return False,'Canal Git requiere conciliación'
            owner,channel,ledger=self._owners[pid]
            owner.verify()
            # Never authorize a queued job using a stale in-memory ingress ledger.
            need((ledger.directory/'state.json').is_file(),'Ledger Git ausente','UNCERTAIN')
            from .remote_git import Ledger as RemoteGitLedger
            fresh=RemoteGitLedger(channel,b)
            retained=fresh.data['requests'].get(source['request_id'])
            if not retained or retained.get('admission')!='queued' or not retained.get('job_id'):
                return False,'Admisión Git aún sin conciliar'
            from .remote_git import authorize, authorization_policy, retained_authorization
            if fresh.data.get('authorization_policy',{'revision':0,'allowed_work_scopes':[]})!=authorization_policy(b):
                return False,'Política de autorización pendiente de conciliación'
            authorize(b,retained['request'])
            if not retained_authorization(retained):return False,'Autorización retenida no acreditada'
            if fresh.stopped():return False,'STOP del canal Git; no se envían trabajos en cola'
            from .work_git_ingress import check_current
            if retained.get('work_file') and not check_current(self,b,fresh,source['request_id'],retained):
                return False,'La orden individual no pertenece al canal activo o requiere conciliación'
            return True,''
        except Exception:
            return False,'No se acredita la propiedad vigente del canal Git'

    def action(self,pid,action,expected_revision,expected_fingerprint,interval=None):
        b=self.channels.get(pid);need(b is not None,'Proyecto sin puente configurado')
        # Persist pause promptly even while a queue call is in flight. The tick
        # retains OS locks until it has retained the outcome; no external kill.
        with self.db.tx() as c:
            row=c.execute('SELECT * FROM managed_bridges WHERE project_id=?',(pid,)).fetchone()
            need(str(row['revision'])==str(expected_revision) and row['fingerprint']==expected_fingerprint
                 and row['fingerprint']==b.fingerprint(self._project(pid)),'El formulario o canal cambió; recarga antes de actuar','STALE')
            need(action in ('enable','disable','interval','check_now'),'Acción desconocida')
            if action=='check_now':
                c.execute('UPDATE managed_bridges SET next_check=0,revision=revision+1 WHERE project_id=?',(pid,))
            elif action=='interval':
                interval=cadence(interval)
                delay=min(threading.TIMEOUT_MAX,interval*2**min(max(0,row['failures']-1),6))
                c.execute('UPDATE managed_bridges SET poll_seconds=?,next_check=COALESCE(last_attempt,?)+?,revision=revision+1 WHERE project_id=?',
                          (interval,self.clock(),delay,pid))
            else:
                enabled=int(action=='enable')
                c.execute("UPDATE managed_bridges SET enabled=?,status=?,revision=revision+1,next_check=0 WHERE project_id=?",
                          (enabled,'START_REQUESTED' if enabled else 'PAUSE_REQUESTED',pid))
        # Cleanup is done at the same serialized tick boundary as notifications.
        return {'status':'SAVED'}

    def _enabled(self,pid):
        row=self.db.one('SELECT enabled FROM managed_bridges WHERE project_id=?',(pid,))
        return bool(row and row[0] and not self._closed)

    def _release(self,pid):
        owner=self._owners.pop(pid,None)
        if owner:owner[0].close()

    def close(self):
        self._closed=True
        with self._mutex:
            executors=[*self._retired_executors, *([self._executor] if self._executor else [])]
        for executor in executors:executor.shutdown(wait=True)
        for pid,lock in self._locks.items():
            with lock:self._release(pid)

    def dispatch_due(self):
        """Called by the existing clock. Workers do not poll or wait for new work.

        One finite in-flight operation per configured channel; a hung native
        queue retains its own owner but cannot occupy another project's worker
        or the scheduler's task/return executors. No extra timer/model/watcher.
        """
        with self._mutex:
            if self._closed or not self.channels:return
            if self._executor is None:
                self._executor=ThreadPoolExecutor(max_workers=len(self.channels),thread_name_prefix='orq-bridge')
            for row in self.db.rows('SELECT * FROM managed_bridges ORDER BY next_check,project_id'):
                pid=row['project_id']
                if pid not in self.channels:continue
                future=self._futures.get(pid)
                if future is not None and not future.done():continue
                if ((row['enabled'] or pid in self.remote_channels) and row['next_check']<=self.clock()) or (not row['enabled'] and (pid in self._owners or row['status']=='PAUSE_REQUESTED')):
                    self._futures[pid]=self._executor.submit(self.tick,pid)

    def _status(self,pid,status,error=None,**fields):
        allowed={'last_contact','cursor','last_event_json','failures','next_check'}
        need(not set(fields)-allowed)
        sql='UPDATE managed_bridges SET status=?,last_error=?'+''.join(','+k+'=?' for k in fields)+' WHERE project_id=?'
        with self.db.tx() as c:c.execute(sql,(status,error,*fields.values(),pid))

    def tick(self,project_id=None):
        if self._closed:return
        rows=self.db.rows('SELECT * FROM managed_bridges ORDER BY next_check,project_id')
        for row in rows:
            pid=row['project_id']
            if pid not in self.channels or (project_id is not None and pid!=project_id):continue
            with self._locks[pid]:
                # A prior queued callback or GUI action may have changed state.
                row=self.db.one('SELECT * FROM managed_bridges WHERE project_id=?',(pid,))
                if (not row['enabled'] and pid not in self.remote_channels) or self._closed:
                    self._release(pid)
                    if row['status']!='CONFIG_CHANGED':self._status(pid,'DISABLED')
                    continue
                if row['next_check']>self.clock():continue
                b=self.channels[pid];t=self.clock()
                with self.db.tx() as c:c.execute('UPDATE managed_bridges SET last_attempt=?,next_check=? WHERE project_id=?',(t,t+row['poll_seconds'],pid))
                try:
                    if pid in self.remote_channels:
                        from .remote_git import poll
                        poll(self,b)
                    else:self._poll(pid,b)
                except Exception as exc:
                    status=exc.status if isinstance(exc,BridgeError) else 'ERROR'
                    message=str(exc) if isinstance(exc,BridgeError) else 'No se pudo verificar el canal; cursor e intentos conservados'
                    failures=row['failures']+1
                    current=self.db.one('SELECT poll_seconds FROM managed_bridges WHERE project_id=?',(pid,))
                    self._status(pid,status,message,failures=failures,next_check=t+min(threading.TIMEOUT_MAX,current['poll_seconds']*2**min(failures-1,6)))
                    if status!='UNCERTAIN':self._release(pid)
                finally:
                    if not self._enabled(pid) and pid not in self.remote_channels:
                        self._release(pid)
                        self._status(pid,'DISABLED')
                break

    def _owned_channel(self,pid,b):
        if pid not in self._owners:
            channel=self.channel_factory(self.cfg.projects[pid],b)
            owner=Ownership(channel.common,b)
            try:
                channel.verify()
                ledger=Ledger(channel,b)
                need(not ledger.stopped(),'STOP presente; no se elimina ni se notifica','STOPPED')
                self.notifier.verify(b)
            except BaseException:owner.close();raise
            self._owners[pid]=(owner,channel,ledger)
        owner,channel,ledger=self._owners[pid]
        owner.verify()
        # Re-read durable state every cycle; old uncertain attempts never replay.
        ledger=Ledger(channel,b);self._owners[pid]=(owner,channel,ledger)
        need(not ledger.stopped(),'STOP presente; no se elimina ni se notifica','STOPPED')
        return owner,channel,ledger

    def _control_guard(self,pid,owner,ledger):
        owner.verify()
        need(self._enabled(pid) and not self.db.paused() and not ledger.stopped(),
             'Canal o cola pausados/STOP; no ejecutar el lector activo','STOPPED')
        row=self.db.one('SELECT fingerprint FROM managed_bridges WHERE project_id=?',(pid,))
        need(row and row['fingerprint']==self.channels[pid].fingerprint(self._project(pid)),
             'El canal cambió durante la operación','CONFIG_CHANGED')
        return owner

    def control_action(self,pid,kind,request,*,revision,fingerprint,by=None):
        from .control_reader import ReaderError
        need(pid in self.cfg.bridges and pid in self.control_cycles.projects,
             'Proyecto sin ciclo CONTROL activo')
        with self._locks[pid]:
            if kind=='reconcile_initial_pin':
                try:
                    return self.control_cycles.reconcile_initial_pin(pid,request,revision=revision,
                                                                     fingerprint=fingerprint,by=by)
                except ReaderError as exc:
                    raise BridgeError('CONTROL_RECONCILE',str(exc)) from None
            need(self.control_cycles.enabled(pid),'Adaptador CONTROL desactivado')
            need(self._enabled(pid),'Puente pausado; no adquirir otro propietario','STOPPED')
            owner,channel,ledger=self._owned_channel(pid,self.channels[pid])
            try:
                return self.control_cycles.action(pid,kind,request,revision=revision,fingerprint=fingerprint,
                         guard=lambda:self._control_guard(pid,owner,ledger))
            except ReaderError as exc:
                raise BridgeError('CONTROL_RECONCILE',str(exc)) from None

    def _poll(self,pid,b):
        owner,channel,ledger=self._owned_channel(pid,b)
        if pid in self.control_cycles.projects:
            # Same finite worker, OS owner, project mutex and scheduler tick.
            # No automatic accept/finish; the existing owner supplies those declarations.
            self.control_cycles.observe(pid,guard=lambda:self._control_guard(pid,owner,ledger))
        tip,sha=channel.snapshot();channel.lineage(ledger.data['cursor'],tip)
        last_event=max(ledger.data['events'].values(),key=lambda item:(item.get('returned_at') or item.get('observed_at') or '',item['id']),default=None)
        event_view=json.dumps({k:last_event.get(k) for k in ('id','commit','status','observed_at','returned_at')}) if last_event else None
        waiting='NOTIFIED_UNVERIFIED' if last_event and last_event['status']=='QUEUE_CALL_RETURNED' else 'WAITING'
        self._status(pid,waiting,last_contact=self.clock(),failures=0,cursor=ledger.data['cursor'],last_event_json=event_view)
        unsent=[e for e in ledger.data['events'].values() if e['status']=='EVENT_RETAINED']
        e=unsent[0] if unsent else None
        if e:
            channel.lineage(e['previous_commit'],e['commit'])
            channel.lineage(e['commit'],tip)
            need(channel.control_digest(e['commit'])==e['control_sha256'],'CONTROL retenido no coincide con el commit; no se envía','UNCERTAIN')
        if e is None and tip!=ledger.data['cursor']:
            eid=digest({'source':b.source,'commit':tip,'control_sha256':sha})
            if eid not in ledger.data['events']:
                e={'id':eid,'commit':tip,'previous_commit':ledger.data['cursor'],'control_sha256':sha,
                   'control_status':'UNVERIFIED','observed_at':utc(),'status':'EVENT_RETAINED',
                   'thread_execution':'UNVERIFIED','thread_uuid':b.thread_id,'resume_requested':False}
                ledger.data['events'][eid]=e
            ledger.data['cursor']=tip;ledger.save()
        if e is not None:
            if not self._enabled(pid) or ledger.stopped():return
            owner.verify()
            attempt={'id':uuid.uuid4().hex,'status':'QUEUE_ATTEMPTED','prepared_at':utc()}
            e.setdefault('attempts',[]).append(attempt);e['status']='QUEUE_ATTEMPTED';ledger.save()
            # Pause/STOP after durable intent but before spawn is known not sent.
            if not self._enabled(pid) or ledger.stopped():
                attempt.update(status='NOT_STARTED_STOP',stopped_at=utc());e['status']='EVENT_RETAINED';ledger.save();return
            owner.verify()
            directory=ledger.directory/(e['id']+'.'+attempt['id'])
            directory.mkdir(mode=0o700)
            attempt['diagnostics']=str(directory);ledger.save()
            def before_start():
                owner.verify()
                return self._enabled(pid) and not ledger.stopped()
            try:
                outcome=self.notifier.send(b,notice(e,b.control_path),directory=directory,before_start=before_start)
                if outcome['status']=='NOT_STARTED_STOP':
                    attempt.update(status='NOT_STARTED_STOP',stopped_at=utc());e['status']='EVENT_RETAINED';ledger.save();return
                e.update(outcome,returned_at=utc());attempt.update(outcome,returned_at=utc());ledger.save()
            except Exception:
                raise BridgeError('UNCERTAIN','No se pudo acreditar y conservar el efecto del aviso; no se reenvía') from None
            status='NOTIFIED_UNVERIFIED' if outcome['status']=='QUEUE_CALL_RETURNED' else 'UNCERTAIN'
            self._status(pid,status,'Envío incierto: no se reintenta automáticamente' if status=='UNCERTAIN' else None,
                         cursor=ledger.data['cursor'],last_event_json=json.dumps({k:e.get(k) for k in ('id','commit','status','observed_at','returned_at')}))
        else:self._status(pid,waiting,cursor=ledger.data['cursor'])

    def view(self):
        rows=[]
        # No I/O beyond SQLite, no probing/acquiring a lock from a GET.
        for pid,b in list(self.channels.items()):
            row=dict(self.db.one('SELECT * FROM managed_bridges WHERE project_id=?',(pid,)))
            row.update(owner_held=pid in self._owners,configured=True,project_label=self._project(pid).label,remote_git=pid in self.remote_channels,
                       last_event=json.loads(row.pop('last_event_json')) if row['last_event_json'] else None)
            if pid in self.remote_channels:
                proof=self.db.one('SELECT value FROM settings WHERE key=?',('remote_git_probe_latest:'+pid,))
                row['git_diagnostic']=json.loads(proof[0]) if proof else None
                row['allowed_work_scopes']=list(b.allowed_work_scopes);row['authorization_revision']=b.authorization_revision
            rows.append(row)
        return rows
