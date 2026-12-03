"""Opt-in acceptance: durable human decisions, stale evidence and dispatch boundaries.

All executions/providers in this suite are inert fixtures. No actual model, agent,
operator acceptance, deployment or external files are claimed by these tests.
"""
import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from orchestrator import local_acceptance as acceptance, scheduling
from orchestrator.db import DB, SCHEMA_VERSION
from orchestrator.scheduling import Scheduler
from orchestrator.timing import Spec
from test_orchestrator import env  # noqa: F401
from test_scheduling import HDR, _client, _d, _fields, rev


def new(db, *, required=True, deps=(), key='parent', task_id=None):
    with db.tx() as c:
        tid = task_id or db.create_task(c, project_id='demo', origin='adhoc', created_by='operator',
            rev=rev(acceptance_required=required, depends_on=list(deps)))
        jid, _ = db.create_job(dedup_key=key, project_id='demo', agent_id='a1', title='tarea',
            instructions='haz algo', criteria=['c1'], created_by='operator', task_id=tid,
            task_revision=db.task(tid)['revision'], c=c)
    return jid


def success(db, jid):
    job = db.job(jid)
    receipt = {'ok': True, 'sha256': 'a' * 64, 'data': {'job_id': jid, 'nonce': job['nonce'],
        'status': 'completed', 'summary': 'resultado conservado',
        'criteria': [{'id': 1, 'met': True, 'evidence': 'artefacto y prueba comprobables'}]}}
    with db.tx() as c:
        db.set_intent(jid, 'send_prompt', 'done', {'terminal_id': 't1', 'conversation': {'id': 'c1'}}, c)
        db.update_job(jid, c, status='succeeded', result_json=json.dumps(receipt),
                      sent_at=1, finished_at=2, output_text='salida final', output_at=2, attempts=1)
        db.release(jid, c)


def decide(db, jid, *, choice='accepted', key='decision-0000000001', state=None, note='He comprobado el artefacto y la prueba.', checked=None):
    state = state or acceptance.view(db, jid)
    return acceptance.decide(db, jid, decision_id=key, fingerprint=state['fingerprint'],
        expected_sequence=state['sequence'], choice=choice,
        checked_criteria=([1] if choice == 'accepted' else []) if checked is None else checked,
        note=note, by='ok@example.com')


def test_opt_in_blocks_dependent_without_holding_resources(env):
    parent = new(env.db); success(env.db, parent)
    child = new(env.db, required=False, deps=[env.db.job(parent)['task_id']], key='child')
    assert env.db.reserve_next() is None
    assert not env.db.reservations()
    assert acceptance.view(env.db, parent)['state'] == 'pending'
    assert env.db.job(parent)['status'] == 'succeeded'
    decide(env.db, parent)
    assert env.db.reserve_next() == child
    assert env.db.job(parent)['status'] == 'succeeded'


def test_plain_legacy_jobs_keep_technical_completion_rule(env):
    parent = new(env.db, required=False); env.db.update_job(parent, status='succeeded')
    child = new(env.db, required=False, deps=[env.db.job(parent)['task_id']], key='child')
    assert env.db.reserve_next() == child
    with pytest.raises(acceptance.AcceptanceError, match='no solicitó'):
        decide(env.db, parent)


def test_required_flag_is_explicit_and_local(env):
    for bad in (1, 'true', 'false', None):
        with pytest.raises(ValueError):
            new(env.db, required=bad)
    with env.db.tx() as c, pytest.raises(ValueError, match='Herdr locales'):
        env.db.create_task(c, project_id='demo', origin='adhoc', created_by='u',
            rev=rev(acceptance_required=True, target={'mode': 'control'}))


