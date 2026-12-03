"""Explicit offline epoch cutover; old requests, commits and jobs stay original.

No Git publication, dispatcher, service control or product writes. The caller
prepares/backs up exact source+target refs and closes the owner boundary first.
"""
from dataclasses import asdict
from pathlib import Path
import copy
import hashlib
import json
import os

from .backup import exclusive_locks, fsync_dir
from .bridge_manager import GitChannel, Ownership, canonical, digest, need, private_json, write_atomic
from .control_delivery import GitPublisher
from .remote_git import Ledger, parse_config, request_key, strict_json, INDEX_SCHEMA, OID

TRANSPORT = {'remote','remote_url','branch','results_branch'}
FROZEN = ('project_id','path','machine_id','agent_id','thread_id','baseline_commit','scope','stop_path')


def retained_config(current, item):
    raw = item.get('source_configuration')
    if raw is None:
        return current
    previous = parse_config(raw)
    need(all(getattr(previous,k)==getattr(current,k) for k in FROZEN),
         'El origen histórico pertenece a otro propietario', 'UNCERTAIN')
    return previous


def validate_origins(data, current):
    epochs = data.get('source_epochs', [])
    need(isinstance(epochs,list), 'Historia de épocas ilegible','UNCERTAIN')
    known = set()
    prior = None
    for record in epochs:
        need(isinstance(record,dict) and record.get('sha256')==digest({k:v for k,v in record.items() if k!='sha256'}),
             'Época no íntegra','UNCERTAIN')
        old,new = (parse_config(record[k]) for k in ('old_configuration','new_configuration'))
        need(all(getattr(old,k)==getattr(new,k) for k in asdict(old) if k not in TRANSPORT),
             'La época amplía identidad o autoridad','UNCERTAIN')
        need(prior is None or prior==old.fingerprint(),'Cadena de épocas discontinua','UNCERTAIN')
        prior=new.fingerprint();known.add(old.fingerprint())
    need(not epochs or prior==current.fingerprint(),'Época ajena a la configuración vigente','UNCERTAIN')
    for item in data['requests'].values():
        if 'source_configuration' in item:
            origin=retained_config(current,item)
            need(origin.fingerprint() in known,'Origen no registrado por una época','UNCERTAIN')


def resolved_continuation(pub, tip, cfg, rid, item):
    """An immutable, correlated final transport ACK is monotonic evidence.

    This only reads the already published Git snapshot. It neither creates a
    store nor polls/retries the executor; moving Git does not move its journal.
    """
    from .continuation_messages import FIELDS, validate_ack, valid_sha
    sha, commit = item.get('published_sha256'), item.get('published_commit')
    need(valid_sha(sha) and isinstance(commit,str) and OID.fullmatch(commit),
         'Publicación de continuación no íntegra','UNCERTAIN')
    path = cfg.results_dir + '/' + rid + '/' + sha + '.json'
    index = strict_json(pub.blob(tip,cfg.results_dir+'/index.json'))
    need(isinstance(index,dict) and index.get('schema')==INDEX_SCHEMA
         and index.get('channel')==cfg.source and isinstance(index.get('receipts'),dict)
         and index['receipts'].get(rid)=={'sha256':sha,'path':path,'request_sha256':item['sha256']}
         and pub.contains(commit,tip), 'Índice de continuación no conciliado','UNCERTAIN')
    body = pub.blob(tip,path)
    need(hashlib.sha256(body).hexdigest()==sha and pub.blob(commit,path)==body,
         'Recibo de continuación alterado o commit ajeno','UNCERTAIN')
    value = strict_json(body)
    request, origin = item['request'], retained_config(cfg,item)
    need(isinstance(value,dict) and value.get('request_id')==rid
         and value.get('request_sha256')==item['sha256'] and value.get('request_kind')=='continuation_message'
         and value.get('job_id')==item['job_id'] and value.get('dispatch_id')==request['dispatch_id']
         and value.get('continuation_of')=={key:request[key] for key in
             ('original_request_id','dispatch_id','expected_observation_sha256')},
         'Recibo de otra continuación','UNCERTAIN')
    ack = value.get('continuation_message')
    need(isinstance(ack,dict) and validate_ack({key:ack[key] for key in FIELDS if key in ack},request['dispatch_id'])
         and ack.get('message_state') in ('DELIVERED','BLOCKED')
         and ack.get('message_id')==item.get('message_id')==request_key(origin,rid)
         and ack.get('observation_sha256')==request['expected_observation_sha256']
         and ack.get('message_sha256')==hashlib.sha256(request['message_text'].encode()).hexdigest(),
         'Continuación no conciliada; conserva el origen','UNCERTAIN')


