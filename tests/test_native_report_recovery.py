"""Original terminal evidence recovery with the existing queue and journals."""
import json
from copy import deepcopy
import pytest
from orchestrator.native_executor import NativeExecutor
from orchestrator.native_report_recovery import recover, EVENT
from orchestrator.goal_runtime import Runtime
from orchestrator.goal_git import sha
from test_orchestrator import env
from test_native_executor_independent import native, native_queue, one_criterion_turn, ScriptRPC, identity_reply, THREAD
from test_goal_cycles import pilot, approve, dispatch, items, FILES


def test_rpc_keeps_optional_phase_for_terminal_validation():
    final = one_criterion_turn()['items'][0]
    final['item']['phase'] = None
    rpc = ScriptRPC([identity_reply(),
        ('thread/turns/list', {'data':[{'id':'turn-original','status':'completed'}], 'nextCursor':None}),
        ('thread/items/list', {'data':[final], 'nextCursor':None})])
    assert rpc.turn(THREAD, '/product', 'turn-original')['items'] == [final]


@pytest.mark.parametrize('point', ['after_read', 'after_closure', 'prior_binding'])
def test_recover_original_report_restart_without_dispatch(pilot, monkeypatch, point):
    x = pilot
    x.policy['commit_owner'] = 'aio'
    approve(x)
    job = dispatch(x)
    (x.repo/'booking.sql').write_text((FILES/'booking-first.sql').read_text())
    local = x.m.local_bridge
    machine = local.config.machine_id
    remote = x.m.queued_remote_job(machine,job)
    # Old reader wrongly discarded the same unphased response.
    x.rpc.turn_value = one_criterion_turn(); x.rpc.turn_value['items'] = []
    x.m.refresh_job(machine,remote['id'],'operator')
    original = local.adapter.native._row(remote['id'])
    report = json.loads(json.loads(original['result_json'])['evidence'][0]['content'])['report']
    assert report['report_error'] == 'FINAL_COUNT'
    source = x.m._closures().get(remote['id'])['receipt_sha256']
    base = sha(x.repo, 'HEAD')
    commit_key = 'cycle-commit:' + job
    x.rt.tick()
    assert sha(x.repo, 'HEAD') == base and items(x)[0]['state'] == 'running'
    assert not x.db.one('SELECT 1 FROM settings WHERE key=?', (commit_key,))
    assert not x.db.one("SELECT 1 FROM events WHERE job_id=? AND kind='goal_cycle_test'", (job,))
    x.rt.goals.pause(x.g, True)
    actual = one_criterion_turn()
    actual['items'][0]['item']['phase'] = None
    actual['items'][0]['item']['text'] = '```json\n'+actual['items'][0]['item']['text']+'\n```'
    x.rpc.turn_value = actual
    with pytest.raises(ValueError):
        recover(x.m,job,'0'*64,'ok@example.com')
    assert len(x.rpc.starts)==1 and not local.adapter.native._row(remote['id'])['report_recovery_json']
    if point == 'prior_binding':
        # A previous runtime may have persisted the original receipt binding before CAS.
        binding = json.dumps(dict(job=job, attempt=1, base=base, tree='a'*40, head='b'*40, receipt=source))
        with x.db.tx() as tx:
            tx.execute('INSERT INTO settings(key,value) VALUES(?,?)', (commit_key, binding))
        reads = list(x.rpc.reads)
        with pytest.raises(ValueError, match='ya fijó el recibo'):
            recover(x.m,job,source,'ok@example.com')
        assert x.rpc.reads == reads and len(x.rpc.starts) == 1
        assert x.db.one('SELECT value FROM settings WHERE key=?', (commit_key,))[0] == binding
        assert not x.db.one('SELECT 1 FROM settings WHERE key=?', ('native-report-recovery:'+job,))
        assert local.adapter.native._row(remote['id'])['result_json'] == original['result_json']
        assert x.m._closures().get(remote['id'])['receipt_sha256'] == source
        return
    if point=='after_read':
        real=local.journal.finish
        monkeypatch.setattr(local.journal,'finish',lambda *args: (_ for _ in ()).throw(OSError('crash')))
    else:
        real=x.m.refresh_job
        def interrupted(*args):
            real(*args)
            raise OSError('crash')
        monkeypatch.setattr(x.m,'refresh_job',interrupted)
    with pytest.raises(OSError): recover(x.m,job,source,'ok@example.com')
    if point=='after_read':monkeypatch.setattr(local.journal,'finish',real)
    else:monkeypatch.setattr(x.m,'refresh_job',real)
    local.adapter.native = NativeExecutor(local.journal)
    result = recover(x.m,job,source,'ok@example.com')
    assert recover(x.m,job,source,'ok@example.com')==result
    after = local.adapter.native._row(remote['id'])
    assert after['result_json']==original['result_json'] and after['native_json']==original['native_json']
    assert x.db.job(job)['status']=='succeeded' and x.db.job(job)['attempts']==1
    assert len(x.rpc.starts)==1 and not x.db.reservations()
    assert x.m._closures().get(remote['id'])['acceptance']=='NOT_REVIEWED'
    assert x.db.one('SELECT count(*) FROM events WHERE job_id=? AND kind=?',(job,EVENT))[0]==1
    x.rt = Runtime(x.cfg,x.db,None,x.m)
    x.rt.goals.pause(x.g,False);x.rt.tick()
    assert items(x)[0]['state']=='followup' and items(x)[0]['job']==job
    assert len(x.rpc.starts)==1 and items(x)[1]['attempt']==0
    evidence=json.loads(x.db.one("SELECT message FROM events WHERE job_id=? AND kind='goal_cycle_test'",(job,))[0])
    assert evidence['receipt'] == result['receipt']
    assert evidence['cases']==dict(cancelar_libera_hueco=False,solo_una_confirmacion=True)


def test_recovery_refuses_changed_request(native):
    from test_native_executor_independent import send, observe, ENDPOINT, THREAD, native_turn
    from orchestrator.native_executor import NativeExecutionError
    send(native)
    native.rpc.turn_value = native_turn(); native.rpc.turn_value['items'] = []
    observe(native)
    retained = deepcopy(native.retained)
    request = json.loads(retained['request_json'])
    request['payload']['criteria'] = ['Different requirement']
    retained['request_json'] = json.dumps(request)
    reads = len(native.rpc.reads)
    with pytest.raises(NativeExecutionError):
        native.executor.recover_report(ENDPOINT, THREAD, native.product, retained)
    assert len(native.rpc.reads) == reads and len(native.rpc.starts) == 1
