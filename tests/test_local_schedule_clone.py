"""Local clone contract, real HTTP/SQLite and inert Herdr/dispatcher only."""
from concurrent.futures import ThreadPoolExecutor
import json
import re
from urllib.parse import parse_qs, urlparse

import pytest

from orchestrator import scheduling
from orchestrator.db import DB
from orchestrator.timing import Spec
from test_orchestrator import env  # noqa: F401
from test_scheduling import TZ, mk, rev, sched, _fields, _d, _pinned
from test_workspace import client, job, AT, HDR
from test_local_acceptance import success, decide


def source(env, kind='interval', **values):
    kwargs = {'interval_s': 3600} if kind == 'interval' else {'times': ('09:30', '17:00'), 'weekdays': (0, 4)} if kind == 'daily' else {}
    return mk(env, Spec(kind, TZ, AT + 3600, **kwargs), AT,
              title='Original <safe>', objective='Goal', instructions='First\nSecond',
              criteria=['Evidence one', 'Evidence two'], priority=3, **values)


def opened(c, sid):
    first = c.get(f'/schedules/{sid}/clone', headers=HDR, follow_redirects=False)
    assert first.status_code == 303
    url = first.headers['location']
    page = c.get(url, headers=HDR)
    assert page.status_code == 200
    return url, page, _d(_fields(page.text)[1])


def previewed(c, fields):
    page = c.post('/schedules/preview', data=fields, headers=HDR)
    assert page.status_code == 200, page.text
    action, fields = _fields(page.text)
    return page, action, _d(fields)


def snapshot(env, sid):
    s = sched(env, sid)
    return {key: [dict(row) for row in env.db.rows(sql, args)] for key, sql, args in [
        ('schedule', 'SELECT * FROM schedules WHERE id=?', (sid,)),
        ('task', 'SELECT * FROM tasks WHERE id=?', (s['task_id'],)),
        ('task_revisions', 'SELECT * FROM task_revisions WHERE task_id=?', (s['task_id'],)),
        ('schedule_revisions', 'SELECT * FROM schedule_revisions WHERE schedule_id=?', (sid,)),
        ('events', 'SELECT * FROM events WHERE schedule_id=?', (sid,)),
        *[(table, f'SELECT * FROM {table}', ()) for table in
          ('occurrences', 'jobs', 'intents', 'reservations', 'local_acceptance_decisions')]]}


def assert_inert(env, dispatcher):
    assert not dispatcher.wakes and not dispatcher.launches
    assert not env.herdr.prompts and not env.herdr.created


@pytest.mark.parametrize('kind', ['once', 'interval', 'daily'])
def test_clone_get_preview_return_cancel_are_readonly_and_preserve_contract(env, kind):
    dependency = job(env, 'dependency', status='failed')
    sid = source(env, kind, depends_on=[dependency['task_id']], acceptance_required=True)
    c, dispatcher = client(env)
    before = list(env.db.conn().iterdump())
    url, page, fields = opened(c, sid)
    key = parse_qs(urlparse(url).query)['request_key'][0]
    assert fields['request_key'] == [key]
    assert fields['clone_sid'] == [sid] and 'sid' not in fields
    assert fields['acceptance_required'] == ['1']
    assert fields['depends_on'] == [dependency['task_id']]
    assert f'data-draft="clone:{sid}:{key}"' in page.text
    assert f'/schedules/{sid}/clone' in c.get('/schedules', headers=HDR).text
    assert f'/schedules/{sid}/clone' in c.get(f'/schedules/{sid}', headers=HDR).text
    assert _d(_fields(c.get(url, headers=HDR).text)[1])['request_key'] == [key]
    preview, action, confirmed = previewed(c, fields)
    assert action == f'/schedules/{sid}/clone'
    assert 'Guardar copia pausada' in preview.text and 'Guardar y activar' not in preview.text
    assert 'Original &lt;safe&gt;' in preview.text and 'First\nSecond' in preview.text
    assert 'Cancelar copia' in preview.text
    returned = c.post('/schedules/form', data=confirmed, headers=HDR)
    assert returned.status_code == 200 and 'data-server-values="1"' in returned.text
    returned_fields = _d(_fields(returned.text)[1])
    for key in ('request_key', 'clone_sid', 'base_revision', 'title', 'instructions', 'criteria', 'depends_on',
                'acceptance_required', 'kind', 'tz', 'weekdays', 'priority', 'start', 'run_at', 'times'):
        assert returned_fields.get(key) == fields.get(key), key
    assert c.get(f'/schedules/{sid}', headers=HDR).status_code == 200  # Cancel is navigation only.
    assert list(env.db.conn().iterdump()) == before
    assert_inert(env, dispatcher)


