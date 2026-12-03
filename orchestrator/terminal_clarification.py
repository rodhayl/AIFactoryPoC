"""Close an obsolete factual wait, not its unknown historical delivery.

Offline, explicit reconciliation only. The existing job and bridge result must
both be terminal. The authentic question/context must still exist, with neither
an answer nor a read receipt. The original UNCERTAIN row is never rewritten.
No native response, file deposit, prompt, acceptance or permission is produced.
"""
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3

from . import backup, clarification_io as ci


def _sha(value):
    return hashlib.sha256(ci.canonical(value)).hexdigest()


def _terminal_job(ctx):
    path = backup.checked_path(ctx['execution_db'])
    ci.require([path.stat().st_dev, path.stat().st_ino] == ctx['db_identity'],
               'La DB original fue sustituida')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as c:
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA query_only=ON')
        row = c.execute('SELECT * FROM jobs WHERE id=?', (ctx['job_id'],)).fetchone()
        ci.require(row is not None and row['status'] in ('succeeded', 'failed')
                   and not row['cancel_requested'], 'El job no tiene cierre técnico auténtico')
        ci.require(all(row[k] == ctx[k] for k in ('nonce','project_id','agent_id','task_id','task_revision'))
                   and hashlib.sha256(row['criteria_json'].encode()).hexdigest() == ctx['criteria_sha256']
                   and hashlib.sha256((row['target_json'] or '{}').encode()).hexdigest() == ctx['target_sha256'],
                   'Identidad del job terminada distinta del contexto')
        return {'job_id':row['id'], 'status':row['status'],
                'context_sha256':ci.digest(ctx)}


def _proof(command, answer, owner):
    from .native_binding_migration import _terminal
    ci.require(_terminal(command), 'El recibo del mismo despacho aún no es terminal')
    request = json.loads(command['request_json'])
    identity = json.loads(owner['identity'])
    ci.require(identity == {k:request[k] for k in ('machine_id','authority_id')}
               and isinstance(owner['journal_id'],str) and owner['journal_id'],
               'El journal pertenece a otro propietario')
    from .remote_bridge import canonical
    ci.require(request.get('operation') == 'dispatch'
               and request.get('command_id') == request.get('idempotency_key') == command['command_id']
               and command['project_id'] == request['project_id']
               and command['fingerprint'] == hashlib.sha256(canonical(request)).hexdigest(),
               'La intención original del comando no coincide')
    ci.require(answer['dispatch_id'] == command['command_id']
               and answer['binding_hash'] == command['binding_hash']
               and answer['state'] in ('IN_FLIGHT','UNCERTAIN'))
    return {'command_sha256':_sha(command), 'answer_sha256':_sha(answer),
            'owner_sha256':_sha(owner), 'dispatch_id':command['command_id'],
            'answer_id':answer['answer_id'], 'question_id':answer['question_id'],
            'question_sha256':answer['question_sha256'],
            'thread_id':request['thread_id'], 'project_id':request['project_id'],
            'agent_id':request['agent_id'],
            'technical_status':json.loads(command['result_json'])['technical_status']}


