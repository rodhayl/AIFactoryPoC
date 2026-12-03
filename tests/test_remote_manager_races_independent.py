"""Independent concurrency contract tests. Synthetic in-process transport only."""
import threading
from concurrent.futures import ThreadPoolExecutor
from test_remote_machines import manager, ready, job_payload, FakeBridge


def test_late_older_refresh_cannot_overwrite_newer_technical_state(manager):
    ready(manager)
    job=manager.dispatch('machine',job_payload(),'dispatch-key-00001','owner')
    first_started=threading.Event(); release_first=threading.Event()
    underlying=manager.transport.call
    count=0
    lock=threading.Lock()
    def call(machine,request,secret):
        nonlocal count
        if request['operation']!='results':return underlying(machine,request,secret)
        with lock:
            count+=1; index=count
        if index==1:
            first_started.set(); assert release_first.wait(5)
        value=underlying(machine,request,secret)
        value['result']['sequence']=index
        value['result']['receipt_id']=f'receipt-{index}'
        value['result']['technical_status']='running' if index==1 else 'succeeded'
        return value
    manager.transport.call=call
    with ThreadPoolExecutor(2) as pool:
        older=pool.submit(manager.refresh_job,'machine',job['id'],'reader-old')
        assert first_started.wait(5)
        newer=pool.submit(manager.refresh_job,'machine',job['id'],'reader-new')
        assert newer.result(5)['status']=='succeeded'
        release_first.set();older.result(5)
    closure=manager._closures().get(job['id'])
    retained=manager.store.job(job['id'])
    assert closure['sequence']==2 and closure['technical_status']=='succeeded'
    assert retained['status']=='succeeded'
    assert retained['result']['sequence']==2


def test_late_dispatch_ack_cannot_overwrite_completed_result(manager):
    ready(manager)
    started=threading.Event();release=threading.Event()
    underlying=manager.transport.call
    def call(machine,request,secret):
        if request['operation']=='dispatch':
            started.set();assert release.wait(5)
        return underlying(machine,request,secret)
    manager.transport.call=call
    with ThreadPoolExecutor(2) as pool:
        sending=pool.submit(manager.dispatch,'machine',job_payload(),'dispatch-key-00001','owner')
        assert started.wait(5)
        job=manager.list_jobs('machine')[0]
        refreshed=manager.refresh_job('machine',job['id'],'reader')
        assert refreshed['status']=='succeeded'
        release.set();sending.result(5)
    retained=manager.store.job(job['id'])
    assert retained['status']=='succeeded'
    assert retained['revision']==refreshed['revision']
    assert manager._closures().get(job['id'])['technical_status']=='succeeded'
