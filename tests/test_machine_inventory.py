"""Machine authorization, dated agent observation and CONTROL are separate."""
from dataclasses import replace
import re
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from orchestrator.agent_inbox import Source
from orchestrator.bridge_manager import Bridge, GitChannel
from orchestrator.config import Project
from orchestrator.coordinator_view import control_destinations
from orchestrator.web import create_app
from test_orchestrator import env
from test_remote_availability import manager_for, observe
from test_workspace import HDR, InertDispatcher


def client(env, manager=None, cfg=None, now=1005):
    cfg=cfg or env.cfg;manager=manager or manager_for(cfg)
    app=create_app(cfg,env.db,InertDispatcher(),env.herdr,b'q'*32,remotes=manager,clock=lambda:now)
    return TestClient(app,client=('127.0.0.1',5000)),manager


@pytest.mark.parametrize('phase,label',[('idle','Inactivo observado'),('working','Ocupado observado'),('blocked','Bloqueado observado')])
def test_remote_brain_style_native_state_is_not_machine_enabled(env,phase,label):
    manager=manager_for(env.cfg);manager.transport.backend='codex';manager.transport.phase=phase
    manager.verify('machine',2,'owner','verify-machine-00002')
    item=manager.get_machine('machine');manager.action('machine','activate',item['revision'],'activate-machine-01','owner');observe(manager)
    c,m=client(env,manager);before=len(m.transport.calls)
    for _ in range(2):
        page=c.get('/machines',headers=HDR);assert page.status_code==200
        row=re.search(r'<tr data-machine-id="machine">(.*?)</tr>',page.text,re.S).group(1)
        assert 'Habilitada' in row and label in row and 'hace 5 s' in row
        assert 'Observación retenida' in row and '/machines/machine#remote-availability' in row
    assert len(m.transport.calls)==before and not env.db.jobs() and not env.herdr.prompts


def test_unobserved_agent_never_shows_idle_even_when_enabled(env):
    c,m=client(env);item=m.get_machine('machine');m.action('machine','activate',item['revision'],'activate-machine-01','owner');before=len(m.transport.calls)
    html=c.get('/machines',headers=HDR).text
    assert 'Habilitada' in html and 'Sin consulta de agentes' in html and 'Desconocido' in html
    assert 'Inactivo observado' not in html and len(m.transport.calls)==before


def test_foreign_or_stale_observation_keeps_unknown_and_date(env):
    m=manager_for(env.cfg);observe(m);machine=m.store.machine('machine');machine['availability']['demo']['agents'][0]['identity']='mismatch'
    with m.store.connect() as con:m.store.put(machine,con)
    c,m=client(env,m,now=1000000);html=c.get('/machines',headers=HDR).text
    assert 'Desconocido' in html and 'No coincide con el vínculo' in html and 'hace 11 días' in html
    assert 'Inactivo observado' not in html


def trading_config(env):
    project=Project('trading','Trading',env.proj,'control',control_state=env.cfg.data_dir/'not-read-control.json')
    binding=Bridge('trading','origin','git@github.com:org/private-trading.git','source','CONTROL.md','trading-bridge','ccb02f76-b621-52a1-a2f9-12f22afcff99','/secret/private/codex','lock','state',enabled=True)
    source=Source('trading-bridge','trading','codex','continuous','bridge',thread_id=binding.thread_id,state_path='/secret/private/state')
    return replace(env.cfg,projects={**env.cfg.projects,'trading':project},bridges={'trading':binding},inbound_sources={'trading-bridge':source})


def test_trading_control_visible_without_registration_or_product_reads(env,monkeypatch):
    cfg=trading_config(env);c,m=client(env,cfg=cfg)
    def forbidden(*a,**kw):pytest.fail('GET inventory must not contact/probe/read a product')
    monkeypatch.setattr(GitChannel,'snapshot',forbidden);monkeypatch.setattr(env.herdr,'agent_get',forbidden)
    from orchestrator import control
    monkeypatch.setattr(control,'read_state',forbidden)
    before=list(env.db.conn().iterdump());count=len(m.list_machines());calls=len(m.transport.calls)
    for _ in range(2):
        html=c.get('/machines',headers=HDR).text
        row=re.search(r'<tr data-control-project="trading">(.*?)</tr>',html,re.S).group(1)
        assert '/projects/trading/control' in row and 'CONTROL · Git existente' in row
        assert 'Estado del agente no verificado' in row and 'Canal habilitado' in row
        assert 'Consultar agentes' not in row and 'session/recover' not in row
        assert '/secret/private' not in html and 'private-trading.git' not in html
    assert len(m.list_machines())==count and len(m.transport.calls)==calls
    assert list(env.db.conn().iterdump())==before and not env.db.jobs()


