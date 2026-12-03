"""Explicit offline recovery of an unclaimed local delivery, never a resend.

The original dispatch, counters and all failed-attempt evidence are retained.
Only the existing queue may subsequently make the first delivery, with its normal
identity/availability/policy checks. A journal claim or any result/effect forbids
this recovery. No journal entry or native receipt is manufactured here.
"""
from contextlib import contextmanager
from dataclasses import asdict
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat

from .remote_machines import RemoteMachineError, canonical

KIND = 'local_preclaim_recovery'
SCHEMA = 'aio-local-preclaim-recovery/1'


def need(ok, message):
    if not ok:raise RemoteMachineError('conflict', message)


def digest(value):return hashlib.sha256(canonical(value)).hexdigest()


def contract(job):
    return digest({k:job[k] for k in ('id','dedup_key','nonce','task_id','task_revision',
        'project_id','agent_id','created_by','title','instructions','criteria_json','target_json')})


def owner(manager):
    local=manager.local_bridge
    need(local is not None, 'Sólo se recupera el propietario local existente')
    cfg=local.config;p=local.journal.path;info=p.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_nlink==1 and info.st_uid==os.getuid()
         and not info.st_mode&0o077,'Journal local no verificable; no se recupera')
    with local.journal.connection() as c:
        rows=dict(c.execute('SELECT key,value FROM owner').fetchall())
    need(rows.get('journal_id')==local.journal.journal_id and
         json.loads(rows.get('identity','null'))=={'machine_id':cfg.machine_id,'authority_id':manager.authority_id},
         'El journal cambió de identidad; conserva la incertidumbre')
    expected={k:getattr(cfg,k) for k in ('machine_id','project_id','agent_id','thread_id',
              'project_path','pane_id','terminal_id','workspace_id','herdr_name')}
    expected.update(authority_id=manager.authority_id,journal_path=str(p),journal_id=local.journal.journal_id)
    saved=manager.db.one('SELECT value FROM settings WHERE key=?',('local_agent_bridge.owner:'+cfg.machine_id,))
    need(saved is not None and json.loads(saved['value'])==expected,'Falta continuidad del propietario local')
    return {'owner_sha256':digest(expected),'journal_device':info.st_dev,'journal_inode':info.st_ino,
            'binding_sha256':local.adapter.binding_hash(local.binding)}


def plan(manager, job):
    """Validate the durable recovery authorization without changing any state."""
    row=manager.db.one('SELECT state,detail_json FROM intents WHERE job_id=? AND kind=?',(job['id'],KIND))
    if row is None:return None
    data=json.loads(row['detail_json'])
    need(row['state']=='done' and isinstance(data,dict) and data.get('schema')==SCHEMA
         and data.get('job_id')==job['id'] and data.get('contract_sha256')==contract(job)
         and data.get('owner')==owner(manager) and type(data.get('rejected_attempts')) is int
         and data['rejected_attempts']>0 and isinstance(data.get('history'),list)
         and len(data['history'])==data['rejected_attempts'],
         'La recuperación retenida no es íntegra; no se repite')
    for index,entry in enumerate(data['history'],1):
        need(isinstance(entry,dict) and isinstance(entry.get('snapshot'),dict),'Historial de recuperación ilegible')
        saved=entry['snapshot']
        need(entry.get('snapshot_sha256')==digest(saved) and saved.get('attempt')==index
             and saved.get('job_id')==job['id'] and saved.get('dispatch_id')==data.get('dispatch_id')
             and saved.get('owner')==data['owner'] and saved.get('contract_sha256')==data['contract_sha256'],
             'Historial de recuperación incompatible; no se entrega')
    return data


def pending(manager, job):
    # The current owner is relevant only while the recovered job awaits dispatch.
    if manager.local_bridge is None or job is None or job['status'] != 'queued':
        return False
    # Do not interpret foreign jobs or a generic queued label as authorization.
    target=json.loads(job['target_json'] or '{}')
    if not isinstance(target,dict) or target.get('machine_id')!=manager.local_bridge.config.machine_id:return False
    row=manager.db.one('SELECT 1 FROM intents WHERE job_id=? AND kind=?',(job['id'],KIND))
    if row is None:return False
    p=plan(manager,job);send=manager.db.intent(job['id'],'send_prompt')
    remote=manager.queued_remote_job(manager.local_bridge.config.machine_id,job['id'])
    return bool(job['attempts']==p['rejected_attempts']
                and job['sent_at'] is None and send['state']=='planned'
                and remote is not None and remote['id']==p['dispatch_id']
                and remote['status']=='unknown' and remote.get('result') in (None,{})
                and manager.local_bridge.journal.lookup(p['dispatch_id']) is None)


