"""Independent CONTROL correlation and cursor checks. Synthetic data only."""
import pytest
from test_remote_machines import manager,ready,job_payload


def control_result(manager):
    manager.transport.backend='control'
    ready(manager)
    job=manager.dispatch('machine',job_payload(),'dispatch-key-00001','owner')
    original=manager.transport.call
    sequence=[0]
    def call(machine,request,secret):
        answer=original(machine,request,secret)
        if request['operation']=='results':
            sequence[0]+=1
            answer['result'].update(sequence=sequence[0],receipt_id='r'+str(sequence[0]),technical_status='unknown',
                control={'state':'OBSERVED','control_sha256':'a'*64,'acceptance_id':None,'executor_id':None,'receipt_sha256':None,'declaration':None},
                cursor='cursor-'+str(sequence[0]),has_more=True)
        return answer
    manager.transport.call=call
    return job,call


def test_control_results_consumes_previous_valid_cursor(manager):
    job,_=control_result(manager)
    first=manager.refresh_job('machine',job['id'],'owner')
    assert not first['last_error']
    manager.refresh_job('machine',job['id'],'owner')
    reads=[x for x in manager.transport.calls if x['operation']=='results']
    assert reads[1]['payload'].get('cursor')=='cursor-1'


def test_invalid_first_control_receipt_cannot_poison_pinned_identity(manager):
    job,underlying=control_result(manager)
    def corrupt(machine,request,secret):
        answer=underlying(machine,request,secret)
        if request['operation']=='results':
            answer['result']['evidence'][0]['sha256']='b'*64
        return answer
    manager.transport.call=corrupt
    first=manager.refresh_job('machine',job['id'],'owner')
    assert first['last_error']
    assert 'control_sha256' not in manager.store.job(job['id'])['identity']
    with pytest.raises(ValueError):
        manager._closures().get(job['id'])


def test_valid_first_control_receipt_binds_hash_and_rejects_change(manager):
    job,underlying=control_result(manager)
    first=manager.refresh_job('machine',job['id'],'owner')
    assert first['identity']['control_sha256']=='a'*64
    before=manager._closures().get(job['id'])
    def changed(machine,request,secret):
        answer=underlying(machine,request,secret)
        if request['operation']=='results':answer['result']['control']['control_sha256']='b'*64
        return answer
    manager.transport.call=changed
    second=manager.refresh_job('machine',job['id'],'owner')
    assert second['last_error']
    assert manager._closures().get(job['id'])==before
