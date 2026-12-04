"""Explicit recovery of an original local cycle report; never dispatches work."""
import json
from .goal_cycle_commit import COMMIT_KEY_PREFIX
from .goals import enc, need
from .goal_cycles import for_job

EVENT = 'native_report_recovered'
STOP = 'Retorno técnico fallido; el operador debe revisar el intento original.'


def applied(manager, job, remote, closure, execution):
    """Only a locally verified recovery can revise the original technical reading."""
    row = manager.db.one('SELECT message FROM events WHERE job_id=? AND kind=?', (job['id'], EVENT))
    if not row:
        return execution
    record = json.loads(row[0])
    if (execution.get('policy') != 'native_execution' or execution.get('receipt_sha256') != record['source_receipt']
            or closure['receipt_sha256'] != record['receipt'] or remote['id'] != record['dispatch']):
        return execution
    local = manager.local_runtime(remote['machine_id'])
    need(local and local.binding.backend == 'codex', 'La recuperación requiere el propietario local original.')
    original = local.adapter.native._row(remote['id'])
    need(original, 'Falta el intento nativo original.')
    saved = local.adapter.native._recovered_result(original)
    need(saved and saved['native_report_recovery']['source_sha256'] == record['source_result']
         and saved['evidence'] == closure['receipt']['evidence'], 'La recuperación no coincide con el retorno conservado.')
    return dict(execution, receipt_sha256=record['receipt'], technical_status=closure['technical_status'],
                original_receipt_sha256=record['source_receipt'])


def recover(manager, job_id, expected_receipt_sha256, by):
    """Operator action on a paused goal; restart repeats observation, not execution."""
    db = manager.db
    job = db.job(job_id)
    need(job, 'No existe el encargo original.')
    q = for_job(db, job)
    need(q and q['paused'] and q['created_by'] == by
         and json.loads(q['authority'])['cycle'].get('commit_owner') == 'aio',
         'Sólo el responsable puede recuperar el retorno de su ciclo local pausado.')
    item = db.one('SELECT * FROM goal_items WHERE goal=? AND job=?', (q['id'], job_id))
    need(item and item['state'] == 'running', 'La tarjeta original ya no está pendiente de comprobación.')
    target = json.loads(job['target_json'])
    local = manager.local_runtime(target['machine_id'])
    need(local and local.binding.backend == 'codex', 'Se requiere el ejecutor nativo local original.')
    with local.lock:
        remote = manager.queued_remote_job(target['machine_id'], job_id)
        need(remote and local.adapter._job(remote['id'])['id'] == job_id, 'El despacho original cambió.')
        key = 'native-report-recovery:' + job_id
        intent = dict(source_receipt=expected_receipt_sha256, dispatch=remote['id'], by=by)
        with db.tx() as tx:
            need(not tx.execute('SELECT 1 FROM settings WHERE key=?', (COMMIT_KEY_PREFIX + job_id,)).fetchone(),
                 'AIO ya fijó el recibo para este commit; conserva el retorno original.')
            saved = tx.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
            if saved:
                need(json.loads(saved[0]) == intent, 'La recuperación ya corresponde a otro recibo.')
            else:
                closure = manager._closures().get(remote['id'])
                need(job['status'] == 'failed' and closure['integrity'] and closure['acceptance'] == 'NOT_REVIEWED'
                     and closure['receipt_sha256'] == expected_receipt_sha256,
                     'El recibo fallido cambió o ya tiene decisión humana.')
                tx.execute('INSERT INTO settings(key,value) VALUES(?,?)', (key, enc(intent)))
        retained = local.journal.lookup(remote['id'])
        need(retained and retained['state'] == 'RECONCILED', 'Falta el intento terminal original.')
        result = local.adapter.native.recover_report(local.config.native_endpoint, local.config.thread_id,
                                                     local.config.project_path, retained)
        # Same journal/sequence/closure path as ordinary observations. Old receipts remain retained.
        local.journal.finish(remote['id'], 'RECONCILED', dict(result, local_job_id=job_id))
        manager.refresh_job(target['machine_id'], remote['id'], by)
        remote = manager.queued_remote_job(target['machine_id'], job_id)
        closure = manager._closures().get(remote['id'])
        need(closure['integrity'] and closure['receipt']['evidence'] == result['evidence']
             and closure['technical_status'] == 'succeeded' and closure['acceptance'] == 'NOT_REVIEWED',
             'Falta conciliar el informe recuperado por el flujo normal.')
        record = dict(intent, receipt=closure['receipt_sha256'], source_result=result['native_report_recovery']['source_sha256'])
        with db.tx() as tx:
            old = tx.execute('SELECT message FROM events WHERE job_id=? AND kind=?', (job_id, EVENT)).fetchone()
            need(not old or json.loads(old[0]) == record, 'La recuperación registrada cambió.')
            if not old:
                db.event(job_id, EVENT, enc(record), tx)
            manager._sync_queue_job(remote)
            need(db.job(job_id)['status'] == 'succeeded', 'Falta proyectar el retorno del mismo intento.')
            tx.execute('DELETE FROM settings WHERE key=? AND value=?', ('cycle-stop:'+q['id'], STOP))
        return record
