"""Full dependency catalogue and edit preservation beyond the old 200-task window."""
import json

from test_workspace import env, client, job, HDR, AT
from test_scheduling import mk, Spec, TZ, _fields, _d, _set


def many(env, count=205):
    first = job(env, 'old-dependency', title='Antigua verificación útil')
    for n in range(count):
        job(env, f'new-{n}')
    return first


def editing(env, dependency):
    sid = mk(env, Spec('interval', TZ, AT + 3600, interval_s=3600), AT,
             key='edit-catalog'*3, activate=False, depends_on=[dependency])
    c, dispatcher = client(env)
    page = c.get(f'/schedules/{sid}/edit', headers=HDR)
    assert page.status_code == 200
    return c, dispatcher, sid, page


def selected(page):
    return [value for key, value in _fields(page)[1] if key == 'depends_on']


def test_full_catalogue_retains_old_dependency_and_latest_status(env):
    old = many(env)
    env.db.update_job(old['id'], status='blocked')
    choices = {row['id']: dict(row) for row in env.db.task_choices()}
    assert len(choices) == 206
    assert choices[old['task_id']]['last_status'] == 'blocked'


def test_edit_keeps_selected_older_dependency_and_get_is_read_only(env):
    old = many(env)
    c, dispatcher, sid, page = editing(env, old['task_id'])
    assert selected(page.text) == [old['task_id']]
    own = env.db.one('SELECT task_id FROM schedules WHERE id=?', (sid,))['task_id']
    assert f'<option value="{own}"' not in page.text
    before = list(env.db.conn().iterdump())
    assert c.get(f'/schedules/{sid}/edit', headers=HDR).status_code == 200
    assert list(env.db.conn().iterdump()) == before
    assert not dispatcher.launches and not env.herdr.prompts


def test_preview_return_edit_save_keeps_old_dependency_after_catalogue_grows(env):
    old = many(env)
    c, dispatcher, sid, page = editing(env, old['task_id'])
    assert selected(page.text) == [old['task_id']]
    fields = _set(_fields(page.text)[1], 'title', 'Cambio inocuo')
    preview = c.post('/schedules/preview', headers=HDR, data=_d(fields))
    assert preview.status_code == 200
    action, confirmation = _fields(preview.text)
    returned = c.post('/schedules/form', headers=HDR, data=_d(confirmation))
    assert returned.status_code == 200
    assert selected(returned.text) == [old['task_id']]
    for n in range(10):
        job(env, f'later-{n}')
    saved = c.post(action, headers=HDR, data=_d(confirmation), follow_redirects=False)
    assert saved.status_code == 303
    task = env.db.one('SELECT task_id FROM schedules WHERE id=?', (sid,))['task_id']
    assert json.loads(env.db.task_revision(task)['depends_on_json']) == [old['task_id']]
    assert json.loads(env.db.task_revision(task, 1)['depends_on_json']) == [old['task_id']]
    assert not dispatcher.launches and not env.herdr.prompts


def test_unknown_dependency_is_rejected_but_not_silently_removed_on_error(env):
    missing = 't0123456789'
    c, _, sid, page = editing(env, missing)
    assert selected(page.text) == [missing]
    response = c.post('/schedules/preview', headers=HDR, data=_d(_fields(page.text)[1]))
    assert response.status_code == 400
    assert 'Dependencia desconocida' in response.text
    assert selected(response.text) == [missing]
    assert env.db.one('SELECT revision FROM schedules WHERE id=?', (sid,))['revision'] == 1


def test_catalogue_queries_do_not_depend_on_sql_parameter_limit(env):
    old = many(env, 1005)
    c, _, sid, page = editing(env, old['task_id'])
    assert selected(page.text) == [old['task_id']]
    assert page.text.count('<option value="t') == 1006
    assert 'data-dependency-search' in page.text
    assert 'data-dependency-count' in page.text


