"""Real admission and delivery against an inert executor; Gemma is opt-in."""
from dataclasses import replace
import json
import os
import threading
from types import SimpleNamespace

import pytest

from orchestrator.engine import build_prompt
from orchestrator.ticket_preparation import MODEL, BASE, Preparer, local_completion, visible_note
from test_orchestrator import env, until  # noqa: F401
from test_local_agent_bridge import local  # noqa: F401
from test_remote_web import fields
from test_workspace import HDR, client

INSTRUCTIONS = 'Comprueba la salud de un servicio de prueba desde el cliente autorizado, sin cambiar el acceso.'
CRITERION = 'Acredita la respuesta HTTP desde el cliente autorizado.'
NOTE = {'items': [{'kind': 'evidence', 'source': 'criterion-1',
                  'quote': 'respuesta HTTP desde el cliente autorizado',
                  'text': 'Registra el origen y el código HTTP del cliente autorizado, porque el mismo código en loopback no verifica ese trayecto.'}]}
PROFILE = dict(id=MODEL, model=MODEL, provider='local_openai', mode='completion', api_base=BASE + '/v1')


def start(env, completion, key='test-private-credential'):
    env.cfg = replace(env.cfg, prepare_tickets=True)
    env.engine.cfg = env.cfg
    store = SimpleNamespace(profile=lambda _: PROFILE, resolve_credential=lambda _: key)
    prep = Preparer(env.db, store, completion=completion)
    prep.start()
    return prep


def submit(c, instructions=INSTRUCTIONS, criterion=CRITERION, title='Comprobar servicio de prueba'):
    draft = fields(c.get('/jobs/new', headers=HDR), '/jobs/preview')
    data = {**draft, 'project': 'demo', 'agent': 'a1', 'title': title,
            'instructions': instructions, 'criteria': criterion, 'acceptance_required': '0'}
    preview = c.post('/jobs/preview', data=data, headers=HDR)
    assert preview.status_code == 200
    form = fields(preview, '/jobs')
    response = c.post('/jobs', data=form, headers=HDR, follow_redirects=False)
    assert response.status_code == 303
    return response.headers['location'].split('/')[-1], form


def prepared(env, jid):
    job = env.db.job(jid)
    row = env.db.one('SELECT state FROM ticket_preparations WHERE task_id=? AND task_revision=?',
                     (job['task_id'], job['task_revision']))
    return row['state'] if row and row['state'] != 'working' else False


def deliver(env, jid):
    name = 'orq-a1-demo'
    env.herdr.agents[name] = dict(agent_status='idle', pane_id='w1:p1', terminal_id='t1',
                                 workspace_id='w1', cwd=str(env.proj))
    assert env.db.reserve_next() == jid
    assert env.engine.n_send({'job_id': jid})['route'] == 'monitor'
    assert env.engine.n_send({'job_id': jid})['route'] == 'monitor'
    assert env.db.job(jid)['attempts'] == 1
    assert len(env.herdr.prompts) == 1
    return env.herdr.prompts[0][1]


def test_commit_duplicate_baseline_and_actual_send(env):
    calls = []
    from orchestrator import model_questions as mq
    question="Compara la ruta del usuario con la prueba local."
    mq.save(env.db,"demo",dict(question_role="ticket",question=question,question_version=mq.policy(env.db,"demo")["etag"]))
    def model(key,sources,*,system):
        assert question in system
        calls.append(sources)
        return NOTE
    prep = start(env, model)
    try:
        c, dispatcher = client(env)
        jid, form = submit(c)
        duplicate = c.post('/jobs', data=form, headers=HDR, follow_redirects=False)
        assert duplicate.headers['location'] == f'/jobs/{jid}?dup=1'
        assert until(lambda: prepared(env, jid)) and prepared(env, jid) == 'ready'
        original = env.db.job(jid)
        baseline = build_prompt(original, env.cfg.projects['demo'])
        assert len(calls) == 1 and original['nonce'] not in json.dumps(calls)
        assert dispatcher.wakes == 1
        sent = deliver(env, jid)
        assert sent.startswith(baseline + '\n\nAnexo orientativo')
        assert 'loopback no verifica ese trayecto' in sent
        assert env.db.job(jid)['instructions'] == INSTRUCTIONS
        assert visible_note(env.db, env.db.job(jid))['included']
        page = c.get(f'/jobs/{jid}', headers=HDR)
        assert page.status_code == 200 and 'Anexo fijado en el intento de envío.' in page.text

        task_id = original['task_id']
        with env.db.tx() as conn:
            revision = env.db.revise_task(conn, task_id, dict(title=original['title'], agent_id='a1',
                instructions=INSTRUCTIONS + ' Conserva la fecha.', criteria=[CRITERION]), 'operator')
            jid2, _ = env.db.create_job(dedup_key='new-revision', project_id='demo', agent_id='a1',
                title=original['title'], instructions=INSTRUCTIONS + ' Conserva la fecha.',
                criteria=[CRITERION], created_by='operator', task_id=task_id, task_revision=revision, c=conn)
        assert revision == 2 and until(lambda: prepared(env, jid2))
        assert len(calls) == 2 and visible_note(env.db, env.db.job(jid)) is None
    finally:
        prep.stop()