def test_clone_new_ids_paused_no_history_copied_original_and_acceptance_unchanged(env):
    dependency = job(env, 'dependency', status='failed')
    sid = source(env, depends_on=[dependency['task_id']], acceptance_required=True)
    scheduling.Scheduler(env.db).tick(AT + 3600)
    original_job = env.db.one('SELECT job_id FROM occurrences WHERE schedule_id=?', (sid,))['job_id']
    # Retain a real acceptance decision in the synthetic DB, not just its required flag.
    success(env.db, original_job)
    receipt = json.loads(env.db.job(original_job)["result_json"])
    receipt["data"]["criteria"].append({"id": 2, "met": True, "evidence": "Second verified criterion"})
    env.db.update_job(original_job, result_json=json.dumps(receipt))
    decide(env.db, original_job, checked=[1, 2])
    before = snapshot(env, sid)
    c, dispatcher = client(env)
    url, page, fields = opened(c, sid)
    _, action, confirmed = previewed(c, fields)
    saved = c.post(action, data={**confirmed, 'activate': '1'}, headers=HDR, follow_redirects=False)
    assert saved.status_code == 303
    clone_id = saved.headers['location'].split('/')[-1]
    clone = sched(env, clone_id)
    assert clone_id != sid and clone['task_id'] != sched(env, sid)['task_id']
    assert clone['state'] == 'paused' and clone['revision'] == 1 and clone['last_fire_utc'] is None
    assert env.db.task(clone['task_id'])['revision'] == 1
    clone_rev = scheduling.rev_dict(env.db.task_revision(clone['task_id']))
    assert clone_rev == scheduling.rev_dict(env.db.task_revision(sched(env, sid)['task_id']))
    assert clone['spec_json'] == sched(env, sid)['spec_json']
    assert clone['task_id'] not in clone_rev['depends_on']
    assert snapshot(env, sid) == before
    assert len(env.db.rows('SELECT * FROM local_acceptance_decisions')) == 1
    assert not env.db.rows('SELECT * FROM occurrences WHERE schedule_id=?', (clone_id,))
    assert not env.db.rows('SELECT * FROM jobs WHERE task_id=?', (clone['task_id'],))
    assert env.db.one("SELECT count(*) n FROM events WHERE schedule_id=? AND kind='cloned'", (clone_id,))['n'] == 1
    # Replay is idempotent after source revisions change and also through the generic create URL.
    scheduling.edit(env.db, sid, expected_revision='1.1', rev=rev(title='Changed source'),
                    spec=Spec.from_json(clone['spec_json']), by='qa', at=AT)
    for endpoint in (action, '/schedules'):
        replay = c.post(endpoint, data={**confirmed, 'activate': '1'}, headers=HDR, follow_redirects=False)
        assert replay.status_code == 303 and replay.headers['location'] == f'/schedules/{clone_id}?dup=1'
    revisit = c.get(url, headers=HDR, follow_redirects=False)
    assert revisit.headers['location'] == f'/schedules/{clone_id}?dup=1'
    assert env.db.one('SELECT count(*) n FROM schedules')['n'] == 2
    scheduling.Scheduler(env.db).tick(AT + 7200)
    assert not env.db.rows('SELECT * FROM occurrences WHERE schedule_id=?', (clone_id,))
    assert_inert(env, dispatcher)


def test_clone_can_edit_copy_then_edit_new_schedule_without_touching_source(env):
    sid = source(env)
    c, dispatcher = client(env)
    _, _, fields = opened(c, sid)
    _, action, confirmed = previewed(c, {**fields, 'title': 'Independent title', 'instructions': 'Edited copy'})
    before = snapshot(env, sid)
    saved = c.post(action, data=confirmed, headers=HDR, follow_redirects=False)
    clone_id = saved.headers['location'].split('/')[-1]
    clone = sched(env, clone_id)
    assert env.db.task_revision(clone['task_id'])['instructions'] == 'Edited copy'
    assert snapshot(env, sid) == before
    own = clone['task_id']
    editor = c.get(f'/schedules/{clone_id}/edit', headers=HDR)
    options = re.search(r'<select name="depends_on"[^>]*>(.*?)</select>', editor.text, re.S)[1]
    assert own not in options
    _, edit_action, edit_fields = previewed(c, {**_d(_fields(editor.text)[1]), 'title': 'Edited again'})
    assert c.post(edit_action, data=edit_fields, headers=HDR, follow_redirects=False).status_code == 303
    assert sched(env, clone_id)['state'] == 'paused'
    assert snapshot(env, sid) == before


