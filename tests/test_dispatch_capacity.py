"""Opt-in global admission, not a process kill switch or another scheduler."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from orchestrator.config import ConfigError, load
from orchestrator.db import DB
from orchestrator.dispatcher import Dispatcher
from orchestrator.wait_explanation import explain
from test_workspace import env, job, client, HDR


def limited(env, limit):
    env.db = DB(env.db.path, max_reserved_jobs=limit)
    return env.db


def count(db):
    return db.one('SELECT COUNT(DISTINCT job_id) AS n FROM reservations')['n']


def create_independent(env, n=2):
    return [job(env, f'capacity{i}', project=f'p{i}', agent=f'a{i}', priority=n-i) for i in range(n)]


def test_omitted_configuration_keeps_previous_unlimited_global_admission(env):
    assert env.cfg.max_reserved_jobs is None and env.db.max_reserved_jobs is None
    jobs = create_independent(env, 5)
    assert [env.db.reserve_next() for _ in jobs] == [j['id'] for j in jobs]
    assert count(env.db) == 5


@pytest.mark.parametrize('value', ['0', '-1', 'true', 'false', '1.5', '"2"', '[]'])
def test_configuration_rejects_invalid_cap_before_runtime(env, value):
    cfg = env.cfg.data_dir.parent / 'config/o.toml'
    cfg.write_text(cfg.read_text().replace('[dispatch]', '[dispatch]\nmax_reserved_jobs = '+value))
    with pytest.raises(ConfigError, match='max_reserved_jobs'):
        load(cfg)


def test_configuration_accepts_positive_cap_without_changing_other_settings(env):
    cfg = env.cfg.data_dir.parent / 'config/o.toml'
    before = load(cfg)
    cfg.write_text(cfg.read_text().replace('[dispatch]', '[dispatch]\nmax_reserved_jobs = 2'))
    after = load(cfg)
    assert after.max_reserved_jobs == 2
    assert {k:v for k,v in vars(after).items() if k != 'max_reserved_jobs'} == {k:v for k,v in vars(before).items() if k != 'max_reserved_jobs'}


@pytest.mark.parametrize('value', [0, -1, True, False, 1.5, '2'])
def test_invalid_programmatic_cap_fails_before_creating_database(tmp_path, value):
    path = tmp_path/'must-not-exist.sqlite'
    with pytest.raises(ValueError, match='max_reserved_jobs'):
        DB(path, max_reserved_jobs=value)
    assert not path.exists()


def test_count_is_distinct_jobs_not_resource_rows_and_blocked_poll_does_not_write(env):
    db = limited(env, 2)
    jobs = create_independent(env, 3)
    assert db.reserve_next() == jobs[0]['id']
    assert len(db.reservations()) == 3 and count(db) == 1
    assert db.reserve_next() == jobs[1]['id']
    before = list(db.conn().iterdump())
    for _ in range(4):
        assert db.reserve_next() is None
    assert list(db.conn().iterdump()) == before
    assert db.job(jobs[2]['id'])['status'] == 'queued'


@pytest.mark.parametrize('limit', [1, 2, 4])
def test_competing_connections_cannot_overadmit_global_limit(env, limit):
    db = limited(env, limit)
    jobs = create_independent(env, 8)
    # Separate connections/DB objects share only durable reservations and SQLite's write lock.
    def reserve(_):
        return DB(db.path, max_reserved_jobs=limit).reserve_next()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(8)))
    admitted = [r for r in results if r]
    assert len(admitted) == len(set(admitted)) == count(db) == limit
    assert set(admitted) == {j['id'] for j in jobs[:limit]}
    assert len(db.jobs(('queued',))) == 8-limit


@pytest.mark.parametrize('state', ['uncertain', 'blocked', 'needs_decision', 'resuming', 'error'])
def test_held_uncertainty_or_parked_graph_still_consumes_admission_slot(env, state):
    db = limited(env, 1)
    jobs = create_independent(env)
    assert db.reserve_next() == jobs[0]['id']
    db.update_job(jobs[0]['id'], status=state)
    assert db.reserve_next() is None and count(db) == 1
    assert db.job(jobs[0]['id'])['status'] == state


def test_restart_lower_limit_preserves_owned_work_and_release_admits_same_queued_job(env):
    db = limited(env, 2)
    jobs = create_independent(env, 3)
    db.reserve_next(); db.reserve_next()
    before = [dict(r) for r in db.reservations()]
    db = DB(db.path, max_reserved_jobs=1)
    assert db.reserve_next() is None and [dict(r) for r in db.reservations()] == before
    with db.tx() as c:
        db.update_job(jobs[0]['id'], c, status='succeeded')
        db.release(jobs[0]['id'], c)
    assert db.reserve_next() is None  # still at, not below, limit
    with db.tx() as c:
        db.update_job(jobs[1]['id'], c, status='succeeded')
        db.release(jobs[1]['id'], c)
    assert db.reserve_next() == jobs[2]['id']
    assert len(db.jobs()) == 3 and count(db) == 1


def test_recovery_is_not_blocked_even_when_existing_reservations_exceed_new_limit(env):
    db = limited(env, 2)
    jobs = create_independent(env, 3)
    db.reserve_next(); db.reserve_next()
    db = DB(db.path, max_reserved_jobs=1)
    engine = SimpleNamespace(state=lambda jid: SimpleNamespace(created_at=None))
    dispatcher = Dispatcher(db, engine, 1)
    calls = []
    dispatcher.launch = lambda jid, mode, *args: calls.append((jid, mode))
    dispatcher.recover()
    assert set(calls) == {(jobs[0]['id'], 'new'), (jobs[1]['id'], 'new')}
    assert count(db) == 2 and db.reserve_next() is None
    assert db.job(jobs[2]['id'])['status'] == 'queued'
    assert not env.herdr.prompts


def test_global_limit_does_not_replace_existing_exclusion_pause_or_priority(env):
    db = limited(env, 10)
    first = job(env, 'first', project='demo', agent='a1', priority=10)
    same_project = job(env, 'same-project', project='demo', agent='a2', priority=20)
    free = job(env, 'free', project='other', agent='a1', priority=1)
    db.set_paused(True, 'test')
    assert db.reserve_next() is None
    db.set_paused(False, 'test')
    assert db.reserve_next(exclude_job_ids=(same_project['id'],)) == first['id']
    assert db.reserve_next() is None  # project blocks a2; agent blocks other project
    with db.tx() as c:
        db.update_job(first['id'], c, status='succeeded'); db.release(first['id'], c)
    assert db.reserve_next() == same_project['id']
    assert db.reserve_next() == free['id']


@pytest.mark.parametrize('remote', [False, True])
def test_explanation_uses_same_cap_without_writes_or_external_calls(env, remote):
    db = limited(env, 1)
    owner = job(env, 'owner', project='demo', agent='a1', priority=10)
    waiting = job(env, 'waiting', project='other', agent='a2')
    assert db.reserve_next() == owner['id']
    if remote:
        db.update_job(waiting['id'], target_json=json.dumps({'mode':'remote_machine','machine_id':'m1','thread_id':'t1'}))
    before = list(db.conn().iterdump())
    view = explain(db, waiting['id'])
    assert 'dispatch_capacity' in {r['code'] for r in view['reasons']}
    assert 'queue_ready' not in {r['code'] for r in view['reasons']}
    assert view['dispatch_capacity'] == {'limit':1, 'occupied':1}
    assert list(db.conn().iterdump()) == before
    assert 'dispatch_capacity' not in {r['code'] for r in explain(db, owner['id'])['reasons']}


def test_http_wait_and_diagnostics_render_capacity_without_dispatch(env):
    db = limited(env, 1)
    owner = job(env, 'owner', project='demo', agent='a1', priority=10)
    waiting = job(env, 'waiting', project='other', agent='a2')
    db.reserve_next()
    c, dispatcher = client(env)
    before = list(db.conn().iterdump())
    page = c.get('/jobs/'+waiting['id'], headers=HDR)
    assert page.status_code == 200 and 'Límite global de admisión alcanzado' in page.text
    diag = c.get('/diagnostics', headers=HDR)
    assert diag.status_code == 200 and 'Límite global de admisión' in diag.text
    assert list(db.conn().iterdump()) == before and not dispatcher.launches and not env.herdr.prompts


def test_runtime_passes_explicit_configuration_before_starting_any_adapter(env, monkeypatch):
    import orchestrator.__main__ as entry
    cfg = env.cfg.data_dir.parent / 'config/o.toml'
    cfg.write_text(cfg.read_text().replace('[dispatch]', '[dispatch]\nmax_reserved_jobs = 2'))
    opened = []
    def database(path, **kwargs):
        db = DB(path, **kwargs)
        opened.append(db)
        return db
    class StopBeforeExternalAdapter(Exception):
        pass
    def stop(*args, **kwargs):
        assert len(opened) == 1 and opened[0].max_reserved_jobs == 2
        raise StopBeforeExternalAdapter()
    monkeypatch.setattr(entry, 'DB', database)
    monkeypatch.setattr(entry, 'Herdr', stop)
    with pytest.raises(StopBeforeExternalAdapter):
        entry.main(['--config', str(cfg)])
    assert not env.herdr.prompts