@pytest.mark.parametrize('fate', ['late', 'unavailable', 'empty', 'forged-reference'])
def test_preparation_never_holds_or_repeats_dispatch(env, fate):
    arrived, release = threading.Event(), threading.Event()
    def completion(key, sources, *, system):
        arrived.set()
        assert release.wait(10)
        if fate == 'unavailable':
            raise TimeoutError
        if fate == 'empty':
            return {'items': []}
        if fate == 'forged-reference':
            return {'items': [{**NOTE['items'][0], 'quote': 'fuente que no existe'}]}
        return NOTE
    prep = start(env, completion)
    try:
        c, _ = client(env)
        jid, _ = submit(c)
        assert arrived.wait(5)
        baseline = build_prompt(env.db.job(jid), env.cfg.projects['demo'])
        assert deliver(env, jid) == baseline
        release.set()
        assert until(lambda: prepared(env, jid))
        note = visible_note(env.db, env.db.job(jid))
        if fate == 'late':
            assert note and not note['included']
            assert 'Sólo en esta ficha.' in c.get(f'/jobs/{jid}', headers=HDR).text
        else:
            assert note is None
        if fate in ('forged-reference','unavailable'):
            html = c.get(f'/jobs/{jid}',headers=HDR).text
            assert ('validación del formato' if fate == 'forged-reference' else 'comunicación con el modelo') in html
        assert len(env.herdr.prompts) == 1 and len(env.db.jobs()) == 1
    finally:
        release.set()
        prep.stop()


def test_late_acp_freeze_keeps_the_original_intent(env):
    from orchestrator.ticket_preparation import freeze_ready_acp_note, note_digest
    c, _ = client(env)
    jid, _ = submit(c)
    assert env.db.reserve_next() == jid
    with env.db.tx() as tx:
        env.db.update_job(jid, tx, status='running', attempts=1)
        env.db.set_intent(jid, 'send_prompt', 'done', {'remote_dispatch_id':'dispatch'}, tx)
    job = env.db.job(jid)
    assert freeze_ready_acp_note(env.db, job, 'dispatch') == ''
    note = 'Comprobación sugerida: registra código y entorno.'
    with env.db.tx() as tx:
        tx.execute('INSERT INTO ticket_preparations VALUES (?,?,?,?)',
                   (job['task_id'], job['task_revision'], 'ready', note))
    assert freeze_ready_acp_note(env.db, job, 'other-dispatch') == ''
    assert freeze_ready_acp_note(env.db, job, 'dispatch').endswith(note)
    intent = env.db.intent(jid, 'send_prompt')
    assert intent['state'] == 'done'
    assert intent['detail'] == {'remote_dispatch_id':'dispatch','ticket_note_sha256':note_digest(note)}
    assert freeze_ready_acp_note(env.db, job, 'dispatch') == ''
    assert env.db.job(jid)['attempts'] == 1



def test_rollback_does_not_trigger_preparation(env):
    commits = []
    env.db.on_ticket_commit = lambda: commits.append(True)
    with pytest.raises(RuntimeError):
        with env.db.tx() as c:
            env.db.create_job(dedup_key='rejected', project_id='demo', agent_id='a1',
                title='Inerte', instructions=INSTRUCTIONS, criteria=[CRITERION], created_by='operator', c=c)
            raise RuntimeError('rollback')
    assert not commits and not env.db.jobs()


