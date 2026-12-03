"""Independent review-operations checks; synthetic stores and no network/dispatch."""
import builtins
import html
import json
import re
import socket

import pytest
from starlette.testclient import TestClient
from orchestrator.web import create_app
from orchestrator import reviews as r
from orchestrator.review_diagnostics import classify_error, profile_diagnostics
from test_orchestrator import env

H={'host':'h.example:9443','tailscale-user-login':'ok@example.com','origin':'https://h.example:9443','sec-fetch-site':'same-origin'}

class NoDispatch:
    def wake(self): raise AssertionError('Unexpected dispatcher wake')
    def launch(self,*a,**k): raise AssertionError('Unexpected dispatch')

def csrf(text):
    return html.unescape(re.search(r'name="csrf" value="([^"]+)"',text).group(1))

def hidden(text):
    return {k:html.unescape(v) for k,v in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"',text)}

@pytest.fixture
def operations(env,tmp_path):
    jid,_=env.db.create_job(dedup_key='independent-operations',project_id='demo',agent_id='a1',title='Synthetic output',instructions='PRIVATE_INSTRUCTIONS_MUST_NOT_BE_SENT',criteria=['Check synthetic output'],created_by='qa')
    job=env.db.job(jid)
    receipt={'ok':True,'sha256':'a'*64,'data':{'job_id':jid,'nonce':job['nonce'],'status':'completed','summary':'Synthetic report','criteria':[{'id':1,'met':True,'evidence':'Old observed result A.'}]}}
    env.db.update_job(jid,status='succeeded',sent_at=1,attempts=1,result_json=json.dumps(receipt))
    env.db.set_intent(jid,'send_prompt','done',{})
    store=r.ReviewStore(tmp_path/'reviews.sqlite')
    calls=[]
    def forbidden(*a,**k):
        calls.append(1);raise AssertionError('Real provider forbidden')
    reviewer=r.Reviewer(env.db,store,allow_calls=False,transport=forbidden)
    app=create_app(env.cfg,env.db,NoDispatch(),env.herdr,b'q'*32,reviewer=reviewer)
    client=TestClient(app,client=('127.0.0.1',5000),raise_server_exceptions=False)
    return env,client,jid,receipt,store,reviewer,calls


def preview(operations):
    env,c,jid,receipt,store,reviewer,calls=operations
    page=c.get(f'/jobs/{jid}/reviews',headers=H);assert page.status_code==200
    p=c.post(f'/jobs/{jid}/reviews/preview',headers=H,data={'csrf':csrf(page.text),'profile_id':'simulation','source_summary':'Synthetic report','source_1':'Old observed result A.','finding_1':'met','note_1':'Independent observation A.','scope_text':'Check all requested output.','scope_complete':'yes'})
    assert p.status_code==200,p.text
    post=hidden(p.text);post.update(csrf=csrf(p.text),confirmed='yes')
    return post


def test_confirmed_preview_rejects_changed_receipt_with_same_declared_hash(operations):
    env,c,jid,receipt,store,reviewer,calls=operations
    post=preview(operations)
    receipt['data']['criteria'][0]['evidence']='Contradictory result B, which was not in the preview.'
    env.db.update_job(jid,result_json=json.dumps(receipt))
    before=list(env.db.conn().iterdump())
    result=c.post(f'/jobs/{jid}/reviews/evaluate',headers=H,data=post,follow_redirects=False)
    assert result.status_code==409,result.text
    assert store.history(jid)==[] and calls==[]
    assert list(env.db.conn().iterdump())==before


def test_source_identity_detects_actual_receipt_changes_without_disclosing_source(operations):
    env,c,jid,receipt,store,reviewer,calls=operations
    original=r.source_identity(env.db,jid)
    receipt['data']['criteria'][0]['evidence']='PRIVATE_RECEIPT_CANARY'
    env.db.update_job(jid,result_json=json.dumps(receipt))
    updated=r.source_identity(env.db,jid)
    assert original['hash']!=updated['hash']
    assert original['receipt_digest']!=updated['receipt_digest']
    raw=json.dumps(updated)
    assert 'PRIVATE_RECEIPT_CANARY' not in raw
    assert 'PRIVATE_INSTRUCTIONS_MUST_NOT_BE_SENT' not in raw
    assert env.db.job(jid)['nonce'] not in raw
    assert r.source_identity(env.db,jid)==updated


@pytest.mark.parametrize('status,category',[(401,'authentication'),(403,'permission'),(429,'quota_or_rate_limit'),(504,'timeout'),(500,'provider_unavailable')])
def test_error_classification_never_reads_exception_text(status,category):
    class HostileError(Exception):
        status_code=status
        def __str__(self): raise AssertionError('Exception text must not be read')
        @property
        def response(self):raise AssertionError('Response body must not be read')
    out=classify_error(HostileError('PRIVATE_ERROR_SECRET_CANARY'))
    assert out['category']==category
    assert out['automatic_retry'] is False and out['billing']=='unknown'
    assert 'PRIVATE_ERROR' not in json.dumps(out)


def test_profile_diagnostics_never_imports_sdk_connects_or_exposes_key(monkeypatch):
    p=r.profile_from_fields(dict(id='diagnostic',label='Diagnostic',provider='jev',mode='systemone',model='jev-latest',key_env='AIORQ_MODEL_INDEPENDENT_DIAGNOSTIC'))
    monkeypatch.setenv(p['key_env'],'PRIVATE_DIAGNOSTIC_VALUE_CANARY')
    original_import=builtins.__import__
    def forbidden_import(name,*a,**k):
        if name=='litellm' or name.startswith('litellm.'):raise AssertionError('No SDK import in diagnostics')
        return original_import(name,*a,**k)
    monkeypatch.setattr(builtins,'__import__',forbidden_import)
    monkeypatch.setattr(socket.socket,'connect',lambda *a,**k:(_ for _ in ()).throw(AssertionError('No network')))
    out=profile_diagnostics(p,allow_calls=True)
    assert out['credential_present'] is True and out['network_checked'] is False
    assert out['connectivity']=='not_tested' and out['quota']=='unknown'
    assert 'PRIVATE_DIAGNOSTIC_VALUE_CANARY' not in json.dumps(out)
    monkeypatch.delenv(p['key_env'])
    assert profile_diagnostics(p,allow_calls=True)['status']=='credential_missing'


def synthetic_review(operations,pid='jev'):
    env,c,jid,receipt,store,_,calls=operations
    observations={'1':{'finding':'met','note':'Synthetic operator check.'}}
    scope={'text':'All requested output checked.','complete':True}
    if pid=='simulation':
        p=store.profile(pid);revision=p.pop('revision');p['model']='fixture-v1';store.save_profile(p,revision)
    def transport(*a,**k):
        return {'criteria':{'1':'met'},'extra_work':'none'},{'effective_model':'synthetic-model-fixture','usage':{'input_tokens':10,'output_tokens':2}}
    reviewer=r.Reviewer(env.db,store,allow_calls=True,transport=transport)
    s=r.snapshot(env.db,jid,observations,scope)
    rid=reviewer.evaluate(jid,pid,observations,scope=scope,fingerprint=r.digest(s),profile_revision=store.profile(pid)['revision'],by='qa',confirmed=True)
    record=next(x for x in store.history(jid) if x['id']==rid)
    assert record['state']=='finished'
    return record


def test_finished_review_becomes_stale_after_receipt_edit_without_writing_history(operations):
    from orchestrator.review_inbox import inbox
    env,c,jid,receipt,store,reviewer,calls=operations
    old=synthetic_review(operations)
    receipt['data']['criteria'][0]['evidence']='New source after finished review.'
    env.db.update_job(jid,result_json=json.dumps(receipt))
    before_main=list(env.db.conn().iterdump());before_reviews=list(store.conn().iterdump())
    item=inbox(env.db,store)['items'][0]
    assert item['category']=='stale' and item['freshness']=='stale'
    assert item['review']['result']['progress']=='complete'
    assert store.history(jid)[0]==old
    page=c.get('/reviews',headers=H)
    assert page.status_code==200 and 'No usar como valoración vigente' in page.text
    assert before_main==list(env.db.conn().iterdump()) and before_reviews==list(store.conn().iterdump())
    assert calls==[]


def test_task_revision_change_after_finished_review_is_stale(operations):
    from orchestrator.review_inbox import inbox
    env,c,jid,receipt,store,reviewer,calls=operations
    synthetic_review(operations)
    job=env.db.job(jid)
    with env.db.tx() as conn:
        env.db.revise_task(conn,job['task_id'],dict(title='Changed scope',objective='Different required output',agent_id='a1',instructions='Changed private task instructions',criteria=['Different check']),'qa')
    item=inbox(env.db,store)['items'][0]
    assert item['category']=='stale' and env.db.job(jid)['status']=='succeeded'


def test_profile_edit_does_not_rewrite_or_invalidate_historical_evidence(operations):
    from orchestrator.review_inbox import inbox
    env,c,jid,receipt,store,reviewer,calls=operations
    previous=synthetic_review(operations)
    p=store.profile('jev');revision=p.pop('revision');p.update(provider='openai',mode='completion',model='another-synthetic-model',api_base='https://api.openai.com/v1')
    store.save_profile(r.profile_from_fields(p),revision)
    item=inbox(env.db,store,{'provider':'jev'})['items'][0]
    assert item['freshness']=='current' and item['profile_changed'] is True
    assert item['review']['result']['audit']['provider']=='jev'
    assert item['review']['result']['audit']['requested_model']==previous['result']['audit']['requested_model']
    assert item['category']=='available'


def test_newer_simulation_never_hides_model_review_or_counts_as_model(operations):
    from orchestrator.review_inbox import inbox
    env,c,jid,receipt,store,reviewer,calls=operations
    real=synthetic_review(operations)
    simulated=synthetic_review(operations,'simulation')
    default=inbox(env.db,store)['items'][0]
    assert default['review']['id']==real['id'] and default['review']['simulated']==0
    assert default['other']['review']['id']==simulated['id'] and default['other']['review']['simulated']==1
    swapped=inbox(env.db,store,{'origin':'simulation'})['items'][0]
    assert swapped['review']['id']==simulated['id'] and swapped['other']['review']['id']==real['id']


def test_old_review_without_versioned_source_is_never_presumed_current(operations):
    from orchestrator.review_inbox import inbox
    env,c,jid,receipt,store,reviewer,calls=operations
    record=synthetic_review(operations)
    result=record['result'];result['audit'].pop('source')
    store.conn().execute('UPDATE reviews SET result=? WHERE id=?',(r.compact(result),record['id']))
    item=inbox(env.db,store)['items'][0]
    assert item['freshness']=='unverified' and item['category']=='unverified'
    page=c.get('/reviews',headers=H)
    assert page.status_code==200 and 'Vigencia no comprobada' in page.text


def test_inbox_filters_before_pagination_and_not_only_first_200_jobs(operations):
    from orchestrator.review_inbox import inbox
    env,c,jid,receipt,store,reviewer,calls=operations
    synthetic_review(operations)
    for index in range(205):
        env.db.create_job(dedup_key=f'page-{index}',project_id='demo',agent_id='a1',title=f'Newer synthetic {index}',instructions='Do not execute',criteria=['One check'],created_by='qa')
    before_main=list(env.db.conn().iterdump());before_reviews=list(store.conn().iterdump())
    filtered=inbox(env.db,store,{'category':'available'},page_size=2)
    assert [item['job']['id'] for item in filtered['items']]==[jid]
    ids=[]
    for page in range(1,7):
        result=inbox(env.db,store,page=page,page_size=40)
        ids.extend(item['job']['id'] for item in result['items'])
        assert bool(result['next_url'])==(page<6)
    assert len(ids)==len(set(ids))==206
    assert before_main==list(env.db.conn().iterdump()) and before_reviews==list(store.conn().iterdump())
    assert calls==[]


@pytest.mark.parametrize('payload',['[]','"text"','5','{"audit":[]}','{"audit":"bad"}','{"criteria":null}'])
def test_invalid_historical_payload_is_safe_unverified_not_server_error(operations,payload):
    env,c,jid,receipt,store,reviewer,calls=operations
    record=synthetic_review(operations)
    store.conn().execute('UPDATE reviews SET result=? WHERE id=?',(payload,record['id']))
    for url in ('/reviews',f'/jobs/{jid}/reviews'):
        response=c.get(url,headers=H)
        assert response.status_code==200,(url,response.status_code,response.text)
        assert 'Vigencia no comprobada' in response.text or ('Vigencia actual:' in response.text and 'no comprobable' in response.text)
    assert calls==[]


def test_inbox_technical_filter_contains_actual_transitional_states(operations):
    from orchestrator.review_inbox import TECHNICAL
    assert {'reserved','preparing','waiting_agent'} <= set(TECHNICAL)
    assert not {'working','monitoring','starting'} & set(TECHNICAL)


def test_safe_read_pages_have_no_network_provider_or_database_effects(operations,monkeypatch):
    env,c,jid,receipt,store,reviewer,calls=operations
    synthetic_review(operations)
    monkeypatch.setenv('AIORQ_MODEL_JEV_KEY','PRIVATE_SERVER_CREDENTIAL_CANARY')
    monkeypatch.setattr(socket.socket,'connect',lambda *a,**k:(_ for _ in ()).throw(AssertionError('Read page attempted network')))
    before_main=list(env.db.conn().iterdump());before_reviews=list(store.conn().iterdump())
    for url in ('/reviews','/reviews?origin=simulation','/review-profiles',f'/jobs/{jid}/reviews'):
        response=c.get(url,headers=H)
        assert response.status_code==200,(url,response.text)
        assert 'PRIVATE_SERVER_CREDENTIAL_CANARY' not in response.text
    assert calls==[] and before_main==list(env.db.conn().iterdump()) and before_reviews==list(store.conn().iterdump())


@pytest.mark.parametrize('status,expected',[(401,'authentication'),(429,'quota_or_rate_limit'),(504,'timeout'),(500,'provider_unavailable'),(None,'unknown')])
def test_failed_provider_is_safely_classified_persisted_and_not_replayed(operations,status,expected):
    env,c,jid,receipt,store,_,unused=operations
    calls=[]
    class ProviderError(Exception):
        status_code=status
        def __str__(self):raise AssertionError('Must not read provider error')
    def failing(*a,**k):
        calls.append(1);raise ProviderError('PRIVATE_ERROR_CANARY')
    reviewer=r.Reviewer(env.db,store,allow_calls=True,transport=failing)
    s=r.snapshot(env.db,jid)
    args=dict(fingerprint=r.digest(s),profile_revision=1,by='qa',confirmed=True)
    rid=reviewer.evaluate(jid,'jev',{},**args)
    assert reviewer.evaluate(jid,'jev',{},**args)==rid and calls==[1]
    record=store.history(jid)[0]
    assert record['state']=='error' and record['result']['diagnostic']['category']==expected
    assert record['result']['audit']['duration_ms']>=0
    if expected in ('timeout','unknown'):assert record['result']['diagnostic']['request_outcome']=='uncertain'
    assert record['result']['diagnostic']['automatic_retry'] is False
    assert 'PRIVATE_ERROR_CANARY' not in json.dumps(record)
    assert env.db.job(jid)['status']=='succeeded'


def test_different_sdk_version_cannot_claim_pinned_contract_or_call(operations,monkeypatch):
    import importlib.metadata
    import importlib.util
    import sys
    from types import SimpleNamespace
    env,c,jid,receipt,store,_,unused=operations
    calls=[]
    def fake_systemone(**kw):
        calls.append(1)
        return {'model':'synthetic','answers':{k:{'type':'choice','choice':'none' if k=='extra_work' else 'met','confidence':1.0,'probabilities':{'none' if k=='extra_work' else 'met':1.0}} for k in kw['questions']}}
    monkeypatch.setitem(sys.modules,'litellm',SimpleNamespace(systemone=fake_systemone))
    monkeypatch.setattr(importlib.util,'find_spec',lambda name:object())
    monkeypatch.setattr(importlib.metadata,'version',lambda name:'9.9.9')
    monkeypatch.setenv('AIORQ_MODEL_JEV_KEY','synthetic-secret-only-for-intercepted-sdk')
    reviewer=r.Reviewer(env.db,store,allow_calls=True)
    s=r.snapshot(env.db,jid)
    with pytest.raises(r.ReviewError):
        reviewer.evaluate(jid,'jev',{},fingerprint=r.digest(s),profile_revision=1,by='qa',confirmed=True)
    assert calls==[] and store.history(jid)==[]


def corpus_path():
    from pathlib import Path
    from orchestrator import review_benchmark
    return Path(review_benchmark.__file__).resolve().parent.parent/'tests'/'fixtures'/'review_cases_v1.json'


def test_battery_is_reproducible_offline_and_exposes_false_attestation_limit(monkeypatch):
    import sqlite3
    from orchestrator.review_benchmark import run_corpus
    monkeypatch.setattr(socket.socket,'connect',lambda *a,**k:(_ for _ in ()).throw(AssertionError('No benchmark network')))
    monkeypatch.setattr(sqlite3,'connect',lambda *a,**k:(_ for _ in ()).throw(AssertionError('No benchmark database')))
    monkeypatch.setattr(r,'sdk_response',lambda *a,**k:(_ for _ in ()).throw(AssertionError('No benchmark provider')))
    first=run_corpus(corpus_path(),seed=20261112,random_runs=64)
    second=run_corpus(corpus_path(),seed=20261112,random_runs=64)
    assert first==second
    assert first['origins']['fixture']['evaluations']==20
    assert first['origins']['fixture']['policy_matches']==20
    assert first['origins']['fixture']['completion_recommendations_not_complete']==1
    assert first['origins']['random']['evaluations']==1280
    assert first['origins']['random']['completion_recommendations_not_complete']>0
    assert all(o['automatic_acceptances']==0 for o in first['origins'].values())
    assert first['network_calls']==0 and first['real_model_tested'] is False
    assert any('not Jev accuracy' in x for x in first['limitations'])


def test_battery_samples_are_case_stable_and_expectations_independent(tmp_path):
    from orchestrator.review_benchmark import run_corpus
    path=corpus_path();raw=json.loads(path.read_text())
    original=run_corpus(path,seed=42,random_runs=4)
    raw['cases'].reverse()
    path2=tmp_path/'reordered-corpus.json';path2.write_text(json.dumps(raw))
    reordered=run_corpus(path2,seed=42,random_runs=4)
    assert {c['id']:c for c in original['cases']}=={c['id']:c for c in reordered['cases']}
    raw['cases'][0]['expected_policy_progress']='deliberately_wrong_expectation'
    path2.write_text(json.dumps(raw))
    mismatching=run_corpus(path2,seed=42,random_runs=4)
    assert mismatching['origins']['fixture']['policy_matches']==19


def test_battery_detects_an_automatic_acceptance_regression(monkeypatch):
    from orchestrator import review_benchmark as b
    real=b.verdict
    def unsafe(s,m):
        result=real(s,m);result['accepted']=True;return result
    monkeypatch.setattr(b,'verdict',unsafe)
    report=b.run_corpus(corpus_path(),seed=1,random_runs=1)
    assert report['origins']['fixture']['automatic_acceptances']==20
    assert report['origins']['random']['automatic_acceptances']==20