@pytest.mark.parametrize('field,value', [
    ('output_text', 'otra salida'), ('result_json', '{}'), ('instructions', 'alcance cambiado'),
    ('criteria_json', '["otro criterio"]'), ('target_json', '{"mode":"pinned","terminal_id":"otra"}'),
    ('status', 'failed'), ('nonce', 'otro'), ('output_at', 5),
    ('target_json', '{"mode":"control"}'), ('target_json', '{"mode":"unknown"}'),
])
def test_changed_retained_evidence_invalidates_without_rewriting_history(env, field, value):
    jid = new(env.db); success(env.db, jid); decide(env.db, jid)
    env.db.update_job(jid, **{field: value})
    assert not env.db.dependency_succeeded(env.db.job(jid))
    assert acceptance.view(env.db, jid)['state'] in ('stale', 'unknown', 'unavailable')
    assert len(acceptance.view(env.db, jid)['history']) == 1


def test_changed_send_identity_invalidates_acceptance(env):
    jid = new(env.db); success(env.db, jid); decide(env.db, jid)
    env.db.set_intent(jid, 'send_prompt', 'done', {'terminal_id': 'other'})
    assert not env.db.dependency_succeeded(env.db.job(jid))


def test_stale_tab_cannot_accept_new_evidence_or_overwrite_new_decision(env):
    jid = new(env.db); success(env.db, jid); old = acceptance.view(env.db, jid)
    decide(env.db, jid, choice='rejected', key='rejected-decision-1')
    with pytest.raises(acceptance.AcceptanceError, match='Cambió'):
        decide(env.db, jid, state=old)
    fresh = acceptance.view(env.db, jid)
    env.db.update_job(jid, output_text='changed')
    with pytest.raises(acceptance.AcceptanceError, match='Cambió'):
        decide(env.db, jid, state=fresh)


def test_duplicate_is_idempotent_but_cannot_reassert_after_revocation(env):
    jid = new(env.db); success(env.db, jid); first = acceptance.view(env.db, jid)
    assert not decide(env.db, jid, state=first)['duplicate']
    decide(env.db, jid, choice='revoked', key='revoke-decision-0001')
    assert decide(env.db, jid, state=first)['duplicate']
    assert acceptance.view(env.db, jid)['state'] == 'revoked'
    with pytest.raises(acceptance.AcceptanceError, match='otra decisión'):
        decide(env.db, jid, key='decision-0000000001', choice='rejected')
    assert len(acceptance.view(env.db, jid)['history']) == 2


def test_all_criteria_and_human_note_required_no_secret_retention(env):
    jid = new(env.db); success(env.db, jid)
    for checked in ([], [1, 1], [2], [True]):
        with pytest.raises(acceptance.AcceptanceError):
            decide(env.db, jid, checked=checked)
    for note in ('', '   ', 'password=do-not-save', 'x' * 2001):
        with pytest.raises(acceptance.AcceptanceError):
            decide(env.db, jid, note=note)
    assert not acceptance.view(env.db, jid)['history']


@pytest.mark.parametrize('change', ['failed', 'unbound', 'missing_evidence', 'duplicate_criterion', 'missing_send'])
def test_non_success_or_incomplete_unbound_receipt_never_accepts(env, change):
    jid = new(env.db); success(env.db, jid)
    result = json.loads(env.db.job(jid)['result_json'])
    if change == 'failed': env.db.update_job(jid, status='failed')
    if change == 'unbound': result['data']['nonce'] = 'different'
    if change == 'missing_evidence': result['data']['criteria'][0]['evidence'] = ''
    if change == 'duplicate_criterion': result['data']['criteria'] *= 2
    if change == 'missing_send': env.db.set_intent(jid, 'send_prompt', 'planned')
    env.db.update_job(jid, result_json=json.dumps(result))
    assert not acceptance.view(env.db, jid)['can_accept']
    with pytest.raises(acceptance.AcceptanceError, match='Falta éxito'):
        decide(env.db, jid)


def test_restart_keeps_acceptance_but_new_occurrence_needs_own_decision(env):
    first = new(env.db); success(env.db, first); decide(env.db, first)
    other = DB(env.db.path)
    assert other.dependency_succeeded(other.job(first))
    second = new(other, task_id=other.job(first)['task_id'], key='next-run')
    success(other, second)
    child = new(other, required=False, deps=[other.job(first)['task_id']], key='child')
    assert other.reserve_next() is None
    decide(other, second, key='second-run-decision1')
    assert other.reserve_next() == child