def migrate_channel(db, runtime_cfg, old, new_raw, *, revision, old_ledger_sha256, approval, by):
    """Stage verified same-history ledger, then CAS config+fingerprint+audit.

    Controller stopped, owner admission disabled, no active jobs or pending
    publication. Keeps original ledger/marker/refs. An interrupted same stage
    is reconciled; never reconstruct an empty baseline or rewrite any job.
    """
    new=parse_config(new_raw)
    need(old.fingerprint()!=new.fingerprint(),'No hay cambio de transporte')
    need(all(getattr(old,k)==getattr(new,k) for k in asdict(old) if k not in TRANSPORT),
         'Sólo se permiten campos de transporte; no autoridad/identidad')
    need(isinstance(approval,str) and approval.strip() and isinstance(by,str) and by.strip(),
         'Falta procedencia explícita de autorización')
    channel=GitChannel(old.project,old);channel.verify()
    target=GitChannel(new.project,new);target.verify()
    need(channel.common==target.common,'La época conserva el mismo mirror/common-dir')
    audit='remote_git_epoch:'+new.project_id+':'+new.fingerprint()
    prior=db.one('SELECT value FROM settings WHERE key=?',(audit,))
    if prior:
        record=json.loads(prior['value'])
        row=db.one('SELECT fingerprint FROM managed_bridges WHERE project_id=?',(new.project_id,))
        need(row and row['fingerprint']==new.fingerprint(),'Configuración cambió después de la época','STALE')
        Ledger(target,new)  # retained state validation only; never reseed/reapply
        return record
    controller=Path(runtime_cfg.data_dir)/'orchestrator.lock'
    need(controller.is_file() and not controller.is_symlink(),'Falta lock existente del controlador')
    with exclusive_locks([controller]):
        owner=Ownership(channel.common,old)
        try:
            config_key='remote_git_config:'+old.project_id
            saved=db.one('SELECT value FROM settings WHERE key=?',(config_key,))
            saved_value=saved['value'] if saved else None
            effective=parse_config(json.loads(saved_value)) if saved else runtime_cfg.remote_git_channels[old.project_id]
            need(asdict(effective)==asdict(old),'La política/configuración efectiva cambió','STALE')
            def guard():
                row=db.one('SELECT * FROM managed_bridges WHERE project_id=?',(old.project_id,))
                need(row and row['fingerprint']==old.fingerprint() and row['revision']==revision and not row['enabled'],
                     'Admisión/revisión/origen cambiaron; conserva ambos estados','STALE')
                need(db.one("SELECT id FROM jobs WHERE project_id=? AND status NOT IN ('succeeded','failed','cancelled')",
                            (old.project_id,)) is None,'Hay trabajos del propietario sin terminar')
                need(db.one('SELECT r.job_id FROM reservations r JOIN jobs j ON j.id=r.job_id WHERE j.project_id=?',(old.project_id,)) is None,
                     'El propietario conserva reservas; no se liberan')
                return row
            row=guard();ledger=Ledger(channel,old)
            need(digest(ledger.data)==old_ledger_sha256,'El ledger original avanzó','STALE')
            need(not ledger.stopped(),'STOP vigente; no se fuerza la migración')
            source,_=channel.snapshot();need(source==ledger.data['cursor'],'Entrada anterior sin conciliar')
            destination,_=target.snapshot();target.lineage(source,destination)
            need(channel.control_digest(source)==target.control_digest(destination),'Manifiesto destino distinto')
            op,np=(GitPublisher(c.publisher_project()) for c in (old,new));op.verify();np.verify()
            old_results,new_results=op.tip(),np.tip()
            need(op.contains(old_results,new_results),'Resultados históricos no preservados en destino')
            index=old.results_dir+'/index.json'
            need(op.blob(old_results,index)==np.blob(new_results,index),'Índice histórico de resultados distinto')
            for rid,item in ledger.data['requests'].items():
                if item.get('baseline'):continue
                need(item.get('job_id') and item.get('admission') in ('queued','correction_recorded','clarification_recorded','continuation_recorded')
                     and not item.get('publication') and item.get('published_sha256'),
                     'Hay admisión/publicación pendiente; conserva el origen')
                job=db.job(item['job_id'])
                need(job and job['project_id']==old.project_id and job['status'] in ('succeeded','failed','cancelled'),
                     'Job original no terminado')
                if item['request']['kind']=='continuation_message':
                    need(item['admission']=='continuation_recorded','Continuación sin enlace retenido','UNCERTAIN')
                    resolved_continuation(op,old_results,old,rid,item)
                origin=retained_config(old,item)
                ctx={'channel':old.project_id,'fingerprint':origin.fingerprint(),'request_id':rid}
                # Clarifications/corrections refer to their original job, not a new job.
                if item['request']['kind'] in ('application_test','authorized_work'):
                    need(json.loads(job['target_json']).get('source_channel')==ctx,'Job/origen histórico diferente')
            record={'schema':'aiorchestrator-remote-git-epoch/1','old_configuration':asdict(old),
                    'new_configuration':asdict(new),'old_ledger_sha256':old_ledger_sha256,
                    'source_tip':source,'target_input_tip':destination,'old_results_tip':old_results,
                    'target_results_tip':new_results,'approval':approval,'by':by}
            record['sha256']=digest(record)
            record=json.loads(canonical(record))  # stable JSON types on first call and replay
            data=copy.deepcopy(ledger.data);data['fingerprint']=new.fingerprint()
            data.setdefault('source_epochs',[]).append(record)
            for item in data['requests'].values():
                if not item.get('baseline'):item.setdefault('source_configuration',asdict(old))
            data=json.loads(canonical(data))
            validate_origins(data,new)
            stage=channel.common/(new.state_directory+'.epoch-stage')
            if stage.exists():need(private_json(channel.common,stage.name)==record,'Otra época preparada','UNCERTAIN')
            else:write_atomic(stage,record)
            directory=channel.common/new.state_directory;marker=channel.common/(new.state_directory+'.initialized')
            if directory.exists():
                need(not directory.is_symlink() and directory.stat().st_uid==os.getuid() and not directory.stat().st_mode&0o077)
                if not (directory/'state.json').exists():
                    need(not any(directory.iterdir()),'Etapa parcial con archivos desconocidos','UNCERTAIN')
                    write_atomic(directory/'state.json',{'data':data,'sha256':digest(data)})
                need({p.name for p in directory.iterdir()}=={'state.json'},'Etapa con contenido adicional','UNCERTAIN')
                need(private_json(directory,'state.json')=={'data':data,'sha256':digest(data)},'Copia preparada distinta','UNCERTAIN')
            else:
                directory.mkdir(mode=0o700);write_atomic(directory/'state.json',{'data':data,'sha256':digest(data)})
            if marker.exists():need(not marker.is_symlink() and marker.read_text()=='aiorchestrator-remote-git/1\n')
            else:
                fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                with os.fdopen(fd,'w') as f:f.write('aiorchestrator-remote-git/1\n');f.flush();os.fsync(f.fileno())
            fsync_dir(channel.common)
            Ledger(target,new)
            owner.verify();guard()
            need(digest(private_json(ledger.directory,'state.json')['data'])==old_ledger_sha256,'Origen cambió al preparar')
            need(channel.snapshot()[0]==source and target.snapshot()[0]==destination and op.tip()==old_results and np.tip()==new_results,
                 'Una rama avanzó durante la frontera; no se adopta','STALE')
            with db.tx() as c:
                live=c.execute('SELECT revision,fingerprint,enabled FROM managed_bridges WHERE project_id=?',(old.project_id,)).fetchone()
                need(live and tuple(live)==(revision,old.fingerprint(),0),'CAS de época obsoleto','STALE')
                current_config=c.execute('SELECT value FROM settings WHERE key=?',(config_key,)).fetchone()
                need((current_config[0] if current_config else None)==saved_value,'CAS de política obsoleto','STALE')
                need(c.execute("SELECT id FROM jobs WHERE project_id=? AND status NOT IN ('succeeded','failed','cancelled')",(old.project_id,)).fetchone() is None)
                need(c.execute('SELECT r.job_id FROM reservations r JOIN jobs j ON j.id=r.job_id WHERE j.project_id=?',(old.project_id,)).fetchone() is None,'Reservas posteriores a la preparación')
                c.execute('INSERT OR IGNORE INTO settings VALUES (?,?)',('remote_git_history:'+old.project_id+':'+old.fingerprint(),json.dumps(asdict(old))))
                c.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',('remote_git_config:'+new.project_id,json.dumps(asdict(new))))
                c.execute("UPDATE managed_bridges SET fingerprint=?,revision=revision+1,status='GIT_EPOCH_ADOPTED',last_error=NULL,next_check=0 WHERE project_id=?",
                          (new.fingerprint(),old.project_id))
                c.execute('INSERT INTO settings VALUES (?,?)',(audit,json.dumps(record)))
            return record
        finally:owner.close()
