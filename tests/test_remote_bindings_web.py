"""Wizard scope is an explicit user choice, never inferred from inventory."""
from copy import deepcopy

import pytest
from starlette.testclient import TestClient

from orchestrator.web import create_app
from test_orchestrator import env  # noqa: F401
from test_remote_availability import manager_for
from test_remote_web import Forms
from test_workspace import HDR, InertDispatcher


class Admin:
    def __init__(self):
        self.calls=[]
        self.rows=[{'id':'inventory-request-001','action':'bindings_inventory','phase':'observed','created_at':1000,'by':'owner',
                    'plan':{'release':{'sha':'a'*40},'unit':'own.service','authority_id':'central','bindings':[],
                            'binding_inventory':{'observed_at':1000,'diagnostics':[], 'candidates':[
                                {'candidate_id':'b'*64,'project_id':'remoteproject','agent_id':'remoteagent','thread_id':'native-thread',
                                 'backend':'herdr','herdr_name':'existing-native','phase':'idle','existing':False,'identity_source':'herdr_agent_session'},
                                {'candidate_id':'c'*64,'project_id':'demo','agent_id':'worker','thread_id':'thread-existing',
                                 'backend':'herdr','herdr_name':'old','phase':'unknown','existing':True,'identity_source':'configured_binding'}]}}}]
    def configured(self,mid): return {'actions':['review','bindings_inventory','add_bindings'],'user':'owner','address':'machine.tailtest.ts.net','scope':'user','port':22}
    def records(self,mid): return deepcopy(self.rows)
    def prepare(self,*args,**kw): self.calls.append((args,deepcopy(kw))); return {'phase':'prepared'}


@pytest.fixture
def ui(env):
    manager=manager_for(env.cfg);manager.admin=Admin();dispatcher=InertDispatcher()
    c=TestClient(create_app(env.cfg,env.db,dispatcher,env.herdr,b'q'*32,remotes=manager),client=('127.0.0.1',5000))
    return c,manager,dispatcher


def form(page): return next(x['fields'] for x in Forms(page.text).forms if x['action'].endswith('/bindings/prepare'))


def submit(ui,**extra):
    c,manager,_=ui
    page=c.get('/machines/machine',headers=HDR)
    data={**form(page),'candidate_id':['b'*64],'confirm_scope':'yes',**extra}
    return c.post('/machines/machine/bindings/prepare',data=data,headers=HDR),data


def test_get_provenance_registered_unknown_and_cancel_never_connect(ui):
    c,m,d=ui;before=len(m.transport.calls)
    page=c.get('/machines/machine',headers=HDR)
    assert 'Identidad nativa declarada por Herdr' in page.text and 'Configuración conservada; identidad actual no acreditada' in page.text
    assert 'Descartar selección' in page.text and 'native-thread' in page.text
    assert not m.admin.calls and len(m.transport.calls)==before and not d.wakes
    assert m.get_machine('machine')['projects']==['demo']


def test_readonly_selection_adds_project_not_dispatch_permission(ui):
    response,data=submit(ui)
    assert response.status_code==200
    c,m,d=ui;machine=m.get_machine('machine')
    assert machine['projects']==['demo','remoteproject'] and machine['agents']=={'demo':['worker'],'remoteproject':[]}
    assert machine['status']=='unpaired'
    args,kw=m.admin.calls[0]
    assert args[1]=='add_bindings' and args[2]==machine['revision']
    assert kw['binding_selection']==[{'candidate_id':'b'*64,'dispatch_enabled':False,'handoff_confirmed':False}]
    assert not d.wakes and m.list_jobs('machine')==[]
    # Same old form cannot repeat an authorization or plan after the revision changed.
    assert c.post('/machines/machine/bindings/prepare',data=data,headers=HDR).status_code==409
    assert len(m.admin.calls)==1


def test_dispatch_authorizes_only_explicit_selected_pair_and_handoff(ui):
    response,_=submit(ui,allow_dispatch='yes',confirm_handoff='yes')
    assert response.status_code==200
    _,m,_=ui
    assert m.get_machine('machine')['agents']=={'demo':['worker'],'remoteproject':['remoteagent']}
    assert m.admin.calls[0][1]['binding_selection'][0]['handoff_confirmed'] is True


@pytest.mark.parametrize('changes',[{'confirm_scope':''},{'allow_dispatch':'yes'}, {'candidate_id':['f'*64]},
                                    {'candidate_id':['c'*64]}, {'candidate_id':['b'*64,'b'*64]}, {'inventory_id':'other-inventory-001'}])
def test_invalid_or_unconfirmed_choices_do_not_grant_scope(ui,changes):
    response,_=submit(ui,**changes)
    assert response.status_code==400
    _,m,_=ui
    assert m.get_machine('machine')['projects']==['demo'] and not m.admin.calls


def test_ready_machine_requires_pause_without_silently_changing_scope(ui):
    c,m,_=ui;machine=m.get_machine('machine')
    m.action('machine','activate',machine['revision'],'activate-before-bindings','owner')
    response,_=submit(ui)
    assert response.status_code==400 and 'Pausa los nuevos trabajos' in response.text
    assert m.get_machine('machine')['status']=='ready' and m.get_machine('machine')['projects']==['demo'] and not m.admin.calls


def test_failed_new_inventory_does_not_offer_old_candidates(ui):
    c,m,_=ui
    m.admin.rows.insert(0,{'id':'new-inventory-001','action':'bindings_inventory','phase':'failed','created_at':1001,'by':'owner'})
    page=c.get('/machines/machine',headers=HDR)
    assert 'data-bindings-wizard' not in page.text
    assert 'Consulta el inventario para seleccionar' in page.text
    assert not m.admin.calls


def test_csrf_and_origin_protect_scope_authorization(ui):
    c,m,_=ui;data={**form(c.get('/machines/machine',headers=HDR)),'candidate_id':['b'*64],'confirm_scope':'yes'}
    assert c.post('/machines/machine/bindings/prepare',data={**data,'csrf':'bad'},headers=HDR).status_code==403
    assert c.post('/machines/machine/bindings/prepare',data=data,headers={**HDR,'origin':'https://evil.invalid'}).status_code==403
    assert not m.admin.calls and m.get_machine('machine')['projects']==['demo']
