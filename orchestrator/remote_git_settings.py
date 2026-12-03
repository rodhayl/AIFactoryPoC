"""GUI configuration for private remote Git channels; no secrets or installation."""
from dataclasses import asdict, replace
import json
import re
import threading

from .bridge_manager import BridgeError, need, digest
from .remote_git import parse_config

PREFIX='remote_git_config:'


def saved(db):
    result={}
    for row in db.rows('SELECT key,value FROM settings WHERE key LIKE ?',(PREFIX+'%',)):
        raw=json.loads(row['value']);cfg=parse_config(raw)
        need(row['key']==PREFIX+cfg.project_id,'Identidad de configuración Git incompatible')
        result[cfg.project_id]=cfg
    return result


def save(manager,raw,revision,key,by):
    need(isinstance(key,str) and re.fullmatch(r'[A-Za-z0-9_-]{16,128}',key),'Falta identidad de formulario Git')
    cfg=replace(parse_config(raw),enabled=False)
    pid=cfg.project_id
    need(pid not in manager.cfg.bridges,'No se sustituye un canal Trading/local desde este formulario')
    content=asdict(cfg);signature=digest({'config':content,'revision':str(revision),'by':by})
    receipt_key='remote_git_config_request:'+key
    with manager._mutex:
        lock=manager._locks.setdefault(pid,threading.RLock())
    with lock:
        try:
            with manager.db.tx() as c:
                prior=c.execute('SELECT value FROM settings WHERE key=?',(receipt_key,)).fetchone()
                if prior:
                    receipt=json.loads(prior[0]);need(receipt['sha256']==signature,'Formulario Git ya usado para otro cambio','STALE')
                    return receipt['result']
                old=c.execute('SELECT * FROM managed_bridges WHERE project_id=?',(pid,)).fetchone()
                need((old is None and str(revision)=='0') or old is not None and str(old['revision'])==str(revision),'El canal cambió; recarga antes de guardar','STALE')
                if old:
                    previous=manager.remote_channels.get(pid)
                    if previous:
                        from .remote_git import authorization_policy,policy_transition
                        policy_transition(authorization_policy(previous),cfg)
                    need(not old['enabled'],'Pausa primero la admisión del canal')
                    if old['fingerprint']!=cfg.fingerprint():
                        for job in c.execute('SELECT status,target_json FROM jobs'):
                            target=json.loads(job['target_json'] or '{}')
                            if (target.get('source_channel') or {}).get('channel')==pid:
                                need(job['status'] in ('succeeded','failed','cancelled'),'Hay trabajo Git abierto; concilia su resultado antes de cambiar identidad')
                        previous=manager.remote_channels.get(pid)
                        if previous:
                            from .remote_git import Ledger,receipt,canonical
                            from .bridge_manager import GitChannel
                            import hashlib
                            transport=GitChannel(previous.project,previous)
                            if (transport.common/previous.state_directory).exists():
                                ledger=Ledger(transport,previous)
                                for rid,item in ledger.data['requests'].items():
                                    if item.get('baseline'):continue
                                    current=hashlib.sha256(canonical(receipt(manager,previous,rid,item))+b'\n').hexdigest()
                                    need(not item.get('publication') and item.get('published_sha256')==current,
                                         'Hay recibos Git pendientes; concilia su publicación antes de cambiar identidad')
                            # Preserve old ledgers. New identity uses a distinct fingerprinted directory.
                            history='remote_git_history:'+pid+':'+previous.fingerprint()
                            c.execute('INSERT OR IGNORE INTO settings VALUES (?,?)',(history,json.dumps(asdict(previous))))
                manager._release(pid)
                c.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',(PREFIX+pid,json.dumps(content)))
                if old:
                    c.execute("UPDATE managed_bridges SET fingerprint=?,enabled=0,poll_seconds=?,revision=revision+1,status='DISABLED',last_error=NULL,cursor=NULL,last_event_json=NULL,next_check=0 WHERE project_id=?",
                              (cfg.fingerprint(),cfg.poll_seconds,pid))
                else:
                    c.execute('INSERT INTO managed_bridges(project_id,fingerprint,enabled,poll_seconds,status) VALUES (?,?,0,?,?)',(pid,cfg.fingerprint(),cfg.poll_seconds,'DISABLED'))
                result={'project_id':pid,'status':'DISABLED','fingerprint':cfg.fingerprint()}
                c.execute('INSERT INTO settings VALUES (?,?)',(receipt_key,json.dumps({'sha256':signature,'result':result})))
            with manager._mutex:
                is_new=pid not in manager.channels
                manager.remote_channels[pid]=cfg;manager.channels[pid]=cfg
                if is_new and manager._executor is not None:
                    # Existing callbacks retain their owner/future and drain; the
                    # same scheduler sizes a replacement for the enlarged catalogue.
                    previous=manager._executor;manager._executor=None
                    manager._retired_executors.append(previous)
                    previous.shutdown(wait=False)
            manager.remotes.git_channel_guard=manager.remote_queue_guard
            manager.remotes.git_execution_test=manager.remote_execution_test
            return result
        finally:
            pass


