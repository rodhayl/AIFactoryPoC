"""Windows 17:16–17:23 CET / communicated 61b08eda regressions.
Local synthetic data, inert transports; CSS contract is not native visual QA.
"""
from pathlib import Path
import pytest
from orchestrator import scheduling
from orchestrator.timing import Spec, local_label
from orchestrator.wait_explanation import explain
from test_orchestrator import env, submit
from test_workspace import AT, HDR, job, client
from test_execution_view import setup
from test_reviews import evidence, run, obs


@pytest.mark.parametrize('state', ['failed', 'cancelled', 'succeeded', 'control_published'])
def test_terminal_explanation_does_not_imply_wait_or_success(env, state):
    j = job(env, 'terminal-copy', status=state)
    before = list(env.db.conn().iterdump())
    reason = explain(env.db, j['id'])['reasons'][0]
    c, dispatcher = client(env)
    page = c.get('/jobs/'+j['id'], headers=HDR)
    assert page.status_code == 200
    assert 'Por qué espera este encargo' not in page.text
    assert 'Estado técnico conservado' in page.text
    if state in ('failed', 'cancelled'):
        assert 'Un éxito técnico' not in reason['next_step']
        assert 'Revisa el resultado y sus evidencias.' not in reason['next_step']
    if state == 'failed':
        assert 'fallo registrado' in reason['text'] and 'si existe' in reason['next_step']
    elif state == 'cancelled':
        assert 'cancelada' in reason['text'] and 'efectos' in reason['next_step']
    elif state == 'succeeded':
        assert 'Un éxito técnico no equivale a aceptación' in reason['next_step']
    else:
        # Per-job CONTROL follow-up can now retain reader/owner receipts.
        # Publication alone remains neither execution nor dependency acceptance.
        assert reason['code'] == 'control_publication'
        assert 'Publicación en Git verificada' in reason['text']
        assert 'paso de publicación terminó' in reason['text']
        assert 'no libera dependencias' in reason['next_step']
    assert before == list(env.db.conn().iterdump())
    assert not dispatcher.wakes and not dispatcher.launches


@pytest.mark.parametrize('sent', [False, True])
def test_cancelled_explanation_never_claims_not_executed(env, sent):
    j = job(env, 'cancelled', status='cancelled', sent_at=AT if sent else None)
    if sent:
        env.db.set_intent(j['id'], 'send_prompt', 'uncertain', {})
    text = explain(env.db, j['id'])['reasons'][0]['next_step']
    assert 'no demuestra ausencia de efectos' in text
    assert 'no se ejecutó' not in text and 'éxito técnico' not in text


@pytest.mark.parametrize('has_history', [False, True])
def test_prepare_first_or_another_review_matches_history(env, tmp_path, has_history):
    jid, _ = submit(env)
    j = {'id': jid}
    evidence(env, jid)
    store, reviewer, dispatcher, c = setup(env, tmp_path)
    if has_history:
        run(reviewer, j['id'], observations=obs('met', 'met'))
    before = (list(env.db.conn().iterdump()), list(store.conn().iterdump()))
    html = c.get('/jobs/'+j['id']+'/reviews', headers=HDR).text
    expected = 'Preparar otra evaluación opcional' if has_history else 'Preparar una evaluación opcional'
    assert '<summary>'+expected+'</summary>' in html
    if not has_history:
        assert 'Preparar otra evaluación' not in html and 'Puedes evaluar de nuevo' not in html
    assert before == (list(env.db.conn().iterdump()), list(store.conn().iterdump()))
    assert not dispatcher.wakes and not dispatcher.launches and not env.herdr.prompts


def make_schedule(env, kind, active):
    spec = Spec(kind, 'Europe/Madrid', AT-3600,
                interval_s=1800 if kind == 'interval' else None).validate()
    sid, _ = scheduling.create(env.db, create_key='past-'+kind+str(active)*20, project_id='demo', rev={
        'title':'Synthetic past draft', 'objective':'synthetic', 'agent_id':'a1', 'instructions':'synthetic',
        'criteria':['criterion'], 'depends_on':[], 'priority':0}, spec=spec, activate=active,
        by='qa', at=AT-7200)
    return sid, spec


