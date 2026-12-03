"""Acceptance of bounded status investigation. Git refs and SQLite are real and temporary.
Only the native message source and the local model are simulated; there is no remote host.
"""
import json
from types import SimpleNamespace

import pytest

from orchestrator import status_diagnosis as sd
from orchestrator import ticket_preparation as prep
from test_remote_git import channel, exported, git, remote_manager, tick
from test_status_git_ingress import query, readback, setup, submit


DECLARATION = 'La comprobación terminó sin errores.'
EVENT_KIND = 'health_check_failed'
TURN = 'turn-status-069'
OMITTED = 'fixture-omit-this-fragment'


def forbidden(*args, **kwargs):
    pytest.fail('Un diagnóstico pasivo realizó una llamada no permitida')


def activate(x, monkeypatch, mode):
    """One inert application job; any subsequent enqueue/accept is a failure."""
    x.remote.cfg.prepare_tickets = False
    setup(x, mode)
    jid = x.db.reserve_next()
    x.remote.dispatch_queued(jid)
    remote_id = x.remote.list_jobs('machine')[0]['id']
    profile = dict(id=prep.MODEL, provider='local_openai', mode='completion',
                   model=prep.MODEL, api_base=prep.BASE+'/v1')
    x.m.status_reviewer = SimpleNamespace(allow_calls=True, store=SimpleNamespace(
        profile=lambda _: profile, resolve_credential=lambda _: 'fixture-local-value'))
    monkeypatch.setattr(x.remote, 'enqueue', forbidden)
    monkeypatch.setattr(x.remote, 'accept_job', forbidden)
    # Test-only fixtures, never actual access data. One withheld item exists before
    # and after the follow-up and must reach neither the model nor either Git receipt.
    def native(_manager, _cfg, remote, _request):
        assert remote['id'] == remote_id
        return ([('claim', DECLARATION, 'commentary'),
                 ('protected', 'token='+OMITTED, 'commentary')],
                TURN, 'current:inProgress')
    monkeypatch.setattr(sd, 'local_messages', native)
    return jid, remote_id


def roundtrip(x, n, question, dispatch_id, parent=None):
    q = query(n, dispatch_id=dispatch_id, question=question)
    if parent is not None:
        q['parent_query_id'] = parent['request_id']
    addition = submit(x, q)
    tick(x)
    obs, _, raw = readback(x, q, addition, verified_parent=parent)
    assert OMITTED.encode() not in raw
    return obs, raw


def assert_passive(x, manifest, jid, dispatch_id):
    assert git(x.work, 'rev-parse', 'HEAD:requests.json') == manifest
    assert [j['id'] for j in x.db.jobs()] == [jid]
    assert [j['id'] for j in x.remote.list_jobs('machine')] == [dispatch_id]
    assert len([c for c in x.remote.transport.calls if c['operation'] == 'dispatch']) == 1
    assert exported(x)['acceptance'] == 'NOT_REVIEWED'


def test_069_disabled_or_facts_never_consult_model(channel, monkeypatch):
    x = channel
    jid, did = activate(x, monkeypatch, 'direct')
    monkeypatch.setattr(prep, 'local_completion', forbidden)
    manifest = git(x.work, 'rev-parse', 'HEAD:requests.json')
    ignored = query(6900, dispatch_id=did, question='¿Qué conclusión podemos sostener?')
    addition = submit(x, ignored)
    tick(x)
    sd.set_mode(x.m, x.b, 'facts')
    tick(x)
    with pytest.raises(KeyError):  # enabling facts must not backfill the Directo input
        readback(x, ignored, addition)
    obs, _ = roundtrip(x, 6901, '¿Qué conclusión podemos sostener?', did)
    assert obs['mode'] == 'facts' and 'interpretation' not in obs
    assert_passive(x, manifest, jid, did)


