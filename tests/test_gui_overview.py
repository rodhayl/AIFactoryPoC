"""GUI attention/navigation delta. Disposable stores and inert transports only."""
import copy
from types import SimpleNamespace

import pytest

from orchestrator import overview, presentation, ui_navigation
from test_local_acceptance import new, success, decide
from test_orchestrator import env  # noqa: F401
from test_workspace import AT, HDR, client, job, snap


def view(env, remote=(), **filters):
    return overview.attention(snap(env, **filters), remote)


def remote_job(**changes):
    value = {'id': 'dispatch-one', 'title': 'Entregar artefacto', 'status': 'running',
             'created_at': 1, 'updated_at': 2, 'instructions': 'Original',
             'identity': {'project_id': 'demo', 'agent_id': 'a1', 'thread_id': 'thread-one', 'task_id': 'task-one'},
             'closure': None, 'clarification_view': {}}
    value.update(changes)
    return value


def grouped(*jobs):
    return [({'id': 'vm-1'}, list(jobs))]


def test_required_success_is_visible_until_explicit_acceptance_without_mutating(env):
    jid = new(env.db); success(env.db, jid)
    before = list(env.db.conn().iterdump())
    out = view(env)
    assert out['attention_counts'] == {'total': 1, 'question': 0, 'review': 1, 'issue': 0, 'decision': 0}
    item = out['overview_attention'][0]
    assert item['href'] == f'/jobs/{jid}#local-acceptance'
    assert item['reason'] == 'Pendiente de aceptación humana'
    assert list(env.db.conn().iterdump()) == before
    decide(env.db, jid)
    assert not view(env)['overview_attention']
    env.db.update_job(jid, output_text='Changed evidence')
    item = view(env)['overview_attention'][0]
    assert 'cambió' in item['reason'] and 'actual' in item['next_step']


def test_success_without_opt_in_does_not_invent_required_acceptance(env):
    jid = new(env.db, required=False); success(env.db, jid)
    assert not view(env)['overview_attention']


@pytest.mark.parametrize('status,kind', [('blocked', 'issue'), ('failed', 'issue'), ('error', 'issue'),
    ('uncertain', 'issue'), ('control_uncertain', 'issue'), ('control_blocked', 'issue'),
    ('needs_decision', 'decision'), ('running', None), ('queued', None), ('control_published', None)])
def test_statuses_do_not_conflate_publication_execution_and_acceptance(env, status, kind):
    j = job(env, 'current', status=status)
    items = view(env)['overview_attention']
    assert [x['kind'] for x in items] == ([kind] if kind else [])
    if 'uncertain' in status:
        assert 'No sabemos' in items[0]['reason'] and 'no se reenvía' in items[0]['next_step'].lower()


def test_unknown_result_is_not_silently_empty_or_success(env):
    job(env, 'bad', status='succeeded', result_json='[]')
    item = view(env)['overview_attention'][0]
    assert item['kind'] == 'issue' and 'no se pueden interpretar' in item['reason']


def test_local_filters_and_old_unresolved_execution_survive_new_success(env):
    old = job(env, 'old', status='uncertain', title='Expected work', priority=5)
    job(env, 'new', status='succeeded', task_id=old['task_id'])
    job(env, 'other', status='failed', project='other', priority=5)
    items = view(env, project='demo', agent='a1', priority='5', q='Expected')['overview_attention']
    assert [x['id'] for x in items] == ['local:' + old['id']]


def test_remote_question_uses_original_destination_without_rendering_raw_text(env):
    r = remote_job(clarification_view={'question': {'state': 'PENDING', 'question_id': 'q1', 'text': '<private factual question>'},
                                     'attempts': [], 'can_answer': True})
    before = copy.deepcopy(r)
    item = view(env, grouped(r))['overview_attention'][0]
    assert item['kind'] == 'question' and item['href'] == '/machines/vm-1/jobs/dispatch-one#ticket-question'
    assert '<private factual question>' not in str(item) and r == before


@pytest.mark.parametrize('answer_state', ['AVAILABLE', 'READ'])
def test_answer_retained_is_not_an_unanswered_question_even_if_receipt_lags(env, answer_state):
    r = remote_job(clarification_view={'question': {'state': 'PENDING', 'question_id': 'q1'},
        'attempts': [{'question_id': 'q1', 'answer_state': answer_state}], 'can_answer': False})
    assert not view(env, grouped(r))['overview_attention']


def test_uncertain_answer_is_a_reconciliation_not_a_new_question(env):
    r = remote_job(clarification_view={'question': {'state': 'PENDING', 'question_id': 'q1'},
        'attempts': [{'question_id': 'q1', 'answer_state': 'UNCERTAIN'}], 'can_answer': False})
    item = view(env, grouped(r))['overview_attention'][0]
    assert item['kind'] == 'issue' and 'antes de volver a responder' in item['next_step']


