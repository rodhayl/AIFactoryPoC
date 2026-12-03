"""Remote targets use the existing queue, scheduler and graph, never local Herdr."""
import json
import sqlite3
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from orchestrator.db import DB
from orchestrator.dispatcher import Dispatcher
from orchestrator.engine import Engine
from orchestrator.scheduling import Scheduler, create
from orchestrator.timing import Spec
from orchestrator.wait_explanation import explain
from test_orchestrator import env, SimulatedCrash


def target(machine='vm1', project='remoteproj', agent='remoteagent', thread='thread1', **kw):
    return {'mode': 'remote_machine', 'machine_id': machine, 'project_id': project,
            'agent_id': agent, 'thread_id': thread, 'remote_dependencies': [], **kw}


def submit(e, key='key1', destination=None, **kw):
    t = destination or target()
    values = dict(dedup_key=key, project_id=t['project_id'], agent_id=t['agent_id'], target=t,
                  title='Remote task', instructions='Only fixture effects', criteria=['Result receipt'], created_by='tester')
    values.update(kw)
    return e.db.create_job(**values)[0]


class QueueRemote:
    """Exact manager seam: same main jobs/intents, one effect, read-only reconciliation."""
    def __init__(self, db):
        self.db = db; self.calls = []; self.effects = []; self.ready = True
        self.accepted = set(); self.crash = False; self.timeout = False
        db.remote_ready = self.remote_ready
        db.remote_completion_valid = lambda job: job['id'] in self.accepted
    def remote_ready(self, job):
        deps = self.db.remote_target(job)['remote_dependencies']
        return (self.ready and all(x in self.accepted for x in deps), 'Destino remoto o dependencias pendientes')
    def dispatch_queued(self, jid):
        self.calls.append(jid)
        with self.db.tx() as c:
            job = self.db.job(jid); intent = self.db.intent(jid, 'send_prompt')
            if intent['state'] != 'planned':
                return job  # consult same ledger only, never another write to backend
            if job['cancel_requested']:
                self.db.update_job(jid, c, status='cancelled'); self.db.release(jid, c)
                return self.db.job(jid)
            self.db.set_intent(jid, 'send_prompt', 'in_flight', {'dispatch_id': jid}, c)
            self.db.update_job(jid, c, status='uncertain')
        self.effects.append(jid)
        if self.crash: raise SimulatedCrash()
        if self.timeout: raise RuntimeError('password=must-not-leak')
        self.db.set_intent(jid, 'send_prompt', 'done', {'dispatch_id': jid})
        self.db.update_job(jid, status='running', status_detail='Remoto enviado; aceptación pendiente')
        return self.db.job(jid)
    def accept(self, jid):
        self.accepted.add(jid)
        with self.db.tx() as c:
            self.db.update_job(jid, c, status='succeeded'); self.db.release(jid, c)
    def fail(self, jid):
        with self.db.tx() as c:
            self.db.update_job(jid, c, status='failed'); self.db.release(jid, c)


def make_engine(e, manager, suffix='remote'):
    conn = sqlite3.connect(e.cfg.data_dir / (suffix + '.sqlite'), check_same_thread=False)
    saver = SqliteSaver(conn); saver.setup()
    return Engine(e.cfg, e.db, e.herdr, e.faults, saver, sleep=lambda _: None, remotes=manager)


def test_remote_routes_before_missing_local_project_agent_and_no_capture(env, monkeypatch):
    manager = QueueRemote(env.db); engine = make_engine(env, manager)
    def forbid(*a, **kw): raise AssertionError('local Herdr path forbidden')
    monkeypatch.setattr(engine, '_ctx', forbid); monkeypatch.setattr(engine, '_final_output', forbid)
    monkeypatch.setattr(env.herdr, 'agent_get', forbid)
    jid = submit(env)
    assert env.db.reserve_next() == jid
    assert engine.run(jid, 'new')[0] == 'done'
    assert env.db.job(jid)['status'] == 'running' and manager.effects == [jid]
    assert len(env.db.reservations()) == 3
    assert not env.herdr.prompts and not env.herdr.agents


def test_remote_queue_gate_failclosed_no_adapter_but_local_still_runs(env):
    remote = submit(env)
    local, _ = env.db.create_job(dedup_key='local', project_id='demo', agent_id='a1', title='Local',
                                 instructions='Fixture', criteria=['ok'], created_by='test')
    assert env.db.reserve_next() == local
    assert env.db.job(remote)['status'] == 'queued'
    assert 'Gestor remoto' in env.db.job(remote)['status_detail']
    view = explain(env.db, remote)
    assert any(r['code'] == 'remote_queue' for r in view['reasons'])
    assert not any(r['code'] == 'queue_ready' for r in view['reasons'])