def record_terminal_absence(journal, answer_id, context_path, *, controller_lock,
                            observed_at, operator):
    """Record immutable evidence permitting drainage, never claiming delivery.

    Call only in the existing offline maintenance boundary. A caller cannot
    declare absence/terminal state: this API reads them from original sources.
    Existing delivered answers must use the ordinary read-only ACK reconciliation.
    """
    ci.require(isinstance(operator,str) and 0 < len(operator.strip()) <= 500)
    try:
        stamp = datetime.fromisoformat(observed_at)
        ci.require(stamp.utcoffset() is not None)
    except (TypeError, ValueError):
        raise ci.ClarificationError('Falta fecha de observación con zona horaria') from None
    path = Path(context_path)
    ctx = ci.load_context(path)
    # Use exactly the original controller's lock, not a convenient empty file.
    expected_lock = Path(ctx['execution_db']).parent/'orchestrator.lock'
    ci.require(Path(controller_lock).absolute() == expected_lock.absolute(),
               'Lock de otro controlador')
    backup.checked_path(controller_lock)
    with backup.exclusive_locks([controller_lock]), ci.locked(path.parent), journal.connection() as c:
        c.execute('BEGIN IMMEDIATE')
        job = _terminal_job(ctx)
        answer = c.execute('SELECT * FROM clarification_answers WHERE answer_id=?', (answer_id,)).fetchone()
        ci.require(answer is not None)
        answer = dict(answer)
        command = c.execute('SELECT * FROM commands WHERE command_id=?', (answer['dispatch_id'],)).fetchone()
        ci.require(command is not None)
        command = dict(command)
        owner = dict(c.execute('SELECT key,value FROM owner'))
        proof = _proof(command,answer,owner)
        ci.require(proof['technical_status'] == job['status'], 'Job y comando tienen cierres distintos')
        ci.require(ctx['dispatch_id'] == command['command_id']
                   and ctx['binding_hash'] == command['binding_hash']
                   and ctx['thread_id'] == proof['thread_id']
                   and ctx['project_id'] == proof['project_id']
                   and ctx['agent_id'] == proof['agent_id'])
        question = next((q for q in ci._questions(path.parent,ctx)
                         if q['question_id'] == answer['question_id']), None)
        ci.require(question is not None and ci.digest(question) == answer['question_sha256'],
                   'La pregunta factual original no coincide')
        existing, read = ci._answer(path.parent,ctx,question)
        ci.require(existing is None and not read,
                   'Existe evidencia de entrega: concilia su ACK, no cierres por ausencia')
        c.execute('''CREATE TABLE IF NOT EXISTS terminal_clarification_closures (
            answer_id TEXT PRIMARY KEY, record_json TEXT NOT NULL, record_sha256 TEXT NOT NULL)''')
        previous = c.execute('SELECT * FROM terminal_clarification_closures WHERE answer_id=?', (answer_id,)).fetchone()
        if previous:
            record = json.loads(previous['record_json'])
            ci.require(_sha(record) == previous['record_sha256'] and record['proof'] == proof
                       and record['terminal_job'] == job, 'La conciliación previa ya no coincide')
            c.commit()
            return record
        record = {'schema':'aiorchestrator-terminal-clarification/1', 'proof':proof,
                  'terminal_job':job, 'observed_at':observed_at, 'operator':operator,
                  'closure':'TERMINAL_WITHOUT_DELIVERY_PROOF',
                  'delivery':'UNKNOWN', 'consumption':'NOT_PROVEN',
                  'reason':'El job original terminó y su helper no puede consumir respuestas nuevas',
                  'acceptance':'NOT_INFERRED'}
        c.execute('INSERT INTO terminal_clarification_closures VALUES (?,?,?)',
                  (answer_id,ci.canonical(record).decode(),_sha(record)))
        c.commit()
        return record


def answer_drained(connection, command, answer):
    """Use exact immutable audit; unrelated uncertainty still blocks migration."""
    if answer['state'] in ('AVAILABLE','READ','BLOCKED'):
        return True
    try:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='terminal_clarification_closures'").fetchone():
            return False
        found = connection.execute('SELECT record_json,record_sha256 FROM terminal_clarification_closures WHERE answer_id=?',
                                   (answer['answer_id'],)).fetchone()
        if found is None:
            return False
        record = json.loads(found[0])
        owner = dict(connection.execute('SELECT key,value FROM owner'))
        return (_sha(record) == found[1] and record['schema'] == 'aiorchestrator-terminal-clarification/1'
                and record['closure'] == 'TERMINAL_WITHOUT_DELIVERY_PROOF'
                and record['delivery'] == 'UNKNOWN' and record['consumption'] == 'NOT_PROVEN'
                and record['proof'] == _proof(command,answer,owner))
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        return False
