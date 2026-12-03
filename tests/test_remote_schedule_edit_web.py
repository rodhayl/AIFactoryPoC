"""Real remote scheduling stores, inert transport, real HTTP editor and clone routes."""
from copy import deepcopy
import json
from urllib.parse import urlparse, parse_qs

import pytest
from orchestrator import scheduling
from orchestrator.remote_web import schedule_draft
from orchestrator.timing import Spec, parse_local
from test_orchestrator import env  # noqa: F401
from test_remote_web import Forms, fields
from test_remote_web_service import setup, dispatch_next
from test_workspace import HDR

AT = parse_local('2030-11-20T09:00', 'UTC')


def ready(env):
    c, manager, transport, dispatcher = setup(env)
    manager.clock = lambda: AT
    page = c.get('/machines/linux', headers=HDR)
    page = c.post('/machines/linux/verify', data=fields(page, '/verify'), headers=HDR)
    activate = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action') == 'activate')
    c.post('/machines/linux/action', data=activate, headers=HDR)
    return c, manager, transport, dispatcher


def create(env, *, kind='interval', activate=True):
    c, manager, transport, dispatcher = ready(env)
    page = c.get('/machines/linux/jobs', headers=HDR)
    form = {**fields(page, '/jobs'), 'title': 'Original remote schedule', 'instructions': 'Retain these instructions',
            'criteria': 'Evidence one\nEvidence two', 'target': 'demo|a1|thread-existing', 'dependencies': [],
            'delivery': 'schedule', 'kind': kind, 'tz': 'UTC', 'start': '2030-11-20T09:00', 'run_at': '2030-11-20T10:00',
            'end': '', 'interval_n': '2', 'interval_unit': 'h', 'times': '09:00, 17:30', 'weekdays': ['0','4'],
            'grace_min': '15', 'confirm_send': 'yes'}
    if activate: form['activate'] = 'yes'
    response = c.post('/machines/linux/jobs', data=form, headers=HDR)
    assert response.status_code == 200
    return c, manager, transport, dispatcher, manager.list_schedules('linux')[0]


def editor_fields(page, source, *, clone=False, **changes):
    data = schedule_draft(source, clone=clone)
    data.update(Forms(page.text).forms[0]['fields'])
    data['activate'] = 'yes' if data['activate'] else ''
    data['confirm_send'] = 'yes'
    data.update(changes)
    return data


def edit_url(source): return '/machines/linux/schedules/'+source['id']+'/edit'
def clone_url(source): return '/machines/linux/schedules/'+source['id']+'/clone'


def test_edit_get_prefills_exact_payload_timezone_state_and_is_readonly(env):
    c, manager, transport, dispatcher, source = create(env, kind='daily')
    before = list(env.db.conn().iterdump()); calls = len(transport.calls); wakes = dispatcher.wakes
    page = c.get(edit_url(source), headers=HDR)
    assert page.status_code == 200 and 'Editar programación remota' in page.text
    for text in ('Original remote schedule', 'Retain these instructions', 'Evidence one', 'Evidence two', 'demo|a1|thread-existing'):
        assert text in page.text
    assert 'name="base_revision" value="'+source['base_revision']+'"' in page.text
    assert 'name="activate" value="yes" checked' in page.text
    assert 'value="daily" selected' in page.text and 'value="UTC"' in page.text
    assert 'name="weekdays" value="4" checked' in page.text
    assert list(env.db.conn().iterdump()) == before and len(transport.calls) == calls and dispatcher.wakes == wakes


def test_clone_get_stable_request_key_independent_inactive_copy_and_replay(env):
    c, manager, transport, dispatcher, source = create(env)
    before = list(env.db.conn().iterdump()); calls = len(transport.calls)
    response = c.get(clone_url(source), headers=HDR, follow_redirects=False)
    assert response.status_code == 303
    canonical = response.headers['location']; key = parse_qs(urlparse(canonical).query)['request_key'][0]
    page = c.get(canonical, headers=HDR)
    assert page.status_code == 200 and 'name="activate" value="yes" checked' not in page.text
    assert Forms(page.text).forms[0]['fields']['request_key'] == key
    assert Forms(c.get(canonical, headers=HDR).text).forms[0]['fields']['request_key'] == key
    assert list(env.db.conn().iterdump()) == before and len(transport.calls) == calls
    data = editor_fields(page, source, clone=True, title='Independent copy')
    saved = c.post(canonical, data=data, headers=HDR, follow_redirects=False)
    assert saved.status_code == 303
    duplicate = c.post(canonical, data=data, headers=HDR, follow_redirects=False)
    assert duplicate.status_code == 303 and duplicate.headers['location'] == saved.headers['location']
    rows = manager.list_schedules('linux'); assert len(rows) == 2
    copied = next(s for s in rows if s['id'] != source['id'])
    assert copied['state'] == 'paused' and copied['task_id'] != source['task_id']
    assert copied['payload']['title'] == 'Independent copy' and copied['payload']['instructions'] == source['payload']['instructions']
    assert manager.get_schedule('linux', source['id'])['base_revision'] == source['base_revision']
    assert len(transport.calls) == calls and env.db.rows('SELECT * FROM jobs') == []