@pytest.mark.parametrize('answer', [None, True, (1, 'truthy'), (False, 2)])
def test_bad_gate_result_is_not_ready(env, answer):
    jid = submit(env); env.db.remote_ready = lambda _: answer
    assert env.db.reserve_next() is None
    assert not env.db.reservations() and env.db.job(jid)['status'] == 'queued'


def test_gate_exception_is_sanitized_and_queued(env):
    jid = submit(env)
    def fail(_): raise RuntimeError('token=secret')
    env.db.remote_ready = fail
    assert env.db.reserve_next() is None
    assert 'secret' not in env.db.job(jid)['status_detail']


@pytest.mark.parametrize('change', [{'machine_id': ''}, {'project_id': 'other'}, {'agent_id': 'other'},
                                    {'thread_id': None}, {'remote_dependencies': ['same', 'same']}])
def test_invalid_identity_never_reserved_even_if_manager_says_ready(env, change):
    t = target(); t.update(change)
    jid = submit(env, destination=t, project_id='remoteproj', agent_id='remoteagent')
    env.db.remote_ready = lambda _: (True, '')
    assert env.db.reserve_next() is None and not env.db.reservations()
    assert 'inválido' in env.db.job(jid)['status_detail']


def test_same_remote_thread_alias_excludes_different_projects(env):
    manager = QueueRemote(env.db)
    first = submit(env, destination=target(project='p1', agent='a1'))
    second = submit(env, 'key2', target(project='p2', agent='a2'))
    other_machine = submit(env, 'key3', target(machine='vm2', project='p3', agent='a3'))
    assert env.db.reserve_next() == first
    assert env.db.reserve_next() == other_machine
    assert env.db.reserve_next() is None
    assert env.db.job(second)['status'] == 'queued'
    assert len(DB.resources(env.db.job(first))) == 3


def test_project_exclusion_shared_local_remote_and_ids_no_colon_alias(env):
    QueueRemote(env.db)
    first = submit(env, destination=target(project='demo'))
    local, _ = env.db.create_job(dedup_key='local', project_id='demo', agent_id='a1', title='Local',
                                 instructions='Fixture', criteria=['ok'], created_by='test')
    assert env.db.reserve_next() == first and env.db.reserve_next() is None
    a = {'project_id': 'p', 'agent_id': 'a', 'target_json': json.dumps(target(machine='x:y', thread='z'))}
    b = {'project_id': 'p', 'agent_id': 'a', 'target_json': json.dumps(target(machine='x', thread='y:z'))}
    assert DB.resources(a)[2] != DB.resources(b)[2]


def test_ended_graph_recovery_reconciles_existing_ledger_no_second_effect(env):
    manager = QueueRemote(env.db); engine = make_engine(env, manager)
    jid = submit(env); assert env.db.reserve_next() == jid
    assert engine.run(jid, 'new')[0] == 'done'
    assert not engine.state(jid).next
    recovered = make_engine(env, manager)
    dispatcher = Dispatcher(env.db, recovered, 1)
    launches = []
    def inline(j, mode, resume=None):
        launches.append((j, mode)); recovered.run(j, mode, resume); return True
    dispatcher.launch = inline
    dispatcher.recover(); dispatcher.recover()
    assert launches == [(jid, 'new'), (jid, 'new')]
    assert manager.effects == [jid] and len(manager.calls) == 3
    assert env.db.job(jid)['status'] == 'running' and len(env.db.reservations()) == 3


def test_crash_after_remote_effect_restart_never_reissues(env):
    manager = QueueRemote(env.db); manager.crash = True
    engine = make_engine(env, manager); jid = submit(env); env.db.reserve_next()
    with pytest.raises(SimulatedCrash): engine.run(jid, 'new')
    manager.crash = False
    recovered = make_engine(env, manager)
    dispatcher = Dispatcher(env.db, recovered, 1)
    dispatcher.launch = lambda j, mode, resume=None: recovered.run(j, mode, resume)
    dispatcher.recover()
    assert manager.effects == [jid] and env.db.job(jid)['status'] == 'uncertain'
    assert len(env.db.reservations()) == 3