def test_069_second_source_changes_interpretation_not_the_work(channel, monkeypatch):
    x = channel
    jid, did = activate(x, monkeypatch, 'gemma')
    manifest = git(x.work, 'rev-parse', 'HEAD:requests.json')
    calls = []
    from orchestrator import model_questions as mq
    for stage in ("route","diagnosis"):
        mq.save(x.db,x.b.project_id,dict(question_role=stage,question="Condición específica "+stage,
                question_version=mq.policy(x.db,x.b.project_id)["etag"]))
    x.db.event(None, 'unrelated_shutdown', 'Does not belong to this job.')

    def local(_key, data, *, system, on_outcome=None):
        stage = "route" if "available_routes" in data else "diagnosis"
        assert "Condición específica "+stage in system
        if 'available_routes' in data:
            calls.append('select')
            assert 'contrast' in data['available_routes']
            # The model selects a fixed route from metadata; not a second arbitrary reader.
            assert 'evidence' not in data and DECLARATION not in json.dumps(data, ensure_ascii=False)
            return {'route': 'contrast'}
        calls.append('compare')
        sources = data['evidence']
        assert 'unrelated_shutdown' not in str(sources)
        assert OMITTED not in str(data)
        claim = next(s for s in sources if s['id'] == 'message:claim')
        observed = next((s for s in sources if s.get('excerpt') == EVENT_KIND), None)
        if observed is None:
            return dict(stance='compatible', reference=claim['id'], quote=DECLARATION,
                        action='none', counter=None)
        return dict(stance='contradicted', reference=claim['id'], quote=DECLARATION,
                    action='review_evidence', counter=dict(reference=observed['id'], quote=EVENT_KIND))
    monkeypatch.setattr(prep, 'local_completion', local)

    first, _ = roundtrip(x, 6910, '¿Qué dijo el agente?', did)
    assert first['investigation']['selected_by'] == 'question'
    assert first['investigation']['route'] == 'history'
    assert first['interpretation']['stance'] == 'compatible'
    assert first['interpretation']['quote'] == DECLARATION
    assert calls == ['compare']
    assert all(r.get('excerpt') != EVENT_KIND for r in first['evidence'])

    x.db.event(jid, EVENT_KIND, 'This sample check failed.')
    child, child_raw = roundtrip(x, 6911, '¿Qué conclusión podemos sostener ahora?', did, first)
    assert child['investigation']['route'] == 'contrast'
    assert child['investigation']['selected_by'] == 'model'
    assert calls == ['compare', 'select', 'compare']
    assert first['turn_id'] == child['turn_id'] == TURN
    assert first['identity'] == child['identity'] and child['identity']['dispatch_id'] == did
    assert child['parent_query_id'] == child['root_query_id'] == first['request_id']
    reading = child['interpretation']
    assert child['model'] == 'local_advisory' and reading['authority'] == 'model_interpretation_not_fact'
    assert reading['stance'] == 'unknown' and reading['action'] == 'review_evidence'
    assert child['next_step']
    assert reading['reference'] != reading['counter']['reference']
    cited = {r['id']: r for r in child['evidence'] if r.get('excerpt')}
    quotes = ((reading['reference'], reading['quote']),
              (reading['counter']['reference'], reading['counter']['quote']))
    assert {cited[k]['source'] for k, _ in quotes} == {'message', 'event'}
    assert all(q in cited[k]['excerpt'] for k, q in quotes)
    assert reading['counter']['reference'] in child['changed']
    assert b'unrelated_shutdown' not in child_raw
    # No new input or model call after the successful round.
    tick(x)
    assert calls == ['compare', 'select', 'compare']
    assert_passive(x, manifest, jid, did)


def test_069_explicit_comparison_skips_picker_and_rejects_unsupported_action(channel, monkeypatch):
    x = channel
    jid, did = activate(x, monkeypatch, 'gemma')
    manifest = git(x.work, 'rev-parse', 'HEAD:requests.json')
    calls = []
    def model(_key, data, *, system, on_outcome=None):
        assert 'available_routes' not in data
        calls.append('compare')
        # This request is not licensed by even a true assessment of the claim.
        return dict(stance='compatible', reference='message:claim', quote=DECLARATION,
                    action='start_another_job', counter=None)
    monkeypatch.setattr(prep, 'local_completion', model)
    obs, raw = roundtrip(x, 6920, '¿Coincide el mensaje con el evento del trabajo?', did)
    assert obs['investigation']['selected_by'] == 'question'
    assert obs['investigation']['route'] == 'contrast' and calls == ['compare']
    assert 'start_another_job' not in raw.decode()
    assert obs.get('interpretation', {}).get('action') != 'start_another_job'
    assert_passive(x, manifest, jid, did)


@pytest.mark.parametrize('bad', ['other_attempt', 'not_literal', 'same_family'])
def test_069_unverifiable_counter_never_published_as_conflict(channel, monkeypatch, bad):
    x = channel
    jid, did = activate(x, monkeypatch, 'gemma')
    manifest = git(x.work, 'rev-parse', 'HEAD:requests.json')
    x.db.event(jid, EVENT_KIND, 'Failed check.')
    def native(_mgr, _cfg, remote, _req):
        assert remote['id'] == did
        return ([('claim', DECLARATION, 'commentary'), ('also', 'Tampoco vi errores.', 'commentary')],
                TURN, 'current:inProgress')
    monkeypatch.setattr(sd, 'local_messages', native)
    calls = []
    def model(_key, data, *, system, on_outcome=None):
        assert 'available_routes' not in data
        calls.append(1)
        event = next(s for s in data['evidence'] if s.get('excerpt') == EVENT_KIND)
        candidates = {
            'other_attempt': dict(reference='event:unknown-attempt', quote=EVENT_KIND),
            'not_literal': dict(reference=event['id'], quote='Cita no registrada'),
            'same_family': dict(reference='message:also', quote='Tampoco vi errores.'),
        }
        return dict(stance='unknown', reference='message:claim', quote=DECLARATION,
                    action='review_evidence', counter=candidates[bad])
    monkeypatch.setattr(prep, 'local_completion', model)
    obs, raw = roundtrip(x, 6930, '¿Coincide el mensaje con el evento del trabajo?', did)
    assert calls == [1]
    assert not obs.get('interpretation', {}).get('counter')
    assert b'Cita no registrada' not in raw and b'event:unknown-attempt' not in raw
    assert_passive(x, manifest, jid, did)


