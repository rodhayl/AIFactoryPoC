"""Synthetic restored history through the real GUI; restored state stays inert."""
from dataclasses import replace
from types import SimpleNamespace
import copy
import hashlib
import sqlite3
import threading

import pytest

from orchestrator import backup, scheduling
from orchestrator.bridge_manager import BridgeManager
from orchestrator.db import DB
from orchestrator.web import create_app
from starlette.testclient import TestClient
from test_workspace import env, job, InertDispatcher, HDR, AT  # noqa: F401


def test_restored_history_and_pending_render_without_writes_or_dispatch(env, tmp_path, monkeypatch):
    completed = job(env, 'restored-history', status='succeeded')
    pending = job(env, 'restored-pending', status='uncertain')
    env.db.set_intent(pending['id'], 'send_prompt', 'uncertain', {'attempt': 'original'})
    env.db.event(pending['id'], 'recovery_error', 'Synthetic retained diagnostic')
    backup.copy_sqlite(env.cfg.data_dir / 'ck.sqlite', env.cfg.data_dir / 'checkpoints.sqlite')
    external = tmp_path / 'external'; external.mkdir()
    (external / 'cursor.json').write_text('{"cursor":"original","state":"uncertain"}')
    snapshot, restored = tmp_path / 'snapshot', tmp_path / 'restored'
    backup.create_backup(env.cfg.data_dir, snapshot, includes={'synthetic-owner': external})
    result = backup.restore_test(snapshot, restored)
    assert result['runtime_blocked'] and not result['dispatch_started']
    with pytest.raises(backup.BackupError):
        backup.assert_runtime_allowed(restored / 'data')
    before = {str(p.relative_to(restored)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in restored.rglob('*') if p.is_file()}

    # The normal runtime remains forbidden. Only the HTTP test harness receives
    # an immutable connection; auxiliary GUI stores live in separate scratch.
    view_db = copy.copy(env.db)
    view_db.path = restored / 'data/app.sqlite'
    connections = []
    lock = threading.Lock()
    def readonly():
        conn = sqlite3.connect(view_db.path.as_uri() + '?mode=ro&immutable=1',
                               uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        with lock:
            connections.append(conn)
        return conn
    view_db.conn = readonly
    scratch = tmp_path / 'gui-scratch'; scratch.mkdir()
    view = SimpleNamespace(cfg=replace(env.cfg, data_dir=scratch), db=view_db, herdr=env.herdr)
    try:
        auxiliary = DB(scratch / 'auxiliary.sqlite')
        bridges = BridgeManager(auxiliary, view.cfg)
        # Goal runtime construction reconciles its own audits. This rehearsal
        # does not restore or execute goals; isolate that subsystem as well.
        from orchestrator import goal_web
        runtime = goal_web.Runtime
        monkeypatch.setattr(goal_web, 'Runtime',
                            lambda cfg, db, reviewer, remotes: runtime(cfg, auxiliary, reviewer, remotes))
        dispatcher = InertDispatcher()
        app = create_app(view.cfg, view_db, dispatcher, view.herdr, b'q' * 32,
                         scheduling.Scheduler(view_db, clock=lambda: AT),
                         clock=lambda: AT, bridges=bridges)
        browser = TestClient(app, client=('127.0.0.1', 5000))
        for path, marker in (('/tasks', 'restored-history'),
                             ('/jobs/' + completed['id'], 'restored-history'),
                             ('/jobs/' + pending['id'], 'restored-pending')):
            response = browser.get(path, headers=HDR)
            assert response.status_code == 200
            assert marker in response.text
        assert view_db.job(pending['id'])['status'] == 'uncertain'
        assert view_db.one('SELECT state FROM intents WHERE job_id=? AND kind=?',
                           (pending['id'], 'send_prompt'))['state'] == 'uncertain'
        assert dispatcher.launches == [] and dispatcher.wakes == 0
        assert env.herdr.prompts == []
    finally:
        for conn in connections:
            conn.close()
    after = {str(p.relative_to(restored)): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in restored.rglob('*') if p.is_file()}
    assert after == before
