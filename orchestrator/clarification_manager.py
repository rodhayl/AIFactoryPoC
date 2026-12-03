"""Correlated cooperative factual answers, not native Codex/Herdr input.

No prompt, key press, job creation, reserve release or acceptance is performed.
A private response intent precedes the one native sidecar deposit. An uncertain
answer is observed through the original return, never replayed into an agent.
"""
from __future__ import annotations
import hashlib
import json
import re
import unicodedata

from .remote_machines import KEY, RemoteMachineError, canonical

SCHEMA = 'aiorchestrator-clarification/1'
SHA = re.compile(r'[a-f0-9]{64}')
QID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}')
STATES = {'PENDING', 'AVAILABLE', 'READ', 'BLOCKED', 'UNKNOWN', 'NONE'}
TERMINAL = {'succeeded', 'failed', 'cancelled'}


def text_ok(value):
    from .reviews import contains_secret
    return (isinstance(value, str) and bool(value.strip())
            and not any(unicodedata.category(c).startswith('C') and c not in '\n\t' for c in value)
            and 0 < len(value.encode('utf-8')) <= 8000
            and not contains_secret(value))


def diagnostic(job):
    result = job.get('result')
    q = result.get('clarification') if isinstance(result, dict) else None
    if not isinstance(q, dict) or q.get('schema') != SCHEMA or q.get('supported') is not True or q.get('state') not in STATES:
        return None
    out = {'schema': SCHEMA, 'supported': True, 'state': q['state']}
    if q['state'] == 'NONE' or (q['state'] in {'BLOCKED','UNKNOWN'} and not any(k in q for k in ('question_id','question_sha256','text'))):
        return out
    if (q.get('kind') != 'factual' or not isinstance(q.get('question_id'), str) or not QID.fullmatch(q['question_id'])
            or not isinstance(q.get('question_sha256'), str) or not SHA.fullmatch(q['question_sha256'])
            or not text_ok(q.get('text'))):
        return None
    out.update(kind='factual', question_id=q['question_id'], question_sha256=q['question_sha256'], text=q['text'])
    if q['state'] in {'AVAILABLE', 'READ'}:
        if (not isinstance(q.get('answer_id'), str) or not KEY.fullmatch(q['answer_id'])
                or not isinstance(q.get('answer_sha256'), str) or not SHA.fullmatch(q['answer_sha256'])):
            return None
        out.update(answer_id=q['answer_id'], answer_sha256=q['answer_sha256'])
    return out


def retained(manager, dispatch_id, c=None):
    if c is None:
        with manager.store.connect() as c:
            return retained(manager, dispatch_id, c)
    values = []
    for row in c.execute('SELECT id,question_id,question_sha256,digest,data FROM remote_clarification_answers WHERE dispatch_id=? ORDER BY rowid', (dispatch_id,)):
        try:
            v = json.loads(row['data'])
            if (not isinstance(v, dict) or v.get('schema') != SCHEMA or v.get('dispatch_id') != dispatch_id
                    or v.get('answer_id') != row['id'] or v.get('question_id') != row['question_id']
                    or v.get('question_sha256') != row['question_sha256'] or not QID.fullmatch(v['question_id'])
                    or not SHA.fullmatch(v['question_sha256']) or not SHA.fullmatch(v['answer_sha256'])
                    or v.get('answer_state') not in {'AVAILABLE','READ','UNCERTAIN','BLOCKED'}):
                raise ValueError()
            expected = {'schema','machine_id','dispatch_id','question_id','question_sha256','answer_sha256','answer_id','answer_state','acceptance','created_at','by'}
            if not expected <= set(v) or set(v) - expected - {'updated_at','reconciled_at','error'} or v['acceptance'] != 'NOT_INFERRED':
                raise ValueError()
            semantic = {k:v[k] for k in ('machine_id','dispatch_id','question_id','question_sha256','answer_sha256')}
            if hashlib.sha256(canonical(semantic)).hexdigest() != row['digest']:
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise RemoteMachineError('conflict', 'Respuesta retenida ilegible; se conserva sin repetir') from None
        values.append(v)
    return values


