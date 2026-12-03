from concurrent.futures import ThreadPoolExecutor
from threading import Event
import pytest
from test_remote_admin_ssh import admin, prepare, apply
from orchestrator.remote_machines import RemoteMachineError


def test_review_must_not_reconcile_a_live_apply(admin):
    original = admin.transport.call
    started, release = Event(), Event()
    def transport(profile, request):
        if request['apply'] and request['action'] == 'update':
            started.set()
            assert release.wait(10)
        return original(profile, request)
    admin.transport.call = transport
    update = prepare(admin, 'update')
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(apply, admin, update)
        assert started.wait(5)
        try:
            try:
                review = prepare(admin, 'review', 'review-racing-request-01')
                apply(admin, review)
            except RemoteMachineError:
                pass
            records = admin.records('machine')
            actual = next(x for x in records if x['id'] == update['id'])
            assert actual['phase'] == 'applying', 'review marked still-inflight apply reconciled'
        finally:
            release.set()
        future.result()


def test_review_other_config_must_not_reconcile_original_uncertain(admin):
    rec = prepare(admin, 'update')
    admin.transport.fail = True
    assert apply(admin, rec)['phase'] == 'uncertain'
    admin.transport.fail = False
    admin.manager.cfg.remote_admin['machine']['config'] = '/srv/config/different-bridge.json'
    try:
        review = prepare(admin, 'review', 'different-target-review-01')
        apply(admin, review)
    except RemoteMachineError:
        pass
    old = next(r for r in admin.records('machine') if r['id'] == rec['id'])
    assert old['phase'] == 'uncertain', 'review of a different remote config erased uncertainty'


def test_known_pre_spawn_failure_does_not_create_unknown_effect(admin):
    from pathlib import Path
    from orchestrator.remote_admin_ssh import SSHTransport
    rec = prepare(admin)
    Path(admin.manager.cfg.remote_admin['machine']['known_hosts']).unlink()
    admin.transport = SSHTransport(lambda *a, **kw: pytest.fail('SSH must never start'))
    try:
        outcome = apply(admin, rec)
    except Exception as exc:
        from orchestrator.remote_machines import RemoteMachineError
        assert isinstance(exc, RemoteMachineError)
        outcome = next(r for r in admin.records('machine') if r['id'] == rec['id'])
    assert outcome['phase'] != 'uncertain', 'Known failure before starting SSH must not become an uncertain remote effect'


def test_recovery_timeout_can_be_recovered_without_manual_db_edit(admin):
    original = admin.transport.call
    def correlated(p, r):
        result = original(p, r)
        result['recovery_of'] = (r.get('recovery') or {}).get('id')
        return result
    admin.transport.call = correlated
    rec = prepare(admin, 'update')
    admin.transport.fail = True
    assert apply(admin, rec)['phase'] == 'uncertain'
    admin.transport.fail = False
    review = prepare(admin, 'review', 'first-recovery-request-01')
    assert review['phase'] == 'prepared'
    admin.transport.fail = True
    assert apply(admin, review)['phase'] == 'uncertain'
    admin.transport.fail = False
    next_review = prepare(admin, 'review', 'next-recovery-request-01')
    assert next_review['phase'] == 'prepared'
