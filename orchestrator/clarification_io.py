"""Cooperative factual clarification IPC. Not a native approval/question API.

The same job's owner may ask/read/wait from its own tool call. This module never
prompts an agent, sends keys, launches a session, changes a job or releases it.
"""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sqlite3
import sys
import time
import uuid
import unicodedata

SCHEMA = 'aiorchestrator-clarification/1'
CONTEXT = SCHEMA + ':context'
QUESTION = SCHEMA + ':question'
ANSWER = SCHEMA + ':answer'
READ = SCHEMA + ':read'
MAX_TEXT_BYTES = 8000
MAX_FILE_BYTES = 24000
IDENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')
QID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}')
AID = re.compile(r'[A-Za-z0-9_-]{16,128}')
SHA = re.compile(r'[0-9a-f]{64}')
SECRET = re.compile(r'(?i)(?:\bsk-[a-z0-9_-]{12,}|\bapikey_[a-z0-9_]{16,}|\bBearer\s+\S+|(?:api[_-]?key|password|token|secret)[\"\']?\s*[:=]\s*[\"\']?\S+|-----BEGIN [A-Z ]*PRIVATE KEY-----|https?://[^\s/@]+:[^\s/@]+@)')

class ClarificationError(ValueError):
    pass

def require(value, message='Aclaración incompatible; conserva evidencia y concilia'):
    if not value:
        raise ClarificationError(message)

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')

def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()

def ident(value):
    return isinstance(value, str) and IDENT.fullmatch(value) is not None

def sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None

def text(value, nonce=''):
    require(isinstance(value, str) and value.strip() and len(value.encode('utf-8')) <= MAX_TEXT_BYTES,
            'Texto factual requerido, hasta 8000 bytes UTF-8')
    require(not any(unicodedata.category(c).startswith('C') and c not in '\n\t' for c in value), 'Texto de control no permitido')
    require(not SECRET.search(value) and not (nonce and nonce in value), 'No se transmiten secretos ni nonce')
    return value

def _directory(path, create=False):
    path = Path(path)
    require(path.is_absolute() and '..' not in path.parts, 'Ruta privada absoluta requerida')
    # Reject symlink ancestors before creating or reading anything.
    for ancestor in reversed((path, *path.parents)):
        if ancestor.exists() or ancestor.is_symlink():
            info = ancestor.lstat()
            require(stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode), 'Directorio no verificable')
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            'Directorio de aclaración no privado')
    return path

def _read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and not info.st_mode & 0o077 and 0 < info.st_size <= MAX_FILE_BYTES, 'Archivo privado no verificable')
        raw = stream.read(MAX_FILE_BYTES + 1)
    def unique(pairs):
        out = {}
        for k, v in pairs:
            require(k not in out, 'JSON duplicado')
            out[k] = v
        return out
    try:
        value = json.loads(raw, object_pairs_hook=unique,
                           parse_constant=lambda _: (_ for _ in ()).throw(ClarificationError('JSON no finito')))
    except (ValueError, UnicodeError, RecursionError):
        raise ClarificationError('JSON privado ilegible; no es ausencia de pregunta') from None
    require(isinstance(value, dict))
    return value

def _optional(path):
    try:
        return _read(path)
    except FileNotFoundError:
        return None

