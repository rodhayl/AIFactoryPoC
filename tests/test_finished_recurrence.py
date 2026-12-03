"""Finite recurrence projection through the unchanged real scheduler on synthetic DB."""
import pytest
from orchestrator import scheduling
from orchestrator.timing import Spec
from test_orchestrator import env
from test_workspace import AT, accepted, card, client, HDR


def finite(env):
    spec=Spec('interval','UTC',AT+60,end_utc=AT+120,interval_s=60).validate()
    sid,_=scheduling.create(env.db,create_key='finite-synthetic-key-123',project_id='demo',rev={
        'title':'Finite recurring','objective':'Synthetic','agent_id':'a1','instructions':'synthetic',
        'criteria':['criterion'],'depends_on':[],'priority':0},spec=spec,activate=True,by='qa',at=AT)
    return dict(env.db.one('SELECT * FROM schedules WHERE id=?',(sid,)))


def test_two_successes_and_finished_schedule_leave_pending_without_claiming_acceptance(env):
    s=finite(env);clock=scheduling.Scheduler(env.db)
    assert clock.tick(AT+60)['queued']==1
    first=env.db.one('SELECT * FROM jobs WHERE task_id=?',(s['task_id'],))
    env.db.update_job(first['id'],status='succeeded',result_json=accepted())
    assert clock.tick(AT+120)['queued']==1
    second=env.db.one('SELECT * FROM jobs WHERE task_id=? ORDER BY rowid DESC',(s['task_id'],))
    assert card(env,s['task_id'])['column']=='ready'  # final occurrence still queued
    env.db.update_job(second['id'],status='succeeded',result_json=accepted())
    assert env.db.one('SELECT state FROM schedules WHERE id=?',(s['id'],))['state']=='finished'
    before=list(env.db.conn().iterdump())
    assert card(env,s['task_id'])['column']=='finished'
    web,dispatch=client(env);page=web.get('/tasks?view=board',headers=HDR)
    assert 'Horario finalizado' in page.text and 'no significa entrega aceptada' in page.text
    assert list(env.db.conn().iterdump())==before and not dispatch.wakes and not env.herdr.prompts


@pytest.mark.parametrize('outcome',['missed','skipped','cancelled'])
def test_exhausted_schedule_is_not_success_when_occurrences_did_not_run(env,outcome):
    s=finite(env)
    if outcome=='missed':
        result=scheduling.Scheduler(env.db).tick(AT+5000);assert result['missed']
    elif outcome=='skipped':
        assert scheduling.skip_next(env.db,s['id'],'qa')=='ok'
        assert scheduling.skip_next(env.db,s['id'],'qa')=='ok'
    else:
        for at in (AT+60,AT+120):
            scheduling.Scheduler(env.db).tick(at)
            latest=env.db.one('SELECT * FROM jobs ORDER BY rowid DESC')
            assert env.db.cancel(latest['id'],'qa')=='cancelled'
    result=card(env,s['task_id'])
    assert result['column']=='finished' and result['column']!='done'
    assert not env.herdr.prompts
