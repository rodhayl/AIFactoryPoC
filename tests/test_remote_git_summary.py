"""Retained Git summary: real temporary Git/SQLite, inert remote transport."""
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from orchestrator.bridge_manager import BridgeManager
from test_remote_git import (channel, remote_manager, enable, add, request, tick,
                             commit_manifest, exported)
from test_remote_git_authorized_work import work


def restart(x):
    x.m.close()
    x.m = BridgeManager(x.db, x.cfg, clock=lambda: x.clock[0], remotes=x.remote)


def latest(x):
    return x.m.view()[0]['last_event']


def test_latest_request_uses_git_chronology_after_reload_and_manifest_reorder(channel):
    x = channel; enable(x)
    add(x, request('z-old-003')); tick(x)
    add(x, request('a-new-006')); tick(x)
    restart(x); tick(x)
    assert latest(x)['id'] == 'a-new-006'
    x.items.reverse(); commit_manifest(x); tick(x)
    restart(x); tick(x)
    assert latest(x)['id'] == 'a-new-006'
    assert len(x.db.jobs()) == 2
    assert not [c for c in x.remote.transport.calls if c['operation'] == 'dispatch']


def test_latest_in_same_commit_uses_manifest_order_not_id(channel):
    x = channel; enable(x)
    add(x, request('z-first'), request('a-last')); tick(x)
    restart(x); tick(x)
    assert latest(x)['id'] == 'a-last'
    assert len(x.db.jobs()) == 2


def test_latest_blocked_request_without_job_is_not_hidden(channel):
    x = channel; enable(x)
    add(x, request('z-admitted')); tick(x)
    add(x, work('a-blocked')); tick(x)
    restart(x); tick(x)
    last = latest(x)
    assert last['id'] == 'a-blocked' and last['status'] == 'blocked'
    assert last['job_id'] is None and last['queue_status'] is None
    assert last['acceptance'] == 'NOT_REVIEWED'
    assert len(x.db.jobs()) == 1


def test_summary_separates_admission_execution_acceptance_and_preserves_receipt(channel):
    x = channel; enable(x); add(x, request()); tick(x)
    jid = x.db.reserve_next(); x.remote.dispatch_queued(jid)
    remote = x.remote.list_jobs('machine')[0]
    x.remote.refresh_job('machine', remote['id'], 'owner'); tick(x)
    first = exported(x)
    restart(x); tick(x)
    last = latest(x)
    assert last['status'] == 'queued'
    assert last['queue_status'] == 'succeeded'
    assert last['technical_status'] == 'succeeded'
    assert last['acceptance'] == 'NOT_REVIEWED'
    assert last['turn_released'] is True
    assert exported(x) == first and len(x.db.jobs()) == 1
    assert len([c for c in x.remote.transport.calls if c['operation'] == 'dispatch']) == 1


def test_summary_failure_does_not_block_passive_receipts_or_invent_latest(channel, monkeypatch):
    from orchestrator.remote_git import Ledger
    x = channel; enable(x); add(x, request()); tick(x)
    jid = x.db.reserve_next(); x.remote.dispatch_queued(jid)
    remote = x.remote.list_jobs('machine')[0]
    x.remote.refresh_job('machine', remote['id'], 'owner')
    def unavailable(self):
        raise ValueError('internal details must not be shown')
    monkeypatch.setattr(Ledger, 'latest_request', unavailable)
    tick(x)
    assert exported(x)['technical_status'] == 'succeeded'
    assert x.m.view()[0]['status'] == 'GIT_QUEUE_OBSERVED'
    assert latest(x)['summary_error'] and 'id' not in latest(x)
    assert 'internal details' not in latest(x)['summary_error']
    assert not x.db.reservations()


def test_unrecognized_execution_metadata_does_not_block_receipt_publication(channel, monkeypatch):
    from orchestrator import remote_git
    x = channel; enable(x)
    original = remote_git.receipt
    def with_unrecognized_execution(*args):
        return {**original(*args), 'execution': 'unrecognized retained metadata'}
    monkeypatch.setattr(remote_git, 'receipt', with_unrecognized_execution)
    add(x, request()); tick(x)
    assert exported(x)['execution'] == 'unrecognized retained metadata'
    assert latest(x)['turn_released'] is None
    assert x.m.view()[0]['status'] == 'GIT_QUEUE_OBSERVED'


def render(row):
    root = Path(__file__).parents[1] / 'orchestrator' / 'templates'
    env = Environment(loader=FileSystemLoader(root), autoescape=select_autoescape())
    env.filters['ts'] = lambda value: str(value)
    return env.get_template('bridges.html').render(
        bridges=[row], bridge_clock_running=False, cfg={'scheduler_tick_s': 1},
        git_request_key=lambda n: 'inert-test-request', csrf='test', nav_path='/bridges',
    )


def test_template_labels_admission_and_execution_without_implicit_acceptance(channel):
    x = channel; enable(x); add(x, request()); tick(x)
    jid = x.db.reserve_next(); x.remote.dispatch_queued(jid)
    remote = x.remote.list_jobs('machine')[0]
    x.remote.refresh_job('machine', remote['id'], 'owner'); tick(x)
    body = render(x.m.view()[0])
    assert 'Admisión: <code>queued</code>' in body
    assert 'Estado de ejecución en la cola: <code>succeeded</code>' in body
    assert 'Aceptación: <code>NOT_REVIEWED</code>' in body
    assert 'Publicación del recibo de este encargo:' in body


def test_template_unknown_summary_does_not_claim_no_admitted_request(channel):
    x = channel
    row = x.m.view()[0]
    row['last_event'] = {'summary_error': 'Resumen no disponible'}
    body = render(row)
    assert 'Resumen no disponible' in body
    assert 'Sin encargo admitido' not in body
    assert 'None' not in body.split('Cursor coordinador:')[1].split('<form')[0]