def test_scope_edit_keeps_historical_acceptance_but_does_not_satisfy_new_scope(env):
    jid = new(env.db); success(env.db, jid); decide(env.db, jid)
    with env.db.tx() as c:
        env.db.revise_task(c, env.db.job(jid)['task_id'], rev(acceptance_required=True, instructions='new scope'), 'u')
    assert acceptance.view(env.db, jid)['state'] == 'accepted'
    assert not env.db.dependency_succeeded(env.db.job(jid))


def test_acceptance_and_rejection_race_has_one_winner(env):
    jid = new(env.db); success(env.db, jid); state = acceptance.view(env.db, jid)
    def act(choice):
        try:
            return decide(env.db, jid, state=state, choice=choice, key='concurrent-' + choice + '-key')['sequence']
        except acceptance.AcceptanceError:
            return None
    with ThreadPoolExecutor(max_workers=2) as ex:
        results = list(ex.map(act, ['accepted', 'rejected']))
    assert sum(r is not None for r in results) == 1
    assert len(acceptance.view(env.db, jid)['history']) == 1


def test_revoke_after_reserve_defers_before_any_local_send_and_keeps_same_job(env):
    parent = new(env.db); success(env.db, parent); decide(env.db, parent)
    child = new(env.db, required=False, deps=[env.db.job(parent)['task_id']], key='child')
    assert env.db.reserve_next() == child
    env.herdr.agents['orq-a1-demo'] = {'name': 'orq-a1-demo', 'agent_status': 'idle', 'pane_id': 'p', 'terminal_id': 't'}
    decide(env.db, parent, choice='revoked', key='revoke-after-reserve')
    assert env.engine.n_send({'job_id': child})['route'] == 'defer_dependencies'
    assert env.db.job(child)['status'] == 'queued'
    assert env.db.intent(child, 'send_prompt')['state'] == 'planned'
    assert env.db.job(child)['attempts'] == 0 and env.herdr.prompts == []
    assert not env.db.reservations()
    decide(env.db, parent, key='reaccept-decision-01')
    assert env.db.reserve_next(exclude_job_ids=(child,)) is None
    assert env.db.reserve_next() == child


def test_already_attempted_child_never_requeued_or_resent_by_revocation(env):
    parent = new(env.db); success(env.db, parent); decide(env.db, parent)
    child = new(env.db, required=False, deps=[env.db.job(parent)['task_id']], key='child')
    env.db.reserve_next(); env.db.set_intent(child, 'send_prompt', 'in_flight')
    env.db.update_job(child, status='sending', attempts=1)
    decide(env.db, parent, choice='revoked', key='revoke-in-flight-001')
    assert env.db.defer_unaccepted_dependencies(child) is False
    assert env.db.job(child)['status'] == 'sending'
    assert env.db.job(child)['attempts'] == 1


def test_web_creation_acceptance_csrf_authorization_and_double_submit(env):
    client, _ = _client(env, 100)
    page = client.get('/jobs/new', headers=HDR)
    hidden = dict(re.findall(r'name="(csrf|request_key)" value="([^"]+)"', page.text))
    response = client.post('/jobs', headers=HDR, data={**hidden, 'project':'demo','agent':'a1','title':'tarea',
        'instructions':'haz algo','criteria':'c1','acceptance_required':'1'}, follow_redirects=False)
    jid = response.headers['location'].split('/')[-1]
    success(env.db, jid)
    page = client.get('/jobs/' + jid, headers=HDR)
    assert 'Pendiente de aceptación humana' in page.text
    assert 'data-acceptance-state="pending"' in page.text
    form = re.search(r'<form method="post" action="/jobs/[^/]+/acceptance".*?</form>', page.text, re.S).group()
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
    fields.update(checked_criteria=['1'], note='Comprobé prueba y resultado')
    path = f'/jobs/{jid}/acceptance'
    assert client.post(path, headers=HDR, data={**fields, 'csrf':'bad'}).status_code == 403
    assert client.post(path, headers={**HDR,'tailscale-user-login':'not-authorized'}, data=fields).status_code == 403
    assert client.post(path, headers=HDR, data=fields, follow_redirects=False).status_code == 303
    assert client.post(path, headers=HDR, data=fields, follow_redirects=False).status_code == 303
    assert acceptance.view(env.db, jid)['state'] == 'accepted'
    assert len(acceptance.view(env.db, jid)['history']) == 1
    assert 'Aceptación humana vigente' in client.get('/jobs/' + jid, headers=HDR).text


