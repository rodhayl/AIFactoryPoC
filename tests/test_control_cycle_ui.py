"""Real HTTP/SQLite/reader integration; inert notification transport, local Git only."""
from dataclasses import replace
import re
import threading

import pytest
from starlette.testclient import TestClient

from orchestrator.agent_inbox import Source
from orchestrator.bridge_manager import BridgeManager
from orchestrator.web import create_app
from test_control_cycle import native, observed, finish_fields  # noqa: F401
from test_orchestrator import env  # noqa: F401
from test_workspace import HDR, InertDispatcher
from test_bridge_manager import Notifier


@pytest.fixture
def ui(native, env):
    n = native
    env.cfg.projects[n.project.id] = n.project
    env.cfg.bridges[n.project.id] = n.bridge
    sid = n.project.control_followup_source
    env.cfg.inbound_sources[sid] = Source(sid, n.project.id, n.spec.executor_id, '', 'bridge',
                                         enabled=True, state_path=str(n.project.control_state),
                                         expected_source=n.spec.source, thread_id=n.bridge.thread_id)
    manager = BridgeManager(n.db, env.cfg, notifier=Notifier())
    manager.control_cycles.reader_factory = n.reader_factory
    dispatch = InertDispatcher()
    app = create_app(env.cfg, n.db, dispatch, env.herdr, b'q'*32, bridges=manager)
    client = TestClient(app, client=('127.0.0.1', 5000))
    yield n, manager, client, dispatch
    manager.close()


def form(c):
    page=c.get('/projects/fixture/control', headers=HDR)
    assert page.status_code==200
    return {k:re.search('name="'+k+'" value="([^"]+)"',page.text)[1] for k in ('csrf','revision','fingerprint')},page


def post(c, data):
    return c.post('/projects/fixture/control/action',headers=HDR,data=data,follow_redirects=False)


def test_get_only_retention_and_csrf_reject_without_reader(ui):
    n,m,c,d=ui
    before=len(n.calls)
    f,page=form(c)
    assert 'Ciclo del propietario CONTROL' in page.text and 'Consultar y conciliar' in page.text
    assert len(n.calls)==before
    r=post(c,{**f,'action':'check','csrf':'bad'})
    assert r.status_code==403 and len(n.calls)==before
    assert not m.notifier.sent and not d.launches


def test_http_check_accept_finish_and_duplicate_post_no_extra_notice(ui):
    n,m,c,d=ui
    f,_=form(c)
    assert post(c,{**f,'action':'check'}).status_code==303
    f,page=form(c)
    obs=m.control_cycles.view('fixture')['observation']
    fields={**f,'action':'accept','control_sha256':obs['control_sha256'],'control_commit':obs['control_commit']}
    assert post(c,fields).status_code==303
    before=len(n.calls)
    assert post(c,fields).status_code==303
    assert len(n.calls)==before
    f,page=form(c)
    accepted=m.control_cycles.view('fixture')['observation']
    assert accepted['acceptance']['executor_id']==n.spec.executor_id
    assert 'TODOS los pendientes' in page.text or 'Todos los pendientes' in page.text
    receipt=finish_fields(n,accepted)
    assert post(c,{**f,**receipt,'whole_assignment_completed':'no','action':'finish'}).status_code==409
    assert post(c,{**f,**receipt,'whole_assignment_completed':'yes','action':'finish'}).status_code==303
    assert m.control_cycles.view('fixture')['observation']['status']=='NO_CHANGE'
    assert not m.notifier.sent and not d.launches and not n.db.rows('SELECT * FROM jobs')


def test_same_tick_owner_and_action_no_second_dispatch(ui):
    n,m,c,d=ui
    m.tick('fixture')
    assert 'fixture' in m._owners
    first_calls=len(n.calls)
    m.tick('fixture')
    assert len(n.calls)==first_calls
    n.publish(b'Changed legitimate infrastructure CONTROL fixture.\n')
    with n.db.tx() as db:
        db.execute('UPDATE managed_bridges SET next_check=0 WHERE project_id=?',('fixture',))
    m.tick('fixture')
    assert len(m.notifier.sent)==1
    f,_=form(c)
    assert post(c,{**f,'action':'check'}).status_code==303
    obs=m.control_cycles.view('fixture')['observation'];f,_=form(c)
    assert post(c,{**f,'action':'accept','control_sha256':obs['control_sha256'],'control_commit':obs['control_commit']}).status_code==303
    assert len(m.notifier.sent)==1
    assert not d.launches


