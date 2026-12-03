import re
from dataclasses import replace
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from test_orchestrator import env
from test_workspace import HDR, InertDispatcher
from orchestrator.bridge_manager import Bridge, BridgeManager
from orchestrator.web import create_app


@pytest.fixture
def app_env(env):
    bridge = Bridge('demo','origin','https://example.invalid/private.git','coordination','CONTROL.md',
        'fixture:demo','f2a580ec-6483-5818-bdf1-f6538e00cb20','/no-real-codex',
        'compatible.wait.lock','bridge-ledger','a'*40)
    env.cfg = replace(env.cfg, bridges={'demo':bridge})
    manager = BridgeManager(env.db,env.cfg)
    dispatch = InertDispatcher()
    app = create_app(env.cfg,env.db,dispatch,env.herdr,b'q'*32,bridges=manager)
    env.client = TestClient(app,client=('127.0.0.1',5000))
    env.manager,env.dispatch = manager,dispatch
    yield env
    manager.close()


def form(env, action='enable', **kwargs):
    html=env.client.get('/bridges',headers=HDR).text
    token=re.search('name="csrf" value="([^"]+)"',html).group(1)
    row=env.manager.view()[0]
    return dict(csrf=token,revision=str(row['revision']),fingerprint=row['fingerprint'],action=action,**kwargs)


def test_gui_get_is_readonly_and_labels_observation_limits(app_env):
    e=app_env
    before=list(e.db.conn().iterdump())
    response=e.client.get('/bridges',headers=HDR)
    assert response.status_code==200
    assert before==list(e.db.conn().iterdump())
    assert 'no está en marcha' in response.text
    assert 'no retenido por este proceso' in response.text
    assert 'no demuestra recepción, ejecución ni aceptación' in response.text
    assert not e.dispatch.launches and not e.herdr.prompts


def test_gui_authorization_origin_csrf_methods_and_scope(app_env):
    e=app_env; data=form(e)
    for headers in ({}, {**HDR,'origin':'https://hostile.invalid'}, {**HDR,'tailscale-user-login':'no@example.invalid'},
                    {**HDR,'sec-fetch-site':'cross-site'}):
        assert e.client.post('/bridges/demo/action',headers=headers,data=data).status_code==403
    assert e.client.post('/bridges/demo/action',headers=HDR,data={**data,'csrf':'wrong'}).status_code==403
    assert e.client.get('/bridges/demo/action',headers=HDR).status_code==405
    assert e.client.post('/bridges/other/action',headers=HDR,data=data).status_code==404
    assert not e.manager.view()[0]['enabled']


def test_gui_stale_form_never_reactivates_after_pause(app_env):
    e=app_env; stale=form(e)
    assert e.client.post('/bridges/demo/action',headers=HDR,data=stale,follow_redirects=False).status_code==303
    assert e.client.post('/bridges/demo/action',headers=HDR,data=form(e,'disable'),follow_redirects=False).status_code==303
    assert e.client.post('/bridges/demo/action',headers=HDR,data=stale).status_code==409
    assert not e.manager.view()[0]['enabled']
    assert not e.dispatch.launches and not e.herdr.prompts


@pytest.mark.parametrize('value',['NaN','inf','0','-1','9999999999999999999999999','<script>'])
def test_bad_interval_post_cannot_change_state(app_env,value):
    e=app_env; before=e.manager.view()[0]
    response=e.client.post('/bridges/demo/action',headers=HDR,data=form(e,'interval',poll_seconds=value))
    assert response.status_code==400
    assert e.manager.view()[0]==before