def test_schedule_form_round_trip_and_each_occurrence_preserve_opt_in(env):
    client, _ = _client(env, 100)
    form = client.get('/schedules/new', headers=HDR)
    _, pairs = _fields(form.text)
    f = {**dict(pairs), 'project':'demo','agent':'a1','title':'gated','objective':'obj',
         'instructions':'haz algo','criteria':'c1','acceptance_required':'1','target_mode':'managed',
         'kind':'interval','interval_n':'5','interval_unit':'min','start':'2030-01-01T00:00','tz':'UTC'}
    preview = client.post('/schedules/preview', headers=HDR, data=f)
    assert preview.status_code == 200, preview.text
    assert 'Obligatoria por ejecución' in preview.text
    path, pairs = _fields(preview.text)
    assert dict(pairs)['acceptance_required'] == '1'
    back = client.post('/schedules/form', headers=HDR, data=_d(pairs))
    assert 'name="acceptance_required" value="1" checked' in back.text
    response = client.post(path, headers=HDR, data={**_d(pairs),'activate':'1'}, follow_redirects=False)
    sid = response.headers['location'].split('/')[-1]
    s = env.db.one('SELECT * FROM schedules WHERE id=?', (sid,))
    Scheduler(env.db).tick(s['next_fire_utc'])
    job = env.db.jobs()[0]
    assert acceptance.view(env.db, job)['required']
    edit = client.get(f'/schedules/{sid}/edit', headers=HDR)
    assert 'name="acceptance_required" value="1" checked' in edit.text


def test_migration_from_v3_defaults_every_existing_revision_to_opt_out(tmp_path):
    # Construct the genuine pre-v4 layout, rather than relabelling an already-v4 DB.
    db = DB(tmp_path/'state.sqlite')
    jid = new(db, required=False); success(db, jid)
    db.conn().execute('DROP TABLE local_acceptance_decisions')
    db.conn().execute('ALTER TABLE task_revisions DROP COLUMN acceptance_required')
    db.conn().execute('PRAGMA user_version=3')
    db.conn().close()
    upgraded = DB(tmp_path/'state.sqlite')
    assert upgraded.one('PRAGMA user_version')[0] == SCHEMA_VERSION
    assert upgraded.task_revision(upgraded.job(jid)['task_id'])['acceptance_required'] == 0
    assert upgraded.dependency_succeeded(upgraded.job(jid))
    backup = list((tmp_path/'backups').glob('app-v3-*.sqlite'))
    assert len(backup) == 1
    with sqlite3.connect(backup[0]) as c:
        assert c.execute('PRAGMA user_version').fetchone()[0] == 3
        assert c.execute('SELECT status FROM jobs WHERE id=?',(jid,)).fetchone()[0] == 'succeeded'


def test_new_opt_in_revision_does_not_reuse_old_technical_success(env):
    jid = new(env.db, required=False); success(env.db, jid)
    with env.db.tx() as c:
        env.db.revise_task(c, env.db.job(jid)['task_id'], rev(acceptance_required=True), 'u')
    assert acceptance.view(env.db, jid)['state'] == 'not_required'  # no retroactive rewrite
    assert not env.db.dependency_succeeded(env.db.job(jid))


def test_revoke_between_remote_reservation_and_dispatch_prevents_remote_effect(env, manager):
    from test_remote_queue_manager import bound
    from test_remote_machines import job_payload
    bound(manager, env)
    parent = new(env.db); success(env.db, parent); decide(env.db, parent)
    child = manager.enqueue('machine', job_payload(), 'local-dep-remote-01', 'owner')['primary_job_id']
    with env.db.tx() as c:
        revision = scheduling.rev_dict(env.db.task_revision(env.db.job(child)['task_id']))
        revision['depends_on'] = [env.db.job(parent)['task_id']]
        n = env.db.revise_task(c, env.db.job(child)['task_id'], revision, 'owner')
        env.db.update_job(child, c, task_revision=n)
    assert env.db.reserve_next() == child
    decide(env.db, parent, choice='revoked', key='revoke-remote-00001')
    manager.dispatch_queued(child)
    assert env.db.job(child)['status'] == 'queued'
    assert env.db.job(child)['attempts'] == 0
    assert not [call for call in manager.transport.calls if call['operation'] == 'dispatch']
    assert not env.db.reservations()


