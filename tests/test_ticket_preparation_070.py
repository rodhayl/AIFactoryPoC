"""A previous accepted private bridge receipt is context, not an instruction or proof of a new revision."""
import json
from types import SimpleNamespace

import pytest

from orchestrator.ticket_preparation import MODEL, BASE, Preparer, read_note
from test_remote_git import channel, remote_manager, enable, add, request, tick


def prepare_fixture(x, *, revision_bump=False, different_channel=False, accept=True):
    enable(x)
    order = request()
    order['instructions'] += ' Comprueba el resultado anterior.'
    add(x, order); tick(x)
    old_id = x.db.reserve_next()
    x.remote.dispatch_queued(old_id)
    remote = x.remote.list_jobs('machine')[0]
    did = remote['id']
    x.remote.refresh_job('machine', did, 'owner')
    retained = x.remote.queued_remote_job('machine', old_id)['closure']
    if accept:
        x.remote.accept_job('machine', did, retained['revision'], 'owner', 'Revisado en la prueba aislada')
    old = x.db.job(old_id)
    target = json.loads(old['target_json'])
    target['source_channel']['request_id'] = 'continuacion-coherente'
    if different_channel:
        target['source_channel']['fingerprint'] = 'b'*64
    objective = old['title']
    instructions = old['instructions'] + (' Revisión nueva.' if revision_bump else '')
    criteria = json.loads(old['criteria_json'])
    prep_args = dict(agent_id=old['agent_id'], title=objective, instructions=instructions, criteria=criteria, target=target)
    with x.db.tx() as c:
        rev = x.db.revise_task(c, old['task_id'], prep_args, 'operator') if revision_bump else old['task_revision']
        jid, _ = x.db.create_job(task_id=old['task_id'], task_revision=rev, project_id=old['project_id'],
                                 dedup_key='next-fixture', created_by='operator', c=c, **prep_args)
    return old, x.db.job(jid), retained


def run_preparer(x, current, fake, reader):
    # Starts no worker, dispatcher or model; one step analyses the already committed revision.
    profile = {'id':MODEL,'provider':'local_openai','mode':'completion','model':MODEL,'api_base':BASE+'/v1'}
    prep = Preparer(x.db, SimpleNamespace(profile=lambda _: profile, resolve_credential=lambda _: 'fixture-value-070'),
                    completion=fake, read_remote=reader, clock=lambda:current['created_at'])
    assert prep.step()
    return read_note(x.db, current)


def test_bridge_prior_receipt_is_verifiably_cited_and_no_new_dispatch(channel):
    x = channel
    old, current, retained = prepare_fixture(x)
    source = 'receipt-' + old['id']
    quote = retained['receipt']['summary']
    def model(_key, sources, *, system):
        assert quote in sources[source] and retained['receipt_sha256'] in sources[source]
        assert 'UTC' in sources[source] and 'revisión 1' in sources[source]
        assert old['nonce'] not in str(sources)
        return {'items':[{'kind':'reuse','source':source,'quote':quote,'text':'Contrasta el antecedente con el criterio vigente.'}]}
    before = len(x.remote.transport.calls)
    note = run_preparer(x, current, model, x.remote.queued_remote_job)
    assert retained['receipt_sha256'] in note and 'UTC' in note and quote in note and 'Declaración' in note
    assert len(x.remote.transport.calls) == before and x.db.job(current['id'])['status'] == 'queued'


@pytest.mark.parametrize('fault', ['unreviewed','changed_channel','wrong_attempt','superseded', 'read_error'])
def test_same_text_without_verifiable_origin_must_not_be_supplied(channel, fault):
    x = channel
    old, current, _ = prepare_fixture(x, different_channel=fault=='changed_channel', accept=fault!='unreviewed')
    def read(*args):
        remote = x.remote.queued_remote_job(*args)
        if fault=='wrong_attempt':
            return remote | {'primary_job_id':'another-job'}
        if fault=='superseded':
            return remote | {'closure':remote['closure'] | {'receipt_sha256':'a'*64}}
        if fault=='read_error':
            raise ValueError('Invalid local receipt')
        return remote
    def model(_key, sources, *, system):
        assert not any(k.startswith(('receipt-','prior-version-')) for k in sources)
        return {'items':[]}
    assert run_preparer(x, current, model, read) == ''


def test_prior_revision_never_becomes_reuse_evidence(channel):
    x = channel
    old, current, retained = prepare_fixture(x, revision_bump=True)
    source = 'prior-version-' + old['id']
    def model(_key, sources, *, system):
        assert not any(k.startswith('receipt-') for k in sources)
        assert retained['receipt']['summary'] not in str(sources) and 'no reutilizable' in sources[source]
        return {'items':[{'kind':'gap','source':source,'quote':'Otra revisión, no reutilizable',
                          'text':'El trabajo nuevo queda aprobado sin comprobar nada.'}]}
    note = run_preparer(x, current, model, x.remote.queued_remote_job)
    assert 'revisión 1' in note and 'no reutilizable' in note and 'queda aprobado' not in note
    assert retained['receipt_sha256'] in note and len(x.db.jobs()) == 2