def test_stale_form_and_foreign_fingerprint_do_not_call_reader(ui):
    n,m,c,d=ui
    f,_=form(c)
    assert post(c,{**f,'action':'check'}).status_code==303
    before=len(n.calls)
    assert post(c,{**f,'action':'check'}).status_code==409
    assert post(c,{**form(c)[0],'fingerprint':'0'*64,'action':'check'}).status_code==409
    assert len(n.calls)==before


def test_pause_before_action_preserves_old_owner_and_no_reader(ui):
    n,m,c,d=ui
    f,_=form(c)
    with n.db.tx() as db:
        db.execute('UPDATE managed_bridges SET enabled=0 WHERE project_id=?',('fixture',))
    before=len(n.calls)
    assert post(c,{**f,'action':'check'}).status_code==409
    assert len(n.calls)==before and not m.notifier.sent


def test_legacy_project_does_not_gain_controls(env):
    from test_workspace import client
    from orchestrator.config import Project
    env.cfg.projects['legacy']=Project('legacy','Legacy',env.proj,'control',None)
    c,_=client(env)
    result=c.get('/projects/legacy/control',headers=HDR)
    assert result.status_code==200
    assert 'control-cycle' not in result.text and '/control/action' not in result.text


def test_concurrent_double_post_is_serialized_on_same_bridge_mutex(ui):
    from concurrent.futures import ThreadPoolExecutor
    n,m,c,d=ui
    f,_=form(c);assert post(c,{**f,'action':'check'}).status_code==303
    obs=m.control_cycles.view('fixture')['observation'];f,_=form(c)
    fields={**f,'action':'accept','control_sha256':obs['control_sha256'],'control_commit':obs['control_commit']}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:post(c,fields).status_code,range(2)))
    assert results==[303,303]
    assert len(n.db.rows("SELECT * FROM control_cycle_operations WHERE kind='accept'"))==1
    assert sum('accept' in command for command in n.calls)==1
    assert not m.notifier.sent


def test_reader_reuses_exact_wait_lock_already_held_by_bridge(native,env):
    from orchestrator.control_cycle import reader_exclusion
    from orchestrator.control_reader import ReaderError
    n=native
    bridge=replace(n.bridge,lock_name='trading-linux-control-reader-v1.wait.lock')
    env.cfg.projects['fixture']=n.project;env.cfg.bridges['fixture']=bridge
    env.cfg.inbound_sources['native']=n.cfg.inbound_sources['native']
    # Isolated DB was configured with another fixture binding; use a fresh DB,
    # never rewrite an existing deployment fingerprint to make a test pass.
    from orchestrator.db import DB
    db=DB(n.tmp_path/'same-lock.sqlite')
    m=BridgeManager(db,env.cfg,notifier=Notifier())
    m.control_cycles.reader_factory=n.reader_factory
    try:
        m.tick('fixture')
        assert m.control_cycles.view('fixture')['status']=='NEW'
        assert m.view()[0]['owner_held']
        with pytest.raises(ReaderError,match='WAIT_HANDOFF'):
            with reader_exclusion(n.project): pass  # Competing owner still rejected.
        v=m.control_cycles.view('fixture');obs=v['observation']
        result=m.control_action('fixture','accept',dict(control_sha256=obs['control_sha256'],control_commit=obs['control_commit']),
                                revision=v['revision'],fingerprint=v['fingerprint'])
        assert result['accepted_now'] and not m.notifier.sent
    finally:m.close()


def test_finish_validation_retains_allowlisted_draft_and_original_revision(ui):
    n,m,c,d=ui
    f,_=form(c);assert post(c,{**f,'action':'check'}).status_code==303
    obs=m.control_cycles.view('fixture')['observation'];f,_=form(c)
    assert post(c,{**f,'action':'accept','control_sha256':obs['control_sha256'],'control_commit':obs['control_commit']}).status_code==303
    obs=m.control_cycles.view('fixture')['observation'];f,_=form(c)
    receipt=finish_fields(n,obs)
    bad={**f,**receipt,'receipt_sha256':'f'*64,'whole_assignment_completed':'yes','action':'finish'}
    result=post(c,bad)
    assert result.status_code==409
    for key in ('receipt_file','receipt_sha256','revision','fingerprint','control_sha256','acceptance_id'):
        assert 'name="'+key+'" value="'+str(bad[key])+'"' in result.text
    assert 'revisión ORIGINAL' in result.text
    assert 'target="_blank"' in result.text
    assert m.control_cycles.view('fixture')['observation']['status']=='ACCEPTED_PENDING'
    assert not n.db.rows("SELECT * FROM control_cycle_operations WHERE kind='finish'")