def guard(manager, machine, job):
    # Reuse the exact source/primary identity and pause checks without claiming
    # this different operation is receipt correction or requiring its capability.
    identity = job['identity']
    if manager.db is not None and manager.db.paused():
        raise RemoteMachineError('paused', 'Cola pausada; no se entrega una respuesta')
    if machine['status'] != 'ready':
        raise RemoteMachineError('paused', 'Máquina pausada o no verificada')
    if job.get('backend') != 'herdr' or job.get('status') in TERMINAL:
        raise RemoteMachineError('conflict', 'El trabajo no admite una aclaración cooperativa pendiente')
    binding = manager._binding(machine, identity['project_id'], identity['agent_id'], identity['thread_id'])
    if (binding.get('backend') != 'herdr' or 'results' not in binding.get('operations', [])
            or binding.get('clarification_supported') is not True
            or binding.get('clarification_schema') != SCHEMA):
        raise RemoteMachineError('unsupported', 'Este puente no anuncia aclaraciones cooperativas; no se responde a un diálogo nativo')
    if identity['project_id'] not in machine['projects'] or identity['agent_id'] not in machine['agents'].get(identity['project_id'], []):
        raise RemoteMachineError('unauthorized', 'El destino original ya no está autorizado')
    if job.get('primary_job_id'):
        primary = manager.db.job(job['primary_job_id']) if manager.db is not None else None
        if primary is None or primary['status'] in TERMINAL:
            raise RemoteMachineError('conflict', 'La ejecución original falta o ya terminó')
        try:
            target = json.loads(primary['target_json'])
            good = (target.get('machine_id') == machine['id'] and target.get('thread_id') == identity['thread_id']
                    and primary['task_id'] == identity['task_id'] and primary['project_id'] == identity['project_id']
                    and primary['agent_id'] == identity['agent_id'])
        except (ValueError, TypeError, AttributeError):
            good = False
        if not good:
            raise RemoteMachineError('identity', 'La ejecución original cambió o su destino es ilegible')
        if 'source_channel' in target:
            if not callable(manager.git_channel_guard):
                raise RemoteMachineError('paused', 'No está conectado el propietario del canal Git')
            allowed, reason = manager.git_channel_guard(target['source_channel'])
            if not allowed:
                raise RemoteMachineError('paused', reason)
        if 'local_deployment' in target:
            from .local_deployments import ready
            allowed, reason = ready(manager.cfg, manager.db, primary, target)
            if not allowed:
                raise RemoteMachineError('paused', reason)


def projection(manager, machine, job):
    q = diagnostic(job)
    try:
        attempts = retained(manager, job['id'])
    except RemoteMachineError as exc:
        return {'question':q,'attempts':[],'can_answer':False,'reason':str(exc),'unreadable':True}
    out = {'question':q,'attempts':attempts,'can_answer':False,'reason':''}
    if not q or q['state'] != 'PENDING':
        return out
    prior = next((a for a in attempts if a['question_id'] == q['question_id']), None)
    if prior and prior['answer_state'] != 'BLOCKED':
        out['reason'] = 'Respuesta ya retenida; consulta el mismo retorno sin reenviar.'
        return out
    if prior:
        out['retry_answer_id'] = prior['answer_id']
        out['reason'] = 'Rechazo probado antes del envío. Sólo puede repetirse explícitamente la misma respuesta y clave.'
    try:
        guard(manager, machine, job)
    except (RemoteMachineError, ValueError, TypeError, KeyError) as exc:
        out['reason'] = str(exc) if isinstance(exc, RemoteMachineError) else 'Identidad conservada no verificable'
    else:
        out['can_answer'] = True
    return out


