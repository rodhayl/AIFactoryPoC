"""Immediate job preview reuses final validation without creating work."""
import json

import pytest

from test_orchestrator import env  # noqa: F401
from test_remote_web import fields
from test_usability_forms import job_fields
from test_workspace import HDR, client


def draft(c):
    f = fields(c.get('/jobs/new', headers=HDR), '/jobs/preview')
    return {**f, 'project': 'other', 'agent': 'a1', 'title': '  Exact title <one>  ',
        'instructions': '  First <safe>\nSecond & final  ', 'criteria': ' criterion 1 \ncriterion 2 ',
        'acceptance_required': '1'}


def test_preview_back_confirm_preserve_payload_destination_and_key_then_deduplicate(env):
    c, dispatcher = client(env); data = draft(c)
    before = list(env.db.conn().iterdump())
    preview = c.post('/jobs/preview', data=data, headers=HDR)
    assert preview.status_code == 200
    saved = fields(preview, '/jobs')
    for name in ('request_key', 'project', 'agent', 'title', 'instructions', 'criteria', 'acceptance_required'):
        assert saved[name] == data[name]
    assert '&lt;safe&gt;' in preview.text and '<safe>' not in preview.text
    assert env.cfg.agents['a1'].herdr_name('other') in preview.text
    returned = c.post('/jobs/form', data=saved, headers=HDR)
    assert returned.status_code == 200
    back = job_fields(returned.text)
    for name in ('request_key', 'project', 'agent', 'title', 'instructions', 'criteria', 'acceptance_required'):
        assert back[name] == data[name]
    assert list(env.db.conn().iterdump()) == before and dispatcher.wakes == 0
    created = c.post('/jobs', data=saved, headers=HDR, follow_redirects=False)
    repeated = c.post('/jobs', data=saved, headers=HDR, follow_redirects=False)
    assert created.status_code == repeated.status_code == 303
    assert repeated.headers['location'] == created.headers['location'] + '?dup=1'
    assert len(env.db.jobs()) == dispatcher.wakes == 1 and not dispatcher.launches and not env.herdr.prompts
    j = env.db.jobs()[0]
    assert j['project_id'] == 'other' and j['agent_id'] == 'a1'
    assert j['title'] == data['title'].strip() and j['instructions'] == data['instructions'].strip()
    assert json.loads(j['criteria_json']) == ['criterion 1', 'criterion 2']
    assert env.db.task_revision(j['task_id'])['acceptance_required'] == 1


@pytest.mark.parametrize('changes', [{'project': 'absent'}, {'agent': 'a2'}, {'title': ''},
    {'criteria': '\n'.join(str(n) for n in range(11))}, {'acceptance_required': 'unknown'}, {'request_key': 'bad'}])
def test_preview_has_the_same_input_guard_without_effects(env, changes):
    c, dispatcher = client(env); data = {**draft(c), **changes}
    response = c.post('/jobs/preview', data=data, headers=HDR)
    assert response.status_code == 400
    assert not env.db.jobs() and not dispatcher.wakes and not env.herdr.prompts
    recovered = job_fields(response.text)
    for name in ('project', 'agent', 'title', 'instructions', 'criteria'):
        assert recovered[name] == data[name]


def test_final_submit_rechecks_authority_after_preview(env):
    c, dispatcher = client(env); data = draft(c)
    preview = c.post('/jobs/preview', data=data, headers=HDR)
    saved = fields(preview, '/jobs')
    del env.cfg.projects['other']
    response = c.post('/jobs', data=saved, headers=HDR)
    assert response.status_code == 400 and 'Proyecto no configurado' in response.text
    assert not env.db.jobs() and not dispatcher.wakes


@pytest.mark.parametrize('path', ['/jobs/preview', '/jobs/form'])
def test_preview_and_back_enforce_origin_and_csrf(env, path):
    c, dispatcher = client(env); data = draft(c)
    assert c.post(path, data={**data, 'csrf': 'bad'}, headers=HDR).status_code == 403
    assert c.post(path, data=data, headers={**HDR, 'origin': 'https://unrelated.example'}).status_code == 403
    assert not env.db.jobs() and not dispatcher.wakes