def test_unavailable_question_displays_reason_not_permission_grant(env):
    r = remote_job(clarification_view={'question': {'state': 'PENDING', 'question_id': 'q1'},
        'attempts': [], 'can_answer': False, 'reason': 'Máquina pausada; no se entrega una respuesta'})
    item = view(env, grouped(r))['overview_attention'][0]
    assert item['kind'] == 'question' and item['next_step'] == r['clarification_view']['reason']


def test_remote_integrity_acceptance_and_queue_link_are_separate_and_unique(env):
    main = job(env, 'linked', status='succeeded')
    r = remote_job(status='succeeded', primary_job_id=main['id'], closure={
        'integrity': True, 'acceptance': 'NOT_REVIEWED', 'can_accept': True})
    out = view(env, grouped(r))
    assert out['attention_counts']['total'] == 1 and out['overview_attention'][0]['id'].startswith('remote:')
    assert not view(env, grouped(r), project='other')['overview_attention']
    r['closure']['acceptance'] = 'ACCEPTED'
    assert not view(env, grouped(r))['overview_attention']
    r['closure']['integrity'] = False
    assert view(env, grouped(r))['overview_attention'][0]['kind'] == 'issue'


def test_remote_legacy_filter_never_invents_unknown_priority(env):
    r = remote_job(status='unknown')
    assert len(view(env, grouped(r), q='artefacto')['overview_attention']) == 1
    assert not view(env, grouped(r), priority='0')['overview_attention']
    assert not view(env, grouped(r), agent='a2')['overview_attention']


def test_http_overview_retained_remote_reads_do_not_refresh_dispatch_or_accept(env):
    from test_remote_gui_parity import setup, received
    c, manager, transport, dispatch, queued = setup(env)
    remote = received(env, manager, queued)
    before = list(env.db.conn().iterdump())
    calls, wakes = len(transport.calls), dispatch.wakes
    closure = copy.deepcopy(manager._closures().get(remote['id']))
    response = c.get('/', headers=HDR)
    assert response.status_code == 200
    assert len(transport.calls) == calls and dispatch.wakes == wakes and not dispatch.launches
    assert not env.herdr.prompts and list(env.db.conn().iterdump()) == before
    assert manager._closures().get(remote['id']) == closure


@pytest.mark.parametrize('path,area', [('/', 'summary'), ('/tasks', 'work'), ('/jobs/new', 'work'),
    ('/jobs/j/reviews', 'work'), ('/machines/vm/jobs', 'work'), ('/machines/vm/schedules/s/edit', 'work'),
    ('/machines/vm/maintenance', 'system'), ('/machines', 'system'), ('/bridges', 'system'),
    ('/operation/services', 'system'), ('/diagnostics/jobs/j', 'system'), ('/projects/demo/control', 'projects'),
    ('/agents', 'agents'), ('/settings/access', 'settings'), ('/review-profiles', 'settings')])
def test_six_areas_keep_one_active_area(path, area):
    cfg = SimpleNamespace(trading_sources=None)
    nav = ui_navigation.navigation(path, cfg, 'me')
    assert nav['active_area'] == area
    assert [x['label'] for x in nav['navigation_sections']] == ['Resumen', 'Trabajo', 'Proyectos', 'Agentes', 'Sistema', 'Ajustes']
    assert [x['id'] for x in nav['navigation_sections'] if x['active']] == [area]


def test_trading_navigation_uses_existing_explicit_allowlist():
    cfg = SimpleNamespace(trading_sources=SimpleNamespace(allowed_logins=['allowed']))
    for login, expected in [('allowed', True), ('other', False)]:
        nav = ui_navigation.navigation('/', cfg, login)
        assert ('/operation/trading/sources' in str(nav)) is expected


@pytest.mark.parametrize('path', ['/jobs/new', '/jobs/preview', '/jobs/form'])
def test_immediate_job_steps_keep_new_job_subnavigation(path):
    nav = ui_navigation.navigation(path, SimpleNamespace(trading_sources=None), 'me')
    work = next(section for section in nav['navigation_sections'] if section['id'] == 'work')
    assert [link['href'] for link in work['children'] if link['active']] == ['/jobs/new']


def test_home_does_not_query_herdr_just_to_render_a_retained_summary(env, monkeypatch):
    c, dispatch = client(env)
    monkeypatch.setattr(env.herdr, 'agent_get', lambda *a, **k: pytest.fail('home queried an executor'))
    assert c.get('/', headers=HDR).status_code == 200
    assert not dispatch.wakes and not dispatch.launches


def test_historical_failure_is_not_an_open_issue_after_newer_success(env):
    older = job(env, 'earlier', status='failed')
    job(env, 'latest', status='succeeded', task_id=older['task_id'])
    assert not view(env)['overview_attention']


def test_attention_prioritizes_current_questions_and_uncertainty_before_review(env):
    jid = new(env.db); success(env.db, jid)
    job(env, 'uncertain-order', status='uncertain')
    question = remote_job(clarification_view={'question': {'state': 'PENDING', 'question_id': 'q1'},
        'attempts': [], 'can_answer': True})
    assert [item['kind'] for item in view(env, grouped(question))['overview_attention']] == ['question', 'issue', 'review']