@contextmanager
def locked(directory):
    directory = _directory(directory)
    fd = os.open(directory/'lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and not info.st_mode & 0o077, 'Lock privado inválido')
        fcntl.flock(fd, fcntl.LOCK_EX)
        current = (directory/'lock').lstat()
        require((current.st_dev, current.st_ino) == (info.st_dev, info.st_ino), 'Lock sustituido')
        yield
    finally:
        os.close(fd)

def _publish(path, value):
    """Called under the directory lock. An existing different file never changes."""
    existing = _optional(path)
    if existing is not None:
        require(existing == value, 'Archivo inmutable ya existe con otros datos')
        return False
    raw = canonical(value) + b'\n'
    require(len(raw) <= MAX_FILE_BYTES)
    temp = path.parent / ('.write-' + uuid.uuid4().hex)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        # The shared lock serializes legitimate writers. No existing destination
        # can be overwritten even when another process ignores that lock.
        os.link(temp, path, follow_symlinks=False)
        temp.unlink()
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try: os.fsync(dfd)
        finally: os.close(dfd)
    finally:
        if temp.exists(): temp.unlink()
    return True

def expected_context(job, dispatch_id, binding_hash, thread_id, db_path):
    value = {'schema': CONTEXT, 'job_id': job['id'], 'nonce': job['nonce'],
             'dispatch_id': dispatch_id, 'project_id': job['project_id'], 'agent_id': job['agent_id'],
             'thread_id': thread_id, 'task_id': job['task_id'], 'task_revision': job['task_revision'],
             'criteria_sha256': hashlib.sha256(job['criteria_json'].encode()).hexdigest(), 'binding_hash': binding_hash,
             'target_sha256': hashlib.sha256((job['target_json'] or '{}').encode()).hexdigest(),
             'execution_db': str(Path(db_path).absolute()),
             'db_identity': [Path(db_path).stat().st_dev,Path(db_path).stat().st_ino]}
    validate_context(value)
    return value

def validate_context(value):
    require(isinstance(value, dict) and set(value) == {'schema','job_id','nonce','dispatch_id','project_id','agent_id',
        'thread_id','task_id','task_revision','criteria_sha256','binding_hash','target_sha256','execution_db','db_identity'} and value['schema'] == CONTEXT)
    require(all(ident(value[k]) for k in ('job_id','nonce','dispatch_id','project_id','agent_id','thread_id','task_id')))
    require(type(value['task_revision']) is int and value['task_revision'] > 0)
    require(sha(value['criteria_sha256']) and sha(value['binding_hash']) and sha(value['target_sha256']))
    require(isinstance(value['execution_db'],str) and Path(value['execution_db']).is_absolute())
    require(isinstance(value['db_identity'],list) and len(value['db_identity'])==2
            and all(type(x) is int and x>=0 for x in value['db_identity']))
    return value

def live_context(ctx):
    """Read the existing execution DB only; no migration, checkpoint or write."""
    path=Path(ctx['execution_db'])
    require(path.is_file() and not path.is_symlink(), 'Falta DB de identidad existente')
    require([path.stat().st_dev,path.stat().st_ino]==ctx['db_identity'], 'La DB original fue sustituida')
    for p in path.parents:
        require(not p.is_symlink(), 'DB de identidad redirigida')
    with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=5) as c:
        c.row_factory=sqlite3.Row
        job=c.execute('SELECT * FROM jobs WHERE id=?',(ctx['job_id'],)).fetchone()
        require(job is not None and job['nonce']==ctx['nonce'] and job['project_id']==ctx['project_id']
                and job['agent_id']==ctx['agent_id'] and job['task_id']==ctx['task_id']
                and job['task_revision']==ctx['task_revision']
                and hashlib.sha256(job['criteria_json'].encode()).hexdigest()==ctx['criteria_sha256']
                and hashlib.sha256((job['target_json'] or '{}').encode()).hexdigest()==ctx['target_sha256'],
                'Identidad del job o propietario cambió')
        require(not job['cancel_requested'] and job['status'] in
                ('sending','running','uncertain','remote_in_flight','remote_uncertain','remote_delivered'),
                'Job no activo; no consumir ni entregar respuesta')
        paused=c.execute("SELECT value FROM settings WHERE key='queue_paused'").fetchone()
        require(not paused or paused[0]!='1', 'Cola pausada; respuesta conservada')


def context_path(project, job_id):
    require(ident(job_id))
    return project.result_dir/'clarifications'/job_id/'context.json'

def prepare(project, job, dispatch_id, binding_hash, thread_id, db_path):
    path = context_path(project, job['id'])
    _directory(path.parent, create=True)
    expected = expected_context(job, dispatch_id, binding_hash, thread_id, db_path)
    with locked(path.parent): _publish(path, expected)
    return path

def load_context(path, expected=None):
    path = Path(path)
    require(path.name == 'context.json')
    _directory(path.parent)
    ctx = validate_context(_read(path))
    if expected is not None: require(ctx == expected, 'Contexto de otro job, revisión, despacho o propietario')
    return ctx