def test_unknown_dependency_and_invalid_fields_preserved_without_write(env):
    sid = source(env)
    c, dispatcher = client(env)
    _, _, fields = opened(c, sid)
    before = list(env.db.conn().iterdump())
    bad = c.post('/schedules/preview', data={**fields, 'depends_on': 't0123456789', 'tz': 'Invalid/Zone'}, headers=HDR)
    assert bad.status_code == 400 and 'Dependencia desconocida' in bad.text
    error_fields = _d(_fields(bad.text)[1])
    assert error_fields['depends_on'] == ['t0123456789']
    assert error_fields['request_key'] == fields['request_key'] and error_fields['clone_sid'] == [sid]
    assert list(env.db.conn().iterdump()) == before
    assert_inert(env, dispatcher)


def test_source_task_can_be_dependency_but_clone_never_its_own_dependency(env):
    sid = source(env)
    source_task = sched(env, sid)['task_id']
    c, _ = client(env)
    _, _, fields = opened(c, sid)
    _, action, confirmed = previewed(c, {**fields, 'depends_on': source_task})
    response = c.post(action, data=confirmed, headers=HDR, follow_redirects=False)
    clone = sched(env, response.headers['location'].split('/')[-1])
    assert json.loads(env.db.task_revision(clone['task_id'])['depends_on_json']) == [source_task]
    assert clone['task_id'] != source_task


def test_pinned_clone_keeps_exact_identity_without_recapture_or_herdr_start(env, monkeypatch):
    pinned = _pinned(env)
    sid = source(env, target=pinned)
    c, dispatcher = client(env)
    def forbidden(*args, **kwargs):
        raise AssertionError('Keeping a pinned destination must not query or start Herdr')
    monkeypatch.setattr(env.herdr, 'agent_get', forbidden)
    _, page, fields = opened(c, sid)
    assert fields['target_mode'] == ['keep']
    _, action, confirmed = previewed(c, fields)
    response = c.post(action, data=confirmed, headers=HDR, follow_redirects=False)
    clone = sched(env, response.headers['location'].split('/')[-1])
    assert json.loads(env.db.task_revision(clone['task_id'])['target_json']) == pinned
    assert_inert(env, dispatcher)


def test_changed_source_rejected_at_preview_back_save_and_inside_transaction(env, monkeypatch):
    sid = source(env)
    c, _ = client(env)
    _, _, fields = opened(c, sid)
    _, action, confirmed = previewed(c, fields)
    spec = Spec.from_json(sched(env, sid)['spec_json'])
    real_create = scheduling.create
    def race(*args, **kwargs):
        scheduling.edit(env.db, sid, expected_revision='1.1', rev=rev(title='New source'), spec=spec, by='qa', at=AT)
        return real_create(*args, **kwargs)
    monkeypatch.setattr(scheduling, 'create', race)
    response = c.post(action, data=confirmed, headers=HDR)
    assert response.status_code == 409 and 'No se ha guardado nada' in response.text
    assert env.db.one('SELECT count(*) n FROM schedules')['n'] == 1
    before = list(env.db.conn().iterdump())
    for endpoint, data in (('/schedules/preview', fields), ('/schedules/form', confirmed), (action, confirmed)):
        rejected = c.post(endpoint, data=data, headers=HDR)
        assert rejected.status_code == 409 and 'Original &lt;safe&gt;' in rejected.text
        assert _d(_fields(rejected.text)[1])['request_key'] == fields['request_key']
    assert list(env.db.conn().iterdump()) == before


@pytest.mark.parametrize('active', [True, False])
def test_parallel_replay_is_one_paused_copy_even_if_activation_requested(env, active):
    sid = source(env, activate=active)
    row = sched(env, sid)
    spec = Spec.from_json(row['spec_json'])
    source_rev = scheduling.rev_dict(env.db.task_revision(row['task_id']))
    before = snapshot(env, sid)
    def save(_):
        return scheduling.create(DB(env.db.path), create_key=f'clone:{sid}:parallel-key-123456',
            project_id='demo', rev=source_rev, spec=spec, activate=True, by='qa', at=AT, clone_from=(sid, '1.1'))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(save, range(4)))
    assert len({item[0] for item in results}) == 1 and sum(item[1] for item in results) == 1
    assert sched(env, results[0][0])['state'] == 'paused'
    assert snapshot(env, sid) == before


