"""Finite receipt display and immutable read-only UI, no runtime/Trading effects."""
from copy import deepcopy
import socket
import subprocess

import pytest

from orchestrator import control, control_job_result, execution_view
from test_control_followup_ui import ui, DOM, observation  # noqa: F401
from test_workspace import HDR
from test_orchestrator import env  # noqa: F401


def finite(status='REPORTED_COMPLETE'):
    result = dict(status=status, available=True, stale=status=='UNKNOWN', reason='Finite result fixture.',
                  last_observed_at=1794650000., last_verified=None, history=[], native=None, origin=None,
                  receipt=None, result_sha256=None,
                  closure=dict(declared_complete=status=='REPORTED_COMPLETE', declaration='job-completed' if status=='REPORTED_COMPLETE' else None,
                               semantic_success='UNVERIFIED', acceptance='NOT_REVIEWED'))
    if status=='REPORTED_COMPLETE':
        result.update(native=dict(binding=dict(expected_owner='finite-owner',source_id='finite-source',expected_source='fixture:finite',thread_id='finite-thread'),identity=dict(job_id='jfixture', occurrence_id='ofixture'),
                                  event_id='f'*64, declaration='job-completed', completed_at='2026-11-14T11:00:00Z'),
                      origin=dict(commit='e'*40, ref='refs/heads/work/fixture'), result_sha256='d'*64,
                      receipt=dict(path='docs/fixture-report.md',sha256='c'*64,text='Fixture <script>unsafe()</script>',exportable=True,integrity=True))
    return result


def patch_result(monkeypatch, result):
    monkeypatch.setattr(control_job_result, 'read_job_result', lambda *_: deepcopy(result))


def test_finite_complete_with_global_pending_never_asks_global_finish(ui, monkeypatch):
    env,c,dispatcher,views,add=ui
    jid=add('ACCEPTED_PENDING')
    result=finite();result['native']['identity']['job_id']=jid
    patch_result(monkeypatch,result)
    before=list(env.db.conn().iterdump())
    def forbidden(*a,**kw): raise AssertionError('Job GET attempted external effect')
    monkeypatch.setattr(control,'read_state',forbidden)
    monkeypatch.setattr(env.herdr,'agent_list',forbidden)
    monkeypatch.setattr(subprocess,'Popen',forbidden)
    monkeypatch.setattr(socket,'create_connection',forbidden)
    for _ in range(2):
        r=c.get('/jobs/'+jid,headers=HDR)
        assert r.status_code==200
        dom=DOM(r.text)
        assert dom.matching('data-followup-state','ACCEPTED_PENDING')
        assert dom.matching('data-job-result-state','REPORTED_COMPLETE')
        assert dom.matching('data-control-job-closure','declared')
        assert 'Su resultado no exige cerrar el CONTROL global' in r.text
        assert 'CONTROL global aceptado; sigue pendiente' in r.text
        assert all(value in r.text for value in ('finite-owner','finite-source','fixture:finite','finite-thread'))
        assert '&lt;script&gt;unsafe()&lt;/script&gt;' in r.text
        assert '<script>unsafe()' not in r.text
        assert 'UNVERIFIED' in r.text and 'NOT_REVIEWED' in r.text
        assert not dom.matching('method','post')
    assert list(env.db.conn().iterdump())==before
    assert not dispatcher.wakes and not dispatcher.launches and not env.herdr.prompts
    assert not env.db.dependency_succeeded(env.db.job(jid))
    task=c.get('/tasks/'+env.db.job(jid)['task_id'],headers=HDR)
    assert task.status_code==200
    assert execution_view.control_job_guidance(result)['label'] in task.text


def test_project_has_distinct_finite_and_global_columns(ui,monkeypatch):
    _,c,_,_,add=ui;jid=add('ACCEPTED_PENDING')
    patch_result(monkeypatch,finite())
    r=c.get('/projects/fixture/control',headers=HDR)
    assert r.status_code==200
    row=DOM(r.text).matching('data-control-job',jid)[0][1]
    assert row['data-followup-state']=='ACCEPTED_PENDING'
    assert row['data-job-result-state']=='REPORTED_COMPLETE'
    assert 'Resultado del encargo' in r.text and 'CONTROL global' in r.text


