"""Documentary history never rewrites execution, receipt, acceptance or dispatch."""
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from orchestrator import history_resolution as hr, overview, presentation
from test_orchestrator import env
from test_workspace import AT, HDR, client, job


def terminal(env, name, status, at):
    item = job(env, name, status=status, sent_at=at-1, finished_at=at)
    data = {'job_id': item['id'], 'nonce': item['nonce'], 'status': 'completed' if status == 'succeeded' else 'failed',
            'summary': name, 'criteria': [{'id': 1, 'met': status == 'succeeded', 'evidence': 'Fixture'}]}
    sha = hashlib.sha256(json.dumps(data).encode()).hexdigest()
    env.db.update_job(item['id'], result_json=json.dumps({'ok': status == 'succeeded', 'sha256': sha, 'data': data}))
    return {'job_id': item['id'], 'receipt_sha256': sha}


def proposal(env, state='resolved'):
    original = terminal(env, 'Original failure', 'failed', 1)
    successor = terminal(env, 'Later correction', 'succeeded', 2)
    return dict(id='documentary-fix-1', original=original, successors=[successor], state=state,
                summary='La corrección posterior cubre el alcance indicado.', resolved_scope='Instalación y lectura comprobadas.',
                remaining=[] if state == 'resolved' else ['Migración nativa aún pendiente; continuación ya encargada.'],
                evidence=[dict(label='Informe verificado', url='https://example.test/evidence/pinned-report', sha256='f'*64)],
                expected_previous=None)


def state_tables(env):
    return {table: [tuple(r) for r in env.db.rows('SELECT * FROM '+table)] for table in
            ('jobs', 'tasks', 'task_revisions', 'intents', 'reservations', 'local_acceptance_decisions')}


def test_explicit_resolution_is_separate_readonly_and_filters_on_original(env):
    record = proposal(env); before = state_tables(env)
    result = hr.register(env.db, record, by='Operator')
    assert result == {'duplicate': False, 'sequence': 1}
    assert state_tables(env) == before
    assert hr.register(env.db, record, by='Operator') == {'duplicate': True, 'sequence': 1}
    after = list(env.db.conn().iterdump())
    view = presentation.snapshot(env.db, env.cfg, {}, AT)
    original = next(j for j in view['jobs'] if j['id'] == record['original']['job_id'])
    card = next(t for t in view['cards'] if t['job']['id'] == original['id'])
    assert original['status'] == 'failed' and original['history_resolution']['resolved']
    assert not original['dependency_satisfied'] and card['column'] == 'history'
    assert not overview.attention(view)['overview_attention']
    c, dispatch = client(env)
    for path in ('/', '/tasks', '/tasks?view=list', '/tasks/'+original['task_id'], '/jobs/'+original['id']):
        response = c.get(path, headers=HDR)
        assert response.status_code == 200, (path, response.text)
    detail = c.get('/jobs/'+original['id'], headers=HDR).text
    assert 'resolución documentada' in detail and 'El estado técnico original sigue siendo fallido' in detail
    assert 'pinned-report' in detail and '/jobs/'+record['successors'][0]['job_id'] in detail
    assert list(env.db.conn().iterdump()) == after
    assert not dispatch.wakes and not dispatch.launches and not env.herdr.prompts


def test_partial_keeps_original_blocked_and_remaining_visible(env):
    record = proposal(env, 'partial'); hr.register(env.db, record, by='Operator')
    data = presentation.snapshot(env.db, env.cfg, {}, AT)
    card = next(t for t in data['cards'] if t['job']['id'] == record['original']['job_id'])
    assert card['column'] == 'blocked'
    item = overview.attention(data)['overview_attention'][0]
    assert 'parcial' in item['reason'] and 'continuación' in item['next_step']
    c, _ = client(env)
    html = c.get('/jobs/'+record['original']['job_id'], headers=HDR).text
    assert 'Sigue pendiente' in html and record['remaining'][0] in html


def test_success_elsewhere_is_not_a_resolution(env):
    record = proposal(env)
    value = hr.project(env.db, record['original']['job_id'])
    assert value['state'] == 'unlinked' and not value['resolved']
    assert overview.attention(presentation.snapshot(env.db, env.cfg, {}, AT))['attention_counts']['issue'] == 1


@pytest.mark.parametrize('field', ['original', 'successor', 'identity'])
def test_changed_evidence_invalidates_projection_without_overwriting_annotation(env, field):
    record = proposal(env); hr.register(env.db, record, by='Operator')
    ref = record['original'] if field == 'original' else record['successors'][0]
    if field == 'identity':
        env.db.update_job(ref['job_id'], instructions='Changed request')
    else:
        stored = dict(env.db.job(ref['job_id'])); receipt = json.loads(stored['result_json'])
        receipt['data']['summary'] = 'Changed evidence'
        env.db.update_job(ref['job_id'], result_json=json.dumps(receipt))
    before = list(env.db.conn().iterdump())
    value = hr.project(env.db, record['original']['job_id'])
    assert value['state'] == 'stale' and not value['resolved'] and value['record'] is None
    assert list(env.db.conn().iterdump()) == before
    data = presentation.snapshot(env.db, env.cfg, {}, AT)
    assert overview.attention(data)['attention_counts']['issue'] == 1