def test_git_origin_keeps_the_order_and_attaches_only_at_local_bridge(local):
    x = local
    x.m.cfg = replace(x.cfg, prepare_tickets=True)
    store = SimpleNamespace(profile=lambda _: PROFILE, resolve_credential=lambda _: 'test-private-credential')
    prep = Preparer(x.db, store, completion=lambda *_, **kw: NOTE)
    prep.start()
    try:
        payload = dict(project_id='aio', agent_id='codex', thread_id='native-thread',
                       title='Verificar salud', instructions=INSTRUCTIONS, criteria=[CRITERION])
        source = dict(channel='aio', fingerprint='f'*64, request_id='retained-git-request')
        jid = x.m.enqueue('local-primary', payload, 'retained-git-request', 'owner',
                          source_channel=source)['primary_job_id']
        assert until(lambda: prepared(x, jid)) and x.db.reserve_next() == jid
        x.m.dispatch_queued(jid)
        remote = x.m.queued_remote_job('local-primary', jid)
        assert remote['instructions'] == INSTRUCTIONS and remote['criteria'] == [CRITERION]
        assert 'Anexo orientativo de AIO (Gemma local)' in x.h.prompts[0]
        x.m.dispatch_queued(jid)
        assert len(x.h.prompts) == 1 and x.db.job(jid)['attempts'] == 1
        assert visible_note(x.db, x.db.job(jid))['included']
    finally:
        prep.stop()


@pytest.mark.skipif(os.environ.get('AIO_REAL_GEMMA') != '1', reason='Gemma local opt-in')
@pytest.mark.parametrize('case', ['material', 'empty', 'late'])
def test_real_gemma_from_web_admission_to_inert_executor(env, case):
    # A previously provisioned local client credential; nothing is printed or persisted.
    key = os.environ.get('AIO_TEST_GEMMA_KEY')
    if not key:
        pytest.skip('Set AIO_TEST_GEMMA_KEY for the dedicated test model')
    raw = []
    generated, release = threading.Event(), threading.Event()
    def completion(secret, sources, *, system):
        result = local_completion(secret, sources, system=system)
        raw.append(result)
        generated.set()
        if case == 'late':
            assert release.wait(10)
        return result
    prep = start(env, completion, key)
    try:
        c, _ = client(env)
        kwargs = dict(title='Calcular una suma', instructions='Calcula 2 + 2 y responde solamente 4.',
                      criterion='La respuesta es exactamente 4.') if case == 'empty' else {}
        jid, form = submit(c, **kwargs)
        assert c.post('/jobs', data=form, headers=HDR, follow_redirects=False).headers['location'] == f'/jobs/{jid}?dup=1'
        baseline = build_prompt(env.db.job(jid), env.cfg.projects['demo'])
        if case == 'late':
            assert generated.wait(25)
            assert deliver(env, jid) == baseline
            release.set()
        assert until(lambda: prepared(env, jid), timeout=25)
        assert len(raw) == 1, 'Una solicitud al Gemma local por revisión'
        assert prepared(env, jid) == ('none' if case == 'empty' else 'ready'), raw
        if case == 'late':
            note = visible_note(env.db, env.db.job(jid))
            assert note and not note['included'] and len(env.herdr.prompts) == 1
            print('Salida real de Gemma posterior al envío: sólo en la ficha.')
        elif case == 'material':
            sent = deliver(env, jid)
            assert sent.startswith(baseline + '\n\nAnexo orientativo')
            note = sent[len(baseline):]
            assert 'cliente autorizado' in baseline
            assert 'HTTP' in note and 'cliente' in note.lower() and 'cuerpo' not in note.lower(), note
            print('Anexo recibido por el ejecutor inerte:', note.strip())
            job = env.db.job(jid)
            revised = INSTRUCTIONS + ' Conserva también la fecha de la comprobación.'
            with env.db.tx() as conn:
                revision = env.db.revise_task(conn, job['task_id'], dict(title=job['title'], agent_id='a1',
                    instructions=revised, criteria=[CRITERION]), 'operator')
                next_id, _ = env.db.create_job(dedup_key='gemma-revision-2', project_id='demo', agent_id='a1',
                    title=job['title'], instructions=revised, criteria=[CRITERION], created_by='operator',
                    task_id=job['task_id'], task_revision=revision, c=conn)
            assert until(lambda: prepared(env, next_id), timeout=25)
            assert len(raw) == 2 and visible_note(env.db, env.db.job(jid)) is None
            assert len(env.herdr.prompts) == 1
            print('Gemma analizó la revisión 2 una sola vez y la nota anterior dejó de estar vigente.')
        else:
            assert deliver(env, jid) == baseline
            print('Encargo sencillo: prompt idéntico al flujo sin Gemma.')
    finally:
        release.set()
        prep.stop()