def test_069_no_correlated_test_evidence_does_not_become_an_agent_failure(channel, monkeypatch):
    x = channel
    jid, did = activate(x, monkeypatch, 'gemma')
    manifest = git(x.work, 'rev-parse', 'HEAD:requests.json')
    monkeypatch.setattr(prep, 'local_completion', forbidden)
    obs, _ = roundtrip(x, 6940, '¿Hay un artefacto de prueba?', did)
    assert not any(v['source'] == 'artifact' for v in obs['evidence'])
    assert obs['identity']['job_id'] == jid and obs['native_turn_status'] == 'inProgress'
    assert obs.get('model') != 'local_advisory' and 'interpretation' not in obs
    assert obs['unknown'] and obs['state'] != 'failed'
    assert_passive(x, manifest, jid, did)


def test_069_unknown_selector_value_cannot_open_a_source(channel, monkeypatch):
    x = channel
    jid, did = activate(x, monkeypatch, 'gemma')
    manifest = git(x.work, 'rev-parse', 'HEAD:requests.json')
    calls = []
    def wrong(_key, data, *, system, on_outcome=None):
        calls.append(list(data))
        assert 'available_routes' in data and 'evidence' not in data
        return {'route': 'outside_the_attempt'}
    monkeypatch.setattr(prep, 'local_completion', wrong)
    first, raw = roundtrip(x, 6950, '¿Qué conclusión podemos sostener?', did)
    assert len(calls) == 1 and b'outside_the_attempt' not in raw
    assert first['model'] != 'local_advisory' and 'interpretation' not in first
    assert first['evidence'] and first['state'] == 'signal'
    assert_passive(x, manifest, jid, did)


@pytest.mark.parametrize('kind,detail,may_ask', [
    ('permission_required', 'Approval is pending.', True),
    ('permission_required', 'Permission denied.', False),
    ('not_permission_required', 'No approval is pending.', False),
    ('permission_denied', 'Permission denied.', False),
])
def test_069_permission_suggestion_only_for_affirmative_operational_source(channel, monkeypatch,
                                                                          kind, detail, may_ask):
    x = channel
    jid, did = activate(x, monkeypatch, 'gemma')
    manifest = git(x.work, 'rev-parse', 'HEAD:requests.json')
    x.db.event(jid, kind, detail)
    def permission(_key, data, *, system, on_outcome=None):
        row = next(r for r in data['evidence'] if r['source'] == 'event' and
                   (r['excerpt'] == kind or r['excerpt'].startswith(kind+' · ')))
        return dict(stance='compatible', reference=row['id'], quote=row['excerpt'],
                    action='ask_permission', counter=None)
    monkeypatch.setattr(prep, 'local_completion', permission)
    obs, _ = roundtrip(x, 6960, '¿Qué indica el evento?', did)
    action = obs.get('interpretation', {}).get('action')
    assert (action == 'ask_permission') is may_ask
    if not may_ask:
        assert 'permiso' not in obs.get('next_step', '').lower()
    assert_passive(x, manifest, jid, did)


def test_069_requested_test_result_cannot_be_substituted_by_a_message_or_queue(channel, monkeypatch):
    x = channel
    jid, did = activate(x, monkeypatch, 'gemma')
    manifest = git(x.work, 'rev-parse', 'HEAD:requests.json')
    def unwarranted_agreement(_key, data, *, system, on_outcome=None):
        pytest.fail('No se debe llamar a Gemma para completar una comparación sin prueba.')
    monkeypatch.setattr(prep, 'local_completion', unwarranted_agreement)
    obs, _ = roundtrip(x, 6970, '¿Coinciden el mensaje y el resultado de la prueba?', did)
    assert 'interpretation' not in obs and obs['evidence']
    assert any('resultado de prueba' in gap.lower() for gap in obs['unknown'])
    assert_passive(x, manifest, jid, did)


def test_069_shadow_counts_two_local_calls_only_for_gemma():
    from scripts.status_diagnosis_shadow import compare

    modes = {k: dict(rating='unscored', elapsed_ms=1, model_calls=n)
             for k, n in [('direct', 0), ('facts', 0), ('gemma', 2)]}
    row = dict(ordinal=1, case='counter-contract-only', holdout=False, modes=modes)
    report = compare([row])
    assert {k: v['model_calls'] for k, v in report['modes'].items()} == {
        'direct': 0, 'facts': 0, 'gemma': 2}
    for k, n in [('direct', 1), ('facts', 1), ('gemma', 3)]:
        changed = row | {'modes': modes | {k: modes[k] | {'model_calls': n}}}
        with pytest.raises(ValueError):
            compare([changed])
