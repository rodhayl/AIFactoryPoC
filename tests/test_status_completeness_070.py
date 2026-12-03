"""Verify the immutable two-round return using isolated Git/SQLite, not a VM or deployment."""
import hashlib

import pytest

from orchestrator import status_diagnosis as sd, ticket_preparation as prep
from test_remote_git import channel, git, remote_manager
from test_status_investigation_069 import TURN, activate, assert_passive, roundtrip


def test_followup_cites_older_message_with_two_recent_messages_already_visible(channel, monkeypatch):
    x = channel
    jid, did = activate(x, monkeypatch, 'gemma')
    manifest = git(x.work, 'rev-parse', 'HEAD:requests.json')
    recent = [('m' + str(i), 'Observación reciente número ' + str(i) + '.', 'commentary')
              for i in range(5)]
    older = ('m7', 'La dependencia ámbar seguía pendiente.', 'commentary')
    rounds = []

    def native(_manager, _cfg, job, req):
        assert job['id'] == did
        return (recent + ([older] if req.get('parent_query_id') else []),
                TURN, 'current:inProgress')

    def local(_key, data, *, system, on_outcome=None):
        # Both questions explicitly ask for a message, so there is no routing call.
        cited = {r['id']: r['excerpt'] for r in data['evidence'] if r['source'] == 'message'}
        rounds.append(cited)
        assert 0 < len(cited) <= 2
        key = 'message:m7' if len(rounds) == 2 else next(iter(cited))
        assert key in cited
        return dict(stance='compatible', reference=key, quote=cited[key], action='none', counter=None)

    monkeypatch.setattr(sd, 'local_messages', native)
    monkeypatch.setattr(prep, 'local_completion', local)
    first, _ = roundtrip(x, 7010, '¿Qué dijo recientemente el agente?', did)
    assert first['interpretation']['reference'] != 'message:m7'
    second, _ = roundtrip(x, 7011, '¿Qué decía el mensaje anterior m7 sobre la dependencia ámbar?', did, first)
    assert len(rounds) == 2 and 'message:m7' not in rounds[0]
    assert first['identity'] == second['identity'] and first['turn_id'] == second['turn_id'] == TURN
    assert second['parent_query_id'] == second['root_query_id'] == first['request_id']
    assert 'message:m7' in second['changed']
    assert second['interpretation']['reference'] == 'message:m7'
    assert second['interpretation']['quote'] == older[1]
    material = [r for r in second['evidence'] if r['source'] in ('message', 'artifact') and r.get('excerpt')]
    assert 0 < len(material) <= 2 and any(r['id'] == 'message:m7' and r['excerpt'] == older[1] for r in material)
    assert_passive(x, manifest, jid, did)


@pytest.mark.parametrize('kind', ['result', 'capture', 'diagnostic', 'implementation', 'control_receipt', 'tests'])
def test_retained_attachment_is_not_necessarily_test_evidence(channel, monkeypatch, kind):
    x = channel
    jid, did = activate(x, monkeypatch, 'gemma')
    manifest = git(x.work, 'rev-parse', 'HEAD:requests.json')
    original = x.remote.transport.call
    sample = 'Prueba controlada: la suma dio cuatro.' if kind == 'tests' else 'Nota de entrega: el agente anunció una comprobación.'
    sha = hashlib.sha256(sample.encode()).hexdigest()

    def transport(machine, req, key):
        answer = original(machine, req, key)
        if req['operation'] == 'results':
            answer['result'].update(technical_status='running', evidence=[dict(id='prueba-retorno', kind=kind,
                                                                              content=sample, sha256=sha)])
        return answer

    calls = []
    def local(_key, data, *, system, on_outcome=None):
        calls.append(data)
        actual = next(r for r in data['evidence'] if r['revision'] == sha)
        return dict(stance='compatible', reference=actual['id'], quote=actual['excerpt'], action='none', counter=None)

    monkeypatch.setattr(x.remote.transport, 'call', transport)
    x.remote.refresh_job('machine', did, 'owner')
    receipt = x.remote.queued_remote_job('machine', jid)['closure']
    assert receipt['integrity'] and receipt['receipt']['evidence'][0]['sha256'] == sha
    monkeypatch.setattr(prep, 'local_completion', local)
    obs, raw = roundtrip(x, 7020, '¿Qué constancia hay de la prueba?', did)
    assert b'prueba-retorno' not in raw
    assert any(r['id'] == 'artifact:0' and r['revision'] == sha for r in obs['evidence'])
    assert any(r['revision'] == sha for r in obs['evidence']), 'El adjunto no es una prueba, pero se conserva su huella.'
    missing_test = any('prueba' in gap.lower() for gap in obs['unknown'])
    if kind == 'tests':
        assert not missing_test and len(calls) == 1
        assert obs['investigation']['route'] == 'test_evidence'
        assert obs['interpretation']['quote'] == sample
    else:
        assert missing_test and not calls
        assert obs.get('investigation', {}).get('route') != 'test_evidence' and 'interpretation' not in obs
    assert_passive(x, manifest, jid, did)
