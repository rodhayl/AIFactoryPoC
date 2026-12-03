"""Real local registry and HTTP, with inert Herdr; no maintenance is executed."""
import pytest
from starlette.testclient import TestClient

from orchestrator.remote_machines import RemoteMachineError
from orchestrator.web import create_app
from test_local_agent_bridge import local  # noqa: F401
from test_orchestrator import env  # noqa: F401
from test_remote_web import Forms, fields
from test_remote_web_service import setup
from test_workspace import HDR, InertDispatcher


def snapshot(manager):
    with manager.store.connect() as c:
        return {t: [tuple(r) for r in c.execute('SELECT * FROM '+t)]
                for t in ('remote_machines','remote_requests','remote_admin_attempts')}


@pytest.fixture
def ui(local):
    x=local
    app=create_app(x.cfg,x.db,InertDispatcher(),x.h,b'q'*32,remotes=x.m)
    with TestClient(app,client=('127.0.0.1',1234)) as client:
        yield x,client


def test_local_get_only_offers_central_maintenance_and_remains_passive(ui,monkeypatch):
    x,c=ui
    def forbidden(*a,**kw):pytest.fail('GET must not consult native transport or SSH administration')
    monkeypatch.setattr(x.h,'agent_get',forbidden)
    admin_calls=[]
    for method in ('configured','records'):
        original=getattr(x.m.admin,method)
        def counted(*a,_method=method,_original=original,**kw):
            admin_calls.append(_method);return _original(*a,**kw)
        monkeypatch.setattr(x.m.admin,method,counted)
    before=snapshot(x.m)
    for _ in range(2):
        r=c.get('/machines/local-primary',headers=HDR);assert r.status_code==200
        assert 'Mantenimiento central' in r.text and 'href="/operation/maintenance"' in r.text
        for marker in ('data-enrollment-command','data-ssh-command','remote-release-preparation',
                       'remote-bindings-wizard','data-remote-maintenance','data-remote-admin',
                       'falta un perfil SSH','prepare_update','prepare_rollback','prepare_uninstall'):
            assert marker not in r.text
        for suffix in ('/verify','/availability','/action'):
            assert any((f['action'] or '').endswith(suffix) for f in Forms(r.text).forms)
    assert not admin_calls
    assert snapshot(x.m)==before and not x.h.prompts and not x.db.jobs()


@pytest.mark.parametrize('action',['prepare_update','prepare_rollback','prepare_uninstall'])
def test_local_plan_posts_and_direct_calls_rejected_without_mutation(ui,action):
    x,c=ui;p=c.get('/machines/local-primary',headers=HDR)
    data=fields(p,'/verify');data.update(action=action,confirm_plan='yes')
    before=snapshot(x.m)
    for _ in range(2):
        r=c.post('/machines/local-primary/action',data=data,headers=HDR,follow_redirects=False)
        assert r.status_code==400 and 'mantenimiento central' in r.text.lower()
        assert snapshot(x.m)==before
    with pytest.raises(RemoteMachineError):
        x.m.action('local-primary',action,x.m.get_machine('local-primary')['revision'],'direct-local-plan-01','owner')
    assert snapshot(x.m)==before and not x.h.prompts


@pytest.mark.parametrize('path,extra',[
    ('/maintenance/prepare',{'action':'review','confirm_ssh':'yes'}),
    ('/maintenance/prepare',{'action':'prepare_release','confirm_ssh':'yes','release_sha':'a'*40}),
    ('/maintenance/missing-record/apply',{'confirm_ssh':'yes','confirm_effect':'yes'}),
    ('/bindings/prepare',{'confirm_scope':'yes'}),
])
def test_local_ssh_routes_rejected_before_admin_or_scope_mutation(ui,monkeypatch,path,extra):
    x,c=ui;data=fields(c.get('/machines/local-primary',headers=HDR),'/verify');data.update(extra)
    def forbidden(*a,**kw):pytest.fail('Local POST must not call remote admin or configure scope')
    monkeypatch.setattr(x.m.admin,'prepare',forbidden);monkeypatch.setattr(x.m.admin,'apply',forbidden)
    monkeypatch.setattr(x.m,'configure',forbidden)
    before=snapshot(x.m)
    r=c.post('/machines/local-primary'+path,data=data,headers=HDR,follow_redirects=False)
    assert r.status_code==400 and 'mantenimiento central' in r.text.lower()
    assert snapshot(x.m)==before and not x.h.prompts