@pytest.mark.parametrize('change', ['no_successor', 'pending_resolved', 'partial_empty', 'self', 'same_time', 'unsuccessful', 'bad_hash', 'bad_url', 'script_url', 'credentials', 'query'])
def test_invalid_proposals_have_no_effect(env, change):
    record = proposal(env)
    if change == 'no_successor': record['successors'] = []
    elif change == 'pending_resolved': record['remaining'] = ['Still incomplete']
    elif change == 'partial_empty': record['state'] = 'partial'
    elif change == 'self': record['successors'] = [record['original']]
    elif change == 'same_time': env.db.update_job(record['successors'][0]['job_id'], finished_at=1)
    elif change == 'unsuccessful': record['successors'] = [terminal(env, 'Failed successor', 'failed', 3)]
    elif change == 'bad_hash': record['original']['receipt_sha256'] = 'a'*64
    elif change == 'bad_url': record['evidence'][0]['url'] = 'http://example.test/'
    elif change == 'script_url': record['evidence'][0]['url'] = 'javascript:alert(1)'
    elif change == 'credentials': record['evidence'][0]['url'] = 'https://user:pass@example.test/'
    elif change == 'query': record['evidence'][0]['url'] = 'https://example.test/?token=private'
    before = list(env.db.conn().iterdump())
    with pytest.raises(hr.ResolutionError): hr.register(env.db, record, by='Operator')
    assert list(env.db.conn().iterdump()) == before


def test_revision_conflict_and_idempotency_preserve_history(env):
    record = proposal(env, 'partial'); hr.register(env.db, record, by='Operator')
    corrected = {**record, 'id': 'later-resolution', 'state': 'resolved', 'remaining': []}
    with pytest.raises(hr.ResolutionError): hr.register(env.db, corrected, by='Operator')
    corrected['expected_previous'] = record['id']
    hr.register(env.db, corrected, by='Operator')
    out = hr.project(env.db, record['original']['job_id'])
    assert out['resolved'] and out['history_count'] == 2
    assert len(hr._stored(env.db, record['original']['job_id'])) == 2
    with pytest.raises(hr.ResolutionError): hr.register(env.db, {**corrected, 'summary': 'different'}, by='Operator')


def test_corrupt_registry_is_visible_not_silently_resolved(env):
    record = proposal(env); hr.register(env.db, record, by='Operator')
    env.db.conn().execute('UPDATE settings SET value=? WHERE key LIKE ?', ('[]', hr.PREFIX+'%'))
    value = hr.project(env.db, record['original']['job_id'])
    assert value['state'] == 'stale' and not value['resolved']


def test_text_is_escaped_and_resolution_adds_no_acceptance_form(env):
    record = proposal(env); record['summary'] = '<script>document.bad=true</script>'
    hr.register(env.db, record, by='Operator')
    c, _ = client(env)
    text = c.get('/jobs/'+record['original']['job_id'], headers=HDR).text
    assert '&lt;script&gt;document.bad=true&lt;/script&gt;' in text and '<script>document.bad' not in text
    assert '/acceptance"' not in text


def test_remote_receipt_identity_and_integrity_are_rechecked(env):
    record = proposal(env)
    source = env.db.job(record['original']['job_id'])
    target = dict(mode='remote_machine', machine_id='vm', project_id='demo', agent_id='a1', thread_id='thread')
    identity = {k: target[k] for k in ('machine_id', 'project_id', 'agent_id', 'thread_id')}
    identity.update(task_id=source['task_id'], dispatch_id='dispatch')
    execution = dict(state='finished', turn_released=True, technical_status='failed', dispatch_id='dispatch',
                     receipt_sha256=record['original']['receipt_sha256'], finished_at=1)
    closure = dict(integrity=True, identity=identity, receipt_sha256=record['original']['receipt_sha256'],
                   technical_status='failed', receipt={'summary': 'Original failure'})
    env.db.update_job(source['id'], target_json=json.dumps(target), result_json=json.dumps({'execution':execution, 'remote_dispatch_id':'dispatch'}))
    manager = SimpleNamespace(_closures=lambda: SimpleNamespace(get=lambda *a, **k: closure))
    hr.register(env.db, record, by='Operator', manager=manager)
    assert hr.project(env.db, source['id'], manager=manager)['resolved']
    assert hr.project(env.db, source['id'])['state'] == 'stale'
    closure['acceptance'] = 'ACCEPTED'  # unrelated human decision does not alter documentary history
    assert hr.project(env.db, source['id'], manager=manager)['resolved']
    closure['integrity'] = False
    assert hr.project(env.db, source['id'], manager=manager)['state'] == 'stale'


