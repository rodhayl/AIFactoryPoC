"""Real SQLite isolation; synthetic task records, no provider or native dispatch."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import pytest

from orchestrator.db import DB


def make(db, key, priority=0, **kwargs):
    jid, _ = db.create_job(dedup_key=key, project_id=key, agent_id=key,
        title=key, instructions='isolated fixture', criteria=['one'],
        created_by='test', priority=priority, **kwargs)
    return jid


def corrupt_dependencies(db, jid, raw):
    db.conn().execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=? AND revision=?',
        (raw, db.job(jid)['task_id'], db.job(jid)['task_revision']))


def retained(db, jid):
    job = dict(db.job(jid))
    job.pop('status_detail'); job.pop('updated_at')
    return dict(job=job, revisions=[dict(r) for r in db.rows(
        'SELECT * FROM task_revisions WHERE task_id=? ORDER BY revision', (job['task_id'],))],
        intents=[dict(r) for r in db.intents(jid)],
        decisions=[dict(r) for r in db.rows('SELECT * FROM decisions WHERE job_id=?', (jid,))],
        reservations=[dict(r) for r in db.rows('SELECT * FROM reservations WHERE job_id=?', (jid,))])


def diagnostics(db, jid):
    return [dict(r) for r in db.events(jid) if r['kind'] == 'admission_error']


@pytest.mark.parametrize('raw', ['[]', 'null', 'true', '5', '"private-marker"', '{private-marker', '[{}]'])
def test_bad_target_is_preserved_and_healthy_job_is_admitted(tmp_path, raw):
    db = DB(tmp_path/'app.sqlite')
    bad, good = make(db, 'bad', 5), make(db, 'good')
    db.conn().execute('UPDATE jobs SET target_json=? WHERE id=?', (raw, bad))
    before = retained(db, bad)
    old_events = [dict(r) for r in db.events(bad)]
    assert db.reserve_next() == good
    assert db.job(bad)['status'] == 'queued'
    assert retained(db, bad) == before
    assert [dict(r) for r in db.events(bad)][:len(old_events)] == old_events
    assert len(diagnostics(db, bad)) == 1
    assert 'private-marker' not in diagnostics(db, bad)[0]['message']
    assert 'private-marker' not in db.job(bad)['status_detail']
    assert db.reserve_next() is None
    assert len(diagnostics(db, bad)) == 1


@pytest.mark.parametrize('raw', ['{private-marker', '{}', 'null', 'false', '3', '""',
                                '[{}]', '[[]]', '[1]', '[true]', '[null]', '[""]'])
def test_bad_dependency_shape_is_not_empty_or_global_failure(tmp_path, raw):
    db = DB(tmp_path/'app.sqlite')
    bad, good = make(db, 'bad', 5), make(db, 'good')
    corrupt_dependencies(db, bad, raw)
    before = retained(db, bad)
    assert db.reserve_next() == good
    assert retained(db, bad) == before
    assert db.job(bad)['status'] == 'queued'
    assert db.job(bad)['started_at'] is None
    assert 'Dependencias no interpretables' in db.job(bad)['status_detail']
    assert 'private-marker' not in diagnostics(db, bad)[0]['message']
    assert db.reserve_next() is None
    assert len(diagnostics(db, bad)) == 1


def test_missing_pinned_revision_does_not_infer_no_dependencies(tmp_path):
    db = DB(tmp_path/'app.sqlite')
    bad, good = make(db, 'bad', 5), make(db, 'good')
    db.conn().execute('UPDATE jobs SET task_revision=99 WHERE id=?', (bad,))
    before = retained(db, bad)
    assert db.reserve_next() == good
    assert retained(db, bad) == before
    assert db.job(bad)['status'] == 'queued'
    assert len(diagnostics(db, bad)) == 1


def test_restart_and_competing_connections_preserve_cap_and_deduplicate_error(tmp_path):
    path = tmp_path/'app.sqlite'
    db = DB(path, max_reserved_jobs=3)
    bad = make(db, 'bad', 5)
    corrupt_dependencies(db, bad, '{}')
    healthy = [make(db, 'good'+str(n), 4-n) for n in range(6)]
    before = retained(db, bad)
    def admit(_):
        return DB(path, max_reserved_jobs=3).reserve_next()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(admit, range(8)))
    selected = [x for x in results if x]
    assert len(selected) == len(set(selected)) == 3
    assert set(selected) == set(healthy[:3])
    assert db.one('SELECT COUNT(DISTINCT job_id) AS n FROM reservations')['n'] == 3
    assert retained(db, bad) == before
    assert len(diagnostics(db, bad)) == 1
    restarted = DB(path, max_reserved_jobs=3)
    assert restarted.reserve_next() is None
    assert retained(restarted, bad) == before
    assert diagnostics(restarted, bad) == diagnostics(db, bad)


def test_existing_uncertain_owner_is_not_freed_to_make_room(tmp_path):
    db = DB(tmp_path/'app.sqlite', max_reserved_jobs=1)
    owner = make(db, 'owner', 1)
    assert db.reserve_next() == owner
    db.update_job(owner, status='uncertain')
    bad, good = make(db, 'bad', 5), make(db, 'good')
    corrupt_dependencies(db, bad, '{}')
    before = retained(db, owner)
    assert db.reserve_next() is None
    assert retained(db, owner) == before
    assert db.job(good)['status'] == 'queued'
    assert not diagnostics(db, bad)  # Capacity guard still precedes candidate work.


@pytest.mark.parametrize('kind', ['target', 'dependencies'])
def test_explicit_repair_reuses_same_job_and_planned_intents(tmp_path, kind):
    db = DB(tmp_path/'app.sqlite')
    bad = make(db, 'bad', 5)
    if kind == 'target':
        db.conn().execute('UPDATE jobs SET target_json=? WHERE id=?', ('[]', bad))
    else:
        corrupt_dependencies(db, bad, '{}')
    assert db.reserve_next() is None
    assert len(diagnostics(db, bad)) == 1
    if kind == 'target':
        db.conn().execute('UPDATE jobs SET target_json=? WHERE id=?', ('{"mode":"managed"}', bad))
    else:
        corrupt_dependencies(db, bad, '[]')
    assert db.reserve_next() == bad
    assert db.job(bad)['status_detail'] is None
    assert db.job(bad)['attempts'] == 0 and db.job(bad)['sent_at'] is None
    assert {r['state'] for r in db.intents(bad)} == {'planned'}
    assert db.one('SELECT COUNT(*) AS n FROM jobs')['n'] == 1
    assert len(diagnostics(db, bad)) == 1


def test_bad_target_is_rejected_before_remote_callback_or_local_reservation(tmp_path):
    db = DB(tmp_path/'app.sqlite')
    bad, good = make(db, 'bad', 5), make(db, 'good')
    db.conn().execute('UPDATE jobs SET target_json=? WHERE id=?',
        (json.dumps({'mode':'remote_machine','machine_id':'node'}), bad))
    called = []
    db.remote_ready = lambda j: called.append(j['id']) or (True, '')
    assert db.reserve_next() == good
    assert called == []
    assert not db.rows('SELECT * FROM reservations WHERE job_id=?', (bad,))


def test_dependency_acceptance_and_missing_tasks_still_block(tmp_path):
    db = DB(tmp_path/'app.sqlite')
    dep = make(db, 'dep', acceptance_required=True)
    db.update_job(dep, status='succeeded')  # Technical status is not human acceptance.
    child, missing, good = make(db, 'child', 5), make(db, 'missing', 4), make(db, 'good')
    corrupt_dependencies(db, child, json.dumps([db.job(dep)['task_id']]))
    corrupt_dependencies(db, missing, '["no-such-task"]')
    assert db.reserve_next() == good
    assert db.job(child)['status'] == db.job(missing)['status'] == 'queued'
    assert not diagnostics(db, child) and not diagnostics(db, missing)
    assert 'Esperando dependencias' in db.job(child)['status_detail']


def test_pause_and_exclusions_remain_read_only(tmp_path):
    db = DB(tmp_path/'app.sqlite')
    bad, good = make(db, 'bad', 5), make(db, 'good')
    corrupt_dependencies(db, bad, '{}')
    db.set_paused(True, 'test')
    before = list(db.conn().iterdump())
    assert db.reserve_next() is None
    assert list(db.conn().iterdump()) == before
    db.set_paused(False, 'test')
    assert db.reserve_next(exclude_job_ids=(bad,)) == good
    assert not diagnostics(db, bad)


def test_global_database_failure_is_not_misreported_as_invalid_job(tmp_path):
    db = DB(tmp_path/'app.sqlite')
    jid = make(db, 'only')
    db.conn().execute('DROP TABLE task_revisions')
    with pytest.raises(sqlite3.OperationalError):
        db.reserve_next()
    assert db.job(jid)['status'] == 'queued' and not db.reservations()
    assert not diagnostics(db, jid)


def test_diagnostic_write_failure_rolls_back_instead_of_claiming_admission(tmp_path):
    db = DB(tmp_path/'app.sqlite')
    bad, good = make(db, 'bad', 5), make(db, 'good')
    corrupt_dependencies(db, bad, '{}')
    db.conn().execute("CREATE TRIGGER deny_diagnostic BEFORE INSERT ON events WHEN NEW.kind='admission_error' BEGIN SELECT RAISE(ABORT, 'test diagnostic failure'); END")
    before = dict(db.job(bad))
    with pytest.raises(sqlite3.IntegrityError):
        db.reserve_next()
    assert dict(db.job(bad)) == before and db.job(good)['status'] == 'queued'
    assert not db.reservations() and not diagnostics(db, bad)
