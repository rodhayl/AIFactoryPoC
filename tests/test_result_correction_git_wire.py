"""One operational path: real temporary Git/queue, signed wire, inert owner.

No live VM, socket, account or model. This does not establish installation.
"""
from dataclasses import replace
import hashlib
import json

import httpx

from orchestrator import remote_bridge as rb
from orchestrator.remote_machines import BridgeTransport
from test_remote_bridge import local, setup, SECRET
from test_remote_git import (channel, remote_manager, enable, add, tick, exported,
                             request, commit_manifest)


def test_git_correction_releases_only_original_turn_and_advances_independent_work(channel, local, tmp_path):
    x = channel
    old, adapter, owner, project, native_db = local
    owner.thread = x.b.thread_id
    binding = replace(old.cfg.bindings[0], thread_id=x.b.thread_id)
    cfg = replace(old.cfg, machine_id='machine', authority_id=x.remote.authority_id,
                  bindings=(binding,))
    journal_path = tmp_path / 'native-wire-journal.sqlite'
    service = rb.BridgeService(cfg, rb.Journal(journal_path, 'machine', x.remote.authority_id),
                               adapter, SECRET, clock=lambda: 1000)
    calls = []
    def handler(req):
        calls.append(json.loads(req.content)['operation'])
        body, headers = service.handle_wire(req.headers, req.content)
        return httpx.Response(200, content=body, headers=headers)
    wire = httpx.Client(transport=httpx.MockTransport(handler))
    x.remote.transport = BridgeTransport(client=wire,
        resolver=lambda *a, **kw: [(0, 0, 0, '', ('100.64.0.8', 9444))], clock=lambda: 1000)
    machine = x.remote.get_machine('machine')
    machine = x.remote.verify('machine', machine['revision'], 'owner', 'verify-native-wire-path')
    if machine['status'] != 'ready':
        x.remote.action('machine', 'activate', machine['revision'], 'activate-native-wire-path', 'owner')

    enable(x)
    add(x, request('qa1'), request('qa2'))
    tick(x)
    first, second = exported(x, 'qa1'), exported(x, 'qa2')
    jid = first['job_id']; successor = second['job_id']
    assert x.db.reserve_next() == jid
    x.remote.dispatch_queued(jid)
    remote = x.remote.queued_remote_job('machine', jid)
    native = native_db.job(remote['result']['local_job_id'])
    result = {'job_id': native['id'], 'nonce': native['nonce'], 'status': 'completed',
              'summary': 'Original finding',
              'criteria': [{'id': 1, 'met': True, 'evidence': 'z' * 18756}]}
    path = project.result_dir / (native['id'] + '.json')
    path.write_bytes(rb.canonical(result)); original_bytes = path.read_bytes()

    # Simulate a pre-upgrade journal in this temporary fixture only. Retained
    # dispatch/owner rows predate the additive correction table, not a new job.
    retained_before = dict(service.journal.lookup(remote['id']))
    with service.journal.connection() as c:
        c.execute('DROP TABLE result_corrections')
        owners_before = list(c.execute('SELECT * FROM owner ORDER BY key'))
        c.commit()
    service = rb.BridgeService(cfg, rb.Journal(journal_path, 'machine', x.remote.authority_id),
                               adapter, SECRET, clock=lambda: 1000)
    assert dict(service.journal.lookup(remote['id'])) == retained_before
    with service.journal.connection() as c:
        assert list(c.execute('SELECT * FROM owner ORDER BY key')) == owners_before
    assert path.read_bytes() == original_bytes and len(owner.prompts) == 1

    x.remote.refresh_job('machine', remote['id'], 'owner'); tick(x)
    observed = exported(x, 'qa1')
    sha = hashlib.sha256(original_bytes).hexdigest()
    assert observed['result_correction_diagnostic']['source_sha256'] == sha
    reservations = list(x.db.reservations())
    assert reservations and x.db.reserve_next() is None
    add(x, {'request_id': 'repair-qa1', 'kind': 'result_correction',
            'original_request_id': 'qa1', 'dispatch_id': remote['id'],
            'expected_result_sha256': sha})
    tick(x)
    repair = exported(x, 'repair-qa1')
    assert repair['job_id'] == jid and repair['dispatch_id'] == remote['id']
    assert repair['result_correction']['correction_state'] == 'DELIVERED'
    assert repair['acceptance'] == 'NOT_REVIEWED' and not repair.get('execution')
    assert list(x.db.reservations()) == reservations and x.db.reserve_next() is None
    assert len(x.db.jobs()) == 2 and len(native_db.jobs()) == 1 and len(owner.prompts) == 2
    assert path.read_bytes() == original_bytes
    tick(x); commit_manifest(x); tick(x)
    assert calls.count('request_result_correction') == 1 and calls.count('dispatch') == 1

    result['criteria'][0]['evidence'] = 'Original finding; long evidence retained by the native journal.'
    path.write_bytes(rb.canonical(result))  # synthetic original owner, not central
    x.remote.refresh_job('machine', remote['id'], 'owner'); tick(x)
    for rid in ('qa1', 'repair-qa1'):
        finished = exported(x, rid)
        assert finished['execution']['turn_released'] is True
        assert finished['technical_status'] == 'succeeded' and finished['integrity'] is True
        assert finished['acceptance'] == 'NOT_REVIEWED' and finished['job_id'] == jid
    closure = x.remote._closures().get(remote['id'])
    assert not closure['dependency_satisfied'] and not x.db.reservations()
    assert x.db.job(jid)['attempts'] == 1
    assert x.db.reserve_next() == successor
    x.remote.dispatch_queued(successor)
    assert calls.count('dispatch') == 2 and calls.count('request_result_correction') == 1
    assert len(owner.prompts) == 3 and len(native_db.jobs()) == 2
    assert x.db.job(jid)['status'] == 'succeeded' and len(x.db.jobs()) == 2
    assert native['nonce'] not in json.dumps(exported(x, 'repair-qa1'))
    wire.close()
