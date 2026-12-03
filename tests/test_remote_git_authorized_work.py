"""Isolated Git/SQLite contract extension. No real agent, provider or host access."""
from dataclasses import asdict,replace
import json

import pytest
from orchestrator.bridge_manager import BridgeError,BridgeManager,digest
from orchestrator.remote_git import (parse_config,requests,payload,request_key,source_context,REQUEST_SCHEMA)
from test_remote_git import channel,remote_manager,enable,action,add,request,tick,exported,ledger


def work(rid='work1',scopes=None):
    return {**request(rid),'kind':'authorized_work','work_scopes':scopes or ['correction','deployment'],
            'instructions':'Apply the approved application correction and install it on the existing pilot. Preserve data.'}


def policy(x,scopes,revision):
    if x.m.view()[0]['enabled']:action(x,'disable')
    row=x.m.view()[0]
    raw=asdict(replace(x.m.remote_channels['demo'],allowed_work_scopes=tuple(scopes),authorization_revision=revision))
    x.m.configure_remote_git(raw,row['revision'],'scope-change-request-'+str(revision).zfill(4),'owner')
    action(x,'enable');tick(x)


def test_old_fingerprint_key_payload_and_receipt_stay_exact(channel):
    x=channel
    old={k:v for k,v in asdict(x.b).items() if k not in ('enabled','poll_seconds','allowed_work_scopes','authorization_revision')}
    assert x.b.fingerprint()==digest(old)
    upgraded=parse_config({**asdict(x.b),'allowed_work_scopes':['correction','deployment'],'authorization_revision':1})
    assert x.b.fingerprint()==upgraded.fingerprint() and x.b.state_directory==upgraded.state_directory
    q=request()
    assert payload(x.b,q)==payload(upgraded,q)
    assert source_context(x.b,'qa1')==source_context(upgraded,'qa1')
    assert request_key(x.b,'qa1')==request_key(upgraded,'qa1')
    enable(x);add(x,q);tick(x);before=exported(x);state=ledger(x)
    policy(x,['correction','deployment'],1)
    assert before==exported(x) and len(x.db.jobs())==1
    assert ledger(x)['cursor']==state['cursor']


@pytest.mark.parametrize('change',[{'allowed_work_scopes':['admin'],'authorization_revision':1},
                                 {'allowed_work_scopes':['correction'],'authorization_revision':0},
                                 {'allowed_work_scopes':'correction','authorization_revision':1},
                                 {'authorization_revision':True}])
def test_invalid_config_has_no_authority(channel,change):
    with pytest.raises(BridgeError):parse_config({**asdict(channel.b),**change})


def test_default_retains_work_blocked_then_explicit_policy_admits_once(channel):
    x=channel;enable(x);add(x,work());tick(x)
    assert not x.db.jobs()
    r=exported(x,'work1')
    assert r['admission']=='blocked' and r['authorization'] is None and r['request_kind']=='authorized_work'
    assert 'configuración central' in r['admission_error']
    assert x.m.view()[0]['last_error']
    policy(x,['correction','deployment'],1)
    assert len(x.db.jobs())==1
    r=exported(x,'work1')
    assert r['authorization']=={'revision':1,'allowed_work_scopes':['correction','deployment'],'request_sha256':digest(work())}
    assert r['source']['scope']=='authorized_work' and r['work_scopes']==['correction','deployment']
    assert 'Alcances habilitados' in x.db.jobs()[0]['instructions']
    assert 'no autoriza coding' not in x.db.jobs()[0]['instructions']
    assert 'nuevo' in x.db.jobs()[0]['instructions']
    tick(x);assert len(x.db.jobs())==1


def test_missing_scope_never_enqueues_and_manifest_cannot_self_grant(channel):
    x=channel;policy(x,['correction'],1);add(x,work());tick(x)
    assert not x.db.jobs() and exported(x,'work1')['admission']=='blocked'
    for extra in ({'authorization_revision':999},{'allowed_work_scopes':['deployment']},{'machine_id':'elsewhere'}):
        with pytest.raises(BridgeError):requests(json.dumps({'schema':REQUEST_SCHEMA,'requests':[{**work(),**extra}]}))


def test_policy_version_must_increase_but_identity_never_changes(channel):
    x=channel;policy(x,['correction'],1);action(x,'disable');row=x.m.view()[0]
    with pytest.raises(BridgeError,match='aumentar'):
        x.m.configure_remote_git(asdict(replace(x.m.remote_channels['demo'],allowed_work_scopes=('deployment',))),
                                 row['revision'],'scope-reused-revision-01','owner')
    assert x.m.remote_channels['demo'].allowed_work_scopes==('correction',)
    policy(x,[],2)
    assert ledger(x)['authorization_policy']=={'revision':2,'allowed_work_scopes':[]}
    assert x.b.fingerprint()==x.m.remote_channels['demo'].fingerprint()