def test_timeout_no_generic_dispatcher_retry_or_secret_log(env):
    manager = QueueRemote(env.db); manager.timeout = True
    engine = make_engine(env, manager); jid = submit(env); env.db.reserve_next()
    assert engine.run(jid, 'new')[0] == 'done'
    assert env.db.job(jid)['status'] == 'uncertain'
    assert manager.effects == [jid]
    assert 'password' not in json.dumps([dict(x) for x in env.db.events(jid)])
    assert not env.herdr.prompts


def test_manager_missing_keeps_reservation_not_local_fallback(env):
    QueueRemote(env.db); jid = submit(env); env.db.reserve_next()
    engine = make_engine(env, None); engine.run(jid, 'new')
    assert env.db.job(jid)['status'] == 'blocked' and len(env.db.reservations()) == 3
    assert not env.herdr.prompts


def test_remote_cancellation_before_delivery_keeps_existing_queue_semantics(env):
    manager = QueueRemote(env.db); engine = make_engine(env, manager)
    jid = submit(env); env.db.reserve_next()
    assert env.db.cancel(jid, 'test') == 'requested'
    engine.run(jid, 'new')
    assert env.db.job(jid)['status'] == 'cancelled' and not env.db.reservations() and not manager.effects


def test_remote_dependencies_gate_and_local_dep_semantics_unchanged(env):
    manager = QueueRemote(env.db)
    jid = submit(env, destination=target(remote_dependencies=['upstream']))
    assert env.db.reserve_next() is None
    manager.accepted.add('upstream')
    assert env.db.reserve_next() == jid
    manager.accept(jid)
    child = submit(env, 'child')
    task = env.db.job(child)['task_id']
    with env.db.tx() as c:
        c.execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=?',
                  (json.dumps([env.db.job(jid)['task_id']]), task))
    assert env.db.reserve_next() == child


def test_scheduler_single_queue_recurring_remote_no_duplicate_or_early_release(env):
    manager = QueueRemote(env.db); engine = make_engine(env, manager)
    rev = {'title': 'Recurring', 'objective': 'Only fixture', 'agent_id': 'remoteagent', 'target': target(),
           'priority': 0, 'depends_on': [], 'instructions': 'Fixture', 'criteria': ['Receipt']}
    sid, _ = create(env.db, create_key='scheduled-key-1234567890', project_id='remoteproj', rev=rev,
                    spec=Spec('interval', 'UTC', 1000, 1060, interval_s=60), activate=True, by='tester', at=990)
    scheduler = Scheduler(env.db)
    scheduler.tick(1000); scheduler.tick(1000)
    assert len(env.db.jobs()) == 1
    first = env.db.reserve_next(); engine.run(first, 'new')
    scheduler.tick(1060); scheduler.tick(1060)
    assert len(env.db.jobs()) == 2 and env.db.reserve_next() is None
    # A technical-only success is not acceptance and manager keeps main running.
    assert env.db.job(first)['status'] == 'running' and len(env.db.reservations()) == 3
    manager.accept(first)
    second = env.db.reserve_next(); assert second and second != first
    engine.run(second, 'new'); manager.fail(second)
    assert not env.db.reservations() and manager.effects == [first, second]
    assert env.db.one('SELECT state FROM schedules WHERE id=?', (sid,))['state'] == 'finished'


def test_remote_acceptance_invalidated_blocks_local_dependency_without_reopening_history(env):
    manager = QueueRemote(env.db)
    jid = submit(env); env.db.reserve_next(); manager.accept(jid)
    child, _ = env.db.create_job(dedup_key='local-child', project_id='demo', agent_id='a1', title='Local',
                                 instructions='Fixture', criteria=['ok'], created_by='test')
    with env.db.tx() as c:
        c.execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=?',
                  (json.dumps([env.db.job(jid)['task_id']]), env.db.job(child)['task_id']))
    manager.accepted.clear()  # a later receipt invalidated acceptance, historical succeeded remains
    assert env.db.job(jid)['status'] == 'succeeded'
    assert env.db.reserve_next() is None
    view = explain(env.db, child)
    assert not view['dependencies'][0]['satisfied']
    assert any(row['code'] == 'dependencies' for row in view['reasons'])
    manager.accepted.add(jid)
    assert env.db.reserve_next() == child


def test_remote_completion_guard_missing_or_exception_is_not_success(env):
    jid = submit(env); env.db.update_job(jid, status='succeeded')
    assert not env.db.dependency_succeeded(env.db.job(jid))
    def broken(_): raise RuntimeError('private')
    env.db.remote_completion_valid = broken
    assert not env.db.dependency_succeeded(env.db.job(jid))