def retry_allowed(manager, remote, primary_id):
    if manager.local_bridge is None or remote['machine_id']!=manager.local_bridge.config.machine_id:
        return False
    job=manager.db.job(primary_id) if primary_id else None
    if job is None:return False
    p=plan(manager,job)
    if p is None:return False
    send=manager.db.intent(job['id'],'send_prompt')
    held={r['resource'] for r in manager.db.reservations() if r['job_id']==job['id']}
    return bool(p['dispatch_id']==remote['id'] and remote.get('primary_job_id')==job['id']
                and remote.get('result') in (None,{}) and remote['status']=='unknown'
                and job['status']=='sending' and send['state']=='in_flight'
                and job['attempts']==p['rejected_attempts']+1
                and held==set(manager.db.resources(job))
                and manager.local_bridge.journal.lookup(remote['id']) is None)


def rejected_attempts(manager, job, dispatch_id):
    p=plan(manager,job)
    if p is None:return 0
    need(p['dispatch_id']==dispatch_id,'La recuperación identifica otro despacho')
    return p['rejected_attempts']


def proof(manager, job_id):
    job=manager.db.job(job_id);need(job is not None,'Job original ausente')
    local=manager.local_bridge;own=owner(manager)
    remote=manager.queued_remote_job(local.config.machine_id,job_id)
    need(remote is not None and remote['status']=='unknown' and remote.get('result') in (None,{}),
         'El despacho original no es un rechazo sin resultado')
    bound=local.adapter._job(remote['id']);need(bound['id']==job_id,'Identidad local distinta')
    need(local.journal.lookup(remote['id']) is None,'Existe un claim en el journal; no se autoriza otra entrega')
    with local.journal.connection() as c:
        need(c.execute("SELECT 1 FROM commands WHERE project_id=? AND state IN ('IN_FLIGHT','UNCERTAIN','DELIVERED','PUBLISHED')",
                       (local.config.project_id,)).fetchone() is None,'Otro turno del journal sigue pendiente')
    closure=remote.get('closure')
    need(not closure or not closure.get('receipt') and closure.get('acceptance')=='NOT_REVIEWED',
         'Existe retorno o revisión; concilia por el mecanismo normal')
    for root in (Path(local.config.project_path)/'.orq',Path(local.config.project_path)/'.orq/results',
                 manager.cfg.data_dir/'local-agent-bridge/native-results'):
        need(not root.is_symlink(),'Directorio nativo no verificable')
    for p in (Path(local.config.project_path)/'.orq/results'/(job_id+'.json'),
              manager.cfg.data_dir/'local-agent-bridge/native-results'/(job_id+'.json')):
        need(not os.path.lexists(p),'Existe evidencia nativa, incluso inválida: no se recupera como no enviado')
    for row in manager.db.intents(job_id):
        if row['kind'] not in ('send_prompt',KIND):
            need(row['kind']=='ensure_agent' and row['state']=='planned',
                 'Existe una intención de efecto o preparación ejecutada; no se recupera')
    old=plan(manager,job);count=old['rejected_attempts'] if old else 0
    send=manager.db.intent(job_id,'send_prompt')
    need(job['status']=='uncertain' and job['attempts']==count+1 and send['state']=='uncertain'
         and job['sent_at'] is not None and not job['cancel_requested'],
         'El job no conserva exactamente un intento local rechazado pendiente')
    need(send['detail'].get('remote_dispatch_id')==remote['id'],'La intención no corresponde al despacho')
    held={r['resource'] for r in manager.db.reservations() if r['job_id']==job_id}
    need(held==set(manager.db.resources(job)),'El job no conserva su turno exacto')
    need(remote['title']==job['title'] and remote['instructions']==job['instructions']
         and remote['criteria']==json.loads(job['criteria_json']),'Contenido del despacho modificado')
    target=json.loads(job['target_json'])
    payload={'project_id':job['project_id'],'agent_id':job['agent_id'],'thread_id':target['thread_id'],
             'title':job['title'],'instructions':job['instructions'],'criteria':json.loads(job['criteria_json']),
             'dependencies':target.get('remote_dependencies',[])}
    with manager.store.connect() as c:
        row=c.execute('SELECT machine_id,request_key,digest FROM remote_jobs WHERE id=?',(remote['id'],)).fetchone()
    need(row is not None and row['machine_id']==local.config.machine_id
         and row['request_key']=='queued-job-'+job_id
         and row['digest']==digest({'payload':payload,'by':job['created_by']}),
         'La clave o digest del envío original no coincide')
    snapshot={'schema':SCHEMA,'job_id':job_id,'dispatch_id':remote['id'],'owner':own,
              'contract_sha256':contract(job),'attempt':job['attempts'],'sent_at':job['sent_at'],
              'status_detail':job['status_detail'],'previous_result_json':job['result_json'],
              'previous_send_intent':send,
              'previous_remote_record':{k:v for k,v in remote.items() if k!='closure'},
              'remote_record_sha256':digest({k:v for k,v in remote.items() if k!='closure'}),
              'resources':sorted(held)}
    return snapshot


