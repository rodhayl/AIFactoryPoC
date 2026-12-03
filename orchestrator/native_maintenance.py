"""Finite post-receipt maintenance gate, not a scheduler or executor.

The same-owner deployment job cannot relocate its active journal. A separately
supervised finite maintenance process waits for its exact terminal receipt and
real native idle state. This read-only function verifies the boundary before
the existing offline relocation/handover APIs. It never stops a service, polls
a network, releases a reservation, sends a prompt, or accepts delivery.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from . import backup
from .local_state_migration import need, _rows, _queue_drained
from .native_binding_migration import _evidence
from .remote_closure import receipt_payload
from .remote_bridge import canonical


@contextmanager
def _read(path):
    path = backup.checked_path(path)
    connection = sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute('PRAGMA query_only=ON'); connection.execute('BEGIN')
        yield connection
    finally:
        connection.close()


def maintenance_preflight(cfg, machine_id, *, job_id, dispatch_id, receipt_sha256,
                          expected_owner_sha256, evidence, now=None):
    """Check exact terminal anchor, unchanged owner, drained queues and fresh idle.

    No 'latest succeeded job', timestamp-only sleep, documentary report or
    NOT_REVIEWED/ACCEPTED inference substitutes for these facts. Run once when
    the anchor has completed, then again inside the unchanged stopped-service
    maintenance boundary immediately before writes. The caller must preserve
    that boundary through backup, relocation, handover and atomic config edit.
    """
    configs = [cfg.local_agent_bridge,*getattr(cfg,'local_project_bridges',())]
    matches = [item for item in configs if item and item.machine_id == machine_id]
    need(len(matches) == 1,'Propietario no configurado de forma única')
    local = matches[0]
    _evidence(evidence,{'thread_id':local.thread_id,'project_path':local.project_path})
    stamp = datetime.fromisoformat(evidence['observed_at'])
    current = now or datetime.now(timezone.utc)
    need(current.utcoffset() is not None and 0 <= (current-stamp).total_seconds() <= 120,
         'La identidad nativa debe observarse de nuevo en esta frontera')
    with _read(cfg.data_dir/'app.sqlite') as c:
        job = c.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone()
        need(job is not None and job['status'] in ('succeeded','failed') and not job['cancel_requested'],
             'El job de despliegue sigue activo o no tiene cierre técnico')
        target = json.loads(job['target_json'] or '{}')
        identity = {k:getattr(local,k) for k in ('machine_id','project_id','agent_id','thread_id')}
        need(target.get('mode') == 'remote_machine' and all(target.get(k) == v for k,v in identity.items())
             and job['project_id'] == local.project_id and job['agent_id'] == local.agent_id,
             'El job pertenece a otra identidad')
        execution = json.loads(job['result_json'] or '{}').get('execution',{})
        need(execution.get('state') == 'finished' and execution.get('turn_released') is True
             and execution.get('dispatch_id') == dispatch_id and execution.get('receipt_sha256') == receipt_sha256
             and execution.get('technical_status') == job['status'],
             'Falta cierre y liberación del despacho exacto')
        _queue_drained(c,local)
        pin = c.execute('SELECT value FROM settings WHERE key=?',('local_agent_bridge.owner:'+machine_id,)).fetchone()
        need(pin is not None and hashlib.sha256(pin[0].encode()).hexdigest() == expected_owner_sha256,
             'El pin de propietario cambió')
        owner = json.loads(pin[0])
        need(all(owner[k] == getattr(local,k) for k in (*identity,'project_path')))
        identity.update(task_id=job['task_id'],dispatch_id=dispatch_id)
    with _read(cfg.data_dir/'remote-machines.sqlite') as c:
        row = c.execute('SELECT data FROM remote_jobs WHERE id=?',(dispatch_id,)).fetchone()
        remote = json.loads(row[0]) if row else {}
        need(remote.get('primary_job_id') == job_id and remote.get('identity') == identity
             and remote.get('status') == job['status'] and not remote.get('last_error'),
             'El despacho retenido no coincide o conserva un error')
    with _read(cfg.data_dir/'remote-closure.sqlite') as c:
        closure = c.execute('SELECT * FROM remote_closures WHERE dispatch_id=?',(dispatch_id,)).fetchone()
        need(closure is not None and json.loads(closure['identity_json']) == identity
             and closure['receipt_sha256'] == receipt_sha256 and closure['technical_status'] == job['status'])
        saved = c.execute('SELECT * FROM remote_closure_receipts WHERE dispatch_id=? AND receipt_id=?',
                          (dispatch_id,closure['receipt_id'])).fetchone()
        need(saved is not None and saved['sha256'] == receipt_sha256
             and hashlib.sha256(saved['body'].encode()).hexdigest() == receipt_sha256,
             'El recibo retenido perdió integridad')
        receipt = json.loads(saved['body']); receipt_payload(identity,receipt)
        need(receipt['receipt_id'] == closure['receipt_id'] and receipt['sequence'] == closure['sequence']
             and receipt['technical_status'] == job['status']
             and (receipt['control']['state'] if receipt['control'] else None) == closure['control_state']
             and saved['sequence'] == receipt['sequence']
             and remote.get('result',{}).get('receipt_id') == receipt['receipt_id']
             and remote.get('result',{}).get('sequence') == receipt['sequence'],
             'El recibo ya no es el estado vigente del mismo despacho')
    journal = Path(owner['journal_path'])
    expected = Path(local.state_dir) if local.state_dir else cfg.data_dir/'local-agent-bridge'
    if local is not cfg.local_agent_bridge and not local.state_dir:
        expected = cfg.data_dir/'local-project-bridges'/machine_id
    need(journal == expected/'journal.sqlite','La ruta retenida no es el estado configurado')
    backup.checked_path(journal)
    journal_owner, logical = _rows(journal,drained=True)
    need(journal_owner['journal_id'] == owner['journal_id']
         and json.loads(journal_owner['identity']) == {k:owner[k] for k in ('machine_id','authority_id')},
         'El journal pertenece a otro propietario')
    with _read(journal) as c:
        command = c.execute('SELECT * FROM commands WHERE command_id=?',(dispatch_id,)).fetchone()
        need(command is not None,'El journal ya no conserva el despacho ancla')
        request = json.loads(command['request_json'])
        result = json.loads(command['result_json'])
        need(all(request.get(k) == identity[k] for k in ('machine_id','project_id','agent_id','thread_id'))
             and request.get('authority_id') == owner['authority_id']
             and request.get('command_id') == request.get('idempotency_key') == dispatch_id
             and request.get('operation') == 'dispatch' and command['project_id'] == local.project_id
             and command['fingerprint'] == hashlib.sha256(canonical(request)).hexdigest(),
             'La intención original del journal no coincide')
        returned = {k:v for k,v in remote.get('result',{}).items() if k not in ('receipt_id','sequence')}
        need(result == returned and result.get('local_job_id') == job_id
             and command['sequence'] == receipt['sequence']
             and command['receipt_hash'] == hashlib.sha256(canonical(result)).hexdigest(),
             'El resultado del journal no coincide con el retorno vigente')
    return {'schema':'aiorchestrator-native-maintenance-preflight/1','job_id':job_id,
            'dispatch_id':dispatch_id,'receipt_sha256':receipt_sha256,
            'owner_sha256':expected_owner_sha256,'journal_logical_sha256':logical,
            'evidence':evidence,'acceptance':'NOT_INFERRED','writes_performed':False}
