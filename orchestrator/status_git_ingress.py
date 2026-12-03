"""Immutable, observation-only Git input. No work dispatcher or sender.
Authorization is the existing private channel, not a model identity claim.
"""
from pathlib import PurePosixPath
import hashlib
import re

from .bridge_manager import BridgeError, canonical, digest, need, OID
from . import status_diagnosis as sd
from .remote_git import file_profile,FILE_BASIS

QUERY_ID = re.compile(r'obs-[a-f0-9]{32}')
PREFIX = '_status-'  # impossible in ordinary Git request IDs
RECEIPT_SCHEMA = 'aiorchestrator-git-observation-receipt/1'
LIMIT = 4096

def directory(cfg):
    return (PurePosixPath(cfg.control_path).parent / 'status-queries').as_posix()

def admission(manager,cfg):
    return file_profile(manager,cfg) is not None and sd.mode(manager,cfg) in ('facts','gemma')

def validate_query(req):
    need(isinstance(req,dict) and req.get('kind')=='status_query','Sólo se admiten observaciones')
    sd.validate(req)
    need(QUERY_ID.fullmatch(req['request_id']),'Identidad de archivo no válida')
    if 'parent_query_id' in req:need(QUERY_ID.fullmatch(req['parent_query_id']),'Padre ajeno a esta entrada')

def inspect_commit(manager,cfg,ledger,parent,commit,*,allow_new=True):
    """Retain only new, single-file, FF observations; same atomic first-parent cursor."""
    from .remote_git import strict_json
    if not admission(manager,cfg):return
    tree=ledger.channel
    target=directory(cfg)
    # Most commits aren't observations. No historical scan at enablement, no checkout.
    ls=tree.git('diff-tree','--no-commit-id','--no-renames','-r','--name-status','-z',parent,commit,'--',target)
    if not ls:return
    # Preserve accepted records even if a later commit rewrites/removes this path:
    # a Git filename is not a mutable SQL row or a second invocation.
    changed=ls.split(b'\0')
    records=ledger.data.get('passive_observations',{})
    for code,name in zip(changed[0::2],changed[1::2]):
        filename=name.decode('ascii',errors='replace')
        hit=re.fullmatch(re.escape(target)+r'/(obs-[a-f0-9]{32})\.json',filename)
        if hit and code!=b'A' and hit[1] in records:
            # Quarantine only this observation; never revoke/replace its historical reply.
            records[hit[1]].setdefault('input_conflict',commit)
    if commit in ledger.data.get('rejections',{}) or not allow_new or len(changed)!=3 or changed[0]!=b'A' or changed[-1]!=b'':return
    path=changed[1].decode('ascii',errors='replace')
    m=re.fullmatch(re.escape(target)+r'/(obs-[a-f0-9]{32})\.json',path)
    if not m:return
    rid=m[1]
    if rid in ledger.data.get('passive_observations',{}) or tree.git('log','-1','--format=%H',parent,'--',path).strip():return
    # A commit changing anything else (including requests.json or settings) is not
    # an observation commit. The ordinary channel independently applies its own rules.
    if tree.git('diff-tree','--no-commit-id','--no-renames','-r','--name-status','-z',parent,commit,'--')!=ls:return
    entry=tree.git('ls-tree','-z',commit,'--',path)
    meta,sep,leaf=entry.partition(b'\t')
    parts=meta.split()
    if not sep or leaf!=changed[1]+b'\0' or len(parts)!=3 or parts[:2]!=[b'100644',b'blob']:return
    blob=parts[2].decode('ascii');need(OID.fullmatch(blob),'Blob de observación no válido')
    size=int(tree.git('cat-file','-s',blob))
    if not 0<size<=LIMIT:return
    data=tree.git('cat-file','blob',blob)
    if len(data)!=size:return
    try:
        req=strict_json(data)
        validate_query(req)
        need(req['request_id']==rid,'Nombre distinto de la consulta')
    except (BridgeError,TypeError,ValueError,UnicodeError):return
    proof={'operation':'passive_status_query','channel_fingerprint':cfg.fingerprint(),
           'source_branch':cfg.branch,'source_path':path,'commit':commit,'parent_commit':parent,'blob':blob,
           'request_id':rid,'body_sha256':hashlib.sha256(data).hexdigest(),'request_sha256':digest(req)}
    proof['admission_basis']=FILE_BASIS
    records=ledger.data.setdefault('passive_observations',{})
    records[rid]={'ordinal':len(records)+1,'request':req,'sha256':digest(req),
        'proof':proof,'generation':ledger.data['passive_cursor']['generation'],'state':'retained','observation':None,'publication':None,'published_sha256':None}