def test_control_projection_no_duplicates_or_inferred_agent_activity(env):
    cfg=trading_config(env);rows=[{'project_id':'trading','enabled':0,'last_contact':1000,'status':'WORKING'}]
    projected=control_destinations(cfg,[],rows)
    assert len(projected)==1 and projected[0]['enabled'] is False and projected[0]['agent_id']=='codex'
    assert 'status' not in projected[0]  # channel WORKING never becomes agent working
    assert control_destinations(cfg,[{'projects':['trading']}],rows)==[]


@pytest.mark.parametrize('data,label',[
    ({'activity':{'phase':'working'}},'Ocupado observado'),
    ({'activity':{'phase':'idle'}},'Inactivo observado'),
    ({'paging':{'latest':{'scan':{'status':'completed'}}}},'Inactivo observado'),
    ({'paging':{'latest':{'scan':{'status':'inProgress'}}}},'Ocupado observado'),
])
def test_control_uses_only_verified_existing_native_metadata(env,data,label):
    import json
    from orchestrator.coordinator_view import retained_control_activity
    cfg=trading_config(env);b=cfg.bridges['trading'];native=Source('native-trading','trading','codex','continuous','codex',enabled=True,thread_id=b.thread_id,endpoint='ws://127.0.0.1:1234')
    cfg=replace(cfg,inbound_sources={**cfg.inbound_sources,'native-trading':native})
    with env.db.tx() as con:
        con.execute('insert into inbound_sources(source_key,checkpoint,status,refreshed_at) values(?,?,?,?)',(native.key(cfg),json.dumps(data),'MORE',1000))
    before=list(env.db.conn().iterdump());observed=retained_control_activity(cfg,env.db)
    assert observed['trading']['phase_label']==label and observed['trading']['checked_at']==1000
    c,m=client(env,cfg=cfg);html=c.get('/machines',headers=HDR).text
    row=re.search(r'<tr data-control-project="trading">(.*?)</tr>',html,re.S).group(1)
    assert label in row and 'Lector nativo, observación retenida' in row
    assert 'Estado del agente no verificado' not in row
    with env.db.tx() as con:con.execute("update inbound_sources set status='UNKNOWN',error='private' where source_key=?",(native.key(cfg),))
    assert retained_control_activity(cfg,env.db)=={}


def test_history_completed_and_message_read_are_not_agent_status(env):
    import json
    from orchestrator.coordinator_view import retained_control_activity
    cfg=trading_config(env);b=cfg.bridges['trading'];s=Source('native','trading','codex','continuous','codex',enabled=True,thread_id=b.thread_id,endpoint='ws://127.0.0.1:1234');cfg=replace(cfg,inbound_sources={'native':s})
    with env.db.tx() as c:c.execute('insert into inbound_sources(source_key,checkpoint,status,refreshed_at) values(?,?,?,?)',(s.key(cfg),json.dumps({'paging':{'history':{'scan':{'status':'completed'}}}}),'MORE',1000))
    assert retained_control_activity(cfg,env.db)=={}


def test_native_control_observation_cannot_use_another_agent(env):
    import json
    from orchestrator.coordinator_view import retained_control_activity
    cfg=trading_config(env);b=cfg.bridges['trading'];s=Source('wrong-native','trading','other','continuous','codex',enabled=True,thread_id=b.thread_id,endpoint='ws://127.0.0.1:1234');cfg=replace(cfg,inbound_sources={**cfg.inbound_sources,'wrong-native':s})
    with env.db.tx() as c:c.execute('insert into inbound_sources(source_key,checkpoint,status,refreshed_at) values(?,?,?,?)',(s.key(cfg),json.dumps({'activity':{'phase':'working'}}),'MORE',1000))
    assert retained_control_activity(cfg,env.db)=={}


def test_control_origin_not_source_id_matches_real_configuration(env):
    import json
    from orchestrator.coordinator_view import retained_control_activity
    cfg=trading_config(env);b=replace(cfg.bridges['trading'],source='github:org/private-trading')
    owner=replace(cfg.inbound_sources['trading-bridge'],expected_source=b.source)
    native=Source('trading-native','trading','codex','continuous','codex',enabled=True,thread_id=b.thread_id,endpoint='ws://127.0.0.1:1234')
    cfg=replace(cfg,bridges={'trading':b},inbound_sources={'trading-bridge':owner,'trading-native':native})
    with env.db.tx() as c:c.execute('insert into inbound_sources(source_key,checkpoint,status,refreshed_at) values(?,?,?,?)',(native.key(cfg),json.dumps({'activity':{'phase':'idle'}}),'MORE',1000))
    activity=retained_control_activity(cfg,env.db);assert activity['trading']['phase']=='idle'
    row=control_destinations(cfg,[],[],activity)[0]
    assert row['agent_id']=='codex' and row['native_activity']['phase']=='idle'
    ambiguous=replace(owner,id='other-owner',agent_id='other')
    cfg=replace(cfg,inbound_sources={**cfg.inbound_sources,'other-owner':ambiguous})
    assert retained_control_activity(cfg,env.db)=={}
