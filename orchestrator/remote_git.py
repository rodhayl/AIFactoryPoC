"""Opt-in private Git ingress/receipts, using the existing bridge clock and queue.

This is not another executor: only RemoteMachineManager/Dispatcher may send work.
Git supplies task content, never destination, credentials or authority.
Additional work scopes are granted only by versioned central operator configuration.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
import hashlib
import json
import os
import stat
from pathlib import Path
import re
from types import SimpleNamespace

from .bridge_manager import (BridgeError, GitChannel, Ownership, OID, NAME,
                             canonical, digest, need, cadence, private_json, write_atomic)
from .control_delivery import ControlDelivery, GitPublisher, parse_config as parse_publication
from .remote_machines import canonical as submission_bytes, RemoteMachineError
from .receipt_redaction import git_receipt_export

SCHEMA = 'aiorchestrator-remote-git/1'
REQUEST_SCHEMA = 'aiorchestrator-git-requests/1'
RECEIPT_SCHEMA = 'aiorchestrator-git-receipt/1'
INDEX_SCHEMA = 'aiorchestrator-git-receipts/1'
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}')
WORK_SCOPES = frozenset({'research','implementation','correction','deployment'})


@dataclass(frozen=True)
class RemoteGit:
    project_id: str
    path: str
    remote: str
    remote_url: str
    branch: str
    control_path: str
    results_branch: str
    results_dir: str
    machine_id: str
    agent_id: str
    thread_id: str
    baseline_commit: str
    scope: str
    enabled: bool = False
    poll_seconds: float = 60
    stop_path: str = ''
    allowed_work_scopes: tuple[str, ...] = ()
    authorization_revision: int = 0

    @property
    def lock_name(self): return 'remote-git-' + self.project_id + '.wait.lock'
    @property
    def state_directory(self): return 'aiorchestrator-remote-git-' + self.project_id + '-' + self.fingerprint()[:16]
    @property
    def source(self): return 'git-application-tests:' + self.project_id
    @property
    def project(self): return SimpleNamespace(path=Path(self.path), label=self.project_id + ' · Git remoto')
    def fingerprint(self, _project=None):
        return digest({k:v for k,v in asdict(self).items() if k not in ('enabled','poll_seconds','allowed_work_scopes','authorization_revision')})
    def publisher_project(self):
        return SimpleNamespace(path=Path(self.path), control_delivery=ControlDelivery(
            self.remote, self.remote_url, self.results_branch, self.results_dir+'/index.json',
            self.results_dir, True))


def parse_config(raw):
    need(isinstance(raw,dict) and not set(raw)-set(RemoteGit.__dataclass_fields__), 'Canal Git remoto: campos desconocidos')
    try: cfg = RemoteGit(**raw)
    except TypeError: raise BridgeError('ERROR','Canal Git remoto: configuración incompleta') from None
    for key in ('project_id','machine_id','agent_id'):
        need(isinstance(getattr(cfg,key),str) and ID.fullmatch(getattr(cfg,key)), 'Canal Git remoto: identidad inválida')
    need(isinstance(cfg.thread_id,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',cfg.thread_id), 'Hilo remoto inválido')
    need(isinstance(cfg.path,str) and Path(cfg.path).is_absolute() , 'La ruta del checkout Git debe ser absoluta')
    need(cfg.scope == 'application_tests', 'Conserva el alcance base application_tests; amplía sólo allowed_work_scopes')
    need(isinstance(cfg.allowed_work_scopes,(list,tuple)) and
         all(isinstance(v,str) and v in WORK_SCOPES for v in cfg.allowed_work_scopes) and
         len(set(cfg.allowed_work_scopes))==len(cfg.allowed_work_scopes), 'Alcances autorizados no válidos')
    need(type(cfg.authorization_revision) is int and cfg.authorization_revision>=0 and
         (not cfg.allowed_work_scopes or cfg.authorization_revision>0), 'La ampliación requiere revisión de autorización positiva')
    from dataclasses import replace
    cfg=replace(cfg,allowed_work_scopes=tuple(sorted(cfg.allowed_work_scopes)))
    need(type(cfg.enabled) is bool, 'enabled debe ser booleano'); cadence(cfg.poll_seconds)
    need(isinstance(cfg.baseline_commit,str) and OID.fullmatch(cfg.baseline_commit), 'Falta baseline completo conciliado')
    need(not cfg.stop_path or isinstance(cfg.stop_path,str) and Path(cfg.stop_path).is_absolute(), 'STOP debe ser absoluto')
    for branch in (cfg.branch,cfg.results_branch):
        parse_publication(dict(remote=cfg.remote,remote_url=cfg.remote_url,branch=branch,
                               control_path=cfg.control_path,assignments_dir=cfg.results_dir))
    need(cfg.branch != cfg.results_branch, 'Entrada y resultados deben usar ramas distintas')
    # Same strict URL identity as the existing reader; never put a credential here.
    need(NAME.fullmatch(cfg.remote) and ((cfg.remote_url.startswith('https://') and not any(c in cfg.remote_url for c in '@?#'))
         or re.fullmatch(r'[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+:[A-Za-z0-9_./-]+',cfg.remote_url)
         or cfg.remote_url.startswith('/') and Path(cfg.remote_url).is_dir()), 'Remoto directo existente sin credenciales requerido')
    return cfg


def strict_json(body):
    def unique(pairs):
        result = {}
        for key,value in pairs:
            if key in result: raise ValueError('duplicate key')
            result[key] = value
        return result
    try: return json.loads(body, object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError,UnicodeError): raise BridgeError('ERROR','JSON Git inválido o ambiguo') from None


def requests(body):
    data = strict_json(body)
    need(isinstance(data,dict) and set(data)=={'schema','requests'} and data['schema']==REQUEST_SCHEMA and isinstance(data['requests'],list), 'Manifiesto de encargos incompatible')
    result = {}
    for item in data['requests']:
        need(isinstance(item,dict), 'Encargo Git incompatible')
        if item.get('kind') == 'status_query':
            from .status_diagnosis import validate
            validate(item)
            need(item['request_id'] not in result,'ID de consulta repetido')
            result[item['request_id']]=item;continue
        if item.get('kind') == 'continuation_message':
            from .continuation_messages import valid_sha, message_ok
            need(set(item) == {'request_id','kind','original_request_id','dispatch_id',
                              'expected_observation_sha256','message_text','confirmation'},
                 'Continuación incompatible; no admite permisos, teclas ni respuestas RPC')
            rid = item['request_id']
            need(isinstance(rid,str) and ID.fullmatch(rid) and rid not in result
                 and isinstance(item['original_request_id'],str) and ID.fullmatch(item['original_request_id'])
                 and item['original_request_id'] != rid
                 and isinstance(item['dispatch_id'],str) and re.fullmatch(r'remote-[a-f0-9]{32}',item['dispatch_id'])
                 and valid_sha(item['expected_observation_sha256']) and message_ok(item['message_text'])
                 and item['confirmation'] == 'same_task_authorized_message', 'Mensaje o identidad no válidos')
            result[rid] = item
            continue
        if item.get('kind') == 'clarification_answer':
            from .clarification_manager import QID, SHA, text_ok
            need(set(item) == {'request_id','kind','original_request_id','dispatch_id','question_id',
                              'expected_question_sha256','answer_text','confirmation'},
                 'La respuesta cooperativa sólo admite su identidad, hash y texto factual')
            rid = item['request_id']
            need(isinstance(rid,str) and ID.fullmatch(rid) and rid not in result,
                 'ID de respuesta inválido o repetido')
            need(isinstance(item['original_request_id'],str) and ID.fullmatch(item['original_request_id'])
                 and item['original_request_id'] != rid, 'Solicitud original no válida')
            need(isinstance(item['dispatch_id'],str) and re.fullmatch(r'remote-[a-f0-9]{32}',item['dispatch_id'])
                 and isinstance(item['question_id'],str) and QID.fullmatch(item['question_id'])
                 and isinstance(item['expected_question_sha256'],str) and SHA.fullmatch(item['expected_question_sha256'])
                 and text_ok(item['answer_text']) and item['confirmation'] == 'factual_within_authorized_scope',
                 'Respuesta factual no válida; no admite aprobaciones ni otro encargo')
            result[rid] = item
            continue
        if item.get('kind') == 'result_correction':
            need(set(item) == {'request_id','kind','original_request_id','dispatch_id','expected_result_sha256'},
                 'La corrección sólo admite la identidad y hash del recibo original')
            rid = item['request_id']
            need(isinstance(rid,str) and ID.fullmatch(rid) and rid not in result,
                 'ID de corrección inválido o repetido')
            need(isinstance(item['original_request_id'],str) and ID.fullmatch(item['original_request_id'])
                 and item['original_request_id'] != rid, 'Solicitud original no válida')
            need(isinstance(item['dispatch_id'],str) and re.fullmatch(r'remote-[a-f0-9]{32}',item['dispatch_id'])
                 and isinstance(item['expected_result_sha256'],str)
                 and re.fullmatch(r'[a-f0-9]{64}',item['expected_result_sha256']), 'Identidad o hash de corrección inválidos')
            result[rid] = item
            continue
        fields={'request_id','kind','title','instructions','criteria'}
        if item.get('kind')=='authorized_work':fields.add('work_scopes')
        need(set(item)==fields, 'Encargo Git contiene campos no admitidos')
        rid=item['request_id']
        need(isinstance(rid,str) and ID.fullmatch(rid) and rid not in result, 'ID de encargo inválido o repetido')
        need(item['kind'] in ('application_test','authorized_work'), 'Tipo de encargo Git no admitido')
        if item['kind']=='authorized_work':
            scopes=item['work_scopes']
            need(isinstance(scopes,list) and bool(scopes) and
                 all(isinstance(v,str) and v in WORK_SCOPES for v in scopes) and
                 len(set(scopes))==len(scopes), 'El encargo requiere alcances de trabajo explícitos')
        for key,limit in (('title',500),('instructions',60000)):
            need(isinstance(item[key],str) and item[key].strip() and len(item[key].encode())<=limit, 'Texto de encargo inválido')
        criteria=item['criteria']
        need(isinstance(criteria,list) and 0<len(criteria)<=100 and all(isinstance(v,str) and v.strip() and len(v.encode())<=2000 for v in criteria), 'Criterios no válidos')
        result[rid]=item
    return result


def authorization_policy(cfg):
    return {'revision':cfg.authorization_revision,'allowed_work_scopes':sorted(cfg.allowed_work_scopes)}


FILE_BASIS = 'configured_private_git_channel'

def individual_file_profile(raw):
    """Optional receiver policy pinned to one existing channel/revision; no sender credential."""
    if raw is None:return None
    need(isinstance(raw,dict) and set(raw)=={'channel_fingerprint','authorization_revision'}
         and isinstance(raw['channel_fingerprint'],str) and re.fullmatch(r'[0-9a-f]{64}',raw['channel_fingerprint'])
         and type(raw['authorization_revision']) is int and raw['authorization_revision']>=0,
         'Entrada individual: especifica únicamente la huella y revisión del canal existente')
    return raw.copy()

def file_profile(manager,cfg):
    from .status_diagnosis import independent,pilot
    profile=getattr(manager.cfg,'individual_git_inputs',None)
    return profile if (pilot(cfg) and profile=={'channel_fingerprint':cfg.fingerprint(),'authorization_revision':cfg.authorization_revision}
        and independent(manager,cfg)) else None


def policy_transition(previous,cfg):
    current=authorization_policy(cfg)
    need(current==previous or current['revision']>previous['revision'],
         'La política cambió sin aumentar authorization_revision; conserva la revisión anterior','CONFIG_CHANGED')
    return current


def authorize(cfg,item):
    if item['kind']=='application_test':return
    need(cfg.authorization_revision>0 and set(item['work_scopes'])<=set(cfg.allowed_work_scopes),
         'Encargo retenido: sus alcances no están autorizados por la configuración central','AUTHORIZATION_REQUIRED')


def retained_authorization(item):
    request=item['request']
    if request['kind']=='application_test':return True
    proof=item.get('authorization')
    return bool(isinstance(proof,dict) and type(proof.get('revision')) is int and proof['revision']>0
                and proof.get('request_sha256')==item['sha256']==digest(request)
                and isinstance(proof.get('allowed_work_scopes'),list)
                and all(isinstance(v,str) and v in WORK_SCOPES for v in proof['allowed_work_scopes'])
                and set(request['work_scopes'])<=set(proof['allowed_work_scopes']))


def request_key(cfg,rid):
    # Content and commits are deliberately NOT part of the idempotency key.
    return 'git-'+digest({'channel':cfg.source,'request_id':rid})


def payload(cfg,item):
    instructions=('Encargo de prueba de aplicación recibido por el canal Git autorizado. '
        'No amplía permisos ni autoriza coding, despliegues, administración, nuevos accesos o llamadas a proveedores. '
        'Conserva trabajos ajenos y usa el mecanismo de resultado de este encargo. '
        f"Identidad: {cfg.source}/{item['request_id']}; contenido SHA256 {digest(item)}.\n\n"+item['instructions'])
    if item['kind']=='authorized_work':
        instructions=('Encargo de trabajo autorizado recibido por el puente Git existente. '
            'Alcances habilitados para este encargo: '+', '.join(item['work_scopes'])+'. '
            'Ejecuta sólo el encargo y las correcciones necesarias dentro de esos alcances y de las instrucciones vigentes. '
            'Un despliegue exige que este encargo lo solicite expresamente y declare deployment. '
            'No concede compras, recargas, nuevos accesos, permisos, cambios de seguridad o del entorno base, '
            'operaciones en producción o con dinero real, ni borrados irreversibles. '
            'Conserva trabajos ajenos, concilia efectos inciertos y devuelve el resultado por el mecanismo nativo sin falsear aceptación. '
            f"Identidad: {cfg.source}/{item['request_id']}; contenido SHA256 {digest(item)}.\n\n"+item['instructions'])
    return dict(project_id=cfg.project_id,agent_id=cfg.agent_id,thread_id=cfg.thread_id,
                title=item['title'],instructions=instructions,criteria=item['criteria'],dependencies=[])


class Ledger:
    def __init__(self,channel,cfg):
        self.cfg,self.channel=cfg,channel
        self.directory=channel.common/cfg.state_directory
        marker=channel.common/(cfg.state_directory+'.initialized')
        path=self.directory/'state.json'
        existed=self.directory.exists() or self.directory.is_symlink()
        if existed:
            info=self.directory.lstat()
            need(stat.S_ISDIR(info.st_mode) and info.st_uid==os.getuid() and not info.st_mode&0o077, 'Ledger Git remoto no privado')
            need(marker.is_file() and not marker.is_symlink() and path.exists(), 'Estado Git remoto perdido; no se reinicia','UNCERTAIN')
        else:
            need(not marker.exists() and not marker.is_symlink(),'Estado Git remoto perdido; no se reinicia','UNCERTAIN')
            self.directory.mkdir(mode=0o700)
        if existed:
            raw=private_json(self.directory,'state.json')
            need(isinstance(raw,dict) and set(raw)=={'data','sha256'} and isinstance(raw['data'],dict) and digest(raw['data'])==raw['sha256'], 'Ledger Git remoto corrupto; no se reinicia','UNCERTAIN')
            self.data=raw['data']
            need(self.data.get('schema')==SCHEMA and self.data.get('fingerprint')==cfg.fingerprint(), 'El canal Git remoto cambió; requiere conciliación','CONFIG_CHANGED')
            need(isinstance(self.data.get('requests'),dict) and isinstance(self.data.get('cursor'),str) and OID.fullmatch(self.data['cursor']), 'Ledger Git remoto incompatible','UNCERTAIN')
        else:
            # Baseline explicitly declares this inventory already reconciled.
            initial=self.manifest(cfg.baseline_commit)
            fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,'wb') as stream:
                stream.write((SCHEMA+'\n').encode());stream.flush();os.fsync(stream.fileno())
            self.data={'schema':SCHEMA,'fingerprint':cfg.fingerprint(),'cursor':cfg.baseline_commit,
                       'requests':{rid:{'sha256':digest(item),'baseline':True} for rid,item in initial.items()}}
            self.save()
            fd=os.open(channel.common,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:os.fsync(fd)
            finally:os.close(fd)
        for rid,item in self.data['requests'].items():
            need(isinstance(rid,str) and ID.fullmatch(rid) and isinstance(item,dict)
                 and isinstance(item.get('sha256'),str) and re.fullmatch('[0-9a-f]{64}',item['sha256']),
                 'Entrada retenida incompatible','UNCERTAIN')
            if item.get('baseline'):
                need(set(item)=={'sha256','baseline'} and item['baseline'] is True,'Baseline retenido incompatible','UNCERTAIN')
                continue
            need(isinstance(item.get('request'),dict) and item['request'].get('request_id')==rid
                 and digest(item['request'])==item['sha256']
                 and item.get('admission') in ('retained','admitting','blocked','unconfirmed','queued','observed','correction_recorded','clarification_recorded','continuation_recorded')
                 and (item.get('job_id') is None or isinstance(item['job_id'],str)),
                 'Solicitud retenida incompatible','UNCERTAIN')
            for field in ('input_commit','manifest_blob'):
                need(isinstance(item.get(field),str) and OID.fullmatch(item[field]),'Procedencia retenida incompatible','UNCERTAIN')
            need(isinstance(item.get('manifest_sha256'),str) and re.fullmatch('[0-9a-f]{64}',item['manifest_sha256']),
                 'Huella retenida incompatible','UNCERTAIN')
        from .remote_git_migration import validate_origins
        validate_origins(self.data,cfg)
    def ensure_policy(self):
        previous=self.data.get('authorization_policy',{'revision':0,'allowed_work_scopes':[]})
        current=policy_transition(previous,self.cfg)
        if current!=previous:
            self.data.setdefault('authorization_history',[]).append(previous)
            self.data['authorization_policy']=current;self.save()
    def save(self): write_atomic(self.directory/'state.json',{'data':self.data,'sha256':digest(self.data)})
    def stopped(self):
        path=Path(self.cfg.stop_path) if self.cfg.stop_path else self.directory/'STOP'
        if path.exists() or path.is_symlink():return True
        # The original operator STOP remains authoritative after a transport cut.
        for epoch in self.data.get('source_epochs',[]):
            old=parse_config(epoch['old_configuration'])
            previous=Path(old.stop_path) if old.stop_path else self.channel.common/old.state_directory/'STOP'
            if previous.exists() or previous.is_symlink():return True
        return False
    def manifest(self,commit):
        self.channel.control_digest(commit)  # type/mode/size check before reading
        return requests(self.channel.git('show',commit+':'+self.cfg.control_path))
    def latest_request(self):
        """Read chronological provenance, including ledgers written before this view.

        Canonical JSON sorts request IDs. Neither that order, commit timestamps,
        nor a later reordering of the cumulative manifest proves arrival order.
        The already-reconciled first-parent lineage does; a same-commit batch
        uses its original manifest order. This never migrates or replays work.
        """
        retained={rid:item for rid,item in self.data['requests'].items() if not item.get('baseline')}
        if not retained:return None
        commits={item['input_commit'] for item in retained.values()}
        lineage=self.channel.git('rev-list','--first-parent',self.cfg.baseline_commit+'..'+self.data['cursor']).decode().splitlines()
        commit=next((value for value in lineage if value in commits),None)
        need(commit is not None,'Procedencia del último encargo no disponible','UNCERTAIN')
        files=[rid for rid,item in retained.items() if item.get('work_file') and item['input_commit']==commit]
        if files:
            need(len(files)==1,'Procedencia individual no verificable','UNCERTAIN')
            return files[0]
        original=self.manifest(commit)
        for rid,request in reversed(list(original.items())):
            item=retained.get(rid)
            if item and item['input_commit']==commit:
                need(digest(request)==item['sha256'],'Procedencia del último encargo incompatible','UNCERTAIN')
                return rid
        raise BridgeError('UNCERTAIN','Procedencia del último encargo no disponible')
    def ingest(self,tip):
        self.channel.lineage(self.data['cursor'],tip)
        rows=self.channel.git('rev-list','--first-parent','--reverse','--parents',self.data['cursor']+'..'+tip).decode().splitlines()
        for line in rows:
            parts=line.split(); commit=parts[0]
            need(len(parts)>=2 and parts[1]==self.data['cursor'], 'El linaje coordinador cambió; no se salta el cursor')
            # Git/I/O and object identity failures never advance the cursor.
            manifest_sha=self.channel.control_digest(commit)
            blob=self.channel.git('rev-parse',commit+':'+self.cfg.control_path).decode().strip()
            body=self.channel.git('show',commit+':'+self.cfg.control_path)
            retained=self.data['requests']
            try:
                current=requests(body)
                from .work_git_ingress import ID as file_id
                manifest_entries={rid:old for rid,old in retained.items() if not old.get('work_file')}
                need(not any(file_id.fullmatch(rid) and rid not in manifest_entries for rid in current),
                     'ID reservado para el ingreso individual','CONFLICT')
                need(set(manifest_entries)<=set(current), 'No retires encargos del manifiesto; conserva identidades e historia','CONFLICT')
                for rid,old in manifest_entries.items():
                    need(digest(current[rid])==old['sha256'], 'Mismo ID Git con otro contenido; manifiesto rechazado','CONFLICT')
            except BridgeError as exc:
                # Deterministic whole-manifest rejection is durable and observable.
                # A later correcting commit can proceed without rewriting history.
                self.data.setdefault('rejections',{})[commit]={'manifest_blob':blob,'manifest_sha256':manifest_sha,'reason':str(exc)}
            else:
                for rid,item in current.items():
                    if rid not in retained:
                        retained[rid]={'sha256':digest(item),'input_commit':commit,'manifest_sha256':manifest_sha,
                                       'manifest_blob':blob,'request':item,'job_id':None,'admission':'retained',
                                       'publication':None,'published_sha256':None}
            # Cursor and rejection/admission inventory are one atomic ledger write.
            self.data['cursor']=commit;self.save()


def source_context(cfg,rid):
    return {'channel':cfg.project_id,'fingerprint':cfg.fingerprint(),'request_id':rid}


def correction_original(manager,cfg,ledger,item):
    request = item['request']
    original = ledger.data['requests'].get(request['original_request_id'])
    need(original and not original.get('baseline') and original.get('job_id')
         and original.get('admission') == 'queued'
         and original['request']['kind'] in ('application_test','authorized_work')
         and retained_authorization(original), 'La solicitud original no tiene admisión conservada', 'CONFLICT')
    remote = manager.remotes.queued_remote_job(cfg.machine_id, original['job_id'])
    need(remote is not None and remote['id'] == request['dispatch_id']
         and all(remote['identity'].get(k) == v for k,v in
             dict(machine_id=cfg.machine_id,project_id=cfg.project_id,agent_id=cfg.agent_id,thread_id=cfg.thread_id).items()),
         'La continuación no corresponde al envío original de este canal', 'CONFLICT')
    from .remote_git_migration import retained_config
    primary = manager.db.job(original['job_id'])
    need(primary is not None and json.loads(primary['target_json']).get('source_channel') ==
         source_context(retained_config(cfg,original),request['original_request_id']), 'La ejecución original pertenece a otro canal', 'CONFLICT')
    return original, remote


def admit_correction(manager,cfg,ledger,rid,item):
    original, remote = correction_original(manager,cfg,ledger,item)
    # Freeze the observed revision before transport. Crash reconciliation uses
    # the identical request key/payload, never whichever result happens to be current.
    if 'correction_revision' not in item:
        item['correction_revision'] = remote['revision']
        item['admission'] = 'admitting'
        ledger.save()
    result = manager.remotes.request_result_correction(cfg.machine_id, remote['id'],
        item['correction_revision'], item['request']['expected_result_sha256'], request_key(cfg,rid), cfg.source)
    item['job_id'] = original['job_id']
    item['correction_id'] = result['correction_id']
    item['admission'] = 'correction_recorded'
    item.pop('admission_error',None)
    ledger.save()


def admit_clarification(manager,cfg,ledger,rid,item):
    # Same ownership proof as narrow receipt recovery, but no receipt correction,
    # prompt, new task or dispatch. Current scope must still authorize the owner.
    original, remote = correction_original(manager,cfg,ledger,item)
    authorize(cfg,original['request'])
    from .clarification_manager import retained
    key = request_key(cfg,rid)
    previous = next((a for a in retained(manager.remotes,remote['id']) if a['answer_id']==key),None)
    if previous is None:
        item['clarification_revision'] = remote['revision']
        item['admission'] = 'admitting'
        ledger.save()
    # A crash before ledger linkage must not turn a retained pre-send BLOCKED
    # intent into an automatic retry. Reconciliation of any prior intent is read-only.
    result = previous if previous is not None else manager.remotes.answer_clarification(
        cfg.machine_id,remote['id'],item['clarification_revision'],item['request']['question_id'],
        item['request']['expected_question_sha256'],key,item['request']['answer_text'],cfg.source)
    item['job_id'] = original['job_id']
    item['answer_id'] = result['answer_id']
    item['admission'] = 'clarification_recorded'
    item.pop('admission_error',None)
    ledger.save()


def admit_continuation(manager,cfg,ledger,rid,item):
    original, remote = correction_original(manager,cfg,ledger,item)
    authorize(cfg,original['request'])
    from .continuation_messages import retained
    key = request_key(cfg,rid)
    previous = next((a for a in retained(manager.remotes,remote['id']) if a['message_id']==key),None)
    if previous is None:
        item['continuation_revision'] = remote['revision']
        item['admission'] = 'admitting'
        ledger.save()
    result = previous if previous is not None else manager.remotes.continue_conversation(
        cfg.machine_id,remote['id'],item['continuation_revision'],item['request']['expected_observation_sha256'],
        key,item['request']['message_text'],cfg.source)
    item['job_id'] = original['job_id']
    item['message_id'] = result['message_id']
    item['admission'] = 'continuation_recorded'
    item.pop('admission_error',None)
    ledger.save()


def admit(manager,cfg,ledger,rid,item):
    if item['request']['kind']=='status_query':
        from .status_diagnosis import diagnose
        query=item['request']
        parent=ledger.data['requests'].get(query.get('parent_query_id'),{}).get('observation')
        try: result=diagnose(manager,cfg,ledger,query,parent)
        except (BridgeError,RemoteMachineError):
            result={'schema':'aiorchestrator-status-observation/1','state':'rejected',
                    'request_id':rid,'parent_query_id':query.get('parent_query_id'),
                    'answer':'Consulta no atribuible o no autorizada para este intento.'}
        except Exception:
            result={'schema':'aiorchestrator-status-observation/1','state':'unavailable',
                    'request_id':rid,'answer':'No ha sido posible leer el intento. No demuestra un fallo del agente.'}
        item['observation']=result
        item['admission']='observed'
        ledger.save()
        return
    if item['request']['kind'] == 'continuation_message':
        return admit_continuation(manager,cfg,ledger,rid,item)
    if item['request']['kind'] == 'clarification_answer':
        return admit_clarification(manager,cfg,ledger,rid,item)
    if item['request']['kind'] == 'result_correction':
        return admit_correction(manager,cfg,ledger,rid,item)
    p=payload(cfg,item['request']); by=cfg.source; key=request_key(cfg,rid)
    source=source_context(cfg,rid)
    expected=hashlib.sha256(submission_bytes({'payload':p,'by':by,'source_channel':source})).hexdigest()
    # Read-side reconciliation precedes active-machine checks after a crash.
    existing=manager.db.one('SELECT * FROM jobs WHERE dedup_key=?',('remotequeue:'+cfg.machine_id+':'+key,))
    if existing:
        need(retained_authorization(item),'Autorización retenida incompatible','UNCERTAIN')
        target=json.loads(existing['target_json'])
        need(target.get('submission_sha256')==expected and target.get('source_channel')==source,
             'La identidad Git ya pertenece a otro contenido o canal','CONFLICT')
        item['job_id']=existing['id'];item['admission']='queued';item.pop('admission_error',None);ledger.save();return
    if not manager._enabled(cfg.project_id) or ledger.stopped():return
    if item.get('work_file'):
        from .work_git_ingress import check_current
        need(check_current(manager,cfg,ledger,rid,item),'Orden individual fuera del canal activo o sin lectura conciliada','AUTHORIZATION_REQUIRED')
    authorize(cfg,item['request'])
    if item['request']['kind']=='authorized_work':
        if 'authorization' not in item:
            item['authorization']={**authorization_policy(cfg),'request_sha256':item['sha256']}
        need(retained_authorization(item),'Autorización retenida incompatible','UNCERTAIN')
    item['admission']='admitting';ledger.save()
    result=manager.remotes.enqueue(cfg.machine_id,p,key,by,source_channel=source)
    item['job_id']=result['primary_job_id'];item['admission']='queued';item.pop('admission_error',None);ledger.save()


def receipt(manager,cfg,rid,item):
    from .remote_git_migration import retained_config
    cfg=retained_config(cfg,item)
    out={'schema':RECEIPT_SCHEMA,'channel':cfg.source,'request_id':rid,'request_sha256':item['sha256'],
         'input_commit':item['input_commit'],'manifest_sha256':item['manifest_sha256'],
         'source':{'repository':cfg.remote_url,'branch':cfg.branch,'path':cfg.control_path,
                   'blob':item['manifest_blob'],'channel_fingerprint':cfg.fingerprint(),'scope':cfg.scope},
         'identity':{'machine_id':cfg.machine_id,'project_id':cfg.project_id,'agent_id':cfg.agent_id,'thread_id':cfg.thread_id},
         'job_id':item['job_id'],'admission':item['admission'],'queue_status':None,
         'dispatch_id':None,'transport_status':None,'technical_status':None,'acceptance':'NOT_REVIEWED','receipt_sha256':None,'receipt':None}
    if item.get('work_file'):
        w=item['work_file'];out['source'].update(path=w['intent']['source_path'],transport='individual_work',
            parent_commit=w['intent']['parent_commit'],body_sha256=w['intent']['body_sha256'])
        if w.get('basis')==FILE_BASIS:out['source']['admission_basis']=FILE_BASIS
        elif 'decision_id' in w:out['source']['decision_sha256']=w['decision_id']  # historical receipt bytes only
        out['input_body_sha256']=out.pop('manifest_sha256')
    if item['request']['kind']=='status_query':
        out['request_kind']='status_query'
        out['observation']=item.get('observation')
        return out
    if item['request']['kind'] == 'continuation_message':
        out['request_kind'] = 'continuation_message'
        out['continuation_of'] = {k:item['request'][k] for k in
                                 ('original_request_id','dispatch_id','expected_observation_sha256')}
        if item.get('admission_error'): out['admission_error'] = item['admission_error']
        channel = manager._owners[cfg.project_id][1]
        try:
            original, remote = correction_original(manager,cfg,Ledger(channel,cfg),item)
        except BridgeError:
            if item.get('admission_error'): return out
            raise
        observed = receipt(manager,cfg,item['request']['original_request_id'],original)
        for field in ('job_id','queue_status','task_id','dispatch_id','transport_status','technical_status',
                      'acceptance','receipt_sha256','receipt','integrity','execution','execution_detail','receipt_export','continuation'):
            if field in observed: out[field] = observed[field]
        from .continuation_messages import retained
        try:
            out['continuation_message'] = next((a for a in retained(manager.remotes,remote['id'])
                                               if a['message_id']==request_key(cfg,rid)),None)
        except RemoteMachineError:
            out['continuation_error'] = 'Mensaje retenido ilegible; no se repite'
        return git_receipt_export(out)
    if item['request']['kind'] == 'clarification_answer':
        out['request_kind'] = 'clarification_answer'
        out['answer_to'] = {k:item['request'][k] for k in ('original_request_id','dispatch_id','question_id','expected_question_sha256')}
        if item.get('admission_error'): out['admission_error'] = item['admission_error']
        channel = manager._owners[cfg.project_id][1]
        try:
            original, remote = correction_original(manager,cfg,Ledger(channel,cfg),item)
        except BridgeError:
            if item.get('admission_error'): return out
            raise
        observed = receipt(manager,cfg,item['request']['original_request_id'],original)
        for field in ('job_id','queue_status','task_id','dispatch_id','transport_status','technical_status',
                      'acceptance','receipt_sha256','receipt','integrity','execution','execution_detail','receipt_export','clarification'):
            if field in observed: out[field] = observed[field]
        from .clarification_manager import retained
        try:
            out['clarification_answer'] = next((a for a in retained(manager.remotes,remote['id'])
                                               if a['answer_id']==request_key(cfg,rid)),None)
        except RemoteMachineError:
            out['clarification_error'] = 'Respuesta retenida ilegible; no se repite'
        return git_receipt_export(out)
    if item['request']['kind'] == 'result_correction':
        out['request_kind'] = 'result_correction'
        out['recovery_of'] = {'request_id': item['request']['original_request_id'],
                              'dispatch_id': item['request']['dispatch_id'],
                              'expected_result_sha256': item['request']['expected_result_sha256']}
        if item.get('admission_error'): out['admission_error'] = item['admission_error']
        # This is the same execution, not a newly queued task or an execution ACK.
        channel = manager._owners[cfg.project_id][1]
        try:
            original, remote = correction_original(manager,cfg,Ledger(channel,cfg),item)
        except BridgeError:
            if item.get('admission_error'): return out
            raise
        observed = receipt(manager,cfg,item['request']['original_request_id'],original)
        for field in ('job_id','queue_status','task_id','dispatch_id','transport_status','technical_status',
                      'acceptance','receipt_sha256','receipt','integrity','execution','execution_detail','receipt_export'):
            if field in observed: out[field] = observed[field]
        from .result_correction import retained
        out['result_correction'] = next((v for v in retained(manager.remotes, remote['id'])
                                        if v['correction_id'] == request_key(cfg,rid)), None)
        return git_receipt_export(out)
    if item['request']['kind']=='authorized_work':
        out.update(request_kind='authorized_work',work_scopes=item['request']['work_scopes'],authorization=item.get('authorization'))
        out['source']['scope']='authorized_work'
    if item.get('admission_error'):out['admission_error']=item['admission_error']
    if not item['job_id']:return out
    job=manager.db.job(item['job_id'])
    need(job is not None,'No se conserva el encargo admitido','UNCERTAIN')
    target=json.loads(job['target_json'])
    need(target.get('source_channel')==source_context(cfg,rid),'Encargo de otro canal','CONFLICT')
    out['queue_status']=job['status'];out['task_id']=job['task_id']
    execution=json.loads(job['result_json'] or '{}').get('execution')
    if execution:
        out['execution']=execution
        out['execution_detail']=job['status_detail']
    remote=manager.remotes.queued_remote_job(cfg.machine_id,job['id'])
    if remote is not None:
        need(all(remote['identity'].get(k)==v for k,v in out['identity'].items()) and remote['identity'].get('task_id')==job['task_id'], 'Retorno de otra identidad','CONFLICT')
        out['dispatch_id']=remote['id'];out['transport_status']=remote['status']
        from .result_correction import diagnostic, retained
        correction_diagnostic = diagnostic(remote)
        attempts = retained(manager.remotes,remote['id'])
        if correction_diagnostic: out['result_correction_diagnostic'] = correction_diagnostic
        if attempts: out['result_corrections'] = attempts
        from .clarification_manager import diagnostic as clarification_diagnostic, retained as clarification_retained
        question = clarification_diagnostic(remote)
        try: answers = clarification_retained(manager.remotes,remote['id'])
        except RemoteMachineError:
            answers = []
            out['clarification_error'] = 'Respuesta retenida ilegible; no se repite'
        if question: out['clarification'] = question
        if answers: out['clarification_answers'] = answers
        from .continuation_messages import retained as continuation_retained, diagnostic as continuation_diagnostic
        continuation = continuation_diagnostic((remote.get('result') or {}).get('continuation'))
        if isinstance(continuation,dict): out['continuation'] = continuation
        try:
            messages = continuation_retained(manager.remotes,remote['id'])
            if messages: out['continuation_messages'] = messages
        except RemoteMachineError:
            out['continuation_error'] = 'Mensaje retenido ilegible; no se repite'
        closure=remote.get('closure')
        if closure:
            out['acceptance']=closure['acceptance'];out['integrity']=closure['integrity']
            out['technical_status']=closure['technical_status'] if closure['integrity'] and closure.get('receipt') else None
            out['receipt_sha256']=closure.get('receipt_sha256')
            if closure['integrity']:out['receipt']=closure.get('receipt')
    return git_receipt_export(out)


def publish(manager,cfg,ledger,rid,item,body):
    # Also protect retained publication intents created by an older emitter.
    body = canonical(git_receipt_export(strict_json(body))) + b'\n'
    sha=hashlib.sha256(body).hexdigest()
    if not item.get('publication') and sha==item.get('published_sha256'):return
    pub=manager.git_publisher_factory(cfg.publisher_project());pub.verify()
    tip=pub.tip();pending=item.get('publication')
    if pending:
        retained = strict_json(pending['body'])
        unsafe_pending = git_receipt_export(retained) != retained
        # A successful command is not proof. Reconcile exact immutable bytes.
        if pub.contains(pending['commit'],tip):
            need(pub.blob(tip,pending['path'])==pending['body'].encode(), 'Recibo Git publicado alterado','CONFLICT')
            if unsafe_pending:item.setdefault('publication_history',[]).append({**pending,'disposition':'published_before_redaction'})
            item['published_sha256']=pending['sha256'];item['published_commit']=pending['commit'];item['publication']=None;ledger.save()
        elif tip==pending['parent']:
            if unsafe_pending:
                # Proven not published, branch still at the original parent.
                # Abandon only this unexposed intent; never push unsafe bytes.
                item.setdefault('publication_history',[]).append({**pending,'disposition':'superseded_before_push'})
                item['publication']=None;ledger.save()
            else:
                pub.publish(pending['commit'])
                observed=pub.tip()
                need(pub.contains(pending['commit'],observed) and pub.blob(observed,pending['path'])==pending['body'].encode(), 'Publicación Git todavía no acreditada','UNCERTAIN')
                item['published_sha256']=pending['sha256'];item['published_commit']=pending['commit'];item['publication']=None;ledger.save()
        else:
            need(pub.contains(pending['parent'],tip),'Rama de resultados divergente','CONFLICT')
            need(pub.blob(tip,pending['path'],optional=True) is None,'Recibo existente sin publicación conciliada','CONFLICT')
            if unsafe_pending:item.setdefault('publication_history',[]).append({**pending,'disposition':'superseded_before_push'})
            item['publication']=None;ledger.save()  # known rejected concurrent FF; rebuild preserving new tip
        if item.get('publication'):return
    sha=hashlib.sha256(body).hexdigest()
    if sha==item.get('published_sha256'):return
    tip=pub.tip()
    index_bytes=pub.blob(tip,cfg.results_dir+'/index.json',optional=True)
    index=strict_json(index_bytes) if index_bytes is not None else {'schema':INDEX_SCHEMA,'channel':cfg.source,'receipts':{}}
    need(isinstance(index,dict) and set(index)=={'schema','channel','receipts'} and index['schema']==INDEX_SCHEMA and index['channel']==cfg.source and isinstance(index['receipts'],dict),'Índice de resultados incompatible','CONFLICT')
    path=cfg.results_dir+'/'+rid+'/'+sha+'.json'
    existing=pub.blob(tip,path,optional=True)
    need(existing is None or existing==body,'Identidad inmutable de recibo en conflicto','CONFLICT')
    index['receipts'][rid]={'sha256':sha,'path':path,'request_sha256':item['sha256']}
    index_body=canonical(index)+b'\n'
    commit=pub.build(tip,path,body,index_body)
    item['publication']={'commit':commit,'parent':tip,'path':path,'sha256':sha,'body':body.decode()};ledger.save()
    pub.publish(commit)
    observed=pub.tip()
    need(pub.contains(commit,observed) and pub.blob(observed,path)==body,'Publicación Git todavía no acreditada','UNCERTAIN')
    item['published_sha256']=sha;item['published_commit']=commit;item['publication']=None;ledger.save()


def poll(manager,cfg):
    pid=cfg.project_id
    if pid not in manager._owners:
        channel=manager.channel_factory(cfg.project,cfg)
        if not manager._enabled(pid) and not (channel.common/cfg.state_directory).exists():
            manager._status(pid,'DISABLED');return  # disabled configuration alone does no network I/O
        owner=Ownership(channel.common,cfg)
        try:
            channel.verify()
            if not (channel.common/cfg.state_directory).exists():channel.snapshot()  # fetch baseline objects
            ledger=Ledger(channel,cfg)
        except BaseException:owner.close();raise
        manager._owners[pid]=(owner,channel,ledger)
    owner,channel,_=manager._owners[pid];owner.verify()
    ledger=Ledger(channel,cfg);manager._owners[pid]=(owner,channel,ledger)
    errors=[];source_ok=True;policy_ok=True
    try:ledger.ensure_policy()
    except BridgeError as exc:
        # A malformed operator policy blocks new work, not passive publication
        # or completion of a dispatch whose original authorization is retained.
        errors.append(str(exc));source_ok=False;policy_ok=False
    admission_enabled=manager._enabled(pid) and not ledger.stopped()
    if admission_enabled and policy_ok:
        try:
            tip,_=channel.snapshot();ledger.ingest(tip)
            manager._status(pid,'WAITING',last_contact=manager.clock(),cursor=ledger.data['cursor'],failures=0)
        except Exception as exc:
            source_ok=False
            errors.append(str(exc) if isinstance(exc,BridgeError) else 'No se pudo leer la entrada Git')
    if source_ok and admission_enabled and policy_ok:
        from .work_git_ingress import tick as scan_individual_work
        try:scan_individual_work(manager,cfg,ledger)
        except Exception:errors.append('Entrada individual pendiente de conciliación; se conserva su cursor')
    # Pause/STOP blocks admission and queued dispatch, not passive results of work already admitted.
    summaries={}
    # Ordinary work keeps its original order and runs before optional observation.
    # Resolve same-batch parent chains from provenance, never dictionary/ID order.
    entries=ledger.data['requests']
    def order(entry):
        rid,item=entry
        if item.get('request',{}).get('kind')!='status_query':return (0,0)
        parent=item['request'].get('parent_query_id');seen={rid};depth=0
        while parent and parent not in seen and depth<64:
            seen.add(parent);depth+=1
            parent=entries.get(parent,{}).get('request',{}).get('parent_query_id')
        return (1,depth)
    for rid,item in sorted(entries.items(),key=order):
        if item.get('baseline'):continue
        if not item.get('job_id') and item.get('admission')!='observed' and source_ok and admission_enabled:
            try:admit(manager,cfg,ledger,rid,item)
            except Exception as exc:
                item['admission_error']=(str(exc) if isinstance(exc,(BridgeError,RemoteMachineError)) else 'Admisión no acreditada; se conciliará por la misma identidad')
                item['admission']='blocked' if (isinstance(exc,RemoteMachineError) and exc.code in ('paused','unauthorized','invalid','not_found') or isinstance(exc,BridgeError) and exc.status=='AUTHORIZATION_REQUIRED') else 'unconfirmed'
                ledger.save()
        if item.get('admission_error'):errors.append(item['admission_error'])
        try:
            if item.get('work_file') and not item.get('job_id'):
                continue  # reception requires a job, never an unconfirmed admission
            if item['request']['kind']=='status_query':
                from .status_diagnosis import independent
                if item.get('admission')!='observed':continue
                if not independent(manager,cfg):
                    errors.append('Consulta no publicada: la rama activa un notificador CONTROL');continue
            result=receipt(manager,cfg,rid,item)
            summaries[rid]={key:result.get(key) for key in ('queue_status','technical_status','acceptance')}
            execution=result.get('execution')
            summaries[rid]['turn_released']=execution.get('turn_released') if isinstance(execution,dict) else None
            publish(manager,cfg,ledger,rid,item,canonical(result)+b'\n')
        except Exception as exc:
            errors.append(str(exc) if isinstance(exc,BridgeError) else 'Retorno Git pendiente; intención conservada')
    if source_ok and admission_enabled and policy_ok:
        # Independent observation cursor inside the same owned ledger; optional I/O
        # failures cannot delay/reject ordinary admission or overwrite its cursor.
        from .status_git_ingress import tick as tick_observations
        tick_observations(manager,cfg,ledger)
    rejected=ledger.data.get('rejections',{})
    if rejected:
        channel_item=ledger.data.setdefault('channel_publication',{'sha256':None,'publication':None,'published_sha256':None})
        diagnostic={'schema':'aiorchestrator-git-channel/1','channel':cfg.source,'channel_fingerprint':cfg.fingerprint(),
                    'repository':cfg.remote_url,'branch':cfg.branch,'path':cfg.control_path,
                    'cursor':ledger.data['cursor'],'rejections':rejected}
        try:publish(manager,cfg,ledger,'_channel',channel_item,canonical(diagnostic)+b'\n')
        except Exception:errors.append('Publicación del diagnóstico de entrada pendiente')
        if ledger.data['cursor'] in rejected:errors.append(rejected[ledger.data['cursor']]['reason'])
    try:
        rid=ledger.latest_request()
        item=ledger.data['requests'][rid] if rid is not None else None
        last=(dict(id=rid,status=item['admission'],job_id=item.get('job_id'),
                   published_commit=item.get('published_commit'),**summaries.get(rid,{})) if item else None)
    except Exception:
        # A read-only summary must not stop admission or passive result delivery,
        # nor retain a previous request as if it were still the newest one.
        last={'summary_error':'No se pudo determinar el último encargo Git; consulta los trabajos y retornos de la máquina.'}
    if last is not None:last['rejected_manifests']=len(rejected)
    state='GIT_SOURCE_UNCERTAIN' if not source_ok else 'GIT_RETURN_PENDING' if errors else 'GIT_QUEUE_OBSERVED' if admission_enabled else 'GIT_ADMISSION_PAUSED'
    manager._status(pid,state,'; '.join(dict.fromkeys(errors)) if errors else None,
                    cursor=ledger.data['cursor'],last_event_json=json.dumps(last) if last else None)