def _question(path, ctx):
    q = _read(path)
    require(set(q) == {'schema','context_sha256','job_id','nonce','question_id','sequence','kind','text'}
            and q['schema'] == QUESTION and q['context_sha256'] == digest(ctx)
            and q['job_id'] == ctx['job_id'] and q['nonce'] == ctx['nonce']
            and isinstance(q['question_id'],str) and QID.fullmatch(q['question_id']) and q['kind'] == 'factual'
            and type(q['sequence']) is int and q['sequence'] > 0)
    require(path.name == q['question_id']+'.question.json')
    text(q['text'],ctx['nonce'])
    return q

def _questions(directory, ctx):
    values = sorted((_question(p,ctx) for p in directory.glob('*.question.json')), key=lambda q:q['sequence'])
    require([q['sequence'] for q in values] == list(range(1,len(values)+1)), 'Historial de preguntas incompleto o duplicado')
    return values

def _answer(directory, ctx, q):
    answer = _optional(directory/(q['question_id']+'.answer.json'))
    read = _optional(directory/(q['question_id']+'.read.json'))
    if answer is None:
        require(read is None, 'Respuesta leída perdida; no recrear')
        return None, False
    require(set(answer) == {'schema','context_sha256','question_id','question_sha256','answer_id','answer_text'}
            and answer['schema'] == ANSWER and answer['context_sha256'] == digest(ctx)
            and answer['question_id'] == q['question_id'] and answer['question_sha256'] == digest(q)
            and isinstance(answer['answer_id'],str) and AID.fullmatch(answer['answer_id']))
    text(answer['answer_text'],ctx['nonce'])
    if read is not None:
        require(read == _read_receipt(ctx,q,answer), 'Recibo de lectura de otra respuesta')
    return answer, read is not None

def _read_receipt(ctx,q,answer):
    return {'schema':READ,'context_sha256':digest(ctx),'question_id':q['question_id'],
            'question_sha256':digest(q),'answer_id':answer['answer_id'],'answer_sha256':hashlib.sha256(answer['answer_text'].encode()).hexdigest()}

def submit(path, question_id, question_text):
    require(isinstance(question_id,str) and QID.fullmatch(question_id))
    path=Path(path);ctx=load_context(path);text(question_text,ctx['nonce'])
    with locked(path.parent):
        unfinished(path,ctx)
        questions=_questions(path.parent,ctx)
        existing=next((q for q in questions if q['question_id']==question_id),None)
        if existing:
            require(existing['text']==question_text, 'ID de pregunta repetido con otro contenido')
            return public_question(path.parent,ctx,existing)
        for q in questions:
            _,read=_answer(path.parent,ctx,q)
            require(read, 'Ya hay una pregunta sin respuesta leída; conserva su ID')
        value={'schema':QUESTION,'context_sha256':digest(ctx),'job_id':ctx['job_id'],'nonce':ctx['nonce'],
               'question_id':question_id,'sequence':len(questions)+1,'kind':'factual','text':question_text}
        _publish(path.parent/(question_id+'.question.json'),value)
        return public_question(path.parent,ctx,value)

def public_question(directory,ctx,q):
    answer,read=_answer(directory,ctx,q)
    result={'schema':SCHEMA,'supported':True,'state':'READ' if read else ('AVAILABLE' if answer else 'PENDING'),
            'question_id':q['question_id'],'question_sha256':digest(q),'kind':'factual','text':q['text']}
    if answer:result.update(answer_id=answer['answer_id'],answer_sha256=hashlib.sha256(answer['answer_text'].encode()).hexdigest())
    return result

def inspect(path, expected):
    path=Path(path)
    if not path.exists() and not path.is_symlink():
        return {'schema':SCHEMA,'supported':False,'state':'NONE'}
    ctx=load_context(path,expected)
    with locked(path.parent):
        qs=_questions(path.parent,ctx)
        return public_question(path.parent,ctx,qs[-1]) if qs else {'schema':SCHEMA,'supported':True,'state':'NONE'}