@pytest.mark.parametrize('kind', ['once', 'interval'])
@pytest.mark.parametrize('active', [False, True])
def test_past_schedule_cursor_not_presented_as_future_or_mutated(env, kind, active):
    sid, spec = make_schedule(env, kind, active)
    c, dispatcher = client(env)
    before = list(env.db.conn().iterdump())
    response = c.get('/schedules/'+sid, headers=HDR)
    assert response.status_code == 200
    html = response.text
    assert '<th>Fecha pendiente registrada</th>' in html and 'fecha pasada' in html
    assert 'no es una próxima ejecución futura' in html
    assert local_label(AT-3600, spec.tz) in html
    if kind == 'once':
        assert 'No quedan fechas futuras en este horario.' in html
    else:
        upcoming = html.split('Fechas futuras del horario (vista previa):')[1].split('</p>')[0]
        assert local_label(AT-3600, spec.tz) not in upcoming
        assert local_label(AT+1800, spec.tz) in upcoming
    if not active:
        assert 'no se ejecutará mientras esté pausada' in html
    listing = c.get('/schedules', headers=HDR).text
    assert '<th>Fecha registrada</th>' in listing and 'fecha pasada' in listing
    assert before == list(env.db.conn().iterdump())
    assert not dispatcher.wakes and not dispatcher.launches and not env.herdr.prompts


@pytest.mark.parametrize('active', [False, True])
def test_future_schedule_date_remains_visible_and_paused_is_not_promised(env, active):
    sid, spec = make_schedule(env, 'interval', active)
    env.db.conn().execute('UPDATE schedules SET next_fire_utc=? WHERE id=?', (AT+1800, sid))
    c, _ = client(env)
    html = c.get('/schedules/'+sid, headers=HDR).text
    expected = 'Próximo disparo previsto' if active else 'Fecha guardada (programación pausada)'
    assert '<th>'+expected+'</th>' in html
    assert 'fecha pasada' not in html and local_label(AT+1800, spec.tz) in html


def test_narrow_navigation_css_wraps_instead_of_clipping_and_keeps_links(env):
    css = (Path(__file__).parents[1]/'orchestrator/static/app.css').read_text()
    mobile = css[css.index('@media(max-width:620px)'):]
    nav = mobile.split('.sidebar nav{', 1)[1].split('}', 1)[0]
    link = mobile.split('.sidebar nav a{', 1)[1].split('}', 1)[0]
    assert 'flex-wrap:wrap' in nav and 'overflow-x:auto' not in nav
    assert 'white-space:normal' in link and 'max-width:100%' in link
    c, _ = client(env)
    html = c.get('/', headers=HDR).text
    for url in ('/', '/projects', '/tasks', '/schedules', '/agents', '/evidence', '/reviews', '/settings', '/operation', '/evolution'):
        assert 'href="'+url+'"' in html


def test_schedule_due_now_is_not_a_future_promise(env):
    sid, spec = make_schedule(env, 'interval', True)
    env.db.conn().execute('UPDATE schedules SET next_fire_utc=? WHERE id=?', (AT, sid))
    c, _ = client(env)
    html = c.get('/schedules/'+sid, headers=HDR).text
    assert '<th>Fecha pendiente registrada</th>' in html and 'ya alcanzada' in html
    future = html.split('Fechas futuras del horario (vista previa):')[1].split('</p>')[0]
    assert local_label(AT, spec.tz) not in future and local_label(AT+1800, spec.tz) in future


def test_finished_schedule_remains_finished_without_reconstructed_future(env):
    sid, _ = make_schedule(env, 'interval', True)
    env.db.conn().execute("UPDATE schedules SET state='finished',next_fire_utc=NULL WHERE id=?", (sid,))
    c, _ = client(env)
    before = list(env.db.conn().iterdump())
    html = c.get('/schedules/'+sid, headers=HDR).text
    assert 'No quedan disparos previstos' in html
    assert 'Fechas futuras del horario (vista previa):' not in html
    assert before == list(env.db.conn().iterdump())