def test_valid_edit_changes_type_and_activation_not_identity_or_dispatch(env):
    c, manager, transport, dispatcher, source = create(env)
    page = c.get(edit_url(source), headers=HDR)
    data = editor_fields(page, source, title='New title', kind='daily', tz='Europe/Madrid', times='11:00, 18:30', weekdays=['1','3'], activate='')
    saved = c.post(edit_url(source), data=data, headers=HDR, follow_redirects=False)
    assert saved.status_code == 303
    updated = manager.get_schedule('linux',source['id'])
    assert updated['task_id'] == source['task_id'] and updated['id'] == source['id'] and updated['state'] == 'paused'
    assert updated['payload']['title'] == 'New title' and Spec.from_json(updated['spec_json']).tz == 'Europe/Madrid'
    assert updated['base_revision'] != source['base_revision']
    assert len(transport.calls) == 1 and not env.db.rows('SELECT * FROM jobs')
    assert c.post(edit_url(source), data=data, headers=HDR, follow_redirects=False).status_code == 303
    assert manager.get_schedule('linux', source['id'])['base_revision'] == updated['base_revision']


@pytest.mark.parametrize('changes', [
    {'target':'other|a1|thread-existing'}, {'target':'demo|a1|wrong-thread'}, {'delivery':'now'},
    {'kind':'once','run_at':'2030-03-31T02:30','tz':'Europe/Madrid'}, {'tz':'Bad/Zone'},
    {'base_revision':'1'}, {'confirm_send':''}, {'request_key':'bad'}, {'interval_n':'0'},
])
def test_invalid_edit_preserves_original_revision_key_and_fields_without_mutation(env, changes):
    c, manager, transport, dispatcher, source = create(env)
    page = c.get(edit_url(source), headers=HDR)
    data = editor_fields(page,source,title='Unsaved draft',instructions='Keep this unsaved text',**changes)
    before = list(env.db.conn().iterdump())
    response = c.post(edit_url(source),data=data,headers=HDR)
    assert response.status_code == 400
    assert 'Unsaved draft' in response.text and 'Keep this unsaved text' in response.text
    hidden = Forms(response.text).forms[0]['fields']
    assert hidden['base_revision'] == data['base_revision'] and hidden['request_key'] == data['request_key']
    assert list(env.db.conn().iterdump()) == before and len(transport.calls) == 1


def test_stale_task_or_schedule_cas_keeps_user_draft_not_current_revision(env):
    c, manager, transport, dispatcher, source = create(env)
    first = c.get(edit_url(source),headers=HDR); second = c.get(edit_url(source),headers=HDR)
    save1 = editor_fields(first,source,title='First tab saved')
    assert c.post(edit_url(source),data=save1,headers=HDR,follow_redirects=False).status_code == 303
    save2 = editor_fields(second,source,title='Second tab draft')
    before = list(env.db.conn().iterdump())
    conflict = c.post(edit_url(source),data=save2,headers=HDR)
    assert conflict.status_code == 409 and 'Second tab draft' in conflict.text
    assert Forms(conflict.text).forms[0]['fields']['base_revision'] == source['base_revision']
    assert list(env.db.conn().iterdump()) == before
    assert manager.get_schedule('linux',source['id'])['payload']['title'] == 'First tab saved'


