"""Durable passive-result backoff. No dispatch retries or actual network I/O."""
import threading
from concurrent.futures import ThreadPoolExecutor

from orchestrator.remote_machines import RemoteMachineManager, RemoteMachineError, RETURN_POLL_SECONDS
from test_remote_machines import manager, ready, job_payload  # noqa: F401
from test_orchestrator import env  # noqa: F401


def begin(manager):
    now = [1000.0]
    manager.clock = lambda: now[0]
    ready(manager)
    job = manager.dispatch('machine', job_payload(), 'backoff-dispatch-0001', 'owner')
    manager.transport.state = 'running'
    return now, job['id']


def reads(manager):
    return [c for c in manager.transport.calls if c['operation'] == 'results']


def sends(manager):
    return [c for c in manager.transport.calls if c['operation'] == 'dispatch']


def test_legacy_normal_cadence_unchanged_and_success_resets_error_streak(manager):
    now, jid = begin(manager)
    now[0] += RETURN_POLL_SECONDS - 0.1; manager.refresh_due()
    assert not reads(manager)
    now[0] += 0.1; manager.refresh_due()
    row = manager.store.job(jid)
    assert len(reads(manager)) == 1 and row['return_failures'] == 0
    assert row['return_next_check'] == now[0] + RETURN_POLL_SECONDS
    assert row['status'] == 'running' and len(sends(manager)) == 1


def test_failures_back_off_persistently_and_cap_like_managed_bridge(manager):
    now, jid = begin(manager); manager.transport.drop = True
    for failures in range(1, 10):
        row = manager.store.job(jid)
        due = row.get('return_next_check', row['updated_at'] + RETURN_POLL_SECONDS)
        now[0] = due - 0.1; manager.refresh_due()
        assert len(reads(manager)) == failures - 1
        now[0] = due; manager.refresh_due()
        row = manager.store.job(jid)
        assert row['return_failures'] == failures
        assert row['return_last_attempt'] == now[0]
        assert row['return_next_check'] == now[0] + RETURN_POLL_SECONDS * 2 ** min(failures - 1, 6)
        assert row['status'] == 'sent' and row['last_error']
    assert len(sends(manager)) == 1


def test_process_restart_preserves_delay_and_does_not_replay_dispatch(manager):
    now, jid = begin(manager); manager.transport.drop = True
    manager.refresh_job('machine', jid, 'owner'); now[0] += 60
    manager.refresh_job('machine', jid, 'owner')
    due = manager.store.job(jid)['return_next_check']; before = len(reads(manager))
    restarted = RemoteMachineManager(manager.cfg, transport=manager.transport,
        secret_provider=lambda mid: b'x' * 32, clock=lambda: now[0])
    now[0] = due - 1; restarted.refresh_due()
    assert len(reads(manager)) == before
    now[0] = due; restarted.refresh_due()
    assert len(reads(manager)) == before + 1
    assert restarted.store.job(jid)['return_failures'] == 3 and len(sends(manager)) == 1


def test_manual_valid_recovery_bypasses_wait_and_immediately_restores_normal_cadence(manager):
    now, jid = begin(manager); manager.transport.drop = True
    for _ in range(4):
        manager.refresh_job('machine', jid, 'operator'); now[0] += 1
    old_due = manager.store.job(jid)['return_next_check']
    assert old_due > now[0] + RETURN_POLL_SECONDS
    manager.transport.drop = False
    recovered = manager.refresh_job('machine', jid, 'operator')
    assert recovered['return_failures'] == 0 and not recovered['last_error']
    assert recovered['return_next_check'] == now[0] + RETURN_POLL_SECONDS < old_due
    count = len(reads(manager)); now[0] += RETURN_POLL_SECONDS
    manager.refresh_due()
    assert len(reads(manager)) == count + 1 and len(sends(manager)) == 1


def test_late_failed_read_cannot_restore_backoff_over_newer_valid_result(manager):
    now, jid = begin(manager)
    entered, release = threading.Event(), threading.Event()
    transport = manager.transport; original = transport.call
    def call(machine, request, secret):
        if threading.current_thread().name.startswith('old-request'):
            entered.set(); assert release.wait(5)
            raise RemoteMachineError('transport', 'Respuesta anterior perdida')
        return original(machine, request, secret)
    transport.call = call
    with ThreadPoolExecutor(1, thread_name_prefix='old-request') as pool:
        late = pool.submit(manager.refresh_job, 'machine', jid, 'background')
        assert entered.wait(5)
        now[0] = 1100
        good = manager.refresh_job('machine', jid, 'operator')
        release.set(); late.result(timeout=5)
    current = manager.store.job(jid)
    assert current['return_next_check'] == good['return_next_check']
    assert current['return_failures'] == 0 and not current['last_error']
    assert current['status'] == 'running' and len(sends(manager)) == 1


