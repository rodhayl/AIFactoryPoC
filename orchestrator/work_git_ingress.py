"""Immutable operational files on the existing authorized private channel.

Only the normal queue/dispatcher performs work. The receiver records channel
provenance, not who or which model used the external writing tool.
"""
from pathlib import PurePosixPath
import hashlib
import re
from .bridge_manager import BridgeError, OID, canonical, digest, need
from .remote_git import requests, REQUEST_SCHEMA, strict_json, file_profile, FILE_BASIS

ID=re.compile(r'work-[a-f0-9]{32}')
MAX=262144


def directory(cfg):
    return (PurePosixPath(cfg.control_path).parent / 'work-requests').as_posix()


def build_intent(cfg,rid,request_sha,body_sha,path,parent,commit,blob,work_scopes):
    return {'operation':'create_individual_work','repository':cfg.remote_url,'channel_fingerprint':cfg.fingerprint(),
        'project':cfg.project_id,'machine':cfg.machine_id,'agent':cfg.agent_id,'thread':cfg.thread_id,
        'authorization_revision':cfg.authorization_revision,'work_scopes':work_scopes,
        'source_branch':cfg.branch,'source_path':path,'parent_commit':parent,'commit':commit,'blob':blob,
        'request_id':rid,'body_sha256':body_sha,'request_sha256':request_sha}


def check_current(manager,cfg,ledger,rid,item):
    proof=item.get('work_file',{})
    if not proof:return not ID.fullmatch(rid)
    intent=proof['intent']; req=item['request']
    scan=ledger.data.get('work_scan') or {}
    profile=file_profile(manager,cfg)
    return (profile is not None and proof.get('basis')==FILE_BASIS and not proof.get('conflict')
        and proof.get('epoch')==scan.get('epoch') and scan.get('commit')==ledger.data['cursor']
        and scan.get('binding')==digest([FILE_BASIS,profile])
        and intent==build_intent(cfg,rid,digest(req),item['manifest_sha256'],directory(cfg)+'/'+rid+'.json',
                        intent['parent_commit'],item['input_commit'],item['manifest_blob'],req['work_scopes']))


def inspect(manager,cfg,ledger,parts):
    tree=ledger.channel;commit,parent=parts[:2];target=directory(cfg)
    args=('diff-tree','--no-commit-id','--no-renames','-r','--name-status','-z',parent,commit,'--')
    changed=tree.git(*args,target)
    if not changed:return
    changes=changed.rstrip(b'\0').split(b'\0')
    records=ledger.data['requests']
    for code,name in zip(changes[::2],changes[1::2]):
        m=re.fullmatch(re.escape(target)+r'/(work-[a-f0-9]{32})\.json',name.decode('ascii','replace'))
        if m and code!=b'A' and records.get(m[1],{}).get('work_file'):
            records[m[1]]['work_file'].setdefault('conflict',commit)
    if commit in ledger.data.get('rejections',{}) or len(parts)!=2 or len(changes)!=2 or changes[0]!=b'A' or changed!=tree.git(*args):return
    path=changes[1].decode('ascii','replace')
    m=re.fullmatch(re.escape(target)+r'/(work-[a-f0-9]{32})\.json',path)
    if not m or m[1] in records:return
    rid=m[1]
    if tree.git('log','-1','--format=%H',parent,'--',path).strip():return  # deleted path cannot be recycled
    meta,_,leaf=tree.git('ls-tree','-z',commit,'--',path).partition(b'\t')
    p=meta.split()
    if leaf!=changes[1]+b'\0' or len(p)!=3 or p[:2]!=[b'100644',b'blob']:return
    blob=p[2].decode('ascii');need(OID.fullmatch(blob),'Blob operativo ilegible')
    size=int(tree.git('cat-file','-s',blob))
    if not 0<size<=MAX:return
    body=tree.git('cat-file','blob',blob)
    need(len(body)==size,'Blob operativo incompleto')
    try:
        req=strict_json(body)
        if not isinstance(req,dict) or req.get('kind')!='authorized_work' or req.get('request_id')!=rid:return
        requests(canonical({'schema':REQUEST_SCHEMA,'requests':[req]}))
    except (BridgeError,ValueError,TypeError):return
    from .remote_git import authorize
    try:authorize(cfg,req)
    except BridgeError:return
    reqsha=digest(req);bodysha=hashlib.sha256(body).hexdigest()
    intent=build_intent(cfg,rid,reqsha,bodysha,path,parent,commit,blob,req['work_scopes'])
    # The sender must also reconcile manual assignments and external refusals;
    # a content hash can prevent literal duplicates, not judge paraphrases.
    semantic=lambda r:{k:v for k,v in r.items() if k!='request_id'}
    if any(semantic(r['request'])==semantic(req) for r in records.values() if r.get('request')):return
    if any(semantic(r)==semantic(req) for r in ledger.manifest(parent).values()):return
    records[rid]={'sha256':reqsha,'input_commit':commit,'manifest_sha256':bodysha,'manifest_blob':blob,
        'request':req,'job_id':None,'admission':'retained','publication':None,'published_sha256':None,
        'work_file':{'intent':intent,'basis':FILE_BASIS,'epoch':ledger.data['work_scan']['epoch']}}


