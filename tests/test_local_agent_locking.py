"""Independent tests of the final local observation lock boundary."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, get_ident
import pytest
from test_orchestrator import env
from test_local_agent_bridge import local, enqueue, receipt
from test_remote_machines import FakeBridge, ready, job_payload
from orchestrator.local_agent_bridge import LocalAgentBridge


class TrackingLock:
    """Original RLock, plus observable attempts and bounded test cleanup."""
    def __init__(self, lock, observer_id, attempted):
        self.lock, self.observer_id, self.attempted = lock, observer_id, attempted
    def __enter__(self):
        if self.observer_id and get_ident() == self.observer_id[0]:
            self.attempted.set()
        assert self.lock.acquire(timeout=3), 'Existing lock order deadlocked'
        return self
    def __exit__(self, *exc):
        self.lock.release()


@pytest.mark.parametrize('observer', ['duplicate', 'refresh'])
@pytest.mark.parametrize('lost', [False, True])
def test_concurrent_observer_waits_and_lost_response_is_never_replayed(local, observer, lost):
    x = local
    first, peer = [enqueue(x, f'final-observation-{i}') for i in range(2)]
    assert x.db.reserve_next() == first
    x.h.lose_response = lost
    started, proceed, attempted = Event(), Event(), Event()
    observer_id = []
    original_call = x.m._call
    x.m.local_bridge.lock = TrackingLock(x.m.local_bridge.lock, observer_id, attempted)
    def held_call(machine, project, operation, **kwargs):
        if operation == 'dispatch':
            started.set()
            assert proceed.wait(5)
        return original_call(machine, project, operation, **kwargs)
    def observe():
        observer_id.append(get_ident())
        if observer == 'duplicate':
            return x.m.dispatch_queued(first)
        remote = x.m.queued_remote_job('local-primary', first)
        return x.m.refresh_job('local-primary', remote['id'], 'owner')
    x.m._call = held_call
    with ThreadPoolExecutor(2) as pool:
        primary = pool.submit(x.m.dispatch_queued, first)
        assert started.wait(5)
        observed = pool.submit(observe)
        try:
            assert attempted.wait(5)
            assert not observed.done()
            assert x.db.intent(first, 'send_prompt')['state'] == 'in_flight'
            assert not x.h.prompts
        finally:
            proceed.set()
        primary.result(timeout=5)
        observed.result(timeout=5)
    remote = x.m.queued_remote_job('local-primary', first)
    assert len(x.h.prompts) == 1
    assert x.db.job(first)['attempts'] == 1
    assert x.db.job(peer)['attempts'] == 0
    assert {r['job_id'] for r in x.db.reservations()} == {first}
    assert x.m.local_bridge.journal.lookup(remote['id'])['state'] == ('UNCERTAIN' if lost else 'DELIVERED')
    x.m.local_bridge = LocalAgentBridge(x.m, x.h)
    x.m.local_bridge.register()
    x.m.dispatch_queued(first)
    assert len(x.h.prompts) == 1
    assert x.db.reserve_next() is None
    receipt(x, first)
    x.m.refresh_job('local-primary', remote['id'], 'owner')
    assert x.db.job(first)['status'] == 'succeeded'
    assert x.m._closures().get(remote['id'])['acceptance'] == 'NOT_REVIEWED'
    assert x.db.reserve_next() == peer


def test_other_machine_transport_can_verify_dispatch_and_refresh_during_local_send(local):
    x = local
    x.m.transport = FakeBridge()
    def secret(mid):
        assert mid == 'machine'
        return b'x' * 32
    x.m.secret_provider = secret
    remote_machine = ready(x.m)
    first = enqueue(x, 'final-independent-https')
    assert x.db.reserve_next() == first
    started, proceed = Event(), Event()
    original_call = x.m._call
    def held_call(machine, project, operation, **kwargs):
        if machine['id'] == 'local-primary' and operation == 'dispatch':
            started.set()
            # Hold this transport until the independent operation completes;
            # the contract is lock isolation, not a two-second disk SLA.
            assert proceed.wait(30)
        return original_call(machine, project, operation, **kwargs)
    def remote_flow():
        x.m.verify('machine', remote_machine['revision'], 'owner', 'final-remote-verify')
        remote = x.m.dispatch('machine', job_payload(), 'final-remote-dispatch', 'owner')
        x.m.refresh_job('machine', remote['id'], 'owner')
    x.m._call = held_call
    with ThreadPoolExecutor(2) as pool:
        primary = pool.submit(x.m.dispatch_queued, first)
        assert started.wait(15)
        other = pool.submit(remote_flow)
        try:
            other.result(timeout=15)
            assert not x.h.prompts
            assert not primary.done()
        finally:
            proceed.set()
        primary.result(timeout=15)
    assert len(x.h.prompts) == 1
    assert [r['operation'] for r in x.m.transport.calls] == ['capabilities', 'capabilities', 'dispatch', 'results']


def test_verify_and_dispatch_share_one_lock_order(local):
    x = local
    first = enqueue(x, 'final-verify-concurrency')
    assert x.db.reserve_next() == first
    machine = x.m.get_machine('local-primary')
    started, proceed, attempted = Event(), Event(), Event()
    observer_id = []
    original_call = x.m._call
    x.m.local_bridge.lock = TrackingLock(x.m.local_bridge.lock, observer_id, attempted)
    def held_call(machine, project, operation, **kwargs):
        if operation == 'capabilities':
            started.set()
            assert proceed.wait(5)
        return original_call(machine, project, operation, **kwargs)
    def dispatch():
        observer_id.append(get_ident())
        return x.m.dispatch_queued(first)
    x.m._call = held_call
    with ThreadPoolExecutor(2) as pool:
        verified = pool.submit(x.m.verify, 'local-primary', machine['revision'], 'owner', 'final-local-verify')
        assert started.wait(5)
        sent = pool.submit(dispatch)
        try:
            assert attempted.wait(5)
            assert not sent.done()
        finally:
            proceed.set()
        verified.result(timeout=5)
        sent.result(timeout=5)
    assert len(x.h.prompts) == 1
    assert x.db.job(first)['attempts'] == 1
