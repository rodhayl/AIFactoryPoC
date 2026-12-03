"""Read-only UI contracts using inert AIO fixtures, never real project readers."""
from copy import deepcopy
from dataclasses import replace
from html.parser import HTMLParser
import socket
import subprocess

import pytest

from orchestrator import control, control_followup, execution_view
from orchestrator.control_delivery import ControlDelivery, deliver
from orchestrator.config import Project
from orchestrator.web import fmt_ts
from test_orchestrator import env  # noqa: F401
from test_workspace import client, HDR
from test_control_projection import fixture as reader_fixture
from test_control_delivery import channel, job as control_job  # noqa: F401


class DOM(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.nodes = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.nodes.append((tag, dict(attrs)))

    def matching(self, attribute, value=None):
        return [(tag, attrs) for tag, attrs in self.nodes
                if attribute in attrs and (value is None or attrs[attribute] == value)]


def observation(status='UNKNOWN'):
    accepted = status in ('ACCEPTED_PENDING', 'FINISHED')
    finished = status == 'FINISHED'
    return dict(available=True, status=status, reason='Synthetic exact CONTROL observation.', stale=False,
                last_observed_at=1794643200.0, source=dict(id='aio-fixture-reader', expected_source='fixture:alpha'),
                publication=dict(commit='a'*40, control_sha256='b'*64,
                                 assignment_path='docs/assignments/aio-fixture.json', assignment_sha256='c'*64),
                owner=dict(acceptance_id='d'*32, executor_id='aio-fixture-owner', accepted_at='2026-11-14T08:00:00Z') if accepted else None,
                receipt=dict(sha256='e'*64, text='AIO fixture receipt only. <script>unsafe()</script>', exportable=True, source_kind='local-retained', integrity=True) if finished else None,
                closure=dict(declared_complete=finished, declaration='whole-assignment-completed' if finished else None,
                             declared_at='2026-11-14T08:05:00Z' if finished else None,
                             semantic_success='UNVERIFIED', acceptance='NOT_REVIEWED'),
                last_verified=None, history=[], observed_at=1794639600.0)


@pytest.fixture
def ui(env, monkeypatch):
    delivery = ControlDelivery('origin', '/nonexistent/aio-fixture.git', 'coordination/fixture',
                               'docs/CONTROL.md', 'docs/assignments', True)
    env.cfg.projects['fixture'] = Project('fixture', 'AIO inert fixture', env.proj, 'control', None, delivery)
    views = {}

    def add(status='UNKNOWN', *, title='AIO CONTROL fixture', job_status='control_published'):
        jid, _ = env.db.create_job(dedup_key='control-ui-'+str(len(views))*20,
            project_id='fixture', agent_id='control', title=title, instructions='Inert fixture, do not execute.',
            criteria=['No real effects'], created_by='fixture@example.invalid', target=delivery.target())
        env.db.update_job(jid, status=job_status, sent_at=1794640000., finished_at=1794640010.)
        env.db.set_intent(jid, 'send_prompt', 'done', dict(commit='a'*40,
            assignment_path='docs/assignments/aio-fixture.json'))
        views[jid] = observation(status)
        return jid

    def read(db, cfg, jid):
        assert db is env.db and cfg is env.cfg
        return deepcopy(views[jid])
    monkeypatch.setattr(control_followup, 'read_followup', read)
    c, dispatcher = client(env)
    return env, c, dispatcher, views, add


@pytest.mark.parametrize('status', ['UNKNOWN', 'OBSERVED', 'ACCEPTED_PENDING', 'FINISHED'])
def test_job_has_exact_separate_facts_and_read_only_actions(ui, monkeypatch, status):
    env, c, dispatcher, views, add = ui
    jid = add(status)
    task_id = env.db.job(jid)['task_id']
    before = list(env.db.conn().iterdump())

    def forbidden(*args, **kwargs):
        raise AssertionError('The job GET must not consult source files, Herdr, Git or providers')
    monkeypatch.setattr(control, 'read_state', forbidden)
    monkeypatch.setattr(env.herdr, 'agent_list', forbidden)
    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)
    for _ in range(2):
        r = c.get(f'/jobs/{jid}', headers=HDR)
        assert r.status_code == 200
        dom = DOM(r.text)
        assert dom.matching('data-control-followup', jid)
        assert dom.matching('data-followup-state', status)
        assert dom.matching('href', f'/jobs/{jid}#result')
        assert 'Publicación' in r.text and 'Observación del lector' in r.text
        assert 'Aceptación y propietario' in r.text and 'Recibo y declaración de cierre' in r.text
        assert 'La fecha de observación no indica actividad' in r.text
        assert 'no libera dependencias' in r.text.lower() or 'no se liberan dependencias' in r.text.lower()
        assert 'No hay una fuente de retorno configurada' not in r.text
        assert 'Paso de publicación terminado' in r.text
        assert not dom.matching('method', 'post')
        assert not dom.matching('action', f'/jobs/{jid}/acceptance')
        assert 'comprobación técnica superada' not in r.text.lower()
        if status == 'FINISHED':
            assert dom.matching('data-control-closure', 'declared')
            assert dom.matching('data-control-receipt')
            assert 'No hay recibo de cierre global' not in r.text
            assert '&lt;script&gt;unsafe()&lt;/script&gt;' in r.text
            assert '<script>unsafe()' not in r.text
            assert 'UNVERIFIED' in r.text and 'NOT_REVIEWED' in r.text
        else:
            assert not dom.matching('data-control-closure')
            assert 'No hay recibo de cierre global verificable en la observación actual' in r.text
        if status == 'ACCEPTED_PENDING':
            assert 'esta aceptación no demuestra actividad actual' in r.text
    task = c.get(f'/tasks/{task_id}', headers=HDR)
    assert task.status_code == 200 and execution_view.CONTROL_LABELS[status] in task.text
    assert list(env.db.conn().iterdump()) == before
    assert not dispatcher.wakes and not dispatcher.launches and not env.herdr.prompts
    assert env.db.job(jid)['status'] == 'control_published'
    assert not env.db.dependency_succeeded(env.db.job(jid))


