"""The installed no-claim recovery and remote receipt recovery stay distinct."""
import pytest

from orchestrator.local_agent_bridge import SameQueueAdapter
from orchestrator.remote_machines import RemoteMachineError
from test_orchestrator import env
from test_local_agent_bridge import local, receipt
from test_local_preclaim_recovery import rejected, recover


def test_recovered_local_view_cannot_misclassify_first_delivery_as_result_correction(local):
    x = local
    jid, peers, remote = rejected(x)
    recover(x, jid)
    row = next(v for v in x.m.list_jobs('local-primary') if v['id'] == remote['id'])
    assert row['status'] == 'queued' and row['local_preclaim_recovery'] is True
    assert row['result_recovery']['diagnostic'] is None
    assert row['result_recovery']['can_request'] is False
    assert SameQueueAdapter.result_correction_supported is False
    with pytest.raises(RemoteMachineError):
        x.m.request_result_correction('local-primary', remote['id'], remote['revision'],
                                     'a' * 64, 'not-a-receipt-recovery', 'owner')
    assert not x.h.prompts and x.db.job(jid)['attempts'] == 1
    assert x.m.local_bridge.journal.lookup(remote['id']) is None

    assert x.db.reserve_next() == jid
    x.m.dispatch_queued(jid)
    assert len(x.h.prompts) == 1 and x.db.job(jid)['attempts'] == 2
    assert x.m.queued_remote_job('local-primary', jid)['id'] == remote['id']
    receipt(x, jid)
    x.m.refresh_job('local-primary', remote['id'], 'owner')
    assert x.db.job(jid)['status'] == 'succeeded'
    assert x.m._closures().get(remote['id'])['acceptance'] == 'NOT_REVIEWED'
    assert not x.m._closures().get(remote['id'])['dependency_satisfied']
    assert len(x.db.jobs()) == 1 + len(peers) and len(x.h.prompts) == 1