def test_local_permitted_controls_keep_contract(ui):
    x,c=ui
    for action in ('pause','resume','disable'):
        p=c.get('/machines/local-primary',headers=HDR)
        data=next(f['fields'] for f in Forms(p.text).forms if f['fields'].get('action')==action)
        assert c.post('/machines/local-primary/action',data=data,headers=HDR,follow_redirects=False).status_code==303
        assert x.m.get_machine('local-primary')['status']=={'pause':'paused','resume':'ready','disable':'disabled'}[action]
    assert not x.h.prompts and not x.db.jobs()


def test_https_keeps_enrollment_and_three_plans(env):
    c,m,transport,_=setup(env);page=c.get('/machines/linux',headers=HDR)
    assert 'data-enrollment-command' in page.text and 'data-remote-maintenance' in page.text
    assert 'remote-release-preparation' in page.text and 'remote-bindings-wizard' in page.text
    for action in ('prepare_update','prepare_rollback','prepare_uninstall'):
        data=fields(c.get('/machines/linux',headers=HDR),'/verify');data.update(action=action,confirm_plan='yes')
        assert c.post('/machines/linux/action',data=data,headers=HDR,follow_redirects=False).status_code==303
        machine=m.get_machine('linux');assert machine['last_plan']['action']==action
        assert machine['last_plan']['manual_command'] and not machine['last_plan']['applied']
    assert transport.calls==[]


def test_local_capability_and_dated_observation_posts_remain_available(ui):
    x,c=ui
    for suffix in ('/verify','/availability'):
        data=fields(c.get('/machines/local-primary',headers=HDR),suffix)
        assert c.post('/machines/local-primary'+suffix,data=data,headers=HDR,follow_redirects=False).status_code==303
    machine=x.m.get_machine('local-primary')
    assert machine['capabilities'] and machine['availability']['aio']['checked_at']
    assert machine['availability']['aio']['agents'][0]['identity']=='matched'
    assert not x.h.prompts and not x.db.jobs()


def test_local_admin_rejects_even_if_ssh_profile_were_configured(ui,monkeypatch):
    x,_=ui
    def forbidden(*a,**kw):pytest.fail('Do not inspect or execute a remote SSH profile for local transport')
    monkeypatch.setattr(x.m.admin,'configured',forbidden)
    before=snapshot(x.m)
    with pytest.raises(RemoteMachineError,match='mantenimiento central'):
        x.m.admin.prepare('local-primary','review',x.m.get_machine('local-primary')['revision'],'local-admin-reject-01','owner')
    assert snapshot(x.m)==before


def test_old_cached_empty_plan_cannot_bypass_local_guard(ui):
    import hashlib,json
    from orchestrator.remote_machines import canonical
    x,c=ui;machine=x.m.get_machine('local-primary');key='legacy-empty-plan-01'
    payload={'action':'prepare_update','revision':machine['revision'],'by':'owner'}
    with x.m.store.connect() as conn:
        conn.execute('INSERT INTO remote_requests VALUES(?,?,?,?)',('action:local-primary',key,
                     hashlib.sha256(canonical(payload)).hexdigest(),json.dumps({'last_plan':{'manual_command':''}})))
    before=snapshot(x.m)
    with pytest.raises(RemoteMachineError,match='mantenimiento central'):
        x.m.action('local-primary','prepare_update',machine['revision'],key,'owner')
    assert snapshot(x.m)==before
