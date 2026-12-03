"""Operator withdrawal of an uncertain application test on an unloaded Codex thread."""

import hashlib
import json
import re
import time

from .control import canonical

PHASE = 'native_thread_retired'
APPLICATION_TEST = 'Encargo de prueba de aplicación recibido por el canal Git autorizado.'


def retire(service, dispatch_id, expected_thread_id, *, apply=False):
    from .native_executor import NativeExecutionError
    from .remote_bridge import require, RemoteBridgeError

    retained = service.journal.lookup(dispatch_id)
    require(retained is not None and retained['state'] in ('UNCERTAIN', 'WITHDRAWN'),
            'El despacho original no está retenido como incierto o retirado', 'CONFLICT')
    original = json.loads(retained['request_json'])
    binding = service.bindings.get(tuple(original[k] for k in ('project_id', 'agent_id', 'thread_id')))
    require(binding is not None and binding.backend == 'codex'
            and service.adapter.binding_hash(binding) == retained['binding_hash']
            and original['payload']['instructions'].startswith(APPLICATION_TEST + ' '),
            'El despacho no corresponde a una prueba de aplicación Codex del vínculo original', 'CONFLICT')
    native = service.adapter.native
    row = native._row(dispatch_id)
    require(row is not None and row['state'] == 'IN_FLIGHT' and row['turn_id'] is None
            and row['start_json'] == '{}' and row['thread_id'] == binding.thread_id
            and row['endpoint'] == binding.native_endpoint
            and row['cwd'] == str(service.adapter.validate(binding).path.resolve()),
            'Falta la intención nativa original sin acuse', 'CONFLICT')
    thread_id = row['execution_thread_id'] or row['thread_id']
    require(thread_id == expected_thread_id, 'El hilo original no coincide con la confirmación', 'CONFLICT')
    if retained['state'] == 'WITHDRAWN':
        return json.loads(retained['result_json'])
    rpc = native.rpc_factory(row['endpoint'])
    try:
        if row['ack_recovery_since'] is not None:
            require(rpc.recover_turn(thread_id, row['cwd'], row['prompt_sha256'], row['ack_recovery_since']) is None,
                    'El turno original se puede conciliar por su recibo nativo', 'CONFLICT')
        archived = rpc.retire_unloaded(thread_id, row['cwd'], apply=apply)
    except NativeExecutionError as exc:
        raise RemoteBridgeError(str(exc), 'BLOCKED') from None
    if not apply:
        return {'dispatch_id': dispatch_id, 'thread_id': thread_id, 'already_archived': archived, 'applied': False}
    require(archived, 'Codex no confirmó que el hilo quedó archivado')
    evidence = canonical({
        'source': PHASE, 'dispatch_id': dispatch_id, 'machine_id': original['machine_id'],
        'project_id': original['project_id'], 'agent_id': original['agent_id'],
        'thread_id': binding.thread_id, 'archived_thread_id': thread_id,
        'history_outcome': 'UNKNOWN', 'archived_and_unloaded': True,
        'observed_at': time.time(),
    }).decode()
    result = {'dispatch_id': dispatch_id, 'technical_status': 'unknown', 'phase': PHASE,
              'summary': 'Prueba retirada con el hilo original archivado. Resultado histórico desconocido.',
              'evidence': [{'id': 'withdrawal:' + dispatch_id, 'kind': 'result', 'content': evidence,
                            'sha256': hashlib.sha256(evidence.encode()).hexdigest()}],
              'acceptance': 'NOT_INFERRED', 'cursor': '', 'has_more': False}
    if row['execution_thread_id']:
        result['execution_thread_id'] = row['execution_thread_id']
    with service.journal.connection() as c:
        c.execute('BEGIN IMMEDIATE')
        # The same authority lock used by the bridge holds during this operator action.
        # Preserve the native intent and original acknowledgement fields verbatim.
        saved = c.execute("""UPDATE commands SET state='WITHDRAWN',result_json=?
                            WHERE command_id=? AND state='UNCERTAIN' AND fingerprint=?
                            AND EXISTS (SELECT 1 FROM native_turns WHERE command_id=? AND state='IN_FLIGHT'
                                        AND turn_id IS NULL AND start_json='{}' AND fingerprint=?)""",
                          (canonical(result).decode(), dispatch_id, retained['fingerprint'],
                           dispatch_id, row['fingerprint']))
        require(saved.rowcount == 1, 'El despacho cambió durante la retirada', 'CONFLICT')
        c.commit()
    return result


def verified_withdrawal(remote, closure):
    if (remote['backend'] != 'codex' or remote['status'] != 'unknown' or remote.get('last_error')
            or not closure or not closure['integrity'] or closure['identity'] != remote['identity']
            or closure['technical_status'] != 'unknown' or closure['acceptance'] != 'NOT_REVIEWED'):
        return False
    value = remote.get('result') or {}
    if (value.get('phase') != PHASE or value.get('receipt_id') != closure['receipt_id']
            or value.get('sequence') != closure['sequence'] or not closure.get('receipt')):
        return False
    items = closure['receipt']['evidence']
    if len(items) != 1 or items[0]['kind'] != 'result' or items[0]['id'] != 'withdrawal:' + remote['id']:
        return False
    try:
        evidence = json.loads(items[0]['content'])
        identity = remote['identity']
        archived = value.get('execution_thread_id') or identity['thread_id']
        if not isinstance(archived, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', archived):
            return False
        if archived != identity['thread_id']:
            from .native_executor import OPEN_PROJECT_SESSION
            if remote.get('session_policy') != OPEN_PROJECT_SESSION:
                return False
        return (evidence['source'] == PHASE and evidence['archived_and_unloaded'] is True
                and evidence['history_outcome'] == 'UNKNOWN' and evidence['archived_thread_id'] == archived
                and all(evidence[key] == identity[key] for key in
                        ('dispatch_id', 'machine_id', 'project_id', 'agent_id', 'thread_id')))
    except (KeyError, TypeError, ValueError):
        return False
