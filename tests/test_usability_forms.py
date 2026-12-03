"""Small usability regressions: real HTTP rendering, isolated state, inert dispatch."""
import re

import pytest

from test_orchestrator import env  # noqa: F401
from test_workspace import HDR, client, schedule
from test_windows_report_regressions import draft
from test_scheduling import _fields, _d


def job_fields(page):
    # Reuse the form extractor on this form's action, without changing field data.
    return dict(_fields(page.replace('action="/jobs/preview"', 'action="/schedules"').replace('action="/jobs"', 'action="/schedules"'))[1])


def job_draft(c):
    fields = job_fields(c.get('/jobs/new', headers=HDR).text)
    return {**fields, 'project': 'other', 'agent': 'a2', 'title': '  Proof <safe>  ',
            'instructions': 'First <step>\n  Second & final',
            'criteria': ' One check \nAnother check '}


def test_job_validation_keeps_fields_key_and_safe_content_then_deduplicates(env):
    c, dispatch = client(env)
    data = job_draft(c)  # a2 is not configured for other
    r = c.post('/jobs', data=data, headers=HDR)
    assert r.status_code == 400 and 'Corrige estos campos' in r.text
    assert 'Agente no autorizado' in r.text and 'Revisar antes de enviar' in r.text
    saved = job_fields(r.text)
    for name in ('project', 'agent', 'title', 'instructions', 'criteria', 'request_key'):
        assert saved[name] == data[name]
    assert 'Proof &lt;safe&gt;' in r.text and '<step>' not in r.text
    assert not env.db.jobs() and dispatch.wakes == 0 and not dispatch.launches
    corrected = {**saved, 'agent': 'a1'}
    ok = c.post('/jobs', data=corrected, headers=HDR, follow_redirects=False)
    duplicate = c.post('/jobs', data=corrected, headers=HDR, follow_redirects=False)
    assert ok.status_code == duplicate.status_code == 303
    assert duplicate.headers['location'] == ok.headers['location'] + '?dup=1'
    assert len(env.db.jobs()) == 1 and dispatch.wakes == 1 and not dispatch.launches
    assert not env.herdr.prompts


@pytest.mark.parametrize('changes,expected', [
    ({'criteria': '\n'.join(f'Criterion {n}' for n in range(11))}, 'entre 1 y 10'),
    ({'title': ''}, 'El título'),
    ({'project': 'gone<project>', 'agent': 'gone<agent>'}, 'Proyecto no configurado'),
])
def test_invalid_job_preserves_each_field_without_selecting_another_destination(env, changes, expected):
    c, dispatch = client(env)
    data = {**job_draft(c), **changes}
    r = c.post('/jobs', data=data, headers=HDR)
    assert r.status_code == 400 and expected in r.text
    saved = job_fields(r.text)
    for name in ('project', 'agent', 'title', 'instructions', 'criteria', 'request_key'):
        assert saved[name] == data[name]
    assert not env.db.jobs() and dispatch.wakes == 0


def test_invalid_key_is_renewed_only_after_validation_rejection(env):
    c, dispatch = client(env)
    data = {**job_draft(c), 'agent': 'a1', 'request_key': 'bad'}
    r = c.post('/jobs', data=data, headers=HDR)
    assert r.status_code == 400 and 'Clave de solicitud no válida' in r.text
    fields = job_fields(r.text)
    assert fields['request_key'] != 'bad'
    assert re.fullmatch(r'[A-Za-z0-9_-]{16,64}', fields['request_key'])
    assert fields['instructions'] == data['instructions']
    assert not env.db.jobs() and dispatch.wakes == 0


def test_job_bad_csrf_still_rejects_without_creating_work(env):
    c, dispatch = client(env)
    r = c.post('/jobs', data={**job_draft(c), 'agent': 'a1', 'csrf': 'bad'}, headers=HDR)
    assert r.status_code == 403
    assert not env.db.jobs() and dispatch.wakes == 0


def test_schedule_groups_are_progressive_without_javascript_and_fields_survive_preview(env):
    c, dispatch = client(env)
    new = c.get('/schedules/new', headers=HDR)
    for kinds in ('once', 'interval', 'daily', 'interval daily'):
        assert f'data-schedule-kinds="{kinds}"' in new.text
    assert not re.search(r'data-schedule-kinds="[^"]+"[^>]*\bhidden', new.text)
    data = {**draft(c), 'run_at': '2026-11-25T11:00', 'interval_n': '2',
            'interval_unit': 'h', 'weekdays': ['0', '2']}
    preview = c.post('/schedules/preview', data=data, headers=HDR)
    assert preview.status_code == 200
    assert 'Guardar sin activar' in preview.text
    returned = c.post('/schedules/form', data=_d(_fields(preview.text)[1]), headers=HDR)
    fields = _d(_fields(returned.text)[1])
    for key in ('kind', 'times', 'run_at', 'interval_n', 'interval_unit', 'request_key'):
        assert fields[key] == [data[key]]
    assert fields['weekdays'] == ['0', '2']
    assert not env.db.jobs() and not env.db.rows('SELECT * FROM schedules') and dispatch.wakes == 0


def test_schedule_detail_explains_pause_without_changing_state(env):
    s = schedule(env)
    c, dispatch = client(env)
    before = dict(env.db.one('SELECT * FROM schedules WHERE id=?', (s['id'],)))
    page = c.get(f"/schedules/{s['id']}", headers=HDR)
    assert page.status_code == 200
    assert 'no cancela las que ya están en cola' in page.text
    assert 'Versiones' in page.text
    assert dict(env.db.one('SELECT * FROM schedules WHERE id=?', (s['id'],))) == before
    assert dispatch.wakes == 0


def test_once_ignores_preserved_end_from_inactive_recurrence_fields(env):
    c, dispatch = client(env)
    data = {**draft(c), 'kind': 'once', 'run_at': '2026-11-25T11:00',
            'end': 'not-a-date', 'interval_n': '0', 'times': 'not-a-time'}
    preview = c.post('/schedules/preview', data=data, headers=HDR)
    assert preview.status_code == 200
    back = c.post('/schedules/form', data=_d(_fields(preview.text)[1]), headers=HDR)
    restored = dict(_fields(back.text)[1])
    assert restored['end'] == 'not-a-date' and restored['interval_n'] == '0'
    assert restored['times'] == 'not-a-time'
    # A recurrence still validates the end when it is relevant.
    invalid = c.post('/schedules/preview', data={**data, 'kind': 'daily', 'times': '09:30'}, headers=HDR)
    assert invalid.status_code == 400
    assert not env.db.jobs() and dispatch.wakes == 0