def history_page(value, dispatch_id):
    """Only exact authenticated ACKs; an unreadable page cannot advance its cursor."""
    if (not isinstance(value,dict) or 'clarification_answers' not in value
            or value.get('clarification_history_state') not in (None,'OK')):
        return None
    answers=value.get('clarification_answers'); cursor=value.get('clarification_cursor')
    more=value.get('clarification_has_more')
    if (not isinstance(answers,list) or len(answers)>50 or not isinstance(cursor,str)
            or len(cursor)>256 or type(more) is not bool or more and not cursor):
        return None
    fields={'schema','dispatch_id','question_id','question_sha256','answer_id','answer_sha256','answer_state','acceptance'}
    for a in answers:
        if (not isinstance(a,dict) or set(a)!=fields or a.get('schema')!=SCHEMA
                or a.get('dispatch_id')!=dispatch_id or a.get('acceptance')!='NOT_INFERRED'
                or not isinstance(a.get('question_id'),str) or not QID.fullmatch(a['question_id'])
                or not isinstance(a.get('question_sha256'),str) or not SHA.fullmatch(a['question_sha256'])
                or not isinstance(a.get('answer_id'),str) or not KEY.fullmatch(a['answer_id'])
                or not isinstance(a.get('answer_sha256'),str) or not SHA.fullmatch(a['answer_sha256'])
                or a.get('answer_state') not in {'AVAILABLE','READ'}):
            return None
    return {'answers':answers,'cursor':cursor,'has_more':more}


def observe(manager, job_id, value, c):
    q = diagnostic({'result': value})
    candidates=[]
    if q and q['state'] in {'AVAILABLE','READ'}:
        candidates.append({**q,'answer_state':q['state']})
    page=history_page(value,job_id)
    if page:candidates.extend(page['answers'])
    if not candidates:return
    try:
        previous={a['answer_id']:a for a in retained(manager,job_id,c)}
    except RemoteMachineError:
        return  # Corrupt side audit must not hide the original execution return.
    for ack in candidates:
        old=previous.get(ack['answer_id'])
        if old is None or any(ack.get(k)!=old[k] for k in ('question_id','question_sha256','answer_sha256')):
            continue
        if old['answer_state']=='READ' or old['answer_state']==ack['answer_state']:
            continue
        old.update(answer_state=ack['answer_state'],reconciled_at=manager.clock())
        old.pop('error',None)
        c.execute('UPDATE remote_clarification_answers SET data=? WHERE id=?',(canonical(old).decode(),old['answer_id']))