def test_new_form_can_select_old_dependency_without_mutation(env):
    old = many(env)
    c, dispatcher = client(env)
    page = c.get('/schedules/new', headers=HDR)
    assert f'<option value="{old["task_id"]}"' in page.text
    fields = _fields(page.text)[1]
    for name, value in [('title', 'Nueva tarea'), ('objective', 'Objetivo'),
                        ('instructions', 'Instrucciones'), ('criteria', 'Evidencia'),
                        ('run_at', '2026-11-20T11:00'), ('depends_on', old['task_id'])]:
        fields = _set(fields, name, value)
    before = list(env.db.conn().iterdump())
    preview = c.post('/schedules/preview', headers=HDR, data=_d(fields))
    assert preview.status_code == 200
    assert list(env.db.conn().iterdump()) == before
    assert not dispatcher.launches and not env.herdr.prompts


def test_cycle_with_old_dependency_still_rejected_without_new_revision(env):
    old = many(env)
    c, _, sid, page = editing(env, old['task_id'])
    own = env.db.one('SELECT task_id FROM schedules WHERE id=?', (sid,))['task_id']
    env.db.conn().execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=?',
                          (json.dumps([own]), old['task_id']))
    before = list(env.db.conn().iterdump())
    response = c.post('/schedules/preview', headers=HDR, data=_d(_fields(page.text)[1]))
    assert response.status_code == 400 and 'forman un ciclo' in response.text
    assert selected(response.text) == [old['task_id']]
    assert list(env.db.conn().iterdump()) == before


def test_dependency_titles_and_unavailable_values_are_escaped(env):
    old = job(env, 'unsafe-title', title='<script>not executable</script>')
    c, _, sid, page = editing(env, old['task_id'])
    assert '&lt;script&gt;not executable&lt;/script&gt;' in page.text
    assert '<script>not executable</script>' not in page.text
    fields = _set(_fields(page.text)[1], 'depends_on', '"><script>bad()</script>')
    response = c.post('/schedules/preview', headers=HDR, data=_d(fields))
    assert response.status_code == 400 and '<script>bad()</script>' not in response.text
    assert selected(response.text) == ['"><script>bad()</script>']


def test_older_dependencies_do_not_bypass_revision_conflicts(env):
    old = many(env)
    c, _, sid, page = editing(env, old['task_id'])
    preview = c.post('/schedules/preview', headers=HDR,
                     data=_d(_set(_fields(page.text)[1], 'title', 'Nueva revisión real')))
    assert preview.status_code == 200
    action, fields = _fields(preview.text)
    first = c.post(action, headers=HDR, data=_d(fields), follow_redirects=False)
    assert first.status_code == 303
    before = list(env.db.conn().iterdump())
    second = c.post(action, headers=HDR, data=_d(_set(fields, 'request_key', 'other-tab-key'*3)))
    assert second.status_code == 409
    assert selected(second.text) == [old['task_id']]
    assert list(env.db.conn().iterdump()) == before


def test_latest_status_uses_timestamp_then_rowid_with_one_history_pass(env):
    oldest = job(env, 'first-run', status='running')
    later = job(env, 'second-run', task_id=oldest['task_id'], status='failed')
    env.db.conn().execute('UPDATE jobs SET created_at=10 WHERE task_id=?', (oldest['task_id'],))
    assert env.db.task_choices()[0]['last_status'] == 'failed'
    env.db.conn().execute('UPDATE jobs SET created_at=11 WHERE id=?', (oldest['id'],))
    assert env.db.task_choices()[0]['last_status'] == 'running'
    queries = []
    env.db.conn().set_trace_callback(queries.append)
    try:
        assert env.db.known_task_ids() == {oldest['task_id']}
    finally:
        env.db.conn().set_trace_callback(None)
    assert len(queries) == 1 and 'jobs' not in queries[0].lower()


def test_task_without_execution_has_no_status_and_is_still_selectable(env):
    sid = mk(env, Spec('interval', TZ, AT+3600, interval_s=3600), AT,
             key='no-runs'*4, activate=False)
    own = env.db.one('SELECT task_id FROM schedules WHERE id=?', (sid,))['task_id']
    assert {row['id']: row['last_status'] for row in env.db.task_choices()} == {own: None}
    assert env.db.known_task_ids() == {own}