def history(path, expected, *, cursor='', limit=50):
    """Independent bounded ACK history; does not consume the execution/log cursor."""
    path=Path(path)
    if not path.exists() and not path.is_symlink():
        return {'clarification_answers':[], 'clarification_cursor':'', 'clarification_has_more':False,
                'clarification_history_state':'NONE'}
    ctx=load_context(path,expected)
    require(isinstance(cursor,str) and len(cursor)<=256 and type(limit) is int and 1<=limit<=200)
    prefix='clarification:1:'+digest(ctx)+':'
    start=0
    if cursor:
        require(cursor.startswith(prefix) and re.fullmatch(r'[0-9]{1,12}',cursor[len(prefix):]),
                'Cursor de aclaración de otro contexto')
        start=int(cursor[len(prefix):])
    with locked(path.parent):
        questions=_questions(path.parent,ctx)
        require(start<=len(questions), 'Cursor fuera del historial retenido')
        end=min(start+min(limit,50),len(questions));answers=[]
        for q in questions[start:end]:
            answer,read=_answer(path.parent,ctx,q)
            if answer:
                answers.append({'schema':SCHEMA,'dispatch_id':ctx['dispatch_id'],'question_id':q['question_id'],
                    'question_sha256':digest(q),'answer_id':answer['answer_id'],
                    'answer_sha256':hashlib.sha256(answer['answer_text'].encode()).hexdigest(),
                    'answer_state':'READ' if read else 'AVAILABLE','acceptance':'NOT_INFERRED'})
        more=end<len(questions)
        return {'clarification_answers':answers,'clarification_cursor':prefix+str(end) if more else '',
                'clarification_has_more':more,'clarification_history_state':'OK'}


def deposit(path, expected, payload, *, create=True):
    """Create one immutable answer, or reconcile only an already present answer."""
    path=Path(path);ctx=load_context(path,expected)
    require(set(payload)=={'dispatch_id','question_id','expected_question_sha256','answer_id','answer_text'}
            and payload['dispatch_id']==ctx['dispatch_id'] and isinstance(payload['question_id'],str) and QID.fullmatch(payload['question_id'])
            and sha(payload['expected_question_sha256']) and isinstance(payload['answer_id'],str) and AID.fullmatch(payload['answer_id']))
    text(payload['answer_text'],ctx['nonce'])
    with locked(path.parent):
        qs=_questions(path.parent,ctx)
        q=next((q for q in qs if q['question_id']==payload['question_id']),None)
        require(q is not None and digest(q)==payload['expected_question_sha256'], 'Pregunta ausente o cambiada')
        old,read=_answer(path.parent,ctx,q)
        value={'schema':ANSWER,'context_sha256':digest(ctx),'question_id':q['question_id'],
               'question_sha256':digest(q),'answer_id':payload['answer_id'],'answer_text':payload['answer_text']}
        if old is not None:require(old==value,'La pregunta ya tiene otra respuesta')
        else:
            require(create, 'Depósito incierto sin archivo auténtico; no repetir por ausencia')
            unfinished(path,ctx)
            require(q==qs[-1], 'Pregunta obsoleta')
            _publish(path.parent/(q['question_id']+'.answer.json'),value)
        return {'schema':SCHEMA,'dispatch_id':ctx['dispatch_id'],'question_id':q['question_id'],
                'question_sha256':digest(q),'answer_id':payload['answer_id'],'answer_sha256':hashlib.sha256(value['answer_text'].encode()).hexdigest(),
                'answer_state':'READ' if read else 'AVAILABLE','acceptance':'NOT_INFERRED'}

def unfinished(path,ctx):
    result=Path(path).parents[2]/(ctx['job_id']+'.json')
    require(not result.exists() and not result.is_symlink(), 'Existe recibo final; no continuar aclaración')
    live_context(ctx)