def test_stale_current_unknown_preserves_historical_finished_without_promoting_it(ui):
    env, c, _, views, add = ui
    jid = add()
    views[jid].update(stale=True, last_verified=observation('FINISHED'),
                      reason='Current source identity changed; historical evidence only.')
    r = c.get(f'/jobs/{jid}', headers=HDR)
    assert r.status_code == 200
    dom = DOM(r.text)
    assert dom.matching('data-followup-state', 'UNKNOWN')
    assert dom.matching('data-followup-stale', 'true')
    assert dom.matching('data-control-previous')
    assert not dom.matching('data-control-closure')
    assert 'Última evidencia verificable conservada, no vigente' in r.text
    assert 'Estado histórico: FINISHED' in r.text
    assert 'Observación histórica incorporada: ' + fmt_ts(views[jid]['last_verified']['observed_at']) in r.text
    assert 'La observación actual no es verificable' in r.text
    assert 'No hay recibo de cierre global verificable en la observación actual' in r.text


@pytest.mark.parametrize('historical', [False, True])
def test_nonexportable_receipt_text_never_appears(ui, historical):
    _, c, _, views, add = ui
    jid = add('UNKNOWN' if historical else 'FINISHED')
    evidence = observation('FINISHED')
    evidence['receipt'].update(text='DO-NOT-EXPORT-SENSITIVE-FIXTURE', exportable=False)
    if historical:
        views[jid].update(stale=True, last_verified=evidence)
    else:
        views[jid] = evidence
    r = c.get(f'/jobs/{jid}', headers=HDR)
    assert r.status_code == 200 and 'DO-NOT-EXPORT-SENSITIVE-FIXTURE' not in r.text
    assert 'e'*64 in r.text


def test_project_keeps_global_inventory_separate_from_per_job_and_preserves_herdr(ui):
    env, c, dispatcher, views, add = ui
    jid = add('UNKNOWN')
    state = env.proj/'reader-state.json'
    reader_fixture(state, 'FINISHED', source='fixture:unrelated-control')
    env.cfg.projects['fixture'] = replace(env.cfg.projects['fixture'], control_state=state)
    env.herdr.agents['fixture-owner'] = dict(agent='existing-fixture-owner', agent_status='idle',
                                          pane_id='fixture-pane', cwd=str(env.proj))
    before = list(env.db.conn().iterdump())
    r = c.get('/projects/fixture/control', headers=HDR)
    assert r.status_code == 200
    dom = DOM(r.text)
    per_job = dom.matching('data-control-job', jid)
    assert per_job[0][1]['data-followup-state'] == 'UNKNOWN'
    assert dom.matching('data-control-state', 'FINISHED')
    assert dom.matching('href', f'/jobs/{jid}#result')
    assert 'existing-fixture-owner' in r.text and 'fixture:unrelated-control' in r.text
    assert not dom.matching('method', 'post')
    assert list(env.db.conn().iterdump()) == before
    assert not dispatcher.wakes and not dispatcher.launches and not env.herdr.prompts


def test_different_control_jobs_do_not_share_owner_or_receipt(ui):
    _, c, _, views, add = ui
    pending = add('ACCEPTED_PENDING', title='First exact CONTROL')
    finished = add('FINISHED', title='Second exact CONTROL')
    views[pending]['owner']['executor_id'] = 'first-owner-only'
    views[finished]['owner']['executor_id'] = 'second-owner-only'
    views[finished]['receipt']['text'] = 'Second receipt only'
    first = c.get(f'/jobs/{pending}', headers=HDR).text
    second = c.get(f'/jobs/{finished}', headers=HDR).text
    assert 'first-owner-only' in first and 'second-owner-only' not in first and 'Second receipt only' not in first
    assert 'second-owner-only' in second and 'Second receipt only' in second and 'first-owner-only' not in second


