from dataclasses import asdict,replace
import json
import re

import pytest
from starlette.testclient import TestClient

from orchestrator.bridge_manager import BridgeManager,BridgeError
from orchestrator.remote_git import RemoteGit
from orchestrator.web import create_app
from test_orchestrator import env
from test_workspace import HDR,InertDispatcher
from test_remote_git import remote_manager,channel,enable,add,request,tick,action,exported


def test_save_disabled_replay_and_reload_without_network(channel):
    x=channel
    raw=asdict(replace(x.b,project_id='second',path=str(x.work/'missing'),enabled=True))
    saved=x.m.configure_remote_git(raw,'0','config-request-0000001','owner')
    assert saved['status']=='DISABLED' and not next(r for r in x.m.view() if r['project_id']=='second')['enabled']
    assert x.m.configure_remote_git(raw,'0','config-request-0000001','owner')==saved
    assert not x.db.jobs()
    x.m.close();x.m=BridgeManager(x.db,x.cfg,remotes=x.remote)
    assert 'second' in x.m.remote_channels and x.m.remote_channels['second'].path==str(x.work/'missing')


def test_stale_or_active_edit_does_not_change_contract(channel):
    x=channel;enable(x);raw=asdict(replace(x.b,results_dir='changed'))
    with pytest.raises(BridgeError):x.m.configure_remote_git(raw,'0','config-request-0000001','owner')
    row=x.m.view()[0]
    with pytest.raises(BridgeError,match='Pausa'):x.m.configure_remote_git(raw,row['revision'],'config-request-0000002','owner')
    assert x.m.remote_channels['demo']==x.b


def test_edit_identity_with_open_job_rejected_and_history_unchanged(channel):
    x=channel;enable(x);add(x,request());tick(x);action(x,'disable')
    row=x.m.view()[0]
    with pytest.raises(BridgeError,match='trabajo Git abierto'):
        x.m.configure_remote_git(asdict(replace(x.b,results_dir='changed')),row['revision'],'config-request-0000001','owner')
    assert len(x.db.jobs())==1 and x.m.remote_channels['demo']==x.b


def test_edit_unstarted_channel_preserves_history_and_stays_disabled(channel):
    x=channel;row=x.m.view()[0]
    new=replace(x.b,results_dir='changed')
    x.m.configure_remote_git(asdict(new),row['revision'],'config-request-0000001','owner')
    assert x.m.remote_channels['demo']==new and not x.m.view()[0]['enabled']
    assert x.db.one("SELECT value FROM settings WHERE key LIKE 'remote_git_history:%'")
    assert x.b.state_directory!=new.state_directory


@pytest.fixture
def gui(env):
    dispatcher=InertDispatcher()
    app=create_app(env.cfg,env.db,dispatcher,env.herdr,b'q'*32)
    c=TestClient(app,client=('127.0.0.1',5000))
    return env,c


def form(c):
    html=c.get('/bridges/git/new',headers=HDR).text
    return {k:re.search('name="'+k+'" value="([^"]*)"',html).group(1) for k in ('csrf','revision','request_key')}


def test_gui_form_get_cancel_readonly_auth_and_required_fields(gui):
    e,c=gui;before=list(e.db.conn().iterdump())
    response=c.get('/bridges/git/new',headers=HDR)
    assert response.status_code==200 and 'Guardar deshabilitado' in response.text and 'Cancelar y descartar' in response.text
    assert 'No introduciré claves ni secretos' in response.text
    assert before==list(e.db.conn().iterdump())
    assert c.get('/bridges/git/new').status_code==403
    assert not e.herdr.prompts


def test_gui_save_roundtrip_edit_and_csrf(gui):
    e,c=gui
    raw=dict(project_id='sampleproject',path=str(e.cfg.data_dir/'mirror'),remote='origin',remote_url='https://github.com/owner/private.git',
             branch='coordination/requests',control_path='requests.json',results_branch='work/results',results_dir='results',
             machine_id='vm102',agent_id='codex',thread_id='existing-thread',baseline_commit='a'*40,scope='application_tests',poll_seconds='60',stop_path='')
    values={**form(c),**raw,'confirm_scope':'yes'}
    assert c.post('/bridges/git/new',headers=HDR,data={**values,'csrf':'wrong'}).status_code==403
    assert c.post('/bridges/git/new',headers=HDR,data={**values,'confirm_scope':''}).status_code==400
    response=c.post('/bridges/git/new',headers=HDR,data=values,follow_redirects=False)
    assert response.status_code==303
    assert c.post('/bridges/git/new',headers=HDR,data=values,follow_redirects=False).status_code==303
    page=c.get('/bridges',headers=HDR)
    assert page.status_code==200 and 'Habilitar admisión Git' in page.text
    assert 'Editar contrato Git' in page.text and 'Solicitar consulta y conciliación' in page.text
    edit=c.get('/bridges/git/sampleproject/edit',headers=HDR)
    assert edit.status_code==200 and 'existing-thread' in edit.text
    row=e.db.one('SELECT * FROM managed_bridges WHERE project_id=?',('sampleproject',))
    assert not row['enabled'] and row['status']=='DISABLED'
    assert not e.db.jobs() and not e.herdr.prompts