def process(manager,cfg,ledger):
    from .remote_git import publish
    from .remote_machines import RemoteMachineError
    if not admission(manager,cfg) or ledger.stopped() or not manager._enabled(cfg.project_id):return
    generation=ledger.data['passive_cursor']['generation']
    records=ledger.data.get('passive_observations',{})
    # Older pending publication must reconcile before a child can claim a parent.
    # Budget optional work per tick; the ordinary queue and its receipts run first.
    budget=1 if sd.mode(manager,cfg)=='gemma' else 4
    errors=[]
    for rid,entry in sorted(records.items(),key=lambda row:row[1]['ordinal']):
        if budget<=0:break
        if entry.get('input_conflict') or (entry.get('published_sha256') and not entry.get('publication')):continue
        req=entry['request'];proof=entry['proof']
        if proof.get('admission_basis')!=FILE_BASIS or entry.get('generation')!=generation:continue
        if req.get('parent_query_id'):
            parent=records.get(req['parent_query_id'])
            # Parent waiting for publication: reconcile it first, never treat it as a new root.
            parent=parent if parent and not parent.get('input_conflict') and parent['ordinal']<entry['ordinal'] and parent.get('generation')==generation and parent['proof'].get('admission_basis')==FILE_BASIS else None
            if parent and not parent.get('published_sha256'):continue
            parent_result=parent.get('observation') if parent else None
        else:parent_result=None
        budget-=1
        try:
            validate_query(req)
            need(entry['sha256']==proof['request_sha256']==digest(req) and req['request_id']==rid==proof['request_id']
                 and proof['channel_fingerprint']==cfg.fingerprint() and proof['source_path']==directory(cfg)+'/'+rid+'.json','Origen de observación incompatible')
            if entry['observation'] is None:
                try:
                    observation=sd.diagnose(manager,cfg,ledger,req,parent_result)
                except (BridgeError,RemoteMachineError):
                    observation={'schema':'aiorchestrator-status-observation/1','state':'rejected','request_id':rid,
                                 'answer':'Sin atribución o autorización para el encargo, padre o intento solicitado.'}
                except Exception:
                    observation={'schema':'aiorchestrator-status-observation/1','state':'unavailable','request_id':rid,
                                 'answer':'No se pudo observar el intento; no demuestra un fallo del agente.'}
                entry['observation']=observation;entry['state']='observed';ledger.save()
            payload={'schema':RECEIPT_SCHEMA,'channel':cfg.source,'request_id':rid,'request_kind':'status_query',
                     'original_request_id':req['original_request_id'],'parent_query_id':req.get('parent_query_id'),
                     'source':proof,'observation':entry['observation'],'job_id':None,'receipt':None,'acceptance':'NOT_REVIEWED'}
            if not admission(manager,cfg) or ledger.stopped() or not manager._enabled(cfg.project_id):continue
            publish(manager,cfg,ledger,PREFIX+rid,entry,canonical(payload)+b'\n')
        except Exception:
            errors.append('Queda pendiente una observación pasiva; se conserva la misma identidad')
    return errors

def tick(manager,cfg,ledger):
    """Only following a successful primary poll. First enable establishes a baseline."""
    def report(value):
        if ledger.data.get('passive_problem')!=value:
            if value:ledger.data['passive_problem']=value
            else:ledger.data.pop('passive_problem',None)
            ledger.save()
    try:
        tip=ledger.data['cursor']
        if not admission(manager,cfg):
            if ledger.data.pop('passive_cursor',None) is not None:ledger.save()
            return
        epoch_row=manager.db.one('SELECT value FROM settings WHERE key=?',('status-git-epoch:'+cfg.fingerprint(),))
        epoch=digest([FILE_BASIS,file_profile(manager,cfg),epoch_row['value'] if epoch_row else 'initial'])
        scan=ledger.data.get('passive_cursor')
        if not scan or scan['epoch']!=epoch:
            generation=ledger.data.get('passive_generation',0)+1;ledger.data['passive_generation']=generation
            ledger.data['passive_cursor']={'commit':tip,'epoch':epoch,'generation':generation};ledger.save();report(None);return
        at=scan['commit'];ledger.channel.lineage(at,tip)
        if at!=tip:
            rows=ledger.channel.git('rev-list','--first-parent','--reverse','--parents',at+'..'+tip).decode().splitlines()
            for row in rows[:32]:
                parts=row.split();need(len(parts)>=2 and parts[1]==scan['commit'],'Linaje de observación no verificable')
                # A merge cannot introduce an authorized new observation, but quarantine
                # retained files any merge modifies relative to its first parent.
                inspect_commit(manager,cfg,ledger,parts[1],parts[0],allow_new=len(parts)==2)
                scan['commit']=parts[0];ledger.save()
        if scan['commit']!=tip:
            return  # see any id rewrites/deletions at the current tip before disclosure
        pending=process(manager,cfg,ledger)
        report('Retorno de observación pendiente de conciliación' if pending else None)
    except Exception:
        # Keep the read cursor, frozen observation and existing publication intent.
        report('Lectura de observación no conciliada; los encargos ordinarios no cambian')