def test_owner_source_and_reason_escape_html(ui):
    _, c, _, views, add = ui
    jid = add('ACCEPTED_PENDING')
    for target, field in ((views[jid], 'reason'), (views[jid]['source'], 'id'),
                          (views[jid]['source'], 'expected_source'), (views[jid]['owner'], 'executor_id')):
        target[field] = '<script>fixture()</script>'
    for route in (f'/jobs/{jid}', '/projects/fixture/control'):
        r = c.get(route, headers=HDR)
        assert r.status_code == 200 and '&lt;script&gt;fixture()&lt;/script&gt;' in r.text
        assert '<script>fixture()</script>' not in r.text


def test_history_keeps_dates_origins_and_exact_job_without_execution_claim(ui):
    _, c, _, views, add = ui
    jid = add('FINISHED')
    views[jid]['history'] = [observation('OBSERVED'), observation('ACCEPTED_PENDING'), observation('FINISHED')]
    r = c.get(f'/jobs/{jid}', headers=HDR)
    assert r.status_code == 200 and DOM(r.text).matching('data-control-history')
    assert 'Historial de observaciones de este encargo' in r.text
    assert 'no nuevos envíos ni pruebas de actividad actual' in r.text


def test_uncertain_publication_keeps_existing_reconcile_not_a_new_execution_action(ui):
    _, c, dispatcher, _, add = ui
    jid = add('UNKNOWN', job_status='control_uncertain')
    r = c.get(f'/jobs/{jid}', headers=HDR)
    assert r.status_code == 200
    dom = DOM(r.text)
    assert dom.matching('action', f'/jobs/{jid}/control-reconcile')
    assert 'Concilia el intento Git y el canal antes de reanudar' in r.text
    assert not dom.matching('action', f'/jobs/{jid}/decide')
    assert not dom.matching('action', f'/jobs/{jid}/acceptance')
    assert not dispatcher.wakes and not dispatcher.launches


def test_unknown_without_prior_evidence_does_not_invent_history(ui):
    _, c, _, views, add = ui
    jid = add()
    views[jid].update(stale=True, last_observed_at=None, last_verified=None, history=[])
    r = c.get(f'/jobs/{jid}', headers=HDR)
    assert r.status_code == 200
    assert 'La evidencia anterior se conserva como historial' not in r.text
    assert not DOM(r.text).matching('data-control-previous')
    assert 'La ausencia de evidencia' in r.text


@pytest.mark.parametrize('unsafe_identity', [False, True])
def test_real_retained_intent_does_not_export_private_followup_pin(channel, unsafe_identity):
    """Real publication/SQLite/read_followup/HTTP, not the mocked UI projection."""
    ch = channel
    jid = control_job(ch)
    deliver(ch.env.db, ch.project, jid)
    intent = ch.env.db.intent(jid, 'send_prompt')
    pin = dict(schema='aiorchestrator-control-followup-binding/1', source_id='owner-return',
               expected_source='fixture:control', expected_owner='fixture-owner',
               source_key='PRIVATE_SOURCE_FINGERPRINT_MUST_NOT_RENDER',
               project_path='/private-retained-project-location',
               control_state='/private-retained-control-state', project_id=ch.project.id)
    if unsafe_identity:
        pin['expected_source'] = 'password=SYNTHETIC_PIN_ONLY_NOT_A_CREDENTIAL'
    intent['detail']['followup_binding'] = pin
    ch.env.db.set_intent(jid, 'send_prompt', intent['state'], intent['detail'])
    c, dispatcher = client(ch.env)
    before = list(ch.env.db.conn().iterdump())
    r = c.get(f'/jobs/{jid}', headers=HDR)
    assert r.status_code == 200
    assert 'PRIVATE_SOURCE_FINGERPRINT_MUST_NOT_RENDER' not in r.text
    assert '/private-retained-project-location' not in r.text
    assert '/private-retained-control-state' not in r.text
    assert 'SYNTHETIC_PIN_ONLY_NOT_A_CREDENTIAL' not in r.text
    assert 'followup_binding' not in r.text
    assert intent['detail']['commit'] in r.text
    assert intent['detail']['assignment_path'] in r.text
    assert 'verified' in r.text and 'Registro de envíos y referencias Herdr' in r.text
    assert ch.env.db.intent(jid, 'send_prompt')['detail']['followup_binding'] == pin
    assert list(ch.env.db.conn().iterdump()) == before
    assert not dispatcher.wakes and not dispatcher.launches and not ch.env.herdr.prompts