def probe(manager,pid,revision,key,write):
    """Explicit GUI read test and optional diagnostic write; never enqueues work."""
    from .bridge_manager import GitChannel,canonical
    from .remote_git import requests,INDEX_SCHEMA
    need(pid in manager.remote_channels,'Canal Git remoto no encontrado')
    need(isinstance(key,str) and re.fullmatch(r'[A-Za-z0-9_-]{16,128}',key),'Identidad de diagnóstico inválida')
    cfg=manager.remote_channels[pid];storage='remote_git_probe:'+pid+':'+key
    with manager._locks[pid]:
        row=manager.db.one('SELECT revision,fingerprint FROM managed_bridges WHERE project_id=?',(pid,))
        prior=manager.db.one('SELECT value FROM settings WHERE key=?',(storage,))
        record=json.loads(prior[0]) if prior else None
        need(record is not None or str(row['revision'])==str(revision),'El canal cambió; recarga','STALE')
        if record:
            need(record['fingerprint']==cfg.fingerprint() and record['write_requested']==write,'Diagnóstico pertenece a otro contrato','STALE')
            if record.get('write')=='PASS' or not write:return record
        def retain():
            with manager.db.tx() as c:
                c.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',(storage,json.dumps(record)))
                c.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',('remote_git_probe_latest:'+pid,json.dumps(record)))
        try:
            channel=GitChannel(cfg.project,cfg);source,_=channel.snapshot();channel.lineage(cfg.baseline_commit,source)
            inventory=requests(channel.git('show',source+':'+cfg.control_path))
            pub=manager.git_publisher_factory(cfg.publisher_project());pub.verify();tip=pub.tip()
            if record is None:
                record={'fingerprint':cfg.fingerprint(),'write_requested':write,'observed_at':manager.clock(),
                        'read':'PASS','write':'NOT_RUN','input_commit':source,'requests_in_manifest':len(inventory),
                        'destination':'NOT_VERIFIED','error':None,'pending':None}
                try:
                    manager.remotes._submission(cfg.machine_id,dict(project_id=cfg.project_id,agent_id=cfg.agent_id,
                        thread_id=cfg.thread_id,title='Scope check',instructions='No work is created.',criteria=['Scope only']),active=False)
                    record['destination']='AUTHORIZED_BINDING_RECORDED'
                except Exception:pass
                retain()
            if not write:return record
            pending=record.get('pending')
            if pending and pub.contains(pending['commit'],tip):
                need(pub.blob(tip,pending['path'])==pending['body'].encode(),'Diagnóstico publicado alterado','CONFLICT')
            else:
                if pending and tip!=pending['parent']:
                    need(pub.contains(pending['parent'],tip) and pub.blob(tip,pending['path'],optional=True) is None,
                         'No se puede conciliar el diagnóstico Git','UNCERTAIN')
                    pending=None
                if pending is None:
                    body=canonical({'schema':'aiorchestrator-git-write-check/1','channel':cfg.source,
                        'channel_fingerprint':cfg.fingerprint(),'request_key':key,'input_commit':record['input_commit'],
                        'purpose':'Explicit GUI Git write check, not a job or application result'})+b'\n'
                    path=cfg.results_dir+'/_diagnostics/'+key+'.json'
                    existing=pub.blob(tip,path,optional=True)
                    need(existing is None,'Diagnóstico existe sin intento local conciliado','CONFLICT')
                    index=pub.blob(tip,cfg.results_dir+'/index.json',optional=True)
                    if index is None:index=canonical({'schema':INDEX_SCHEMA,'channel':cfg.source,'receipts':{}})+b'\n'
                    commit=pub.build(tip,path,body,index)
                    pending={'commit':commit,'parent':tip,'path':path,'body':body.decode()}
                    record['pending']=pending;record['write']='UNCONFIRMED';retain()
                pub.publish(pending['commit']);tip=pub.tip()
                need(pub.contains(pending['commit'],tip) and pub.blob(tip,pending['path'])==pending['body'].encode(),
                     'Publicación del diagnóstico no acreditada','UNCERTAIN')
            record['write']='PASS';record['published_commit']=pending['commit'];record['pending']=None;record['error']=None;retain()
        except Exception as exc:
            if record is None:record={'fingerprint':cfg.fingerprint(),'write_requested':write,'observed_at':manager.clock(),
                                      'read':'NOT_VERIFIED','write':'NOT_RUN','pending':None}
            record['error']=str(exc) if isinstance(exc,BridgeError) else 'No se acreditó el acceso Git; revisa ruta, permisos y contrato existentes'
            retain()
        return record