@pytest.mark.parametrize('historical',[False,True])
def test_finite_private_text_and_binding_not_dumped(ui,monkeypatch,historical):
    env,c,_,_,add=ui;jid=add('FINISHED')
    current=finite('UNKNOWN' if historical else 'REPORTED_COMPLETE')
    old=finite();old['receipt'].update(exportable=False,text='PRIVATE_FINITE_CONTENT')
    old['native']['binding']={'source_key':'PRIVATE_SOURCE_KEY','project_path':'/private-project-location'}
    if historical:
        old['observed_at']=1794650000.;current['last_verified']=old
    else: current=old
    patch_result(monkeypatch,current)
    detail=env.db.intent(jid,'send_prompt')['detail'];detail['job_result_binding']={'secret':'PRIVATE_RAW_BINDING'}
    env.db.set_intent(jid,'send_prompt','done',detail)
    before=list(env.db.conn().iterdump())
    r=c.get('/jobs/'+jid,headers=HDR)
    assert r.status_code==200
    for secret in ('PRIVATE_FINITE_CONTENT','PRIVATE_SOURCE_KEY','/private-project-location','PRIVATE_RAW_BINDING','job_result_binding'):
        assert secret not in r.text
    if historical:
        assert DOM(r.text).matching('data-control-job-previous')
        assert not DOM(r.text).matching('data-control-job-closure')
        assert 'Resultado anterior conservado, no vigente' in r.text
    assert list(env.db.conn().iterdump())==before


def test_legacy_global_finish_not_reported_as_finite_result(ui,monkeypatch):
    _,c,_,_,add=ui;jid=add('FINISHED')
    patch_result(monkeypatch,finite('UNKNOWN'))
    r=c.get('/jobs/'+jid,headers=HDR)
    assert r.status_code==200
    assert 'CONTROL global íntegro completado, no este encargo por separado' in r.text
    assert DOM(r.text).matching('data-job-result-state','UNKNOWN')
    assert not DOM(r.text).matching('data-control-job-closure')


from test_control_delivery import channel  # noqa: E402,F401
from test_control_job_result import native  # noqa: E402,F401


def test_real_published_finite_result_to_http_is_read_only(native, monkeypatch):
    """Real local publisher/producer/observer/SQLite/HTTP, no mocked result view."""
    from test_workspace import client
    from test_control_followup import retained
    from orchestrator.control_followup import ControlFollowup
    ch=native
    retained(ch,'ACCEPTED_PENDING')
    ControlFollowup(ch.env.db,ch.env.cfg).refresh(ch.jid)
    assert ch.reader.refresh(ch.jid)['status']=='REPORTED_COMPLETE'
    c,dispatcher=client(ch.env)
    before=list(ch.env.db.conn().iterdump())
    def forbidden(*args,**kwargs): raise AssertionError('HTTP attempted external lookup')
    monkeypatch.setattr(subprocess,'Popen',forbidden)
    monkeypatch.setattr(ch.env.herdr,'agent_list',forbidden)
    monkeypatch.setattr(socket,'create_connection',forbidden)
    for _ in range(2):
        r=c.get('/jobs/'+ch.jid,headers=HDR)
        assert r.status_code==200
        dom=DOM(r.text)
        assert dom.matching('data-job-result-state','REPORTED_COMPLETE')
        assert dom.matching('data-followup-state','ACCEPTED_PENDING')
        assert 'Existing genuine fixture report' in r.text
        assert 'fixture-owner' in r.text and 'fixture-thread' in r.text
        assert 'source_key' not in r.text and 'job_result_binding' not in r.text
        assert 'Su resultado no exige cerrar el CONTROL global' in r.text
        assert not dom.matching('method','post')
    assert list(ch.env.db.conn().iterdump())==before
    assert not dispatcher.wakes and not dispatcher.launches and not ch.env.herdr.prompts
    assert not ch.env.db.dependency_succeeded(ch.env.db.job(ch.jid))
