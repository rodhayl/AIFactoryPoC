"""Regressions from the Windows GUI report. Isolated DB and inert dispatcher only."""
from __future__ import annotations

import html
import re
from urllib.parse import parse_qs, urlparse

import pytest

from test_orchestrator import env  # noqa: F401
from test_scheduling import _fields, _d
from test_workspace import client, schedule, HDR


def draft(c):
    _, fields = _fields(c.get('/schedules/new', headers=HDR).text)
    data = dict(fields)
    data.update(title='Review <safe>', objective='Objective <safe>', instructions='First <step>\nSecond step',
                criteria='Criterion <one>\nCriterion two', kind='daily', tz='Europe/Madrid',
                times='09:30', project='demo', agent='a1', target_mode='managed',
                start='', end='', grace_min='15', priority='3')
    return data


def test_preview_displays_full_escaped_contract_and_explicit_limit(env):
    c, dispatch = client(env)
    r = c.post('/schedules/preview', data=draft(c), headers=HDR)
    assert r.status_code == 200
    visible = r.text.split('<form method="post"')[0]
    for value in ('Objetivo', 'Objective &lt;safe&gt;', 'Instrucciones', 'First &lt;step&gt;',
                  'Second step', 'Criterios de aceptación', 'Criterion &lt;one&gt;', 'Criterion two'):
        assert value in visible
    assert 'primeras 6 ejecuciones' in visible
    assert visible.count('09:30 CET') == 6
    assert not dispatch.launches and dispatch.wakes == 0
    assert not env.db.rows('SELECT * FROM schedules')


@pytest.mark.parametrize('end,expected', [('2026-11-25T10:00', 6), ('2026-11-20T10:00', 1)])
def test_bounded_preview_does_not_claim_truncation(env, end, expected):
    c, _ = client(env)
    r = c.post('/schedules/preview', data={**draft(c), 'end': end}, headers=HDR)
    assert r.status_code == 200
    visible = r.text.split('<form method="post"')[0]
    assert 'primeras 6 ejecuciones' not in visible
    assert visible.count('09:30 CET') == expected


def test_error_correct_preview_back_posts_authoritative_server_values(env):
    c, _ = client(env)
    data = draft(c)
    bad = c.post('/schedules/preview', data={**data, 'tz': 'Invalid/Zone'}, headers=HDR)
    assert bad.status_code == 400 and 'data-server-values="1"' in bad.text
    good = c.post('/schedules/preview', data=data, headers=HDR)
    _, fields = _fields(good.text)
    back = c.post('/schedules/form', data=_d(fields), headers=HDR)
    assert back.status_code == 200 and 'data-server-values="1"' in back.text
    restored = dict(_fields(back.text)[1])
    for key in ('title', 'objective', 'instructions', 'criteria', 'tz', 'request_key', 'times', 'priority'):
        assert restored[key] == data[key]
    # GET remains eligible for per-tab unsaved draft restoration.
    assert 'data-server-values="1"' not in c.get('/schedules/new', headers=HDR).text


def test_own_task_not_dependency_on_get_error_or_preview_return(env):
    s = schedule(env)
    other = schedule(env, key='other', title='Other dependency')
    c, _ = client(env)
    get = c.get(f"/schedules/{s['id']}/edit", headers=HDR)
    _, fields = _fields(get.text)
    data = _d(fields)
    bad = c.post('/schedules/preview', data={**data, 'tz': 'Invalid/Zone'}, headers=HDR)
    good = c.post('/schedules/preview', data=data, headers=HDR)
    assert good.status_code == 200
    back = c.post('/schedules/form', data=_d(_fields(good.text)[1]), headers=HDR)
    for r in (get, bad, back):
        options = re.search(r'<select name="depends_on"[^>]*>(.*?)</select>', r.text, re.S)[1]
        assert s['task_id'] not in options and other['task_id'] in options
    forged = c.post('/schedules/preview', data={**data, 'depends_on': s['task_id']}, headers=HDR)
    assert forged.status_code == 400 and 'forman un ciclo' in forged.text


def test_invalid_agenda_returns_to_safe_agenda_with_filters(env):
    c, _ = client(env)
    r = c.get('/tasks?view=agenda&tz=Invalid/Zone&date=bad&period=week&project=demo&q=a%26b', headers=HDR)
    assert r.status_code == 400
    href = html.unescape(re.search(r'href="([^"]+)">Volver a Agenda', r.text)[1])
    parsed = urlparse(href)
    assert parsed.path == '/tasks'
    assert parse_qs(parsed.query) == {'view': ['agenda'], 'project': ['demo'], 'q': ['a&b']}
    assert c.get(href, headers=HDR).status_code == 200


@pytest.mark.parametrize('view', ['list', 'board'])
def test_list_board_filter_preserves_agenda_parameters(env, view):
    c, _ = client(env)
    r = c.get(f'/tasks?view={view}&date=2026-11-20&period=week&tz=Europe%2FMadrid', headers=HDR)
    assert r.status_code == 200
    form = re.search(r'<form class="filters"(.*?)</form>', r.text, re.S)[1]
    for key, value in [('date', '2026-11-20'), ('period', 'week'), ('tz', 'Europe/Madrid')]:
        assert f'name="{key}" value="{value}"' in form


def test_dependency_labels_show_latest_execution_without_excluding_failed(env):
    from test_workspace import job
    failed = job(env, 'failed-dep', status='failed', title='Failed dependency')
    c, _ = client(env)
    r = c.get('/schedules/new', headers=HDR)
    option = re.search(r'<option value="' + failed['task_id'] + r'"[^>]*>(.*?)</option>', r.text)[1]
    assert 'Failed dependency' in option and 'Fall' in option
    # Showing failure does not pretend the dependency is already satisfied or hide it.
    assert 'disabled' not in option