def remote_case(env, state='resolved'):
    from test_remote_gui_parity import setup, received
    c, manager, transport, dispatch, queued = setup(env)
    original_call = transport.call
    def failure(machine, envelope, secret):
        response = original_call(machine, envelope, secret)
        if envelope['operation'] == 'results':
            response['result']['technical_status'] = 'failed'
        return response
    transport.call = failure
    manager.git_execution_test = lambda *args: 'git_authorized_work'
    remote = received(env, manager, queued)
    source = env.db.job(queued['primary_job_id'])
    successor = terminal(env, 'Corrección posterior comprobada', 'succeeded', source['finished_at'] + 1)
    record = dict(id='remote-history-annotation', original={'job_id': source['id'], 'receipt_sha256': remote['closure']['receipt_sha256']},
                  successors=[successor], state=state, summary='El fallo de instalación quedó resuelto en el trabajo posterior.',
                  resolved_scope='Instalación y lectura comprobadas, sin cambiar el fallo original.',
                  remaining=[] if state == 'resolved' else ['Falta completar la migración; continuación ya encargada.'],
                  evidence=[dict(label='Informe de la corrección', url='https://example.test/report', sha256='d'*64)], expected_previous=None)
    hr.register(env.db, record, by='Operador de pruebas', manager=manager)
    return c, manager, transport, dispatch, queued, remote, record


@pytest.mark.parametrize('state', ['resolved', 'partial'])
def test_remote_gui_same_resolution_as_board_detail_and_attention_no_effects(env, state):
    c, manager, transport, dispatch, queued, remote, record = remote_case(env, state)
    before = list(env.db.conn().iterdump())
    closure_before = copy.deepcopy(manager._closures().get(remote['id']))
    calls, wakes = len(transport.calls), dispatch.wakes
    for path in ('/', '/tasks', '/tasks?view=list', '/evidence', '/machines/vm/jobs', '/jobs/'+queued['primary_job_id']):
        response = c.get(path, headers=HDR)
        assert response.status_code == 200
        if path != '/':
            assert hr.LABELS[state] in response.text
    page = c.get('/machines/vm/jobs', headers=HDR).text
    assert 'El estado técnico original sigue siendo fallido' in page
    assert 'Pendiente de aceptación' in page and 'Puede desbloquear dependencias:</strong> no' in page
    assert 'Fallo técnico' in page and ('Sigue pendiente' in page) == (state == 'partial')
    data = presentation.snapshot(env.db, env.cfg, {}, AT, manager.list_machines(), manager)
    attention = overview.attention(data, [(manager.get_machine('vm'), manager.list_jobs('vm'))])
    assert attention['attention_counts']['issue'] == (0 if state == 'resolved' else 1)
    assert manager._closures().get(remote['id']) == closure_before
    assert list(env.db.conn().iterdump()) == before and len(transport.calls) == calls and dispatch.wakes == wakes
    assert not dispatch.launches and not env.herdr.prompts


def test_operator_batch_preview_and_error_are_atomic(env):
    record = proposal(env, 'partial')
    corrected = {**record, 'id': 'resolved-second', 'state': 'resolved', 'remaining': [], 'expected_previous': record['id']}
    before = list(env.db.conn().iterdump())
    assert len(hr.register_batch(env.db, [record, corrected], by='Operator')) == 2
    assert list(env.db.conn().iterdump()) == before
    with pytest.raises(hr.ResolutionError):
        hr.register_batch(env.db, [record, {**corrected, 'expected_previous': 'wrong'}], by='Operator', apply=True)
    assert list(env.db.conn().iterdump()) == before
    assert len(hr.register_batch(env.db, [record, corrected], by='Operator', apply=True)) == 2
    assert hr.project(env.db, record['original']['job_id'])['resolved']


@pytest.mark.parametrize('state', ['resolved', 'partial'])
def test_local_failure_with_remote_successor_has_same_history_on_details(env, state):
    from test_remote_gui_parity import setup, received
    record = proposal(env, state)
    c, manager, transport, dispatch, queued = setup(env)
    manager.git_execution_test = lambda *args: 'git_authorized_work'
    remote = received(env, manager, queued)
    successor = env.db.job(queued['primary_job_id'])
    assert successor['status'] == 'succeeded'
    record['successors'] = [{'job_id': successor['id'], 'receipt_sha256': remote['closure']['receipt_sha256']}]
    hr.register(env.db, record, by='Operator', manager=manager)
    original = env.db.job(record['original']['job_id'])
    before, calls, wakes = list(env.db.conn().iterdump()), len(transport.calls), dispatch.wakes
    closure_before = copy.deepcopy(manager._closures().get(remote['id']))
    for path in ('/tasks', '/tasks?view=list', '/jobs/'+original['id'], '/tasks/'+original['task_id'], '/evidence'):
        response = c.get(path, headers=HDR)
        assert response.status_code == 200
        assert hr.LABELS[state] in response.text, path
        assert hr.LABELS['stale'] not in response.text, path
    home = c.get('/', headers=HDR).text
    assert ('corrección parcial' in home) == (state == 'partial')
    assert list(env.db.conn().iterdump()) == before
    assert manager._closures().get(remote['id']) == closure_before
    assert len(transport.calls) == calls and dispatch.wakes == wakes
    assert not dispatch.launches and not env.herdr.prompts
