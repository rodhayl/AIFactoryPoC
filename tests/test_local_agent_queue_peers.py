"""Regression for several admitted jobs sharing the existing local owner.

Real SQLite and bridge journal; inert Herdr means no live agent, service or model.
"""
import pytest

from orchestrator.remote_bridge import RemoteBridgeError
from test_local_agent_bridge import local, enqueue, receipt
from test_orchestrator import env


def test_three_unsent_peers_use_the_same_queue_serially(local):
    x = local
    jobs = [enqueue(x, f'peer-request-{i:05d}') for i in range(3)]
    for index, jid in enumerate(jobs):
        assert x.db.reserve_next() == jid
        x.m.dispatch_queued(jid)
        assert len(x.h.prompts) == index + 1
        assert x.db.job(jid)['attempts'] == 1
        assert {r['job_id'] for r in x.db.reservations()} == {jid}
        assert x.db.reserve_next() is None
        for pending in jobs[index + 1:]:
            assert x.db.job(pending)['status'] == 'queued'
            assert x.db.job(pending)['attempts'] == 0
        remote = x.m.queued_remote_job('local-primary', jid)
        x.m.dispatch_queued(jid)
        assert len(x.h.prompts) == index + 1
        receipt(x, jid)
        x.m.refresh_job('local-primary', remote['id'], 'owner')
        assert x.db.job(jid)['status'] == 'succeeded'
        assert not x.db.reservations()
        closure = x.m._closures().get(remote['id'])
        assert closure['acceptance'] == 'NOT_REVIEWED'
        assert not closure['dependency_satisfied']
    assert len(x.db.jobs()) == 3
    assert len(x.h.prompts) == 3


@pytest.mark.parametrize('kind', ['active', 'uncertain', 'queued-attempt', 'queued-sent',
                                  'queued-intent', 'queued-missing-intent', 'queued-reservation'])
def test_nonterminal_peer_without_unsent_proof_still_blocks(local, kind):
    x = local
    first = enqueue(x, 'first-request-00001')
    peer = enqueue(x, 'other-request-00001')
    if kind == 'active':
        x.db.update_job(peer, status='running')
    elif kind == 'uncertain':
        x.db.update_job(peer, status='uncertain')
    elif kind == 'queued-attempt':
        x.db.update_job(peer, attempts=1)
    elif kind == 'queued-sent':
        x.db.update_job(peer, sent_at=1.)
    elif kind == 'queued-intent':
        x.db.set_intent(peer, 'send_prompt', 'uncertain', {})
    elif kind == 'queued-missing-intent':
        with x.db.tx() as c:
            c.execute("DELETE FROM intents WHERE job_id=? AND kind='send_prompt'", (peer,))
    else:
        with x.db.tx() as c:
            c.execute('INSERT INTO reservations(resource,job_id,at) VALUES(?,?,?)',
                      ('conversation:peer-retained', peer, 1.))
    # The final local preflight must retain ownership and send nothing.
    assert x.db.reserve_next() == first
    x.m.dispatch_queued(first)
    assert not x.h.prompts
    assert {r['job_id'] for r in x.db.reservations()} >= {first}
    assert x.db.job(peer)['status'] not in ('succeeded', 'failed', 'cancelled')


def test_pause_is_not_overridden_by_unsent_peers(local):
    x = local
    jobs = [enqueue(x, f'paused-peer-{i:05d}') for i in range(3)]
    x.db.set_paused(True, 'owner')
    assert x.db.reserve_next() is None
    assert all(x.db.job(jid)['attempts'] == 0 for jid in jobs)
    assert not x.db.reservations() and not x.h.prompts


def test_retained_dispatch_blocks_even_if_peer_is_mislabeled_queued(local):
    x = local
    peer = enqueue(x, 'retained-peer-0001')
    assert x.db.reserve_next() == peer
    x.m.dispatch_queued(peer)
    remote = x.m.queued_remote_job('local-primary', peer)
    assert remote and len(x.h.prompts) == 1
    # Adversarial retained state is not evidence of a genuinely unsent peer.
    x.db.update_job(peer, status='queued', attempts=0, sent_at=None)
    x.db.set_intent(peer, 'send_prompt', 'planned', {})
    x.db.release(peer)
    first = enqueue(x, 'next-request-00001')
    adapter = x.m.local_bridge.adapter
    adapter.primary = x.db.job(first)
    with pytest.raises(RemoteBridgeError, match='despacho local pendiente'):
        adapter.preflight_dispatch(x.m.local_bridge.binding)
    assert len(x.h.prompts) == 1
    assert x.m.queued_remote_job('local-primary', peer)['id'] == remote['id']


def test_lost_response_with_peers_keeps_original_turn_and_never_replays(local):
    x = local
    first = enqueue(x, 'uncertain-first-0001')
    peer = enqueue(x, 'unsent-second-00001')
    x.h.lose_response = True
    assert x.db.reserve_next() == first
    x.m.dispatch_queued(first)
    assert len(x.h.prompts) == 1
    assert x.db.reserve_next() is None
    x.m.dispatch_queued(first)
    assert len(x.h.prompts) == 1
    assert x.db.job(peer)['attempts'] == 0
    assert {r['job_id'] for r in x.db.reservations()} == {first}
