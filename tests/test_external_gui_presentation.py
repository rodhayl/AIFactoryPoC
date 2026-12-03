"""New external destination UI contracts; synthetic rendering, no live effects."""
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from test_gui_presentation import Markup


def render(name, **values):
    env = Environment(loader=FileSystemLoader(Path(__file__).parents[1] / 'orchestrator/templates'),
                      autoescape=select_autoescape(['html']))
    return env.get_template(name).render(navigation_sections=[], active_area='work',
                                        login='fixture@example.invalid', csrf='fixture-csrf', **values)


@pytest.mark.parametrize('activate', [False, True])
def test_external_preview_preserves_lists_and_edit_does_not_require_confirmation(activate):
    draft = {'request_key':'fixture-request-123', 'target':'demo|worker|thread-one',
             'title':'Exact <title>', 'instructions':'One <line>\nTwo & final',
             'criteria':'First\nSecond', 'dependencies':['dep-one','dep-two'],
             'weekdays':['0','4'], 'delivery':'schedule', 'activate':activate}
    text = render('remote_job_preview.html', machine={'id':'host','label':'Fixture host'},
        draft=draft, payload={'title':draft['title'],'instructions':draft['instructions'],
                              'criteria':['First','Second']}, delivery='schedule',
        target={'project_id':'demo','agent_id':'worker','thread_id':'thread-one',
                'backend':'codex','backend_label':'Codex nativo','transport_label':'En este equipo'},
        schedule_summary='Lunes y viernes a las 09:00, Europe/Madrid', upcoming=['2026-11-20 09:00'])
    dom = Markup(text)
    assert dom.forms == [{'method':'post','action':'/machines/host/jobs','class':'stack'}]
    assert 'formaction="/machines/host/jobs/form" formnovalidate' in text
    assert 'name="confirm_send" value="yes" required' in text
    assert 'name="confirm_send" value="yes" required checked' not in text
    assert text.count('name="dependencies"') == 2 and text.count('name="weekdays"') == 2
    assert ('name="activate" value="yes"' in text) is activate
    assert 'value="True"' not in text and 'value="False"' not in text
    assert 'Exact &lt;title&gt;' in text and 'One &lt;line&gt;\nTwo &amp; final' in text
    assert 'Codex nativo' in text and 'thread-one' in text


def test_destination_card_uses_retained_executor_and_exact_link_not_guessed_session():
    text = render('_coordinator_destinations.html', coordinator={'destinations':[{
        'machine_id':'local','machine_label':'Equipo principal','project_id':'demo',
        'project_label':'Demo','agent_id':'worker','agent_label':'Worker',
        'thread_id':'thread-one','backend':'codex','backend_label':'Codex nativo',
        'transport':'local','transport_label':'En este equipo','status':'ready',
        'href':'/machines/local/jobs?target=demo%7Cworker%7Cthread-one#remote-job-form'}]})
    assert 'Codex nativo' in text and 'En este equipo' in text
    assert '/machines/local/jobs?target=demo%7Cworker%7Cthread-one#remote-job-form' in text
    assert 'Estado del registro: ready' in text
    assert 'vuelve a comprobar permisos, identidad y disponibilidad' in text
    assert 'Herdr' not in text and 'Servidor remoto' not in text