@contextmanager
def controller_stopped(cfg):
    """Use the existing controller lock; fail before DB writes when AIO is live."""
    p=cfg.data_dir/'orchestrator.lock';fd=os.open(p,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        s=os.fstat(fd);need(stat.S_ISREG(s.st_mode) and s.st_nlink==1 and s.st_uid==os.getuid(),
                            'Lock del controlador no verificable')
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RemoteMachineError('conflict','Controlador activo: usa el supervisor offline existente') from None
        yield
    finally:os.close(fd)


def _recover_locked(manager,job_id,expected_sha,by):
    local=manager.local_bridge;need(local is not None,'No existe propietario local')
    with local.lock,manager.store.lock,manager.db.tx() as c:
        job=manager.db.job(job_id);need(job is not None,'Job original ausente')
        old=plan(manager,job)
        if old and any(x['snapshot_sha256']==expected_sha for x in old['history']):
            return {'job_id':job_id,'dispatch_id':old['dispatch_id'],'already_applied':True,
                    'state':job['status'],'replayed':False}
        snapshot=proof(manager,job_id);need(digest(snapshot)==expected_sha,'El intento cambió; vuelve a inspeccionarlo')
        identity=local.adapter._identity(local.binding)  # may be working: this is not permission to dispatch
        detail={'schema':SCHEMA,'job_id':job_id,'dispatch_id':snapshot['dispatch_id'],
                'owner':snapshot['owner'],'contract_sha256':snapshot['contract_sha256'],
                'rejected_attempts':snapshot['attempt'],
                'history':(old['history'] if old else [])+[{'snapshot_sha256':expected_sha,
                    'snapshot':snapshot,'by':str(by)[:200],'at':manager.clock()}]}
        raw=json.dumps(detail)
        c.execute('INSERT INTO intents(job_id,kind,state,detail_json,updated_at) VALUES(?,?,?,?,?) '
                  'ON CONFLICT(job_id,kind) DO UPDATE SET state=excluded.state,detail_json=excluded.detail_json,updated_at=excluded.updated_at',
                  (job_id,KIND,'done',raw,manager.clock()))
        manager.db.set_intent(job_id,'send_prompt','planned',{'machine_id':local.config.machine_id,
            'remote_dispatch_id':snapshot['dispatch_id'],'preclaim_recovery_sha256':digest(detail)},c)
        manager.db.update_job(job_id,c,status='queued',sent_at=None,
            status_detail='Rechazo previo al journal conciliado; primera entrega pendiente del preflight normal')
        manager.db.release(job_id,c)
        manager.db.event(job_id,KIND,'Rechazo previo al journal conservado; primera entrega por cola normal, sin aceptación',c)
        return {'job_id':job_id,'dispatch_id':snapshot['dispatch_id'],'already_applied':False,
                'state':'queued','rejected_attempts_preserved':snapshot['attempt'],
                'owner_phase':identity.get('agent_status'),'prompt_sent':False,'acceptance_changed':False}


def recover(manager,job_id,expected_sha,by):
    with controller_stopped(manager.cfg):return _recover_locked(manager,job_id,expected_sha,by)


def main():
    import argparse,getpass,sqlite3
    from .config import load
    from .db import DB,SCHEMA_VERSION
    from .herdr import Herdr
    from .local_agent_bridge import LocalAgentBridge
    from .remote_machines import RemoteMachineManager
    from .backup import assert_runtime_allowed
    parser=argparse.ArgumentParser(description='Conciliar offline un rechazo local anterior al claim; nunca reenviar')
    parser.add_argument('--config',type=Path,required=True);parser.add_argument('--job-id',required=True)
    parser.add_argument('--recover',action='store_true');parser.add_argument('--expected-sha')
    args=parser.parse_args();cfg=load(args.config);assert_runtime_allowed(cfg.data_dir,args.config.parent)
    with controller_stopped(cfg):
        path=cfg.data_dir/'app.sqlite';need(path.is_file() and (cfg.data_dir/'local-agent-bridge/journal.sqlite').is_file(),
                                         'Estado original ausente; no se crea otro')
        with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as c:
            need(c.execute('PRAGMA user_version').fetchone()[0]==SCHEMA_VERSION,'No se migra para recuperar')
            need(c.execute('SELECT 1 FROM settings WHERE key=?',('local_agent_bridge.owner:'+cfg.local_agent_bridge.machine_id,)).fetchone(),
                 'No hay propietario previo; no se crea un vínculo')
        m=RemoteMachineManager(cfg);m.bind_queue(DB(path))
        m.local_bridge=LocalAgentBridge(m,Herdr(cfg.herdr_bin,cfg.herdr_socket,cfg.herdr_timeout_s))
        if args.recover:
            need(bool(args.expected_sha),'Falta el SHA de la inspección explícita')
            value=_recover_locked(m,args.job_id,args.expected_sha,getpass.getuser())
        else:
            snapshot=proof(m,args.job_id);value={'job_id':args.job_id,'dispatch_id':snapshot['dispatch_id'],
                'snapshot_sha256':digest(snapshot),'attempts':snapshot['attempt'],
                'journal_claim_absent':True,'effects_and_native_results_absent':True}
        print(json.dumps(value,ensure_ascii=False))
    return 0


if __name__=='__main__':raise SystemExit(main())
