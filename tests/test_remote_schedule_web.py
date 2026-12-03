"""Remote schedule forms use the existing timing rules and manager queue contract."""
from copy import deepcopy
from starlette.datastructures import FormData
import pytest
from orchestrator.remote_web import schedule_spec
from orchestrator.timing import Spec, SpecError, parse_local
from test_orchestrator import env  # noqa: F401
from test_remote_web import ui, ready, send, fields, Forms  # noqa: F401
from test_workspace import HDR


def test_queue_form_calls_enqueue_not_schedule(ui):
    ready(ui); response, _ = send(ui)
    assert response.status_code == 303 and len(ui[1].enqueues) == 1 and not ui[1].schedules


@pytest.mark.parametrize(('kind', 'extra'), [
    ('once', {'run_at': '2030-11-20T10:00'}),
    ('interval', {'interval_n': '2', 'interval_unit': 'h', 'start': '2030-11-20T10:00'}),
    ('daily', {'times': '09:00, 17:30', 'weekdays': ['0', '4'], 'start': '2030-11-20T10:00'}),
])
def test_schedule_explicit_draft_activation_and_double_submit(ui, kind, extra):
    ready(ui); c, manager, _ = ui
    response, data = send(ui, delivery='schedule', kind=kind, tz='Europe/Madrid', grace_min='15', **extra)
    assert response.status_code == 303 and not manager.enqueues
    c.post('/machines/linux/jobs', data=data, headers=HDR)
    assert len(manager.schedules) == 1 and manager.schedules['s1']['state'] == 'paused'
    spec = Spec.from_json(manager.schedules['s1']['spec_json'])
    assert spec.kind == kind and spec.tz == 'Europe/Madrid'
    page = c.get('/machines/linux/jobs', headers=HDR)
    assert 'Programaciones de esta máquina' in page.text and 'Reanudar programación' in page.text
    assert 'agenda general' in page.text and 'Previsión, no envío acreditado' in page.text


def test_active_schedule_and_pause_resume_revisions(ui):
    ready(ui); c, manager, _ = ui
    response, _ = send(ui, delivery='schedule', kind='once', tz='UTC', grace_min='15', run_at='2030-11-20T10:00', activate='yes')
    assert response.status_code == 303 and manager.schedules['s1']['state'] == 'active'
    page = c.get('/machines/linux/jobs', headers=HDR)
    data = fields(page, '/schedules/s1/action')
    assert data['action'] == 'pause'
    response = c.post('/machines/linux/schedules/s1/action', data=data, headers=HDR)
    assert response.status_code == 200 and manager.schedules['s1']['state'] == 'paused'
    stale = c.post('/machines/linux/schedules/s1/action', data=data, headers=HDR)
    assert stale.status_code == 409
    response = c.post('/machines/linux/schedules/s1/action', data=fields(response, '/schedules/s1/action'), headers=HDR)
    assert response.status_code == 200 and manager.schedules['s1']['state'] == 'active'
    assert not manager.enqueues


@pytest.mark.parametrize('bad', [
    {'kind': 'unknown'}, {'tz': 'Invalid/Zone'}, {'run_at': '2026-03-29T02:30'},
    {'kind': 'interval', 'interval_n': '0', 'interval_unit': 'h'},
    {'kind': 'daily', 'times': '25:30'}, {'kind': 'daily', 'times': '09:00', 'weekdays': ['9']},
    {'grace_min': '0'}, {'delivery': 'unrecognized'},
])
def test_schedule_invalid_preserves_same_request_and_draft_without_effect(ui, bad):
    ready(ui); c, manager, _ = ui
    data = {'delivery': 'schedule', 'kind': 'once', 'tz': 'Europe/Madrid', 'run_at': '2030-11-20T10:00', 'grace_min': '15', **bad}
    response, request = send(ui, **data)
    assert response.status_code == 400 and not manager.enqueues and not manager.schedules
    assert fields(response, '/jobs')['request_key'] == request['request_key']
    assert 'Hacer pruebas sintéticas' in response.text


def test_timing_parser_retains_canonical_dst_and_utc_interval_policy():
    now = parse_local('2026-10-24T08:00', 'Europe/Madrid')
    daily = schedule_spec(FormData({'kind': 'daily', 'tz': 'Europe/Madrid', 'times': '09:00', 'grace_min': '15'}), now)
    interval = schedule_spec(FormData({'kind': 'interval', 'tz': 'Europe/Madrid', 'interval_n': '24', 'interval_unit': 'h', 'grace_min': '15'}), now)
    assert daily.kind == 'daily' and daily.start_utc == now and interval.interval_s == 86400
    first = schedule_spec(FormData({'kind': 'once', 'tz': 'Europe/Madrid', 'run_at': '2026-10-25T02:30', 'grace_min': '15'}), now)
    assert first.start_utc == parse_local('2026-10-25T02:30', 'Europe/Madrid')
    with pytest.raises(SpecError):
        schedule_spec(FormData({'kind': 'once', 'tz': 'Europe/Madrid', 'run_at': '2026-03-29T02:30'}), now)


def test_unknown_machine_schedule_action_and_csrf_no_effect(ui):
    ready(ui); c, manager, _ = ui
    data = fields(c.get('/machines/linux/jobs', headers=HDR), '/jobs')
    assert c.post('/machines/linux/schedules/missing/action', data={**data, 'csrf': 'bad'}, headers=HDR).status_code == 403
    assert not manager.schedules


def test_standard_job_task_schedule_and_edit_links_redirect_remote_only_project(ui, env):
    from orchestrator import scheduling
    c, manager, dispatcher = ui
    # No remote project directory/agent exists in cfg. Persist in the existing queue/schema.
    target = {'mode': 'remote_machine', 'machine_id': 'linux', 'project_id': 'remoteproject',
              'agent_id': 'remoteagent', 'thread_id': 'existing-thread', 'remote_dependencies': []}
    jid, _ = env.db.create_job(dedup_key='remote-redirect-job-12345', project_id='remoteproject', agent_id='remoteagent',
                              title='Remote redirect', instructions='Synthetic', criteria=['Evidence'], created_by='fixture', target=target)
    task = env.db.job(jid)['task_id']
    now = parse_local('2030-11-19T10:00', 'UTC')
    sid, _ = scheduling.create(env.db, create_key='remote-redirect-schedule-12345', project_id='remoteproject',
                               rev={'title': 'Remote schedule', 'objective': 'Synthetic', 'agent_id': 'remoteagent', 'target': target,
                                    'priority': 0, 'depends_on': [], 'instructions': 'Synthetic', 'criteria': ['Evidence']},
                               spec=Spec('once', 'UTC', now+3600), activate=False, by='fixture', at=now)
    before = list(env.db.conn().iterdump())
    for path in (f'/jobs/{jid}', f'/schedules/{sid}', f'/schedules/{sid}/edit'):
        response = c.get(path, headers=HDR, follow_redirects=False)
        assert response.status_code == 303
        expected = (f'/machines/linux/schedules/{sid}/edit' if path.endswith('/edit') else
                    '/machines/linux/jobs/'+jid if path.startswith('/jobs/') else
                    '/machines/linux/jobs#schedule-'+sid)
        assert response.headers['location'] == expected
    for path in ('/tasks', '/schedules', '/agenda', '/tasks/'+task):
        assert c.get(path, headers=HDR).status_code == 200
    assert list(env.db.conn().iterdump()) == before and not dispatcher.wakes and not dispatcher.launches
