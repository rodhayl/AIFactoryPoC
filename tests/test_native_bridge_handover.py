"""The live bridge only reads terminal cache after an explicit owner handover."""
from dataclasses import replace
import pytest
from orchestrator import remote_bridge as rb
from orchestrator.native_binding_migration import record_handover
from test_remote_bridge import setup, request


def migrated(setup, *, record=True):
    service, adapter, old = setup
    service.handle(request())
    adapter.completed = True
    before = service.handle(request('results', 'read-old'))['result']
    new = replace(old, backend='codex', native_endpoint='ws://127.0.0.1:49000')
    def snapshot(binding):
        return dict(binding_hash=adapter.binding_hash(binding),project_id=binding.project_id,
                    agent_id=binding.agent_id,thread_id=binding.thread_id,project_path='/product')
    if record:
        record_handover(service.journal,snapshot(old),snapshot(new),
            {'observed_at':'2026-11-16T12:30:00+00:00','owner':'fixture-local-owner',
             'native_identity':{'thread_id':new.thread_id,'cwd':'/product',
                                'endpoint':new.native_endpoint,'agent_status':'idle'}})
    service.cfg=replace(service.cfg,bindings=(new,))
    service.bindings={new.key:new}
    def forbidden(*_args,**_kwargs):
        raise AssertionError('Historical read must not invoke any executor')
    adapter.observe=forbidden
    return service,adapter,new,before


@pytest.mark.parametrize('operation',['status','results'])
def test_handover_reads_original_terminal_bytes_and_sequence(setup,operation):
    service,adapter,new,before=migrated(setup)
    saved=service.journal.lookup('cmd1')
    after=service.handle(request(operation,'read-new'))['result']
    assert after==before and service.journal.lookup('cmd1')==saved
    assert adapter.calls==1
    with pytest.raises(rb.RemoteBridgeError): service.handle(request())
    assert adapter.calls==1


def test_changed_binding_without_handover_still_rejected(setup):
    service,*_=migrated(setup,record=False)
    with pytest.raises(rb.RemoteBridgeError): service.handle(request('results','new-read'))


def test_handover_does_not_bypass_disabled_bridge_or_project_scope(setup):
    service,*_=migrated(setup)
    service.cfg=replace(service.cfg,enabled=False)
    with pytest.raises(rb.RemoteBridgeError): service.handle(request('results','new-read'))


def test_legacy_binding_hash_bytes_ignore_absent_native_endpoint():
    from dataclasses import asdict
    legacy=rb.Binding('product','worker','thread','herdr')
    expected=asdict(legacy);expected.pop('native_endpoint')
    assert rb.binding_dict(legacy)==expected
