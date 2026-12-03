"""The release wizard only chooses a fixed SHA and prepares an explicit admin plan."""
from copy import deepcopy

import pytest
from starlette.testclient import TestClient

from orchestrator.web import create_app
from test_orchestrator import env  # noqa: F401
from test_remote_availability import manager_for
from test_remote_web import Forms
from test_workspace import HDR, InertDispatcher


class Admin:
    def __init__(self): self.calls = []; self.enabled = True
    def configured(self, mid):
        return {'actions': ['review', 'prepare_release'], 'release_config': '/fixed/remote-profile.json',
                'address': 'machine.tailtest.ts.net', 'user': 'owner', 'scope': 'user', 'checkout': '/fixed/checkout'} if self.enabled else None
    def records(self, mid): return []
    def prepare(self, mid, action, revision, key, by, *, release_sha=''):
        self.calls.append((mid, action, revision, key, by, release_sha))
        return {'phase': 'prepared'}


@pytest.fixture
def wizard(env):
    manager = manager_for(env.cfg); manager.admin = Admin(); dispatcher = InertDispatcher()
    c = TestClient(create_app(env.cfg, env.db, dispatcher, env.herdr, b'q'*32, remotes=manager), client=('127.0.0.1', 5000))
    return c, manager, dispatcher


def form(page):
    return next(x['fields'] for x in Forms(page.text).forms if x['fields'].get('action') == 'prepare_release')


def test_get_missing_profile_and_cancel_have_no_effect(wizard):
    c, manager, dispatcher = wizard
    page = c.get('/machines/machine', headers=HDR)
    assert 'Preparar una release aislada' in page.text and 'name="release_sha"' in page.text
    assert 'Descartar selección sin aplicar' in page.text
    assert manager.admin.calls == []
    manager.admin.enabled = False
    page = c.get('/machines/machine', headers=HDR)
    assert 'falta un perfil SSH autorizado con preparación' in page.text and 'name="release_sha"' not in page.text
    assert not dispatcher.wakes


def test_release_form_only_forwards_sha_and_does_not_apply(wizard):
    c, manager, _ = wizard
    page = c.get('/machines/machine', headers=HDR)
    data = {**form(page), 'release_sha': 'a'*40, 'confirm_ssh': 'yes', 'command': 'forbidden', 'repository': 'https://evil.invalid/repo.git'}
    response = c.post('/machines/machine/maintenance/prepare', data=data, headers=HDR)
    assert response.status_code == 200
    assert len(manager.admin.calls) == 1
    assert manager.admin.calls[0][-1] == 'a'*40 and manager.admin.calls[0][1] == 'prepare_release'
    assert manager.transport.calls[-1]['operation'] == 'capabilities'


@pytest.mark.parametrize('sha', ['main','latest','../../escape','A'*40,'a'*39,'a'*41])
def test_invalid_sha_keeps_draft_without_admin_or_install_effect(wizard, sha):
    c, manager, _ = wizard
    page = c.get('/machines/machine', headers=HDR)
    data = {**form(page), 'release_sha': sha, 'confirm_ssh': 'yes'}
    response = c.post('/machines/machine/maintenance/prepare', data=data, headers=HDR)
    assert response.status_code == 400
    assert 'SHA Git completo' in response.text and manager.admin.calls == []
    assert 'value="' + sha[:40] + '"' in response.text
    assert form(response)['revision'] == data['revision'] and form(response)['request_key'] == data['request_key']


def test_csrf_and_origin_protect_release_preparation(wizard):
    c, manager, _ = wizard
    page = c.get('/machines/machine', headers=HDR)
    data = {**form(page), 'release_sha': 'a'*40, 'confirm_ssh': 'yes'}
    assert c.post('/machines/machine/maintenance/prepare', data={**data, 'csrf':'bad'}, headers=HDR).status_code == 403
    assert c.post('/machines/machine/maintenance/prepare', data=data, headers={**HDR,'origin':'https://evil.invalid'}).status_code == 403
    assert manager.admin.calls == []