def verify_reply(cfg,req,index_bytes,receipt_bytes,*,input_commit,input_parent,input_blob,input_bytes,verified_parent=None):
    """Reader-side proof against a freshly read index and immutable source/return bytes.

    Caller obtains both refs from the authorized repository and checks first-parent
    ancestry. This function neither accesses Git nor publishes an acknowledgement.
    """
    from .remote_git import strict_json,INDEX_SCHEMA
    need(all(isinstance(b,bytes) for b in (index_bytes,receipt_bytes,input_bytes)) and 0<len(input_bytes)<=LIMIT,'Bytes de verificación inválidos')
    validate_query(req);rid=req['request_id'];encoded=digest(req)
    got=hashlib.sha256(receipt_bytes).hexdigest()
    index=strict_json(index_bytes);reply=strict_json(receipt_bytes)
    need(isinstance(reply,dict) and isinstance(reply.get('source'),dict),'Recibo de observación incompatible')
    need(isinstance(index,dict) and index.get('schema')==INDEX_SCHEMA and index.get('channel')==cfg.source
         and isinstance(index.get('receipts'),dict),'Índice de observaciones no atribuible')
    need(index['receipts'].get(PREFIX+rid)=={'path':cfg.results_dir+'/'+PREFIX+rid+'/'+got+'.json',
         'sha256':got,'request_sha256':encoded},'La entrada del índice no verifica estos bytes')
    need(all(isinstance(v,str) and OID.fullmatch(v) for v in (input_commit,input_parent,input_blob)) and
         hashlib.new('sha256' if len(input_blob)==64 else 'sha1', b'blob '+str(len(input_bytes)).encode()+b'\0'+input_bytes).hexdigest()==input_blob and
         strict_json(input_bytes)==req,'Bytes o blob de entrada no verificables')
    src=reply.get('source') or {}
    need(reply.get('schema')==RECEIPT_SCHEMA and reply.get('channel')==cfg.source and reply.get('request_kind')=='status_query'
         and reply.get('request_id')==rid and reply.get('original_request_id')==req['original_request_id']
         and reply.get('parent_query_id')==req.get('parent_query_id') and reply.get('acceptance')=='NOT_REVIEWED'
         and 'job_id' in reply and reply['job_id'] is None and 'receipt' in reply and reply['receipt'] is None
         and src.get('source_path')==directory(cfg)+'/'+rid+'.json' and src.get('source_branch')==cfg.branch
         and src.get('admission_basis',FILE_BASIS)==FILE_BASIS  # older read-only receipts have no basis field
         and src.get('request_id')==rid and src.get('channel_fingerprint')==cfg.fingerprint()
         and src.get('operation')=='passive_status_query' and src.get('commit')==input_commit
         and src.get('parent_commit')==input_parent and src.get('blob')==input_blob
         and src.get('body_sha256')==hashlib.sha256(input_bytes).hexdigest() and src.get('request_sha256')==encoded,
         'El recibo no corresponde a la observación y fuente solicitadas')
    obs=reply.get('observation')
    need(isinstance(obs,dict) and obs.get('request_id')==rid and obs.get('schema')=='aiorchestrator-status-observation/1',
         'Respuesta local no atribuible')
    if obs.get('state') not in ('unavailable','rejected'):
        ident=obs.get('identity') or {}
        need(ident.get('channel')==cfg.fingerprint() and ident.get('original_request_id')==req['original_request_id']
             and ('dispatch_id' not in req or ident.get('dispatch_id')==req['dispatch_id'])
             and obs.get('parent_query_id')==req.get('parent_query_id'),'El diagnóstico pertenece a otro intento')
        if req.get('parent_query_id'):
            need(isinstance(verified_parent,dict) and verified_parent.get('request_id')==req['parent_query_id']
                 and verified_parent.get('identity')==ident and verified_parent.get('state') not in ('direct','unavailable','rejected')
                 and obs.get('root_query_id')==verified_parent.get('root_query_id')
                 and (not verified_parent.get('turn_id') or not obs.get('turn_id') or verified_parent['turn_id']==obs['turn_id']),
                 'Falta el padre verificado del mismo diagnóstico')
        else:need(obs.get('root_query_id')==rid,'Raíz de la observación distinta de la solicitud')
    return obs