def test_remote_clone_uses_existing_remote_route_and_rejects_local_posts(env):
    sid = source(env, target={'mode': 'remote_machine', 'machine_id': 'linux'})
    c, _ = client(env)
    before = list(env.db.conn().iterdump())
    get = c.get(f'/schedules/{sid}/clone', headers=HDR, follow_redirects=False)
    assert get.status_code == 303 and get.headers['location'] == f'/machines/linux/schedules/{sid}/clone'
    csrf = _d(_fields(c.get('/schedules/new', headers=HDR).text)[1])['csrf']
    fields = {'csrf': csrf, 'clone_sid': sid, 'base_revision': '1.1', 'expected_revision': '1.1', 'request_key': 'remote-clone-key-123456'}
    for endpoint in ('/schedules/preview', '/schedules/form', '/schedules', f'/schedules/{sid}/clone'):
        assert c.post(endpoint, data=fields, headers=HDR).status_code == 409
    with pytest.raises(scheduling.CloneConflict):
        scheduling.create(env.db, create_key='remote-direct-test-1234', project_id='demo', rev=rev(),
            spec=Spec.from_json(sched(env, sid)['spec_json']), activate=False, by='qa', at=AT, clone_from=(sid, '1.1'))
    assert list(env.db.conn().iterdump()) == before


def test_forged_identity_edit_csrf_and_expired_or_unreadable_source(env):
    sid = source(env, kind='once')
    c, _ = client(env)
    _, _, fields = opened(c, sid)
    _, action, confirmed = previewed(c, fields)
    before = list(env.db.conn().iterdump())
    assert c.post(action, data={**confirmed, 'csrf': 'bad'}, headers=HDR).status_code == 403
    assert c.post(action, data={**confirmed, 'clone_sid': 'smissing'}, headers=HDR).status_code == 400
    assert c.post(action, data={**confirmed, 'sid': sid}, headers=HDR).status_code == 400
    assert c.post(f'/schedules/{sid}/edit', data=confirmed, headers=HDR).status_code == 400
    assert c.post('/schedules/preview', data={**fields, 'request_key': 'invalid'}, headers=HDR).status_code == 400
    assert c.get(f'/schedules/{sid}/clone?request_key=invalid', headers=HDR).status_code == 400
    assert c.get('/schedules/smissing/clone', headers=HDR).status_code == 404
    assert list(env.db.conn().iterdump()) == before
    # Past once schedules remain clonable as inert drafts for later editing.
    env.db.conn().execute('UPDATE schedules SET spec_json=? WHERE id=?', (Spec('once', TZ, AT - 7200).to_json(), sid))
    _, _, past = opened(c, sid)
    _, action, past_confirmed = previewed(c, past)
    saved = c.post(action, data=past_confirmed, headers=HDR, follow_redirects=False)
    assert saved.status_code == 303
    clone = sched(env, saved.headers['location'].split('/')[-1])
    assert clone['state'] == 'paused' and clone['next_fire_utc'] is None
    env.db.conn().execute('UPDATE schedules SET spec_json=? WHERE id=?', ('unreadable', sid))
    before = list(env.db.conn().iterdump())
    assert c.get(f'/schedules/{sid}/clone', headers=HDR).status_code == 409
    assert list(env.db.conn().iterdump()) == before


def test_clone_can_choose_other_authorized_project_but_cannot_reuse_foreign_pin(env):
    sid = source(env, target=_pinned(env))
    c, dispatcher = client(env)
    _, _, fields = opened(c, sid)
    before = snapshot(env, sid)
    bad = c.post('/schedules/preview', data={**fields, 'project': 'other'}, headers=HDR)
    assert bad.status_code == 400 and 'elige destino de nuevo' in bad.text
    unknown = c.post('/schedules/preview', data={**fields, 'project': 'not-configured', 'target_mode': 'managed'}, headers=HDR)
    assert unknown.status_code == 400 and 'Proyecto no configurado' in unknown.text
    _, action, confirmed = previewed(c, {**fields, 'project': 'other', 'target_mode': 'managed'})
    saved = c.post(action, data=confirmed, headers=HDR, follow_redirects=False)
    assert saved.status_code == 303
    clone = sched(env, saved.headers['location'].split('/')[-1])
    assert env.db.task(clone['task_id'])['project_id'] == 'other'
    assert json.loads(env.db.task_revision(clone['task_id'])['target_json']) == {'mode': 'managed'}
    assert snapshot(env, sid) == before
    assert_inert(env, dispatcher)