def test_transient_failure_keeps_last_receipt_cursor_status_and_identity(manager):
    now, jid = begin(manager)
    good = manager.refresh_job('machine', jid, 'operator')
    manager.transport.drop = True; now[0] += RETURN_POLL_SECONDS
    failed = manager.refresh_job('machine', jid, 'background')
    for field in ('identity', 'result', 'return_cursor', 'status'):
        assert failed.get(field) == good.get(field)
    assert failed['last_error'] and failed['return_failures'] == 1
    assert failed['status'] != 'NO_CHANGE' and len(sends(manager)) == 1


def test_invalid_receipt_is_failure_not_empty_success_and_valid_answer_clears_it(manager):
    now, jid = begin(manager)
    manager.transport.wrong_identity = True
    row = manager.refresh_job('machine', jid, 'owner')
    assert row['return_failures'] == 1 and row['last_error'] and row['status'] == 'sent'
    manager.transport.wrong_identity = False
    row = manager.refresh_job('machine', jid, 'owner')
    assert row['return_failures'] == 0 and row['status'] == 'running'


def test_failed_job_does_not_delay_another_job_or_increase_its_streak(manager):
    now, bad = begin(manager)
    good = manager.dispatch('machine', job_payload(), 'backoff-dispatch-0002', 'owner')['id']
    original = manager.transport.call
    def call(machine, request, secret):
        if request['operation'] == 'results' and request['payload']['dispatch_id'] == bad:
            manager.transport.calls.append(request)
            raise RemoteMachineError('transport', 'Sólo este retorno falló')
        return original(machine, request, secret)
    manager.transport.call = call
    now[0] += RETURN_POLL_SECONDS; manager.refresh_due()
    assert manager.store.job(bad)['return_failures'] == 1
    assert manager.store.job(good)['return_failures'] == 0
    now[0] += RETURN_POLL_SECONDS; manager.refresh_due()
    assert manager.store.job(bad)['return_failures'] == 2
    assert manager.store.job(good)['return_next_check'] < manager.store.job(bad)['return_next_check']


def test_pause_continues_reconciliation_disable_stops_without_losing_backoff(manager):
    now, jid = begin(manager); manager.transport.drop = True
    machine = manager.get_machine('machine')
    paused = manager.action('machine', 'pause', machine['revision'], 'pause-backoff-00001', 'owner')
    now[0] += RETURN_POLL_SECONDS; manager.refresh_due()
    assert manager.store.job(jid)['return_failures'] == 1
    manager.action('machine', 'disable', paused['revision'], 'disable-backoff-001', 'owner')
    before = manager.store.job(jid); count = len(reads(manager))
    now[0] += 10000; manager.refresh_due()
    assert len(reads(manager)) == count and manager.store.job(jid) == before


def test_unknown_send_never_retried_by_passive_backoff(manager):
    now = [1000]; manager.clock = lambda: now[0]; ready(manager)
    manager.transport.drop = True
    job = manager.dispatch('machine', job_payload(), 'unknown-backoff-0001', 'owner')
    for _ in range(3):
        row = manager.store.job(job['id'])
        now[0] = row.get('return_next_check', row['updated_at'] + RETURN_POLL_SECONDS)
        manager.refresh_due()
    assert manager.store.job(job['id'])['status'] == 'unknown'
    assert manager.store.job(job['id'])['return_failures'] == 3
    assert len(sends(manager)) == 1


def test_unsent_main_queue_entries_are_never_polled_or_sent_by_backoff(manager, env):
    from test_remote_queue_manager import bound
    bound(manager, env)
    queued = manager.enqueue('machine', job_payload(), 'backoff-queued-00001', 'owner')
    before = dict(env.db.job(queued['primary_job_id']))
    count = len(manager.transport.calls)
    manager.clock = lambda: 10**12
    manager.refresh_due()
    assert len(manager.transport.calls) == count
    assert dict(env.db.job(queued['primary_job_id'])) == before