def consume(path, question_id):
    path=Path(path);ctx=load_context(path);require(isinstance(question_id,str) and QID.fullmatch(question_id))
    with locked(path.parent):
        qs=_questions(path.parent,ctx)
        q=next((q for q in qs if q['question_id']==question_id),None)
        require(q is not None, 'Pregunta desconocida')
        unfinished(path,ctx)
        answer,_=_answer(path.parent,ctx,q)
        if answer is None:return None
        _publish(path.parent/(question_id+'.read.json'),_read_receipt(ctx,q,answer))
        return {'schema':SCHEMA,'question_id':question_id,'answer_id':answer['answer_id'],
                'answer_text':answer['answer_text'],'authority':'factual_data_only_not_permission'}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--context',required=True)
    sub=parser.add_subparsers(dest='command',required=True)
    ask=sub.add_parser('ask');ask.add_argument('--question-id',required=True);ask.add_argument('--text',required=True)
    read=sub.add_parser('read');read.add_argument('--question-id',required=True)
    for p in (ask,read):p.add_argument('--wait',action='store_true')
    args=parser.parse_args()
    try:
        if args.command=='ask':submit(args.context,args.question_id,args.text)
        while True:
            answer=consume(args.context,args.question_id)
            if answer is not None:print(json.dumps(answer,ensure_ascii=False));return 0
            if not args.wait:
                print(json.dumps({'schema':SCHEMA,'question_id':args.question_id,'state':'PENDING'}));return 3
            time.sleep(1)
    except (ClarificationError,OSError,ValueError,sqlite3.Error):
        print(json.dumps({'schema':SCHEMA,'state':'UNKNOWN','error':'No se pudo verificar la aclaración; conserva sus archivos y no repitas efectos.'}));return 2

# These helpers use the existing bridge journal, never a second database.
def journal_init(journal):
    with journal.connection() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS clarification_answers (
            answer_id TEXT PRIMARY KEY, dispatch_id TEXT NOT NULL, question_id TEXT NOT NULL,
            question_sha256 TEXT NOT NULL, fingerprint TEXT NOT NULL, binding_hash TEXT NOT NULL,
            state TEXT NOT NULL, result_json TEXT NOT NULL DEFAULT '{}',
            UNIQUE(dispatch_id, question_id))''')

def journal_get(journal, answer_id):
    with journal.connection() as c:
        row=c.execute('SELECT * FROM clarification_answers WHERE answer_id=?',(answer_id,)).fetchone()
        return dict(row) if row else None

def journal_claim(journal, request, binding_hash):
    p=request['payload'];fp=digest(request)
    with journal.connection() as c:
        c.execute('BEGIN IMMEDIATE')
        old=c.execute('SELECT * FROM clarification_answers WHERE answer_id=? OR (dispatch_id=? AND question_id=?)',
                      (p['answer_id'],p['dispatch_id'],p['question_id'])).fetchone()
        if old:
            require(old['answer_id']==p['answer_id'] and old['fingerprint']==fp and old['binding_hash']==binding_hash,
                    'Pregunta o respuesta ya ligadas a otro contenido')
            if old['state']!='BLOCKED':c.commit();return dict(old),False
            c.execute("UPDATE clarification_answers SET state='IN_FLIGHT' WHERE answer_id=?",(p['answer_id'],))
        else:
            c.execute('INSERT INTO clarification_answers(answer_id,dispatch_id,question_id,question_sha256,fingerprint,binding_hash,state) VALUES(?,?,?,?,?,?,?)',
                      (p['answer_id'],p['dispatch_id'],p['question_id'],p['expected_question_sha256'],fp,binding_hash,'IN_FLIGHT'))
        c.commit()
    return journal_get(journal,p['answer_id']),True

def journal_finish(journal, answer_id, state, result):
    require(state in ('AVAILABLE','READ','UNCERTAIN','BLOCKED'))
    with journal.connection() as c:
        c.execute('BEGIN IMMEDIATE')
        old=c.execute('SELECT state FROM clarification_answers WHERE answer_id=?',(answer_id,)).fetchone()
        require(old is not None)
        if old['state']=='READ' or old['state']=='AVAILABLE' and state!='READ':
            c.commit();return
        c.execute('UPDATE clarification_answers SET state=?,result_json=? WHERE answer_id=?',
                  (state,canonical(result).decode(),answer_id));c.commit()


if __name__=='__main__':
    sys.exit(main())
