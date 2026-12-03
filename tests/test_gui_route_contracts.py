"""Server-rendered GUI navigation and field contracts. No external dispatch."""
from html.parser import HTMLParser
import re

import pytest

from test_orchestrator import env  # noqa: F401
from test_workspace import HDR, client, job, schedule


class Page(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.ids = []; self.headings = []; self.forms = []; self.navs = []
        self.feed(text)

    def handle_starttag(self, tag, pairs):
        attrs = dict(pairs)
        if attrs.get('id'):
            self.ids.append(attrs['id'])
        if tag == 'form':
            self.forms.append(attrs)
        if tag == 'nav':
            self.navs.append(attrs)
        if tag == 'h1':
            self.headings.append(attrs)


@pytest.mark.parametrize('path', ['/', '/tasks', '/tasks?view=list', '/agenda', '/projects',
    '/agents', '/jobs/new', '/schedules', '/schedules/new', '/inbox', '/reviews', '/evidence',
    '/machines', '/bridges', '/operation', '/operation/services', '/operation/deployments',
    '/settings', '/settings/models', '/settings/review-limits', '/settings/access', '/evolution',
    'job', 'task', 'schedule', 'schedule-edit', 'schedule-clone', 'review'])
def test_changed_shell_preserves_all_areas_forms_and_retained_state(env, path):
    j = job(env, 'retained', status='blocked', blocked_reason='<unsafe>retained reason</unsafe>')
    s = schedule(env, active=False)
    paths = {'job': f"/jobs/{j['id']}", 'task': f"/tasks/{j['task_id']}",
             'schedule': f"/schedules/{s['id']}", 'schedule-edit': f"/schedules/{s['id']}/edit",
             'schedule-clone': f"/schedules/{s['id']}/clone", 'review': f"/jobs/{j['id']}/reviews"}
    c, dispatch = client(env)
    before = list(env.db.conn().iterdump())
    response = c.get(paths.get(path, path), headers=HDR)
    assert response.status_code == 200, (path, response.status_code)
    page = Page(response.text)
    assert len(page.ids) == len(set(page.ids)), path
    assert len(page.headings) == 1, path
    assert any(n.get('aria-label') == 'Navegación principal' for n in page.navs)
    primary = re.search(r'<nav aria-label="Navegación principal">(.*?)</nav>', response.text, re.S).group(1)
    assert len(re.findall(r'<a\b', primary)) == 6
    assert len(re.findall(r'aria-current=', primary)) == 1
    for form in re.findall(r'<form\b[^>]*method="post".*?</form>', response.text, re.S | re.I):
        assert 'name="csrf"' in form, (path, form[:160])
    assert '<unsafe>retained reason</unsafe>' not in response.text
    assert list(env.db.conn().iterdump()) == before
    assert not dispatch.wakes and not dispatch.launches and not env.herdr.prompts
