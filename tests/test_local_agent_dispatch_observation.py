"""Local dispatch and observation share the existing owner lock, not a new queue."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from test_orchestrator import env
from test_local_agent_bridge import local, enqueue


@pytest.mark.parametrize('observer', ['duplicate', 'refresh'])
def test_observation_waits_for_original_local_dispatch(local, observer):
    x = local
    first = enqueue(x, 'concurrent-local-first')
    peer = enqueue(x, 'concurrent-local-peer')
    assert x.db.reserve_next() == first
    original_call = x.m._call
    persisted, proceed, observing = Event(), Event(), Event()

    def held_call(machine, project, operation, **kwargs):
        if operation == 'dispatch':
            persisted.set()
            assert proceed.wait(5)
        return original_call(machine, project, operation, **kwargs)

    def observe():
        observing.set()
        if observer == 'duplicate':
            return x.m.dispatch_queued(first)
        remote = x.m.queued_remote_job('local-primary', first)
        return x.m.refresh_job('local-primary', remote['id'], 'owner')

    x.m._call = held_call
    with ThreadPoolExecutor(2) as pool:
        primary = pool.submit(x.m.dispatch_queued, first)
        assert persisted.wait(5)
        observed = pool.submit(observe)
        assert observing.wait(5)
        # The observation cannot project an incomplete local call as uncertain.
        assert x.db.intent(first, 'send_prompt')['state'] == 'in_flight'
        proceed.set()
        primary.result(timeout=5)
        observed.result(timeout=5)
    remote = x.m.queued_remote_job('local-primary', first)
    assert len(x.h.prompts) == 1
    assert x.m.local_bridge.journal.lookup(remote['id'])['state'] == 'DELIVERED'
    assert x.db.job(first)['attempts'] == 1
    assert x.db.job(peer)['attempts'] == 0
    assert {r['job_id'] for r in x.db.reservations()} == {first}
    assert x.m._closures().get(remote['id'])['acceptance'] == 'NOT_REVIEWED'