def tick(manager,cfg,ledger):
    """First enabled poll anchors at HEAD. No old requests, independent cursor and no work on partial read."""
    profile=file_profile(manager,cfg);epoch=digest([FILE_BASIS,profile]) if profile else None
    tip=ledger.data['cursor'];scan=ledger.data.get('work_scan')
    if not epoch:
        if scan is not None:ledger.data.pop('work_scan');ledger.save()
        return
    if not scan or scan.get('binding')!=epoch:
        generation=ledger.data.get('work_generation',0)+1
        ledger.data['work_generation']=generation
        ledger.data['work_scan']={'binding':epoch,'commit':tip,'epoch':generation};ledger.save();return
    at=scan['commit']
    if at==tip:return
    ledger.channel.lineage(at,tip)
    rows=ledger.channel.git('rev-list','--first-parent','--reverse','--parents',at+'..'+tip).decode().splitlines()
    for line in rows[:32]:
        p=line.split();need(len(p)>=2 and p[1]==scan['commit'],'Linaje operativo no verificable')
        inspect(manager,cfg,ledger,p);scan['commit']=p[0];ledger.save()


def verify_return(cfg, *, path, commit, parent_commit, blob, input_bytes, index_bytes, receipt_bytes, historical=False):
    """Correlate actual Git readbacks; no network, ACK, synthetic acceptance or dispatch."""
    from .remote_git import INDEX_SCHEMA, RECEIPT_SCHEMA
    req=strict_json(input_bytes)
    need(isinstance(req,dict) and isinstance(req.get('request_id'),str) and ID.fullmatch(req['request_id'])
         and req.get('kind')=='authorized_work','Solicitud individual no válida')
    requests(canonical({'schema':REQUEST_SCHEMA,'requests':[req]}))
    rid=req['request_id']
    need(path==directory(cfg)+'/'+rid+'.json' and OID.fullmatch(commit) and OID.fullmatch(parent_commit) and OID.fullmatch(blob)
         and hashlib.new('sha1' if len(blob)==40 else 'sha256',b'blob '+str(len(input_bytes)).encode()+b'\0'+input_bytes).hexdigest()==blob,
         'Ruta o bytes de entrada distintos')
    r=strict_json(receipt_bytes);ix=strict_json(index_bytes);sha=hashlib.sha256(receipt_bytes).hexdigest()
    expected={'sha256':sha,'path':cfg.results_dir+'/'+rid+'/'+sha+'.json','request_sha256':digest(req)}
    need(isinstance(ix,dict) and ix.get('schema')==INDEX_SCHEMA and ix.get('channel')==cfg.source and
         isinstance(ix.get('receipts'),dict) and ix['receipts'].get(rid)==expected,'Índice no corresponde al recibo')
    need(isinstance(r,dict) and isinstance(r.get('source'),dict),'Recibo operativo ilegible')
    source=r['source'];body=hashlib.sha256(input_bytes).hexdigest()
    need(r.get('schema')==RECEIPT_SCHEMA and r.get('request_kind')=='authorized_work' and r.get('channel')==cfg.source
         and r.get('request_sha256')==digest(req) and r.get('request_id')==rid and r.get('input_commit')==commit
         and r.get('input_body_sha256')==body and r.get('work_scopes')==req['work_scopes']
         and source.get('scope')=='authorized_work' and source.get('channel_fingerprint')==cfg.fingerprint()
         and source.get('repository')==cfg.remote_url and source.get('branch')==cfg.branch and source.get('path')==path
         and source.get('parent_commit')==parent_commit and source.get('blob')==blob and source.get('body_sha256')==body and source.get('transport')=='individual_work'
         and (source.get('admission_basis')==FILE_BASIS or historical is True and 'admission_basis' not in source)
         and r.get('identity')=={'machine_id':cfg.machine_id,'project_id':cfg.project_id,'agent_id':cfg.agent_id,'thread_id':cfg.thread_id}
         and r.get('admission')=='queued' and isinstance(r.get('job_id'),str) and r['job_id'],
         'No hay recepción atribuible de este encargo')
    return r