def request(manager, machine_id, job_id, revision, question_id, expected_sha, key, answer_text, by):
    if (not isinstance(key, str) or not KEY.fullmatch(key) or not isinstance(question_id,str) or not QID.fullmatch(question_id)
            or not isinstance(expected_sha,str) or not SHA.fullmatch(expected_sha) or type(revision) is not int or revision < 1
            or not text_ok(answer_text)):
        raise RemoteMachineError('invalid', 'Identidad/hash/revisión o texto factual no válidos; máximo 8000 bytes y sin secretos')
    answer_hash = hashlib.sha256(answer_text.encode()).hexdigest()
    semantic = {'machine_id':machine_id,'dispatch_id':job_id,'question_id':question_id,'question_sha256':expected_sha,'answer_sha256':answer_hash}
    digest = hashlib.sha256(canonical(semantic)).hexdigest()
    with manager.store.lock, manager.store.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        raw = c.execute('SELECT digest,data FROM remote_clarification_answers WHERE id=?',(key,)).fetchone()
        old = None
        if raw:
            if raw['digest'] != digest:
                raise RemoteMachineError('conflict', 'La clave pertenece a otra respuesta; no se sustituye')
            old = next(a for a in retained(manager,job_id,c) if a['answer_id']==key)
            if old['answer_state'] != 'BLOCKED':
                return old
        job = manager.store.job(job_id,c)
        if job['machine_id'] != machine_id:
            raise RemoteMachineError('not_found','Encargo de otra máquina')
        if job['revision'] != revision:
            raise RemoteMachineError('stale','El retorno cambió; conserva el borrador y revisa la pregunta actual')
        q = diagnostic(job)
        if not q or q['state'] != 'PENDING' or q.get('question_id') != question_id or q.get('question_sha256') != expected_sha:
            raise RemoteMachineError('conflict','La pregunta cooperativa pendiente no coincide con el hash observado')
        prior = retained(manager,job_id,c)
        if any(a['answer_id'] != key and a['question_id'] == question_id for a in prior):
            raise RemoteMachineError('conflict','La pregunta ya tiene una respuesta retenida; no se usa otra clave')
        if any(a['answer_state']=='UNCERTAIN' for a in prior):
            raise RemoteMachineError('conflict','Hay una respuesta incierta; primero concilia el retorno original')
        machine = manager.store.machine(machine_id,c)
        guard(manager,machine,job)
        primary = manager.db.job(job['primary_job_id']) if manager.db is not None and job.get('primary_job_id') else None
        if primary is not None and primary['nonce'] and primary['nonce'] in answer_text:
            raise RemoteMachineError('invalid','La respuesta contiene correlación privada')
        record = {'schema':SCHEMA,**semantic,'answer_id':key,'answer_state':'UNCERTAIN','acceptance':'NOT_INFERRED',
                  'created_at':old['created_at'] if old else manager.clock(),'by':str(by)[:200]}
        if old:
            c.execute('UPDATE remote_clarification_answers SET data=? WHERE id=?',(canonical(record).decode(),key))
        else:
            c.execute('INSERT INTO remote_clarification_answers VALUES(?,?,?,?,?,?)',
                      (key,job_id,question_id,expected_sha,digest,canonical(record).decode()))
    try:
        with manager.store.lock, manager.store.connect() as c:
            current=manager.store.job(job_id,c); machine=manager.store.machine(machine_id,c); q=diagnostic(current)
            if current['identity']!=job['identity'] or not q or q['state']!='PENDING' or q.get('question_id')!=question_id or q.get('question_sha256')!=expected_sha:
                raise RemoteMachineError('conflict','Pregunta o identidad modificada antes del depósito')
            guard(manager,machine,current)
    except Exception:
        record.update(answer_state='BLOCKED',error='Bloqueado antes del transporte; no se depositó respuesta')
    if record['answer_state'] != 'BLOCKED':
        try:
            identity=job['identity']
            out=manager._call(machine,identity['project_id'],'answer_clarification',agent=identity['agent_id'],
                              thread=identity['thread_id'],command=key,payload={'dispatch_id':job_id,'question_id':question_id,
                              'expected_question_sha256':expected_sha,'answer_id':key,'answer_text':answer_text})
            ack=out['result']
            if (out.get('status') != 'OK' or ack.get('schema')!=SCHEMA or ack.get('acceptance')!='NOT_INFERRED'
                    or any(ack.get(k)!=record[k] for k in ('dispatch_id','question_id','question_sha256','answer_id','answer_sha256'))
                    or ack.get('answer_state') not in {'AVAILABLE','READ','UNCERTAIN'}):
                raise RemoteMachineError('protocol','Acuse incompatible; no se repite')
            record['answer_state']=ack['answer_state']
        except Exception:
            record['error']='Depósito incierto; consulta el mismo retorno, no reenvíes ni cambies de clave'
    record['updated_at']=manager.clock()
    with manager.store.lock, manager.store.connect() as c:
        current=next(a for a in retained(manager,job_id,c) if a['answer_id']==key)
        order={'UNCERTAIN':0,'BLOCKED':0,'AVAILABLE':1,'READ':2}
        if order[current['answer_state']] > order[record['answer_state']]:
            return current
        record={**current,**record}
        if record['answer_state'] in {'AVAILABLE','READ'}:record.pop('error',None)
        c.execute('UPDATE remote_clarification_answers SET data=? WHERE id=?',(canonical(record).decode(),key))
    return record