def test_revocation_blocks_queued_but_preserves_sent_return_and_release(channel):
    x=channel;policy(x,['correction','deployment'],1);add(x,work('sent'),work('queued'));tick(x)
    first=exported(x,'sent')['job_id'];jid=x.db.reserve_next();assert jid==first
    x.remote.dispatch_queued(jid);remote=next(v for v in x.remote.list_jobs('machine') if v['id'].startswith('remote-'))
    policy(x,[],2)
    x.remote.refresh_job('machine',remote['id'],'owner');tick(x)
    r=exported(x,'sent')
    assert r['execution']['policy']=='git_authorized_work' and r['execution']['turn_released']
    assert r['acceptance']=='NOT_REVIEWED' and not x.db.dependency_succeeded(x.db.job(first))
    assert not x.db.reservations() and x.db.reserve_next() is None
    assert r['authorization']['revision']==1
    assert len([c for c in x.remote.transport.calls if c['operation']=='dispatch'])==1


def test_crash_after_admission_recovers_same_submission_when_revoked(channel,monkeypatch):
    x=channel;policy(x,['correction','deployment'],1);add(x,work())
    original=x.remote.enqueue
    class Crash(BaseException):pass
    def crash(*args,**kw):original(*args,**kw);raise Crash()
    monkeypatch.setattr(x.remote,'enqueue',crash)
    with pytest.raises(Crash):tick(x)
    assert len(x.db.jobs())==1 and ledger(x)['requests']['work1']['job_id'] is None
    monkeypatch.setattr(x.remote,'enqueue',original)
    policy(x,[],2)
    assert ledger(x)['requests']['work1']['job_id']==x.db.jobs()[0]['id']
    assert len(x.db.jobs())==1 and x.db.reserve_next() is None


def test_completed_work_allows_next_independent_without_acceptance_and_restart(channel):
    x=channel;policy(x,['correction','deployment'],1);add(x,work());tick(x)
    jid=x.db.reserve_next();x.remote.dispatch_queued(jid)
    remote=next(v for v in x.remote.list_jobs('machine') if v['id'].startswith('remote-'))
    x.remote.refresh_job('machine',remote['id'],'owner')
    assert not x.db.reservations() and not x.db.dependency_succeeded(x.db.job(jid))
    x.m.close();x.m=BridgeManager(x.db,x.cfg,remotes=x.remote,clock=lambda:x.clock[0]);tick(x)
    add(x,work('work2'));tick(x);assert x.db.reserve_next() not in (None,jid)
    assert len(x.db.jobs())==2 and len([v for v in x.remote.transport.calls if v['operation']=='dispatch'])==1


def test_uncertain_result_does_not_release_authorized_work(channel):
    x=channel;policy(x,['correction','deployment'],1);add(x,work());tick(x)
    jid=x.db.reserve_next();x.remote.dispatch_queued(jid)
    remote=next(v for v in x.remote.list_jobs('machine') if v['id'].startswith('remote-'))
    x.remote.transport.drop=True;x.remote.refresh_job('machine',remote['id'],'owner')
    assert x.db.reservations() and not json.loads(x.db.job(jid)['result_json']).get('execution')


def test_stale_operator_policy_blocks_new_work_not_passive_return(channel):
    x=channel;policy(x,['correction','deployment'],1);add(x,work('sent'),work('queued'));tick(x)
    jid=x.db.reserve_next();x.remote.dispatch_queued(jid)
    remote=next(v for v in x.remote.list_jobs('machine') if v['id'].startswith('remote-'))
    # A manual config edit reused the policy revision. It must not freeze returns.
    changed=replace(x.m.remote_channels['demo'],allowed_work_scopes=())
    x.m.remote_channels['demo']=changed;x.m.channels['demo']=changed
    tick(x)
    assert x.m.view()[0]['status']=='GIT_SOURCE_UNCERTAIN'
    assert 'authorization_revision' in x.m.view()[0]['last_error']
    x.remote.refresh_job('machine',remote['id'],'owner');tick(x)
    r=exported(x,'sent')
    assert r['execution']['turn_released'] and r['acceptance']=='NOT_REVIEWED'
    assert not x.db.reservations() and x.db.reserve_next() is None
    assert len(x.db.jobs())==2 and r['authorization']['revision']==1