def test_historical_sent_occurrence_immutable_pending_content_superseded(env):
    c, manager, transport, dispatcher, source = create(env)
    scheduling.Scheduler(env.db).tick(AT)
    sent_id = dispatch_next(env,manager)
    sent = dict(env.db.job(sent_id)); sent_intent = deepcopy(env.db.intent(sent_id,'send_prompt'))
    scheduling.Scheduler(env.db).tick(AT+7200)
    pending = next(dict(j) for j in env.db.rows('SELECT * FROM jobs') if j['id'] != sent_id)
    page = c.get(edit_url(source),headers=HDR)
    data = editor_fields(page,manager.get_schedule('linux',source['id']),instructions='Revised future work only')
    assert c.post(edit_url(source),data=data,headers=HDR,follow_redirects=False).status_code == 303
    assert dict(env.db.job(sent_id)) == sent and env.db.intent(sent_id,'send_prompt') == sent_intent
    assert env.db.job(pending['id'])['status'] == 'cancelled'
    assert env.db.one('SELECT status FROM occurrences WHERE job_id=?',(pending['id'],))['status'] == 'superseded'
    assert len(env.db.rows('SELECT * FROM occurrences')) == 2 and len(transport.calls) == 2


def test_removed_target_and_missing_dependency_are_visible_not_silently_dropped(env):
    c, manager, transport, dispatcher, source = create(env)
    # Retain a configured pending dependency, as the backend supports waiting for its closure.
    row = env.db.task_revision(source['task_id']); target = json.loads(row['target_json'])
    target['remote_dependencies'] = ['remote-pending-synthetic']
    env.db.conn().execute('UPDATE task_revisions SET target_json=? WHERE task_id=? AND revision=?',
                          (json.dumps(target),source['task_id'],source['task_revision']))
    machine = manager.store.machine('linux'); machine['capabilities'] = {}
    with manager.store.connect() as conn: manager.store.put(machine,conn)
    page = c.get(edit_url(source),headers=HDR)
    assert page.status_code == 200 and 'Destino guardado no disponible' in page.text
    assert 'value="remote-pending-synthetic" checked' in page.text and 'ya no disponible o aceptada' in page.text
    assert 'se sustituye automáticamente' in page.text


def test_web_security_missing_ownership_and_cancel_are_readonly(env):
    c, manager, transport, dispatcher, source = create(env)
    page = c.get(edit_url(source),headers=HDR); data = editor_fields(page,source,title='Not saved')
    before = list(env.db.conn().iterdump())
    for headers, payload in [(HDR,{**data,'csrf':'bad'}),({**HDR,'origin':'https://else.invalid'},data)]:
        assert c.post(edit_url(source),data=payload,headers=headers).status_code == 403
    assert c.get('/machines/linux/schedules/missing/edit',headers=HDR).status_code == 404
    assert c.get('/machines/other/schedules/'+source['id']+'/clone',headers=HDR).status_code == 404
    assert c.get('/machines/linux/jobs',headers=HDR).status_code == 200
    assert list(env.db.conn().iterdump()) == before and len(transport.calls) == 1


def test_legacy_edit_and_actions_route_safely_to_remote_editor_with_cas(env):
    c, manager, transport, dispatcher, source = create(env)
    page = c.get('/schedules/'+source['id']+'/edit',headers=HDR,follow_redirects=False)
    assert page.status_code == 303 and page.headers['location'] == edit_url(source)
    edit_page = c.get(edit_url(source),headers=HDR)
    before = list(env.db.conn().iterdump())
    csrf = Forms(edit_page.text).forms[0]['fields']['csrf']
    assert c.post('/schedules/'+source['id']+'/edit',data={'csrf':csrf},headers=HDR).status_code == 409
    assert c.post('/schedules/'+source['id']+'/action/pause',data={'csrf':csrf},headers=HDR).status_code == 409
    assert list(env.db.conn().iterdump()) == before
    page = c.get('/machines/linux/jobs',headers=HDR)
    pause = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action')=='pause')
    response = c.post('/schedules/'+source['id']+'/action/pause',data=pause,headers=HDR)
    assert response.status_code == 200 and manager.get_schedule('linux',source['id'])['state'] == 'paused'
    assert c.post('/schedules/'+source['id']+'/action/pause',data=pause,headers=HDR).status_code == 409


def test_skip_next_form_uses_existing_occurrences_and_revision_guard(env):
    c, manager, transport, dispatcher, source = create(env)
    page = c.get('/machines/linux/jobs',headers=HDR)
    skip = next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action')=='skip')
    response = c.post('/machines/linux/schedules/'+source['id']+'/action',data=skip,headers=HDR)
    assert response.status_code == 200
    occurrence = env.db.rows('SELECT * FROM occurrences')[0]
    assert occurrence['status'] == 'skipped' and occurrence['job_id'] is None
    assert c.post('/machines/linux/schedules/'+source['id']+'/action',data=skip,headers=HDR).status_code == 409
    assert len(transport.calls) == 1 and not env.db.rows('SELECT * FROM jobs')