def test_revoke_during_control_preparation_prevents_publish_at_durable_boundary(env, channel):
    from test_control_delivery import job, remote_tip
    from orchestrator.control_delivery import GitPublisher, deliver
    parent = new(env.db); success(env.db, parent); decide(env.db, parent)
    child = job(channel)
    with env.db.tx() as c:
        revision = scheduling.rev_dict(env.db.task_revision(env.db.job(child)['task_id']))
        revision['depends_on'] = [env.db.job(parent)['task_id']]
        n = env.db.revise_task(c, env.db.job(child)['task_id'], revision, 'owner')
        env.db.update_job(child, c, task_revision=n)
    assert env.db.reserve_next() == child
    tip = remote_tip(channel)
    class RacingPublisher(GitPublisher):
        def build(self, *args, **kwargs):
            result = super().build(*args, **kwargs)
            decide(env.db, parent, choice='revoked', key='revoke-control-0001')
            return result
    deliver(env.db, channel.project, child, publisher_factory=RacingPublisher)
    assert env.db.job(child)['status'] == 'queued' and env.db.job(child)['attempts'] == 0
    assert env.db.intent(child, 'send_prompt')['state'] == 'planned'
    assert remote_tip(channel) == tip
    assert not env.db.reservations()


def test_deferred_graph_can_be_restarted_without_new_job_or_duplicate_send(env):
    parent = new(env.db); success(env.db, parent); decide(env.db, parent)
    child = new(env.db, required=False, deps=[env.db.job(parent)['task_id']], key='child')
    assert env.db.reserve_next() == child
    decide(env.db, parent, choice='revoked', key='revoke-graph-000001')
    assert env.engine.run(child, 'new')[0] == 'done'
    assert env.db.job(child)['status'] == 'queued' and env.herdr.prompts == []
    assert not env.engine.state(child).next
    decide(env.db, parent, key='reaccept-graph-00001')
    assert env.db.reserve_next() == child
    from test_orchestrator import write_result
    def finish(name, prompt):
        write_result(env, child, met=(True,))
        env.herdr.agents[name]['agent_status'] = 'idle'
    env.herdr.on_prompt = finish
    assert env.engine.run(child, 'new')[0] == 'done'
    assert env.db.job(child)['status'] == 'succeeded'
    assert len(env.herdr.prompts) == 1


from test_remote_machines import manager  # noqa: E402,F401
from test_control_delivery import channel  # noqa: E402,F401


def test_board_and_list_show_real_pending_acceptance_not_ready_by_succeeded(env):
    from orchestrator import presentation
    parent = new(env.db); success(env.db, parent)
    child = new(env.db, required=False, deps=[env.db.job(parent)['task_id']], key='child')
    def cards(): return {t['id']:t for t in presentation.snapshot(env.db,env.cfg,{},100)['cards']}
    before = cards()
    assert before[env.db.job(parent)['task_id']]['column'] == 'review'
    assert before[env.db.job(child)['task_id']]['column'] == 'pending'
    client,_ = _client(env,100)
    for url in ('/tasks?view=board','/tasks?view=list'):
        text=client.get(url,headers=HDR).text
        assert 'Pendiente de aceptación humana' in text
    decide(env.db,parent)
    after=cards()
    assert after[env.db.job(parent)['task_id']]['column'] == 'done'
    assert after[env.db.job(child)['task_id']]['column'] == 'ready'
    env.db.update_job(parent,output_text='changed')
    again=cards()
    assert again[env.db.job(parent)['task_id']]['column'] == 'review'
    assert again[env.db.job(child)['task_id']]['column'] == 'pending'
