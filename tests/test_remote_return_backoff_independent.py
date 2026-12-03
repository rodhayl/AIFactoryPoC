from concurrent.futures import ThreadPoolExecutor
import threading
from test_remote_machines import manager
from test_remote_return_backoff import begin, sends
from orchestrator.remote_machines import RemoteMachineError

def test_two_concurrent_failed_reads_only_advance_once(manager):
    now,jid=begin(manager)
    barrier=threading.Barrier(2)
    def fail(*args, **kwargs):
        barrier.wait(timeout=5)
        raise RemoteMachineError('transport','synthetic')
    manager.transport.call=fail
    with ThreadPoolExecutor(2) as pool:
        futures=[pool.submit(manager.refresh_job,'machine',jid,'review') for _ in range(2)]
        for f in futures:f.result(timeout=5)
    row=manager.store.job(jid)
    assert row['return_failures']==1
    assert row['return_next_check']==1060
    assert row['status']=='sent'
    assert len(sends(manager))==1