def test_probe_read_only_no_write_no_job_and_explicit_write_replay(channel):
    from test_remote_git import git
    x=channel;row=x.m.view()[0];before=git(x.work,'ls-remote','origin','refs/heads/results')
    read=x.m.probe_remote_git('demo',row['revision'],'read-probe-000000001')
    assert read['read']=='PASS' and read['write']=='NOT_RUN'
    assert before==git(x.work,'ls-remote','origin','refs/heads/results') and not x.db.jobs()
    written=x.m.probe_remote_git('demo',row['revision'],'write-probe-00000001',True)
    assert written['write']=='PASS' and not x.db.jobs()
    after=git(x.work,'ls-remote','origin','refs/heads/results')
    again=x.m.probe_remote_git('demo',row['revision'],'write-probe-00000001',True)
    assert written==again and after==git(x.work,'ls-remote','origin','refs/heads/results')
    assert x.m.view()[0]['git_diagnostic']['published_commit']==written['published_commit']


def test_probe_lost_push_response_reconciles_same_commit_without_job(channel):
    from orchestrator.control_delivery import GitPublisher,DeliveryError
    from test_remote_git import git
    x=channel
    class Lost(GitPublisher):
        once=False
        def publish(self,commit):
            super().publish(commit)
            if not type(self).once:
                type(self).once=True;raise DeliveryError('lost response')
    x.m.git_publisher_factory=Lost;row=x.m.view()[0]
    first=x.m.probe_remote_git('demo',row['revision'],'write-probe-00000001',True)
    assert first['write']=='UNCONFIRMED' and first['pending']
    after=git(x.work,'ls-remote','origin','refs/heads/results')
    done=x.m.probe_remote_git('demo',row['revision'],'write-probe-00000001',True)
    assert done['write']=='PASS' and not done['pending']
    assert after==git(x.work,'ls-remote','origin','refs/heads/results') and not x.db.jobs()


def test_probe_stale_form_or_changed_contract_does_not_write(channel):
    x=channel
    with pytest.raises(BridgeError):x.m.probe_remote_git('demo','999','write-probe-00000001',True)
    row=x.m.view()[0]
    x.m.probe_remote_git('demo',row['revision'],'read-probe-000000001')
    with pytest.raises(BridgeError):x.m.probe_remote_git('demo',row['revision'],'read-probe-000000001',True)


def test_gui_added_channel_gets_worker_while_existing_channel_is_busy(channel,monkeypatch):
    import threading
    from orchestrator import remote_git
    x=channel;started=threading.Event();release=threading.Event();second=threading.Event()
    def blocked(manager,cfg):
        if cfg.project_id=='demo':started.set();release.wait(3)
        else:second.set()
    monkeypatch.setattr(remote_git,'poll',blocked)
    action(x,'enable');x.m.dispatch_due();assert started.wait(2)
    try:
        raw=asdict(replace(x.b,project_id='second',results_dir='second-results'))
        x.m.configure_remote_git(raw,'0','second-channel-00001','owner')
        x.m.dispatch_due()
        assert second.wait(2),'New channel must not wait for an unrelated busy old worker'
        assert len(x.m._retired_executors)==1
    finally:release.set()


def test_gui_explicit_scopes_roundtrip_and_policy_revision(gui):
    e,c=gui
    raw=dict(project_id='sampleproject',path=str(e.cfg.data_dir/'mirror'),remote='origin',remote_url='https://github.com/owner/private.git',
             branch='coordination/requests',control_path='requests.json',results_branch='work/results',results_dir='results',
             machine_id='vm102',agent_id='codex',thread_id='existing-thread',baseline_commit='a'*40,scope='application_tests',poll_seconds='60',stop_path='',
             allowed_work_scopes='correction, deployment',authorization_revision='1')
    response=c.post('/bridges/git/new',headers=HDR,data={**form(c),**raw,'confirm_scope':'yes'},follow_redirects=False)
    assert response.status_code==303
    value=json.loads(e.db.one("SELECT value FROM settings WHERE key='remote_git_config:sampleproject'")[0])
    assert value['allowed_work_scopes']==['correction','deployment'] and value['authorization_revision']==1
    edit=c.get('/bridges/git/sampleproject/edit',headers=HDR)
    listing=c.get('/bridges',headers=HDR).text
    assert '<strong>correction, deployment</strong> (revisión 1)' in listing
    assert 'value="correction, deployment"' in edit.text and 'name="authorization_revision" type="number" min="0" value="1"' in edit.text
    assert not e.db.jobs() and not e.herdr.prompts
